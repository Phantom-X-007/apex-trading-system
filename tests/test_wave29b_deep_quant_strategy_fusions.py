"""Wave 29-B Comprehensive Verification Suite: Deep Quant Strategy Cross-Fusions
Across 7 Flagship Carry / Vol / Liquidation / Whale / HIP-3 Engines (Pure Lane A).

Tests verify for every one of the 7 upgraded engines:
  1. `apex/strategies/carry_maker24.py` (Binance rank + 4x ATR(20) + BTC-MA200/R2 throttle + ALO gate)
  2. `apex/fund/cross_venue_funding_arb_engine.py` (R1/R2 >200bp floor + O4 radar veto + H5/H6/H7 clock/cap)
  3. `apex/strategies/gamma_scalp_funding_arb.py` (Long-wing tail overlay + R2 box stress >=100/>=130bp)
  4. `apex/strategies/implied_funding_swap_arb.py` (R1 European box hurdle + exact Decimal viability gate)
  5. `apex/strategies/hlp_liquidation_oi_flow_alpha.py` (O2 cascade-follow inverse C244 + `weekend_fade_cascade_veto`)
  6. `apex/strategies/whale_vault_flow_alpha.py` (G2 thermal unlock inflows + M3/M9 hit-rate decay weighting)
  7. `apex/strategies/hip3_weekend_gap_arb.py` (S1 overnight/weekend drift + O2 veto + Growth Mode 90% discount)

Mandatory invariants asserted across all 7 engines:
  - Exact `Decimal` arithmetic / boundary precision
  - Fail-closed rejection of `NaN`, `Inf`, `bool`, non-European options, and stale/future telemetry
  - `live=True` raises `PermissionError` and flags stay `PAPER_SHADOW_ONLY` / `LIVE_ORDER_CAPABLE=False`
  - Risk reductions (`reduce_only=True`, `HALT`, `FLATTEN`) are NEVER blocked
  - Strictly causal `prefix_sha256` invariance under adversarial future-tail perturbation
  - Live cross-engine interoperability (R1/R2 -> XARB & Swap, O4 -> XARB, O2 veto -> HIP-3)
  - 100% backwards-compatibility of existing entrypoints & zero `apex.live.*` imports
"""
from __future__ import annotations

import ast
import datetime as dt
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

from apex.fund import cross_venue_funding_arb_engine as XARB
from apex.liq_desk import cascade_and_radar as LIQ_DESK
from apex.rates import usd_rate_map as RATE_MAP
from apex.strategies import carry_maker24 as M24
from apex.strategies import gamma_scalp_funding_arb as GSFA
from apex.strategies import hip3_weekend_gap_arb as HIP3
from apex.strategies import hlp_liquidation_oi_flow_alpha as HLP_LIQ
from apex.strategies import implied_funding_swap_arb as IFSA
from apex.strategies import whale_vault_flow_alpha as WHALE

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_795_910_400_000  # 2026-11-29T00:00:00Z (Sunday UTC — weekend closed for HIP-3!)


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode("utf-8")
    ).hexdigest()


# ===========================================================================
# 0. Constitutional Safety & Zero `apex.live.*` AST Boundary Across All 7
# ===========================================================================
def test_all_seven_engines_paper_shadow_and_zero_live_imports() -> None:
    modules = (M24, XARB, GSFA, IFSA, HLP_LIQ, WHALE, HIP3)
    for mod in modules:
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY", mod.__name__
        assert mod.PAPER_SHADOW_ONLY is True, mod.__name__
        assert mod.LIVE_ORDER_CAPABLE is False, mod.__name__

        src_path = Path(mod.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("apex.live"), f"{mod.__name__} imports {alias.name}"
                    assert alias.name != "apex.desk.execution", f"{mod.__name__} imports apex.desk.execution"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("apex.live"), f"{mod.__name__} imports {node.module}"
                assert node.module != "apex.desk.execution", f"{mod.__name__} imports apex.desk.execution"


# ===========================================================================
# 1. carry_maker24: Binance rank + 4x ATR(20) + BTC-MA200/R2 throttle + ALO
# ===========================================================================
def test_carry_maker24_fusion_decimal_stop_regime_alo_and_risk_reduction() -> None:
    with pytest.raises(PermissionError):
        M24.plan_carry_maker24_fusion_order(
            coin="SOL", side=-1, target_qty=Decimal("10"), bid=Decimal("149.95"), ask=Decimal("150.05"),
            btc_close=Decimal("95000"), btc_ma200=Decimal("80000"), live=True,
        )

    # Exact 5-sig-fig ALO post-only tick & price never crosses opposing touch
    alo_buy = M24.passive_limit_price_decimal(1, Decimal("149.95"), Decimal("150.05"))
    alo_sell = M24.passive_limit_price_decimal(-1, Decimal("149.95"), Decimal("150.05"))
    assert alo_buy < Decimal("150.05")
    assert alo_sell > Decimal("149.95")

    # 4x ATR(20) stop width: 4 * 5.0 / 150.0 = 0.133333 (exact Decimal inside [0.05, 0.60])
    # Normal regime (BTC >= MA200, box < 60 bp) -> 1.00x + ALO post_only=True
    binance_rates = {"SOL": Decimal("0.0012"), "BTC": Decimal("0.0001"), "ETH": Decimal("-0.0004")}
    normal_plan = M24.plan_carry_maker24_fusion_order(
        coin="SOL",
        side=-1,  # SOL has highest Binance funding -> rank -1 SHORT (aligned!)
        target_qty=Decimal("20"),
        bid=Decimal("149.95"),
        ask=Decimal("150.05"),
        atr20=Decimal("5.0"),
        btc_close=Decimal("95000"),
        btc_ma200=Decimal("82000"),
        box_spread_over_tbill_bp=Decimal("35"),
        binance_funding_rates=binance_rates,
        expected_carry_bp=Decimal("14.0"),
        telemetry_ts_ms=NOW_MS - 1_000,
        now_ms=NOW_MS,
    )
    assert normal_plan["allowed"] is True
    assert normal_plan["tif"] == "Alo" and normal_plan["post_only"] is True
    assert Decimal(normal_plan["effective_qty"]) == Decimal("20")
    assert Decimal(normal_plan["stop_width_pct"]) == Decimal("0.133333")
    assert normal_plan["regime"] == "NORMAL"
    assert Decimal(normal_plan["alo_fee_savings_rt_bp"]) == Decimal("6")  # 9.0 taker - 3.0 maker

    # Stress regime (BTC < MA200) -> 0.50x throttle; Crisis (box >= 130 bp) -> 0.25x throttle
    stress_plan = M24.plan_carry_maker24_fusion_order(
        coin="SOL", side=-1, target_qty=Decimal("20"), bid=Decimal("149.95"), ask=Decimal("150.05"),
        atr20=Decimal("5.0"), btc_close=Decimal("75000"), btc_ma200=Decimal("82000"),
        box_spread_over_tbill_bp=Decimal("35"), binance_funding_rates=binance_rates,
        telemetry_ts_ms=NOW_MS - 1_000, now_ms=NOW_MS,
    )
    assert stress_plan["regime"] == "STRESS" and Decimal(stress_plan["effective_qty"]) == Decimal("10")

    crisis_plan = M24.plan_carry_maker24_fusion_order(
        coin="SOL", side=-1, target_qty=Decimal("20"), bid=Decimal("149.95"), ask=Decimal("150.05"),
        atr20=Decimal("5.0"), btc_close=Decimal("95000"), btc_ma200=Decimal("82000"),
        box_spread_over_tbill_bp=Decimal("135"), binance_funding_rates=binance_rates,
        telemetry_ts_ms=NOW_MS - 1_000, now_ms=NOW_MS,
    )
    assert crisis_plan["regime"] == "CRISIS" and Decimal(crisis_plan["effective_qty"]) == Decimal("5")

    # Fail-closed on stale telemetry & NaN/Inf
    stale_plan = M24.plan_carry_maker24_fusion_order(
        coin="SOL", side=-1, target_qty=Decimal("20"), bid=Decimal("149.95"), ask=Decimal("150.05"),
        btc_close=Decimal("95000"), btc_ma200=Decimal("82000"), box_spread_over_tbill_bp=Decimal("35"),
        binance_funding_rates=binance_rates, telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
    )
    assert stale_plan["allowed"] is False and Decimal(stale_plan["effective_qty"]) == Decimal("0")

    for bad_val in (float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity"), True):
        with pytest.raises(ValueError):
            M24.compute_atr4x_stop_and_regime_throttle(
                entry_px=Decimal("150"), side=1, btc_close=Decimal("90000"),
                btc_ma200=Decimal("80000"), box_spread_over_tbill_bp=bad_val,
            )

    # Risk reductions (reduce_only / HALT / FLATTEN) are NEVER blocked even when stale, crisis, and rank disagrees!
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        exit_plan = M24.plan_carry_maker24_fusion_order(
            coin="SOL", side=1, target_qty=Decimal("20"), bid=Decimal("149.95"), ask=Decimal("150.05"),
            btc_close=Decimal("50000"), btc_ma200=Decimal("82000"), box_spread_over_tbill_bp=Decimal("180"),
            binance_funding_rates=binance_rates, expected_carry_bp=Decimal("-50"),
            telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
            reduce_only=ro, order_intent=intent,
        )
        assert exit_plan["allowed"] is True
        assert exit_plan["reduce_only"] is True
        assert Decimal(exit_plan["effective_qty"]) == Decimal("20")
        assert exit_plan["tif"] == "Ioc" and exit_plan["post_only"] is False

    # Backwards compatibility: existing simulate_maker24 unchanged
    evs = [
        M24.TapeEvent(NOW_MS, 99.99, 10.0, 100.01, 10.0),
        M24.TapeEvent(NOW_MS + 1000, 99.98, 10.0, 100.00, 10.0, trade_px=99.98, trade_sz=20.0, trade_side=-1),
    ]
    rep = M24.simulate_maker24("SOL", 1, 5.0, evs)
    assert rep.maker_ratio == pytest.approx(1.0)


def test_carry_maker24_binance_rank_causal_prefix_sha256_invariance() -> None:
    history = [
        {"SOL": Decimal("0.0009"), "BTC": Decimal("0.0001"), "ETH": Decimal("-0.0002"), "DOGE": Decimal("0.0005")}
        for _ in range(12)
    ]
    cut = 6
    base = M24.rank_binance_cross_venue_carry_causal(history, lookback=5)
    mut = list(history[: cut + 1]) + [
        {"SOL": Decimal("-0.0250"), "BTC": Decimal("0.0300"), "ETH": Decimal("0.0100"), "DOGE": Decimal("-0.0150")}
        for _ in range(len(history) - cut - 1)
    ]
    after = M24.rank_binance_cross_venue_carry_causal(mut, lookback=5)
    assert _sha256_json(base["rows"][: cut + 1]) == _sha256_json(after["rows"][: cut + 1])


# ===========================================================================
# 2. cross_venue_funding_arb_engine: R1/R2 >200bp floor + O4 veto + H5/H6/H7
# ===========================================================================
def _sample_r1_rate_map(*, box_stress_high: bool = False) -> Dict[str, Any]:
    # Build real R1 USD rate map via apex.rates.usd_rate_map!
    tbill = RATE_MAP.RateQuote(
        quote_id="US_TBILL_3M", category="TRADFI_BENCHMARK", venue="ust",
        instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.50"),
        is_tbill_benchmark=True, ts_ms=NOW_MS - 1_000,
    )
    # 90d box with width 100: normal ~4.80% APR (30bp over T-bill), stressed ~6.00% APR (150bp over T-bill)
    # B_mid = width / (1 + r * 90/365)
    target_r = Decimal("0.0600") if box_stress_high else Decimal("0.0480")
    width = Decimal("100")
    b_mid = (width / (Decimal("1") + target_r * Decimal("90") / Decimal("365"))).quantize(Decimal("0.01"))
    # Construct 4 legs matching C1 - P1 - C2 + P2 == b_mid
    # Pick K1=5000, K2=5100, P1=10, C2=10, P2=20 => C1 = b_mid + 10 + 10 - 20 = b_mid
    c1 = b_mid
    box = RATE_MAP.BoxSpreadQuote(
        quote_id="SPX_BOX_3M", venue="cboe", underlying="SPX", tenor_label="3m",
        dte_days=Decimal("90"), k1=Decimal("5000"), k2=Decimal("5100"),
        call_k1=RATE_MAP.OptionLegQuote(Decimal("5000"), "CALL", c1 - Decimal("0.02"), c1 + Decimal("0.02"), ts_ms=NOW_MS - 1_000),
        put_k1=RATE_MAP.OptionLegQuote(Decimal("5000"), "PUT", Decimal("9.98"), Decimal("10.02"), ts_ms=NOW_MS - 1_000),
        call_k2=RATE_MAP.OptionLegQuote(Decimal("5100"), "CALL", Decimal("9.98"), Decimal("10.02"), ts_ms=NOW_MS - 1_000),
        put_k2=RATE_MAP.OptionLegQuote(Decimal("5100"), "PUT", Decimal("19.98"), Decimal("20.02"), ts_ms=NOW_MS - 1_000),
        ts_ms=NOW_MS - 1_000,
    )
    return RATE_MAP.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[box], rate_quotes=[tbill])


def test_xarb_fusion_r1_r2_floor_o4_radar_h5_h6_h7_and_risk_reduction() -> None:
    with pytest.raises(PermissionError):
        XARB.evaluate_xarb_pair_fusion(
            coin="BTC", hl_funding_rate_1h=Decimal("0.0001"), cex_venue="binance",
            cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS, live=True,
        )

    calm_map = _sample_r1_rate_map(box_stress_high=False)
    stress_map = _sample_r1_rate_map(box_stress_high=True)

    # Clear opportunity: HL 0.0003/1h (262.80%/yr) vs Binance 0.0001/8h (10.95%/yr) at UTC 07:30 (PRE_SETTLEMENT for 8h!)
    pre_settle_ms = NOW_MS + (7 * 3_600_000) + (30 * 60_000)  # 07:30 UTC -> 30m before 08:00 UTC
    approved = XARB.evaluate_xarb_pair_fusion(
        coin="SOL",
        hl_funding_rate_1h=Decimal("0.0003"),
        cex_venue="binance",
        cex_funding_rate=Decimal("0.0001"),
        cex_interval_h=8,
        now_ms=pre_settle_ms,
        telemetry_ts_ms=pre_settle_ms - 5_000,
        rate_map=calm_map,
    )
    assert approved["allowed"] is True
    assert approved["clears_financing_floor"] is True
    assert Decimal(approved["net_spread_over_financing_bp"]) > Decimal("200")
    assert approved["h5_settlement_phase"] == "PRE_SETTLEMENT"
    assert approved["h6_hl_settlements_24h"] == 24 and approved["h6_cex_settlements_24h"] == 3
    assert approved["h6_interval_shortened"] is False

    # Dynamic 4h CEX interval shortening (OKX 4h) -> 6 CEX settlements/24h & H6 flagged
    short_iv = XARB.evaluate_xarb_pair_fusion(
        coin="SOL",
        hl_funding_rate_1h=Decimal("0.0003"),
        cex_venue="okx",
        cex_funding_rate=Decimal("0.0001"),
        cex_interval_h=4,
        now_ms=NOW_MS + 15 * 60_000,  # 00:15 UTC -> POST_SETTLEMENT
        telemetry_ts_ms=NOW_MS + 14 * 60_000,
        rate_map=calm_map,
    )
    assert short_iv["h5_settlement_phase"] == "POST_SETTLEMENT"
    assert short_iv["h6_cex_settlements_24h"] == 6 and short_iv["h6_interval_shortened"] is True

    # Financing floor rejection: tiny spread < 200 bp net of financing
    low_edge = XARB.evaluate_xarb_pair_fusion(
        coin="BTC",
        hl_funding_rate_1h=Decimal("0.000015"),  # 13.14%/yr
        cex_venue="bybit",
        cex_funding_rate=Decimal("0.000080"),    # 8.76%/yr -> gross 4.38%, minus ~14% amort cost & ~5% borrow < 200 bp!
        cex_interval_h=8,
        now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000,
        rate_map=calm_map,
    )
    assert low_edge["allowed"] is False
    assert "NET_SPREAD_BELOW_FINANCING_FLOOR_200BP" in low_edge["reject_reasons"]

    # R2 box-stress block (>= 100 bp)
    stressed = XARB.evaluate_xarb_pair_fusion(
        coin="SOL", hl_funding_rate_1h=Decimal("0.0003"), cex_venue="binance",
        cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000, rate_map=stress_map,
    )
    assert stressed["allowed"] is False
    assert any(r.startswith("R2_BOX_STRESS_BLOCK") for r in stressed["reject_reasons"])

    # Live O4 manipulation-radar veto from apex.liq_desk.cascade_and_radar!
    jelly_attack = LIQ_DESK.evaluate_o4_manipulation_radar(
        LIQ_DESK.OracleSourceMarketState(
            token="JELLY", spot_venue="raydium", spot_pump_pct=Decimal("0.85"),
            pump_window_minutes=Decimal("12"), spot_depth_2pct_usd=Decimal("120000"),
            perp_oi_usd=Decimal("8000000"), perp_market_cap_usd=Decimal("40000000"),
            top_account_oi_usd=Decimal("4200000"), top_account_id="0xattacker",
            top_account_side="SHORT", perp_venue="hyperliquid", ts_ms=NOW_MS - 1_000,
            hlp_or_vault_exposure_usd=Decimal("3000000"),
        ),
        now_ms=NOW_MS,
    )
    o4_blocked = XARB.evaluate_xarb_pair_fusion(
        coin="JELLY", hl_funding_rate_1h=Decimal("0.0010"), cex_venue="bybit",
        cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000, rate_map=calm_map, o4_radar=jelly_attack,
    )
    assert o4_blocked["allowed"] is False
    assert o4_blocked["o4_veto"] is True
    assert o4_blocked["o4_force_flatten_existing"] is True
    assert o4_blocked["action"] == "VETOED_O4_MANIPULATION_RADAR"

    # H7 funding-cap dislocation pinning guard (HL >= 90% of 0.50%/h cap)
    h7_pinned = XARB.evaluate_xarb_pair_fusion(
        coin="MEME", hl_funding_rate_1h=Decimal("0.0048"), cex_venue="binance",
        cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000, rate_map=calm_map,
        perp_spot_premium=Decimal("0.012"), prev_perp_spot_premium=Decimal("0.009"),
    )
    assert h7_pinned["allowed"] is False
    assert h7_pinned["h7_regime"] == "CAP_PINNED_WAIT"
    assert "H7_FUNDING_CAP_PINNED_WAIT" in h7_pinned["reject_reasons"]

    # Fail-closed on NaN/Inf/stale
    with pytest.raises(ValueError):
        XARB.evaluate_xarb_pair_fusion(
            coin="SOL", hl_funding_rate_1h=Decimal("NaN"), cex_venue="binance",
            cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
        )
    stale_xarb = XARB.evaluate_xarb_pair_fusion(
        coin="SOL", hl_funding_rate_1h=Decimal("0.0003"), cex_venue="binance",
        cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 9_999_999, max_age_ms=60_000, rate_map=calm_map,
    )
    assert stale_xarb["allowed"] is False and "STALE_TELEMETRY" in stale_xarb["reject_reasons"]

    # Unblockable risk reduction (reduce_only / HALT / FLATTEN) passes EVEN under O4 veto + box stress + H7 pin + stale!
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        unwind = XARB.evaluate_xarb_pair_fusion(
            coin="JELLY", hl_funding_rate_1h=Decimal("0.0049"), cex_venue="bybit",
            cex_funding_rate=Decimal("0.0001"), cex_interval_h=8, now_ms=NOW_MS,
            telemetry_ts_ms=NOW_MS - 9_999_999, max_age_ms=60_000,
            rate_map=stress_map, o4_radar=jelly_attack,
            reduce_only=ro, order_intent=intent,
        )
        assert unwind["allowed"] is True and unwind["reduce_only"] is True

    # Causal series prefix_sha256 invariance
    snaps = [
        {
            "coin": "SOL", "hl_funding_rate_1h": Decimal("0.0003"), "cex_venue": "binance",
            "cex_funding_rate": Decimal("0.0001"), "cex_interval_h": 8,
            "now_ms": NOW_MS + i * 3_600_000, "telemetry_ts_ms": NOW_MS + i * 3_600_000 - 1_000,
            "cheapest_financing_apr_pct": Decimal("5.0"), "box_spread_over_tbill_bp": Decimal("35"),
        }
        for i in range(10)
    ]
    cut = 4
    mut_snaps = list(snaps[: cut + 1]) + [
        {**s, "hl_funding_rate_1h": Decimal("-0.0020"), "box_spread_over_tbill_bp": Decimal("160")}
        for s in snaps[cut + 1 :]
    ]
    s_base = XARB.evaluate_xarb_fusion_series_causal(snaps)
    s_mut = XARB.evaluate_xarb_fusion_series_causal(mut_snaps)
    assert _sha256_json(s_base["rows"][: cut + 1]) == _sha256_json(s_mut["rows"][: cut + 1])

    # End-to-end fused delta-neutral plan wrapper filters O4-attacked coin while preserving clean pair
    meta = [
        {"universe": [{"name": "ACE", "szDecimals": 1}, {"name": "JELLY", "szDecimals": 0}]},
        [
            {"markPx": "2.50", "dayNtlVlm": "12000000", "openInterest": "800000"},
            {"markPx": "0.80", "dayNtlVlm": "8000000", "openInterest": "900000"},
        ],
    ]
    pred = [
        ["ACE", [["HlPerp", {"fundingRate": "0.0020", "fundingIntervalHours": 1}], ["BybitPerp", {"fundingRate": "0.0001", "fundingIntervalHours": 8}]]],
        ["JELLY", [["HlPerp", {"fundingRate": "0.0018", "fundingIntervalHours": 1}], ["BinPerp", {"fundingRate": "0.0001", "fundingIntervalHours": 8}]]],
    ]
    fused_plan = XARB.build_delta_neutral_xarb_plan_fused(
        hl_meta_ctxs=meta,
        hl_predicted_fundings=pred,
        now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000,
        rate_map=calm_map,
        o4_radar_by_coin={"JELLY": jelly_attack},
    )
    assert fused_plan["live_order_capable"] is False
    assert [p["symbol"] for p in fused_plan["pairs"]] == ["ACE"]
    assert [p["symbol"] for p in fused_plan["vetoed_pairs"]] == ["JELLY"]
    assert fused_plan["fusion_summary"]["approved_pairs"] == 1
    assert fused_plan["fusion_summary"]["vetoed_pairs"] == 1


# ===========================================================================
# 3. gamma_scalp_funding_arb: Long-wing tail overlay + R2 box stress scaling
# ===========================================================================
def test_gamma_scalp_wing_overlay_and_box_stress_scaling() -> None:
    with pytest.raises(PermissionError):
        GSFA.evaluate_wing_overlay_and_box_stress(
            spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
            base_notional_usd=50_000, box_spread_over_tbill_bp=Decimal("35"), live=True,
        )

    # Reject American options fail-closed
    with pytest.raises(ValueError, match="AMERICAN_OPTION_ASSIGNMENT_RISK"):
        GSFA.evaluate_wing_overlay_and_box_stress(
            spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
            base_notional_usd=50_000, box_spread_over_tbill_bp=Decimal("35"),
            exercise_style="AMERICAN",
        )

    # Exact Decimal boundary precision: 99.9999999999999999 < 100 (ELEVATED 0.75x), 100 -> STRESS (0.50x), 130 -> CRISIS (0.25x)
    just_under = GSFA.evaluate_wing_overlay_and_box_stress(
        spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
        base_notional_usd=100_000, box_spread_over_tbill_bp=Decimal("99.9999999999999999"),
        telemetry_ts_ms=NOW_MS - 1_000, now_ms=NOW_MS,
    )
    assert just_under["stress_regime"] == "ELEVATED"
    assert just_under["leverage_scale"] == pytest.approx(0.75)
    assert just_under["allow_short_vol"] is True
    assert just_under["wing_hedge_required"] is True
    assert just_under["defined_max_loss_usd"] > 0.0 and just_under["wing_put_strike"] < 90_000 < just_under["wing_call_strike"]

    at_stress = GSFA.evaluate_wing_overlay_and_box_stress(
        spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
        base_notional_usd=100_000, box_spread_over_tbill_bp=Decimal("100"),
        telemetry_ts_ms=NOW_MS - 1_000, now_ms=NOW_MS,
    )
    assert at_stress["stress_regime"] == "STRESS"
    assert at_stress["leverage_scale"] == pytest.approx(0.50)
    assert at_stress["allow_short_vol"] is False
    assert at_stress["short_vol_contracts"] == 0.0
    assert at_stress["defensive_long_wings_only"] is True
    assert at_stress["long_put_wing_contracts"] > 0.0

    at_crisis = GSFA.evaluate_wing_overlay_and_box_stress(
        spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
        base_notional_usd=100_000, box_spread_over_tbill_bp=Decimal("130"),
        existing_long_put_abs_delta=0.52,
        telemetry_ts_ms=NOW_MS - 1_000, now_ms=NOW_MS,
    )
    assert at_crisis["stress_regime"] == "CRISIS"
    assert at_crisis["leverage_scale"] == pytest.approx(0.25)
    assert at_crisis["scaled_notional_usd"] == pytest.approx(25_000.0)
    assert at_crisis["effective_exposure"] == "DEFENSIVE_LONG_WINGS_ONLY"
    assert at_crisis["monetize_itm_long_put"] is True

    # Fail-closed on NaN/Inf/stale
    with pytest.raises(ValueError):
        GSFA.evaluate_wing_overlay_and_box_stress(
            spot=90_000, atm_iv=0.60, base_target_exposure="LONG_GAMMA",
            base_notional_usd=10_000, box_spread_over_tbill_bp=Decimal("NaN"),
        )
    stale_gs = GSFA.evaluate_wing_overlay_and_box_stress(
        spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
        base_notional_usd=100_000, box_spread_over_tbill_bp=Decimal("35"),
        telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
    )
    assert stale_gs["allowed"] is False and stale_gs["stress_regime"] == "STALE_FAIL_CLOSED"

    # Risk reductions NEVER blocked
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        ex = GSFA.evaluate_wing_overlay_and_box_stress(
            spot=90_000, atm_iv=0.60, base_target_exposure="SHORT_VRP_CAPPED",
            base_notional_usd=100_000, box_spread_over_tbill_bp=Decimal("180"),
            telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
            reduce_only=ro, order_intent=intent,
        )
        assert ex["allowed"] is True and ex["reduce_only"] is True and ex["leverage_scale"] == 1.0

    # Causal prefix_sha256 invariance on time-series wrapper
    hist = [
        {
            "timestamp": NOW_MS + i * 86_400_000,
            "spot": 80_000.0 + i * 350.0,
            "atm_iv": 0.62,
            "rr25": 0.02,
            "bf25": 0.03,
            "perp_funding_rate_ann": 0.12,
            "future_basis_ann": 0.10,
            "box_spread_over_tbill_bp": Decimal("40") if i < 10 else Decimal("115"),
        }
        for i in range(18)
    ]
    cut = 9
    mut_hist = list(hist[: cut + 1]) + [
        {**row, "spot": 40_000.0, "atm_iv": 1.25, "box_spread_over_tbill_bp": Decimal("180")}
        for row in hist[cut + 1 :]
    ]
    out_base = GSFA.score_vol_skew_with_wing_and_box_stress_causal(hist)
    out_mut = GSFA.score_vol_skew_with_wing_and_box_stress_causal(mut_hist)
    assert _sha256_json(out_base[: cut + 1]) == _sha256_json(out_mut[: cut + 1])


# ===========================================================================
# 4. implied_funding_swap_arb: R1 box financing hurdle + exact Decimal gate
# ===========================================================================
def test_implied_funding_swap_r1_box_hurdle_and_decimal_viability() -> None:
    with pytest.raises(PermissionError):
        IFSA.evaluate_box_financed_swap_viability(
            implied_apr=Decimal("0.30"), expected_realized_apr=Decimal("0.11"),
            days_to_maturity=Decimal("30"), notional_usd=Decimal("50000"),
            box_borrow_apr=Decimal("0.05"), live=True,
        )

    # Reject American options in R1 box quote fail-closed
    with pytest.raises(ValueError, match="AMERICAN_OPTION_ASSIGNMENT_RISK"):
        IFSA.compute_r1_european_box_borrow_apr(
            k1=Decimal("5000"), k2=Decimal("5100"), dte_days=Decimal("90"),
            call_k1_bid=Decimal("98.80"), call_k1_ask=Decimal("98.84"),
            put_k1_bid=Decimal("9.98"), put_k1_ask=Decimal("10.02"),
            call_k2_bid=Decimal("9.98"), call_k2_ask=Decimal("10.02"),
            put_k2_bid=Decimal("19.98"), put_k2_ask=Decimal("20.02"),
            exercise_style="AMERICAN",
        )

    # Exact European box pricing fed directly into viability gate
    box_quote = {
        "k1": Decimal("5000"), "k2": Decimal("5100"), "dte_days": Decimal("90"),
        "call_k1_bid": Decimal("98.80"), "call_k1_ask": Decimal("98.84"),
        "put_k1_bid": Decimal("9.98"), "put_k1_ask": Decimal("10.02"),
        "call_k2_bid": Decimal("9.98"), "call_k2_ask": Decimal("10.02"),
        "put_k2_bid": Decimal("19.98"), "put_k2_ask": Decimal("20.02"),
        "four_leg_fee_per_unit": Decimal("0.02"),
    }
    viable_res = IFSA.evaluate_box_financed_swap_viability(
        implied_apr=Decimal("0.28"),
        expected_realized_apr=Decimal("0.11"),
        days_to_maturity=Decimal("30"),
        notional_usd=Decimal("50000"),
        receive_fixed=True,
        box_quote=box_quote,
        box_spread_over_tbill_bp=Decimal("35"),
        telemetry_ts_ms=NOW_MS - 1_000,
        now_ms=NOW_MS,
    )
    assert viable_res["viable"] is True and viable_res["allowed"] is True
    assert Decimal(viable_res["net_over_box_financing_apr_str"]) > Decimal("0.02")
    assert Decimal(viable_res["expected_net_profit_usd_str"]) > Decimal("0")

    # Rate-map integration & high borrow cost rejection
    calm_map = _sample_r1_rate_map(box_stress_high=False)
    low_implied = IFSA.evaluate_box_financed_swap_viability(
        implied_apr=Decimal("0.09"),
        expected_realized_apr=Decimal("0.06"),
        days_to_maturity=Decimal("30"),
        notional_usd=Decimal("50000"),
        receive_fixed=True,
        rate_map=calm_map,
    )
    assert low_implied["viable"] is False
    assert "BELOW_R1_BOX_FINANCING_HURDLE" in low_implied["reject_reasons"]

    # Fail-closed on NaN/Inf, maturity cliff (<= 24h), stale telemetry
    with pytest.raises(ValueError):
        IFSA.evaluate_box_financed_swap_viability(
            implied_apr=Decimal("NaN"), expected_realized_apr=Decimal("0.10"),
            days_to_maturity=Decimal("30"), notional_usd=Decimal("50000"), box_borrow_apr=Decimal("0.05"),
        )
    cliff = IFSA.evaluate_box_financed_swap_viability(
        implied_apr=Decimal("0.35"), expected_realized_apr=Decimal("0.10"),
        days_to_maturity=Decimal("0.5"), notional_usd=Decimal("50000"), box_borrow_apr=Decimal("0.05"),
    )
    assert cliff["viable"] is False and "MATURITY_CLIFF_BLOCK" in cliff["reject_reasons"]

    # Risk reduction (reduce_only / HALT / FLATTEN) NEVER blocked even on protocol pause + cliff + stale!
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        ex = IFSA.evaluate_box_financed_swap_viability(
            implied_apr=Decimal("0.02"), expected_realized_apr=Decimal("0.15"),
            days_to_maturity=Decimal("0.5"), notional_usd=Decimal("50000"),
            box_borrow_apr=Decimal("0.12"), box_spread_over_tbill_bp=Decimal("160"),
            protocol_paused=True, smart_contract_alert=True,
            telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
            reduce_only=ro, order_intent=intent,
        )
        assert ex["viable"] is True and ex["allowed"] is True and ex["reduce_only"] is True

    # Causal prefix_sha256 invariance
    obs = IFSA.make_synthetic_implied_funding_series(n_days=30, seed=7)[:40]
    borrows = [Decimal("0.05")] * len(obs)
    cut = 20
    mut_obs = list(obs[: cut + 1]) + [
        IFSA.ImpliedFundingBar(
            event_ts_ms=b.event_ts_ms, arrival_ts_ms=b.arrival_ts_ms, protocol=b.protocol,
            market_id=b.market_id, instrument=b.instrument, implied_apr=0.85,
            realized_funding_1h=-0.0005, days_to_maturity=b.days_to_maturity,
        )
        for b in obs[cut + 1 :]
    ]
    mut_borrows = list(borrows[: cut + 1]) + [Decimal("0.25")] * (len(obs) - cut - 1)
    r_base = IFSA.score_implied_funding_with_box_hurdle_causal(obs, box_borrow_apr_series=borrows)
    r_mut = IFSA.score_implied_funding_with_box_hurdle_causal(mut_obs, box_borrow_apr_series=mut_borrows)
    assert _sha256_json(r_base["rows"][: cut + 1]) == _sha256_json(r_mut["rows"][: cut + 1])


# ===========================================================================
# 5. hlp_liquidation_oi_flow_alpha: O2 cascade-follow + weekend_fade_cascade_veto
# ===========================================================================
def test_hlp_o2_cascade_follow_inverse_c244_and_weekend_fade_veto() -> None:
    with pytest.raises(PermissionError):
        HLP_LIQ.evaluate_o2_cascade_follow_signal(
            coin="ETH", mark_px=Decimal("3000"), prev_mark_px=Decimal("3030"),
            clusters=(), now_ms=NOW_MS, telemetry_ts_ms=NOW_MS - 1_000, live=True,
        )

    # Dense LONG liquidation cluster 1.5% BELOW mark ($2955) while price drops -1.0% ($3030 -> $3000)
    clusters = [
        {"side": "LONG", "center_px": Decimal("2955"), "total_notional_usd": Decimal("1800000")},
        {"side": "SHORT", "center_px": Decimal("3120"), "total_notional_usd": Decimal("400000")},
    ]
    follow = HLP_LIQ.evaluate_o2_cascade_follow_signal(
        coin="ETH",
        mark_px=Decimal("3000"),
        prev_mark_px=Decimal("3030"),
        clusters=clusters,
        now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 2_000,
        oi_usd=Decimal("40000000"),
        bid_depth_1pct_usd=Decimal("500000"),
        ask_depth_1pct_usd=Decimal("500000"),
    )
    # Inverse C244 ("cascades continue"): downward drop into dense LONG cluster -> SHORT (NEVER fades LONG!)
    assert follow["active"] is True
    assert follow["direction"] == -1
    assert follow["side"] == "SHORT"
    assert follow["action"] == "SHORT_INTO_LONG_CLUSTER"
    assert follow["never_fades_cascade"] is True
    assert Decimal(follow["cover_target_px_str"]) == Decimal("2955")
    assert Decimal(follow["expected_net_pct_str"]) > Decimal("0")

    # Export exact `weekend_fade_cascade_veto`: proposing to buy-fade (LONG) into that dense LONG cluster MUST veto!
    veto_long = HLP_LIQ.weekend_fade_cascade_veto(
        coin="ETH",
        proposed_fade_side="LONG",
        mark_px=Decimal("3000"),
        prev_mark_px=Decimal("3030"),
        clusters=clusters,
        now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 2_000,
        oi_usd=Decimal("40000000"),
        bid_depth_1pct_usd=Decimal("500000"),
        ask_depth_1pct_usd=Decimal("500000"),
    )
    assert veto_long["veto"] is True
    assert veto_long["weekend_fade_cascade_veto"] is True
    assert veto_long["reason"] == "C244_RUNNING_INTO_DENSE_LONG_LIQ_CLUSTER"
    assert veto_long["blocking_cluster"] is not None

    # Stale telemetry fails closed; NaN raises ValueError
    stale_veto = HLP_LIQ.weekend_fade_cascade_veto(
        coin="ETH", proposed_fade_side="LONG", mark_px=Decimal("3000"), prev_mark_px=Decimal("3030"),
        clusters=clusters, now_ms=NOW_MS, telemetry_ts_ms=NOW_MS - 600_000, max_age_ms=30_000,
    )
    assert stale_veto["veto"] is True and "STALE_TELEMETRY" in stale_veto["reason"]

    with pytest.raises(ValueError):
        HLP_LIQ.evaluate_o2_cascade_follow_signal(
            coin="ETH", mark_px=Decimal("NaN"), prev_mark_px=Decimal("3030"),
            clusters=clusters, now_ms=NOW_MS, telemetry_ts_ms=NOW_MS - 1_000,
        )

    # Risk reductions (reduce_only / HALT / FLATTEN) are NEVER blocked by O2 veto or O4 self-defence!
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        ex = HLP_LIQ.weekend_fade_cascade_veto(
            coin="ETH", proposed_fade_side="LONG", mark_px=Decimal("3000"), prev_mark_px=Decimal("3030"),
            clusters=clusters, now_ms=NOW_MS, telemetry_ts_ms=NOW_MS - 600_000,
            o4_self_defence_veto=True, reduce_only=ro, order_intent=intent,
        )
        assert ex["veto"] is False and ex["weekend_fade_cascade_veto"] is False

    # Causal prefix_sha256 invariance
    snaps = [
        {
            "coin": "ETH", "mark_px": Decimal("3000"), "prev_mark_px": Decimal("3030"),
            "clusters": clusters, "now_ms": NOW_MS + i * 60_000,
            "telemetry_ts_ms": NOW_MS + i * 60_000 - 1_000,
            "oi_usd": Decimal("40000000"), "bid_depth_1pct_usd": Decimal("500000"),
            "ask_depth_1pct_usd": Decimal("500000"),
        }
        for i in range(8)
    ]
    cut = 3
    mut_snaps = list(snaps[: cut + 1]) + [
        {**s, "mark_px": Decimal("3300"), "prev_mark_px": Decimal("3000"), "o4_self_defence_veto": True}
        for s in snaps[cut + 1 :]
    ]
    c_base = HLP_LIQ.evaluate_o2_cascade_series_causal(snaps)
    c_mut = HLP_LIQ.evaluate_o2_cascade_series_causal(mut_snaps)
    assert _sha256_json(c_base["rows"][: cut + 1]) == _sha256_json(c_mut["rows"][: cut + 1])


# ===========================================================================
# 6. whale_vault_flow_alpha: G2 thermal unlock inflows + M3/M9 hit-rate decay
# ===========================================================================
def test_whale_g2_thermal_camera_and_m3_m9_hit_rate_decay_fusion() -> None:
    with pytest.raises(PermissionError):
        WHALE.score_g2_thermal_unlock_overlay([], decision_ts_ms=NOW_MS, live=True)
    with pytest.raises(PermissionError):
        WHALE.compute_m3_m9_hit_rate_decay_weights([], decision_ts_ms=NOW_MS, live=True)

    # G2 team/VC exchange inflow + imminent 18h unlock shock + DeFi cold-roof confluence
    g2_events = [
        {
            "event_id": "g2_arb_1",
            "coin": "ARB",
            "wallet_role": "VC",
            "inflow_usd": Decimal("2500000"),
            "daily_volume_usd": Decimal("20000000"),  # 12.5% of daily vol >= 5%
            "circulating_mcap_usd": Decimal("500000000"),
            "upcoming_unlock_pct_supply": Decimal("0.045"),
            "hours_to_unlock": Decimal("18"),
            "defi_revenue_drop_pct": Decimal("-0.35"),
            "price_7d_return_pct": Decimal("0.22"),
            "event_ts_ms": NOW_MS - 3_600_000,
        },
        {
            "event_id": "g2_stale_1",
            "coin": "OP",
            "wallet_role": "TEAM",
            "inflow_usd": Decimal("1000000"),
            "daily_volume_usd": Decimal("10000000"),
            "circulating_mcap_usd": Decimal("300000000"),
            "upcoming_unlock_pct_supply": Decimal("0.03"),
            "hours_to_unlock": Decimal("12"),
            "event_ts_ms": NOW_MS - 48 * 3_600_000,  # > 24h stale -> quarantined!
        },
    ]
    g2 = WHALE.score_g2_thermal_unlock_overlay(g2_events, decision_ts_ms=NOW_MS)
    assert "ARB" in g2["coins"] and "OP" not in g2["coins"]
    assert g2["stale_event_ids"] == ["g2_stale_1"]
    arb = g2["coins"]["ARB"]
    assert arb["long_entry_veto"] is True
    assert arb["high_conviction_short"] is True
    assert arb["imminent_unlock_24h"] is True
    assert arb["cold_roof_confluence_c12"] is True
    assert arb["g2_short_bias"] < 0.0

    # Future timestamp fails closed with POINT_IN_TIME_VIOLATION
    with pytest.raises(ValueError, match="POINT_IN_TIME_VIOLATION"):
        WHALE.score_g2_thermal_unlock_overlay(
            [{**g2_events[0], "event_id": "g2_fut", "event_ts_ms": NOW_MS + 1}],
            decision_ts_ms=NOW_MS,
        )
    # NaN fails closed
    with pytest.raises(ValueError):
        WHALE.score_g2_thermal_unlock_overlay(
            [{**g2_events[0], "event_id": "g2_nan", "inflow_usd": Decimal("NaN")}],
            decision_ts_ms=NOW_MS,
        )

    # M3/M9 smart-wallet hit-rate decay weighting: fresh consistent M9 KOL outranks decaying/older wallet;
    # factory/bundler/stale wallets hard-excluded!
    wallets = [
        {
            "wallet": "0xkol_hot", "hit_rate_30d": 0.68, "hit_rate_90d": 0.62,
            "net_30d": 50_000, "net_90d": 120_000, "last_trade_ts_ms": NOW_MS - 3_600_000,
            "is_kol": True, "follow_delay_ok": True,
        },
        {
            "wallet": "0xsmart_decaying", "hit_rate_30d": 0.52, "hit_rate_90d": 0.72,
            "net_30d": 5_000, "net_90d": 90_000, "last_trade_ts_ms": NOW_MS - 5 * 86_400_000,
            "is_kol": False, "follow_delay_ok": True,
        },
        {
            "wallet": "0xfactory_rug", "hit_rate_30d": 0.90, "hit_rate_90d": 0.90,
            "net_30d": 99_000, "net_90d": 200_000, "last_trade_ts_ms": NOW_MS - 1_000,
            "is_factory": True,
        },
        {
            "wallet": "0xstale_wallet", "hit_rate_30d": 0.75, "hit_rate_90d": 0.75,
            "net_30d": 10_000, "net_90d": 50_000, "last_trade_ts_ms": NOW_MS - 10 * 86_400_000,
        },
    ]
    m3m9 = WHALE.compute_m3_m9_hit_rate_decay_weights(wallets, decision_ts_ms=NOW_MS)
    assert m3m9["active_wallet_count"] == 2
    assert "0xfactory_rug" in m3m9["excluded_wallets"] and "0xstale_wallet" in m3m9["excluded_wallets"]
    assert m3m9["weights"]["0xkol_hot"] > m3m9["weights"]["0xsmart_decaying"]
    assert sum(m3m9["weights"].values()) == pytest.approx(1.0, abs=1e-6)

    # Causal overlay + prefix_sha256 invariance + unblockable FLATTEN / reduce_only
    idx = pd.date_range("2026-11-28 20:00:00", periods=10, freq="h")
    base_w = pd.DataFrame({"ARB": [0.04] * 10, "BTC": [0.03] * 10}, index=idx)
    bar_ms = (idx.astype("int64") // 1_000_000).tolist()
    ev_early = [{**g2_events[0], "event_id": "g2_e1", "event_ts_ms": int(bar_ms[2])}]
    ev_with_future = ev_early + [{**g2_events[0], "coin": "BTC", "event_id": "g2_fut_bar7", "event_ts_ms": int(bar_ms[7])}]

    cut = 4
    f_base = WHALE.apply_g2_and_m3_m9_fusion_causal(base_w, g2_events=ev_early)
    f_mut = WHALE.apply_g2_and_m3_m9_fusion_causal(base_w, g2_events=ev_with_future)
    # ARB gets long-vetoed & short-tilted from bar 2 onward
    assert float(f_base["ARB"].iloc[0]) > 0.0
    assert float(f_base["ARB"].iloc[2]) < 0.0
    # Strict causal prefix_sha256 invariance (bar 7 BTC event must NOT touch bars <= 4!)
    assert _sha256_json(f_base.iloc[: cut + 1].to_dict(orient="records")) == _sha256_json(
        f_mut.iloc[: cut + 1].to_dict(orient="records")
    )

    # Risk reductions (FLATTEN / HALT / reduce_only_coins) NEVER blocked
    flat_w = WHALE.apply_g2_and_m3_m9_fusion_causal(base_w, g2_events=ev_early, order_intent="FLATTEN")
    assert (flat_w == 0.0).all().all()


# ===========================================================================
# 7. hip3_weekend_gap_arb: S1 drift + O2 veto + Growth Mode (90% discount)
# ===========================================================================
def test_hip3_s1_drift_o2_veto_and_growth_mode_90pct_breakeven() -> None:
    with pytest.raises(PermissionError):
        HIP3.price_hip3_growth_mode_breakeven(ticker="NVDA", ts_ms=NOW_MS, live=True)

    # Exact Decimal HIP-3 Growth Mode (90% fee discount): 9.0 bp -> 0.9 bp taker (16.2 bp RT savings!)
    pricing = HIP3.price_hip3_growth_mode_breakeven(
        ticker="NVDA",
        ts_ms=NOW_MS,  # Sunday 00:00 UTC -> WEEKEND_CLOSED
        growth_mode=True,
        use_maker=False,
        dislocation_bp=Decimal("100"),
    )
    assert pricing["session_state"] == HIP3.SESSION_WEEKEND_CLOSED
    assert Decimal(pricing["standard_fee_side_bp_str"]) == Decimal("9")
    assert Decimal(pricing["growth_fee_side_bp_str"]) == Decimal("0.9")
    assert Decimal(pricing["fee_savings_rt_bp_str"]) == Decimal("16.2")
    assert Decimal(pricing["growth_breakeven_dislocation_bp_str"]) < Decimal(pricing["standard_breakeven_dislocation_bp_str"])

    # Maker Growth Mode: 3.0 bp -> 0.3 bp (5.4 bp RT savings)
    maker_p = HIP3.price_hip3_growth_mode_breakeven(ticker="NVDA", ts_ms=NOW_MS, growth_mode=True, use_maker=True)
    assert Decimal(maker_p["standard_fee_side_bp_str"]) == Decimal("3")
    assert Decimal(maker_p["growth_fee_side_bp_str"]) == Decimal("0.3")
    assert Decimal(maker_p["fee_savings_rt_bp_str"]) == Decimal("5.4")

    # S1 overnight/weekend drift conditioning: positive prior overnight drift boosts LONG fade, dampens SHORT fade
    pos_drift_hist = [Decimal("25"), Decimal("30"), Decimal("20"), Decimal("28"), Decimal("22"), Decimal("26")]
    s1_long = HIP3.evaluate_s1_overnight_weekend_drift_conditioning(
        ticker="NVDA", ts_ms=NOW_MS, proposed_side=1, prior_overnight_returns_bp=pos_drift_hist,
    )
    s1_short = HIP3.evaluate_s1_overnight_weekend_drift_conditioning(
        ticker="NVDA", ts_ms=NOW_MS, proposed_side=-1, prior_overnight_returns_bp=pos_drift_hist,
    )
    assert s1_long["alignment"] == "S1_DRIFT_ALIGNED_BOOST" and Decimal(s1_long["drift_size_mult_str"]) > Decimal("1")
    assert s1_short["alignment"] == "S1_COUNTER_DRIFT_DAMPEN" and Decimal(s1_short["drift_size_mult_str"]) < Decimal("1")
    assert Decimal(s1_short["z_hurdle_mult_str"]) > Decimal("1")

    # Cross-engine Composition: export `weekend_fade_cascade_veto` from hlp_liquidation_oi_flow_alpha -> feed into HIP-3!
    o2_veto_sig = HLP_LIQ.weekend_fade_cascade_veto(
        coin="MSTR",
        proposed_fade_side="LONG",
        mark_px=Decimal("340"),
        prev_mark_px=Decimal("346"),
        clusters=[{"side": "LONG", "center_px": Decimal("334"), "total_notional_usd": Decimal("900000")}],
        now_ms=NOW_MS,
        telemetry_ts_ms=NOW_MS - 1_000,
        oi_usd=Decimal("20000000"),
        bid_depth_1pct_usd=Decimal("300000"),
        ask_depth_1pct_usd=Decimal("300000"),
    )
    assert o2_veto_sig["weekend_fade_cascade_veto"] is True

    vetoed_gate = HIP3.evaluate_hip3_weekend_fusion_gate(
        ticker="MSTR",
        ts_ms=NOW_MS,
        proposed_side=1,
        dislocation_bp=Decimal("-250"),
        prior_overnight_returns_bp=pos_drift_hist,
        o2_veto_signal=o2_veto_sig,
        growth_mode=True,
        telemetry_ts_ms=NOW_MS - 1_000,
        now_ms=NOW_MS,
    )
    assert vetoed_gate["allowed"] is False
    assert vetoed_gate["o2_cascade_veto"] is True
    assert vetoed_gate["action"] == "VETOED_O2_CASCADE"

    # Without O2 veto and large enough dislocation -> approved with S1 boost & Growth Mode pricing!
    clear_gate = HIP3.evaluate_hip3_weekend_fusion_gate(
        ticker="NVDA",
        ts_ms=NOW_MS,
        proposed_side=1,
        dislocation_bp=Decimal("-220"),
        prior_overnight_returns_bp=pos_drift_hist,
        growth_mode=True,
        telemetry_ts_ms=NOW_MS - 1_000,
        now_ms=NOW_MS,
    )
    assert clear_gate["allowed"] is True
    assert Decimal(clear_gate["effective_weight_mult_str"]) > Decimal("1")

    # Fail-closed on NaN/Inf and stale telemetry
    with pytest.raises(ValueError):
        HIP3.evaluate_hip3_weekend_fusion_gate(
            ticker="NVDA", ts_ms=NOW_MS, proposed_side=1, dislocation_bp=Decimal("NaN"),
        )
    stale_gate = HIP3.evaluate_hip3_weekend_fusion_gate(
        ticker="NVDA", ts_ms=NOW_MS, proposed_side=1, dislocation_bp=Decimal("-220"),
        telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
    )
    assert stale_gate["allowed"] is False and "STALE_TELEMETRY" in stale_gate["reject_reasons"]

    # Risk reductions (reduce_only / HALT / FLATTEN) NEVER blocked even under O2 veto + earnings blackout + stale!
    for intent, ro in (("REDUCE_ONLY", True), ("HALT", False), ("FLATTEN", False)):
        ex = HIP3.evaluate_hip3_weekend_fusion_gate(
            ticker="MSTR", ts_ms=NOW_MS, proposed_side=1, dislocation_bp=Decimal("-5"),
            o2_veto_signal=o2_veto_sig, earnings_blackout=True, macro_event_blackout=True,
            telemetry_ts_ms=NOW_MS - 9_999_999, now_ms=NOW_MS, max_age_ms=60_000,
            reduce_only=ro, order_intent=intent,
        )
        assert ex["allowed"] is True and ex["reduce_only"] is True
        assert Decimal(ex["effective_weight_mult_str"]) == Decimal("1")

    # Causal prefix_sha256 invariance on HIP-3 fusion series
    syn = HIP3.make_synthetic_hip3_market_data(n_weeks=4, bar_hours=4.0, seed=42, tickers=("NVDA",))["NVDA"]
    cut = len(syn) // 2
    mut_bars = list(syn[: cut + 1]) + [
        HIP3.Hip3MarketBar(
            bar_open_ms=b.bar_open_ms, bar_duration_ms=b.bar_duration_ms,
            arrival_ts_ms=b.arrival_ts_ms, ticker=b.ticker,
            perp_mid=b.perp_mid * 1.45, btc_mid=b.btc_mid * 0.70,
            perp_bid=b.perp_mid * 1.44, perp_ask=b.perp_mid * 1.46,
            earnings_blackout=True,
        )
        for b in syn[cut + 1 :]
    ]
    h_base = HIP3.evaluate_hip3_fusion_series_causal(syn, growth_mode=True)
    h_mut = HIP3.evaluate_hip3_fusion_series_causal(mut_bars, growth_mode=True)
    assert _sha256_json(h_base["rows"][: cut + 1]) == _sha256_json(h_mut["rows"][: cut + 1])
