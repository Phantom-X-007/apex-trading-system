"""Comprehensive test suite for Wave 31-B Center Book Internal Crossing,
Alpha-Decay Half-Life Scheduler & Netting Fragility Shield.

Covers:
  1. Lane-A purity & zero live-path / signing imports.
  2. Exact Decimal quantity & notional conservation (zero rounding drift under
     repeating fractions, Tier-0 risk-reduction fill priority, venue separation).
  3. Zero-fee internal crossing cost savings math (fee + spread + convex impact)
     across one-sided, partial, and 100%-matched multi-pod flows.
  4. Gârleanu-Pedersen / Almgren-Chriss alpha-decay urgency routing across all
     4 routes AND unconditional non-deferral of reduce_only / HALT / FLATTEN.
  5. Pure-Python exact-Decimal Jacobi effective rank collapse detection
     (orthogonal pods -> GREEN vs hidden-factor convergence -> NETTING_FRAGILITY_ALERT)
     and minimal-L2 Moore-Penrose orthogonal hedge overlay proof.
  6. Safe read-only state/paper/* harvesting + deterministic offline fallback.
  7. Fail-closed validation (NaN/Inf/negative/stale/future/divergent-mid/secrets),
     viewer-safe redaction, RFC-8259 JSON, SHA-256 tamper detection, and CLI.
"""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path

import pytest

import apex.center_book_netter_engine as cb
from apex.center_book_netter_engine import (
    ALERT_ELEVATED_CROWDING,
    ALERT_GREEN,
    ALERT_NETTING_FRAGILITY,
    AlphaDecayUrgencyScheduler,
    CenterBookCrossEngine,
    NettingFragilityConfig,
    NettingFragilityMonitor,
    PodOrderDesire,
    ROUTE_ADAPTIVE_TWAP,
    ROUTE_DEFER_CROSS,
    ROUTE_IMMEDIATE_IOC,
    ROUTE_PASSIVE_ALO,
    UrgencySchedulerConfig,
    VenueCostModel,
    build_center_book_snapshot,
    harvest_live_paper_book_desires,
    verify_center_book_snapshot,
)

D = Decimal
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Lane-A Purity & Safety Boundaries
# ---------------------------------------------------------------------------


def test_lane_a_flags_and_zero_live_imports():
    assert cb.PAPER_SHADOW_ONLY is True
    assert cb.LIVE_ORDER_CAPABLE is False
    assert cb.live_order_capable is False
    assert cb.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert cb.THREE_PLANE_ISOLATED is True
    assert cb.SCHEMA == "apex.center_book_netter.v1"
    assert cb.CONTROL_CENTER_TARGET == "v21.12.0"

    src = (ROOT / "apex" / "center_book_netter_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_roots = {
        "ccxt", "eth_account", "web3", "hyperliquid", "solana", "solders",
        "ecdsa", "eth_keys", "mnemonic", "bip_utils", "keyring",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
                assert alias.name.split(".")[0] not in forbidden_roots, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), node.module
            assert node.module.split(".")[0] not in forbidden_roots, node.module


# ---------------------------------------------------------------------------
# 2. Exact Decimal Conservation (Zero Rounding Drift)
# ---------------------------------------------------------------------------


def test_exact_decimal_conservation_repeating_thirds_zero_drift():
    """3 identical buyers (+1 each) vs 1 seller (-1) splits 1/3 with ZERO drift."""
    engine = CenterBookCrossEngine()
    desires = [
        PodOrderDesire(pod_id="pod_a", desk="trend", asset="BTC", delta_qty=D("1"), mid_price=D("100000")),
        PodOrderDesire(pod_id="pod_b", desk="carry", asset="BTC", delta_qty=D("1"), mid_price=D("100000")),
        PodOrderDesire(pod_id="pod_c", desk="session", asset="BTC", delta_qty=D("1"), mid_price=D("100000")),
        PodOrderDesire(pod_id="pod_s", desk="fade", asset="BTC", delta_qty=D("-1"), mid_price=D("100000")),
    ]
    res = engine.net_and_cross(desires)

    assert res.qty_conservation_max_error == D("0")
    assert res.notional_conservation_max_error_usd == D("0")
    assert len(res.asset_summaries) == 1
    summary = res.asset_summaries[0]

    assert summary.gross_desired_qty == D("4")
    assert summary.internally_matched_qty == D("1")
    assert summary.internally_crossed_gross_qty == D("2")
    assert summary.net_external_signed_qty == D("2")
    assert summary.net_external_abs_qty == D("2")
    assert summary.qty_conservation_error == D("0")
    assert summary.notional_conservation_error_usd == D("0")

    # Every single pod satisfies internal + external == desired EXACTLY
    for p in res.pod_attributions:
        assert p.internal_filled_qty + p.external_residual_qty == p.desired_qty
        assert p.conservation_residual_qty == D("0")

    # Sum of unsigned pod fills == internally_crossed_gross + external_residual_abs EXACTLY
    total_pod_abs = sum((abs(p.internal_filled_qty) + abs(p.external_residual_qty) for p in res.pod_attributions), D("0"))
    assert total_pod_abs == summary.internally_crossed_gross_qty + summary.net_external_abs_qty

    # Sum of signed internal fills is identically zero; sum of external fills == net residual
    assert sum((p.internal_filled_qty for p in res.pod_attributions), D("0")) == D("0")
    assert sum((p.external_residual_qty for p in res.pod_attributions), D("0")) == summary.net_external_signed_qty

    # Pairwise ledger conservation
    ledger_sum = sum((m.qty for m in res.internal_cross_ledger), D("0"))
    assert ledger_sum == summary.internally_matched_qty
    assert all(m.reference_mid_price == D("100000") for m in res.internal_cross_ledger)
    assert all(m.buyer_fee_usd == D("0") and m.seller_fee_usd == D("0") for m in res.internal_cross_ledger)


def test_exact_decimal_conservation_high_precision_multi_pod_asymmetric():
    """Irrational-like 7-pod quantities conserve to exact Decimal('0') residual."""
    engine = CenterBookCrossEngine()
    desires = [
        PodOrderDesire(pod_id="p1", desk="trend", asset="ETH", delta_qty=D("1.11111111"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p2", desk="carry", asset="ETH", delta_qty=D("2.22222223"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p3", desk="session", asset="ETH", delta_qty=D("3.33333337"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p4", desk="flow", asset="ETH", delta_qty=D("0.00000019"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p5", desk="fade", asset="ETH", delta_qty=D("-2.71828183"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p6", desk="liq_oracle", asset="ETH", delta_qty=D("-1.41421356"), mid_price=D("3456.78")),
        PodOrderDesire(pod_id="p7", desk="rate", asset="ETH", delta_qty=D("-0.57721566"), mid_price=D("3456.78")),
    ]
    res = engine.net_and_cross(desires)

    assert res.qty_conservation_max_error == D("0")
    assert res.notional_conservation_max_error_usd == D("0")

    by_pod = {p.pod_id: p for p in res.pod_attributions}
    for d in desires:
        p = by_pod[d.pod_id]
        assert p.internal_filled_qty + p.external_residual_qty == d.delta_qty

    # Buyer and seller pairwise ledger sums match per-pod internal fills identically
    for pod_id, p in by_pod.items():
        if p.desired_qty > 0:
            matched = sum((m.qty for m in res.internal_cross_ledger if m.buyer_pod == pod_id), D("0"))
            assert matched == p.internal_filled_qty
        else:
            matched = sum((m.qty for m in res.internal_cross_ledger if m.seller_pod == pod_id), D("0"))
            assert matched == abs(p.internal_filled_qty)


def test_risk_reduction_tier0_internal_cross_priority_and_venue_isolation():
    """Risk-reducing pod fills internally before alpha pod; venues stay strictly separated."""
    engine = CenterBookCrossEngine()
    desires = [
        # Hyperliquid: 1 buyer (+10), 2 sellers (-10 risk-reduction, -10 alpha)
        PodOrderDesire(pod_id="alpha_buy", desk="trend", asset="SOL", delta_qty=D("10"), mid_price=D("200"), venue="hyperliquid"),
        PodOrderDesire(
            pod_id="rr_sell", desk="fade", asset="SOL", delta_qty=D("-10"), mid_price=D("200"),
            venue="hyperliquid", reduce_only=True, urgency_override="FLATTEN",
        ),
        PodOrderDesire(pod_id="alpha_sell", desk="carry", asset="SOL", delta_qty=D("-10"), mid_price=D("200"), venue="hyperliquid"),
        # Binance: opposite buy (+10) must NOT cross with Hyperliquid alpha_sell
        PodOrderDesire(pod_id="bin_buy", desk="carry", asset="SOL", delta_qty=D("10"), mid_price=D("200"), venue="binance"),
    ]
    res = engine.net_and_cross(desires)

    assert len(res.asset_summaries) == 2
    by_pod = {p.pod_id: p for p in res.pod_attributions}
    # Tier-0 risk reduction got 100% of the internal match at zero slippage/fee
    assert by_pod["rr_sell"].internal_filled_qty == D("-10")
    assert by_pod["rr_sell"].external_residual_qty == D("0")
    # Alpha seller takes the external residual on Hyperliquid
    assert by_pod["alpha_sell"].internal_filled_qty == D("0")
    assert by_pod["alpha_sell"].external_residual_qty == D("-10")
    # Binance buy stays completely separate (no cross-venue crossing)
    assert by_pod["bin_buy"].internal_filled_qty == D("0")
    assert by_pod["bin_buy"].external_residual_qty == D("10")


# ---------------------------------------------------------------------------
# 3. Zero-Fee Internal Crossing Savings Math
# ---------------------------------------------------------------------------


def test_crossing_savings_one_sided_full_match_and_partial_overlap():
    cost_model = VenueCostModel(
        taker_fee_bps=D("4.5"),
        maker_fee_bps=D("1.5"),
        default_half_spread_bps=D("2.0"),
        impact_coeff_y=D("0.50"),
        default_adv_usd=D("100000000"),
        default_sigma_daily=D("0.04"),
        internal_cross_fee_bps=D("0"),
    )
    engine = CenterBookCrossEngine(cost_model=cost_model)

    # Case A: One-sided (all buys -> zero crossing, zero savings)
    res_one = engine.net_and_cross([
        PodOrderDesire(pod_id="b1", desk="trend", asset="TESTA", delta_qty=D("50"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
        PodOrderDesire(pod_id="b2", desk="carry", asset="TESTA", delta_qty=D("30"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
    ])
    assert res_one.crossing_efficiency_ratio == D("0")
    assert res_one.internally_crossed_notional_usd == D("0")
    assert res_one.savings_fee_usd == D("0")
    assert res_one.savings_spread_usd == D("0")
    assert res_one.savings_impact_usd == D("0")
    assert res_one.savings_total_usd == D("0")

    # Case B: Perfect 50/50 internal cross (+100k vs -100k -> 100% efficiency, 0 residual)
    res_full = engine.net_and_cross([
        PodOrderDesire(pod_id="b1", desk="trend", asset="TESTA", delta_qty=D("100"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
        PodOrderDesire(pod_id="s1", desk="carry", asset="TESTA", delta_qty=D("-100"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
    ])
    assert res_full.crossing_efficiency_ratio == D("1")
    assert res_full.net_external_residual_notional_usd == D("0")
    assert res_full.internally_crossed_notional_usd == D("200000")
    assert len(res_full.external_residual_orders) == 0
    # Fee saved = 200,000 * 4.5 / 10,000 = $90.00; Spread saved = 200,000 * 2.0 / 10,000 = $40.00
    assert res_full.savings_fee_usd == D("90")
    assert res_full.savings_spread_usd == D("40")
    assert res_full.savings_impact_usd > D("0")
    assert res_full.asset_summaries[0].netted_cost_usd == D("0")
    assert res_full.savings_total_usd == res_full.asset_summaries[0].unnetted_cost_usd

    # Case C: Partial overlap (+100k buy vs -40k sell -> 80k crossed, 60k residual)
    res_part = engine.net_and_cross([
        PodOrderDesire(pod_id="b1", desk="trend", asset="TESTA", delta_qty=D("100"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
        PodOrderDesire(pod_id="s1", desk="carry", asset="TESTA", delta_qty=D("-40"), mid_price=D("1000"), venue_spread_bps=D("4.0")),
    ])
    s = res_part.asset_summaries[0]
    assert s.gross_desired_notional_usd == D("140000")
    assert s.internally_crossed_notional_usd == D("80000")
    assert s.net_external_residual_notional_usd == D("60000")
    assert s.savings_fee_usd == D("36")    # 80,000 * 4.5 bp
    assert s.savings_spread_usd == D("16")  # 80,000 * 2.0 bp
    # Verify exact convex impact savings: I(100k) + I(40k) - I(60k) > 0
    expected_imp = (
        cost_model.impact_usd(D("100000"))
        + cost_model.impact_usd(D("40000"))
        - cost_model.impact_usd(D("60000"))
    )
    assert abs(s.savings_impact_usd - expected_imp) < D("1e-12")
    assert s.savings_impact_usd > D("0")
    assert abs(s.savings_total_usd - (s.unnetted_cost_usd - s.netted_cost_usd)) < D("1e-12")
    assert s.savings_bps_crossed > D("6.5")  # 4.5 fee + 2.0 spread + positive impact bps


# ---------------------------------------------------------------------------
# 4. Alpha-Decay Half-Life Urgency Scheduler & Unconditional Risk-Reduction Bypass
# ---------------------------------------------------------------------------


def test_alpha_decay_urgency_routes_across_all_four_regimes():
    scheduler = AlphaDecayUrgencyScheduler()

    # 1. Ultra-fast decay (O2 = 15s, H14 = 5s) -> IMMEDIATE_IOC
    fast_o2 = scheduler.schedule_order(
        asset="BTC", signed_qty=D("0.5"), mid_price=D("95000"),
        pod_id="O2_liq_cascade", signal_family="O2", expected_alpha_bps=D("30"),
    )
    fast_h14 = scheduler.schedule_order(
        asset="SOL", signed_qty=D("100"), mid_price=D("220"),
        pod_id="H14_mm_micro", signal_family="H14", expected_alpha_bps=D("25"),
    )
    assert fast_o2.route == ROUTE_IMMEDIATE_IOC
    assert fast_h14.route == ROUTE_IMMEDIATE_IOC
    assert fast_h14.gp_urgency_score > fast_o2.gp_urgency_score

    # 2. Medium decay + small clip (S3 = 30m, carry_sameday = 8h) -> PASSIVE_ALO_POST_ONLY
    med_s3 = scheduler.schedule_order(
        asset="ETH", signed_qty=D("10"), mid_price=D("3400"),
        pod_id="S3_session_drift", signal_family="S3", expected_alpha_bps=D("15"),
    )
    med_carry = scheduler.schedule_order(
        asset="BTC", signed_qty=D("0.5"), mid_price=D("95000"),
        pod_id="carry_sameday", signal_family="carry_sameday", expected_alpha_bps=D("12"),
    )
    assert med_s3.route == ROUTE_PASSIVE_ALO
    assert med_carry.route == ROUTE_PASSIVE_ALO

    # 3. Medium/slow decay + large market impact -> ADAPTIVE_TWAP
    big_twap = scheduler.schedule_order(
        asset="ETH", signed_qty=D("1500"), mid_price=D("3400"),
        pod_id="C243_funding_squeeze", signal_family="C243", expected_alpha_bps=D("20"),
    )
    assert big_twap.route == ROUTE_ADAPTIVE_TWAP
    assert big_twap.twap_slices >= scheduler.config.min_twap_slices
    assert big_twap.optimal_horizon_s > D("1")

    # 4. Very slow multi-day signal + low impact (roc_reset = 10 days) -> DEFER_TO_CROSS_WINDOW
    slow_roc = scheduler.schedule_order(
        asset="BTC", signed_qty=D("0.4"), mid_price=D("95000"),
        pod_id="roc_reset", signal_family="roc_reset", expected_alpha_bps=D("18"),
    )
    assert slow_roc.route == ROUTE_DEFER_CROSS
    assert slow_roc.defer_window_s == scheduler.config.cross_window_s
    assert slow_roc.decay_loss_window_bps < slow_roc.defer_gain_bps


@pytest.mark.parametrize("flag_kwargs", [
    {"reduce_only": True, "urgency_override": None},
    {"reduce_only": False, "urgency_override": "HALT"},
    {"reduce_only": False, "urgency_override": "FLATTEN"},
    {"reduce_only": False, "urgency_override": "STOP_EXIT"},
    {"reduce_only": True, "urgency_override": "RISK_REDUCTION"},
])
def test_risk_reduction_halt_flatten_never_deferred(flag_kwargs):
    """HARD INVARIANT: Even a 14-day slow alpha order with reduce_only/HALT/FLATTEN NEVER defers."""
    scheduler = AlphaDecayUrgencyScheduler()
    order = scheduler.schedule_order(
        asset="BTC",
        signed_qty=D("-0.25"),
        mid_price=D("95000"),
        pod_id="roc_reset",
        signal_family="roc_reset",
        half_life_s=D("1209600"),  # 14 days
        expected_alpha_bps=D("5"),
        **flag_kwargs,
    )
    assert order.route == ROUTE_IMMEDIATE_IOC
    assert order.route != ROUTE_DEFER_CROSS
    assert order.priority_rank == 0
    assert order.risk_reduction is True
    assert order.bypassed_deferral is True


def test_mixed_asset_residuals_split_risk_reduction_from_slow_alpha():
    """Slow alpha pod on same side cannot cause a risk-reducing residual to be deferred."""
    engine = CenterBookCrossEngine()
    scheduler = AlphaDecayUrgencyScheduler()
    desires = [
        PodOrderDesire(
            pod_id="roc_reset", desk="trend", asset="BTC",
            delta_qty=D("-0.40"), mid_price=D("95000"), signal_family="roc_reset",
        ),
        PodOrderDesire(
            pod_id="panic_pod", desk="trend", asset="BTC",
            delta_qty=D("-0.30"), mid_price=D("95000"), signal_family="roc_reset",
            reduce_only=True, urgency_override="HALT",
        ),
    ]
    cross_res = engine.net_and_cross(desires)
    scheduled = scheduler.schedule_residual_orders(cross_res.external_residual_orders)

    assert len(scheduled) == 2
    # Exact sum of split external tickets == total residual (-0.70)
    assert sum((s.signed_qty for s in scheduled), D("0")) == D("-0.70")
    # Risk reduction is strictly first (priority_rank=0, IMMEDIATE_IOC); slow alpha defers
    assert scheduled[0].risk_reduction is True
    assert scheduled[0].route == ROUTE_IMMEDIATE_IOC
    assert scheduled[0].priority_rank == 0
    assert scheduled[1].risk_reduction is False
    assert scheduled[1].route == ROUTE_DEFER_CROSS


# ---------------------------------------------------------------------------
# 5. Netting Fragility, Effective Rank Collapse & Minimal-L2 Orthogonal Hedge
# ---------------------------------------------------------------------------


def test_effective_rank_orthogonal_vs_hidden_factor_collapse():
    monitor = NettingFragilityMonitor()

    # Case A: 4 strictly orthogonal uncorrelated pods -> effective_rank == 4.0, GREEN
    ortho_exposures = {
        "pod_1": {"BTC": D("100000")},
        "pod_2": {"ETH": D("100000")},
        "pod_3": {"SOL": D("100000")},
        "pod_4": {"HYPE": D("100000")},
    }
    ortho_returns = {
        "pod_1": [D("1"), D("-1"), D("1"), D("-1"), D("1"), D("-1"), D("1"), D("-1")],
        "pod_2": [D("1"), D("1"), D("-1"), D("-1"), D("1"), D("1"), D("-1"), D("-1")],
        "pod_3": [D("1"), D("1"), D("1"), D("1"), D("-1"), D("-1"), D("-1"), D("-1")],
        "pod_4": [D("1"), D("-1"), D("-1"), D("1"), D("1"), D("-1"), D("-1"), D("1")],
    }
    rep_green = monitor.evaluate(pod_exposures=ortho_exposures, pod_returns=ortho_returns)
    assert rep_green.alert_level == ALERT_GREEN
    assert abs(rep_green.effective_rank - D("4")) < D("1e-8")
    assert abs(rep_green.normalized_effective_rank - D("1")) < D("1e-8")
    assert abs(rep_green.top_factor_variance_share - D("0.25")) < D("1e-8")
    assert rep_green.gross_to_net_ratio == D("1")

    # Case B: 4 pods silently converge onto 1 hidden factor -> effective_rank -> 1.0, NETTING_FRAGILITY_ALERT
    crowded_exposures = {
        "pod_1": {"BTC": D("100000"), "ETH": D("80000"), "SOL": D("60000"), "HYPE": D("40000")},
        "pod_2": {"BTC": D("50000"), "ETH": D("40000"), "SOL": D("30000"), "HYPE": D("20000")},
        "pod_3": {"BTC": D("200000"), "ETH": D("160000"), "SOL": D("120000"), "HYPE": D("80000")},
        "pod_4": {"BTC": D("75000"), "ETH": D("60000"), "SOL": D("45000"), "HYPE": D("30000")},
    }
    factor_ts = [D("0.02"), D("-0.03"), D("0.015"), D("-0.01"), D("0.025"), D("-0.02"), D("0.01"), D("-0.015")]
    crowded_returns = {
        "pod_1": [x * D("1.0") for x in factor_ts],
        "pod_2": [x * D("1.2") for x in factor_ts],
        "pod_3": [x * D("0.8") for x in factor_ts],
        "pod_4": [x * D("-0.9") for x in factor_ts],
    }
    rep_alert = monitor.evaluate(pod_exposures=crowded_exposures, pod_returns=crowded_returns)
    assert rep_alert.alert_level == ALERT_NETTING_FRAGILITY
    assert abs(rep_alert.effective_rank - D("1")) < D("1e-6")
    assert rep_alert.normalized_effective_rank <= D("0.26")
    assert rep_alert.top_factor_variance_share > D("0.99")

    # Case C: Opposite-side single-factor netting fragility (massive gross, zero net, rank 1!)
    fragile_opposite = {
        "pod_long": {"BTC": D("500000"), "ETH": D("500000")},
        "pod_short": {"BTC": D("-500000"), "ETH": D("-500000")},
    }
    rep_fragile = monitor.evaluate(pod_exposures=fragile_opposite)
    assert rep_fragile.gross_to_net_ratio is None  # perfectly netted -> infinite G2N leverage
    assert rep_fragile.netting_benefit_fraction == D("1")
    assert abs(rep_fragile.effective_rank - D("1")) < D("1e-6")
    assert rep_fragile.alert_level == ALERT_NETTING_FRAGILITY

    # Case D: Moderate crowding (2.5-ish effective rank out of 4) -> ELEVATED_CROWDING
    moderate_exposures = {
        "pod_1": {"BTC": D("100000"), "ETH": D("90000"), "SOL": D("10000"), "HYPE": D("0")},
        "pod_2": {"BTC": D("95000"), "ETH": D("100000"), "SOL": D("0"), "HYPE": D("10000")},
        "pod_3": {"BTC": D("20000"), "ETH": D("10000"), "SOL": D("100000"), "HYPE": D("20000")},
        "pod_4": {"BTC": D("10000"), "ETH": D("20000"), "SOL": D("20000"), "HYPE": D("100000")},
    }
    rep_elev = monitor.evaluate(pod_exposures=moderate_exposures)
    assert rep_elev.alert_level == ALERT_ELEVATED_CROWDING


def test_minimal_l2_orthogonal_hedge_overlay_neutralizes_drift_without_alpha_distortion():
    """Verify exact factor drift neutralization, minimum L2 norm, and ker(B_H) orthogonality."""
    monitor = NettingFragilityMonitor()
    # 1 factor across 3 hedge instruments: B_H = [[1, 2, 2]] (||b||^2 = 9)
    # Any vector u with u0 + 2*u1 + 2*u2 == 0 is in ker(B_H) (factor-neutral alpha!).
    loadings = {
        "A1": {"F1": D("1")},
        "A2": {"F1": D("2")},
        "A3": {"F1": D("2")},
    }
    net_exp = {"A1": D("90000"), "A2": D("0"), "A3": D("0")}  # drift d = +90,000
    overlay = monitor.compute_orthogonal_hedge_overlay(net_exp, loadings, hedge_instruments=["A1", "A2", "A3"])

    # Closed-form exact minimum-L2 solution: h* = -b^T (b b^T)^(-1) d = -[1, 2, 2] * (90000 / 9)
    assert abs(overlay.hedge_notional_by_asset_usd["A1"] - D("-10000")) < D("1e-10")
    assert abs(overlay.hedge_notional_by_asset_usd["A2"] - D("-20000")) < D("1e-10")
    assert abs(overlay.hedge_notional_by_asset_usd["A3"] - D("-20000")) < D("1e-10")
    assert overlay.drift_l2_after_usd == D("0")
    assert abs(overlay.drift_reduction_pct - D("100")) < D("1e-10")
    assert overlay.pure_risk_reduction_verified is True
    assert overlay.alpha_distortion_usd == D("0")

    # Verify strict orthogonality against arbitrary factor-neutral alpha vector u = [2, -1, 0] in ker(B_H)
    u = [D("2"), D("-1"), D("0")]
    h = [overlay.hedge_notional_by_asset_usd[k] for k in ("A1", "A2", "A3")]
    dot_uh = sum((ui * hi for ui, hi in zip(u, h)), D("0"))
    assert abs(dot_uh) < D("1e-12")

    # Verify strict minimal L2 norm: perturbing h* by any non-zero u in ker(B_H) increases ||h||_2
    h_alt = [hi + ui * D("1000") for hi, ui in zip(h, u)]
    l2_alt = sum((x * x for x in h_alt), D("0")).sqrt()
    assert overlay.hedge_l2_norm_usd < l2_alt

    # Verify capped overlay STILL strictly reduces factor drift
    capped = monitor.compute_orthogonal_hedge_overlay(
        net_exp, loadings, hedge_instruments=["A1", "A2", "A3"], max_hedge_notional_usd=D("5000")
    )
    assert capped.pure_risk_reduction_verified is True
    assert capped.drift_l2_after_usd < capped.drift_l2_before_usd
    assert all(abs(v) <= D("5000") for v in capped.hedge_notional_by_asset_usd.values())

    # Verify rank-deficient factor matrix (unhedgeable F2) does not crash & still neutralizes F1
    rank_def_loadings = {
        "A1": {"F1": D("1"), "F2": D("0")},
        "A2": {"F1": D("2"), "F2": D("0")},
        "A3": {"F1": D("0"), "F2": D("1")},
    }
    rd_overlay = monitor.compute_orthogonal_hedge_overlay(
        {"A1": D("50000"), "A3": D("10000")},
        rank_def_loadings,
        hedge_instruments=["A1", "A2"],  # A3 excluded so F2 is unhedgeable
    )
    assert rd_overlay.pure_risk_reduction_verified is True
    assert rd_overlay.factor_drift_after_usd["F1"] == D("0")
    assert rd_overlay.factor_drift_after_usd["F2"] == D("10000")


# ---------------------------------------------------------------------------
# 6. Live state/paper/* Harvester & Offline Fallback
# ---------------------------------------------------------------------------


def test_harvest_live_paper_book_desires_and_offline_fallback(tmp_path: Path):
    # Absent directory -> deterministic offline fixture fallback
    fixture_desires = harvest_live_paper_book_desires(tmp_path / "does_not_exist")
    assert len(fixture_desires) >= 10
    assert any(d.is_risk_reduction for d in fixture_desires)

    # Populate synthetic APEX state/paper/* layout
    paper_dir = tmp_path / "state" / "paper"
    (paper_dir / "live_edge_book").mkdir(parents=True)
    (paper_dir / "live_edge_book" / "book_state.json").write_text(
        json.dumps({
            "open_positions": [
                {
                    "vector": "O2_liq_cascade",
                    "coin": "BTC",
                    "side": "long",
                    "qty": "0.5",
                    "mark_px": "96000",
                },
                # Malformed NaN & secret-key entries must be skipped safely, never crash or leak
                {
                    "vector": "bad_nan",
                    "coin": "BTC",
                    "side": "long",
                    "qty": "NaN",
                    "mark_px": "96000",
                },
                {
                    "vector": "bad_secret",
                    "coin": "ETH",
                    "side": "long",
                    "qty": "1",
                    "mark_px": "3400",
                    "private_key": "0x" + "ab" * 32,
                },
            ]
        }),
        encoding="utf-8",
    )
    (paper_dir / "carry_book").mkdir(parents=True)
    (paper_dir / "carry_book" / "book_state.json").write_text(
        json.dumps({
            "sleeves": {
                "CC_HL": {
                    "positions": {
                        "BTC": {"perp_qty": "-0.3", "mark_px": "96000"},
                    }
                }
            }
        }),
        encoding="utf-8",
    )

    snap = build_center_book_snapshot(state_dir=tmp_path)
    assert snap["data_source"] == "LIVE_PAPER_STATE"
    assert snap["books_harvested"] == ["carry_book", "live_edge_book"]
    assert snap["summary"]["orders_count"] == 2
    assert snap["summary"]["qty_conservation_max_error"] == "0"
    assert Decimal(snap["summary"]["internally_crossed_notional_usd"]) == Decimal("57600.00")
    assert len(snap["rejected_inputs"]) == 2
    # Secret string must NEVER appear anywhere in serialized snapshot
    raw_json = json.dumps(snap, allow_nan=False)
    assert ("ab" * 32) not in raw_json
    assert verify_center_book_snapshot(snap) is True


# ---------------------------------------------------------------------------
# 7. Fail-Closed Validation, Viewer-Safe Redaction, Snapshot Integrity & CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_kwargs", [
    {"delta_qty": Decimal("NaN")},
    {"delta_qty": Decimal("sNaN")},
    {"delta_qty": Decimal("Infinity")},
    {"delta_qty": float("nan")},
    {"delta_qty": float("-inf")},
    {"delta_qty": True},
    {"mid_price": D("0")},
    {"mid_price": D("-100")},
    {"mid_price": "NaN"},
    {"half_life_s": D("0")},
    {"half_life_s": D("-5")},
    {"expected_alpha_bps": D("-1")},
    {"venue_spread_bps": D("-0.5")},
    {"adv_usd": D("0")},
    {"sigma_daily": D("-0.01")},
    {"urgency_override": "BOGUS_OVERRIDE"},
    {"reduce_only": "yes"},
    {"pod_id": ""},
    {"pod_id": "0x" + "11" * 32},
    {"pod_id": "sk-proj-1234567890abcdefghijklmnop"},
])
def test_fail_closed_malformed_nan_negative_and_secret_inputs(bad_kwargs):
    base = {
        "pod_id": "trend_vt",
        "desk": "trend",
        "asset": "BTC",
        "delta_qty": D("1"),
        "mid_price": D("95000"),
    }
    base.update(bad_kwargs)
    with pytest.raises(ValueError):
        PodOrderDesire(**base)


def test_fail_closed_stale_future_mid_divergence_and_forbidden_keys():
    engine = CenterBookCrossEngine(max_mid_divergence_bps=D("50"))
    now_ms = 1_795_996_800_000

    # Future timestamp rejected
    with pytest.raises(ValueError, match="Future timestamp"):
        engine.net_and_cross(
            [PodOrderDesire(pod_id="p1", desk="trend", asset="BTC", delta_qty=D("1"), mid_price=D("95000"), ts_ms=now_ms + 1)],
            now_ms=now_ms,
        )

    # Stale timestamp rejected
    with pytest.raises(ValueError, match="Stale telemetry"):
        engine.net_and_cross(
            [PodOrderDesire(pod_id="p1", desk="trend", asset="BTC", delta_qty=D("1"), mid_price=D("95000"), ts_ms=now_ms - 5000)],
            now_ms=now_ms,
            max_age_ms=1000,
        )

    # Mid-price divergence > 50 bps rejected
    with pytest.raises(ValueError, match="Mid price divergence"):
        engine.net_and_cross([
            PodOrderDesire(pod_id="p1", desk="trend", asset="BTC", delta_qty=D("1"), mid_price=D("95000")),
            PodOrderDesire(pod_id="p2", desk="carry", asset="BTC", delta_qty=D("-1"), mid_price=D("96000")),
        ])

    # Forbidden secret/customer keys in raw mapping rejected
    for bad_key in ("private_key", "api_key", "secret", "token", "customer_id", "mainnet_armed"):
        with pytest.raises(ValueError, match="Forbidden secret/PII key"):
            engine.net_and_cross([
                {
                    "pod_id": "p1",
                    "asset": "BTC",
                    "delta_qty": "1",
                    "mid_price": "95000",
                    bad_key: "value",
                }
            ])


def test_snapshot_determinism_viewer_redaction_tamper_detection_and_cli(tmp_path: Path):
    # Deterministic bit-for-bit identical snapshots
    s1 = build_center_book_snapshot()
    s2 = build_center_book_snapshot()
    assert s1 == s2
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]
    assert verify_center_book_snapshot(s1) is True
    assert s1["viewer_safe"] is True
    assert s1["paper_shadow_only"] is True
    assert s1["live_order_capable"] is False

    # Strict RFC-8259 JSON (no NaN / Inf)
    encoded = json.dumps(s1, sort_keys=True, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded

    # Tampering any field breaks SHA-256 verification
    tampered = copy.deepcopy(s1)
    tampered["summary"]["savings_total_usd"] = "999999.0000"
    assert verify_center_book_snapshot(tampered) is False

    # 40-hex 0x wallet address in pod_id is masked in viewer snapshot
    addr = "0x1234567890abcdef1234567890abcdef12345678"
    s_addr = build_center_book_snapshot(
        pod_desires=[
            PodOrderDesire(pod_id=f"pod_{addr}", desk="flow", asset="BTC", delta_qty=D("1"), mid_price=D("95000")),
        ]
    )
    raw_addr_json = json.dumps(s_addr, allow_nan=False)
    assert addr not in raw_addr_json
    assert "0x1234...5678" in raw_addr_json
    assert verify_center_book_snapshot(s_addr) is True

    # CLI atomic output test
    out_file = tmp_path / "center_book_snap.json"
    rc = cb.main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded == s1
    assert verify_center_book_snapshot(loaded) is True
