"""Institutional verification suite for APEX Wave 17 Engine #2:
Meme Velocity, New-Listing Lifecycle Decay & Cliff Token-Unlock Event Alpha Engine.
"""
from __future__ import annotations

import ast
from datetime import date, timedelta
from decimal import Decimal
import json
import math
from pathlib import Path
import sys

import pytest

from apex.strategies import meme_listing_unlock_alpha as mod
from apex.strategies.meme_listing_unlock_alpha import (
    BINANCE_PERP_TAKER_BP,
    CANONICAL_MEME_COINS,
    DELIST_HAIRCUT_FRAC,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HARD_MAX_MEME_COIN_CAP,
    HARD_MAX_MEME_GROSS_CAP,
    HL_PERP_TAKER_BP,
    LIVE_ORDER_CAPABLE,
    SLEEVE_NAMES,
    SLIP_MAX_BP,
    SLIP_MIN_BP,
    SLIP_REF_BP,
    SLIP_REF_USD,
    MemeEventConfig,
    MemeEventPanel,
    UnlockScheduleEvent,
    assert_paper_shadow_only,
    build_meme_event_fixture_panel,
    build_meme_event_summary,
    canonical_symbol,
    compute_cscv_pbo,
    compute_meme_aum_capacity_decay,
    compute_meucci_enb,
    compute_psr_dsr,
    dumps_strict_json,
    inverse_liquidity_slippage_bp,
    load_meme_event_panel_from_disk,
    run_meme_cost_stress,
    run_meme_purged_walk_forward_oos,
    run_seven_crisis_meme_stress,
    simulate_meme_event_engine,
    verify_meme_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS


@pytest.fixture(scope="module")
def fixture_panel() -> MemeEventPanel:
    return build_meme_event_fixture_panel(n_bars=365, seed=20261123)


@pytest.fixture(scope="module")
def baseline_sim(fixture_panel: MemeEventPanel) -> dict:
    return simulate_meme_event_engine(fixture_panel, MemeEventConfig(), live=False)


@pytest.fixture(scope="module")
def full_summary(fixture_panel: MemeEventPanel) -> dict:
    return build_meme_event_summary(panel=fixture_panel, seed=20261123, live=False)


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & Top-Level Stdlib Audit
# ---------------------------------------------------------------------------
def test_constitutional_safety_constants_and_live_fail_closed(fixture_panel: MemeEventPanel) -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert mod.live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert mod.fee_schedule_verified is False

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(execution_mode="LIVE_MAINNET")
    with pytest.raises(PermissionError):
        simulate_meme_event_engine(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        verify_meme_lookahead_invariance(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        build_meme_event_summary(panel=fixture_panel, live=True)


def test_top_level_imports_are_pure_stdlib_and_zero_wallclock() -> None:
    src_path = Path(mod.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=src_path.as_posix())

    stdlib_names = set(sys.stdlib_module_names)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib top-level import detected: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"Non-stdlib top-level from-import detected: {node.module}"

    # AST audit: zero wall-clock calls (datetime.now/utcnow/today) or network imports anywhere in code
    forbidden_imports = {"urllib", "requests", "http", "socket", "ccxt", "eth_account", "web3"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_imports
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            assert node.module.split(".")[0] not in forbidden_imports
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"now", "utcnow", "today"}, f"Wall-clock call detected: .{node.attr}"


def test_config_rejects_cap_breaches_and_invalid_venues() -> None:
    with pytest.raises(ValueError):
        MemeEventConfig(max_meme_coin_weight=0.06)
    with pytest.raises(ValueError):
        MemeEventConfig(max_meme_gross=1.50)
    with pytest.raises(ValueError):
        MemeEventConfig(max_total_gross=2.50)
    with pytest.raises(ValueError):
        MemeEventConfig(venue="unknown_venue")
    with pytest.raises(ValueError):
        MemeEventConfig(delist_haircut_frac=-0.05)


# ---------------------------------------------------------------------------
# 2. Inverse-Liquidity Slippage Curve & Venue Fee Realism
# ---------------------------------------------------------------------------
def test_inverse_liquidity_slippage_curve_and_venue_fees() -> None:
    # Exact anchor: 2.0 bp at $100M/day, clamped to [2.0, 30.0] bp
    assert inverse_liquidity_slippage_bp(100_000_000.0) == pytest.approx(SLIP_REF_BP)
    assert inverse_liquidity_slippage_bp(500_000_000.0) == pytest.approx(SLIP_MIN_BP)
    assert inverse_liquidity_slippage_bp(20_000_000.0) == pytest.approx(10.0)
    assert inverse_liquidity_slippage_bp(10_000_000.0) == pytest.approx(20.0)
    assert inverse_liquidity_slippage_bp(5_000_000.0) == pytest.approx(SLIP_MAX_BP)
    assert inverse_liquidity_slippage_bp(1_000_000.0) == pytest.approx(SLIP_MAX_BP)
    # Fail-closed on None, zero, negative, NaN, bool
    assert inverse_liquidity_slippage_bp(None) == pytest.approx(SLIP_MAX_BP)
    assert inverse_liquidity_slippage_bp(0.0) == pytest.approx(SLIP_MAX_BP)
    assert inverse_liquidity_slippage_bp(-5e6) == pytest.approx(SLIP_MAX_BP)
    assert inverse_liquidity_slippage_bp(float("nan")) == pytest.approx(SLIP_MAX_BP)

    cfg_hl = MemeEventConfig(venue="hyperliquid")
    cfg_bn = MemeEventConfig(venue="binance")
    assert cfg_hl.resolved_taker_fee_bp() == pytest.approx(HL_PERP_TAKER_BP)
    assert cfg_bn.resolved_taker_fee_bp() == pytest.approx(BINANCE_PERP_TAKER_BP)


# ---------------------------------------------------------------------------
# 3. Funding Sign Convention (`-w * f`) & Exact Decimal NAV Conservation
# ---------------------------------------------------------------------------
def test_funding_sign_convention_positive_longs_pay_shorts_receive() -> None:
    d0 = date(2026, 1, 1)
    n = 45
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    # Constant prices (zero price PnL), constant positive funding = +0.01/day on ARB and 0 on BTC
    panel = MemeEventPanel(
        dates=dates,
        coins=("ARB", "BTC"),
        closes={"ARB": tuple(10.0 for _ in range(n)), "BTC": tuple(100_000.0 for _ in range(n))},
        qvol_usd={"ARB": tuple(100_000_000.0 for _ in range(n)), "BTC": tuple(5_000_000_000.0 for _ in range(n))},
        funding_daily={"ARB": tuple(0.01 for _ in range(n)), "BTC": tuple(0.0 for _ in range(n))},
        unlock_events=(
            UnlockScheduleEvent(
                coin="ARB",
                unlock_date=dates[30],
                announced_date=dates[5],
                unlock_pct_circulating=4.0,
                is_insider=True,
            ),
        ),
        meme_coins=(),
    )
    cfg = MemeEventConfig(starting_capital_usd=100_000.0, adl_haircut_frac=0.0)
    sim = simulate_meme_event_engine(panel, cfg, cost_mult=0.0, live=False)
    # ARB is SHORT during T-10..T+3 while positive funding = +0.01 -> short RECEIVES funding!
    assert Decimal(sim["accounting"]["price_pnl_usd_str"]) == Decimal("0.00")
    assert Decimal(sim["accounting"]["funding_pnl_usd_str"]) > Decimal("0.00")
    assert sim["accounting"]["conservation_residual_usd_str"] == "0.00"
    assert Decimal(sim["accounting"]["final_nav_usd_str"]) > Decimal("100000.00")


def test_exact_decimal_nav_conservation_zero_residual(baseline_sim: dict) -> None:
    acct = baseline_sim["accounting"]
    assert acct["rounding"] == "ROUND_HALF_UP"
    assert acct["conservation_residual_usd"] == 0.0
    assert acct["conservation_residual_usd_str"] == "0.00"

    nav0 = Decimal(acct["starting_capital_usd_str"])
    nav_end = Decimal(acct["final_nav_usd_str"])
    net_pnl = Decimal(acct["net_pnl_usd_str"])
    reconstructed = (
        Decimal(acct["price_pnl_usd_str"])
        + Decimal(acct["funding_pnl_usd_str"])
        - Decimal(acct["fee_cost_usd_str"])
        - Decimal(acct["slippage_cost_usd_str"])
        - Decimal(acct["delist_haircut_usd_str"])
        - Decimal(acct["adl_haircut_usd_str"])
    )
    assert nav_end - nav0 == net_pnl
    assert net_pnl == reconstructed
    assert len(baseline_sim["daily_dates"]) == len(baseline_sim["daily_net_returns"]) == 365


# ---------------------------------------------------------------------------
# 4. Delisting -15% Haircut Guard & Strict Meme Coin/Gross Caps
# ---------------------------------------------------------------------------
def test_mid_position_delisting_applies_explicit_15pct_haircut() -> None:
    d0 = date(2026, 1, 1)
    n = 48
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    # Coin trades cleanly then abruptly disappears mid-unlock-short on day 25
    arb_px = tuple(10.0 if i < 25 else None for i in range(n))
    arb_qv = tuple(50_000_000.0 if i < 25 else None for i in range(n))
    arb_fn = tuple(0.0 if i < 25 else None for i in range(n))
    panel = MemeEventPanel(
        dates=dates,
        coins=("ARB", "BTC"),
        closes={"ARB": arb_px, "BTC": tuple(90_000.0 for _ in range(n))},
        qvol_usd={"ARB": arb_qv, "BTC": tuple(4_000_000_000.0 for _ in range(n))},
        funding_daily={"ARB": arb_fn, "BTC": tuple(0.0 for _ in range(n))},
        unlock_events=(
            UnlockScheduleEvent(
                coin="ARB",
                unlock_date=dates[28],
                announced_date=dates[5],
                unlock_pct_circulating=5.0,
                is_insider=True,
            ),
        ),
        meme_coins=(),
    )
    cfg = MemeEventConfig(starting_capital_usd=100_000.0, delist_haircut_frac=DELIST_HAIRCUT_FRAC)
    sim = simulate_meme_event_engine(panel, cfg, cost_mult=0.0, live=False)
    assert sim["slippage_diagnostics"]["delist_events_hit"] == 1
    held_w_before = abs(sim["weights"][24]["ARB"])
    assert held_w_before > 0.0
    expected_haircut = (Decimal(str(held_w_before)) * Decimal("0.15") * Decimal("100000.00")).quantize(Decimal("0.01"))
    assert Decimal(sim["accounting"]["delist_haircut_usd_str"]) == expected_haircut
    assert sim["accounting"]["conservation_residual_usd_str"] == "0.00"
    # After delisting on day 25, coin weight is forced to 0
    assert "ARB" not in sim["weights"][25]


def test_strict_meme_single_coin_5pct_and_gross_125x_caps(baseline_sim: dict) -> None:
    sd = baseline_sim["slippage_diagnostics"]
    assert sd["max_observed_meme_coin_weight"] <= HARD_MAX_MEME_COIN_CAP + 1e-9
    assert sd["max_observed_meme_gross"] <= HARD_MAX_MEME_GROSS_CAP + 1e-9
    assert sd["max_observed_total_gross"] <= 2.0 + 1e-9
    assert sd["min_realized_slip_bp"] >= SLIP_MIN_BP - 1e-9
    assert sd["max_realized_slip_bp"] <= SLIP_MAX_BP + 1e-9
    assert sd["delist_events_hit"] >= 1  # Fixture DELISTMEME exercises delisting guard


# ---------------------------------------------------------------------------
# 5. Sleeve-Specific Mechanics: Unlock Zero-Beta, Announcement Causality, New-Listing Traps
# ---------------------------------------------------------------------------
def test_sleeve2_cliff_unlock_exact_zero_market_beta_and_causal_announcement(baseline_sim: dict) -> None:
    s2 = baseline_sim["sleeve_attribution"]["cliff_unlock_hedged_short"]
    assert s2["unlock_events_traded"] >= 5
    assert s2["active_days"] >= 40
    # 1:1 BTC/ETH beta-hedged overlay MUST have exact causal market beta == 0
    assert s2["max_abs_causal_market_beta"] < 1e-9

    # Verify strict announcement causality: an unlock announced AFTER decision day produces ZERO weight before announcement
    d0 = date(2026, 2, 1)
    n = 40
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    panel = MemeEventPanel(
        dates=dates,
        coins=("OP", "BTC", "ETH"),
        closes={
            "OP": tuple(2.0 + 0.01 * i for i in range(n)),
            "BTC": tuple(90_000.0 + 100.0 * i for i in range(n)),
            "ETH": tuple(3_000.0 + 5.0 * i for i in range(n)),
        },
        qvol_usd={
            "OP": tuple(60_000_000.0 for _ in range(n)),
            "BTC": tuple(4_000_000_000.0 for _ in range(n)),
            "ETH": tuple(2_000_000_000.0 for _ in range(n)),
        },
        funding_daily={c: tuple(0.0 for _ in range(n)) for c in ("OP", "BTC", "ETH")},
        unlock_events=(
            UnlockScheduleEvent(
                coin="OP",
                unlock_date=dates[25],
                announced_date=dates[20],  # Only announced at T-5d (NOT T-10d!)
                unlock_pct_circulating=3.0,
            ),
        ),
        meme_coins=(),
    )
    sim = simulate_meme_event_engine(panel, MemeEventConfig(), live=False)
    s2_w = sim["sleeve_weights"]["cliff_unlock_hedged_short"]
    # Before announcement date (days 15..19 = T-10..T-6), MUST be flat!
    for t in range(0, 20):
        assert s2_w[t] == {}
    # On and after announcement date (days 20..28 = T-5..T+3), OP is short & BTC/ETH long
    for t in range(20, 29):
        assert s2_w[t]["OP"] < 0.0
        assert s2_w[t]["BTC"] > 0.0 and s2_w[t]["ETH"] > 0.0
    # On day 29 (T+4d), cleanly exited flat!
    assert s2_w[29] == {}


def test_sleeve3_new_listing_lifecycle_filters_sub_3m_traps_and_enforces_age_window(
    fixture_panel: MemeEventPanel,
    baseline_sim: dict,
) -> None:
    s3 = baseline_sim["sleeve_attribution"]["new_listing_post_hype_cycle"]
    diag = s3["listing_diagnostics"]
    assert diag["qualified_listings"] == 3
    assert diag["rejected_illiquid_traps"] == 1
    assert "TRAPCOIN" in diag["rejected_trap_symbols"]
    assert set(diag["qualified_symbols"]) == {"NEWMEME1", "NEWMEME2", "NEWMEME3"}

    s3_w = baseline_sim["sleeve_weights"]["new_listing_post_hype_cycle"]
    # TRAPCOIN must NEVER receive any weight on any day
    assert all("TRAPCOIN" not in w for w in s3_w)

    # For NEWMEME1, verify zero weight during age 0..6 and age > 30, active short during age 7..30
    list_idx = fixture_panel.dates.index(fixture_panel.listing_dates["NEWMEME1"])
    for t in range(0, list_idx + 7):
        assert "NEWMEME1" not in s3_w[t]
    active_in_window = [t for t in range(list_idx + 7, list_idx + 31) if "NEWMEME1" in s3_w[t]]
    assert len(active_in_window) >= 18
    for t in active_in_window:
        assert s3_w[t]["NEWMEME1"] < 0.0
        assert s3_w[t].get("BTC", 0.0) > 0.0
    for t in range(list_idx + 31, len(fixture_panel.dates)):
        assert "NEWMEME1" not in s3_w[t]


def test_sleeve1_enforces_30_closed_bars_and_5m_adv_gates() -> None:
    d0 = date(2026, 1, 1)
    n = 60
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    # DOGE liquid ($50M) with realistic vol, MOG illiquid ($2M < $5M), FROZEN constant-price coin fails closed
    doge_px = [0.20]
    mog_px = [0.001]
    for i in range(1, n):
        step = 0.025 if i % 2 == 0 else -0.008
        doge_px.append(doge_px[-1] * (1.0 + step))
        mog_px.append(mog_px[-1] * (1.0 + step))
    panel = MemeEventPanel(
        dates=dates,
        coins=("DOGE", "MOG", "FROZEN", "BTC"),
        closes={
            "DOGE": tuple(doge_px),
            "MOG": tuple(mog_px),
            "FROZEN": tuple(1.0 for _ in range(n)),
            "BTC": tuple(90_000.0 for _ in range(n)),
        },
        qvol_usd={
            "DOGE": tuple(50_000_000.0 for _ in range(n)),
            "MOG": tuple(2_000_000.0 for _ in range(n)),
            "FROZEN": tuple(50_000_000.0 for _ in range(n)),
            "BTC": tuple(4_000_000_000.0 for _ in range(n)),
        },
        funding_daily={
            "DOGE": tuple(0.0015 for _ in range(n)),
            "MOG": tuple(0.0020 for _ in range(n)),
            "FROZEN": tuple(0.0020 for _ in range(n)),
            "BTC": tuple(0.0002 for _ in range(n)),
        },
        meme_coins=("DOGE", "MOG", "FROZEN"),
    )
    sim = simulate_meme_event_engine(panel, MemeEventConfig(), live=False)
    s1_w = sim["sleeve_weights"]["meme_basket_carry_trend_fade"]
    # Before 30 completed closed bars (indices 0..28 -> counts 1..29), Sleeve 1 must be flat!
    for t in range(29):
        assert s1_w[t] == {}
    # MOG (<$5M ADV) and FROZEN (zero realized volatility) must NEVER trade in Sleeve 1
    assert all("MOG" not in w and "FROZEN" not in w for w in s1_w)
    # DOGE trades after bar 29 (>=30 closed bars & >=$5M ADV)
    assert any("DOGE" in w for w in s1_w[29:])


def test_adl_haircut_guard_clips_extreme_cascade_windfall_with_zero_residual() -> None:
    d0 = date(2026, 3, 1)
    n = 42
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    # ARB suffers an extreme -50% liquidation cascade on day 25 while Sleeve 2 is SHORT
    arb_px = [10.0 if i < 25 else 5.0 for i in range(n)]
    panel = MemeEventPanel(
        dates=dates,
        coins=("ARB", "BTC"),
        closes={"ARB": tuple(arb_px), "BTC": tuple(90_000.0 for _ in range(n))},
        qvol_usd={"ARB": tuple(80_000_000.0 for _ in range(n)), "BTC": tuple(4_000_000_000.0 for _ in range(n))},
        funding_daily={"ARB": tuple(0.0 for _ in range(n)), "BTC": tuple(0.0 for _ in range(n))},
        unlock_events=(
            UnlockScheduleEvent(
                coin="ARB",
                unlock_date=dates[28],
                announced_date=dates[5],
                unlock_pct_circulating=5.0,
                is_insider=True,
            ),
        ),
        meme_coins=(),
    )
    sim = simulate_meme_event_engine(panel, MemeEventConfig(), cost_mult=0.0, live=False)
    assert sim["slippage_diagnostics"]["adl_events_hit"] == 1
    assert Decimal(sim["accounting"]["adl_haircut_usd_str"]) > Decimal("0.00")
    assert sim["accounting"]["conservation_residual_usd_str"] == "0.00"


# ---------------------------------------------------------------------------
# 6. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_invariance_and_null_control(fixture_panel: MemeEventPanel) -> None:
    audit = verify_meme_lookahead_invariance(fixture_panel, cutoff_idx=180, seed=20261123, n_null_trials=12)
    assert audit["passed"] is True
    assert audit["prefix_identical"] is True
    assert audit["base_prefix_sha256_16"] == audit["mutated_prefix_sha256_16"]
    assert len(audit["base_prefix_sha256_16"]) == 16
    assert audit["weight_mismatches"] == 0
    assert audit["return_mismatches"] == 0
    assert audit["sleeve_mismatches"] == 0

    null_c = audit["null_control"]
    assert null_c["n_trials"] == 12
    assert null_c["strategy_beats_null_mean"] is True
    assert null_c["base_sharpe"] > null_c["null_mean_sharpe"]


# ---------------------------------------------------------------------------
# 7. Cost Stress (1x/1.5x/2x/3x), 7-Crisis Stress, Purged WF OOS, CSCV PBO, DSR, ENB, Capacity
# ---------------------------------------------------------------------------
def test_cost_stress_monotonicity_and_breakeven(fixture_panel: MemeEventPanel) -> None:
    cs = run_meme_cost_stress(fixture_panel, live=False)
    assert cs["multipliers"] == [1.0, 1.5, 2.0, 3.0]
    assert cs["monotonic"] is True
    assert cs["cost_breakeven_mult"] > 2.0
    row_2x = next(r for r in cs["rows"] if r["cost_mult"] == 2.0)
    assert row_2x["positive_net_return"] is True
    assert row_2x["net_sharpe"] > 0.0


def test_seven_crisis_stress_replay_covers_all_canonical_crises() -> None:
    crises = run_seven_crisis_meme_stress(seed=20261123, live=False)
    assert crises["total_scenarios"] == 7
    expected_ids = {"2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"}
    assert {s["crisis_id"] for s in crises["scenarios"]} == expected_ids
    assert crises["insolvency_count"] == 0
    assert crises["all_survived"] is True
    assert crises["worst_crisis_drawdown"] < 0.25


def test_meucci_enb_and_orthogonality_across_three_sleeves(baseline_sim: dict) -> None:
    orth = baseline_sim["orthogonality"]
    assert orth["active_sleeves"] == 3
    assert 1.5 <= orth["effective_num_bets"] <= 3.0
    assert abs(orth["max_offdiag_corr"]) < 0.70

    # Pure unit test of Meucci ENB boundaries: orthogonal -> ~3.0, identical -> 1.0
    s_a = [math.sin(0.3 * i) for i in range(120)]
    s_b = [math.cos(0.3 * i) for i in range(120)]
    s_c = [math.sin(0.7 * i + 0.4) for i in range(120)]
    enb_orth = compute_meucci_enb({"a": s_a, "b": s_b, "c": s_c})["effective_num_bets"]
    enb_col = compute_meucci_enb({"a": s_a, "b": s_a, "c": s_a})["effective_num_bets"]
    assert enb_orth > 2.85
    assert enb_col == pytest.approx(1.0, abs=1e-3)


def test_dsr_pbo_purged_wf_and_almgren_chriss_capacity(full_summary: dict) -> None:
    dsr = full_summary["dsr_discipline"]
    assert dsr["n_trials"] == FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert dsr["firm_sr_sd"] == pytest.approx(FIRM_SR_SD)
    assert 0.0 <= dsr["psr"] <= 1.0
    assert 0.0 <= dsr["dsr"] <= 1.0

    pbo = full_summary["cscv_pbo"]
    assert pbo["n_splits"] == 8
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 0.35

    pwf = full_summary["purged_walk_forward_oos"]
    assert pwf["purge_bars"] == 5
    assert pwf["embargo_bars"] == 5
    assert pwf["n_folds"] == 5
    for fold in pwf["folds"]:
        # Verify explicit 5-bar purge gap between train_end and test_start
        assert fold["test_range"][0] - fold["train_range"][1] >= 5

    cap = full_summary["capacity_decay"]
    assert len(cap["tiers"]) == 5
    aums = [t["aum_usd"] for t in cap["tiers"]]
    assert aums == [100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    # Net Sharpe decays monotonically as AUM grows
    srs = [t["net_sharpe"] for t in cap["tiers"]]
    assert all(srs[i] >= srs[i + 1] - 1e-6 for i in range(len(srs) - 1))
    assert cap["breakeven_aum_usd"] > 100_000.0


def test_var_cvar_monotonicity_and_strict_rfc8259_json(full_summary: dict) -> None:
    nm = full_summary["baseline"]["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-9
    assert nm["var_99"] <= nm["cvar_99"] + 1e-9
    assert nm["var_95"] <= nm["var_99"] + 1e-9
    assert nm["cvar_95"] <= nm["cvar_99"] + 1e-9

    assert len(full_summary["summary_sha256"]) == 64
    raw_json = dumps_strict_json(full_summary)
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json
    parsed = json.loads(raw_json)
    assert parsed["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert parsed["live_order_capable"] is False
    assert parsed["fee_schedule_verified"] is False


def test_deterministic_reproducibility(fixture_panel: MemeEventPanel) -> None:
    sim_a = simulate_meme_event_engine(fixture_panel, MemeEventConfig(), live=False)
    sim_b = simulate_meme_event_engine(fixture_panel, MemeEventConfig(), live=False)
    assert sim_a["prefix_sha256_16"] == sim_b["prefix_sha256_16"]
    assert sim_a["accounting"] == sim_b["accounting"]
    assert sim_a["daily_net_returns"] == sim_b["daily_net_returns"]


# ---------------------------------------------------------------------------
# 8. Symbol Canonicalization & Isolated On-Disk Panel Loader
# ---------------------------------------------------------------------------
def test_canonical_symbol_and_canonical_meme_list() -> None:
    assert len(CANONICAL_MEME_COINS) == 22
    assert canonical_symbol("kPEPE") == "PEPE"
    assert canonical_symbol("1000PEPEUSDT") == "PEPE"
    assert canonical_symbol("1000SHIBUSDT") == "SHIB"
    assert canonical_symbol("DOGEUSDT") == "DOGE"
    assert canonical_symbol("WIF-PERP") == "WIF"


def test_load_meme_event_panel_from_disk_reads_all_six_sources(tmp_path: Path) -> None:
    import pandas as pd

    # Create on-disk research directories under tmp_path
    (tmp_path / "data" / "events").mkdir(parents=True)
    (tmp_path / "data" / "universe_ohlcv").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "d1").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "live" / "d1").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "live" / "funding").mkdir(parents=True)
    (tmp_path / "data" / "funding_raw").mkdir(parents=True)
    (tmp_path / "data" / "unlocks" / "insiders").mkdir(parents=True)

    # 1. data/events/sectors.json with dynamic sector-mapped meme "CATMEME"
    (tmp_path / "data" / "events" / "sectors.json").write_text(
        json.dumps({"meme-token": ["DOGE", "PEPE", "CATMEME"], "layer-1": ["BTC", "ETH"]}),
        encoding="utf-8",
    )

    idx = pd.date_range("2026-01-01", periods=45, freq="D")

    # 2. data/universe_ohlcv/BTCUSDT.parquet & CATMEMEUSDT.parquet
    pd.DataFrame(
        {"open": 90_000.0, "high": 91_000.0, "low": 89_000.0, "close": 90_500.0, "volume": 40_000.0, "qvol": 3.6e9, "trades": 1000},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "BTCUSDT.parquet")
    pd.DataFrame(
        {"open": 0.5, "high": 0.55, "low": 0.48, "close": [0.5 + 0.005 * i for i in range(45)], "volume": 2e7, "qvol": 1.2e7, "trades": 500},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "CATMEMEUSDT.parquet")

    # 3. data/hl/d1/kPEPE.parquet & data/hl/live/d1/kPEPE.parquet (live overrides newer tail)
    pd.DataFrame(
        {"o": 0.01, "h": 0.012, "l": 0.009, "c": [0.01 + 0.0001 * i for i in range(40)], "v": 8e9},
        index=idx[:40],
    ).to_parquet(tmp_path / "data" / "hl" / "d1" / "kPEPE.parquet")
    pd.DataFrame(
        {"o": 0.014, "h": 0.015, "l": 0.013, "c": [0.014 + 0.0002 * i for i in range(10)], "v": 9e9},
        index=idx[35:],
    ).to_parquet(tmp_path / "data" / "hl" / "live" / "d1" / "kPEPE.parquet")

    # 4a. Hyperliquid native 1h funding (`data/hl/live/funding/kPEPE.parquet`: 24 x 0.000025 = 0.0006/day)
    hl_f_idx = pd.date_range("2026-01-01 00:00:00", periods=45 * 24, freq="h")
    pd.DataFrame({"rate": [0.000025] * len(hl_f_idx)}, index=hl_f_idx).to_parquet(
        tmp_path / "data" / "hl" / "live" / "funding" / "kPEPE.parquet"
    )
    # 4b. Binance funding_raw (`data/funding_raw/1000PEPEUSDT.parquet`: 3 x 0.0005 = 0.0015/day)
    f_rows = []
    for d in idx:
        for hr in (0, 8, 16):
            f_rows.append({"t": d + pd.Timedelta(hours=hr), "rate": 0.0005})
    pd.DataFrame(f_rows).to_parquet(tmp_path / "data" / "funding_raw" / "1000PEPEUSDT.parquet")

    # 5. data/unlocks/CATMEME.parquet + insiders marker with explicit vintage observed_ts_ms & 5% cliff unlock on day 30
    u_vals = [1_000_000.0 if i < 30 else 1_050_000.0 for i in range(45)]
    obs_ms = [mod._iso_date_close_ms(d.date().isoformat()) for d in idx]
    pd.DataFrame({"unlocked": u_vals, "observed_ts_ms": obs_ms}, index=idx).to_parquet(
        tmp_path / "data" / "unlocks" / "CATMEME.parquet"
    )
    pd.DataFrame({"unlocked": u_vals, "observed_ts_ms": obs_ms}, index=idx).to_parquet(
        tmp_path / "data" / "unlocks" / "insiders" / "CATMEME.parquet"
    )

    panel = load_meme_event_panel_from_disk(tmp_path, venue="hyperliquid", as_of_utc="2026-02-15T12:00:00Z")
    assert panel.provenance == "ON_DISK_RESEARCH_PANEL"
    assert set(panel.coins) == {"BTC", "CATMEME", "PEPE"}
    assert "CATMEME" in panel.meme_coins
    assert "PEPE" in panel.meme_coins
    # Closed-bar cutoff: 2026-02-15T12:00Z -> last closed daily bar open is 2026-02-14
    assert panel.dates[-1] == "2026-02-14"
    # Hyperliquid uses native HL funding (24 x 0.000025 = 0.0006), NOT Binance funding_raw (0.0015)!
    assert panel.funding_daily["PEPE"][0] == pytest.approx(0.0006)
    # Binance venue reads funding_raw (3 x 0.0005 = 0.0015)
    panel_bn = load_meme_event_panel_from_disk(tmp_path, venue="binance", as_of_utc="2026-02-15T12:00:00Z")
    assert panel_bn.funding_daily["PEPE"][0] == pytest.approx(0.0015)
    # 5.0% realized insider cliff unlock detected from data/unlocks — stamped post-observation (NEVER backdated!)
    assert len(panel.unlock_events) == 1
    assert panel.unlock_events[0].coin == "CATMEME"
    assert panel.unlock_events[0].unlock_pct_circulating == pytest.approx(5.0)
    assert panel.unlock_events[0].is_insider is True
    assert panel.unlock_events[0].announced_date == panel.unlock_events[0].unlock_date
    assert panel.unlock_events[0].is_realized_ex_post is True

    # Run end-to-end simulation on loaded on-disk panel
    sim = simulate_meme_event_engine(panel, MemeEventConfig(), live=False)
    assert sim["accounting"]["conservation_residual_usd_str"] == "0.00"


def test_load_meme_event_panel_from_disk_handles_empty_root_honestly(tmp_path: Path) -> None:
    panel = load_meme_event_panel_from_disk(tmp_path)
    assert panel.provenance == "ON_DISK_EMPTY"
    assert panel.dates == ()
    assert panel.coins == ()


def test_panel_rejects_non_monotonic_dates_and_bad_lengths() -> None:
    with pytest.raises(ValueError):
        MemeEventPanel(
            dates=("2026-01-02", "2026-01-01"),
            coins=("BTC",),
            closes={"BTC": (90_000.0, 91_000.0)},
            qvol_usd={"BTC": (1e9, 1e9)},
            funding_daily={"BTC": (0.0, 0.0)},
        )
    with pytest.raises(ValueError):
        MemeEventPanel(
            dates=("2026-01-01", "2026-01-02"),
            coins=("BTC",),
            closes={"BTC": (90_000.0,)},
            qvol_usd={"BTC": (1e9, 1e9)},
            funding_daily={"BTC": (0.0, 0.0)},
        )


def test_helper_metrics_edge_cases() -> None:
    # PSR/DSR on short/flat series fails closed cleanly
    d_short = compute_psr_dsr([0.001] * 5)
    assert d_short["psr"] == 0.0
    assert d_short["dsr"] == 0.0
    # CSCV PBO and Purged WF OOS validate inputs cleanly
    assert compute_cscv_pbo([[0.001] * 20])["pbo"] == 0.0
    with pytest.raises(ValueError):
        compute_cscv_pbo([[0.001] * 40, [0.002] * 40], n_splits=5)
    with pytest.raises(ValueError):
        run_meme_purged_walk_forward_oos([])
    # Almgren-Chriss capacity handles zero/negative gross return cleanly
    cap_neg = compute_meme_aum_capacity_decay(
        [-0.002, -0.001, -0.003] * 20,
        annual_turnover=10.0,
        base_fee_bp=4.5,
        base_slippage_bp=5.0,
        effective_adv_usd=50_000_000.0,
    )
    assert cap_neg["breakeven_aum_usd"] == 0.0
    assert cap_neg["zero_alpha_aum_usd"] == 0.0


# ---------------------------------------------------------------------------
# 9. Adversarial Audit W17-A Regressions (Realized Unlocks, Unit Prefix, HL Funding, Embargo, Stress)
# ---------------------------------------------------------------------------
def test_w17a_realized_unlocks_never_backdated_and_future_jumps_dropped(tmp_path: Path) -> None:
    import pandas as pd

    (tmp_path / "data" / "universe_ohlcv").mkdir(parents=True)
    (tmp_path / "data" / "unlocks").mkdir(parents=True)

    idx = pd.date_range("2026-01-01", periods=45, freq="D")
    pd.DataFrame(
        {"open": 90_000.0, "high": 91_000.0, "low": 89_000.0, "close": 90_000.0, "volume": 40_000.0, "qvol": 4e9},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "BTCUSDT.parquet")
    pd.DataFrame(
        {"open": 1.0, "high": 1.05, "low": 0.95, "close": [1.0 + 0.01 * i for i in range(45)], "volume": 5e7, "qvol": 6e7},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "ARBUSDT.parquet")

    # Realized jump #1 on day 25 (+5%), realized jump #2 on day 40 (+10%, AFTER as_of_utc!)
    u_vals = []
    obs_ms = []
    for i, d_ts in enumerate(idx):
        if i < 25:
            u_vals.append(1_000_000.0)
        elif i < 40:
            u_vals.append(1_050_000.0)
        else:
            u_vals.append(1_155_000.0)
        obs_ms.append(mod._iso_date_close_ms(d_ts.date().isoformat()))
    pd.DataFrame({"unlocked": u_vals, "observed_ts_ms": obs_ms}, index=idx).to_parquet(
        tmp_path / "data" / "unlocks" / "ARB.parquet"
    )

    # Load with as_of_utc closing day 35 (2026-02-05 open -> closed at 2026-02-06T00:00Z)
    panel = load_meme_event_panel_from_disk(
        tmp_path,
        venue="hyperliquid",
        as_of_utc="2026-02-06T12:00:00Z",
        unlock_announce_lead_days=30,
    )
    # Day 40 jump (> as_of_utc) MUST be dropped; only day 25 (2026-01-26) survives!
    assert len(panel.unlock_events) == 1
    ev = panel.unlock_events[0]
    assert ev.unlock_date == "2026-01-26"
    # Realized jump MUST NOT be backdated to unlock_date - 30d!
    assert ev.announced_date == "2026-01-26"
    assert ev.announced_ts_ms == mod._iso_date_close_ms("2026-01-26")
    assert ev.unlock_ts_ms == mod._iso_date_close_ms("2026-01-26")
    assert ev.is_realized_ex_post is True

    # Running simulator: ZERO pre-unlock short before unlock_date (indices 0..24)!
    sim = simulate_meme_event_engine(panel, MemeEventConfig(), live=False)
    s2_w = sim["sleeve_weights"]["cliff_unlock_hedged_short"]
    for t in range(25):
        assert s2_w[t] == {}, f"Realized unlock leaked pre-unlock short on day {t}!"
    # Post-observation (day 25..28 = T+0..T+3) may trade causally after observation
    assert s2_w[25].get("ARB", 0.0) < 0.0


def test_w17a_contract_unit_prefix_normalization_and_future_overlap_invariance(tmp_path: Path) -> None:
    import pandas as pd

    assert mod.contract_unit_multiplier("kPEPE") == 1_000.0
    assert mod.contract_unit_multiplier("1000PEPEUSDT") == 1_000.0
    assert mod.contract_unit_multiplier("1000000MOGUSDT") == 1_000_000.0
    assert mod.contract_unit_multiplier("DOGEUSDT") == 1.0

    (tmp_path / "data" / "universe_ohlcv").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "d1").mkdir(parents=True)

    idx = pd.date_range("2026-01-01", periods=15, freq="D")
    # 1000PEPEUSDT (0.015 per 1000 PEPE) + kPEPE (0.015 per 1000 PEPE) + 1000000MOGUSDT (1.50 per 1M MOG)
    pd.DataFrame(
        {"open": 0.015, "high": 0.016, "low": 0.014, "close": 0.015, "volume": 1e7, "qvol": 1.5e8},
        index=idx[:10],
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "1000PEPEUSDT.parquet")
    pd.DataFrame(
        {"o": 0.015, "h": 0.016, "l": 0.014, "c": 0.015, "v": 1e7},
        index=idx[5:],
    ).to_parquet(tmp_path / "data" / "hl" / "d1" / "kPEPE.parquet")
    pd.DataFrame(
        {"open": 1.50, "high": 1.60, "low": 1.40, "close": 1.50, "volume": 1e6, "qvol": 5e7},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "1000000MOGUSDT.parquet")

    # Unprefixed FOO: Binance has 1.0 on days 0..14; HL initially has 1.0 on days 0..9
    pd.DataFrame(
        {"open": 1.0, "high": 1.05, "low": 0.95, "close": 1.0, "volume": 1e7, "qvol": 1e7},
        index=idx,
    ).to_parquet(tmp_path / "data" / "universe_ohlcv" / "FOOUSDT.parquet")
    pd.DataFrame(
        {"o": 1.0, "h": 1.05, "l": 0.95, "c": 1.0, "v": 1e7},
        index=idx[:10],
    ).to_parquet(tmp_path / "data" / "hl" / "d1" / "FOO.parquet")

    p1 = load_meme_event_panel_from_disk(tmp_path, venue="hyperliquid")
    assert p1.closes["PEPE"][0] == pytest.approx(0.000015, rel=1e-9)
    assert p1.closes["PEPE"][14] == pytest.approx(0.000015, rel=1e-9)
    assert p1.closes["MOG"][0] == pytest.approx(0.0000015, rel=1e-9)
    foo_before = p1.closes["FOO"][:10]

    # Now append FUTURE incompatible 1000x unprefixed rows on HL days 10..14 -> MUST NOT rescale past 0..9
    # and MUST reject the unmapped >5x discontinuity on days 10..14!
    pd.DataFrame(
        {"o": [1.0] * 10 + [1000.0] * 5, "h": [1.05] * 10 + [1050.0] * 5, "l": [0.95] * 10 + [950.0] * 5, "c": [1.0] * 10 + [1000.0] * 5, "v": 1e7},
        index=idx,
    ).to_parquet(tmp_path / "data" / "hl" / "d1" / "FOO.parquet")

    p2 = load_meme_event_panel_from_disk(tmp_path, venue="hyperliquid")
    assert p2.closes["FOO"][:10] == foo_before
    # Days 10..14 stay at Binance 1.0 (incompatible unmapped 1000x HL discontinuity rejected!)
    for i in range(10, 15):
        assert p2.closes["FOO"][i] == pytest.approx(1.0)


def test_w17a_hyperliquid_uses_native_funding_only_and_marks_missing_unknown(tmp_path: Path) -> None:
    import pandas as pd

    (tmp_path / "data" / "hl" / "d1").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "stats").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "carry").mkdir(parents=True)
    (tmp_path / "data" / "hl" / "live" / "funding").mkdir(parents=True)
    (tmp_path / "data" / "funding_raw").mkdir(parents=True)

    idx = pd.date_range("2026-01-01", periods=10, freq="D")
    for sym, px in (("BTC", 90_000.0), ("DOGE", 0.20), ("SHIB", 0.02), ("kPEPE", 0.015), ("WIF", 2.0)):
        pd.DataFrame({"o": px, "h": px * 1.02, "l": px * 0.98, "c": px, "v": 5e8}, index=idx).to_parquet(
            tmp_path / "data" / "hl" / "d1" / f"{sym}.parquet"
        )

    # Plant decoy Binance funding_raw for EVERY coin (distinct value 0.0099/day!)
    for fname in ("DOGEUSDT", "1000SHIBUSDT", "1000PEPEUSDT", "WIFUSDT"):
        f_rows = [{"t": d + pd.Timedelta(hours=h), "rate": 0.0033} for d in idx for h in (0, 8, 16)]
        pd.DataFrame(f_rows).to_parquet(tmp_path / "data" / "funding_raw" / f"{fname}.parquet")

    # HL native source 1: data/hl/stats/funding_rate.parquet (annualized sum_funding = 0.365 -> 0.001/day!)
    pd.DataFrame(
        [{"time": d, "coin": "DOGE", "sum_funding": 0.365} for d in idx]
    ).to_parquet(tmp_path / "data" / "hl" / "stats" / "funding_rate.parquet")

    # HL native source 2: data/hl/carry/SHIB_funding.parquet (24 x 0.0001 = 0.0024/day)
    h_idx = pd.date_range("2026-01-01 00:00:00", periods=10 * 24, freq="h")
    pd.DataFrame({"rate": [0.0001] * len(h_idx)}, index=h_idx).to_parquet(
        tmp_path / "data" / "hl" / "carry" / "SHIB_funding.parquet"
    )

    # HL native source 3: data/hl/live/funding/kPEPE.parquet (24 x 0.00005 = 0.0012/day)
    pd.DataFrame({"rate": [0.00005] * len(h_idx)}, index=h_idx).to_parquet(
        tmp_path / "data" / "hl" / "live" / "funding" / "kPEPE.parquet"
    )
    # WIF has NO Hyperliquid funding file (ONLY Binance funding_raw decoy!)

    p_hl = load_meme_event_panel_from_disk(tmp_path, venue="hyperliquid")
    assert p_hl.funding_daily["DOGE"][0] == pytest.approx(0.001, rel=1e-9)
    assert p_hl.funding_daily["SHIB"][0] == pytest.approx(0.0024, rel=1e-9)
    assert p_hl.funding_daily["PEPE"][0] == pytest.approx(0.0012, rel=1e-9)
    # WIF MUST remain None on Hyperliquid (NEVER fall back to Binance funding_raw!)
    assert all(v is None for v in p_hl.funding_daily["WIF"])

    # On venue="binance", funding_raw IS used (3 x 0.0033 = 0.0099/day)
    p_bn = load_meme_event_panel_from_disk(tmp_path, venue="binance")
    assert p_bn.funding_daily["WIF"][0] == pytest.approx(0.0099, rel=1e-9)
    assert p_bn.funding_daily["DOGE"][0] == pytest.approx(0.0099, rel=1e-9)

    # Missing funding prints on held positions MUST be counted in missing_funding_bars
    d0 = date(2026, 1, 1)
    n = 40
    dates_m = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    miss_panel = MemeEventPanel(
        dates=dates_m,
        coins=("ARB", "BTC"),
        closes={"ARB": tuple(10.0 for _ in range(n)), "BTC": tuple(90_000.0 for _ in range(n))},
        qvol_usd={"ARB": tuple(80_000_000.0 for _ in range(n)), "BTC": tuple(4_000_000_000.0 for _ in range(n))},
        funding_daily={"ARB": tuple(None for _ in range(n)), "BTC": tuple(0.0 for _ in range(n))},
        unlock_events=(
            UnlockScheduleEvent(
                coin="ARB",
                unlock_date=dates_m[25],
                announced_date=dates_m[5],
                unlock_pct_circulating=4.0,
            ),
        ),
        meme_coins=(),
        venue="hyperliquid",
    )
    sim_miss = simulate_meme_event_engine(miss_panel, MemeEventConfig(), live=False)
    assert sim_miss["missing_funding_bars"] > 0
    assert sim_miss["funding_complete"] is False


def test_w17a_embargo_constrains_meme_folds_and_crisis_stress_labeled_synthetic() -> None:
    # Build two synthetic config return streams over 260 bars
    n = 260
    cfg_a = [0.002 if i % 2 == 0 else -0.0005 for i in range(n)]
    cfg_b = [0.001 if i % 3 == 0 else -0.0002 for i in range(n)]
    grid = [("cfg_a", cfg_a), ("cfg_b", cfg_b)]

    wf0 = run_meme_purged_walk_forward_oos(grid, n_folds=4, purge_bars=5, embargo_bars=0)
    wf12 = run_meme_purged_walk_forward_oos(grid, n_folds=4, purge_bars=5, embargo_bars=12)

    # Embargo=12 MUST push every subsequent fold's test start cleanly past prev_test_end + 12!
    for k in range(1, len(wf12["folds"])):
        prev_end = wf12["folds"][k - 1]["test_range"][1]
        cur_start = wf12["folds"][k]["test_range"][0]
        assert cur_start >= prev_end + 12
    assert wf12["folds"][1]["test_range"][0] != wf0["folds"][1]["test_range"][0]

    # Inject huge +50.0 spikes strictly inside EVERY fold's embargo window [test_end, embargo_until):
    # NO embargoed bar may enter training OR scoring of ANY fold!
    corrupted_a = list(cfg_a)
    corrupted_b = list(cfg_b)
    for f in wf12["folds"]:
        e_lo, e_hi = f["embargo_range"]
        for idx in range(e_lo, e_hi):
            corrupted_a[idx] = -50.0
            corrupted_b[idx] = 50.0
    wf12_corrupt = run_meme_purged_walk_forward_oos(
        [("cfg_a", corrupted_a), ("cfg_b", corrupted_b)],
        n_folds=4,
        purge_bars=5,
        embargo_bars=12,
    )
    assert wf12_corrupt["folds"] == wf12["folds"]
    assert wf12_corrupt["aggregate_oos_sharpe"] == wf12["aggregate_oos_sharpe"]

    # 7-crisis stress MUST be explicitly tagged synthetic
    crises = run_seven_crisis_meme_stress(seed=20261123, live=False)
    assert crises["is_synthetic_stress"] is True
    assert crises["historical_replay_verified"] is False
    for sc in crises["scenarios"]:
        assert sc["is_synthetic_stress"] is True
        assert sc["historical_replay_verified"] is False


def test_w17a_vintage_free_unlock_parquet_skipped_and_explicit_published_ts_ms_honored(
    tmp_path: Path,
) -> None:
    """Codex re-audit regression:
    (a) Vintage-free unlock parquet (`unlocked` column only, matching apex/data/unlocks.py)
        MUST produce 0 unlock events in load_meme_event_panel_from_disk (never stamped as realized).
    (b) Unlock parquet WITH explicit `published_ts_ms` preserves exact `published_ts_ms` as
        `announced_ts_ms`, enforces as_of_utc cutoff against `published_ts_ms`, and trades
        causally strictly after `announced_ts_ms`.
    """
    import pandas as pd

    idx = pd.date_range("2026-01-01", periods=45, freq="D")

    # --- (a) Vintage-free unlock parquet (`unlocked` only) -> 0 events, skipped fail-closed ---
    root_vf = tmp_path / "vintage_free"
    (root_vf / "data" / "universe_ohlcv").mkdir(parents=True)
    (root_vf / "data" / "unlocks").mkdir(parents=True)

    pd.DataFrame(
        {"open": 90_000.0, "high": 91_000.0, "low": 89_000.0, "close": 90_000.0, "volume": 40_000.0, "qvol": 4e9},
        index=idx,
    ).to_parquet(root_vf / "data" / "universe_ohlcv" / "BTCUSDT.parquet")
    pd.DataFrame(
        {"open": 1.0, "high": 1.05, "low": 0.95, "close": [1.0 + 0.01 * i for i in range(45)], "volume": 5e7, "qvol": 6e7},
        index=idx,
    ).to_parquet(root_vf / "data" / "universe_ohlcv" / "ARBUSDT.parquet")

    # Vintage-free schedule matching apex/data/unlocks.py schema (ONLY `unlocked` column!)
    u_vf = [1_000_000.0 if i < 25 else 1_060_000.0 for i in range(45)]
    pd.DataFrame({"unlocked": u_vf}, index=idx).to_parquet(root_vf / "data" / "unlocks" / "ARB.parquet")

    panel_vf = load_meme_event_panel_from_disk(root_vf, venue="hyperliquid", as_of_utc="2026-02-15T12:00:00Z")
    assert len(panel_vf.unlock_events) == 0
    assert panel_vf.skipped_unverified_vintage_unlocks == 1
    sim_vf = simulate_meme_event_engine(panel_vf, MemeEventConfig(), live=False)
    assert all(w == {} for w in sim_vf["sleeve_weights"]["cliff_unlock_hedged_short"])

    # --- (b) Explicit `published_ts_ms` column -> exact announced_ts_ms & causal trading ---
    root_pub = tmp_path / "with_published_ts_ms"
    (root_pub / "data" / "universe_ohlcv").mkdir(parents=True)
    (root_pub / "data" / "unlocks").mkdir(parents=True)

    pd.DataFrame(
        {"open": 90_000.0, "high": 91_000.0, "low": 89_000.0, "close": 90_000.0, "volume": 40_000.0, "qvol": 4e9},
        index=idx,
    ).to_parquet(root_pub / "data" / "universe_ohlcv" / "BTCUSDT.parquet")
    pd.DataFrame(
        {"open": 1.0, "high": 1.05, "low": 0.95, "close": [1.0 + 0.01 * i for i in range(45)], "volume": 5e7, "qvol": 6e7},
        index=idx,
    ).to_parquet(root_pub / "data" / "universe_ohlcv" / "ARBUSDT.parquet")

    # Day 25 (2026-01-26): +5% unlock explicitly published on 2026-01-20T12:00:00Z (T-6d pre-announcement)
    # Day 35 (2026-02-05): +8% unlock whose published_ts_ms is 2026-02-10T00:00:00Z (AFTER as_of_utc!)
    # Day 15 (2026-01-16): NaN published_ts_ms (missing vintage -> row skipped cleanly)
    base_pub_ms = int(pd.Timestamp("2026-01-01T00:00:00Z").timestamp() * 1000)
    pre_pub_ms = int(pd.Timestamp("2026-01-20T12:00:00Z").timestamp() * 1000)
    post_cutoff_pub_ms = int(pd.Timestamp("2026-02-10T00:00:00Z").timestamp() * 1000)

    u_pub: list[float] = []
    pub_col: list[float] = []
    for i in range(45):
        if i < 25:
            u_pub.append(1_000_000.0)
            pub_col.append(float("nan") if i == 15 else float(base_pub_ms))
        elif i < 35:
            u_pub.append(1_050_000.0)
            pub_col.append(float(pre_pub_ms))
        else:
            u_pub.append(1_134_000.0)
            pub_col.append(float(post_cutoff_pub_ms))

    pd.DataFrame({"unlocked": u_pub, "published_ts_ms": pub_col}, index=idx).to_parquet(
        root_pub / "data" / "unlocks" / "ARB.parquet"
    )

    panel_pub = load_meme_event_panel_from_disk(
        root_pub,
        venue="hyperliquid",
        as_of_utc="2026-02-06T12:00:00Z",
    )
    assert panel_pub.skipped_unverified_vintage_unlocks == 0
    # Only the day-25 event (published 2026-01-20T12:00Z <= as_of_utc) survives;
    # day-35 event (published 2026-02-10 > as_of_utc) MUST be dropped by vintage cutoff!
    assert len(panel_pub.unlock_events) == 1
    ev = panel_pub.unlock_events[0]
    assert ev.coin == "ARB"
    assert ev.unlock_date == "2026-01-26"
    assert ev.announced_ts_ms == pre_pub_ms
    assert ev.announced_ts_ms != ev.unlock_ts_ms
    assert ev.unlock_ts_ms == mod._iso_date_close_ms("2026-01-26")
    assert ev.is_realized_ex_post is False

    sim_pub = simulate_meme_event_engine(panel_pub, MemeEventConfig(), live=False)
    s2_w = sim_pub["sleeve_weights"]["cliff_unlock_hedged_short"]
    # Strictly ZERO positions before published_ts_ms (bars 0..18 = 2026-01-01..2026-01-19;
    # bar 18 closes at 2026-01-20T00:00Z < 2026-01-20T12:00Z)
    for t in range(19):
        assert s2_w[t] == {}, f"Leaked unlock short before published_ts_ms on bar {t} ({panel_pub.dates[t]})"
    # Active short strictly AFTER published_ts_ms: bar 19 (2026-01-20, closes 2026-01-21T00:00Z) through bar 28 (T+3d)
    for t in range(19, 29):
        assert s2_w[t].get("ARB", 0.0) < 0.0, f"Expected active ARB short on bar {t} ({panel_pub.dates[t]})"
    # Cleanly exited flat on bar 29 (T+4d)
    assert s2_w[29] == {}
