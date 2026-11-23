"""Institutional verification suite for APEX Wave 17 Engine #6:
Spot-vs-Perp Cash-and-Carry Basis & Exchange Listing/Delisting/Leverage Notice Event Alpha.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import sys

import pytest

from apex.strategies import spot_basis_notices_delist_alpha as sbnd
from apex.strategies.spot_basis_notices_delist_alpha import (
    CANONICAL_CRISIS_SCENARIOS,
    DAY_MS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    LIVE_ORDER_CAPABLE,
    PERP_TAKER_BP,
    SLEEVE_IDS,
    SPOT_BASE_TAKER_BP,
    SPOT_VIP_TAKER_BP,
    ExchangeNoticeEvent,
    SpotBasisNoticesConfig,
    SpotBasisNoticesPanel,
    build_spot_basis_notices_fixture_panel,
    build_spot_basis_notices_summary,
    compute_almgren_chriss_capacity_curve,
    compute_cscv_pbo,
    compute_meucci_enb,
    compute_psr_dsr,
    dumps_strict_json,
    live_order_capable,
    load_spot_basis_notices_panel_from_disk,
    normalize_funding_annualized,
    parse_futures_delist_rows,
    run_purged_walk_forward_oos,
    run_seven_crisis_stress_replay,
    simulate_spot_basis_notices_engine,
    verify_spot_basis_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# Helper: compact custom panel builder for targeted unit proofs
# ---------------------------------------------------------------------------
def _make_custom_panel(
    *,
    n_days: int = 45,
    coins: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "ALT1USDT"),
    perp_close: dict[str, list[float | None]] | None = None,
    spot_close: dict[str, list[float | None]] | None = None,
    perp_qvol: dict[str, list[float | None]] | None = None,
    spot_qvol: dict[str, list[float | None]] | None = None,
    daily_funding: dict[str, list[float | None]] | None = None,
    perp_hs: dict[str, list[float | None]] | None = None,
    spot_hs: dict[str, list[float | None]] | None = None,
    notices: tuple[ExchangeNoticeEvent, ...] = (),
    data_age_hours: float = 1.0,
    clock_skew_s: float = 0.0,
    data_arrival_lag_ms: int = 0,
    bar_arrival_ts_ms: tuple[int, ...] | None = None,
) -> SpotBasisNoticesPanel:
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    dates = tuple((start + timedelta(days=t)).strftime("%Y-%m-%d") for t in range(n_days))
    open_ts = tuple(int((start + timedelta(days=t)).timestamp() * 1000) for t in range(n_days))
    close_ts = tuple(o + DAY_MS for o in open_ts)

    def _fill(override: dict[str, list[float | None]] | None, default_val: float) -> dict[str, tuple[float | None, ...]]:
        out: dict[str, tuple[float | None, ...]] = {}
        for c in coins:
            if override and c in override:
                out[c] = tuple(override[c])
            else:
                out[c] = tuple(default_val for _ in range(n_days))
        return out

    return SpotBasisNoticesPanel(
        dates=dates,
        bar_open_ts_ms=open_ts,
        bar_close_ts_ms=close_ts,
        coins=coins,
        perp_close=_fill(perp_close, 100.0),
        spot_close=_fill(spot_close, 100.0),
        perp_qvol=_fill(perp_qvol, 25_000_000.0),
        spot_qvol=_fill(spot_qvol, 15_000_000.0),
        daily_funding=_fill(daily_funding, 0.0),
        perp_half_spread_bp=_fill(perp_hs, 2.0),
        spot_half_spread_bp=_fill(spot_hs, 2.5),
        notices=notices,
        btc_symbol="BTCUSDT",
        data_arrival_lag_ms=data_arrival_lag_ms,
        data_age_hours=data_age_hours,
        clock_skew_s=clock_skew_s,
        bar_arrival_ts_ms=bar_arrival_ts_ms,
    )


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Top-Level Purity, Zero Network/Clock & Constitutional Locks
# ---------------------------------------------------------------------------
def test_top_level_pure_stdlib_and_isolated_lazy_pandas() -> None:
    src_path = Path(sbnd.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(src_path))
    stdlib_names = set(sys.stdlib_module_names)

    forbidden_anywhere = {
        "urllib",
        "http",
        "socket",
        "requests",
        "httpx",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "subprocess",
        "pickle",
        "marshal",
    }

    # Top-level module body imports MUST be 100% pure Python stdlib
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top_level_imports.add(node.module.split(".")[0])

    assert top_level_imports <= stdlib_names, f"Non-stdlib top-level imports: {top_level_imports - stdlib_names}"
    assert top_level_imports.isdisjoint(forbidden_anywhere)
    assert "pandas" not in top_level_imports
    assert "numpy" not in top_level_imports

    # Any lazy pandas import MUST live strictly inside `load_spot_basis_notices_panel_from_disk`
    non_stdlib_locations: list[tuple[str, str]] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import):
                    for alias in sub.names:
                        top = alias.name.split(".")[0]
                        assert top not in forbidden_anywhere
                        if top not in stdlib_names:
                            non_stdlib_locations.append((node.name, top))
                elif isinstance(sub, ast.ImportFrom) and sub.module and getattr(sub, "module", None) != "apex.trials":
                    top = sub.module.split(".")[0]
                    assert top not in forbidden_anywhere
                    if top not in stdlib_names:
                        non_stdlib_locations.append((node.name, top))
    assert non_stdlib_locations == [("load_spot_basis_notices_panel_from_disk", "pandas")]

    # Zero datetime.now() / utcnow() / time.time() wall-clock reads anywhere in module
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"now", "utcnow"}:
            if isinstance(node.value, ast.Name) and node.value.id == "datetime":
                raise AssertionError(f"Disallowed wall-clock datetime.{node.attr}() call at line {node.lineno}")


def test_constitutional_paper_shadow_locks_and_permission_errors() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)
    assert SPOT_BASE_TAKER_BP == pytest.approx(10.0)
    assert SPOT_VIP_TAKER_BP == pytest.approx(4.0)
    assert PERP_TAKER_BP == pytest.approx(4.5)

    with pytest.raises(PermissionError):
        SpotBasisNoticesConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        SpotBasisNoticesConfig(live_order_capable=True)

    panel = _make_custom_panel(n_days=25)
    with pytest.raises(PermissionError):
        simulate_spot_basis_notices_engine(panel, live=True)
    with pytest.raises(PermissionError):
        verify_spot_basis_lookahead_invariance(panel, live=True)
    with pytest.raises(PermissionError):
        run_seven_crisis_stress_replay(live=True)
    with pytest.raises(PermissionError):
        build_spot_basis_notices_summary(panel=panel, live=True)


# ---------------------------------------------------------------------------
# 2. Causal Notice Validation & Funding Clock Normalization
# ---------------------------------------------------------------------------
def test_notice_event_arrival_latency_and_causal_validation() -> None:
    ev = ExchangeNoticeEvent(
        event_id="ev1",
        symbol="OPUSDT",
        event_type="futures_delist",
        announcement_ts_ms=1_750_000_000_000,
        arrival_ts_ms=1_750_000_005_000,
    )
    assert ev.visible_ts_ms == 1_750_000_005_000

    # Arrival before announcement violates causality and must fail closed
    with pytest.raises(ValueError, match="arrival_ts_ms"):
        ExchangeNoticeEvent(
            event_id="ev_bad_arr",
            symbol="OPUSDT",
            event_type="futures_delist",
            announcement_ts_ms=1_750_000_005_000,
            arrival_ts_ms=1_750_000_000_000,
        )

    with pytest.raises(ValueError, match="event_type"):
        ExchangeNoticeEvent(
            event_id="ev_bad_type",
            symbol="OPUSDT",
            event_type="unknown_notice",
            announcement_ts_ms=1_750_000_000_000,
        )


def test_funding_clock_normalization_and_sign_convention() -> None:
    # 0.01% per 8h == 0.00125% per 1h == 10.95%/yr (GROUND_TRUTH.md §1.1–§1.2)
    ann_8h = normalize_funding_annualized(0.0001, interval_h=8)
    ann_1h = normalize_funding_annualized(0.0000125, interval_h=1)
    ann_4h = normalize_funding_annualized(0.00005, interval_h=4)
    assert ann_8h == pytest.approx(0.1095, abs=1e-12)
    assert ann_1h == pytest.approx(0.1095, abs=1e-12)
    assert ann_4h == pytest.approx(0.1095, abs=1e-12)

    with pytest.raises(ValueError):
        normalize_funding_annualized(0.0001, interval_h=5)

    # Direct sign proof: positive carry (Long Spot / Short Perp) RECEIVES positive funding
    n_days = 40
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "CARRYUSDT"),
        perp_close={"BTCUSDT": [100.0] * n_days, "CARRYUSDT": [100.60] * n_days},
        spot_close={"BTCUSDT": [100.0] * n_days, "CARRYUSDT": [100.00] * n_days},
        daily_funding={"BTCUSDT": [0.0] * n_days, "CARRYUSDT": [0.0020] * n_days},
    )
    cfg = SpotBasisNoticesConfig(
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
        carry_cost_hurdle_mult=1.2,
    )
    res = simulate_spot_basis_notices_engine(panel, cfg, starting_capital_usd=100_000.0)
    assert res["pnl_breakdown"]["funding_pnl_usd"] > 0.0
    assert res["sleeve_attribution"]["spot_perp_cash_and_carry"]["funding_pnl_usd"] > 0.0
    assert res["diagnostics"]["max_carry_delta_imbalance"] == pytest.approx(0.0, abs=1e-10)


# ---------------------------------------------------------------------------
# 3. Sleeve 1: Cash-and-Carry Basis, 2-Leg VIP vs Base Fees, Reverse Borrow, Collision Filter
# ---------------------------------------------------------------------------
def test_spot_perp_cash_and_carry_delta_neutral_vip_vs_base_and_collision_filter() -> None:
    panel = build_spot_basis_notices_fixture_panel(n_days=140, n_coins=40, seed=42)
    cfg_base = SpotBasisNoticesConfig(
        use_spot_vip_fee=False,
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
    )
    cfg_vip = SpotBasisNoticesConfig(
        use_spot_vip_fee=True,
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
    )
    sim_base = simulate_spot_basis_notices_engine(panel, cfg_base, starting_capital_usd=200_000.0)
    sim_vip = simulate_spot_basis_notices_engine(panel, cfg_vip, starting_capital_usd=200_000.0)

    # Exact delta neutrality on every bar
    assert sim_base["diagnostics"]["max_carry_delta_imbalance"] == pytest.approx(0.0, abs=1e-10)
    assert sim_vip["diagnostics"]["max_carry_delta_imbalance"] == pytest.approx(0.0, abs=1e-10)
    # 1000x ticker collisions (`1000COLLIDE1USDT`, `1000COLLIDE2USDT`) MUST be causally rejected
    assert sim_base["diagnostics"]["scale_rejected_coin_days"] >= 2 * 130
    assert sim_base["diagnostics"]["spot_fee_bp_applied"] == pytest.approx(10.0)
    assert sim_vip["diagnostics"]["spot_fee_bp_applied"] == pytest.approx(4.0)
    # Using identical targets, 4 bp VIP fee strictly beats 10 bp base fee
    targets_base = sbnd._generate_causal_sleeve_targets(panel, cfg_base)
    sim_vip_same = simulate_spot_basis_notices_engine(
        panel, cfg_vip, starting_capital_usd=200_000.0, _precomputed_targets=targets_base
    )
    assert sim_vip_same["nav_accounting"]["cum_exec_cost_usd"] < sim_base["nav_accounting"]["cum_exec_cost_usd"]
    assert sim_vip_same["nav_accounting"]["final_nav_usd"] > sim_base["nav_accounting"]["final_nav_usd"]


def test_reverse_cash_and_carry_charges_short_spot_borrow_and_gates_edge() -> None:
    n_days = 45
    # Perp trades at -80 bp steep discount below spot with strongly negative funding (-25 bp/day)
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "DISCUSDT"),
        perp_close={"BTCUSDT": [100.0] * n_days, "DISCUSDT": [99.20] * n_days},
        spot_close={"BTCUSDT": [100.0] * n_days, "DISCUSDT": [100.00] * n_days},
        daily_funding={"BTCUSDT": [0.0] * n_days, "DISCUSDT": [-0.0025] * n_days},
    )
    cfg_rev = SpotBasisNoticesConfig(
        enable_reverse_carry=True,
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
        short_spot_borrow_ann_large=0.12,
        short_spot_borrow_ann_alt=0.18,
    )
    cfg_no_rev = SpotBasisNoticesConfig(
        enable_reverse_carry=False,
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
    )
    cfg_prohibitive_borrow = SpotBasisNoticesConfig(
        enable_reverse_carry=True,
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
        short_spot_borrow_ann_large=1.50,  # 150%/yr borrow kills reverse carry edge!
        short_spot_borrow_ann_alt=1.50,
    )

    sim_rev = simulate_spot_basis_notices_engine(panel, cfg_rev, starting_capital_usd=100_000.0)
    sim_no_rev = simulate_spot_basis_notices_engine(panel, cfg_no_rev, starting_capital_usd=100_000.0)
    sim_hi_borrow = simulate_spot_basis_notices_engine(panel, cfg_prohibitive_borrow, starting_capital_usd=100_000.0)

    assert sim_rev["sleeve_attribution"]["spot_perp_cash_and_carry"]["active_days"] > 10
    assert sim_rev["pnl_breakdown"]["short_borrow_cost_usd"] > 0.0
    assert sim_rev["pnl_breakdown"]["funding_pnl_usd"] > 0.0
    assert sim_no_rev["sleeve_attribution"]["spot_perp_cash_and_carry"]["active_days"] == 0
    # Prohibitive short-spot borrow cost gates out the reverse trade cleanly
    assert sim_hi_borrow["sleeve_attribution"]["spot_perp_cash_and_carry"]["active_days"] == 0


# ---------------------------------------------------------------------------
# 4. Sleeve 2: Causal Delisting Short Event, Pre-Delist Exit, Liquidity Floor & Squeeze Stop
# ---------------------------------------------------------------------------
def test_delisting_notice_causal_window_pre_delist_exit_and_borrow_surcharge() -> None:
    n_days = 40
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    ann_day = 20
    eff_day = 24  # Scheduled delist 4 days after announcement
    ann_ts = int((start + timedelta(days=ann_day, hours=6)).timestamp() * 1000)
    eff_ts = int((start + timedelta(days=eff_day)).timestamp() * 1000)

    # Coin drops -5%/day strictly AFTER announcement on day 20
    alt_px = [100.0] * (ann_day + 1)
    for k in range(ann_day + 1, n_days):
        alt_px.append(alt_px[-1] * (0.95 if k <= eff_day else 1.0))

    ev = ExchangeNoticeEvent(
        event_id="delist_test_1",
        symbol="DELISTUSDT",
        event_type="futures_delist",
        announcement_ts_ms=ann_ts,
        arrival_ts_ms=ann_ts + 1_000,
        effective_ts_ms=eff_ts,
        source="test",
        title="Binance Futures Will Delist DELISTUSDT USD-M Perpetual Contract (2025-03-25)",
    )
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "DELISTUSDT"),
        perp_close={"BTCUSDT": [50_000.0] * n_days, "DELISTUSDT": alt_px},
        spot_close={"BTCUSDT": [50_000.0] * n_days, "DELISTUSDT": alt_px},
        notices=(ev,),
    )
    cfg = SpotBasisNoticesConfig(
        enable_cash_and_carry=False,
        enable_listing_leverage_event=False,
        delist_hold_days=5,
        delist_pre_exit_buffer_days=1,
    )
    targets = sbnd._generate_causal_sleeve_targets(panel, cfg)
    # Strictly ZERO position before announcement day 20
    for t in range(ann_day):
        assert targets["s2_perp"][t] == {}
    # Short opens at day 20 close WITH BTC-beta hedge
    assert targets["s2_perp"][ann_day]["DELISTUSDT"] < 0.0
    assert abs(targets["s2_perp"][ann_day]["DELISTUSDT"]) <= cfg.delist_max_event_weight + 1e-12
    assert targets["s2_perp"][ann_day]["BTCUSDT"] > 0.0
    # Pre-delist buffer exits strictly before effective day (`decision_ts + 1d > eff_ts`)
    assert targets["s2_perp"][eff_day] == {}

    sim = simulate_spot_basis_notices_engine(panel, cfg, starting_capital_usd=100_000.0)
    assert sim["sleeve_attribution"]["delisting_notice_short_event"]["borrow_cost_usd"] > 0.0
    assert sim["sleeve_attribution"]["delisting_notice_short_event"]["net_pnl_usd"] > 0.0

    # Liquidity floor check: illiquid coin (< $1M) MUST be rejected
    panel_illiq = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "DELISTUSDT"),
        perp_close={"BTCUSDT": [50_000.0] * n_days, "DELISTUSDT": alt_px},
        spot_close={"BTCUSDT": [50_000.0] * n_days, "DELISTUSDT": alt_px},
        perp_qvol={"BTCUSDT": [5e9] * n_days, "DELISTUSDT": [200_000.0] * n_days},
        notices=(ev,),
    )
    sim_illiq = simulate_spot_basis_notices_engine(panel_illiq, cfg)
    assert sim_illiq["diagnostics"]["delist_events_triggered"] == 0


def test_delisting_squeeze_stop_loss_halts_adverse_rally() -> None:
    n_days = 35
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    ann_day = 15
    ann_ts = int((start + timedelta(days=ann_day, hours=5)).timestamp() * 1000)

    # Adverse +35% short squeeze hits on day 16 right after entry on day 15
    alt_px = [100.0] * n_days
    alt_px[16] = 135.0
    alt_px[17] = 160.0
    alt_px[18] = 175.0

    ev = ExchangeNoticeEvent(
        event_id="delist_squeeze_1",
        symbol="SQZUSDT",
        event_type="futures_delist",
        announcement_ts_ms=ann_ts,
    )
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "SQZUSDT"),
        perp_close={"BTCUSDT": [50_000.0] * n_days, "SQZUSDT": alt_px},
        spot_close={"BTCUSDT": [50_000.0] * n_days, "SQZUSDT": alt_px},
        notices=(ev,),
    )
    cfg = SpotBasisNoticesConfig(
        enable_cash_and_carry=False,
        enable_listing_leverage_event=False,
        delist_squeeze_stop_pct=0.25,
    )
    targets = sbnd._generate_causal_sleeve_targets(panel, cfg)
    assert targets["s2_perp"][15]["SQZUSDT"] < 0.0
    # Day 16 sees +35% >= 25% squeeze stop -> MUST immediately flatten!
    assert targets["s2_perp"][16] == {}
    assert targets["s2_perp"][17] == {}
    assert targets["diagnostics"]["delist_squeeze_stops"] == 1


# ---------------------------------------------------------------------------
# 5. Sleeve 3: Listing & Leverage-Tier Events & Hard <= 4% Per-Event Cap
# ---------------------------------------------------------------------------
def test_listing_and_leverage_tier_events_causal_and_hard_4pct_cap() -> None:
    # Config must reject listing_max_event_weight > 0.04
    with pytest.raises(ValueError, match="4% event cap"):
        SpotBasisNoticesConfig(listing_max_event_weight=0.05)

    n_days = 45
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    # 1) Spot listing on day 15 (pops +10% on day 16 -> long on day 15-16, then fades short on day 17+)
    # 2) Leverage expansion (20x -> 50x) on day 25 -> LONG
    # 3) Leverage compression (25x -> 8x) on day 32 -> SHORT
    t15 = int((start + timedelta(days=15, hours=4)).timestamp() * 1000)
    t25 = int((start + timedelta(days=25, hours=4)).timestamp() * 1000)
    t32 = int((start + timedelta(days=32, hours=4)).timestamp() * 1000)

    list_px = [10.0] * n_days
    list_px[16] = 11.2
    list_px[17] = 11.6
    for k in range(18, 22):
        list_px[k] = list_px[k - 1] * 0.97

    exp_px = [20.0] * n_days
    for k in range(26, 29):
        exp_px[k] = exp_px[k - 1] * 1.03

    comp_px = [30.0] * n_days
    for k in range(33, 37):
        comp_px[k] = comp_px[k - 1] * 0.96

    notices = (
        ExchangeNoticeEvent(event_id="ev_list", symbol="NEWUSDT", event_type="spot_listing", announcement_ts_ms=t15),
        ExchangeNoticeEvent(
            event_id="ev_exp",
            symbol="EXPUSDT",
            event_type="leverage_expansion",
            announcement_ts_ms=t25,
            leverage_before=20,
            leverage_after=50,
        ),
        ExchangeNoticeEvent(
            event_id="ev_comp",
            symbol="COMPUSDT",
            event_type="leverage_compression",
            announcement_ts_ms=t32,
            leverage_before=25,
            leverage_after=8,
        ),
    )
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "NEWUSDT", "EXPUSDT", "COMPUSDT"),
        perp_close={
            "BTCUSDT": [60_000.0] * n_days,
            "NEWUSDT": list_px,
            "EXPUSDT": exp_px,
            "COMPUSDT": comp_px,
        },
        spot_close={
            "BTCUSDT": [60_000.0] * n_days,
            "NEWUSDT": list_px,
            "EXPUSDT": exp_px,
            "COMPUSDT": comp_px,
        },
        notices=notices,
    )
    cfg = SpotBasisNoticesConfig(
        enable_cash_and_carry=False,
        enable_delisting_event=False,
        listing_base_event_weight=0.04,
        listing_max_event_weight=0.04,
    )
    targets = sbnd._generate_causal_sleeve_targets(panel, cfg)

    # Zero peeking before announcement days
    assert all(targets["s3_perp"][t] == {} for t in range(15))
    # Listing day 15: initial liquidity repricing LONG; day 17: post-hype fade SHORT
    assert 0.0 < targets["s3_perp"][15]["NEWUSDT"] <= 0.04
    assert -0.04 <= targets["s3_perp"][17]["NEWUSDT"] < 0.0
    # Leverage expansion day 25: LONG
    assert 0.0 < targets["s3_perp"][25]["EXPUSDT"] <= 0.04
    # Leverage compression day 32: SHORT
    assert -0.04 <= targets["s3_perp"][32]["COMPUSDT"] < 0.0

    sim = simulate_spot_basis_notices_engine(panel, cfg, starting_capital_usd=100_000.0)
    assert sim["diagnostics"]["max_observed_event_weight"] <= 0.04 + 1e-12
    assert sim["sleeve_attribution"]["listing_leverage_tier_event"]["net_pnl_usd"] > 0.0


# ---------------------------------------------------------------------------
# 6. Exact Decimal NAV Accounting, Unblockable Reductions & Fail-Closed Guards
# ---------------------------------------------------------------------------
def test_exact_decimal_nav_accounting_zero_conservation_residual() -> None:
    panel = build_spot_basis_notices_fixture_panel(n_days=180, n_coins=44, seed=2026)
    sim = simulate_spot_basis_notices_engine(panel, starting_capital_usd=250_000.0)
    acct = sim["nav_accounting"]

    assert acct["conservation_residual_usd_str"] == "0.00"
    assert acct["sleeve_conservation_residual_usd_str"] == "0.00"
    assert acct["conservation_residual_usd"] == 0.0
    assert acct["sleeve_conservation_residual_usd"] == 0.0

    # Verify exact Decimal arithmetic independently from serialized strings
    start_d = Decimal(acct["starting_nav_usd_str"])
    final_d = Decimal(acct["final_nav_usd_str"])
    net_d = Decimal(acct["net_pnl_usd_str"])
    comp_d = (
        Decimal(acct["cum_price_basis_pnl_usd_str"])
        + Decimal(acct["cum_funding_pnl_usd_str"])
        - Decimal(acct["cum_borrow_cost_usd_str"])
        - Decimal(acct["cum_exec_cost_usd_str"])
    )
    sleeve_d = sum((Decimal(sim["sleeve_attribution"][s]["net_pnl_usd_str"]) for s in SLEEVE_IDS), Decimal("0.00"))
    assert final_d - start_d == net_d
    assert net_d == comp_d
    assert net_d == sleeve_d
    assert sim["max_gross_leverage_observed"] <= 2.0 + 1e-9


def test_delisted_price_disappearance_charges_100bp_penalty_and_reduces_unblocked() -> None:
    n_days = 30
    px_dead: list[float | None] = [100.0] * 18 + [None] * (n_days - 18)
    start = datetime(2025, 3, 1, tzinfo=timezone.utc)
    ann_ts = int((start + timedelta(days=15, hours=6)).timestamp() * 1000)
    ev = ExchangeNoticeEvent(event_id="ev_dead", symbol="DEADUSDT", event_type="futures_delist", announcement_ts_ms=ann_ts)
    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "DEADUSDT"),
        perp_close={"BTCUSDT": [50_000.0] * n_days, "DEADUSDT": px_dead},
        spot_close={"BTCUSDT": [50_000.0] * n_days, "DEADUSDT": px_dead},
        notices=(ev,),
    )
    cfg = SpotBasisNoticesConfig(enable_cash_and_carry=False, enable_listing_leverage_event=False)
    sim = simulate_spot_basis_notices_engine(panel, cfg, starting_capital_usd=100_000.0)
    assert sim["diagnostics"]["delist_force_closes"] >= 1
    assert sim["pnl_breakdown"]["delist_settlement_penalty_usd"] > 0.0

    # Verify $10 min notional skips dust opens but NEVER blocks a sub-$10 risk-reducing close
    new_held_open, tr_open, _, skips_open = sbnd._apply_order_execution_realism(
        prev_held={},
        target={"ETHUSDT": 0.00001},  # $1 order on $100k NAV < $10 minimum
        nav_usd=100_000.0,
        qvol_map={"ETHUSDT": (10_000_000.0,)},
        px_map={"ETHUSDT": (3_000.0,)},
        t_exec=0,
        min_order_usd=10.0,
        max_daily_pov=0.05,
    )
    assert skips_open == 1
    assert new_held_open == {}
    assert tr_open == {}

    new_held_close, tr_close, _, skips_close = sbnd._apply_order_execution_realism(
        prev_held={"ETHUSDT": 0.00005},  # $5 dust position closing to 0 MUST NOT be blocked!
        target={},
        nav_usd=100_000.0,
        qvol_map={"ETHUSDT": (10_000_000.0,)},
        px_map={"ETHUSDT": (3_000.0,)},
        t_exec=0,
        min_order_usd=10.0,
        max_daily_pov=0.05,
    )
    assert skips_close == 0
    assert new_held_close == {}
    assert tr_close["ETHUSDT"] == pytest.approx(-0.00005)


def test_fail_closed_staleness_clock_skew_and_nan_guards() -> None:
    stale_panel = _make_custom_panel(n_days=30, data_age_hours=72.0)
    sim_stale = simulate_spot_basis_notices_engine(stale_panel)
    assert sim_stale["diagnostics"]["freshness_ok"] is False
    assert sim_stale["diagnostics"]["total_trades"] == 0
    assert sim_stale["nav_accounting"]["net_pnl_usd_str"] == "0.00"

    skew_panel = _make_custom_panel(n_days=30, clock_skew_s=12.5)
    sim_skew = simulate_spot_basis_notices_engine(skew_panel)
    assert sim_skew["diagnostics"]["freshness_ok"] is False
    assert sim_skew["diagnostics"]["total_trades"] == 0

    with pytest.raises(ValueError):
        SpotBasisNoticesConfig(perp_taker_fee_bp=float("nan"))
    with pytest.raises(ValueError):
        SpotBasisNoticesConfig(carry_cost_hurdle_mult=float("inf"))
    with pytest.raises(ValueError):
        SpotBasisNoticesConfig(delist_hold_days=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 7. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_proof_and_1ms_future_notice_guard() -> None:
    panel = build_spot_basis_notices_fixture_panel(n_days=200, n_coins=50, seed=20261123)
    cfg = SpotBasisNoticesConfig()

    audit1 = verify_spot_basis_lookahead_invariance(panel, cfg, cutoff_idx=100, seed=777, n_null_draws=5)
    assert audit1["prefix_invariance_passed"] is True
    assert audit1["baseline_prefix_sha256_16"] == audit1["mutated_prefix_sha256_16"]
    assert len(audit1["baseline_prefix_sha256_16"]) == 16
    assert audit1["weight_mismatches"] == 0
    assert audit1["return_mismatches"] == 0
    assert audit1["nav_mismatches"] == 0
    assert audit1["one_ms_future_notice_blocked"] is True
    assert audit1["null_control_passed"] is True
    assert audit1["baseline_sharpe"] > audit1["null_control_mean_sharpe"]

    # Second independent cutoff near tail
    audit2 = verify_spot_basis_lookahead_invariance(panel, cfg, cutoff_idx=165, seed=999, n_null_draws=3)
    assert audit2["prefix_invariance_passed"] is True
    assert audit2["baseline_prefix_sha256_16"] == audit2["mutated_prefix_sha256_16"]
    assert audit2["weight_mismatches"] == 0
    assert audit2["return_mismatches"] == 0
    assert audit2["nav_mismatches"] == 0


# ---------------------------------------------------------------------------
# 8. Cost Stress (1x/1.5x/2x/3x), 7-Crisis Replay, ENB, WF OOS, PBO, DSR, Capacity
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def full_summary() -> dict:
    return build_spot_basis_notices_summary(
        starting_capital_usd=200_000.0,
        seed=20261123,
        n_days=260,
        n_coins=84,
        live=False,
    )


def test_cost_stress_monotonicity_2x_positive_and_day_late_survival(full_summary: dict) -> None:
    cs = full_summary["cost_stress"]
    assert cs["multipliers"] == list(DEFAULT_COST_MULTIPLIERS)
    assert cs["monotonic"] is True
    assert cs["cost_breakeven_mult"] > 2.0

    rows = {r["cost_mult"]: r for r in cs["rows"]}
    assert rows[1.0]["positive_net_return"] is True
    assert rows[2.0]["positive_net_return"] is True
    assert rows[1.0]["net_return"] >= rows[1.5]["net_return"] >= rows[2.0]["net_return"] >= rows[3.0]["net_return"]
    assert full_summary["baseline"]["day_late_sharpe"] > 0.0
    assert full_summary["baseline"]["day_late_return"] > 0.0


def test_seven_crisis_stress_replay_all_seven_survive(full_summary: dict) -> None:
    cr = full_summary["seven_crisis_stress"]
    assert cr["all_seven_covered"] is True
    assert cr["total_scenarios"] == 7
    assert cr["survived_count"] == 7
    assert cr["insolvency_count"] == 0
    assert cr["worst_crisis_drawdown"] < 0.50
    covered_ids = [row["crisis_id"] for row in cr["scenarios"]]
    assert covered_ids == list(CANONICAL_CRISIS_SCENARIOS)
    for row in cr["scenarios"]:
        assert row["survived"] is True
        assert row["basis_blowout_bp"] < 0.0
        assert row["margin_squeeze_bp"] > 0.0


def test_meucci_enb_and_three_sleeve_orthogonality(full_summary: dict) -> None:
    enb = full_summary["meucci_enb"]
    assert enb["max_possible_enb"] == 3.0
    assert 1.5 < enb["enb"] <= 3.0
    assert enb["max_off_diag_corr"] < 0.45
    assert sum(enb["risk_shares"]) == pytest.approx(1.0, abs=1e-4)

    # All 3 sleeves must actively participate and contribute positively
    for s in SLEEVE_IDS:
        attr = full_summary["sleeve_attribution"][s]
        assert attr["active_days"] > 10
        assert attr["trade_count"] > 0
        assert attr["net_pnl_usd"] > 0.0

    # Top-80+ overlapping spot+perp universe verified
    assert full_summary["universe"]["n_coins"] >= 80
    assert full_summary["universe"]["max_eligible_overlap_coins"] >= 80


def test_purged_wf_oos_cscv_pbo_and_dsr_discipline(full_summary: dict) -> None:
    wf = full_summary["purged_walk_forward_oos"]
    assert wf["purge_bars"] >= 7
    assert wf["embargo_bars"] >= 5
    assert wf["n_folds"] >= 3
    assert wf["oos_sharpe"] > 0.50

    pbo = full_summary["cscv_pbo"]
    assert pbo["n_configs"] == 8
    assert pbo["n_splits"] == 8
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0

    dsr = full_summary["dsr_discipline"]
    assert dsr["n_trials"] == REGISTRY_TRIALS
    assert dsr["firm_sr_sd"] == pytest.approx(0.91)
    assert 0.0 <= dsr["dsr"] <= dsr["psr"] <= 1.0
    assert dsr["expected_max_sharpe_ann"] > 1.0

    # Tail-risk invariant VaR <= CVaR (both 95% and 99%)
    nm = full_summary["baseline"]["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-9
    assert nm["var_99"] <= nm["cvar_99"] + 1e-9
    assert nm["var_95"] <= nm["var_99"] + 1e-9


def test_almgren_chriss_capacity_curve_monotonic_decay(full_summary: dict) -> None:
    cap = full_summary["capacity_curve"]
    assert cap["y_temp"] == pytest.approx(0.50)
    assert cap["y_perm"] == pytest.approx(0.20)
    assert cap["y_combined"] == pytest.approx(0.70)
    tiers = cap["tiers"]
    assert [t["aum_usd"] for t in tiers] == list(DEFAULT_AUM_TIERS_USD)
    for i in range(len(tiers) - 1):
        assert tiers[i]["pov"] <= tiers[i + 1]["pov"] + 1e-12
        assert tiers[i]["impact_bp"] <= tiers[i + 1]["impact_bp"] + 1e-12
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"] - 1e-12
    assert cap["breakeven_aum_usd"] >= 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]


# ---------------------------------------------------------------------------
# 9. Real On-Disk Data Schema Loader & futures_delist_rows.json Parser
# ---------------------------------------------------------------------------
def test_parse_futures_delist_rows_and_isolated_disk_loader_schema(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    data_dir = tmp_path / "data"
    spot_dir = data_dir / "binance_spot"
    perp_dir = data_dir / "universe_ohlcv"
    fund_dir = data_dir / "funding_raw"
    notices_dir = data_dir / "notices"
    bodies_dir = notices_dir / "bodies"
    for d in (spot_dir, perp_dir, fund_dir, notices_dir, bodies_dir):
        d.mkdir(parents=True, exist_ok=True)

    idx = pd.date_range("2025-01-01", periods=50, freq="D")
    syms = ("BTCUSDT", "ETHUSDT", "AERGOUSDT", "OPUSDT", "1000PEPEUSDT")

    for s_i, sym in enumerate(syms):
        base = 50_000.0 if sym == "BTCUSDT" else (3_000.0 if sym == "ETHUSDT" else 2.0 + s_i)
        closes = [base * (1.0 + 0.002 * math.sin(k / 3.0 + s_i)) for k in range(len(idx))]
        # Exact `data/universe_ohlcv` columns: open, high, low, close, volume, qvol, trades
        df_perp = pd.DataFrame(
            {
                "open": closes,
                "high": [c * 1.02 for c in closes],
                "low": [c * 0.98 for c in closes],
                "close": closes,
                "volume": [100_000.0] * len(idx),
                "qvol": [20_000_000.0] * len(idx),
                "trades": [50_000] * len(idx),
            },
            index=idx,
        )
        df_perp.to_parquet(perp_dir / f"{sym}.parquet")

        # Exact `data/binance_spot` columns: high, close, qvol
        df_spot = pd.DataFrame(
            {
                "high": [c * 1.015 for c in closes],
                "close": [c * 0.996 for c in closes],  # +40 bp perp premium
                "qvol": [12_000_000.0] * len(idx),
            },
            index=idx,
        )
        df_spot.to_parquet(spot_dir / f"{sym}.parquet")

        # Exact `data/funding_raw` schema: RangeIndex, columns ['t', 'rate'] (3x 8h settlements/day)
        f_rows = []
        for dt in idx:
            for h in (0, 8, 16):
                f_rows.append({"t": dt + pd.Timedelta(hours=h), "rate": 0.0003})
        pd.DataFrame(f_rows).to_parquet(fund_dir / f"{sym}.parquet")

    # Exact `data/notices/listings.parquet` schema: ['released', 'arm', 'coin', 'title', 'code']
    pd.DataFrame(
        [
            {
                "released": pd.Timestamp("2025-01-25 06:00:00"),
                "arm": "perp",
                "coin": "PEPE",  # bare coin name mapped via `1000` prefix -> 1000PEPEUSDT
                "title": "Binance Futures Will Launch USD-M 1000PEPEUSDT Perpetual Contract",
                "code": "c_list_1",
            }
        ]
    ).to_parquet(notices_dir / "listings.parquet")

    # Exact `data/notices/notices.parquet` schema: ['date', 'released', 'kind', 'coin', 'title']
    pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2025-01-28"),
                "released": pd.Timestamp("2025-01-28 04:00:00"),
                "kind": "tag",
                "coin": "OPUSDT",
                "title": "Binance Will Extend Monitoring Tag to Include OP on 2025-01-28",
            }
        ]
    ).to_parquet(notices_dir / "notices.parquet")

    # Exact `data/notices/leverage.parquet` schema: ['date', 'released', 'coin', 'before', 'after', 'title']
    pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2025-02-02"),
                "released": pd.Timestamp("2025-02-02 08:00:00"),
                "coin": "ETHUSDT",
                "before": 100,
                "after": 50,
                "title": "Updates on Leverage and Margin Tiers of ETHUSDT",
            }
        ]
    ).to_parquet(notices_dir / "leverage.parquet")

    # Exact `data/notices/futures_delist_rows.json` + cached body for "Multiple" notice
    rel_aergo = int(datetime(2025, 2, 5, 7, 30, tzinfo=timezone.utc).timestamp() * 1000)
    rel_multi = int(datetime(2025, 2, 8, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)
    (bodies_dir / "code_multi_1.json").write_text(
        json.dumps({"node": "root", "children": [{"node": "text", "text": "Will delist OPUSDT Perpetual Contract"}]}),
        encoding="utf-8",
    )
    (notices_dir / "futures_delist_rows.json").write_text(
        json.dumps(
            [
                {
                    "title": "Binance Futures Will Delist USD-M AERGOUSDT Perpetual Contract (2025-02-12)",
                    "release_ms": rel_aergo,
                    "code": "code_aergo",
                    "catalog": 161,
                },
                {
                    "title": "Binance Futures Will Delist Multiple USD-M Perpetual Contracts (2025-02-15)",
                    "release_ms": rel_multi,
                    "code": "code_multi_1",
                    "catalog": 161,
                },
            ]
        ),
        encoding="utf-8",
    )

    # Load with as_of_utc dropping the final still-forming day (2025-02-19)
    panel = load_spot_basis_notices_panel_from_disk(
        tmp_path,
        min_overlap_days=20,
        as_of_utc="2025-02-19T12:00:00Z",
    )
    assert panel.provenance_tag == "ON_DISK_BINANCE_SPOT_PERP_NOTICES"
    assert set(panel.coins) == set(syms)
    assert panel.dates[-1] == "2025-02-18"  # Still-forming 2025-02-19 bar causally dropped!
    # 3 x 8h settlements of 0.0003 summed per UTC day == 0.0009
    assert panel.daily_funding["BTCUSDT"][10] == pytest.approx(0.0009, abs=1e-12)

    # Verify all 4 notice files were parsed cleanly with exact causal timestamps
    ev_types = {e.event_type for e in panel.notices}
    assert {"perp_listing", "monitoring_tag", "leverage_compression", "futures_delist"} <= ev_types
    aergo_evs = [e for e in panel.notices if e.symbol == "AERGOUSDT" and e.event_type == "futures_delist"]
    assert len(aergo_evs) == 1
    assert aergo_evs[0].announcement_ts_ms == rel_aergo
    assert aergo_evs[0].effective_ts_ms == int(datetime(2025, 2, 12, tzinfo=timezone.utc).timestamp() * 1000)
    # Multi-contract body resolution caught OPUSDT
    assert any(e.symbol == "OPUSDT" and e.event_type == "futures_delist" for e in panel.notices)
    # Prefix resolution mapped bare PEPE -> 1000PEPEUSDT
    assert any(e.symbol == "1000PEPEUSDT" and e.event_type == "perp_listing" for e in panel.notices)

    # End-to-end simulation on loaded on-disk panel succeeds with $0.00 conservation residual
    sim = simulate_spot_basis_notices_engine(panel, starting_capital_usd=100_000.0)
    assert sim["nav_accounting"]["conservation_residual_usd_str"] == "0.00"


def test_parse_futures_delist_rows_handles_spot_and_tag_titles() -> None:
    avail = {"QUICKUSDT": True, "BONDUSDT": True, "PTBUSDT": True}
    ts = int(datetime(2026, 10, 14, 4, 0, tzinfo=timezone.utc).timestamp() * 1000)
    rows = [
        {"title": "Binance Will Delist EPIC, QUICK on 2026-10-28", "release_ms": ts, "code": "a1"},
        {"title": "Binance Will Extend the Monitoring Tag to Include BETA, BOND on 2026-10-14", "release_ms": ts, "code": "a2"},
        {"title": "Binance Futures Will Delist PTBUSDT and MITOUSDT USD-M Perpetual Contracts (2026-10-23)", "release_ms": ts, "code": "a3"},
    ]
    parsed = parse_futures_delist_rows(rows, avail)
    by_pair = {(e.event_type, e.symbol): e for e in parsed}
    assert ("spot_delist", "QUICKUSDT") in by_pair
    assert ("monitoring_tag", "BONDUSDT") in by_pair
    assert ("futures_delist", "PTBUSDT") in by_pair


# ---------------------------------------------------------------------------
# 10. Summary Determinism, Strict RFC-8259 JSON & Tamper-Evident SHA-256 Seal
# ---------------------------------------------------------------------------
def test_build_spot_basis_notices_summary_strict_rfc8259_json_and_deterministic_seal(full_summary: dict) -> None:
    assert full_summary["engine"] == "spot_basis_notices_delist_alpha"
    assert full_summary["wave"] == "WAVE_17_ENGINE_6"
    assert full_summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert full_summary["live_order_capable"] is False
    assert full_summary["fee_schedule_verified"] is False
    assert len(full_summary["summary_sha256"]) == 64
    assert all(ch in "0123456789abcdef" for ch in full_summary["summary_sha256"])
    assert full_summary["lookahead_invariance"]["passed"] is True
    assert full_summary["nav_accounting"]["conservation_residual_usd_str"] == "0.00"

    # Strict RFC-8259 JSON round-trip (zero NaN/Inf)
    encoded = dumps_strict_json(full_summary)
    assert "NaN" not in encoded
    assert "Infinity" not in encoded
    decoded = json.loads(encoded)
    assert decoded["summary_sha256"] == full_summary["summary_sha256"]

    # Deterministic repeat produces identical SHA-256 seal
    repeat = build_spot_basis_notices_summary(
        starting_capital_usd=200_000.0,
        seed=20261123,
        n_days=260,
        n_coins=84,
        live=False,
    )
    assert repeat["summary_sha256"] == full_summary["summary_sha256"]


def test_math_primitives_edge_cases() -> None:
    # Verify DSR monotonicity: higher trial count strictly lowers DSR for same positive returns
    rets = [0.0015 + (0.003 if i % 2 == 0 else -0.002) for i in range(180)]
    d1 = compute_psr_dsr(rets, n_trials=1, firm_sr_sd=0.91)
    d320 = compute_psr_dsr(rets, n_trials=320, firm_sr_sd=0.91)
    assert d1["dsr"] >= d320["dsr"]
    assert d320["expected_max_sharpe_ann"] > d1["expected_max_sharpe_ann"]

    # Meucci ENB of 3 orthogonal series approaches 3.0; identical series equals 1.0
    s_a = [math.sin(i * 0.7) * 0.01 for i in range(120)]
    s_b = [math.cos(i * 1.3) * 0.01 for i in range(120)]
    s_c = [math.sin(i * 2.1 + 0.4) * 0.01 for i in range(120)]
    enb_orth = compute_meucci_enb({"a": s_a, "b": s_b, "c": s_c})
    enb_same = compute_meucci_enb({"a": s_a, "b": s_a, "c": s_a})
    assert enb_orth["enb"] > 2.5
    assert enb_same["enb"] == pytest.approx(1.0, abs=1e-4)

    # CSCV PBO & Purged WF OOS & Capacity curve handle clean deterministic inputs
    pbo = compute_cscv_pbo([rets, [r * 0.9 for r in rets]], n_splits=8)
    assert pbo["n_combinations"] == 70
    wf = run_purged_walk_forward_oos([("c1", rets), ("c2", [r * 0.8 for r in rets])], n_folds=4)
    assert wf["n_folds"] == 4
    cap = compute_almgren_chriss_capacity_curve(
        rets,
        annual_turnover=12.0,
        base_fee_bp=7.25,
        base_half_spread_bp=2.5,
        effective_adv_usd=25_000_000.0,
    )
    assert len(cap["tiers"]) == len(DEFAULT_AUM_TIERS_USD)


# ---------------------------------------------------------------------------
# 11. Adversarial Audit W17-B Regressions: Strict Arrival Gate, Zero-Liquidity
#     Rejection & Authentic Unmatched-Leg Volume-Capped Fills
# ---------------------------------------------------------------------------
def test_strict_causal_arrival_gate_zero_tolerance_and_no_unarrived_fills() -> None:
    n_days = 35
    base_kwargs = dict(
        n_days=n_days,
        coins=("BTCUSDT", "CARRYUSDT"),
        perp_close={"BTCUSDT": [100.0] * n_days, "CARRYUSDT": [100.80] * n_days},
        spot_close={"BTCUSDT": [100.0] * n_days, "CARRYUSDT": [100.00] * n_days},
        daily_funding={"BTCUSDT": [0.0] * n_days, "CARRYUSDT": [0.0025] * n_days},
    )
    cfg = SpotBasisNoticesConfig(
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
        carry_cost_hurdle_mult=1.2,
    )

    # Sanity: on-time bars (data_arrival_lag_ms=0) actively trade
    panel_ontime = _make_custom_panel(**base_kwargs, data_arrival_lag_ms=0)
    targets_ontime = sbnd._generate_causal_sleeve_targets(panel_ontime, cfg)
    sim_ontime = simulate_spot_basis_notices_engine(panel_ontime, cfg, starting_capital_usd=100_000.0)
    assert sim_ontime["diagnostics"]["total_trades"] > 0
    assert sim_ontime["diagnostics"]["arrival_gate_blocked_bars"] == 0

    # Even +1 ms or +30_000 ms (previously bypassed by +60_000 ms tolerance!) MUST fail closed
    for lag_ms in (1, 30_000, 60_000):
        panel_late = _make_custom_panel(**base_kwargs, data_arrival_lag_ms=lag_ms)
        tgts_late = sbnd._generate_causal_sleeve_targets(panel_late, cfg)
        assert tgts_late["diagnostics"]["arrival_gate_blocked_bars"] == n_days
        assert all(d == {} for d in tgts_late["s1_spot"])
        assert all(d == {} for d in tgts_late["s1_perp"])

        sim_late = simulate_spot_basis_notices_engine(panel_late, cfg, starting_capital_usd=100_000.0)
        assert sim_late["diagnostics"]["total_trades"] == 0
        assert sim_late["diagnostics"]["exec_arrival_gate_skips"] == n_days
        assert sim_late["nav_accounting"]["net_pnl_usd_str"] == "0.00"
        assert sim_late["nav_accounting"]["conservation_residual_usd_str"] == "0.00"

        # Even if precomputed non-empty targets are supplied, unarrived bars CANNOT drive a fill
        sim_precomp = simulate_spot_basis_notices_engine(
            panel_late,
            cfg,
            starting_capital_usd=100_000.0,
            _precomputed_targets=targets_ontime,
        )
        assert sim_precomp["diagnostics"]["total_trades"] == 0
        assert sim_precomp["diagnostics"]["exec_arrival_gate_skips"] == n_days

    # Single delayed bar via bar_arrival_ts_ms: bar 10 arrives +5s late -> blocked at bar 10 only
    arr_ts = list(panel_ontime.bar_close_ts_ms)
    arr_ts[10] = panel_ontime.bar_close_ts_ms[10] + 5_000
    panel_one_late = _make_custom_panel(**base_kwargs, bar_arrival_ts_ms=tuple(arr_ts))
    tgts_one = sbnd._generate_causal_sleeve_targets(panel_one_late, cfg)
    assert tgts_one["diagnostics"]["arrival_gate_blocked_bars"] == 1
    assert tgts_one["s1_spot"][10] == {}
    assert tgts_one["s1_perp"][10] == {}

    # Arrival preceding bar close violates causality and raises ValueError
    bad_arr = list(panel_ontime.bar_close_ts_ms)
    bad_arr[5] = panel_ontime.bar_close_ts_ms[5] - 1
    with pytest.raises(ValueError, match="bar_arrival_ts_ms"):
        _make_custom_panel(**base_kwargs, bar_arrival_ts_ms=tuple(bad_arr))


def test_zero_missing_or_nonfinite_quote_volume_rejects_openings_and_allows_reductions() -> None:
    nav = 100_000.0
    for bad_qvol in (0.0, None, float("nan"), float("-inf"), float("inf"), -500.0):
        # 1) New opening ($1,000 = 0.01 weight) MUST be rejected on non-executable liquidity
        held_open, tr_open, pf_open, _ = sbnd._apply_order_execution_realism(
            prev_held={},
            target={"ETHUSDT": 0.01},
            nav_usd=nav,
            qvol_map={"ETHUSDT": (bad_qvol,)},
            px_map={"ETHUSDT": (3_000.0,)},
            t_exec=0,
            min_order_usd=10.0,
            max_daily_pov=0.05,
        )
        assert held_open == {}
        assert tr_open == {}
        assert pf_open == 0

        # 2) Risk increase (0.02 -> 0.05) MUST be rejected on non-executable liquidity
        held_inc, tr_inc, _, _ = sbnd._apply_order_execution_realism(
            prev_held={"ETHUSDT": 0.02},
            target={"ETHUSDT": 0.05},
            nav_usd=nav,
            qvol_map={"ETHUSDT": (bad_qvol,)},
            px_map={"ETHUSDT": (3_000.0,)},
            t_exec=0,
            min_order_usd=10.0,
            max_daily_pov=0.05,
        )
        assert held_inc == {"ETHUSDT": pytest.approx(0.02)}
        assert tr_inc == {}

        # 3) Sign flip (0.02 -> -0.03) MUST NOT open opposite leg; permits ONLY risk-reducing close to 0
        held_flip, tr_flip, _, _ = sbnd._apply_order_execution_realism(
            prev_held={"ETHUSDT": 0.02},
            target={"ETHUSDT": -0.03},
            nav_usd=nav,
            qvol_map={"ETHUSDT": (bad_qvol,)},
            px_map={"ETHUSDT": (3_000.0,)},
            t_exec=0,
            min_order_usd=10.0,
            max_daily_pov=0.05,
        )
        assert held_flip == {}
        assert tr_flip["ETHUSDT"] == pytest.approx(-0.02)

        # 4) Pure risk-reducing close (0.02 -> 0.0) REMAINS permitted
        held_close, tr_close, _, _ = sbnd._apply_order_execution_realism(
            prev_held={"ETHUSDT": 0.02},
            target={},
            nav_usd=nav,
            qvol_map={"ETHUSDT": (bad_qvol,)},
            px_map={"ETHUSDT": (3_000.0,)},
            t_exec=0,
            min_order_usd=10.0,
            max_daily_pov=0.05,
        )
        assert held_close == {}
        assert tr_close["ETHUSDT"] == pytest.approx(-0.02)

    # 5) Thin positive quote volume ($20,000 @ 5% POV = $1,000 open cap, $3,000 urgent close cap)
    held_thin_open, tr_thin_open, pf_thin_open, _ = sbnd._apply_order_execution_realism(
        prev_held={},
        target={"ETHUSDT": 0.05},
        nav_usd=nav,
        qvol_map={"ETHUSDT": (20_000.0,)},
        px_map={"ETHUSDT": (3_000.0,)},
        t_exec=0,
        min_order_usd=10.0,
        max_daily_pov=0.05,
    )
    assert pf_thin_open == 1
    assert held_thin_open["ETHUSDT"] == pytest.approx(0.01)
    assert tr_thin_open["ETHUSDT"] == pytest.approx(0.01)

    held_thin_close, tr_thin_close, pf_thin_close, _ = sbnd._apply_order_execution_realism(
        prev_held={"ETHUSDT": 0.05},
        target={},
        nav_usd=nav,
        qvol_map={"ETHUSDT": (20_000.0,)},
        px_map={"ETHUSDT": (3_000.0,)},
        t_exec=0,
        min_order_usd=10.0,
        max_daily_pov=0.05,
    )
    assert pf_thin_close == 1
    assert tr_thin_close["ETHUSDT"] == pytest.approx(-0.03)
    assert held_thin_close["ETHUSDT"] == pytest.approx(0.02)


def test_pair_execution_preserves_thin_leg_fill_and_carries_unhedged_residual() -> None:
    n_days = 12
    # Construct a controlled panel where spot is thin on day 2 (opening) and day 5 (exiting),
    # while perp is deep. Precomputed targets request +0.05 spot / -0.05 perp on days 2..4, then 0 on day 5+.
    spot_px = [100.0] * n_days
    perp_px = [100.0] * n_days
    # Day 3 rally (+10% on BOTH spot & perp) exposes any carried unhedged residual to directional PnL!
    for k in range(3, n_days):
        spot_px[k] = 110.0
        perp_px[k] = 110.0

    # Day 2 spot_qvol = $20,000 @ 5% POV -> max spot open = $1,000 = +0.01 weight (while perp opens -0.05!)
    # Day 5 spot_qvol = $5,000 @ 3x*5% POV -> max spot close = $750 (~0.0075 weight), while perp closes full 0.0!
    spot_qv = [20_000_000.0] * n_days
    spot_qv[2] = 20_000.0
    spot_qv[5] = 5_000.0

    panel = _make_custom_panel(
        n_days=n_days,
        coins=("BTCUSDT", "THINUSDT"),
        perp_close={"BTCUSDT": [50_000.0] * n_days, "THINUSDT": perp_px},
        spot_close={"BTCUSDT": [50_000.0] * n_days, "THINUSDT": spot_px},
        perp_qvol={"BTCUSDT": [1e9] * n_days, "THINUSDT": [20_000_000.0] * n_days},
        spot_qvol={"BTCUSDT": [1e9] * n_days, "THINUSDT": spot_qv},
        daily_funding={"BTCUSDT": [0.0] * n_days, "THINUSDT": [0.0] * n_days},
    )
    cfg = SpotBasisNoticesConfig(
        enable_delisting_event=False,
        enable_listing_leverage_event=False,
        max_daily_pov=0.05,
    )
    pre_targets = {
        "s1_spot": [({"THINUSDT": 0.05} if 2 <= t <= 4 else {}) for t in range(n_days)],
        "s1_perp": [({"THINUSDT": -0.05} if 2 <= t <= 4 else {}) for t in range(n_days)],
        "s2_perp": [{} for _ in range(n_days)],
        "s3_perp": [{} for _ in range(n_days)],
        "daily_top10": [frozenset({"BTCUSDT"}) for _ in range(n_days)],
        "freshness_ok": True,
        "diagnostics": {
            "scale_rejected_coin_days": 0,
            "carry_cost_gated_decisions": 0,
            "delist_squeeze_stops": 0,
            "arrival_gate_blocked_bars": 0,
            "delist_events_triggered": 0,
            "listing_events_triggered": 0,
            "leverage_events_triggered": 0,
            "avg_eligible_overlap_coins": 2.0,
            "max_eligible_overlap_coins": 2,
            "visible_notices_by_type": {},
        },
    }

    sim = simulate_spot_basis_notices_engine(
        panel,
        cfg,
        starting_capital_usd=100_000.0,
        _precomputed_targets=pre_targets,
    )
    trace = sim["_prefix_trace"]

    # Day 2: spot leg MUST stay strictly volume-capped at +0.01 ($1,000 <= 5% of $20,000),
    # while perp fills full -0.05 (NOT overwritten to match spot!)
    assert trace[2]["s1"]["THINUSDT"] == pytest.approx(0.01, abs=1e-6)
    assert trace[2]["s1p"]["THINUSDT"] == pytest.approx(-0.05, abs=1e-6)

    # Day 3: +10% move on net -0.04 unhedged short residual MUST realize genuine directional loss (~-0.4%)!
    assert sim["daily_net_returns"][3] < -0.003

    # Day 5 exit: perp closes completely to 0.0, while thin spot ($5,000 qvol @ 15% urgent POV = $750)
    # MUST NOT be overwritten to 0.0 — residual spot exposure is carried explicitly into day 6!
    assert "THINUSDT" not in trace[5]["s1p"]
    assert trace[5]["s1"]["THINUSDT"] > 0.03
    assert trace[5]["s1"]["THINUSDT"] < 0.05

    # Explicit residual diagnostics & exact $0.00 Decimal NAV conservation
    assert sim["diagnostics"]["max_carry_delta_imbalance"] > 0.035
    assert sim["diagnostics"]["unhedged_carry_bar_coins"] >= 2
    assert sim["diagnostics"]["partial_fills"] >= 2
    assert sim["nav_accounting"]["conservation_residual_usd_str"] == "0.00"
    assert sim["nav_accounting"]["sleeve_conservation_residual_usd_str"] == "0.00"
