"""Comprehensive offline test suite for APEX Wave 17 Engine #1:
IC Markets MT5 Multi-Asset Macro, FX, Metals, Energy, Rates & Equity Indices Alpha Engine.

Verifies:
  1. Pure Python stdlib top-level AST audit, zero MetaTrader5/pandas/numpy/network/wall-clock,
     strictly isolated CSV disk loader, and constitutional PAPER_SHADOW_ONLY constants.
  2. Fail-closed `PermissionError` on `live=True` across all configs, guards, loaders & runners.
  3. Full 28-instrument IC Markets Raw Spread catalog (`$7/lot` RT = `0.7 bp`, per-class spreads,
     `FXY` inverted proxy, `FEE_SCHEDULE_VERIFIED = False`).
  4. Daily overnight swap carry & authentic triple-Wednesday swap (`weekday == 2` -> 3 nights).
  5. 24/5 weekend gap guard (`Fri 21:00 UTC -> Sun 22:00 UTC` entry freeze, unblockable risk
     reductions, reopen gap slippage multiplier, `UNKNOWN_TIMESTAMP` fail-closed).
  6. Retail (`1:30`: 3.33% FX / 5% Gold / 10% Energy-Indices) vs Pro (`1:100`) margin schedule,
     `margin_call_pct = 100%`, and `stop_out_pct = 50%` forced liquidation inside simulator.
  7. Individual mechanics of all 4 orthogonal sleeves (`mt5_ts_trend` 20% deadband,
     `mt5_carry_macro`, `mt5_risk_parity` core basket, `mt5_crisis_safe_haven` stress ramp).
  8. Exact `decimal.Decimal` (`ROUND_HALF_UP`) NAV accounting with `$0.00` conservation residual.
  9. Mandatory Lookahead Shuffling Proof (`prefix_sha256_16` bit-for-bit equality) + null control.
 10. NaN/Inf/negative price & non-monotonic date fail-closed handling.
 11. Cost stress ladder (`1.0x / 1.5x / 2.0x / 3.0x`) + verified `cost_breakeven_mult`.
 12. 7-crisis shock replay (`2020-03` .. `2025-10`), Purged Walk-Forward OOS (`purge=5, embargo=5`),
     CSCV PBO, DSR (`N=320`, `FIRM_SR_SD=0.91`), Almgren-Chriss capacity scaling, and Meucci ENB.
 13. Real `load_mt5_panel_from_disk(root)` on temporary `data/etf/*_D1.csv` & `data/etf_live/*_D1.csv`.
 14. Strict RFC-8259 JSON (`to_json_safe`, `dumps_strict_json`) rejecting NaN/Inf & normalizing `-0.0`.
"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Dict, List

import pytest

from apex.strategies.mt5_macro_fx_commodities_engine import (
    ADVISORY_ONLY,
    ALL_ETF_SYMBOLS,
    ALL_SLEEVES,
    CANDIDATE_STATUS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    DEFAULT_MARGIN_CALL_PCT,
    DEFAULT_STOP_OUT_PCT,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    IC_MARKETS_RAW_COMMISSION_RT_BP,
    IC_MARKETS_RAW_COMMISSION_SIDE_BP,
    IC_MARKETS_RAW_COMMISSION_USD_PER_LOT_RT,
    LIVE_ORDER_CAPABLE,
    MARGIN_TIER_PRO,
    MARGIN_TIER_RETAIL,
    MT5_INSTRUMENT_CATALOG,
    PAPER_SHADOW_ONLY,
    PRO_FX_GOLD_MARGIN_RATE,
    PRO_OTHER_MARGIN_RATE,
    RETAIL_FX_MARGIN_RATE,
    RETAIL_GOLD_MARGIN_RATE,
    RETAIL_OTHER_MARGIN_RATE,
    RISK_PARITY_CORE_SYMBOLS,
    SAFE_HAVEN_SYMBOLS,
    SESSION_MARKET_OPEN,
    SESSION_SUNDAY_REOPEN,
    SESSION_WEEKEND_CLOSED,
    SLEEVE_CARRY_MACRO,
    SLEEVE_CRISIS_SAFE_HAVEN,
    SLEEVE_RISK_PARITY,
    SLEEVE_TS_TREND,
    TRIPLE_SWAP_WEEKDAY,
    Mt5DailyBar,
    Mt5MacroConfig,
    Mt5MarginSchedule,
    Mt5MarketPanel,
    assert_paper_shadow_only,
    build_mt5_fixture_panel,
    build_mt5_macro_summary,
    classify_mt5_session,
    compute_meucci_enb,
    compute_mt5_cscv_pbo,
    compute_mt5_psr_dsr,
    dumps_strict_json,
    evaluate_mt5_margin_state,
    evaluate_mt5_weekend_guard,
    live_order_capable,
    load_mt5_panel_from_disk,
    resolve_instrument_spec,
    run_mt5_capacity_scaling,
    run_mt5_cost_stress,
    run_mt5_purged_walk_forward,
    run_mt5_seven_crisis_stress,
    simulate_mt5_macro_engine,
    swap_nights_for_date,
    to_json_safe,
    verify_decimal_nav_conservation,
    verify_mt5_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "mt5_macro_fx_commodities_engine.py"

ALLOWED_TOPLEVEL_STDLIB = frozenset({
    "__future__",
    "dataclasses",
    "datetime",
    "decimal",
    "hashlib",
    "itertools",
    "json",
    "math",
    "random",
    "statistics",
    "typing",
})

ALLOWED_LAZY_DISK_LOADER_STDLIB = frozenset({"csv", "pathlib"})


@pytest.fixture(scope="module")
def fixture_panel() -> Mt5MarketPanel:
    return build_mt5_fixture_panel(n_days=756, seed=20261123)


@pytest.fixture(scope="module")
def short_panel() -> Mt5MarketPanel:
    return build_mt5_fixture_panel(n_days=240, seed=20261123)


# ---------------------------------------------------------------------------
# 1. Pure Stdlib AST Audit & Constitutional Safety Constants
# ---------------------------------------------------------------------------
def test_ast_pure_stdlib_zero_mt5_zero_wallclock_and_isolated_loader() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    # Top-level imports must be 100% pure stdlib (no pandas, numpy, MetaTrader5, ccxt, urllib, etc.)
    top_imports = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top_imports.add(node.module.split(".")[0])
    assert not (top_imports - ALLOWED_TOPLEVEL_STDLIB), f"Unexpected top-level imports: {top_imports - ALLOWED_TOPLEVEL_STDLIB}"

    # All imports anywhere in the file may ONLY be whitelisted stdlib (with csv/pathlib strictly inside load_mt5_panel_from_disk)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                assert root_mod in (ALLOWED_TOPLEVEL_STDLIB | ALLOWED_LAZY_DISK_LOADER_STDLIB)
                assert root_mod.lower() != "metatrader5"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            root_mod = node.module.split(".")[0]
            assert root_mod in (ALLOWED_TOPLEVEL_STDLIB | ALLOWED_LAZY_DISK_LOADER_STDLIB)
            assert root_mod.lower() != "metatrader5"

    # Zero ambient wall-clock calls, zero eval/exec/network anywhere in module
    forbidden_calls = {"eval", "exec", "__import__", "compile"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection", "initialize"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs

    # File I/O (`open`, `csv`, `Path`) must appear ONLY inside load_mt5_panel_from_disk
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name != "load_mt5_panel_from_disk":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    if isinstance(sub.func, ast.Name):
                        assert sub.func.id != "open", f"open() disallowed in pure function {node.name}"
                    elif isinstance(sub.func, ast.Attribute):
                        assert sub.func.attr != "open", f".open() disallowed in pure function {node.name}"
                elif isinstance(sub, (ast.Import, ast.ImportFrom)):
                    raise AssertionError(f"Unexpected lazy import in pure function {node.name}")

    # Constitutional safety constants
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ADVISORY_ONLY is True
    assert FEE_SCHEDULE_VERIFIED is False


# ---------------------------------------------------------------------------
# 2. Fail-Closed `PermissionError` on `live=True`
# ---------------------------------------------------------------------------
def test_live_true_raises_permission_error_everywhere(short_panel: Mt5MarketPanel, tmp_path: Path) -> None:
    sim = simulate_mt5_macro_engine(short_panel)

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        Mt5MacroConfig(live=True)
    with pytest.raises(PermissionError):
        Mt5MacroConfig(live_order_capable=True)
    with pytest.raises(PermissionError):
        Mt5MacroConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        evaluate_mt5_margin_state(100_000.0, {"SPY": 50_000.0}, live=True)
    with pytest.raises(PermissionError):
        evaluate_mt5_weekend_guard("2025-01-10T12:00:00Z", 0.1, live=True)
    with pytest.raises(PermissionError):
        simulate_mt5_macro_engine(short_panel, live=True)
    with pytest.raises(PermissionError):
        verify_mt5_lookahead_invariance(short_panel, live=True)
    with pytest.raises(PermissionError):
        run_mt5_cost_stress(short_panel, live=True)
    with pytest.raises(PermissionError):
        run_mt5_purged_walk_forward(short_panel, live=True)
    with pytest.raises(PermissionError):
        compute_mt5_cscv_pbo(short_panel, live=True)
    with pytest.raises(PermissionError):
        run_mt5_capacity_scaling(sim, live=True)
    with pytest.raises(PermissionError):
        run_mt5_seven_crisis_stress(live=True)
    with pytest.raises(PermissionError):
        build_mt5_macro_summary(short_panel, live=True)
    with pytest.raises(PermissionError):
        load_mt5_panel_from_disk(tmp_path, live=True)


# ---------------------------------------------------------------------------
# 3. 28-Instrument IC Markets Raw Spread Catalog & No-Mid-Fill Mechanics
# ---------------------------------------------------------------------------
def test_instrument_catalog_28_proxies_and_ic_markets_raw_commission() -> None:
    expected_etfs = {
        "FXE", "FXY", "UUP",
        "GLD", "SLV", "USO", "UNG", "CPER",
        "SPY", "QQQ", "IWM", "EWJ", "EFA", "EEM", "FXI",
        "TLT", "IEF", "SHY", "HYG", "LQD", "TIP", "VNQ",
        "DBA", "DBB", "DBE", "CORN", "SOYB", "WEAT",
    }
    assert len(MT5_INSTRUMENT_CATALOG) == 28
    assert set(MT5_INSTRUMENT_CATALOG.keys()) == expected_etfs
    assert set(ALL_ETF_SYMBOLS) == expected_etfs

    # Check key ETF <-> MT5 mappings & FXY inversion
    assert resolve_instrument_spec("FXE").mt5_symbol == "EURUSD"
    assert resolve_instrument_spec("EURUSD").etf_symbol == "FXE"
    assert resolve_instrument_spec("FXY").mt5_symbol == "USDJPY"
    assert resolve_instrument_spec("FXY").inverted_proxy is True
    assert resolve_instrument_spec("UUP").mt5_symbol == "DXY"
    assert resolve_instrument_spec("GLD").mt5_symbol == "XAUUSD"
    assert resolve_instrument_spec("SLV").mt5_symbol == "XAGUSD"
    assert resolve_instrument_spec("USO").mt5_symbol == "WTI"
    assert resolve_instrument_spec("UNG").mt5_symbol == "NATGAS"
    assert resolve_instrument_spec("CPER").mt5_symbol == "COPPER"
    assert resolve_instrument_spec("SPY").mt5_symbol == "US500"
    assert resolve_instrument_spec("QQQ").mt5_symbol == "USTEC"
    assert resolve_instrument_spec("IWM").mt5_symbol == "US2000"
    assert resolve_instrument_spec("EWJ").mt5_symbol == "JP225"
    assert resolve_instrument_spec("TLT").mt5_symbol == "US20Y"
    assert resolve_instrument_spec("IEF").mt5_symbol == "US7_10Y"

    # IC Markets Raw Spread commission: $7/lot RT = 0.7 bp (0.35 bp per side)
    assert IC_MARKETS_RAW_COMMISSION_USD_PER_LOT_RT == pytest.approx(7.0)
    assert IC_MARKETS_RAW_COMMISSION_RT_BP == pytest.approx(0.70)
    assert IC_MARKETS_RAW_COMMISSION_SIDE_BP == pytest.approx(0.35)

    # Every instrument must have strictly positive half-spread, positive commission, and unverified flag
    for sym, spec in MT5_INSTRUMENT_CATALOG.items():
        assert spec.half_spread_bp > 0.0, f"{sym} must not simulate mid fills"
        assert spec.commission_rt_bp == pytest.approx(0.70)
        assert spec.slippage_bp > 0.0
        assert spec.fee_schedule_verified is False

    # Per-class spread ordering sanity: EURUSD tightest, Ags/UNG wider
    assert MT5_INSTRUMENT_CATALOG["FXE"].half_spread_bp < MT5_INSTRUMENT_CATALOG["GLD"].half_spread_bp
    assert MT5_INSTRUMENT_CATALOG["SPY"].half_spread_bp < MT5_INSTRUMENT_CATALOG["UNG"].half_spread_bp
    assert MT5_INSTRUMENT_CATALOG["FXE"].half_spread_bp < MT5_INSTRUMENT_CATALOG["WEAT"].half_spread_bp


# ---------------------------------------------------------------------------
# 4. Daily Overnight Swap & Triple-Wednesday Swap Verification
# ---------------------------------------------------------------------------
def test_triple_wednesday_swap_clock_and_simulator_accounting() -> None:
    assert TRIPLE_SWAP_WEEKDAY == 2
    # 2025-01-06 is Monday .. 2025-01-12 is Sunday
    assert swap_nights_for_date("2025-01-06") == 1  # Mon
    assert swap_nights_for_date("2025-01-07") == 1  # Tue
    assert swap_nights_for_date("2025-01-08") == 3  # Wed (TRIPLE SWAP!)
    assert swap_nights_for_date("2025-01-09") == 1  # Thu
    assert swap_nights_for_date("2025-01-10") == 1  # Fri
    assert swap_nights_for_date("2025-01-11") == 0  # Sat
    assert swap_nights_for_date("2025-01-12") == 0  # Sun
    # Weekly total nights must equal exactly 7
    weekly_nights = sum(swap_nights_for_date(f"2025-01-{day:02d}") for day in range(6, 13))
    assert weekly_nights == 7

    # Construct flat-price panel so swap P&L on Wednesday is isolated and verified to be 3x Tuesday!
    panel = build_mt5_fixture_panel(n_days=90, seed=42, symbols=("SPY", "TLT", "GLD", "UUP", "FXE", "FXY"))
    sim_on = simulate_mt5_macro_engine(panel, Mt5MacroConfig(enable_swap_carry=True))
    sim_off = simulate_mt5_macro_engine(panel, Mt5MacroConfig(enable_swap_carry=False))

    assert sim_on["swap_accounting"]["triple_wednesday_rollovers"] >= 8
    assert sim_on["swap_accounting"]["standard_rollovers"] >= 30
    assert Decimal(sim_on["swap_accounting"]["wednesday_swap_pnl_usd"]) != Decimal("0.00")
    assert Decimal(sim_off["swap_accounting"]["total_swap_pnl_usd"]) == Decimal("0.00")
    assert all(r == 0.0 for r in sim_off["daily_swap_returns"])

    # Verify on a specific Wednesday bar where held weights are non-zero that swap_ret equals exactly 3 nights
    wed_checked = 0
    for t in range(30, len(panel.dates)):
        d = datetime.fromisoformat(panel.dates[t]).date()
        if d.weekday() == 2:
            held = sim_on["executed_weights_history"][t - 1]
            expected_swap = 0.0
            for sym, w in held.items():
                if abs(w) <= 1e-12:
                    continue
                sp = MT5_INSTRUMENT_CATALOG[sym]
                rate = sp.swap_long_ann if w > 0.0 else sp.swap_short_ann
                expected_swap += abs(w) * (rate / 365.0) * 3.0
            if abs(expected_swap) > 1e-9:
                assert sim_on["daily_swap_returns"][t] == pytest.approx(expected_swap, rel=1e-4, abs=1e-6)
                wed_checked += 1
    assert wed_checked >= 5


# ---------------------------------------------------------------------------
# 5. 24/5 Weekend Gap Guard (`Fri 21:00 UTC -> Sun 22:00 UTC`)
# ---------------------------------------------------------------------------
def test_weekend_gap_guard_exact_boundaries_and_simulator_freeze() -> None:
    # 2025-01-10 is Friday, 2025-01-11 Saturday, 2025-01-12 Sunday, 2025-01-13 Monday
    assert classify_mt5_session("2025-01-10T20:59:00Z") == SESSION_MARKET_OPEN
    assert classify_mt5_session("2025-01-10T21:00:00Z") == SESSION_WEEKEND_CLOSED
    assert classify_mt5_session("2025-01-11T12:00:00Z") == SESSION_WEEKEND_CLOSED
    assert classify_mt5_session("2025-01-12T21:59:59Z") == SESSION_WEEKEND_CLOSED
    assert classify_mt5_session("2025-01-12T22:00:00Z") == SESSION_SUNDAY_REOPEN
    assert classify_mt5_session("2025-01-13T00:00:00Z") == SESSION_MARKET_OPEN

    # Weekend closed blocks new entry, holds current weight
    dec_block = evaluate_mt5_weekend_guard("2025-01-10T21:30:00Z", proposed_weight=0.15, current_weight=0.05)
    assert dec_block.entry_freeze is True
    assert dec_block.approved is False
    assert dec_block.reason == "WEEKEND_ENTRY_FREEZE"
    assert dec_block.effective_weight == pytest.approx(0.05)
    assert dec_block.gap_slippage_mult == pytest.approx(2.5)

    # Risk reduction during weekend closed is NEVER blocked (GROUND_TRUTH §0.1)
    dec_red = evaluate_mt5_weekend_guard("2025-01-11T15:00:00Z", proposed_weight=0.02, current_weight=0.10)
    assert dec_red.approved is True
    assert dec_red.reason == "WEEKEND_RISK_REDUCTION_ALLOWED"
    assert dec_red.effective_weight == pytest.approx(0.02)
    assert dec_red.gap_slippage_mult == pytest.approx(2.5)

    # Sunday reopen applies elevated gap slippage multiplier
    dec_reopen = evaluate_mt5_weekend_guard("2025-01-12T22:15:00Z", proposed_weight=0.10, current_weight=0.0)
    assert dec_reopen.approved is True
    assert dec_reopen.session == SESSION_SUNDAY_REOPEN
    assert dec_reopen.gap_slippage_mult == pytest.approx(1.75)

    # Missing / unparseable / NaN inputs fail closed to 0.0
    assert evaluate_mt5_weekend_guard(None, 0.10).reason == "UNKNOWN_TIMESTAMP"
    assert evaluate_mt5_weekend_guard("not-a-date", 0.10).reason == "UNKNOWN_TIMESTAMP"
    assert evaluate_mt5_weekend_guard("2025-01-13T10:00:00Z", float("nan")).reason == "INVALID_WEIGHT"
    assert evaluate_mt5_weekend_guard("2025-01-13T10:00:00Z", float("nan")).effective_weight == 0.0

    # Simulator test: inject a Saturday decision_ts_utc bar -> must increment weekend_entry_blocks
    base = build_mt5_fixture_panel(n_days=70, seed=99, symbols=("SPY", "TLT", "GLD", "UUP", "FXE", "FXY"))
    mod_bars = {}
    for sym in base.symbols:
        seq = list(base.bars[sym])
        b = seq[45]
        assert b is not None
        seq[45] = Mt5DailyBar(
            bar_date=b.bar_date,
            open=b.open,
            high=b.high,
            low=b.low,
            close=b.close,
            volume=b.volume,
            decision_ts_utc="2025-01-11T14:00:00Z",  # Saturday UTC -> entry freeze!
        )
        mod_bars[sym] = tuple(seq)
    sat_panel = Mt5MarketPanel(dates=base.dates, bars=mod_bars, symbols=base.symbols)
    sim = simulate_mt5_macro_engine(sat_panel, Mt5MacroConfig(trend_rebalance_deadband=0.0, carry_rebalance_deadband=0.0))
    assert sim["weekend_guard"]["weekend_entry_blocks"] >= 1
    assert sim["weekend_guard"]["weekend_gap_rebalances"] >= 1
    assert Decimal(sim["weekend_guard"]["weekend_gap_slippage_extra_usd"]) > Decimal("0.00")


# ---------------------------------------------------------------------------
# 6. Retail (1:30) vs Pro (1:100) Margin Schedule, Margin Call (100%) & Stop-Out (50%)
# ---------------------------------------------------------------------------
def test_margin_schedule_retail_vs_pro_and_stop_out_forced_liquidation() -> None:
    retail = Mt5MarginSchedule(tier=MARGIN_TIER_RETAIL)
    pro = Mt5MarginSchedule(tier=MARGIN_TIER_PRO)

    assert retail.max_leverage == 30.0
    assert pro.max_leverage == 100.0
    assert retail.margin_call_pct == DEFAULT_MARGIN_CALL_PCT == 100.0
    assert retail.stop_out_pct == DEFAULT_STOP_OUT_PCT == 50.0

    # Exact retail rates: 3.33% FX, 5% Gold, 10% Energy/Indices
    assert retail.margin_rate_for("FXE") == pytest.approx(RETAIL_FX_MARGIN_RATE, rel=1e-6)
    assert retail.margin_rate_for("GLD") == pytest.approx(RETAIL_GOLD_MARGIN_RATE, rel=1e-6)
    assert retail.margin_rate_for("USO") == pytest.approx(RETAIL_OTHER_MARGIN_RATE, rel=1e-6)
    assert retail.margin_rate_for("SPY") == pytest.approx(RETAIL_OTHER_MARGIN_RATE, rel=1e-6)

    # Pro rates: 1% FX/Gold, 2% Energy/Indices
    assert pro.margin_rate_for("FXE") == pytest.approx(PRO_FX_GOLD_MARGIN_RATE, rel=1e-6)
    assert pro.margin_rate_for("GLD") == pytest.approx(PRO_FX_GOLD_MARGIN_RATE, rel=1e-6)
    assert pro.margin_rate_for("SPY") == pytest.approx(PRO_OTHER_MARGIN_RATE, rel=1e-6)

    # Standalone margin call (ML = 80% <= 100%, > 50%) vs stop-out (ML = 45% <= 50%)
    # Position: $1,000,000 SPY -> retail used margin = $100,000
    st_ok = evaluate_mt5_margin_state(200_000.0, {"SPY": 1_000_000.0}, retail)
    assert st_ok.status == "OK" and st_ok.margin_level_pct == pytest.approx(200.0)
    assert st_ok.margin_call_triggered is False and st_ok.stop_out_triggered is False

    st_mc = evaluate_mt5_margin_state(80_000.0, {"SPY": 1_000_000.0}, retail)
    assert st_mc.status == "MARGIN_CALL" and st_mc.margin_level_pct == pytest.approx(80.0)
    assert st_mc.margin_call_triggered is True and st_mc.stop_out_triggered is False

    st_so = evaluate_mt5_margin_state(45_000.0, {"SPY": 1_000_000.0}, retail)
    assert st_so.status == "STOP_OUT" and st_so.margin_level_pct == pytest.approx(45.0)
    assert st_so.margin_call_triggered is True and st_so.stop_out_triggered is True

    # Same $1,000,000 SPY on Pro account uses only $20,000 margin -> $45,000 equity is healthy (225%)
    st_pro = evaluate_mt5_margin_state(45_000.0, {"SPY": 1_000_000.0}, pro)
    assert st_pro.status == "OK" and st_pro.margin_level_pct == pytest.approx(225.0)

    # Simulator end-to-end STOP-OUT verification under extreme leveraged crash:
    # Build an upward-trending SPY/QQQ series that violently crashes -14% in one day at bar 45
    dates = build_mt5_fixture_panel(n_days=60, seed=11, symbols=("SPY", "QQQ")).dates
    spy_bars: List[Mt5DailyBar] = []
    qqq_bars: List[Mt5DailyBar] = []
    px_s, px_q = 400.0, 350.0
    for t, ds in enumerate(dates):
        if t == 45:
            # Violent one-day gap crash -> wipes leveraged equity below 50% stop-out!
            px_s *= 0.84
            px_q *= 0.84
        else:
            px_s *= 1.0035
            px_q *= 1.0038
        spy_bars.append(Mt5DailyBar(ds, px_s, px_s * 1.002, px_s * 0.998, px_s, 1e7))
        qqq_bars.append(Mt5DailyBar(ds, px_q, px_q * 1.002, px_q * 0.998, px_q, 1e7))
    crash_panel = Mt5MarketPanel(dates=dates, bars={"SPY": tuple(spy_bars), "QQQ": tuple(qqq_bars)}, symbols=("SPY", "QQQ"))
    lev_cfg = Mt5MacroConfig(
        margin_tier=MARGIN_TIER_RETAIL,
        enable_ts_trend=True,
        enable_carry_macro=False,
        enable_risk_parity=False,
        enable_crisis_safe_haven=False,
        trend_target_vol=1.80,
        trend_max_gross=8.5,
        max_instrument_weight=4.5,
        max_gross_leverage=8.5,
        max_margin_utilization=0.95,
        enforce_pretrade_margin_cap=False,
    )
    sim_so = simulate_mt5_macro_engine(crash_panel, lev_cfg)
    assert sim_so["margin"]["stop_out_events"] >= 1
    assert Decimal(sim_so["margin"]["forced_liquidation_notional_usd"]) > Decimal("0.00")
    # On the stop-out bar (t=45), executed weights must be forced flat to 0.0!
    assert sim_so["executed_weights_history"][45]["SPY"] == 0.0
    assert sim_so["executed_weights_history"][45]["QQQ"] == 0.0
    # Even through stop-out, exact Decimal NAV conservation MUST hold to $0.00!
    assert verify_decimal_nav_conservation(sim_so) == Decimal("0.00")


# ---------------------------------------------------------------------------
# 7. Exact Decimal (`ROUND_HALF_UP`) Conservation Across All Regimes
# ---------------------------------------------------------------------------
def test_exact_decimal_nav_conservation_zero_residual(fixture_panel: Mt5MarketPanel) -> None:
    for cfg in (
        Mt5MacroConfig(cost_mult=1.0, margin_tier=MARGIN_TIER_RETAIL),
        Mt5MacroConfig(cost_mult=3.0, margin_tier=MARGIN_TIER_PRO),
        Mt5MacroConfig(cost_mult=0.0, enable_swap_carry=False),
        Mt5MacroConfig(initial_capital_usd=123_456.78, cost_mult=1.5),
    ):
        sim = simulate_mt5_macro_engine(fixture_panel, cfg)
        acc = sim["nav_accounting"]
        assert acc["rounding_mode"] == "ROUND_HALF_UP"
        assert acc["conservation_exact"] is True
        assert acc["conservation_residual_usd"] == "0.00"
        assert verify_decimal_nav_conservation(sim) == Decimal("0.00")


# ---------------------------------------------------------------------------
# 8. Individual Sleeve Mechanics (Deadband, Carry, Risk Parity, Crisis Safe Haven)
# ---------------------------------------------------------------------------
def test_ts_trend_20pct_deadband_reduces_turnover(short_panel: Mt5MarketPanel) -> None:
    cfg_db = Mt5MacroConfig(
        enable_ts_trend=True, enable_carry_macro=False, enable_risk_parity=False, enable_crisis_safe_haven=False,
        trend_rebalance_deadband=0.20,
    )
    cfg_no_db = Mt5MacroConfig(
        enable_ts_trend=True, enable_carry_macro=False, enable_risk_parity=False, enable_crisis_safe_haven=False,
        trend_rebalance_deadband=0.0,
    )
    sim_db = simulate_mt5_macro_engine(short_panel, cfg_db)
    sim_no = simulate_mt5_macro_engine(short_panel, cfg_no_db)

    assert sim_db["deadband_stats"]["trend_deadband_holds"] > 0
    assert sim_db["deadband_stats"]["trend_deadband_skip_ratio"] > 0.25
    assert sim_db["execution_stats"]["total_turnover"] < sim_no["execution_stats"]["total_turnover"] * 0.85


def test_carry_risk_parity_and_crisis_safe_haven_mechanics(short_panel: Mt5MarketPanel) -> None:
    # Carry sleeve: long positive carry (HYG, UUP, SHY) and short negative roll/carry (UNG, FXY)
    sim_carry = simulate_mt5_macro_engine(
        short_panel,
        Mt5MacroConfig(enable_ts_trend=False, enable_carry_macro=True, enable_risk_parity=False, enable_crisis_safe_haven=False),
    )
    w_last = sim_carry["executed_weights_history"][-1]
    assert w_last["HYG"] > 0.0
    assert w_last["UUP"] > 0.0
    assert w_last["UNG"] < 0.0
    assert w_last["FXY"] < 0.0

    # Risk Parity sleeve: strictly limited to RISK_PARITY_CORE_SYMBOLS and long-only
    sim_rp = simulate_mt5_macro_engine(
        short_panel,
        Mt5MacroConfig(enable_ts_trend=False, enable_carry_macro=False, enable_risk_parity=True, enable_crisis_safe_haven=False),
    )
    w_rp = sim_rp["executed_weights_history"][-1]
    core_set = set(RISK_PARITY_CORE_SYMBOLS)
    for sym, w in w_rp.items():
        if sym in core_set:
            assert w > 0.0
        else:
            assert w == 0.0

    # Crisis Safe Haven: strictly limited to SAFE_HAVEN_SYMBOLS; ramps sharply when SPY crashes & vol spikes
    dates = build_mt5_fixture_panel(n_days=140, seed=55, symbols=("SPY", "GLD", "TLT", "UUP", "SHY")).dates
    bars: Dict[str, List[Mt5DailyBar]] = {s: [] for s in ("SPY", "GLD", "TLT", "UUP", "SHY")}
    px = {"SPY": 450.0, "GLD": 200.0, "TLT": 95.0, "UUP": 28.0, "SHY": 82.0}
    for t, ds in enumerate(dates):
        if t < 80:
            # Calm bull market in SPY
            spy_r = 0.0012 if t % 2 == 0 else 0.0005
            gld_r, tlt_r, uup_r, shy_r = 0.0002, 0.0001, 0.0001, 0.0001
        else:
            # Acute macro selloff + realized vol spike in SPY
            spy_r = -0.028 if t % 2 == 0 else 0.012
            gld_r, tlt_r, uup_r, shy_r = 0.004, 0.005, 0.002, 0.0003
        for s, r in (("SPY", spy_r), ("GLD", gld_r), ("TLT", tlt_r), ("UUP", uup_r), ("SHY", shy_r)):
            px[s] *= math.exp(r)
            bars[s].append(Mt5DailyBar(ds, px[s], px[s] * 1.003, px[s] * 0.997, px[s], 1e6))
    stress_panel = Mt5MarketPanel(
        dates=dates,
        bars={s: tuple(v) for s, v in bars.items()},
        symbols=("SPY", "GLD", "TLT", "UUP", "SHY"),
    )
    sim_sh = simulate_mt5_macro_engine(
        stress_panel,
        Mt5MacroConfig(enable_ts_trend=False, enable_carry_macro=False, enable_risk_parity=False, enable_crisis_safe_haven=True),
    )
    calm_gross = sum(abs(sim_sh["executed_weights_history"][70][s]) for s in SAFE_HAVEN_SYMBOLS)
    crisis_gross = sum(abs(sim_sh["executed_weights_history"][120][s]) for s in SAFE_HAVEN_SYMBOLS)
    assert sim_sh["executed_weights_history"][120]["SPY"] == 0.0
    assert sim_sh["stress_intensity_history"][120] > sim_sh["stress_intensity_history"][70] + 0.40
    assert crisis_gross > calm_gross * 4.0


# ---------------------------------------------------------------------------
# 9. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def test_lookahead_shuffling_invariance_and_null_control(fixture_panel: Mt5MarketPanel) -> None:
    audit = verify_mt5_lookahead_invariance(fixture_panel, cutoff_idx=360, seed=20261123)
    assert audit["prefix_invariant"] is True
    assert audit["prefix_sha256_16_base"] == audit["prefix_sha256_16_mutated"]
    assert len(audit["prefix_sha256_16_base"]) == 16
    assert audit["simulator_mismatches"] == 0
    for sl in ALL_SLEEVES:
        assert audit["sleeve_mismatches"][sl] == 0
    assert audit["null_control_passed"] is True
    assert audit["null_control_sharpe"] < 0.75
    assert audit["passed"] is True


# ---------------------------------------------------------------------------
# 10. NaN / Inf / Non-Positive Price & Non-Monotonic Date Fail-Closed
# ---------------------------------------------------------------------------
def test_nan_inf_negative_price_and_non_monotonic_dates_fail_closed(short_panel: Mt5MarketPanel) -> None:
    # Corrupt bars with NaN, +Inf, negative close, and zero close across multiple symbols
    corrupted: Dict[str, List[Mt5DailyBar | None]] = {s: list(short_panel.bars[s]) for s in short_panel.symbols}
    b40 = corrupted["SPY"][40]
    b41 = corrupted["GLD"][41]
    b42 = corrupted["FXE"][42]
    b43 = corrupted["USO"][43]
    assert b40 and b41 and b42 and b43
    corrupted["SPY"][40] = Mt5DailyBar(b40.bar_date, b40.open, b40.high, b40.low, float("nan"), b40.volume)
    corrupted["GLD"][41] = Mt5DailyBar(b41.bar_date, b41.open, b41.high, b41.low, float("inf"), b41.volume)
    corrupted["FXE"][42] = Mt5DailyBar(b42.bar_date, b42.open, b42.high, b42.low, -5.0, b42.volume)
    corrupted["USO"][43] = Mt5DailyBar(b43.bar_date, b43.open, b43.high, b43.low, 0.0, b43.volume)

    dirty_panel = Mt5MarketPanel(
        dates=short_panel.dates,
        bars={s: tuple(v) for s, v in corrupted.items()},
        symbols=short_panel.symbols,
    )
    sim = simulate_mt5_macro_engine(dirty_panel)
    assert sim["execution_stats"]["invalid_price_fail_closed_count"] == 4
    # Corrupted instruments MUST immediately fail closed to 0.0 on those bars!
    assert sim["executed_weights_history"][40]["SPY"] == 0.0
    assert sim["executed_weights_history"][41]["GLD"] == 0.0
    assert sim["executed_weights_history"][42]["FXE"] == 0.0
    assert sim["executed_weights_history"][43]["USO"] == 0.0
    # Zero NaN/Inf leak anywhere in output & strict JSON succeeds!
    assert all(math.isfinite(x) for x in sim["daily_net_returns"])
    assert verify_decimal_nav_conservation(sim) == Decimal("0.00")
    encoded = dumps_strict_json(sim)
    assert "NaN" not in encoded and "Infinity" not in encoded

    # Non-monotonic dates must raise ValueError
    bad_dates = list(short_panel.dates)
    bad_dates[10], bad_dates[11] = bad_dates[11], bad_dates[10]
    bad_panel = Mt5MarketPanel(dates=tuple(bad_dates), bars=short_panel.bars, symbols=short_panel.symbols)
    with pytest.raises(ValueError, match="monotonic"):
        simulate_mt5_macro_engine(bad_panel)


# ---------------------------------------------------------------------------
# 11. Cost Stress Ladder (1.0x / 1.5x / 2.0x / 3.0x) & Cost Breakeven
# ---------------------------------------------------------------------------
def test_cost_stress_ladder_monotonicity_and_breakeven(fixture_panel: Mt5MarketPanel) -> None:
    cs = run_mt5_cost_stress(fixture_panel)
    assert cs["multipliers"] == list(DEFAULT_COST_MULTIPLIERS)
    rows = cs["results"]
    assert len(rows) == 4
    # Net return and Sharpe must degrade monotonically as cost_mult increases 1.0x -> 3.0x
    for i in range(len(rows) - 1):
        assert rows[i]["annual_net_return"] >= rows[i + 1]["annual_net_return"]
        assert rows[i]["net_sharpe"] >= rows[i + 1]["net_sharpe"]
        assert Decimal(rows[i]["total_cost_usd"]) <= Decimal(rows[i + 1]["total_cost_usd"])
    assert cs["passes_2x_positive_return"] is True
    assert cs["cost_breakeven_mult"] > 2.0


# ---------------------------------------------------------------------------
# 12. 7-Crisis Shock Replay (`2020-03` .. `2025-10`)
# ---------------------------------------------------------------------------
def test_seven_crisis_macro_crypto_shock_replay() -> None:
    cr = run_mt5_seven_crisis_stress()
    assert cr["total_scenarios"] == 7
    ids = [s["scenario_id"] for s in cr["scenarios"]]
    assert ids == [
        "black_thursday_2020",
        "may_2021_liquidation_crash",
        "luna_ust_contagion_2022",
        "ftx_venue_insolvency_2022",
        "usdc_depeg_2023",
        "yen_carry_shock_2024",
        "hl_adl_cascade_2025",
    ]
    assert cr["survived_count"] == 7
    assert cr["insolvency_count"] == 0
    assert cr["worst_guarded_drawdown"] < 0.25
    # Verify guarded 4-sleeve book dramatically outperforms unguarded risk-on book in 2020-03 COVID crash
    covid = cr["scenarios"][0]
    assert covid["guarded_drawdown"] < covid["unguarded_drawdown"]
    assert covid["safe_haven_offset_return"] > 0.0


# ---------------------------------------------------------------------------
# 13. Purged Walk-Forward OOS (`purge=5, embargo=5`)
# ---------------------------------------------------------------------------
def test_purged_walk_forward_oos(fixture_panel: Mt5MarketPanel) -> None:
    wf = run_mt5_purged_walk_forward(fixture_panel, n_folds=4, purge_bars=5, embargo_bars=5)
    assert wf["n_folds"] == 4
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    assert wf["total_oos_days"] >= 200
    # Verify strictly chronological non-overlapping folds with purge/embargo gaps
    folds = wf["folds"]
    for i in range(len(folds) - 1):
        assert folds[i]["train_end_date"] < folds[i]["oos_start_date"]
        assert folds[i]["oos_end_date"] < folds[i + 1]["oos_start_date"]
    assert wf["oos_net_metrics"]["sharpe"] > 0.30


# ---------------------------------------------------------------------------
# 14. CSCV PBO & DSR (`N=320`, `FIRM_SR_SD=0.91`)
# ---------------------------------------------------------------------------
def test_cscv_pbo_and_dsr_discipline(fixture_panel: Mt5MarketPanel) -> None:
    sim = simulate_mt5_macro_engine(fixture_panel)
    dsr_res = compute_mt5_psr_dsr(sim["daily_net_returns"], n_trials=FIRM_REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD)
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)
    assert 0.0 <= dsr_res["psr"] <= 1.0
    assert 0.0 <= dsr_res["dsr"] <= 1.0
    assert dsr_res["expected_max_sharpe_ann"] > 1.0
    # Monotonicity: more trials -> higher hurdle -> lower or equal DSR
    dsr_1 = compute_mt5_psr_dsr(sim["daily_net_returns"], n_trials=1, firm_sr_sd=FIRM_SR_SD)
    assert dsr_res["dsr"] <= dsr_1["dsr"]

    pbo = compute_mt5_cscv_pbo(fixture_panel, n_blocks=8)
    assert pbo["n_blocks"] == 8
    assert pbo["n_cscv_splits"] == 70  # C(8, 4) == 70
    assert 0.0 <= pbo["pbo"] < 0.50
    assert pbo["candidate_count"] == 6


# ---------------------------------------------------------------------------
# 15. Almgren-Chriss Capacity Scaling (`$100k -> $250M`) & Meucci ENB
# ---------------------------------------------------------------------------
def test_almgren_chriss_capacity_scaling_and_meucci_enb(fixture_panel: Mt5MarketPanel) -> None:
    sim = simulate_mt5_macro_engine(fixture_panel)

    # Meucci ENB across 4 orthogonal sleeves must show genuine diversification (> 1.5 and <= 4.0)
    enb = sim["meucci_enb"]
    assert enb["sleeve_count"] == 4
    assert 1.5 < enb["effective_num_bets"] <= 4.0
    assert 0.0 <= enb["max_pairwise_corr"] <= 1.0

    # Standalone Meucci ENB mathematical identity check: 4 identical streams -> ENB == 1.0
    ident = [0.01, -0.02, 0.015, -0.005, 0.02, -0.01]
    enb_id = compute_meucci_enb({"a": ident, "b": ident, "c": ident, "d": ident})
    assert enb_id["effective_num_bets"] == pytest.approx(1.0, abs=1e-4)

    # Capacity scaling across $100k -> $250M
    cap = run_mt5_capacity_scaling(sim)
    assert [p["aum_usd"] for p in cap["points"]] == list(DEFAULT_AUM_TIERS_USD)
    assert cap["impact_y_temp"] == pytest.approx(0.50)
    assert cap["impact_y_perm"] == pytest.approx(0.20)
    assert cap["impact_y_total"] == pytest.approx(0.70)
    # Impact must rise and net Sharpe must decay monotonically with AUM
    pts = cap["points"]
    for i in range(len(pts) - 1):
        assert pts[i]["impact_bp"] <= pts[i + 1]["impact_bp"]
        assert pts[i]["net_sharpe"] >= pts[i + 1]["net_sharpe"]
    assert cap["breakeven_aum_usd"] >= 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]


# ---------------------------------------------------------------------------
# 16. Isolated Pure-Stdlib Disk CSV Loader (`data/etf` & `data/etf_live`)
# ---------------------------------------------------------------------------
def test_disk_csv_loader_splicing_closed_bar_and_end_to_end_sim(tmp_path: Path) -> None:
    etf_dir = tmp_path / "data" / "etf"
    live_dir = tmp_path / "data" / "etf_live"
    etf_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)

    # Generate 65 business days of synthetic CSVs for 6 symbols across asset classes
    sample_syms = ("SPY", "TLT", "GLD", "UUP", "FXE", "FXY")
    fp = build_mt5_fixture_panel(n_days=65, seed=777, symbols=sample_syms)

    for sym in sample_syms:
        bars = fp.bars[sym]
        # Write first 50 bars to data/etf/<SYM>_D1.csv
        base_lines = ["time,open,high,low,close,volume"]
        for b in bars[:50]:
            assert b is not None
            base_lines.append(f"{b.bar_date},{b.open},{b.high},{b.low},{b.close},{b.volume}")
        # Add one corrupted NaN row that loader must silently skip without crashing
        base_lines.append("2023-02-15,nan,nan,nan,nan,0")
        (etf_dir / f"{sym}_D1.csv").write_text("\n".join(base_lines) + "\n", encoding="utf-8")

        # Write overlapping bars 45..64 scaled by 0.5 (dividend split adjustment test!) to data/etf_live/<SYM>_D1.csv
        live_lines = ["date,open,high,low,close,volume"]
        for b in bars[45:]:
            assert b is not None
            live_lines.append(
                f"{b.bar_date},{b.open * 0.5},{b.high * 0.5},{b.low * 0.5},{b.close * 0.5},{b.volume}"
            )
        (live_dir / f"{sym}_D1.csv").write_text("\n".join(live_lines) + "\n", encoding="utf-8")

    # Load full merged panel and verify dividend splice preserves exact close continuity!
    loaded = load_mt5_panel_from_disk(tmp_path, symbols=sample_syms, prefer_live=True)
    assert loaded.symbols == sample_syms
    assert len(loaded.dates) == 65
    assert len(loaded.files_loaded) == 12
    for sym in sample_syms:
        orig_last = fp.bars[sym][-1]
        load_last = loaded.bars[sym][-1]
        assert orig_last is not None and load_last is not None
        assert load_last.close == pytest.approx(orig_last.close, rel=1e-5)

    # Closed-bar check: setting as_of_utc to mid-day of the final bar MUST drop the still-forming final day!
    last_day = fp.dates[-1]
    loaded_closed = load_mt5_panel_from_disk(
        tmp_path,
        symbols=sample_syms,
        prefer_live=True,
        as_of_utc=f"{last_day}T12:00:00Z",
    )
    assert len(loaded_closed.dates) == 64
    assert loaded_closed.dates[-1] == fp.dates[-2]

    # Run full simulation on loaded disk panel cleanly
    sim = simulate_mt5_macro_engine(loaded)
    assert sim["n_bars"] == 65
    assert verify_decimal_nav_conservation(sim) == Decimal("0.00")

    # Missing directory raises clean FileNotFoundError
    with pytest.raises(FileNotFoundError):
        load_mt5_panel_from_disk(tmp_path / "nonexistent_dir")


# ---------------------------------------------------------------------------
# 17. Strict RFC-8259 JSON & End-to-End `build_mt5_macro_summary()`
# ---------------------------------------------------------------------------
def test_strict_json_guards_and_full_summary_report_determinism(
    fixture_panel: Mt5MarketPanel, short_panel: Mt5MarketPanel
) -> None:
    # Reject NaN / Inf floats and Decimals; normalize -0.0 -> 0.0
    assert to_json_safe(-0.0) == 0.0
    assert math.copysign(1.0, to_json_safe(-0.0)) > 0.0
    assert dumps_strict_json({"z": -0.0, "a": Decimal("1.25")}) == '{"a":1.25,"z":0.0}'

    for bad in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError):
            dumps_strict_json({"bad": bad})

    # Full institutional summary build on 3-year panel + bit-for-bit determinism check
    s1 = build_mt5_macro_summary(fixture_panel)
    sd1 = build_mt5_macro_summary(short_panel)
    sd2 = build_mt5_macro_summary(short_panel)

    assert sd1["report_sha256"] == sd2["report_sha256"]
    assert len(s1["report_sha256"]) == 64
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["catalog_size"] == 28
    assert s1["instrument_count"] == 28
    assert s1["benchmark"]["nav_accounting"]["conservation_residual_usd"] == "0.00"
    assert s1["lookahead_shuffling_audit"]["passed"] is True
    assert s1["seven_crisis_stress"]["survived_count"] == 7
    assert s1["dsr_and_pbo"]["high_sharpe_skepticism_flag"] is False
    assert s1["benchmark"]["net_metrics"]["var_95"] <= s1["benchmark"]["net_metrics"]["cvar_95"]
    assert s1["benchmark"]["net_metrics"]["var_99"] <= s1["benchmark"]["net_metrics"]["cvar_99"]

    # Round-trip strict RFC-8259 JSON parse
    raw_json = dumps_strict_json(s1)
    parsed = json.loads(raw_json)
    assert parsed["report_sha256"] == s1["report_sha256"]


# ---------------------------------------------------------------------------
# 18. Tail Risk & VaR/CVaR Invariants + Input Validation Edge Cases
# ---------------------------------------------------------------------------
def test_var_cvar_monotonicity_and_config_validation(short_panel: Mt5MarketPanel) -> None:
    sim = simulate_mt5_macro_engine(short_panel)
    nm = sim["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-12
    assert nm["var_99"] <= nm["cvar_99"] + 1e-12
    assert nm["var_95"] <= nm["var_99"] + 1e-12
    assert nm["cvar_95"] <= nm["cvar_99"] + 1e-12
    assert 0.0 <= nm["max_drawdown"] <= 1.0

    # Invalid configs must fail closed with ValueError
    with pytest.raises(ValueError):
        Mt5MacroConfig(margin_tier="unknown")
    with pytest.raises(ValueError):
        Mt5MacroConfig(margin_call_pct=50.0, stop_out_pct=60.0)
    with pytest.raises(ValueError):
        Mt5MacroConfig(enable_ts_trend=False, enable_carry_macro=False, enable_risk_parity=False, enable_crisis_safe_haven=False)
    with pytest.raises(ValueError):
        Mt5MacroConfig(trend_fast_window=60, trend_mid_window=30, trend_slow_window=120)
    with pytest.raises(ValueError):
        Mt5MacroConfig(cost_mult=-1.0)
    with pytest.raises(ValueError):
        Mt5MacroConfig(weekend_gap_slippage_mult=0.5)


# ---------------------------------------------------------------------------
# 19. Adversarial Audit W17-A Regressions (Point-in-Time Splice, Ffill Exec, Synthetic Stress)
# ---------------------------------------------------------------------------
def test_w17a_point_in_time_etf_splice_never_rewrites_or_deletes_past_and_rejects_unanchored(
    tmp_path: Path,
) -> None:
    etf_dir = tmp_path / "data" / "etf"
    live_dir = tmp_path / "data" / "etf_live"
    etf_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)

    fp = build_mt5_fixture_panel(n_days=35, seed=31415, symbols=("SPY", "GLD"))
    spy_bars = fp.bars["SPY"]
    gld_bars = fp.bars["GLD"]

    # Base SPY has days 0..19; Live SPY has days 15..29 scaled by 0.5 (verified overlap ratio k=2.0)
    base_spy_lines = ["time,open,high,low,close,volume"]
    for b in spy_bars[:20]:
        assert b is not None
        base_spy_lines.append(f"{b.bar_date},{b.open},{b.high},{b.low},{b.close},{b.volume}")
    (etf_dir / "SPY_D1.csv").write_text("\n".join(base_spy_lines) + "\n", encoding="utf-8")

    live_spy_lines = ["date,open,high,low,close,volume"]
    for b in spy_bars[15:30]:
        assert b is not None
        live_spy_lines.append(
            f"{b.bar_date},{b.open * 0.5},{b.high * 0.5},{b.low * 0.5},{b.close * 0.5},{b.volume}"
        )
    (live_dir / "SPY_D1.csv").write_text("\n".join(live_spy_lines) + "\n", encoding="utf-8")

    # Panel BEFORE future day-30 base/live rows arrive
    panel_before = load_mt5_panel_from_disk(tmp_path, symbols=("SPY",), prefer_live=True)
    assert len(panel_before.dates) == 30
    before_closes = [b.close if b is not None else None for b in panel_before.bars["SPY"]]

    # Now append a FUTURE day-30 base row AND a day-30 live row with a DIFFERENT split ratio (0.25 -> k=4.0)!
    b30 = spy_bars[30]
    assert b30 is not None
    base_spy_lines.append(f"{b30.bar_date},{b30.open},{b30.high},{b30.low},{b30.close},{b30.volume}")
    (etf_dir / "SPY_D1.csv").write_text("\n".join(base_spy_lines) + "\n", encoding="utf-8")
    live_spy_lines.append(
        f"{b30.bar_date},{b30.open * 0.25},{b30.high * 0.25},{b30.low * 0.25},{b30.close * 0.25},{b30.volume}"
    )
    (live_dir / "SPY_D1.csv").write_text("\n".join(live_spy_lines) + "\n", encoding="utf-8")

    panel_after = load_mt5_panel_from_disk(tmp_path, symbols=("SPY",), prefer_live=True)
    assert len(panel_after.dates) == 31
    # Prior proxy bars 20..29 MUST NOT be deleted when future base day 30 arrives,
    # and MUST stay bit-for-bit identical (NEVER rewritten by future k=4.0)!
    for i in range(30):
        b_after = panel_after.bars["SPY"][i]
        assert b_after is not None
        assert b_after.bar_date == panel_before.dates[i]
        assert b_after.close == before_closes[i]

    # Unanchored >25% discontinuity without verified overlap ratio MUST be rejected!
    base_gld_lines = ["time,open,high,low,close,volume"]
    for b in gld_bars[:10]:
        assert b is not None
        base_gld_lines.append(f"{b.bar_date},{b.open},{b.high},{b.low},{b.close},{b.volume}")
    (etf_dir / "GLD_D1.csv").write_text("\n".join(base_gld_lines) + "\n", encoding="utf-8")

    live_gld_lines = ["date,open,high,low,close,volume"]
    for b in gld_bars[10:15]:
        assert b is not None
        # No overlap with base, and 0.5x scale -> abs(proxy/base - 1) ~ 0.50 > 0.25 -> reject!
        live_gld_lines.append(
            f"{b.bar_date},{b.open * 0.5},{b.high * 0.5},{b.low * 0.5},{b.close * 0.5},{b.volume}"
        )
    (live_dir / "GLD_D1.csv").write_text("\n".join(live_gld_lines) + "\n", encoding="utf-8")

    panel_gld = load_mt5_panel_from_disk(tmp_path, symbols=("GLD",), prefer_live=True)
    assert len(panel_gld.dates) == 10
    assert panel_gld.metadata["unanchored_proxy_rejections"] == 5


def test_w17a_forward_filled_and_zero_volume_bars_valuation_only_never_open_or_trade(
    tmp_path: Path,
) -> None:
    # Part 1: Disk loader preserves observed_bar_date, is_ffilled=True, volume=0.0 across holidays
    etf_dir = tmp_path / "data" / "etf"
    etf_dir.mkdir(parents=True)
    fp = build_mt5_fixture_panel(n_days=35, seed=909, symbols=("SPY", "EWJ"))

    spy_lines = ["time,open,high,low,close,volume"]
    ewj_lines = ["time,open,high,low,close,volume"]
    for idx, d_str in enumerate(fp.dates):
        bs = fp.bars["SPY"][idx]
        be = fp.bars["EWJ"][idx]
        assert bs is not None and be is not None
        spy_lines.append(f"{bs.bar_date},{bs.open},{bs.high},{bs.low},{bs.close},{bs.volume}")
        # Omit days 10 and 11 from EWJ (Japanese holiday) -> must be forward-filled!
        if idx not in (10, 11):
            ewj_lines.append(f"{be.bar_date},{be.open},{be.high},{be.low},{be.close},{be.volume}")
    (etf_dir / "SPY_D1.csv").write_text("\n".join(spy_lines) + "\n", encoding="utf-8")
    (etf_dir / "EWJ_D1.csv").write_text("\n".join(ewj_lines) + "\n", encoding="utf-8")

    disk_panel = load_mt5_panel_from_disk(tmp_path, symbols=("SPY", "EWJ"), prefer_live=False)
    for hol_idx in (10, 11):
        hol_bar = disk_panel.bars["EWJ"][hol_idx]
        assert hol_bar is not None
        assert hol_bar.is_ffilled is True
        assert hol_bar.volume == 0.0
        assert hol_bar.observed_bar_date == fp.dates[9]
        assert hol_bar.bar_date == fp.dates[hol_idx]

    # Part 2: Forward-filled / zero-volume bar CANNOT open a new position
    base = build_mt5_fixture_panel(n_days=45, seed=717, symbols=("SPY", "TLT"))
    # Warmup finishes at bar 20 (trend_fast_window=20); mark SPY bars 20..24 as forward-filled / zero-volume!
    mod_spy: List[Mt5DailyBar] = []
    for idx, b in enumerate(base.bars["SPY"]):
        assert b is not None
        if 20 <= idx <= 22:
            prev_c = base.bars["SPY"][19].close  # type: ignore[union-attr]
            mod_spy.append(
                Mt5DailyBar(
                    bar_date=b.bar_date,
                    open=prev_c,
                    high=prev_c,
                    low=prev_c,
                    close=prev_c,
                    volume=0.0,
                    observed_bar_date=base.dates[19],
                    is_ffilled=True,
                )
            )
        elif idx in (23, 24):
            # Explicit non-ffilled zero-volume bar must also block opening!
            mod_spy.append(
                Mt5DailyBar(
                    bar_date=b.bar_date,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    volume=0.0,
                    observed_bar_date=b.bar_date,
                    is_ffilled=False,
                )
            )
        else:
            mod_spy.append(b)
    open_block_panel = Mt5MarketPanel(
        dates=base.dates,
        bars={"SPY": tuple(mod_spy), "TLT": base.bars["TLT"]},
        symbols=("SPY", "TLT"),
    )
    cfg_trend = Mt5MacroConfig(
        enable_ts_trend=True,
        enable_carry_macro=False,
        enable_risk_parity=False,
        enable_crisis_safe_haven=False,
        trend_rebalance_deadband=0.0,
    )
    sim_open = simulate_mt5_macro_engine(open_block_panel, cfg_trend)
    for idx in range(20, 25):
        assert sim_open["executed_weights_history"][idx]["SPY"] == 0.0
    # Once a valid observed bar arrives at idx=25, SPY opens cleanly
    assert abs(sim_open["executed_weights_history"][25]["SPY"]) > 0.0
    assert sim_open["execution_stats"]["ffill_zero_vol_exec_blocks"] >= 1
    assert verify_decimal_nav_conservation(sim_open) == Decimal("0.00")

    # Part 3: Already-open position keeps reductions pending on ffilled bar until observed bar arrives
    dates_r = build_mt5_fixture_panel(n_days=50, seed=11, symbols=("SPY", "TLT")).dates
    spy_r: List[Mt5DailyBar] = []
    tlt_r: List[Mt5DailyBar] = []
    px_s, px_t = 400.0, 100.0
    for t, ds in enumerate(dates_r):
        if t < 30:
            px_s *= 1.006 if t % 2 == 0 else 1.002
        elif t in (30, 31):
            # Sharp reversal creates reduction/flip pressure on bars 30..31
            px_s *= 0.90
        elif t == 32:
            # Bar 32 is forward-filled while position is open and wants to reduce/flip
            pass
        else:
            px_s *= 0.985
        px_t *= 1.001 if t % 2 == 0 else 0.9995
        if t == 32:
            spy_r.append(
                Mt5DailyBar(ds, px_s, px_s, px_s, px_s, volume=0.0, observed_bar_date=dates_r[31], is_ffilled=True)
            )
        else:
            spy_r.append(Mt5DailyBar(ds, px_s, px_s * 1.002, px_s * 0.998, px_s, volume=1e6, observed_bar_date=ds))
        tlt_r.append(Mt5DailyBar(ds, px_t, px_t * 1.002, px_t * 0.998, px_t, volume=1e6, observed_bar_date=ds))

    red_panel = Mt5MarketPanel(
        dates=dates_r,
        bars={"SPY": tuple(spy_r), "TLT": tuple(tlt_r)},
        symbols=("SPY", "TLT"),
    )
    sim_red = simulate_mt5_macro_engine(red_panel, cfg_trend)
    # Weight on ffilled bar 32 MUST equal weight held from bar 31 (zero phantom execution on ffilled bar!)
    assert sim_red["executed_weights_history"][32]["SPY"] == sim_red["executed_weights_history"][31]["SPY"]
    # And on bar 33 (first observed bar after ffill), execution resumes cleanly
    assert sim_red["executed_weights_history"][33]["SPY"] != sim_red["executed_weights_history"][32]["SPY"]
    assert verify_decimal_nav_conservation(sim_red) == Decimal("0.00")


def test_w17a_seven_crisis_stress_explicit_synthetic_labeling() -> None:
    cr = run_mt5_seven_crisis_stress()
    assert cr["is_synthetic_stress"] is True
    assert cr["historical_replay_verified"] is False
    assert cr["stress_methodology"] == "SYNTHETIC_PRESCRIBED_EXPOSURE_STRESS"
    for sc in cr["scenarios"]:
        assert sc["is_synthetic_stress"] is True
        assert sc["historical_replay_verified"] is False


def test_w17a_live_to_base_unit_discontinuity_guarded_zero_phantom_return(
    tmp_path: Path,
) -> None:
    """Guard live_unanchored -> base unit-scale switch: [1, 1] in etf_live followed by
    [100, 101] in etf base MUST mark day-3 return as 0.0% (NOT +9,900%), preserve past
    proxy rows [1, 1] untouched, and realize cleanly +1.0% on day 4!
    """
    etf_dir = tmp_path / "data" / "etf"
    live_dir = tmp_path / "data" / "etf_live"
    etf_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)

    # Part 1: Minimal 4-day reproducer ([1, 1] in etf_live on days 1-2; [100, 101] in etf on days 3-4)
    (live_dir / "SPY_D1.csv").write_text(
        "\n".join([
            "date,open,high,low,close,volume",
            "2026-01-01,1.0,1.0,1.0,1.0,1000000",
            "2026-01-02,1.0,1.0,1.0,1.0,1000000",
        ]) + "\n",
        encoding="utf-8",
    )
    (etf_dir / "SPY_D1.csv").write_text(
        "\n".join([
            "time,open,high,low,close,volume",
            "2026-01-03,100.0,100.0,100.0,100.0,1000000",
            "2026-01-04,101.0,101.0,101.0,101.0,1000000",
        ]) + "\n",
        encoding="utf-8",
    )

    p4 = load_mt5_panel_from_disk(tmp_path, symbols=("SPY",), prefer_live=True)
    spy4 = p4.bars["SPY"]
    assert len(spy4) == 4
    # Past proxy rows [1, 1] preserved untouched
    assert spy4[0] is not None and spy4[0].close == 1.0 and spy4[0].is_unit_discontinuity is False
    assert spy4[1] is not None and spy4[1].close == 1.0 and spy4[1].is_unit_discontinuity is False
    # Day-3 source switch (1 -> 100, >25% jump) flagged as unit discontinuity
    assert spy4[2] is not None and spy4[2].close == 100.0 and spy4[2].is_unit_discontinuity is True
    # Day-4 continuation on base scale (100 -> 101) is clean
    assert spy4[3] is not None and spy4[3].close == 101.0 and spy4[3].is_unit_discontinuity is False
    assert p4.metadata["unit_discontinuity_bars"] == 1

    # Also verify overlapping live+base on day 3 with k_cand = 100.0 (>25% deviation from 1.0)
    (live_dir / "SPY_D1.csv").write_text(
        "\n".join([
            "date,open,high,low,close,volume",
            "2026-01-01,1.0,1.0,1.0,1.0,1000000",
            "2026-01-02,1.0,1.0,1.0,1.0,1000000",
            "2026-01-03,1.0,1.0,1.0,1.0,1000000",
        ]) + "\n",
        encoding="utf-8",
    )
    p4_ov = load_mt5_panel_from_disk(tmp_path, symbols=("SPY",), prefer_live=True)
    assert p4_ov.bars["SPY"][0] is not None and p4_ov.bars["SPY"][0].close == 1.0
    assert p4_ov.bars["SPY"][1] is not None and p4_ov.bars["SPY"][1].close == 1.0
    assert p4_ov.bars["SPY"][2] is not None and p4_ov.bars["SPY"][2].close == 100.0
    assert p4_ov.bars["SPY"][2].is_unit_discontinuity is True
    assert p4_ov.bars["SPY"][3] is not None and p4_ov.bars["SPY"][3].is_unit_discontinuity is False

    # Part 2: End-to-end simulator check with an ACTIVE held position across the 1 -> 100 -> 101 switch!
    # Build 24 days in etf_live (gentle uptrend ending with [1.0, 1.0] on days 23-24 so trend sleeve holds
    # non-zero SPY weight entering day 25), then etf base starts on day 25 at 100.0 and day 26 at 101.0.
    sim_root = tmp_path / "sim_case"
    (sim_root / "data" / "etf").mkdir(parents=True)
    (sim_root / "data" / "etf_live").mkdir(parents=True)

    start_d = date(2026, 1, 5)
    all_d = [start_d + timedelta(days=i) for i in range(26)]
    live_rows = ["date,open,high,low,close,volume"]
    px = 0.85
    for idx in range(24):
        if idx < 22:
            px = round(0.85 + 0.15 * (idx / 21.0), 6)
        else:
            px = 1.0  # Final two live-unanchored days are [1.0, 1.0]
        d_s = all_d[idx].isoformat()
        live_rows.append(f"{d_s},{px},{px},{px},{px},1000000")
    (sim_root / "data" / "etf_live" / "SPY_D1.csv").write_text("\n".join(live_rows) + "\n", encoding="utf-8")

    base_rows = [
        "time,open,high,low,close,volume",
        f"{all_d[24].isoformat()},100.0,100.0,100.0,100.0,1000000",
        f"{all_d[25].isoformat()},101.0,101.0,101.0,101.0,1000000",
    ]
    (sim_root / "data" / "etf" / "SPY_D1.csv").write_text("\n".join(base_rows) + "\n", encoding="utf-8")

    panel_sim = load_mt5_panel_from_disk(sim_root, symbols=("SPY",), prefer_live=True)
    assert panel_sim.bars["SPY"][22] is not None and panel_sim.bars["SPY"][22].close == 1.0
    assert panel_sim.bars["SPY"][23] is not None and panel_sim.bars["SPY"][23].close == 1.0
    assert panel_sim.bars["SPY"][24] is not None and panel_sim.bars["SPY"][24].close == 100.0
    assert panel_sim.bars["SPY"][24].is_unit_discontinuity is True
    assert panel_sim.bars["SPY"][25] is not None and panel_sim.bars["SPY"][25].close == 101.0
    assert panel_sim.bars["SPY"][25].is_unit_discontinuity is False

    cfg = Mt5MacroConfig(
        enable_ts_trend=True,
        enable_carry_macro=False,
        enable_risk_parity=False,
        enable_crisis_safe_haven=False,
        enable_swap_carry=False,
        trend_rebalance_deadband=0.0,
    )
    sim = simulate_mt5_macro_engine(panel_sim, cfg, live=False)
    w_held = sim["executed_weights_history"][23]["SPY"]
    assert w_held > 0.0, "Expected non-zero SPY weight held entering the unit-scale switch bar"

    # On switch bar (idx 24: 1.0 -> 100.0):
    # - Gross return MUST be 0.0% (NEVER w_held * +9,900%!)
    # - No phantom execution on discontinuity bar (weight held unchanged until next tradable bar)
    assert sim["daily_gross_returns"][24] == 0.0
    assert sim["executed_weights_history"][24]["SPY"] == w_held
    assert sim["execution_stats"]["unit_discontinuity_bars"] == 1

    # On day after switch (idx 25: 100.0 -> 101.0):
    # - Realizes clean +1.0% asset return on held weight w_held
    assert sim["daily_gross_returns"][25] == pytest.approx(w_held * 0.01, abs=1e-7)
    # - Because rolling indicators restarted cleanly on [100.0], queued reduction executes to 0.0 on bar 25!
    assert sim["executed_weights_history"][25]["SPY"] == 0.0
    assert verify_decimal_nav_conservation(sim) == Decimal("0.00")
