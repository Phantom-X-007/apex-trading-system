"""Comprehensive regression and audit-probe test suite for Wave 2 fixes W2-11..W2-21.

Covers every finding across:
- apex.fund.strategy_stack_orchestrator (W2-11, W2-12, W2-13, W2-14)
- apex.risk.stress_engine (W2-15, W2-16, W2-17, W2-18)
- apex.execution.tca_and_algos (W2-19, W2-20, W2-21)
"""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from apex.execution.tca_and_algos import (
    BookFrame,
    FillEvent,
    simulate_adaptive_maker,
    simulate_cross_venue_sor_twap,
    simulate_iceberg,
    simulate_pov,
    simulate_twap,
    simulate_vwap,
    tca_report,
)
from apex.fund.strategy_stack_orchestrator import (
    UNRESOLVED_VENUE,
    CentralBookNetter,
    StackRiskLimits,
    StrategyStackOrchestrator,
)
from apex.risk.stress_engine import (
    allocate_fractional_kelly,
    compute_var_cvar,
    ledoit_wolf_cov,
    portfolio_risk_dashboard,
    rolling_var_cvar,
)


def _assert_json_safe(payload) -> None:
    raw = json.dumps(payload, allow_nan=False)
    assert "NaN" not in raw and "Infinity" not in raw


# ===========================================================================
# A. apex/fund/strategy_stack_orchestrator.py (W2-11 .. W2-14)
# ===========================================================================


def test_w2_11_halt_projects_inside_reduction_only_region_for_max_net_gross_coin_and_venue() -> None:
    """W2-11: HALT must never leave post-projection cap breaches when openings are clipped."""
    # Exact audit probe: max_net=0, holding A=+0.05, sleeve targets A=+0.05, B=-0.05.
    # HALT blocks opening B=-0.05; A must then be reduced to 0.0 to satisfy max_net=0.
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"A": 0.05, "B": -0.05}},
        sleeve_budgets={"s": 1.0},
        current_positions_by_venue={"hyperliquid": {"A": 0.05}},
        limits=StackRiskLimits(equity_usd=250_000.0, max_net=0.0, max_coin=0.05, halt_active=True),
    )
    assert abs(res.net_exposure) <= 1e-9
    assert math.isclose(res.target_book["A"], 0.0, abs_tol=1e-9)
    assert math.isclose(res.target_book["B"], 0.0, abs_tol=1e-9)
    assert len(res.tickets) == 1
    assert res.tickets[0].symbol == "A"
    assert res.tickets[0].reduce_only is True
    assert res.tickets[0].side == "sell"
    assert math.isclose(res.tickets[0].delta_usd, -12_500.0, abs_tol=1e-4)
    _assert_json_safe(res.to_dict())

    # Partial net reduction under HALT: holding A=+0.05, C=-0.01, max_net=0.02, desired B=-0.04 blocked.
    res_partial = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"A": 0.05, "B": -0.04, "C": -0.01}},
        sleeve_budgets={"s": 1.0},
        current_positions_by_venue={"hyperliquid": {"A": 0.05, "C": -0.01}},
        limits=StackRiskLimits(equity_usd=250_000.0, max_net=0.02, max_coin=0.05, halt_active=True),
    )
    assert abs(res_partial.net_exposure) <= 0.02 + 1e-9
    assert math.isclose(res_partial.target_book["A"], 0.03, abs_tol=1e-9)
    assert math.isclose(res_partial.target_book["C"], -0.01, abs_tol=1e-9)
    assert math.isclose(res_partial.target_book["B"], 0.0, abs_tol=1e-9)
    assert all(t.reduce_only is True for t in res_partial.tickets)

    # Max coin & max gross violations on existing holdings under HALT must also reduce toward 0.
    res_caps = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"A": 0.08, "B": -0.08, "NEW": 0.04}},
        sleeve_budgets={"s": 1.0},
        current_positions_by_venue={"hyperliquid": {"A": 0.08, "B": -0.08}},
        limits=StackRiskLimits(
            equity_usd=100_000.0, max_coin=0.05, max_gross=0.06, max_net=0.05, halt_active=True
        ),
    )
    assert res_caps.max_coin_exposure <= 0.05 + 1e-9
    assert res_caps.post_net_gross <= 0.06 + 1e-9
    assert math.isclose(res_caps.target_book["NEW"], 0.0, abs_tol=1e-9)
    assert all(t.reduce_only is True for t in res_caps.tickets)

    # Venue concentration cap under HALT: blocking a new venue leaves HL over 35% -> shrink HL holdings.
    res_venue = CentralBookNetter.net_sleeves(
        sleeve_targets={
            "s": {"HL1": 0.05, "HL2": 0.05, "BN1": 0.02, "OKX1": 0.02, "IFX1": 0.05},
        },
        sleeve_budgets={"s": 1.0},
        current_positions_by_venue={
            "hyperliquid": {"HL1": 0.05, "HL2": 0.05},
            "binance": {"BN1": 0.02},
            "okx": {"OKX1": 0.02},
        },
        venue_routing={"IFX1": "intafaced"},
        limits=StackRiskLimits(
            equity_usd=100_000.0, max_venue_share=0.35, max_coin=0.05, max_gross=2.0, max_net=0.50, halt_active=True
        ),
    )
    assert res_venue.target_book["IFX1"] == 0.0
    assert all(share <= 0.35 + 1e-6 for share in res_venue.venue_gross_shares.values())
    assert all(t.reduce_only is True for t in res_venue.tickets)
    assert all(t.venue == "hyperliquid" for t in res_venue.tickets)


def test_w2_12_venue_aware_holdings_and_unresolved_venue_refuses_blind_hl_close() -> None:
    """W2-12: Venue-aware closes route to exact holding venues; unknown symbol-only closes never guess HL."""
    # 1. Symbol-only holding with no sleeve routing and no external venue override -> UNRESOLVED_VENUE
    res_blind = CentralBookNetter.net_sleeves(
        sleeve_targets={},
        sleeve_budgets={},
        current_positions={"SOL": 0.04, "ETH": -0.02},
        limits=StackRiskLimits(equity_usd=250_000.0, flatten_active=True),
    )
    assert len(res_blind.tickets) == 2
    assert all(t.venue == UNRESOLVED_VENUE for t in res_blind.tickets)
    assert all(t.venue != "hyperliquid" for t in res_blind.tickets)
    assert all(t.requires_venue_resolution is True for t in res_blind.tickets)
    assert all(t.actionable_now is False for t in res_blind.tickets)
    assert all(t.status == "BLOCKED_UNRESOLVED_VENUE" for t in res_blind.tickets)
    assert res_blind.actionable_tickets == ()
    assert len(res_blind.unresolved_venue_tickets) == 2
    assert len(res_blind.venue_resolution_blockers) == 2
    assert any(c["rule"] == "unresolved_holding_venue" for c in res_blind.risk_clips)
    _assert_json_safe(res_blind.to_dict())

    # 2. Orchestrator run_cycle with symbol-only holding NOT covered by any sleeve -> UNRESOLVED_VENUE
    orch = StrategyStackOrchestrator()
    cyc_blind = orch.run_cycle(
        sleeve_signals={"core_carry": {"BTC": 0.10}},
        current_positions={"BTC": 0.03, "ORPHAN": -0.02},
        limits=StackRiskLimits(equity_usd=250_000.0, flatten_active=True),
        cycle_at="2026-11-22T12:00:00",
    )
    by_sym = {t["symbol"]: t for t in cyc_blind["tickets"]}
    assert by_sym["BTC"]["venue"] == "hyperliquid"  # routed via core_carry.primary_venue
    assert by_sym["BTC"]["requires_venue_resolution"] is False
    assert by_sym["ORPHAN"]["venue"] == UNRESOLVED_VENUE
    assert by_sym["ORPHAN"]["requires_venue_resolution"] is True
    assert by_sym["ORPHAN"]["actionable_now"] is False
    assert [t["symbol"] for t in cyc_blind["actionable_tickets"]] == ["BTC"]
    assert [t["symbol"] for t in cyc_blind["unresolved_venue_tickets"]] == ["ORPHAN"]
    _assert_json_safe(cyc_blind)

    # 3. current_book_by_venue / current_positions_by_venue emits exact per-venue reduce-only closes
    #    even for offsetting cross-venue holdings on the same symbol (+0.04 binance, -0.04 okx)!
    res_multi = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"BTC": 0.04}},
        sleeve_budgets={"s": 1.0},
        sleeve_venues={"s": "hyperliquid"},
        current_book_by_venue={
            "binance": {"BTC": 0.04},
            "okx": {"BTC": -0.04, "SOL": 0.03},
        },
        limits=StackRiskLimits(equity_usd=100_000.0, flatten_active=True),
    )
    assert len(res_multi.tickets) == 3
    assert len(res_multi.actionable_tickets) == 3
    assert res_multi.unresolved_venue_tickets == ()
    by_vs = {(t.venue, t.symbol): t for t in res_multi.tickets}
    assert set(by_vs.keys()) == {("binance", "BTC"), ("okx", "BTC"), ("okx", "SOL")}
    assert by_vs[("binance", "BTC")].side == "sell"
    assert math.isclose(by_vs[("binance", "BTC")].delta_usd, -4_000.0, abs_tol=1e-4)
    assert by_vs[("okx", "BTC")].side == "buy"
    assert math.isclose(by_vs[("okx", "BTC")].delta_usd, 4_000.0, abs_tol=1e-4)
    assert by_vs[("okx", "SOL")].side == "sell"
    assert math.isclose(by_vs[("okx", "SOL")].delta_usd, -3_000.0, abs_tol=1e-4)
    assert all(t.reduce_only and t.actionable_now and not t.requires_venue_resolution for t in res_multi.tickets)

    # 4. Tuple (venue, symbol) and "venue:symbol" keys in current_positions also resolve exact venues
    res_tuple = CentralBookNetter.net_sleeves(
        sleeve_targets={},
        sleeve_budgets={},
        current_positions={("bybit", "ETH"): -0.05, "deribit:BTC": 0.02},
        limits=StackRiskLimits(equity_usd=100_000.0, flatten_active=True),
    )
    assert {(t.venue, t.symbol) for t in res_tuple.tickets} == {("bybit", "ETH"), ("deribit", "BTC")}
    assert all(t.actionable_now and not t.requires_venue_resolution for t in res_tuple.tickets)

    # 5. Passing contradictory position arguments fails closed
    with pytest.raises(ValueError):
        CentralBookNetter.net_sleeves(
            sleeve_targets={},
            sleeve_budgets={},
            current_positions={"BTC": 0.02},
            current_positions_by_venue={"binance": {"BTC": 0.02}},
        )
    with pytest.raises(ValueError, match="ambiguous"):
        CentralBookNetter.net_sleeves(
            sleeve_targets={},
            sleeve_budgets={},
            current_positions={("binance", "BTC"): 0.02, "BTC": 0.01},
        )


def test_w2_13_sign_flip_defers_open_leg_with_close_dependency() -> None:
    """W2-13: Sign-flip open leg must be deferred and bound to close ticket ID, excluded from actionable_tickets."""
    res = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"BTC": -0.04, "ARB": 0.02}},
        sleeve_budgets={"s": 1.0},
        sleeve_venues={"s": "hyperliquid"},
        current_positions_by_venue={"hyperliquid": {"BTC": 0.03}},
        limits=StackRiskLimits(equity_usd=250_000.0),
    )
    btc_tickets = [t for t in res.tickets if t.symbol == "BTC"]
    assert len(btc_tickets) == 2
    close_t, open_t = btc_tickets[0], btc_tickets[1]

    assert close_t.reduce_only is True
    assert close_t.actionable_now is True
    assert close_t.deferred_until_close_confirmed is False
    assert close_t.status == "READY"
    assert close_t.depends_on_ticket_id is None

    assert open_t.reduce_only is False
    assert open_t.deferred_until_close_confirmed is True
    assert open_t.actionable_now is False
    assert open_t.status == "DEFERRED_PENDING_CLOSE"
    assert open_t.depends_on_ticket_id == close_t.ticket_id
    assert open_t.depends_on_ticket_ids == (close_t.ticket_id,)

    # Actionable tickets contain BTC close + ARB fresh open, NEVER the deferred BTC open!
    assert open_t not in res.actionable_tickets
    assert close_t in res.actionable_tickets
    assert res.deferred_tickets == (open_t,)
    arb_t = [t for t in res.actionable_tickets if t.symbol == "ARB"]
    assert len(arb_t) == 1 and arb_t[0].actionable_now is True
    assert any(c["rule"] == "sign_flip_open_deferred" and c["symbol"] == "BTC" for c in res.risk_clips)
    _assert_json_safe(res.to_dict())

    # Multi-venue sign flip: open leg depends on ALL prerequisite close legs
    res_mv = CentralBookNetter.net_sleeves(
        sleeve_targets={"s": {"ETH": 0.03}},
        sleeve_budgets={"s": 1.0},
        sleeve_venues={"s": "hyperliquid"},
        current_positions_by_venue={"binance": {"ETH": -0.02}, "okx": {"ETH": -0.01}},
        limits=StackRiskLimits(equity_usd=100_000.0),
    )
    closes = [t for t in res_mv.tickets if t.reduce_only]
    opens = [t for t in res_mv.tickets if not t.reduce_only]
    assert len(closes) == 2 and len(opens) == 1
    assert set(opens[0].depends_on_ticket_ids) == {c.ticket_id for c in closes}
    assert opens[0].actionable_now is False
    assert opens[0] not in res_mv.actionable_tickets


def test_w2_14_drawdown_hard_stop_forces_ioc_limit_over_post_only_alo() -> None:
    """W2-14: Drawdown hard stop must force IOC_LIMIT even when sleeve prefers POST_ONLY_ALO."""
    # Direct CentralBookNetter call with POST_ONLY_ALO sleeve at dd_pct == dd_hard_stop
    res_stop = CentralBookNetter.net_sleeves(
        sleeve_targets={"mm": {"BTC": 0.04}},
        sleeve_budgets={"mm": 1.0},
        current_positions_by_venue={"intafaced": {"BTC": 0.04}},
        sleeve_venues={"mm": "intafaced"},
        sleeve_order_types={"mm": "POST_ONLY_ALO"},
        limits=StackRiskLimits(
            equity_usd=250_000.0,
            drawdown_pct=0.10,
            dd_hard_stop=0.10,
            flatten_active=False,
        ),
    )
    assert res_stop.drawdown_hard_stop_triggered is True
    assert res_stop.effective_flatten is True
    assert len(res_stop.tickets) == 1
    assert res_stop.tickets[0].reduce_only is True
    assert res_stop.tickets[0].order_type == "IOC_LIMIT"
    assert res_stop.tickets[0].order_type != "POST_ONLY_ALO"
    _assert_json_safe(res_stop.to_dict())

    # End-to-end via StrategyStackOrchestrator using intafaced_house_mm (POST_ONLY_ALO)
    orch = StrategyStackOrchestrator()
    cyc = orch.run_cycle(
        sleeve_signals={"intafaced_house_mm": {"BTC": 0.25}},
        current_positions_by_venue={"intafaced": {"BTC": 0.03}},
        limits=StackRiskLimits(equity_usd=250_000.0, drawdown_pct=0.12, dd_hard_stop=0.10),
        cycle_at="2026-11-22T12:00:00",
    )
    assert cyc["effective_flatten"] is True
    assert cyc["drawdown_hard_stop_triggered"] is True
    assert len(cyc["tickets"]) == 1
    assert cyc["tickets"][0]["order_type"] == "IOC_LIMIT"
    assert cyc["tickets"][0]["reduce_only"] is True
    assert cyc["tickets"][0]["venue"] == "intafaced"

    # Below hard stop (e.g. 3% DD), POST_ONLY_ALO is preserved on normal reductions
    res_mild = CentralBookNetter.net_sleeves(
        sleeve_targets={"mm": {"BTC": 0.02}},
        sleeve_budgets={"mm": 1.0},
        current_positions_by_venue={"intafaced": {"BTC": 0.04}},
        sleeve_venues={"mm": "intafaced"},
        sleeve_order_types={"mm": "POST_ONLY_ALO"},
        limits=StackRiskLimits(equity_usd=250_000.0, drawdown_pct=0.03, dd_hard_stop=0.10),
    )
    assert res_mild.effective_flatten is False
    assert res_mild.tickets[0].order_type == "POST_ONLY_ALO"


# ===========================================================================
# B. apex/risk/stress_engine.py (W2-15 .. W2-18)
# ===========================================================================


def test_w2_15_var_cvar_alpha_keys_lossless_no_collision() -> None:
    """W2-15: Close high-precision alphas must not collide onto '0.99'."""
    rng = np.random.default_rng(101)
    r = rng.normal(0.0, 0.02, size=500)
    alphas = (0.95, 0.99, 0.9900001, 0.9900002, 0.995)
    res = compute_var_cvar(r, alphas=alphas, seed=42, n_mc=2000)
    _assert_json_safe(res)

    expected_keys = {"0.95", "0.99", "0.9900001", "0.9900002", "0.995"}
    for method_name, alpha_map in res["methods"].items():
        assert set(alpha_map.keys()) == expected_keys, f"Key collision in {method_name}: {alpha_map.keys()}"
        assert alpha_map["0.9900001"]["alpha"] == pytest.approx(0.9900001, rel=0, abs=1e-15)
        assert alpha_map["0.9900002"]["alpha"] == pytest.approx(0.9900002, rel=0, abs=1e-15)
        assert alpha_map["0.9900001"]["var"] <= alpha_map["0.9900002"]["var"] + 1e-12

    # Also verify rolling_var_cvar preserves distinct alpha keys
    roll = rolling_var_cvar(r[:40], window=20, alphas=(0.9900001, 0.9900002), seed=42, n_mc=500)
    assert set(roll["records"][-1]["methods"]["parametric_normal"].keys()) == {"0.9900001", "0.9900002"}


def test_w2_16_delta_neutral_matched_book_does_not_fallback_to_equal_weight_proxy() -> None:
    """W2-16: +1000 BTC binance and -1000 BTC okx matched to BTC returns -> 0 modeled price VaR, not proxy."""
    rng = np.random.default_rng(202)
    btc_ret = rng.normal(0.0, 0.04, size=250).tolist()
    positions = [
        {"coin": "BTC", "notional_usd": 1_000.0, "venue": "binance"},
        {"coin": "BTC", "notional_usd": -1_000.0, "venue": "okx"},
    ]
    dash = portfolio_risk_dashboard(
        {"BTC": btc_ret},
        positions=positions,
        equity_usd=10_000.0,
        venue_allocations={"binance": 0.5, "okx": 0.5},
        seed=42,
        n_mc=2000,
    )
    _assert_json_safe(dash)
    cov_info = dash["return_coverage"]
    assert cov_info["matched_assets"] == ["BTC"]
    assert cov_info["missing_return_assets"] == []
    assert cov_info["covered_gross_usd"] == pytest.approx(2_000.0)
    assert cov_info["uncovered_gross_usd"] == pytest.approx(0.0)
    assert cov_info["coverage_ratio"] == pytest.approx(1.0)
    assert cov_info["var_proxy_used"] is False
    assert cov_info["delta_neutral_matched"] is True

    # Modeled single-series price VaR/CVaR must be identically 0.0 (not fake proxy ~$100!)
    for method_map in dash["var_cvar_usd"].values():
        assert method_map["0.95"]["var_usd"] == pytest.approx(0.0, abs=1e-12)
        assert method_map["0.99"]["cvar_usd"] == pytest.approx(0.0, abs=1e-12)

    # Clear explanatory note about basis/venue risk not captured in single-series price returns
    assert any("delta-neutral" in n.lower() and "basis" in n.lower() for n in dash["notes"])
    assert not any("equal-weighted return proxy" in n.lower() for n in dash["notes"])


def test_w2_17_kelly_max_venue_gross_without_venue_map_enforced_or_rejected() -> None:
    """W2-17: max_venue_gross without venue_map must never be silently skipped with caps_respected=True."""
    rng = np.random.default_rng(303)
    cov = ledoit_wolf_cov(rng.normal(0.0, 0.015, size=(300, 6)))
    mu = np.array([0.04, 0.03, 0.02, -0.02, -0.03, -0.04])

    # 1. Scalar max_venue_gross without venue_map -> enforced on explicit '__default__' bucket
    res = allocate_fractional_kelly(
        mu,
        cov,
        kelly_fraction=0.25,
        gross_cap=1.0,
        net_cap=0.5,
        max_abs_weight=0.25,
        max_venue_gross=0.10,
    )
    _assert_json_safe(res)
    assert res["caps_respected"] is True
    assert res["gross_exposure"] <= 0.10 + 1e-9
    assert res["venue_gross_exposure"]["__default__"] <= 0.10 + 1e-9
    assert res["venue_cap_default_bucket_used"] is True
    assert res["caps"]["max_venue_gross"] == pytest.approx(0.10)
    assert any("__default__" in n for n in res["notes"])

    # Zero scalar max_venue_gross without venue_map -> zero weights cleanly
    res_zero = allocate_fractional_kelly(mu, cov, gross_cap=1.0, max_venue_gross=0.0)
    assert res_zero["caps_respected"] is True
    assert res_zero["gross_exposure"] == pytest.approx(0.0)

    # 2. Dict max_venue_gross without venue_map (or empty venue_map) -> fail-closed ValueError
    with pytest.raises(ValueError, match="venue_map"):
        allocate_fractional_kelly(
            mu,
            cov,
            gross_cap=1.0,
            max_venue_gross={"hyperliquid": 0.10, "binance": 0.10},
        )
    with pytest.raises(ValueError, match="venue_map"):
        allocate_fractional_kelly(
            mu,
            cov,
            gross_cap=1.0,
            venue_map={},
            max_venue_gross={"hyperliquid": 0.10},
        )


def test_w2_18_partial_return_coverage_flagged_and_non_decision_grade() -> None:
    """W2-18: $1 BTC + $1000 ETH with only BTC history must report coverage metrics, warning, and non-decision-grade."""
    rng = np.random.default_rng(404)
    btc_ret = rng.normal(0.0, 0.03, size=200).tolist()
    positions = [
        {"coin": "BTC", "notional_usd": 1.0, "venue": "hyperliquid"},
        {"coin": "ETH", "notional_usd": 1_000.0, "venue": "hyperliquid"},
    ]
    dash = portfolio_risk_dashboard(
        {"BTC": btc_ret},
        positions=positions,
        equity_usd=100_000.0,
        seed=42,
        n_mc=1000,
    )
    _assert_json_safe(dash)
    cov_info = dash["return_coverage"]
    assert cov_info["covered_gross_usd"] == pytest.approx(1.0)
    assert cov_info["uncovered_gross_usd"] == pytest.approx(1_000.0)
    assert cov_info["coverage_ratio"] == pytest.approx(1.0 / 1001.0)
    assert cov_info["missing_return_assets"] == ["ETH"]
    assert cov_info["coverage_insufficient"] is True
    assert cov_info["decision_grade_var"] is False
    assert dash["portfolio_summary"]["decision_grade_var"] is False
    assert dash["portfolio_summary"]["missing_return_assets"] == ["ETH"]
    assert len(dash["notes"]) >= 1
    assert any("ETH" in n and "coverage" in n.lower() for n in dash["notes"])
    assert any("ETH" in a and "coverage" in a.lower() for a in dash["alerts"])
    assert dash["status"] in ("WARN", "CRITICAL")

    # Even small missing coverage (e.g. 2% uncovered, above 95% threshold) MUST still emit a coverage warning note
    dash_small_gap = portfolio_risk_dashboard(
        {"BTC": btc_ret},
        positions=[
            {"coin": "BTC", "notional_usd": 980.0, "venue": "hyperliquid"},
            {"coin": "ETH", "notional_usd": 20.0, "venue": "hyperliquid"},
        ],
        equity_usd=100_000.0,
        seed=42,
        n_mc=1000,
    )
    assert dash_small_gap["return_coverage"]["missing_return_assets"] == ["ETH"]
    assert dash_small_gap["return_coverage"]["coverage_ratio"] == pytest.approx(0.98)
    assert any("ETH" in n and "coverage" in n.lower() for n in dash_small_gap["notes"])


# ===========================================================================
# C. apex/execution/tca_and_algos.py (W2-19 .. W2-21)
# ===========================================================================


def test_w2_19_tca_rejects_inconsistent_fill_notional_usd() -> None:
    """W2-19: Fill with notional_usd != qty * price must raise ValueError instead of breaking IS identity."""
    bad_fill_event = FillEvent(
        timestamp_ms=1_000,
        venue="hyperliquid",
        side="buy",
        qty=1.0,
        price=100.0,
        notional_usd=150.0,  # 50% inconsistent -> would create 5,000 bp residual
        fee_bp=4.5,
        fee_usd=0.045,
        liquidity="taker",
        frame_index=0,
        slice_index=0,
        frame_mid=99.98,
        touch_price=100.0,
        levels_consumed=1,
        order_type="twap_ioc",
    )
    with pytest.raises(ValueError, match="notional_usd"):
        tca_report([bad_fill_event], 100.0, 100.0, {1: 100.0}, "buy", 1.0)

    bad_dict_fill = {
        "timestamp_ms": 1_000,
        "qty": 2.0,
        "price": 100.0,
        "notional_usd": 205.0,
        "fee_usd": 0.09,
    }
    with pytest.raises(ValueError, match="notional_usd"):
        tca_report([bad_dict_fill], 100.0, 100.0, {1: 100.0}, "buy", 2.0)

    # Consistent dict fill (and tiny float rounding within 1e-6 rel tol) succeeds with exact IS identity
    ok_fill = {
        "timestamp_ms": 1_000,
        "qty": 2.0,
        "price": 100.0,
        "notional_usd": 200.0,
        "fee_usd": 0.09,
        "frame_mid": 99.98,
        "touch_price": 100.0,
    }
    rep = tca_report([ok_fill], 100.0, 100.0, {1: 100.0}, "buy", 2.0)
    assert rep["is_identity_residual_bp"] < 1e-9


def test_w2_20_crossed_through_passive_fill_never_mints_fill_on_zero_volume() -> None:
    """W2-20: Crossed-through resting limit with trade_volume_base == 0 must not fill 100% of remaining qty."""
    # Exact audit probe: buy 10.0, frame 0 rests at 99.98, frame 1 crosses through with 0.1 displayed & 0 traded.
    f0 = BookFrame(
        timestamp_ms=1_000,
        bids=((99.98, 1.0),),
        asks=((100.02, 1.0),),
        trade_volume_base=0.0,
        venue="hyperliquid",
        tick_size=0.01,
        lot_size=0.01,
    )
    f1 = BookFrame(
        timestamp_ms=2_000,
        bids=((99.00, 0.1),),
        asks=((99.10, 0.1),),
        trade_volume_base=0.0,
        venue="hyperliquid",
        tick_size=0.01,
        lot_size=0.01,
    )
    res_maker = simulate_adaptive_maker([f0, f1], "buy", 10.0, fallback_ioc_last_slice=False)
    assert res_maker.filled_qty == 0.0
    assert res_maker.unfilled_qty == pytest.approx(10.0)

    # Same check on sell side and passive iceberg
    f0_s = BookFrame(
        timestamp_ms=1_000,
        bids=((99.98, 1.0),),
        asks=((100.02, 1.0),),
        trade_volume_base=0.0,
        venue="hyperliquid",
        tick_size=0.01,
        lot_size=0.01,
    )
    f1_s = BookFrame(
        timestamp_ms=2_000,
        bids=((101.00, 0.1),),
        asks=((101.10, 0.1),),
        trade_volume_base=0.0,
        venue="hyperliquid",
        tick_size=0.01,
        lot_size=0.01,
    )
    res_sell = simulate_adaptive_maker([f0_s, f1_s], "sell", 10.0, fallback_ioc_last_slice=False)
    assert res_sell.filled_qty == 0.0

    res_ice = simulate_iceberg(
        [f0, f1], "buy", 10.0, display_qty=5.0, passive=True, fallback_ioc_last_slice=False
    )
    assert res_ice.filled_qty == 0.0

    # Monotonicity in trade_volume_base: positive volume caps fill strictly to traded volume
    f1_vol = BookFrame(
        timestamp_ms=2_000,
        bids=((99.00, 0.1),),
        asks=((99.10, 0.1),),
        trade_volume_base=0.5,
        venue="hyperliquid",
        tick_size=0.01,
        lot_size=0.01,
    )
    res_pos_vol = simulate_adaptive_maker([f0, f1_vol], "buy", 10.0, fallback_ioc_last_slice=False)
    assert res_pos_vol.filled_qty == pytest.approx(0.5)


def test_w2_21_single_venue_simulators_reject_mixed_venue_frames() -> None:
    """W2-21: Order resting on venue 'a' must never fill against a frame from venue 'b'."""
    frame_a = BookFrame(
        timestamp_ms=1_000,
        bids=((99.98, 5.0),),
        asks=((100.02, 5.0),),
        trade_volume_base=20.0,
        venue="a",
        tick_size=0.01,
        lot_size=0.01,
    )
    frame_b = BookFrame(
        timestamp_ms=2_000,
        bids=((99.50, 5.0),),
        asks=((99.60, 5.0),),
        trade_volume_base=20.0,
        venue="b",
        tick_size=0.01,
        lot_size=0.01,
    )
    mixed = [frame_a, frame_b]

    with pytest.raises(ValueError, match="mixed venues"):
        simulate_adaptive_maker(mixed, "buy", 2.0, fallback_ioc_last_slice=False)
    with pytest.raises(ValueError, match="mixed venues"):
        simulate_twap(mixed, "buy", 2.0)
    with pytest.raises(ValueError, match="mixed venues"):
        simulate_vwap(mixed, "buy", 2.0)
    with pytest.raises(ValueError, match="mixed venues"):
        simulate_pov(mixed, "buy", 2.0, participation_rate=0.1, prior_interval_volume=20.0)
    with pytest.raises(ValueError, match="mixed venues"):
        simulate_iceberg(mixed, "buy", 2.0, display_qty=1.0, passive=True)
    with pytest.raises(ValueError, match="mixed venues"):
        simulate_cross_venue_sor_twap({"a": mixed}, "buy", 2.0)

    # Proper multi-venue SOR across separate per-venue sequences still succeeds
    sor = simulate_cross_venue_sor_twap({"a": [frame_a], "b": [frame_b]}, "buy", 2.0)
    assert sor.filled_qty == pytest.approx(2.0)
