"""Unit and property tests for apex.capital_scaling_engine (Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from apex import capital_scaling_engine as cse
from apex.replay_harness import prove_causality

NOW_MS = 1_798_675_200_000
ROOT = Path(__file__).resolve().parents[1]


def _make_target(
    symbol: str = "BTC-PERP",
    *,
    target_weight=Decimal("0.50"),
    daily_turnover=Decimal("0.40"),
    gross_edge_apr_pct=Decimal("40"),
    l2_depth_10bps_usd=Decimal("500000"),
    daily_volume_usd=Decimal("500000000"),
    timestamp_ms: int = NOW_MS,
    hl_fee_bps=Decimal("4.5"),
    hl_maker_fee_bps=Decimal("1.5"),
    maker_share_pct=Decimal("0"),
    min_order_usd=Decimal("10"),
    max_depth_participation=Decimal("0.25"),
    max_adv_participation=Decimal("0.02"),
    annual_vol_pct=Decimal("40"),
) -> cse.SleeveAssetTarget:
    return cse.SleeveAssetTarget(
        symbol=symbol,
        target_weight=target_weight,
        daily_turnover=daily_turnover,
        gross_edge_apr_pct=gross_edge_apr_pct,
        l2_depth_10bps_usd=l2_depth_10bps_usd,
        daily_volume_usd=daily_volume_usd,
        timestamp_ms=timestamp_ms,
        hl_fee_bps=hl_fee_bps,
        hl_maker_fee_bps=hl_maker_fee_bps,
        maker_share_pct=maker_share_pct,
        min_order_usd=min_order_usd,
        max_depth_participation=max_depth_participation,
        max_adv_participation=max_adv_participation,
        annual_vol_pct=annual_vol_pct,
    )


def _sample_portfolio(ts_ms: int = NOW_MS) -> list[cse.SleeveAssetTarget]:
    return [
        _make_target(
            "BTC-PERP",
            target_weight=Decimal("0.40"),
            daily_turnover=Decimal("0.25"),
            gross_edge_apr_pct=Decimal("30"),
            l2_depth_10bps_usd=Decimal("1000000"),
            daily_volume_usd=Decimal("1500000000"),
            maker_share_pct=Decimal("40"),
            annual_vol_pct=Decimal("45"),
            timestamp_ms=ts_ms,
        ),
        _make_target(
            "ETH-PERP",
            target_weight=Decimal("0.35"),
            daily_turnover=Decimal("0.30"),
            gross_edge_apr_pct=Decimal("34"),
            l2_depth_10bps_usd=Decimal("600000"),
            daily_volume_usd=Decimal("800000000"),
            maker_share_pct=Decimal("30"),
            annual_vol_pct=Decimal("55"),
            timestamp_ms=ts_ms,
        ),
        _make_target(
            "SOL-PERP",
            target_weight=Decimal("0.25"),
            daily_turnover=Decimal("0.40"),
            gross_edge_apr_pct=Decimal("45"),
            l2_depth_10bps_usd=Decimal("150000"),
            daily_volume_usd=Decimal("200000000"),
            maker_share_pct=Decimal("20"),
            annual_vol_pct=Decimal("70"),
            timestamp_ms=ts_ms,
        ),
    ]


def _clean_telemetry(ts_ms: int = NOW_MS, **overrides) -> cse.RealizedLiveTelemetry:
    base = dict(
        live_days_completed=20,
        realized_vs_model_slippage_ratio=Decimal("1.05"),
        recon_breaks_count=0,
        failed_orders_count=0,
        max_drawdown_pct=Decimal("0.015"),
        defcon_level=5,
        timestamp_ms=ts_ms,
    )
    base.update(overrides)
    return cse.RealizedLiveTelemetry(**base)


# --------------------------------------------------------------------------- 1. Lane A & isolation invariants


def test_module_lane_a_flags_and_schema():
    assert cse.PAPER_SHADOW_ONLY is True
    assert cse.LIVE_ORDER_CAPABLE is False
    assert cse.THREE_PLANE_ISOLATED is True
    assert cse.SCHEMA == "apex.capital_scaling.v1"


def test_module_has_zero_live_or_network_imports():
    src = (ROOT / "apex" / "capital_scaling_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden_prefixes = (
        "apex.live",
        "apex.desk",
        "apex.fund",
        "apex.ratelimit",
        "apex.risk_guardrails",
        "urllib",
        "http",
        "requests",
        "httpx",
        "aiohttp",
        "socket",
        "websockets",
        "ccxt",
        "hyperliquid",
        "eth_account",
        "web3",
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for mod in imported:
        assert not any(mod == p or mod.startswith(p + ".") for p in forbidden_prefixes), mod


@pytest.mark.parametrize(
    "bad_key",
    ["wallet_address", "private_key", "customer_id", "api_key", "cloid", "password", "token", "email"],
)
def test_forbidden_pii_and_credential_keys_refused(bad_key):
    row = {
        "symbol": "BTC-PERP",
        "target_weight": "0.5",
        "daily_turnover": "0.2",
        "gross_edge_apr_pct": "30",
        "l2_depth_10bps_usd": "500000",
        "daily_volume_usd": "500000000",
        "timestamp_ms": NOW_MS,
        bad_key: "redacted_value",
    }
    with pytest.raises(cse.ThreePlaneIsolationError):
        cse.evaluate_capital_tier([row], Decimal("50000"), now_ms=NOW_MS)


def test_forbidden_key_in_telemetry_refused():
    row = {
        "live_days_completed": 15,
        "realized_vs_model_slippage_ratio": "1.0",
        "recon_breaks_count": 0,
        "failed_orders_count": 0,
        "max_drawdown_pct": "0.01",
        "defcon_level": 5,
        "timestamp_ms": NOW_MS,
        "wallet_address": "0x1111111111111111111111111111111111111111",
    }
    with pytest.raises(cse.ThreePlaneIsolationError):
        cse.plan_capital_ramp(Decimal("30000"), row, now_ms=NOW_MS)


def test_mask_addresses_masks_0x_40hex_in_text_and_snapshot():
    addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    masked = cse.mask_addresses(f"VAULT-{addr}")
    assert masked == "VAULT-0xAbCd...Ef01"
    assert addr not in masked

    target = _make_target(symbol=f"VAULT_{addr}")
    snap = cse.build_capital_scaling_snapshot([target], now_ms=NOW_MS)
    serialized = json.dumps(snap)
    assert addr not in serialized
    assert "0xAbCd...Ef01" in serialized
    assert cse.verify_capital_scaling_snapshot(snap) is True


def test_ambient_low_decimal_precision_does_not_affect_results():
    targets = _sample_portfolio()
    tel = _clean_telemetry()
    expected = cse.build_capital_scaling_snapshot(
        targets, now_ms=NOW_MS, current_stage_equity_usd=Decimal("30000"), live_telemetry=tel
    )
    with localcontext() as ctx:
        ctx.prec = 6
        actual = cse.build_capital_scaling_snapshot(
            targets, now_ms=NOW_MS, current_stage_equity_usd=Decimal("30000"), live_telemetry=tel
        )
    assert actual == expected
    assert actual["content_sha256"] == expected["content_sha256"]


# --------------------------------------------------------------------------- 2. Exact Decimal math & slippage monotonicity


def test_single_asset_exact_decimal_accounting():
    # Single asset: E = 100_000, w = 1.0, tau = 0.25, passes = 1
    # pos = 100_000, daily_traded = 25_000, order = 25_000
    # depth = 100_000 -> depth_part = 0.25 -> sqrt(0.25) = 0.5 -> impact = 10 * 0.5 = 5.0 bps
    # maker_share = 50% -> eff_fee = 0.5 * 4.5 + 0.5 * 1.5 = 3.0 bps
    # eff_slip = 5.0 * (0.5 + 0.25 * 0.5) = 5.0 * 0.625 = 3.125 bps
    # gross_apr = 40% -> gross_profit = 40_000
    # annual_traded = 25_000 * 365 = 9_125_000
    # annual_fee = 9_125_000 * 3 / 10_000 = 2_737.50
    # annual_slip = 9_125_000 * 3.125 / 10_000 = 2_851.5625 -> 2_851.56
    # net_profit = 40_000 - 2_737.50 - 2_851.5625 = 34_410.9375 -> 34_410.94
    t = _make_target(
        "BTC-PERP",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("0.25"),
        gross_edge_apr_pct=Decimal("40"),
        l2_depth_10bps_usd=Decimal("100000"),
        daily_volume_usd=Decimal("10000000"),
        maker_share_pct=Decimal("50"),
        annual_vol_pct=Decimal("20"),
    )
    ev = cse.evaluate_capital_tier([t], Decimal("100000"), now_ms=NOW_MS)
    assert len(ev.assets) == 1
    a = ev.assets[0]
    assert a.position_notional_usd == Decimal("100000.00")
    assert a.daily_traded_notional_usd == Decimal("25000.00")
    assert a.order_notional_usd == Decimal("25000.00")
    assert a.effective_fee_bps == Decimal("3.000000")
    assert a.raw_impact_slippage_bps == Decimal("5.000000")
    assert a.effective_slippage_bps == Decimal("3.125000")
    assert a.depth_participation == Decimal("0.250000")
    assert a.adv_participation == Decimal("0.002500")
    assert a.gross_annual_profit_usd == Decimal("40000.00")
    assert a.annual_fee_cost_usd == Decimal("2737.50")
    assert a.annual_slippage_cost_usd == Decimal("2851.56")
    assert a.net_annual_profit_usd == Decimal("34410.94")
    assert ev.gross_apr_pct == Decimal("40.0000")
    assert ev.fee_drag_apr_pct == Decimal("2.7375")
    assert ev.slippage_drag_apr_pct == Decimal("2.8516")
    assert ev.net_apr_pct == Decimal("34.4109")
    assert ev.portfolio_annual_vol_pct == Decimal("20.0000")
    assert ev.gross_sharpe == Decimal("2.0000")
    assert ev.net_sharpe == Decimal("1.7205")
    assert ev.is_safe_tier is True


def test_slippage_strictly_monotonically_increases_with_aum():
    curve = cse.evaluate_capacity_curve(_sample_portfolio(), now_ms=NOW_MS)
    assert [t.equity_usd for t in curve.tiers] == [Decimal(f"{x}.00") for x in cse.DEFAULT_EQUITY_TIERS_USD]
    for prev, curr in zip(curve.tiers, curve.tiers[1:]):
        assert curr.weighted_avg_impact_bps > prev.weighted_avg_impact_bps
        assert curr.max_asset_impact_bps > prev.max_asset_impact_bps
        assert curr.slippage_drag_apr_pct > prev.slippage_drag_apr_pct
        assert curr.net_apr_pct < prev.net_apr_pct
        assert curr.net_sharpe < prev.net_sharpe
        for a_prev, a_curr in zip(prev.assets, curr.assets):
            assert a_curr.raw_impact_slippage_bps > a_prev.raw_impact_slippage_bps
            assert a_curr.effective_slippage_bps > a_prev.effective_slippage_bps


def test_square_root_impact_scales_by_factor_two_on_4x_equity():
    t = _make_target(target_weight=Decimal("1.0"), daily_turnover=Decimal("0.20"), l2_depth_10bps_usd=Decimal("500000"))
    e1 = cse.evaluate_capital_tier([t], Decimal("50000"), now_ms=NOW_MS)
    e4 = cse.evaluate_capital_tier([t], Decimal("200000"), now_ms=NOW_MS)
    ratio = e4.assets[0].raw_impact_slippage_bps / e1.assets[0].raw_impact_slippage_bps
    assert abs(ratio - Decimal("2")) < Decimal("0.00001")


def test_maker_share_reduces_fee_and_slippage_while_keeping_monotonicity():
    t_taker = _make_target(maker_share_pct=Decimal("0"))
    t_mixed = _make_target(maker_share_pct=Decimal("50"))
    t_maker = _make_target(maker_share_pct=Decimal("100"))
    ev_taker = cse.evaluate_capital_tier([t_taker], Decimal("100000"), now_ms=NOW_MS)
    ev_mixed = cse.evaluate_capital_tier([t_mixed], Decimal("100000"), now_ms=NOW_MS)
    ev_maker = cse.evaluate_capital_tier([t_maker], Decimal("100000"), now_ms=NOW_MS)
    assert ev_taker.assets[0].effective_fee_bps == Decimal("4.500000")
    assert ev_mixed.assets[0].effective_fee_bps == Decimal("3.000000")
    assert ev_maker.assets[0].effective_fee_bps == Decimal("1.500000")
    assert ev_taker.slippage_drag_apr_pct > ev_mixed.slippage_drag_apr_pct > ev_maker.slippage_drag_apr_pct > 0

    ev_maker_big = cse.evaluate_capital_tier([t_maker], Decimal("500000"), now_ms=NOW_MS)
    assert ev_maker_big.assets[0].effective_slippage_bps > ev_maker.assets[0].effective_slippage_bps


def test_portfolio_vol_and_sharpe_respect_pairwise_correlation():
    targets = [
        _make_target("A", target_weight=Decimal("0.5"), annual_vol_pct=Decimal("20")),
        _make_target("B", target_weight=Decimal("0.5"), annual_vol_pct=Decimal("20")),
    ]
    ev_uncorr = cse.evaluate_capital_tier(
        targets, Decimal("100000"), now_ms=NOW_MS, config=cse.CapitalScalingConfig(asset_correlation=Decimal("0"))
    )
    ev_perf_corr = cse.evaluate_capital_tier(
        targets, Decimal("100000"), now_ms=NOW_MS, config=cse.CapitalScalingConfig(asset_correlation=Decimal("1"))
    )
    # rho=0 -> sqrt(10^2 + 10^2) = 14.1421%; rho=1 -> 20%
    assert ev_uncorr.portfolio_annual_vol_pct == Decimal("14.1421")
    assert ev_perf_corr.portfolio_annual_vol_pct == Decimal("20.0000")
    assert ev_uncorr.net_sharpe > ev_perf_corr.net_sharpe


def test_zero_turnover_leg_incurs_zero_trading_cost_but_checks_depth():
    t = _make_target(
        "SPOT-HOLD",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("0"),
        gross_edge_apr_pct=Decimal("12"),
        l2_depth_10bps_usd=Decimal("100000"),
    )
    ev_ok = cse.evaluate_capital_tier([t], Decimal("20000"), now_ms=NOW_MS)
    assert ev_ok.fee_drag_apr_pct == Decimal("0")
    assert ev_ok.slippage_drag_apr_pct == Decimal("0")
    assert ev_ok.net_apr_pct == Decimal("12.0000")
    assert ev_ok.is_safe_tier is True

    ev_over = cse.evaluate_capital_tier([t], Decimal("50000"), now_ms=NOW_MS)
    assert ev_over.assets[0].depth_participation == Decimal("0.500000")
    assert ev_over.assets[0].depth_breached is True
    assert ev_over.is_safe_tier is False


def test_multi_pass_rebalance_reduces_single_order_depth_participation():
    t = _make_target(target_weight=Decimal("1.0"), daily_turnover=Decimal("1.0"), l2_depth_10bps_usd=Decimal("100000"))
    ev_1 = cse.evaluate_capital_tier(
        [t], Decimal("50000"), now_ms=NOW_MS, config=cse.CapitalScalingConfig(rebalance_passes_per_day=1)
    )
    ev_4 = cse.evaluate_capital_tier(
        [t], Decimal("50000"), now_ms=NOW_MS, config=cse.CapitalScalingConfig(rebalance_passes_per_day=4)
    )
    assert ev_1.assets[0].depth_participation == Decimal("0.500000")
    assert ev_4.assets[0].depth_participation == Decimal("0.125000")
    assert ev_1.assets[0].depth_breached is True
    assert ev_4.assets[0].depth_breached is False


def test_duplicate_symbols_and_empty_targets_rejected():
    t = _make_target("BTC-PERP")
    with pytest.raises(ValueError, match="duplicate"):
        cse.evaluate_capital_tier([t, t], Decimal("50000"), now_ms=NOW_MS)
    with pytest.raises(ValueError, match="non-empty"):
        cse.evaluate_capital_tier([], Decimal("50000"), now_ms=NOW_MS)


def test_duplicate_equity_tiers_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        cse.evaluate_capacity_curve(
            [_make_target()], now_ms=NOW_MS, equity_tiers_usd=[Decimal("10000"), Decimal("10000")]
        )


def test_net_profit_reconciles_with_gross_minus_fees_and_slippage():
    ev = cse.evaluate_capital_tier(_sample_portfolio(), Decimal("250000"), now_ms=NOW_MS)
    diff = abs(
        ev.net_annual_profit_usd
        - (ev.gross_annual_profit_usd - ev.annual_fee_cost_usd - ev.annual_slippage_cost_usd)
    )
    assert diff <= Decimal("0.02")


# --------------------------------------------------------------------------- 3. Sub-$10 minimum-order dust skip


def test_sub_10_dollar_dust_leg_skipped_at_small_equity_and_active_at_larger_equity():
    targets = [
        _make_target("BTC-PERP", target_weight=Decimal("0.99"), daily_turnover=Decimal("0.20")),
        # At $10k: pos = $100, order = $100 * 0.05 = $5 < $10 -> dust!
        # At $30k: pos = $300, order = $300 * 0.05 = $15 >= $10 -> active!
        _make_target(
            "MICRO-PERP",
            target_weight=Decimal("0.01"),
            daily_turnover=Decimal("0.05"),
            gross_edge_apr_pct=Decimal("60"),
        ),
    ]
    ev_10k = cse.evaluate_capital_tier(targets, Decimal("10000"), now_ms=NOW_MS)
    assert ev_10k.dust_skipped_count == 1
    assert ev_10k.dust_skipped_symbols == ("MICRO-PERP",)
    assert ev_10k.dust_skipped_weight == Decimal("0.010000")
    assert ev_10k.dust_loss_apr_pct == Decimal("0.6000")
    assert ev_10k.dust_loss_usd == Decimal("60.00")
    micro_10k = next(a for a in ev_10k.assets if a.symbol == "MICRO-PERP")
    assert micro_10k.is_dust_skipped is True
    assert micro_10k.orders_per_pass == 0

    ev_30k = cse.evaluate_capital_tier(targets, Decimal("30000"), now_ms=NOW_MS)
    assert ev_30k.dust_skipped_count == 0
    assert ev_30k.dust_skipped_symbols == ()
    assert ev_30k.dust_loss_apr_pct == Decimal("0")
    micro_30k = next(a for a in ev_30k.assets if a.symbol == "MICRO-PERP")
    assert micro_30k.is_dust_skipped is False
    assert micro_30k.order_notional_usd == Decimal("15.00")


def test_position_below_min_order_skipped_even_with_zero_turnover():
    t = _make_target("TINY", target_weight=Decimal("0.0005"), daily_turnover=Decimal("0"))
    ev = cse.evaluate_capital_tier([t], Decimal("10000"), now_ms=NOW_MS)  # pos = $5 < $10
    assert ev.dust_skipped_count == 1
    assert ev.active_asset_count == 0
    assert ev.is_safe_tier is False
    assert "ALL_LEGS_DUST_SKIPPED" in ev.unsafe_reasons


def test_custom_min_order_usd_threshold_enforced():
    t = _make_target("CUSTOM", target_weight=Decimal("0.10"), daily_turnover=Decimal("0.20"), min_order_usd=Decimal("25"))
    # At $1000 equity: pos = $100, order = $20 < $25 -> dust
    ev_dust = cse.evaluate_capital_tier([t], Decimal("1000"), now_ms=NOW_MS)
    assert ev_dust.dust_skipped_count == 1
    # At $1500 equity: pos = $150, order = $30 >= $25 -> active
    ev_ok = cse.evaluate_capital_tier([t], Decimal("1500"), now_ms=NOW_MS)
    assert ev_ok.dust_skipped_count == 0


def test_dust_skip_at_10k_with_hourly_passes():
    # 24 passes/day -> at $10k with weight=0.10, turnover=0.20, order=$200/24=$8.33 < $10 -> dust
    t = _make_target("HOURLY-LEG", target_weight=Decimal("0.10"), daily_turnover=Decimal("0.20"))
    cfg = cse.CapitalScalingConfig(rebalance_passes_per_day=24)
    ev_10k = cse.evaluate_capital_tier([t], Decimal("10000"), now_ms=NOW_MS, config=cfg)
    ev_30k = cse.evaluate_capital_tier([t], Decimal("30000"), now_ms=NOW_MS, config=cfg)
    assert ev_10k.dust_skipped_count == 1
    assert ev_30k.dust_skipped_count == 0


# --------------------------------------------------------------------------- 4. Peak-profit AUM, max safe AUM, bottlenecks & rate limits


def test_optimal_aum_matches_exact_concave_peak_profit():
    # Single asset: w=1, tau=1.0, gross_edge=30%, fee=4.5bps (0% maker), depth=100_000, impact=10bps
    # c_net = 0.30 - 365 * 4.5 / 10000 = 0.30 - 0.16425 = 0.13575
    # c_slip = 365 * (10 / 10000) * sqrt(1 / 100_000) = 0.365 / sqrt(100_000)
    # E* = (2 * c_net / (3 * c_slip))^2 = (2 * 0.13575 / (3 * 0.365))^2 * 100_000
    t = _make_target(
        "PEAK-ASSET",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("1.0"),
        gross_edge_apr_pct=Decimal("30"),
        l2_depth_10bps_usd=Decimal("100000"),
        daily_volume_usd=Decimal("500000000"),
        maker_share_pct=Decimal("0"),
    )
    curve = cse.evaluate_capacity_curve([t], now_ms=NOW_MS)
    c_net = Decimal("0.13575")
    expected_star = (Decimal(2) * c_net / (Decimal(3) * Decimal("0.365"))) ** 2 * Decimal("100000")
    assert abs(curve.optimal_aum_usd - expected_star) <= Decimal("0.05")

    # Verify strict local optimality around optimal_aum_usd
    peak = cse.evaluate_capital_tier([t], curve.optimal_aum_usd, now_ms=NOW_MS)
    lo = cse.evaluate_capital_tier([t], curve.optimal_aum_usd * Decimal("0.90"), now_ms=NOW_MS)
    hi = cse.evaluate_capital_tier([t], curve.optimal_aum_usd * Decimal("1.10"), now_ms=NOW_MS)
    assert peak.net_annual_profit_usd > lo.net_annual_profit_usd
    assert peak.net_annual_profit_usd > hi.net_annual_profit_usd
    for tier in curve.tiers:
        assert peak.net_annual_profit_usd >= tier.net_annual_profit_usd


def test_negative_edge_portfolio_has_zero_optimal_and_zero_safe_aum():
    # Fee drag = 1.0 * 365 * 4.5 / 100 = 16.425% > gross 10%
    t = _make_target(
        "NEG-EDGE",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("1.0"),
        gross_edge_apr_pct=Decimal("10"),
        maker_share_pct=Decimal("0"),
    )
    curve = cse.evaluate_capacity_curve([t], now_ms=NOW_MS)
    assert curve.optimal_aum_usd == Decimal("0")
    assert curve.peak_net_annual_profit_usd == Decimal("0")
    assert curve.max_safe_aum_usd == Decimal("0")
    assert curve.binding_safe_constraint == "NET_EDGE_BREAKEVEN"


def test_depth_participation_bottleneck_detection_and_max_safe_cap():
    # w=0.5, tau=0.5 -> order = 0.25 * E; depth = 20_000, max_depth_part = 0.25 -> max order = 5_000 -> E_max = 20_000
    t = _make_target(
        "THIN-BOOK",
        target_weight=Decimal("0.50"),
        daily_turnover=Decimal("0.50"),
        gross_edge_apr_pct=Decimal("80"),
        l2_depth_10bps_usd=Decimal("20000"),
        daily_volume_usd=Decimal("500000000"),
        max_depth_participation=Decimal("0.25"),
        max_adv_participation=Decimal("0.02"),
    )
    curve = cse.evaluate_capacity_curve([t], now_ms=NOW_MS)
    assert curve.max_safe_aum_usd == Decimal("20000.00")
    assert curve.binding_safe_constraint == "DEPTH_PARTICIPATION"

    at_cap = cse.evaluate_capital_tier([t], curve.max_safe_aum_usd, now_ms=NOW_MS)
    over_cap = cse.evaluate_capital_tier([t], curve.max_safe_aum_usd + Decimal("1"), now_ms=NOW_MS)
    assert at_cap.is_safe_tier is True
    assert over_cap.is_safe_tier is False
    assert over_cap.bottleneck_assets == ("THIN-BOOK",)
    assert "DEPTH_PARTICIPATION_BREACH" in over_cap.assets[0].bottleneck_reasons


def test_adv_participation_bottleneck_detection_and_max_safe_cap():
    # w=1.0, tau=0.5 -> daily_traded = 0.5 * E; ADV = 1_000_000, max_adv_part = 0.02 -> max daily = 20_000 -> E_max = 40_000
    t = _make_target(
        "LOW-ADV",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("0.50"),
        gross_edge_apr_pct=Decimal("60"),
        l2_depth_10bps_usd=Decimal("5000000"),
        daily_volume_usd=Decimal("1000000"),
        max_depth_participation=Decimal("0.25"),
        max_adv_participation=Decimal("0.02"),
    )
    curve = cse.evaluate_capacity_curve([t], now_ms=NOW_MS)
    assert curve.max_safe_aum_usd == Decimal("40000.00")
    assert curve.binding_safe_constraint == "ADV_PARTICIPATION"

    over = cse.evaluate_capital_tier([t], Decimal("40001"), now_ms=NOW_MS)
    assert over.is_safe_tier is False
    assert over.bottleneck_assets == ("LOW-ADV",)
    assert "ADV_PARTICIPATION_BREACH" in over.assets[0].bottleneck_reasons


def test_rate_limit_utilization_and_breach_caps_max_safe_aum():
    # Configure high orders_per_active_leg and tight child slice so rate limit binds before depth/ADV
    targets = [
        _make_target(
            f"COIN-{i}",
            target_weight=Decimal("0.10"),
            daily_turnover=Decimal("0.50"),
            gross_edge_apr_pct=Decimal("80"),
            l2_depth_10bps_usd=Decimal("50000"),
            daily_volume_usd=Decimal("500000000"),
            max_depth_participation=Decimal("1.0"),
        )
        for i in range(10)
    ]
    cfg = cse.CapitalScalingConfig(
        orders_per_active_leg_per_pass=10,
        weight_per_order=Decimal("2"),
        burst_passes_per_minute=2,
        child_slice_depth_fraction=Decimal("0.05"),  # slice cap = $2,500
        hl_rate_limit_weight_per_min=Decimal("1200"),
        max_rate_limit_utilization=Decimal("0.70"),  # max 840 weight/min -> max 210 orders/pass -> max 2 slices/leg -> order <= $5,000 -> E <= $100,000
    )
    ev_small = cse.evaluate_capital_tier(targets, Decimal("50000"), now_ms=NOW_MS, config=cfg)
    assert ev_small.rate_limit_breached is False
    assert ev_small.projected_rate_limit_weight_per_min == Decimal("400.00")
    assert ev_small.rate_limit_utilization_pct == Decimal("33.3333")

    ev_large = cse.evaluate_capital_tier(targets, Decimal("200000"), now_ms=NOW_MS, config=cfg)
    assert ev_large.rate_limit_breached is True
    assert "RATE_LIMIT_UTILIZATION_BREACH" in ev_large.unsafe_reasons
    assert ev_large.is_safe_tier is False

    curve = cse.evaluate_capacity_curve(targets, now_ms=NOW_MS, config=cfg)
    assert curve.binding_safe_constraint == "RATE_LIMIT"
    assert curve.max_safe_aum_usd == Decimal("100000.00")
    assert cse.evaluate_capital_tier(targets, curve.max_safe_aum_usd, now_ms=NOW_MS, config=cfg).is_safe_tier is True
    assert (
        cse.evaluate_capital_tier(targets, curve.max_safe_aum_usd + Decimal("0.01"), now_ms=NOW_MS, config=cfg).is_safe_tier
        is False
    )


def test_margin_utilization_breach_blocks_all_tiers():
    # gross_leverage = 2.5 vs max_gross_leverage = 3.0 -> margin_util = 83.33% > 80%
    targets = [
        _make_target("BTC-PERP", target_weight=Decimal("1.5")),
        _make_target("ETH-PERP", target_weight=Decimal("1.0")),
    ]
    curve = cse.evaluate_capacity_curve(targets, now_ms=NOW_MS)
    assert curve.max_safe_aum_usd == Decimal("0")
    assert curve.binding_safe_constraint == "MARGIN_UTILIZATION"
    assert all(t.margin_breached and not t.is_safe_tier for t in curve.tiers)


def test_net_edge_breakeven_can_bind_before_depth_and_adv():
    # Very thin edge above fee drag so slippage kills net edge before 25% depth participation
    # Fee drag = 1 * 1 * 365 * 4.5 / 100 = 16.425%; gross = 18% -> net margin = 1.575% -> max slip = 0.4315 bps
    t = _make_target(
        "LOW-EDGE",
        target_weight=Decimal("1.0"),
        daily_turnover=Decimal("1.0"),
        gross_edge_apr_pct=Decimal("18"),
        l2_depth_10bps_usd=Decimal("1000000"),
        daily_volume_usd=Decimal("5000000000"),
        max_depth_participation=Decimal("0.25"),
        max_adv_participation=Decimal("0.02"),
    )
    curve = cse.evaluate_capacity_curve([t], now_ms=NOW_MS)
    assert curve.binding_safe_constraint == "NET_EDGE_BREAKEVEN"
    assert curve.max_safe_aum_usd > 0
    assert cse.evaluate_capital_tier([t], curve.max_safe_aum_usd, now_ms=NOW_MS).net_apr_pct > 0
    assert cse.evaluate_capital_tier([t], curve.max_safe_aum_usd + Decimal("1"), now_ms=NOW_MS).net_apr_pct <= 0


# --------------------------------------------------------------------------- 5. Staged capital ramp & promotion gatekeeper


@pytest.mark.parametrize(
    ("current_eq", "expected_next", "cur_idx", "next_idx"),
    [
        (Decimal("30000"), Decimal("75000.00"), 0, 1),
        (Decimal("75000"), Decimal("150000.00"), 1, 2),
        (Decimal("150000"), Decimal("250000.00"), 2, 3),
        (Decimal("250000"), Decimal("500000.00"), 3, 4),
    ],
)
def test_ramp_promotes_through_all_stages_requiring_owner_approval(current_eq, expected_next, cur_idx, next_idx):
    dec = cse.plan_capital_ramp(current_eq, _clean_telemetry(), now_ms=NOW_MS)
    assert dec.action == cse.PROMOTE_NEXT_STAGE
    assert dec.current_stage_index == cur_idx
    assert dec.target_stage_index == next_idx
    assert dec.recommended_equity_usd == expected_next
    assert dec.requires_owner_approval is True
    assert dec.reasons == ("ALL_PROMOTION_GATES_PASSED",)


def test_ramp_at_max_stage_holds_without_approval():
    dec = cse.plan_capital_ramp(Decimal("500000"), _clean_telemetry(), now_ms=NOW_MS)
    assert dec.action == cse.HOLD_STAGE
    assert dec.recommended_equity_usd == Decimal("500000.00")
    assert dec.requires_owner_approval is False
    assert "ALREADY_AT_MAX_STAGE" in dec.reasons


def test_ramp_holds_when_live_days_below_minimum():
    dec = cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(live_days_completed=13), now_ms=NOW_MS)
    assert dec.action == cse.HOLD_STAGE
    assert dec.recommended_equity_usd == Decimal("30000.00")
    assert dec.requires_owner_approval is False
    assert "MIN_LIVE_DAYS_NOT_MET" in dec.reasons


def test_ramp_holds_when_slippage_ratio_in_hold_band_including_1_50():
    dec = cse.plan_capital_ramp(
        Decimal("75000"), _clean_telemetry(realized_vs_model_slippage_ratio=Decimal("1.50")), now_ms=NOW_MS
    )
    assert dec.action == cse.HOLD_STAGE
    assert dec.recommended_equity_usd == Decimal("75000.00")
    assert "SLIPPAGE_ABOVE_PROMOTE_BAND" in dec.reasons


def test_ramp_holds_when_drawdown_in_hold_band():
    dec = cse.plan_capital_ramp(
        Decimal("75000"), _clean_telemetry(max_drawdown_pct=Decimal("0.0499")), now_ms=NOW_MS
    )
    assert dec.action == cse.HOLD_STAGE
    assert "DRAWDOWN_ABOVE_PROMOTE_BAND" in dec.reasons


def test_ramp_derisks_on_recon_breaks():
    dec = cse.plan_capital_ramp(Decimal("150000"), _clean_telemetry(recon_breaks_count=1), now_ms=NOW_MS)
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("75000.00")
    assert dec.requires_owner_approval is False
    assert "RECON_BREAKS_NONZERO" in dec.reasons


def test_ramp_derisks_on_failed_orders():
    dec = cse.plan_capital_ramp(Decimal("150000"), _clean_telemetry(failed_orders_count=1), now_ms=NOW_MS)
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("75000.00")
    assert dec.requires_owner_approval is False
    assert "FAILED_ORDERS_NONZERO" in dec.reasons


def test_ramp_derisks_on_slippage_ratio_above_1_50():
    dec = cse.plan_capital_ramp(
        Decimal("150000"), _clean_telemetry(realized_vs_model_slippage_ratio=Decimal("1.5001")), now_ms=NOW_MS
    )
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("75000.00")
    assert "SLIPPAGE_RATIO_BREACH" in dec.reasons


def test_ramp_derisks_on_drawdown_at_or_above_5_pct():
    dec = cse.plan_capital_ramp(
        Decimal("250000"), _clean_telemetry(max_drawdown_pct=Decimal("0.05")), now_ms=NOW_MS
    )
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("150000.00")
    assert "DRAWDOWN_BREACH" in dec.reasons


@pytest.mark.parametrize("defcon", [3, 2, 1])
def test_ramp_derisks_on_defcon_3_or_lower(defcon):
    dec = cse.plan_capital_ramp(Decimal("75000"), _clean_telemetry(defcon_level=defcon), now_ms=NOW_MS)
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("30000.00")
    assert dec.requires_owner_approval is False
    assert "DEFCON_ELEVATED_OR_WORSE" in dec.reasons


def test_ramp_stage_zero_derisk_steps_down_to_floor():
    dec = cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(recon_breaks_count=2), now_ms=NOW_MS)
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert dec.recommended_equity_usd == Decimal("10000.00")
    assert dec.recommended_equity_usd < dec.current_stage_equity_usd


def test_ramp_reports_all_simultaneous_derisk_triggers():
    tel = _clean_telemetry(
        recon_breaks_count=1,
        failed_orders_count=2,
        realized_vs_model_slippage_ratio=Decimal("2.0"),
        max_drawdown_pct=Decimal("0.08"),
        defcon_level=2,
    )
    dec = cse.plan_capital_ramp(Decimal("150000"), tel, now_ms=NOW_MS)
    assert dec.action == cse.DE_RISK_DOWN_STAGE
    assert set(dec.reasons) == {
        "RECON_BREAKS_NONZERO",
        "FAILED_ORDERS_NONZERO",
        "SLIPPAGE_RATIO_BREACH",
        "DRAWDOWN_BREACH",
        "DEFCON_ELEVATED_OR_WORSE",
    }


def test_ramp_integrates_max_safe_aum_cap():
    # Promotion to $75k blocked when max_safe_aum = $60k -> HOLD_STAGE
    hold = cse.plan_capital_ramp(
        Decimal("30000"), _clean_telemetry(), now_ms=NOW_MS, max_safe_aum_usd=Decimal("60000")
    )
    assert hold.action == cse.HOLD_STAGE
    assert "NEXT_STAGE_EXCEEDS_MAX_SAFE_AUM" in hold.reasons

    # Current $150k > max_safe_aum $60k -> DE_RISK capped at $60k
    derisk = cse.plan_capital_ramp(
        Decimal("150000"), _clean_telemetry(), now_ms=NOW_MS, max_safe_aum_usd=Decimal("60000")
    )
    assert derisk.action == cse.DE_RISK_DOWN_STAGE
    assert derisk.recommended_equity_usd == Decimal("60000.00")
    assert "CURRENT_EQUITY_EXCEEDS_MAX_SAFE_AUM" in derisk.reasons


def test_invalid_ramp_config_rejected():
    with pytest.raises(ValueError, match="strictly increasing"):
        cse.plan_capital_ramp(
            Decimal("30000"),
            _clean_telemetry(),
            now_ms=NOW_MS,
            config=cse.CapitalRampConfig(stages_usd=(Decimal("50000"), Decimal("30000"))),
        )
    with pytest.raises(cse.CapitalScalingError):
        cse.plan_capital_ramp(
            Decimal("30000"),
            _clean_telemetry(),
            now_ms=NOW_MS,
            config=cse.CapitalRampConfig(max_promote_slippage_ratio=Decimal("2.0"), derisk_slippage_ratio=Decimal("1.5")),
        )


# --------------------------------------------------------------------------- 6. Fail-closed stale/NaN/Inf/bool rejection


def test_stale_and_future_asset_quotes_rejected():
    stale_t = _make_target(timestamp_ms=NOW_MS - 300_001)
    with pytest.raises(cse.StaleInputError):
        cse.evaluate_capital_tier([stale_t], Decimal("50000"), now_ms=NOW_MS)

    future_t = _make_target(timestamp_ms=NOW_MS + 1)
    with pytest.raises(cse.StaleInputError):
        cse.evaluate_capital_tier([future_t], Decimal("50000"), now_ms=NOW_MS)


def test_stale_and_future_ramp_telemetry_rejected():
    with pytest.raises(cse.StaleInputError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(ts_ms=NOW_MS - 300_001), now_ms=NOW_MS)
    with pytest.raises(cse.StaleInputError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(ts_ms=NOW_MS + 1), now_ms=NOW_MS)


@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), "NaN", "Inf"],
)
def test_nan_and_inf_rejected_in_capacity_and_ramp(bad_val):
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target(l2_depth_10bps_usd=bad_val)], Decimal("50000"), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target()], bad_val, now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(
            Decimal("30000"), _clean_telemetry(realized_vs_model_slippage_ratio=bad_val), now_ms=NOW_MS
        )
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(max_drawdown_pct=bad_val), now_ms=NOW_MS)


@pytest.mark.parametrize("bad_bool", [True, False])
def test_bool_rejected_across_numeric_and_int_fields(bad_bool):
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target()], bad_bool, now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target()], Decimal("50000"), now_ms=bad_bool)
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target(target_weight=bad_bool)], Decimal("50000"), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(live_days_completed=bad_bool), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(recon_breaks_count=bad_bool), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(defcon_level=bad_bool), now_ms=NOW_MS)


@pytest.mark.parametrize("bad_defcon", [0, 6, -1, "5"])
def test_invalid_defcon_level_rejected(bad_defcon):
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(defcon_level=bad_defcon), now_ms=NOW_MS)


def test_negative_or_out_of_bounds_inputs_rejected():
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target()], Decimal("-1000"), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target(l2_depth_10bps_usd=Decimal("0"))], Decimal("10000"), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.evaluate_capital_tier([_make_target(maker_share_pct=Decimal("101"))], Decimal("10000"), now_ms=NOW_MS)
    with pytest.raises(ValueError):
        cse.plan_capital_ramp(Decimal("30000"), _clean_telemetry(max_drawdown_pct=Decimal("1.5")), now_ms=NOW_MS)


# --------------------------------------------------------------------------- 7. Causal replay proof, tamper detection & atomic CLI


def _causal_bars(n: int = 8) -> list[dict]:
    return [
        {
            "symbol": "BTC-PERP",
            "target_weight": Decimal("0.50"),
            "daily_turnover": Decimal("0.30"),
            "gross_edge_apr_pct": Decimal("35"),
            "l2_depth_10bps_usd": Decimal(500_000 + i * 25_000),
            "daily_volume_usd": Decimal(800_000_000 + i * 10_000_000),
            "timestamp_ms": NOW_MS + i * 60_000,
        }
        for i in range(n)
    ]


def test_prove_causality_passes_on_capital_scaling_digest_series():
    bars = _causal_bars(8)
    proof = prove_causality(cse.capital_scaling_digest_series, bars, cuts=[2, 4, 6], seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {2, 4, 6}
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())
    # Deterministic on repeat
    assert proof == prove_causality(cse.capital_scaling_digest_series, bars, cuts=[2, 4, 6], seed=42)


def test_prove_causality_passes_on_multi_asset_bar_format():
    bars = [
        {
            "timestamp_ms": NOW_MS + i * 60_000,
            "targets": [
                {
                    "symbol": "BTC-PERP",
                    "target_weight": Decimal("0.60"),
                    "daily_turnover": Decimal("0.20"),
                    "gross_edge_apr_pct": Decimal("30"),
                    "l2_depth_10bps_usd": Decimal(800_000 + i * 15_000),
                    "daily_volume_usd": Decimal(1_200_000_000 + i * 20_000_000),
                    "timestamp_ms": NOW_MS + i * 60_000,
                },
                {
                    "symbol": "SOL-PERP",
                    "target_weight": Decimal("0.40"),
                    "daily_turnover": Decimal("0.35"),
                    "gross_edge_apr_pct": Decimal("44"),
                    "l2_depth_10bps_usd": Decimal(150_000 + i * 5_000),
                    "daily_volume_usd": Decimal(250_000_000 + i * 5_000_000),
                    "timestamp_ms": NOW_MS + i * 60_000,
                },
            ],
        }
        for i in range(6)
    ]
    proof = prove_causality(cse.capital_scaling_digest_series, bars, cuts=[2, 4], seed=7)
    assert proof["passed"] is True
    assert proof["offending_index"] is None


def test_prove_causality_catches_future_volume_lookahead_negative_control():
    bars = _causal_bars(8)

    def lookahead_tainted_series(rows):
        # Negative control: leaks full-series average daily_volume_usd into every bar!
        valid_vols = [
            Decimal(str(r["daily_volume_usd"]))
            for r in rows
            if isinstance(r.get("daily_volume_usd"), (int, Decimal)) and Decimal(str(r["daily_volume_usd"])) > 0
        ]
        future_mean_vol = (sum(valid_vols, Decimal(0)) / Decimal(len(valid_vols))) if valid_vols else Decimal("1")
        tainted = [dict(r, daily_volume_usd=future_mean_vol) for r in rows]
        return cse.capital_scaling_digest_series(tainted)

    proof = prove_causality(lookahead_tainted_series, bars, cuts=[3, 5], seed=19)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_digest_series_handles_out_of_order_bar_and_refuses_pii():
    bars = _causal_bars(4)
    bars[2]["timestamp_ms"] = bars[1]["timestamp_ms"] - 1  # out of order
    digests = cse.capital_scaling_digest_series(bars)
    assert len(digests) == 4
    assert digests[0] > 0 and digests[1] > 0 and digests[2] == 0 and digests[3] > 0

    pii_bars = _causal_bars(2)
    pii_bars[1]["private_key"] = "redacted"
    with pytest.raises(cse.ThreePlaneIsolationError):
        cse.capital_scaling_digest_series(pii_bars)


def test_snapshot_verification_and_tamper_detection():
    snap = cse.build_capital_scaling_snapshot(
        _sample_portfolio(),
        now_ms=NOW_MS,
        current_stage_equity_usd=Decimal("30000"),
        live_telemetry=_clean_telemetry(),
    )
    assert cse.verify_capital_scaling_snapshot(snap) is True
    assert snap["summary"]["ramp_action"] == cse.PROMOTE_NEXT_STAGE
    assert snap["summary"]["requires_owner_approval"] is True

    # Tamper with summary metric
    t1 = copy.deepcopy(snap)
    t1["summary"]["optimal_aum_usd"] = "999999999"
    assert cse.verify_capital_scaling_snapshot(t1) is False

    # Tamper with invariant flag
    t2 = copy.deepcopy(snap)
    t2["live_order_capable"] = True
    assert cse.verify_capital_scaling_snapshot(t2) is False

    # Tamper with digest
    t3 = copy.deepcopy(snap)
    t3["content_sha256"] = "0" * 64
    assert cse.verify_capital_scaling_snapshot(t3) is False

    # Tamper with schema
    t4 = copy.deepcopy(snap)
    t4["schema"] = "apex.capital_scaling.v999"
    assert cse.verify_capital_scaling_snapshot(t4) is False

    # Reject non-mapping and unmasked raw address even with recomputed hash
    assert cse.verify_capital_scaling_snapshot("not-a-dict") is False
    t5 = copy.deepcopy(snap)
    t5["risk_warnings"].append("0x1111111111111111111111111111111111111111")
    body5 = dict(t5)
    body5.pop("content_sha256")
    t5["content_sha256"] = cse.sha256(cse._canonical(body5)).hexdigest()
    assert cse.verify_capital_scaling_snapshot(t5) is False


def test_snapshot_requires_stage_and_telemetry_together():
    with pytest.raises(ValueError, match="together"):
        cse.build_capital_scaling_snapshot(
            _sample_portfolio(), now_ms=NOW_MS, current_stage_equity_usd=Decimal("30000")
        )
    with pytest.raises(ValueError, match="together"):
        cse.build_capital_scaling_snapshot(
            _sample_portfolio(), now_ms=NOW_MS, live_telemetry=_clean_telemetry()
        )


def test_cli_offline_sample_atomic_write_and_verify(tmp_path):
    out_file = tmp_path / "nested" / "capital_scaling.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.capital_scaling_engine",
            "--offline-sample",
            "--out",
            str(out_file),
            "--now-ms",
            str(NOW_MS),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(proc.stdout)
    assert out_file.is_file()
    leftovers = [p for p in out_file.parent.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []

    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert cse.verify_capital_scaling_snapshot(payload) is True
    assert summary["content_sha256"] == payload["content_sha256"]
    assert payload["paper_shadow_only"] is True
    assert payload["live_order_capable"] is False
    assert payload["schema"] == cse.SCHEMA
    assert Decimal(payload["summary"]["optimal_aum_usd"]) > 0
    assert Decimal(payload["summary"]["max_safe_aum_usd"]) > 0
    assert payload["summary"]["ramp_action"] == cse.PROMOTE_NEXT_STAGE
    assert payload["summary"]["requires_owner_approval"] is True
