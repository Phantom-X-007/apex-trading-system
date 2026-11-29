"""Comprehensive test suite for Wave 22-A: Detective Funding Loops (H5–H8) and
Flow Calendar & Track A #3 (H9–H13, TWAP-Follow, Coupling #4, Depeg-With-Redemption,
Coupling #6).

Verifies:
  - Pure Lane A invariants (PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE=False, zero apex.live/network)
  - Exact Decimal arithmetic & fail-closed rejection of float/bool/NaN/Inf/stale/future inputs
  - H5–H8 funding & settlement loops, dynamic interval shortening, cap release, borrow caps
  - H9–H13 predictable flow calendar, spot vs futures delisting separation (#140), Deribit
    Friday 08:00 UTC pin & Max-Pain, Kimchi premium & Upbit->Meme Desk M8 feed
  - Track A #3 TWAP-Follow, Coupling #4 weekend-fade veto, Depeg-With-Redemption fail-closed
    insolvent/unverified rejection, and Coupling #6 Distress x Carry overlay
  - Strict ``prefix_sha256`` lookahead invariance proofs & deterministic ``snapshot_sha256``
"""
from __future__ import annotations

import ast
import hmac
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apex import detective_funding_loops as dfl
from apex import flow_calendar_desk as fcd
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
HOUR_MS = 3_600_000
MIN_MS = 60_000
SEC_MS = 1_000

# Fixed deterministic UTC reference timestamps
# 2026-11-27 08:00:00 UTC is a Friday!
FRIDAY_0800_MS = int(datetime(2026, 11, 27, 8, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
THURSDAY_0800_MS = FRIDAY_0800_MS - 24 * HOUR_MS
WEDNESDAY_0000_MS = int(datetime(2026, 11, 25, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

VALID_EVM_CONTRACT = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
ZERO_EVM_CONTRACT = "0x0000000000000000000000000000000000000000"
VALID_SOL_CONTRACT = "Stake11111111111111111111111111111111111112"


# --------------------------------------------------------------------------- helpers
def _build_synthetic_h5_series(
    n_hours: int = 168,
    drift_pre_bp: Decimal = Decimal("14"),
    drift_post_bp: Decimal = Decimal("16"),
    cex_rate: Decimal = Decimal("0.0004"),
    hl_rate: Decimal = Decimal("0.00003"),
    interval_h: int = 8,
):
    """Build deterministic contiguous 1h bars and CEX/HL funding prints starting at 00:00 UTC."""
    t0 = WEDNESDAY_0000_MS
    bars = []
    cex_prints = []
    hl_prints = []
    price = Decimal("100")

    for h in range(n_hours):
        ts = t0 + h * HOUR_MS
        utc_h = (h) % 24
        # Price moves on bar opening at `ts` (closing at `ts + 1h`):
        # When cex_rate > 0:
        #   pre-settlement bar (hour % interval == interval - 1): drops by drift_pre_bp
        #   post-settlement bar (hour % interval == 0): rises by drift_post_bp
        #   off-window bar: oscillates +/- 1 bp neutrally
        if h > 0:
            if (utc_h + 1) % interval_h == 0:
                ret = -(drift_pre_bp / Decimal("10000"))
            elif utc_h % interval_h == 0:
                ret = drift_post_bp / Decimal("10000")
            else:
                ret = Decimal("0.0001") if (h % 2 == 0) else Decimal("-0.0001")
            price = (price * (Decimal("1") + ret)).quantize(Decimal("0.000001"))

        bars.append(dfl.HourlyBar(timestamp_ms=ts, close=price, volume=Decimal("10000")))
        hl_prints.append(
            dfl.FundingPrint(timestamp_ms=ts + HOUR_MS, rate=hl_rate, venue="hyperliquid", interval_h=1)
        )
        if utc_h % interval_h == 0:
            cex_prints.append(
                dfl.FundingPrint(timestamp_ms=ts, rate=cex_rate, venue="binance", interval_h=interval_h)
            )
    return bars, cex_prints, hl_prints


# ===========================================================================
# 1. Pure Lane A Boundaries, Imports & Module Flags
# ===========================================================================
def test_module_flags_strict_paper_shadow_only():
    assert dfl.PAPER_SHADOW_ONLY is True
    assert dfl.LIVE_ORDER_CAPABLE is False
    assert dfl.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert fcd.PAPER_SHADOW_ONLY is True
    assert fcd.LIVE_ORDER_CAPABLE is False
    assert fcd.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


def test_zero_live_or_network_imports_ast():
    forbidden = {"apex.live", "urllib", "requests", "http", "socket", "ccxt", "aiohttp", "websockets"}
    for rel in ("apex/detective_funding_loops.py", "apex/flow_calendar_desk.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert alias.name not in forbidden and root_mod not in forbidden, f"{rel} imports {alias.name}"
                    assert not alias.name.startswith("apex.live"), f"{rel} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                root_mod = mod.split(".")[0]
                assert mod not in forbidden and root_mod not in forbidden, f"{rel} imports from {mod}"
                assert not mod.startswith("apex.live"), f"{rel} imports from {mod}"


def test_registry_trials_imported_from_apex_trials():
    assert dfl.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert isinstance(dfl.REGISTRY_TRIALS, int) and dfl.REGISTRY_TRIALS >= 320


# ===========================================================================
# 2. Exact Decimal & Fail-Closed Input Validation
# ===========================================================================
@pytest.mark.parametrize("bad_val", [0.001, True, False, None, "NaN", "Infinity", "-Infinity", "abc", Decimal("NaN"), Decimal("Inf")])
def test_h5_rejects_float_bool_nan_inf_inputs(bad_val):
    with pytest.raises(ValueError):
        dfl.evaluate_h5_settlement_drift(
            coin="BTC",
            now_ms=FRIDAY_0800_MS - 15 * MIN_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS - 16 * MIN_MS,
            cex_funding_rate=bad_val,  # type: ignore[arg-type]
            hl_hourly_funding_rate=Decimal("0.0000125"),
        )


def test_h5_rejects_stale_and_future_telemetry():
    now = FRIDAY_0800_MS - 15 * MIN_MS
    with pytest.raises(ValueError, match="stale"):
        dfl.evaluate_h5_settlement_drift(
            coin="BTC",
            now_ms=now,
            telemetry_timestamp_ms=now - 4_000_000,
            cex_funding_rate=Decimal("0.0005"),
            hl_hourly_funding_rate=Decimal("0.0000125"),
            max_age_ms=3_600_000,
        )
    with pytest.raises(ValueError, match="future"):
        dfl.evaluate_h5_settlement_drift(
            coin="BTC",
            now_ms=now,
            telemetry_timestamp_ms=now + 1000,
            cex_funding_rate=Decimal("0.0005"),
            hl_hourly_funding_rate=Decimal("0.0000125"),
        )


def test_interval_must_divide_24():
    with pytest.raises(ValueError, match="divide 24"):
        dfl.annualize_funding_rate(Decimal("0.0001"), 5)
    with pytest.raises(ValueError, match="divide 24"):
        dfl.count_settlements_in_window(WEDNESDAY_0000_MS, WEDNESDAY_0000_MS + HOUR_MS, 7)


def test_hourly_bar_rejects_float_negative_and_bad_available_ms():
    with pytest.raises(ValueError):
        dfl.HourlyBar(timestamp_ms=WEDNESDAY_0000_MS, close=100.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        dfl.HourlyBar(timestamp_ms=WEDNESDAY_0000_MS, close=Decimal("-1"))
    with pytest.raises(ValueError):
        dfl.HourlyBar(timestamp_ms=WEDNESDAY_0000_MS, close=Decimal("100"), available_ms=WEDNESDAY_0000_MS - 1)


def test_flow_calendar_rejects_float_nan_and_stale():
    with pytest.raises(ValueError):
        fcd.evaluate_h13_korea_premium_and_upbit(
            coin="BTC",
            now_ms=FRIDAY_0800_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS,
            upbit_price_krw=135000000.0,  # type: ignore[arg-type]
            fx_krw_per_usd=Decimal("1350"),
            global_price_usd=Decimal("98000"),
        )
    with pytest.raises(ValueError, match="stale"):
        fcd.evaluate_h13_korea_premium_and_upbit(
            coin="BTC",
            now_ms=FRIDAY_0800_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS - 200_000,
            upbit_price_krw=Decimal("135000000"),
            fx_krw_per_usd=Decimal("1350"),
            global_price_usd=Decimal("98000"),
            max_age_ms=120_000,
        )
    with pytest.raises(ValueError, match="finite"):
        fcd.evaluate_depeg_redemption(
            asset="USDC",
            asset_kind="STABLECOIN",
            now_ms=FRIDAY_0800_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS,
            market_price=Decimal("NaN"),
            redemption_rail_verified=True,
            redemption_contract_address=VALID_EVM_CONTRACT,
        )


def test_out_of_range_decimal_exponent_rejected():
    with pytest.raises(ValueError, match="bounds"):
        dfl._decimal(Decimal("1e30"), "huge")
    with pytest.raises(ValueError, match="bounds"):
        fcd._decimal(Decimal("1e-40"), "tiny")


# ===========================================================================
# 3. H5 — Settlement-Hour Drift
# ===========================================================================
def test_h5_pre_settlement_positive_funding_shorts_into_window():
    # 07:30 UTC on 8h clock -> PRE_SETTLEMENT ahead of 08:00 UTC
    now = FRIDAY_0800_MS - 30 * MIN_MS
    res = dfl.evaluate_h5_settlement_drift(
        coin="BTC",
        now_ms=now,
        telemetry_timestamp_ms=now - 5_000,
        cex_funding_rate=Decimal("0.0012"),
        hl_hourly_funding_rate=Decimal("0.00002"),
        cex_venue="binance",
        cex_interval_h=8,
    )
    assert res.window_phase == "PRE_SETTLEMENT"
    assert res.settlement_ms == FRIDAY_0800_MS
    assert res.direction == -1
    assert res.maker_rt_fee_bp == Decimal("3.0000")
    assert res.taker_rt_fee_bp == Decimal("9.0000")
    assert res.expected_net_maker_bp == res.expected_gross_drift_bp - Decimal("3.0000")
    assert res.expected_net_taker_bp == res.expected_gross_drift_bp - Decimal("9.0000")
    assert res.tradeable_maker is True
    assert len(res.snapshot_sha256) == 64


def test_h5_post_settlement_positive_funding_longs_out_of_window():
    now = FRIDAY_0800_MS + 10 * MIN_MS
    res = dfl.evaluate_h5_settlement_drift(
        coin="ETH",
        now_ms=now,
        telemetry_timestamp_ms=now,
        cex_funding_rate=Decimal("0.0020"),
        hl_hourly_funding_rate=Decimal("0.00005"),
    )
    assert res.window_phase == "POST_SETTLEMENT"
    assert res.settlement_ms == FRIDAY_0800_MS
    assert res.direction == 1
    assert res.tradeable_maker is True
    assert res.tradeable_taker is True


def test_h5_negative_funding_reverses_pre_and_post_directions():
    pre = dfl.evaluate_h5_settlement_drift(
        coin="SOL",
        now_ms=FRIDAY_0800_MS - 20 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 20 * MIN_MS,
        cex_funding_rate=Decimal("-0.0015"),
        hl_hourly_funding_rate=Decimal("-0.00005"),
    )
    post = dfl.evaluate_h5_settlement_drift(
        coin="SOL",
        now_ms=FRIDAY_0800_MS + 20 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 20 * MIN_MS,
        cex_funding_rate=Decimal("-0.0015"),
        hl_hourly_funding_rate=Decimal("-0.00005"),
    )
    assert pre.direction == 1
    assert post.direction == -1


def test_h5_off_window_and_below_threshold_stay_flat():
    off = dfl.evaluate_h5_settlement_drift(
        coin="BTC",
        now_ms=FRIDAY_0800_MS + 3 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 3 * HOUR_MS,
        cex_funding_rate=Decimal("0.0020"),
        hl_hourly_funding_rate=Decimal("0.00002"),
        cex_interval_h=8,
    )
    assert off.window_phase == "OFF_WINDOW"
    assert off.direction == 0
    assert off.tradeable_maker is False

    low = dfl.evaluate_h5_settlement_drift(
        coin="BTC",
        now_ms=FRIDAY_0800_MS + 10 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 10 * MIN_MS,
        cex_funding_rate=Decimal("0.00005"),
        hl_hourly_funding_rate=Decimal("0.0000125"),
    )
    assert low.window_phase == "POST_SETTLEMENT"
    assert low.direction == 0
    assert low.reason == "FUNDING_BELOW_SIGNAL_THRESHOLD"


def test_h5_4h_settlement_clock():
    # 03:30 UTC is PRE_SETTLEMENT for 4h clock (04:00 UTC)
    t_0400 = WEDNESDAY_0000_MS + 4 * HOUR_MS
    res = dfl.evaluate_h5_settlement_drift(
        coin="WIF",
        now_ms=t_0400 - 30 * MIN_MS,
        telemetry_timestamp_ms=t_0400 - 30 * MIN_MS,
        cex_funding_rate=Decimal("0.0010"),
        hl_hourly_funding_rate=Decimal("0.0001"),
        cex_interval_h=4,
    )
    assert res.window_phase == "PRE_SETTLEMENT"
    assert res.settlement_ms == t_0400
    assert res.direction == -1


def test_h5_backtest_exact_gross_maker_taker_and_control():
    bars, cex, hl = _build_synthetic_h5_series(
        n_hours=240,
        drift_pre_bp=Decimal("15"),
        drift_post_bp=Decimal("18"),
        cex_rate=Decimal("0.0005"),
        hl_rate=Decimal("0.00002"),
        interval_h=8,
    )
    summary, trades = dfl.backtest_h5_settlement_drift(
        {"BTC": bars},
        {"BTC": cex},
        {"BTC": hl},
        control_draws=50,
        seed=42,
    )
    assert summary.n_trades == len(trades)
    assert summary.n_pre_trades > 0 and summary.n_post_trades > 0
    assert summary.mean_gross_bp > Decimal("14")
    # Maker RT = 3 bp, Taker RT = 9 bp
    assert summary.mean_maker_net_bp == summary.mean_gross_bp - Decimal("3.0000")
    assert summary.mean_taker_net_bp == summary.mean_gross_bp - Decimal("9.0000")
    assert summary.mean_maker_2x_bp == summary.mean_gross_bp - Decimal("6.0000")
    assert summary.beats_control_2sd_maker is True
    assert summary.z_vs_control_maker > Decimal("2")
    assert summary.registry_trials_used == REGISTRY_TRIALS

    # Deterministic repeat
    summary2, _ = dfl.backtest_h5_settlement_drift(
        {"BTC": bars}, {"BTC": cex}, {"BTC": hl}, control_draws=50, seed=42
    )
    assert summary.snapshot_sha256 == summary2.snapshot_sha256
    assert summary.prefix_sha256_full == summary2.prefix_sha256_full


def test_h5_backtest_does_not_bridge_bar_gaps():
    bars, cex, hl = _build_synthetic_h5_series(n_hours=48)
    # Remove bar at index 8 (08:00 UTC) so 08:00 and 09:00 cannot form contiguous pairs across the hole
    bars_gapped = [b for i, b in enumerate(bars) if i != 8]
    _, trades = dfl.backtest_h5_settlement_drift({"BTC": bars_gapped}, {"BTC": cex}, {"BTC": hl}, control_draws=10)
    missing_ts = WEDNESDAY_0000_MS + 8 * HOUR_MS
    assert all(t.entry_ms != missing_ts and t.entry_ms != missing_ts + HOUR_MS for t in trades)


def test_h5_backtest_non_monotonic_bars_rejected():
    b0 = dfl.HourlyBar(timestamp_ms=WEDNESDAY_0000_MS, close=Decimal("100"))
    b1 = dfl.HourlyBar(timestamp_ms=WEDNESDAY_0000_MS, close=Decimal("101"))
    with pytest.raises(ValueError, match="strictly increasing"):
        dfl.backtest_h5_settlement_drift({"BTC": [b0, b1]}, {}, {}, control_draws=5)


def test_h5_prefix_sha256_lookahead_invariance_proof():
    bars, cex, hl = _build_synthetic_h5_series(n_hours=120)
    cutoff_ms = WEDNESDAY_0000_MS + 64 * HOUR_MS

    h_before = dfl.h5_decision_prefix_sha256({"BTC": bars}, {"BTC": cex}, {"BTC": hl}, cutoff_ms=cutoff_ms)

    # Wildly mutate all bars and funding prints strictly AFTER cutoff_ms
    bars_mut = [
        dfl.HourlyBar(
            timestamp_ms=b.timestamp_ms,
            close=b.close * Decimal("3.5") if b.timestamp_ms > cutoff_ms else b.close,
            volume=b.volume,
        )
        for b in bars
    ]
    cex_mut = [
        dfl.FundingPrint(
            timestamp_ms=f.timestamp_ms,
            rate=-f.rate * Decimal("10") if f.timestamp_ms > cutoff_ms else f.rate,
            venue=f.venue,
            interval_h=f.interval_h,
        )
        for f in cex
    ]
    hl_mut = [
        dfl.FundingPrint(
            timestamp_ms=f.timestamp_ms,
            rate=Decimal("0.0049") if f.timestamp_ms > cutoff_ms else f.rate,
            venue=f.venue,
            interval_h=f.interval_h,
        )
        for f in hl
    ]
    h_after = dfl.h5_decision_prefix_sha256({"BTC": bars_mut}, {"BTC": cex_mut}, {"BTC": hl_mut}, cutoff_ms=cutoff_ms)
    assert hmac.compare_digest(h_before, h_after)


def test_h5_real_but_untradeable_verdict_classification():
    # Drift of +1.8 bp beats random control (+0 bp) cleanly gross, but loses after 3.0 bp maker RT!
    bars, cex, hl = _build_synthetic_h5_series(
        n_hours=240,
        drift_pre_bp=Decimal("2.0"),
        drift_post_bp=Decimal("2.0"),
        cex_rate=Decimal("0.0005"),
        hl_rate=Decimal("0"),
    )
    summary, _ = dfl.backtest_h5_settlement_drift({"BTC": bars}, {"BTC": cex}, {"BTC": hl}, control_draws=50, seed=7)
    assert summary.mean_gross_bp > Decimal("0")
    assert summary.mean_maker_net_bp < Decimal("0")
    assert summary.verdict == "REAL_BUT_UNTRADEABLE"


# ===========================================================================
# 4. H6 — Schedule-Mismatch Carry
# ===========================================================================
def test_count_settlements_half_open_boundaries():
    t0 = WEDNESDAY_0000_MS
    # Half-open (00:00, 01:00] -> includes 01:00 only -> 1
    assert dfl.count_settlements_in_window(t0, t0 + HOUR_MS, 1) == 1
    # (07:45, 08:15] -> includes 08:00 only -> 1 on 1h clock and 1 on 8h clock
    assert dfl.count_settlements_in_window(FRIDAY_0800_MS - 15 * MIN_MS, FRIDAY_0800_MS + 15 * MIN_MS, 1) == 1
    assert dfl.count_settlements_in_window(FRIDAY_0800_MS - 15 * MIN_MS, FRIDAY_0800_MS + 15 * MIN_MS, 8) == 1
    # (08:00, 08:30] -> excludes 08:00, next is 09:00 -> 0!
    assert dfl.count_settlements_in_window(FRIDAY_0800_MS, FRIDAY_0800_MS + 30 * MIN_MS, 1) == 0
    # (06:30, 08:30] -> includes 07:00 and 08:00 -> 2
    assert dfl.count_settlements_in_window(FRIDAY_0800_MS - 90 * MIN_MS, FRIDAY_0800_MS + 30 * MIN_MS, 1) == 2


def test_h6_binance_8h_vs_hl_1h_positive_capture():
    res = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="WIF",
        now_ms=FRIDAY_0800_MS - 20 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 20 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=FRIDAY_0800_MS,
        entry_lead_minutes=15,
        exit_lag_minutes=15,
        rate_a=Decimal("0.0030"),      # 30 bp single Binance settlement
        rate_b=Decimal("0.0002"),      # 2 bp single HL hourly settlement at 08:00
        base_interval_a_h=8,
        active_interval_a_h=8,
        interval_b_h=1,
    )
    assert res.leg_b_settlements_in_window == 1
    assert res.direction_leg_a == -1   # Short Binance A, Long HL B
    assert res.gross_carry_bp == Decimal("28.0000")
    # Maker 4-leg: 2 * (2.0 + 1.5) = 7.0 bp; Taker 4-leg: 2 * (5.0 + 4.5) = 19.0 bp; basis haircut = 2.0 bp
    assert res.maker_4leg_fee_bp == Decimal("7.0000")
    assert res.taker_4leg_fee_bp == Decimal("19.0000")
    assert res.net_maker_bp == Decimal("19.0000")
    assert res.net_taker_bp == Decimal("7.0000")
    assert res.action == "ENTER_SCHEDULE_CARRY"
    assert res.interval_shortened is False


def test_h6_dynamic_interval_shortening_8h_to_1h_and_4h():
    t_0900 = FRIDAY_0800_MS + HOUR_MS
    res_1h = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="INJ",
        now_ms=t_0900 - 15 * MIN_MS,
        telemetry_timestamp_ms=t_0900 - 15 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=t_0900,
        entry_lead_minutes=10,
        exit_lag_minutes=10,
        rate_a=Decimal("-0.0040"),     # Extreme negative funding -> Long A / Short B
        rate_b=Decimal("-0.0005"),
        base_interval_a_h=8,
        active_interval_a_h=1,         # Shortened 8h -> 1h!
        interval_b_h=1,
    )
    assert res_1h.interval_shortened is True
    assert res_1h.shortening_transition == "8h->1h"
    assert res_1h.direction_leg_a == 1
    assert res_1h.annualized_rate_a == Decimal("-35.0400")  # -0.004 * 24 * 365
    assert res_1h.gross_carry_bp == Decimal("35.0000")
    assert res_1h.action == "ENTER_SCHEDULE_CARRY"


def test_h6_off_clock_and_same_venue_and_low_edge_rejected():
    # Off-clock: 09:00 is not an 8h settlement
    off = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="BTC",
        now_ms=FRIDAY_0800_MS + 30 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 30 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=FRIDAY_0800_MS + HOUR_MS,
        entry_lead_minutes=15,
        exit_lag_minutes=15,
        rate_a=Decimal("0.0030"),
        rate_b=Decimal("0.0001"),
        base_interval_a_h=8,
        active_interval_a_h=8,
    )
    assert off.action == "SKIP"
    assert "SETTLEMENT_TIMESTAMP_OFF_ACTIVE_CLOCK" in off.reject_reasons

    # Same venue raises ValueError
    with pytest.raises(ValueError, match="distinct"):
        dfl.evaluate_h6_schedule_mismatch_carry(
            coin="BTC",
            now_ms=FRIDAY_0800_MS - 15 * MIN_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS - 15 * MIN_MS,
            leg_a_venue="binance",
            leg_b_venue="binance",
            leg_a_settlement_ms=FRIDAY_0800_MS,
            entry_lead_minutes=10,
            exit_lag_minutes=10,
            rate_a=Decimal("0.0030"),
            rate_b=Decimal("0.0001"),
        )

    # Low net capture rejected
    low = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 15 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 15 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=FRIDAY_0800_MS,
        entry_lead_minutes=10,
        exit_lag_minutes=10,
        rate_a=Decimal("0.0004"),
        rate_b=Decimal("0.0001"),
    )
    assert low.action == "SKIP"
    assert "NET_CAPTURE_BELOW_MIN_THRESHOLD" in low.reject_reasons


# ===========================================================================
# 5. H7 — Funding-Cap Dislocation Convergence
# ===========================================================================
def test_h7_pinned_and_accelerating_waits_for_cap_release():
    res = dfl.evaluate_h7_funding_cap_dislocation(
        coin="MOVE",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0050"),       # Pinned at HL 0.50%/h cap
        prev_funding_rate_hourly=Decimal("0.0050"),
        perp_spot_premium=Decimal("0.0140"),         # Accelerating premium (140 bp > 100 bp)
        prev_perp_spot_premium=Decimal("0.0100"),
    )
    assert res.regime == "CAP_BREACHED_PINNED"
    assert res.action == "WAIT_FOR_CAP_RELEASE"
    assert res.direction == 0
    assert res.cap_utilization == Decimal("1.0000")
    assert res.premium_excess_over_cap == Decimal("0.009000")


def test_h7_cap_release_triggers_short_and_long_convergence():
    # Positive premium release -> short perp (-1)
    short_rel = dfl.evaluate_h7_funding_cap_dislocation(
        coin="WIF",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0038"),
        prev_funding_rate_hourly=Decimal("0.0050"),
        perp_spot_premium=Decimal("0.0090"),         # 90 bp residual premium, down from 130 bp
        prev_perp_spot_premium=Decimal("0.0130"),
        venue="hyperliquid",
    )
    assert short_rel.regime == "CAP_RELEASE_CONVERGENCE"
    assert short_rel.action == "ENTER_CONVERGENCE"
    assert short_rel.direction == -1
    assert short_rel.expected_convergence_gross_bp == Decimal("54.0000")  # 90 * 0.60
    assert short_rel.expected_residual_funding_bp > Decimal("0")          # Short receives positive funding!
    assert short_rel.expected_net_maker_bp > Decimal("0")
    assert short_rel.expected_net_taker_bp > Decimal("0")

    # Negative MOVE-style cap (-0.50%/h) release -> long perp (+1)
    long_rel = dfl.evaluate_h7_funding_cap_dislocation(
        coin="MOVE",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("-0.0040"),
        prev_funding_rate_hourly=Decimal("-0.0050"),
        perp_spot_premium=Decimal("-0.0110"),
        prev_perp_spot_premium=Decimal("-0.0160"),
        venue="hyperliquid",
    )
    assert long_rel.regime == "CAP_RELEASE_CONVERGENCE"
    assert long_rel.action == "ENTER_CONVERGENCE"
    assert long_rel.direction == 1
    assert long_rel.expected_residual_funding_bp > Decimal("0")           # Long receives negative funding!


def test_h7_near_cap_and_normal_regimes():
    near = dfl.evaluate_h7_funding_cap_dislocation(
        coin="INJ",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0008"),
        prev_funding_rate_hourly=Decimal("0.0006"),
        perp_spot_premium=Decimal("0.0012"),
        prev_perp_spot_premium=Decimal("0.0009"),
    )
    assert near.regime == "NEAR_CAP_EXTREME"
    assert near.action == "MONITOR_NEAR_CAP"
    assert near.direction == 0

    normal = dfl.evaluate_h7_funding_cap_dislocation(
        coin="BTC",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0000125"),
        prev_funding_rate_hourly=Decimal("0.0000125"),
        perp_spot_premium=Decimal("0.0001"),
        prev_perp_spot_premium=Decimal("0.0001"),
    )
    assert normal.regime == "NORMAL"
    assert normal.action == "NO_SIGNAL"


def test_h7_backtest_and_prefix_sha256_lookahead_invariance():
    t0 = WEDNESDAY_0000_MS
    bars = []
    funds = []
    px = Decimal("100")
    for h in range(60):
        ts = t0 + h * HOUR_MS
        # Create extreme positive funding peak at h=20 (0.0020) followed by release at h=21 (0.0012)
        # and convergence price drop over h=21..27
        if h == 20:
            rate = Decimal("0.0020")
        elif h == 21:
            rate = Decimal("0.0012")
        elif 22 <= h <= 26:
            rate = Decimal("0.0004")
            px = px * Decimal("0.996")  # -40 bp/h convergence drop (favorable for short!)
        else:
            rate = Decimal("0.0000125")
        bars.append(dfl.HourlyBar(timestamp_ms=ts, close=px.quantize(Decimal("0.0001"))))
        funds.append(dfl.FundingPrint(timestamp_ms=ts + HOUR_MS, rate=rate, venue="hyperliquid", interval_h=1))

    res = dfl.backtest_h7_extreme_convergence(
        {"WIF": bars}, {"WIF": funds}, peak_rate_threshold=Decimal("0.0005"), hold_hours=6, control_draws=20, seed=99
    )
    assert res["n_events"] == 1
    assert res["mean_gross_bp"] > Decimal("100")
    assert res["mean_maker_net_bp"] > Decimal("95")

    # Lookahead invariance proof at cutoff = t0 + 30h
    cutoff = t0 + 30 * HOUR_MS
    p1 = dfl.h7_signal_prefix_sha256({"WIF": bars}, {"WIF": funds}, cutoff_ms=cutoff)
    funds_mut = [
        dfl.FundingPrint(
            timestamp_ms=f.timestamp_ms,
            rate=Decimal("-0.0049") if f.timestamp_ms > cutoff else f.rate,
            venue="hyperliquid",
            interval_h=1,
        )
        for f in funds
    ]
    p2 = dfl.h7_signal_prefix_sha256({"WIF": bars}, {"WIF": funds_mut}, cutoff_ms=cutoff)
    assert hmac.compare_digest(p1, p2)


# ===========================================================================
# 6. H8 — New Listing / Hyperp First-Hours Extreme Carry
# ===========================================================================
def test_h8_valid_first_24h_positive_funding_hedged_carry():
    listed = FRIDAY_0800_MS - 12 * HOUR_MS
    res = dfl.evaluate_h8_new_listing_carry(
        coin="NEWCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=listed,
        hl_funding_rate_hourly=Decimal("0.0020"),   # 20 bp/h
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("150000"),
        desired_notional_usd=Decimal("25000"),      # Capped at 10% of min(200k, 150k) = $15,000!
        expected_hold_hours=Decimal("12"),
    )
    assert res.action == "ENTER_HEDGED_CARRY"
    assert res.direction_hl == -1
    assert res.approved_notional_usd == Decimal("15000.0000")
    assert res.hours_since_listing == Decimal("12.0000")
    assert res.remaining_window_hours == Decimal("60.0000")
    assert res.expected_net_taker_bp > Decimal("25")


def test_h8_borrow_cap_and_availability_guards():
    listed = FRIDAY_0800_MS - 6 * HOUR_MS
    # Negative HL funding -> long HL perp, short spot hedge (needs borrow!)
    ok = dfl.evaluate_h8_new_listing_carry(
        coin="NEWCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=listed,
        hl_funding_rate_hourly=Decimal("-0.0025"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance_spot",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("10000"),
        borrow_rate_apr=Decimal("0.25"),
        borrow_available_usd=Decimal("50000"),
    )
    assert ok.action == "ENTER_HEDGED_CARRY"
    assert ok.direction_hl == 1

    # Borrow rate > 80% cap -> REJECT
    high_borrow = dfl.evaluate_h8_new_listing_carry(
        coin="NEWCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=listed,
        hl_funding_rate_hourly=Decimal("-0.0025"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance_spot",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("10000"),
        borrow_rate_apr=Decimal("1.20"),
        borrow_available_usd=Decimal("50000"),
    )
    assert high_borrow.action == "REJECT"
    assert "BORROW_RATE_CAP_EXCEEDED" in high_borrow.reject_reasons

    # Insufficient borrow availability -> REJECT
    no_borrow = dfl.evaluate_h8_new_listing_carry(
        coin="NEWCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=listed,
        hl_funding_rate_hourly=Decimal("-0.0025"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance_spot",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("10000"),
        borrow_rate_apr=Decimal("0.20"),
        borrow_available_usd=Decimal("2000"),
    )
    assert no_borrow.action == "REJECT"
    assert "INSUFFICIENT_BORROW_AVAILABILITY" in no_borrow.reject_reasons


def test_h8_expired_window_thin_depth_and_hyperp_caps():
    expired = dfl.evaluate_h8_new_listing_carry(
        coin="OLDCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 80 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0.0030"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert expired.action == "REJECT"
    assert "LISTING_WINDOW_EXPIRED" in expired.reject_reasons

    hyperp = dfl.evaluate_h8_new_listing_carry(
        coin="PRETOKEN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 4 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0.0030"),
        hl_orderbook_depth_usd=Decimal("500000"),
        hedge_venue="bybit",
        hedge_orderbook_depth_usd=Decimal("500000"),
        desired_notional_usd=Decimal("40000"),
        is_hyperp_premarket=True,
    )
    assert hyperp.action == "ENTER_HEDGED_CARRY"
    assert hyperp.approved_notional_usd == Decimal("10000.0000")  # Hyperp hard $10k cap!
    assert hyperp.hyperp_haircut_bp == Decimal("20.0000")

    unhedged_hyperp = dfl.evaluate_h8_new_listing_carry(
        coin="PRETOKEN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 4 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0.0030"),
        hl_orderbook_depth_usd=Decimal("500000"),
        hedge_venue="bybit",
        hedge_orderbook_depth_usd=Decimal("500000"),
        desired_notional_usd=Decimal("5000"),
        hedge_venue_available=False,
        is_hyperp_premarket=True,
    )
    assert unhedged_hyperp.action == "REJECT"
    assert "NO_EXECUTABLE_HEDGE_VENUE" in unhedged_hyperp.reject_reasons


# ===========================================================================
# 7. H9 — Airdrop / TGE / Points-End Dump Short
# ===========================================================================
def test_h9_valid_tge_short_with_hard_stop_and_depth_cap():
    ev = fcd.H9CalendarEvent(
        event_id="TGE-001",
        coin="AIRDROPX",
        event_type="TGE_CLAIM",
        announced_at_ms=THURSDAY_0800_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 12 * HOUR_MS,
        entry_price=Decimal("2.50"),
        unlock_supply_pct_float=Decimal("0.18"),
        unlock_notional_usd=Decimal("8000000"),
        adv_24h_usd=Decimal("10000000"),
        orderbook_depth_usd=Decimal("120000"),
        hl_funding_rate_hourly=Decimal("0.00005"),
    )
    res = fcd.evaluate_h9_tge_airdrop_short(
        ev, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("20000"), hard_stop_pct=Decimal("0.08")
    )
    assert res.visible is True
    assert res.action == "SHORT_PRE_TGE"
    assert res.direction == -1
    assert res.approved_notional_usd == Decimal("12000.0000")  # 10% of 120k depth
    assert res.hard_stop_price == Decimal("2.700000")          # 2.50 * 1.08
    assert res.expected_net_taker_bp > Decimal("0")


def test_h9_point_in_time_invisibility_and_calendar_scan():
    ev_vis = fcd.H9CalendarEvent(
        event_id="PTS-1",
        coin="POINTSA",
        event_type="POINTS_END",
        announced_at_ms=THURSDAY_0800_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 10 * HOUR_MS,
        entry_price=Decimal("1.00"),
        unlock_supply_pct_float=Decimal("0.15"),
        unlock_notional_usd=Decimal("4000000"),
        adv_24h_usd=Decimal("5000000"),
        orderbook_depth_usd=Decimal("100000"),
    )
    ev_future = fcd.H9CalendarEvent(
        event_id="TGE-FUT",
        coin="SECRET",
        event_type="AIRDROP_UNLOCK",
        announced_at_ms=FRIDAY_0800_MS + HOUR_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 20 * HOUR_MS,
        entry_price=Decimal("1.00"),
        unlock_supply_pct_float=Decimal("0.30"),
        unlock_notional_usd=Decimal("9000000"),
        adv_24h_usd=Decimal("5000000"),
        orderbook_depth_usd=Decimal("100000"),
    )
    fut_dec = fcd.evaluate_h9_tge_airdrop_short(ev_future, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"))
    assert fut_dec.visible is False
    assert fut_dec.action == "INVISIBLE_FUTURE_EVENT"
    assert fut_dec.direction == 0

    scanned = fcd.scan_h9_calendar([ev_vis, ev_future], now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"))
    assert [d.event_id for d in scanned] == ["PTS-1"]


def test_h9_wait_post_tge_funding_squeeze_and_hard_stop_validation():
    ev_early = fcd.H9CalendarEvent(
        event_id="EARLY",
        coin="NEWY",
        event_type="TGE_CLAIM",
        announced_at_ms=WEDNESDAY_0000_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 96 * HOUR_MS,
        entry_price=Decimal("5"),
        unlock_supply_pct_float=Decimal("0.20"),
        unlock_notional_usd=Decimal("5000000"),
        adv_24h_usd=Decimal("5000000"),
        orderbook_depth_usd=Decimal("100000"),
    )
    wait_res = fcd.evaluate_h9_tge_airdrop_short(ev_early, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"))
    assert wait_res.action == "WAIT"

    ev_squeeze = fcd.H9CalendarEvent(
        event_id="SQZ",
        coin="CROWDED",
        event_type="TGE_CLAIM",
        announced_at_ms=THURSDAY_0800_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        entry_price=Decimal("5"),
        unlock_supply_pct_float=Decimal("0.20"),
        unlock_notional_usd=Decimal("5000000"),
        adv_24h_usd=Decimal("5000000"),
        orderbook_depth_usd=Decimal("100000"),
        hl_funding_rate_hourly=Decimal("-0.0010"),  # Shorts pay 10 bp/h * 24h = 240 bp > 150 bp cap!
    )
    sqz_res = fcd.evaluate_h9_tge_airdrop_short(ev_squeeze, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"))
    assert sqz_res.action == "REJECT"
    assert "SHORT_FUNDING_SQUEEZE_DRAG_EXCEEDED" in sqz_res.reject_reasons

    with pytest.raises(ValueError):
        fcd.evaluate_h9_tge_airdrop_short(
            ev_early, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"), hard_stop_pct=Decimal("0.40")
        )


# ===========================================================================
# 8. H10 — CEX Spot Delisting vs HL Perp (Distinct from Failed #140)
# ===========================================================================
def test_h10_cex_spot_delisting_with_open_hl_perp_actionable():
    res = fcd.evaluate_h10_spot_delisting_vs_hl(
        coin="ALTX",
        now_ms=FRIDAY_0800_MS,
        cex_venue="binance",
        delisting_kind="CEX_SPOT",
        announced_at_ms=FRIDAY_0800_MS - HOUR_MS,
        spot_delist_effective_ms=FRIDAY_0800_MS + 72 * HOUR_MS,
        hl_perp_open=True,
        hl_delist_announced=False,
        entry_price=Decimal("0.50"),
        affected_cex_spot_vol_usd=Decimal("4000000"),
        total_global_spot_vol_usd=Decimal("10000000"),
        hl_oi_usd=Decimal("2000000"),
        hl_depth_usd=Decimal("100000"),
        desired_notional_usd=Decimal("8000"),
    )
    assert res.action == "SHORT_HL_PERP"
    assert res.direction == -1
    assert res.affected_spot_volume_share == Decimal("0.4000")
    assert res.hard_stop_price == Decimal("0.550000")
    assert res.expected_net_taker_bp > Decimal("0")


def test_h10_rejects_futures_delisting_and_closed_hl_perp():
    fut = fcd.evaluate_h10_spot_delisting_vs_hl(
        coin="ALTX",
        now_ms=FRIDAY_0800_MS,
        cex_venue="binance",
        delisting_kind="CEX_FUTURES",
        announced_at_ms=FRIDAY_0800_MS - HOUR_MS,
        spot_delist_effective_ms=FRIDAY_0800_MS + 72 * HOUR_MS,
        hl_perp_open=True,
        hl_delist_announced=False,
        entry_price=Decimal("0.50"),
        affected_cex_spot_vol_usd=Decimal("4000000"),
        total_global_spot_vol_usd=Decimal("10000000"),
        hl_oi_usd=Decimal("2000000"),
        hl_depth_usd=Decimal("100000"),
        desired_notional_usd=Decimal("8000"),
    )
    assert fut.action == "REJECT"
    assert "NOT_CEX_SPOT_DELISTING_REF_HL_EDGE_140" in fut.reject_reasons

    closed_hl = fcd.evaluate_h10_spot_delisting_vs_hl(
        coin="ALTX",
        now_ms=FRIDAY_0800_MS,
        cex_venue="binance",
        delisting_kind="CEX_SPOT",
        announced_at_ms=FRIDAY_0800_MS - HOUR_MS,
        spot_delist_effective_ms=FRIDAY_0800_MS + 72 * HOUR_MS,
        hl_perp_open=False,
        hl_delist_announced=False,
        entry_price=Decimal("0.50"),
        affected_cex_spot_vol_usd=Decimal("4000000"),
        total_global_spot_vol_usd=Decimal("10000000"),
        hl_oi_usd=Decimal("2000000"),
        hl_depth_usd=Decimal("100000"),
        desired_notional_usd=Decimal("8000"),
    )
    assert closed_hl.action == "REJECT"
    assert "HL_PERP_NOT_OPEN" in closed_hl.reject_reasons


def test_h10_rejects_small_spot_share_and_invalid_volume_ratio():
    small = fcd.evaluate_h10_spot_delisting_vs_hl(
        coin="ALTX",
        now_ms=FRIDAY_0800_MS,
        cex_venue="okx",
        delisting_kind="CEX_SPOT",
        announced_at_ms=FRIDAY_0800_MS - HOUR_MS,
        spot_delist_effective_ms=FRIDAY_0800_MS + 48 * HOUR_MS,
        hl_perp_open=True,
        hl_delist_announced=False,
        entry_price=Decimal("1"),
        affected_cex_spot_vol_usd=Decimal("500000"),
        total_global_spot_vol_usd=Decimal("10000000"),
        hl_oi_usd=Decimal("2000000"),
        hl_depth_usd=Decimal("100000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert small.action == "REJECT"
    assert "AFFECTED_SPOT_SHARE_TOO_SMALL" in small.reject_reasons

    with pytest.raises(ValueError, match="exceed"):
        fcd.evaluate_h10_spot_delisting_vs_hl(
            coin="ALTX",
            now_ms=FRIDAY_0800_MS,
            cex_venue="binance",
            delisting_kind="CEX_SPOT",
            announced_at_ms=FRIDAY_0800_MS - HOUR_MS,
            spot_delist_effective_ms=FRIDAY_0800_MS + 48 * HOUR_MS,
            hl_perp_open=True,
            hl_delist_announced=False,
            entry_price=Decimal("1"),
            affected_cex_spot_vol_usd=Decimal("12000000"),
            total_global_spot_vol_usd=Decimal("10000000"),
            hl_oi_usd=Decimal("2000000"),
            hl_depth_usd=Decimal("100000"),
            desired_notional_usd=Decimal("5000"),
        )


# ===========================================================================
# 9. H11 — Index / ETF Rebalance Flow
# ===========================================================================
def test_h11_sp500_xyz_growth_and_standard_fee_modes():
    inc = fcd.evaluate_h11_index_rebalance_flow(
        coin="XYZ:COIN",
        now_ms=FRIDAY_0800_MS,
        index_name="SP500",
        announced_at_ms=THURSDAY_0800_MS,
        effective_ms=FRIDAY_0800_MS + 72 * HOUR_MS,
        tracking_aum_usd=Decimal("7000000000000"),  # $7T tracking S&P 500
        current_weight=Decimal("0"),
        target_weight=Decimal("0.0010"),            # 0.10% -> $7B passive buy
        adv_24h_usd=Decimal("2000000000"),          # $2B ADV -> 3.5x ADV!
        orderbook_depth_usd=Decimal("250000"),
        desired_notional_usd=Decimal("20000"),
        xyz_growth_mode=True,
    )
    assert inc.asset_class == "EQUITY_INDEX_XYZ"
    assert inc.action == "LONG_INCLUSION_FLOW"
    assert inc.direction == 1
    assert inc.flow_to_adv_ratio == Decimal("3.5000")
    assert inc.maker_rt_fee_bp == Decimal("0.6000")   # 2 * 0.3 bp xyz growth maker
    assert inc.taker_rt_fee_bp == Decimal("1.8000")   # 2 * 0.9 bp xyz growth taker

    exc_std = fcd.evaluate_h11_index_rebalance_flow(
        coin="XYZ:OLDCO",
        now_ms=FRIDAY_0800_MS,
        index_name="NASDAQ100",
        announced_at_ms=THURSDAY_0800_MS,
        effective_ms=FRIDAY_0800_MS + 48 * HOUR_MS,
        tracking_aum_usd=Decimal("300000000000"),
        current_weight=Decimal("0.0030"),
        target_weight=Decimal("0"),
        adv_24h_usd=Decimal("500000000"),
        orderbook_depth_usd=Decimal("250000"),
        desired_notional_usd=Decimal("10000"),
        xyz_growth_mode=False,
    )
    assert exc_std.action == "SHORT_EXCLUSION_FLOW"
    assert exc_std.direction == -1
    assert exc_std.maker_rt_fee_bp == Decimal("6.0000")  # 2 * 3.0 bp xyz standard
    assert exc_std.taker_rt_fee_bp == Decimal("18.0000")


def test_h11_crypto_etf_and_priced_in_discount():
    crypto_inc = fcd.evaluate_h11_index_rebalance_flow(
        coin="SOL",
        now_ms=FRIDAY_0800_MS,
        index_name="BITWISE_10",
        announced_at_ms=THURSDAY_0800_MS,
        effective_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        tracking_aum_usd=Decimal("2000000000"),
        current_weight=Decimal("0.04"),
        target_weight=Decimal("0.09"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("500000"),
        desired_notional_usd=Decimal("15000"),
    )
    assert crypto_inc.asset_class == "CRYPTO_INDEX_ETF"
    assert crypto_inc.maker_rt_fee_bp == Decimal("3.0000")
    assert crypto_inc.taker_rt_fee_bp == Decimal("9.0000")
    assert crypto_inc.action == "LONG_INCLUSION_FLOW"

    # Already priced in -> SKIP
    priced_in = fcd.evaluate_h11_index_rebalance_flow(
        coin="SOL",
        now_ms=FRIDAY_0800_MS,
        index_name="BITWISE_10",
        announced_at_ms=THURSDAY_0800_MS,
        effective_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        tracking_aum_usd=Decimal("2000000000"),
        current_weight=Decimal("0.04"),
        target_weight=Decimal("0.09"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("500000"),
        desired_notional_usd=Decimal("15000"),
        already_priced_in_bp=Decimal("80"),
    )
    assert priced_in.action == "SKIP"
    assert "RESIDUAL_EDGE_BELOW_MAKER_COSTS" in priced_in.reject_reasons


# ===========================================================================
# 10. H12 — Deribit Friday 08:00 UTC Options-Expiry Pin
# ===========================================================================
def test_h12_friday_0800_utc_validator():
    assert fcd.is_deribit_friday_0800_utc(FRIDAY_0800_MS) is True
    assert fcd.is_deribit_friday_0800_utc(THURSDAY_0800_MS) is False
    assert fcd.is_deribit_friday_0800_utc(FRIDAY_0800_MS + HOUR_MS) is False


def test_h12_gamma_pin_magnet_and_max_pain_long_and_short_directions():
    surface = [
        fcd.OptionStrikeOI(strike_price=Decimal("90000"), call_oi_contracts=Decimal("500"), put_oi_contracts=Decimal("800")),
        fcd.OptionStrikeOI(strike_price=Decimal("95000"), call_oi_contracts=Decimal("1200"), put_oi_contracts=Decimal("1100")),
        fcd.OptionStrikeOI(strike_price=Decimal("100000"), call_oi_contracts=Decimal("5000"), put_oi_contracts=Decimal("4500")),
        fcd.OptionStrikeOI(strike_price=Decimal("105000"), call_oi_contracts=Decimal("900"), put_oi_contracts=Decimal("300")),
    ]
    # Spot below 100k magnet (98,000 -> +204 bp pull) -> LONG (+1)
    res_up = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("98000"),
        oi_surface=surface,
        dealer_net_gamma_positive=True,
    )
    assert res_up.is_friday_0800_utc is True
    assert res_up.magnet_strike == Decimal("100000.000000")
    assert res_up.max_pain_strike == Decimal("100000.000000")
    assert res_up.direction == 1
    assert res_up.action == "TRADE_TOWARD_MAGNET_PIN"
    assert res_up.expected_net_maker_bp > Decimal("0")

    # Spot above 100k magnet (102,000 -> -196 bp pull) -> SHORT (-1)
    res_dn = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("102000"),
        oi_surface=surface,
        dealer_net_gamma_positive=True,
    )
    assert res_dn.direction == -1
    assert res_dn.action == "TRADE_TOWARD_MAGNET_PIN"


def test_h12_rejects_short_gamma_repulsion_wrong_day_and_already_pinned():
    surface = [
        fcd.OptionStrikeOI(strike_price=Decimal("95000"), call_oi_contracts=Decimal("500"), put_oi_contracts=Decimal("500")),
        fcd.OptionStrikeOI(strike_price=Decimal("100000"), call_oi_contracts=Decimal("5000"), put_oi_contracts=Decimal("5000")),
    ]
    short_gamma = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 10 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 10 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("98000"),
        oi_surface=surface,
        dealer_net_gamma_positive=False,
    )
    assert short_gamma.action == "NO_PIN_TRADE"
    assert short_gamma.dealer_gamma_regime == "SHORT_GAMMA_REPULSION"
    assert "SHORT_GAMMA_REPULSION_REGIME" in short_gamma.reject_reasons

    wrong_day = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=THURSDAY_0800_MS - 10 * HOUR_MS,
        telemetry_timestamp_ms=THURSDAY_0800_MS - 10 * HOUR_MS,
        expiry_timestamp_ms=THURSDAY_0800_MS,
        spot_price=Decimal("98000"),
        oi_surface=surface,
    )
    assert wrong_day.action == "NO_PIN_TRADE"
    assert "EXPIRY_NOT_DERIBIT_FRIDAY_0800_UTC" in wrong_day.reject_reasons

    pinned = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 10 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 10 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("99950"),
        oi_surface=surface,
    )
    assert pinned.action == "NO_PIN_TRADE"
    assert "SPOT_ALREADY_PINNED_AT_MAGNET" in pinned.reject_reasons


# ===========================================================================
# 11. H13 — Korea / Upbit Premium & Listing Pop -> Meme Desk M8
# ===========================================================================
@pytest.mark.parametrize(
    ("upbit_krw", "expected_regime", "expected_dir"),
    [
        (Decimal("143100000"), "MANIA_OVERHEATED", -1),       # 106,000 / 100,000 = +6%
        (Decimal("139050000"), "ELEVATED_RETAIL_BID", 1),     # +3%
        (Decimal("135675000"), "NEUTRAL", 0),                 # +0.5%
        (Decimal("131625000"), "DISCOUNT_CAPITULATION", 1),   # -2.5%
    ],
)
def test_h13_kimchi_premium_regimes(upbit_krw, expected_regime, expected_dir):
    res = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="BTC",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        upbit_price_krw=upbit_krw,
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("100000"),
    )
    assert res.sentiment_regime == expected_regime
    assert res.sentiment_signal_direction == expected_dir


def test_h13_upbit_krw_listing_pop_feeds_meme_desk_m8():
    res = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="POPCOIN",
        now_ms=FRIDAY_0800_MS + 30 * SEC_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 30 * SEC_MS,
        upbit_price_krw=Decimal("1400"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1.00"),
        listing_announced_at_ms=FRIDAY_0800_MS,
        listing_trading_open_ms=FRIDAY_0800_MS + 2 * HOUR_MS,
        upbit_market_pair="KRW",
        pre_pop_return_bp=Decimal("300"),
        hl_perp_available=True,
        hl_depth_usd=Decimal("200000"),
    )
    m8 = res.m8_cex_sniper_signal
    assert res.listing_event_visible is True
    assert m8["feed_target"] == "MEME_DESK_M8"
    assert m8["eligible"] is True
    assert m8["direction"] == 1
    assert m8["urgency_tier"] == "IMMEDIATE_KRW_SNIPE"
    assert m8["remaining_pop_edge_bp"] > Decimal("1000")


def test_h13_upbit_rejects_stale_chase_already_pumped_and_future_announcement():
    stale = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="POPCOIN",
        now_ms=FRIDAY_0800_MS + 600 * SEC_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 600 * SEC_MS,
        upbit_price_krw=Decimal("1400"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1.00"),
        listing_announced_at_ms=FRIDAY_0800_MS,
    )
    assert stale.m8_cex_sniper_signal["eligible"] is False
    assert "CHASE_LATENCY_WINDOW_EXPIRED" in stale.m8_cex_sniper_signal["reject_reasons"]

    pumped = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="POPCOIN",
        now_ms=FRIDAY_0800_MS + 20 * SEC_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 20 * SEC_MS,
        upbit_price_krw=Decimal("1400"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1.00"),
        listing_announced_at_ms=FRIDAY_0800_MS,
        pre_pop_return_bp=Decimal("1800"),
    )
    assert pumped.m8_cex_sniper_signal["eligible"] is False
    assert "ALREADY_PUMPED_PAST_CHASE_CAP" in pumped.m8_cex_sniper_signal["reject_reasons"]

    future_ann = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="POPCOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        upbit_price_krw=Decimal("1400"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1.00"),
        listing_announced_at_ms=FRIDAY_0800_MS + 10 * SEC_MS,
    )
    assert future_ann.listing_event_visible is False
    assert future_ann.m8_cex_sniper_signal["eligible"] is False


# ===========================================================================
# 12. Track A #3a — TWAP-Follow & Coupling #4 Weekend-Fade Veto
# ===========================================================================
def test_twap_follow_buy_and_sell_active_verified():
    tw_buy = fcd.TwapOrder(
        twap_id="TWAP-1",
        coin="HYPE",
        side="BUY",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=FRIDAY_0800_MS,
        start_ms=FRIDAY_0800_MS,
        end_ms=FRIDAY_0800_MS + 60 * MIN_MS,
        total_notional_usd=Decimal("2000000"),
        remaining_notional_usd=Decimal("1500000"),
        adv_24h_usd=Decimal("100000000"),          # 1.5% of ADV
        orderbook_depth_usd=Decimal("300000"),
    )
    res_buy = fcd.evaluate_twap_follow(
        tw_buy, now_ms=FRIDAY_0800_MS + 10 * SEC_MS, desired_notional_usd=Decimal("25000")
    )
    assert res_buy.visible is True
    assert res_buy.action == "FOLLOW_TWAP_LONG"
    assert res_buy.direction == 1
    assert res_buy.hold_until_ms == tw_buy.end_ms
    assert res_buy.expected_net_maker_bp > Decimal("0")

    tw_sell = fcd.TwapOrder(
        twap_id="TWAP-2",
        coin="HYPE",
        side="SELL",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=FRIDAY_0800_MS,
        start_ms=FRIDAY_0800_MS,
        end_ms=FRIDAY_0800_MS + 60 * MIN_MS,
        total_notional_usd=Decimal("2000000"),
        remaining_notional_usd=Decimal("1500000"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("300000"),
    )
    res_sell = fcd.evaluate_twap_follow(
        tw_sell, now_ms=FRIDAY_0800_MS + 10 * SEC_MS, desired_notional_usd=Decimal("25000")
    )
    assert res_sell.action == "FOLLOW_TWAP_SHORT"
    assert res_sell.direction == -1


def test_twap_follow_respects_5s_visibility_lag_and_unverified_status():
    tw = fcd.TwapOrder(
        twap_id="TWAP-LAG",
        coin="SOL",
        side="BUY",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=FRIDAY_0800_MS,
        start_ms=FRIDAY_0800_MS,
        end_ms=FRIDAY_0800_MS + 60 * MIN_MS,
        total_notional_usd=Decimal("2000000"),
        remaining_notional_usd=Decimal("1500000"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("300000"),
    )
    # Only 2 seconds after recv_ms (< 5 s default visibility delay)
    too_early = fcd.evaluate_twap_follow(
        tw, now_ms=FRIDAY_0800_MS + 2 * SEC_MS, desired_notional_usd=Decimal("10000")
    )
    assert too_early.visible is False
    assert too_early.action == "SKIP"
    assert "TWAP_NOT_YET_CAUSALLY_VISIBLE" in too_early.reject_reasons

    unver = fcd.TwapOrder(
        twap_id="TWAP-UNV",
        coin="SOL",
        side="BUY",
        status="ACTIVE",
        verified_onchain=False,
        recv_ms=FRIDAY_0800_MS,
        start_ms=FRIDAY_0800_MS,
        end_ms=FRIDAY_0800_MS + 60 * MIN_MS,
        total_notional_usd=Decimal("2000000"),
        remaining_notional_usd=Decimal("1500000"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("300000"),
    )
    unver_res = fcd.evaluate_twap_follow(
        unver, now_ms=FRIDAY_0800_MS + 10 * SEC_MS, desired_notional_usd=Decimal("10000")
    )
    assert unver_res.action == "SKIP"
    assert "TWAP_NOT_VERIFIED_ONCHAIN" in unver_res.reject_reasons


def test_coupling4_veto_blocks_weekend_fade_against_working_twap():
    active_buy = fcd.TwapOrder(
        twap_id="TWAP-BUY-1",
        coin="SOL",
        side="BUY",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=FRIDAY_0800_MS,
        start_ms=FRIDAY_0800_MS,
        end_ms=FRIDAY_0800_MS + 90 * MIN_MS,
        total_notional_usd=Decimal("1000000"),
        remaining_notional_usd=Decimal("600000"),
        adv_24h_usd=Decimal("50000000"),
        orderbook_depth_usd=Decimal("200000"),
    )
    # Proposed SHORT weekend fade (-1) opposes active BUY TWAP (+1) -> VETO!
    veto_res = fcd.evaluate_coupling4_weekend_fade_twap_veto(
        coin="SOL",
        proposed_fade_direction=-1,
        now_ms=FRIDAY_0800_MS + 15 * SEC_MS,
        active_twaps=[active_buy],
    )
    assert veto_res.veto is True
    assert veto_res.confluence is False
    assert veto_res.opposing_twap_ids == ("TWAP-BUY-1",)
    assert veto_res.opposing_remaining_notional_usd == Decimal("600000.0000")
    assert veto_res.reason == "COUPLING_4_VETO_WORKING_TWAP_OPPOSES_FADE"

    # Proposed LONG weekend fade (+1) aligns with BUY TWAP (+1) -> CONFLUENCE (no veto!)
    conf_res = fcd.evaluate_coupling4_weekend_fade_twap_veto(
        coin="SOL",
        proposed_fade_direction=1,
        now_ms=FRIDAY_0800_MS + 15 * SEC_MS,
        active_twaps=[active_buy],
    )
    assert conf_res.veto is False
    assert conf_res.confluence is True
    assert conf_res.supporting_twap_ids == ("TWAP-BUY-1",)

    # Different coin or future/not-yet-visible TWAP does NOT veto
    other_coin = fcd.evaluate_coupling4_weekend_fade_twap_veto(
        coin="BTC",
        proposed_fade_direction=-1,
        now_ms=FRIDAY_0800_MS + 15 * SEC_MS,
        active_twaps=[active_buy],
    )
    assert other_coin.veto is False

    unseen = fcd.evaluate_coupling4_weekend_fade_twap_veto(
        coin="SOL",
        proposed_fade_direction=-1,
        now_ms=FRIDAY_0800_MS + 1 * SEC_MS,  # Before 5s visibility lag!
        active_twaps=[active_buy],
    )
    assert unseen.veto is False


# ===========================================================================
# 13. Track A #3b — Depeg-With-Redemption & Coupling #6 (Distress x Carry)
# ===========================================================================
def test_depeg_redemption_verified_solvent_stablecoin_and_lst():
    stable = fcd.evaluate_depeg_redemption(
        asset="USDC",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.94"),
        fair_redemption_value=Decimal("1.00"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
        redemption_paused=False,
        backing_ratio=Decimal("1.01"),
        redemption_days=Decimal("3"),
        redemption_capacity_usd=Decimal("5000000"),
        desired_notional_usd=Decimal("10000"),
    )
    assert stable.action == "BUY_DEPEG_AND_REDEEM"
    assert stable.approved_spot_notional_usd == Decimal("10000.0000")
    assert stable.gross_discount_bp > Decimal("600")
    assert stable.net_redemption_bp > Decimal("500")
    assert stable.annualized_redemption_apr > Decimal("5")
    assert stable.coupling6_distress_carry["enabled"] is False

    # LST with Solana base58 redemption contract and fair exchange rate 1.18
    lst = fcd.evaluate_depeg_redemption(
        asset="JITOSOL",
        asset_kind="LST",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("1.12"),
        fair_redemption_value=Decimal("1.18"),  # ratio 0.94915 < 0.97
        redemption_rail_verified=True,
        redemption_contract_address=VALID_SOL_CONTRACT,
        redemption_paused=False,
        backing_ratio=Decimal("1.00"),
        redemption_days=Decimal("4"),
        redemption_capacity_usd=Decimal("2000000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert lst.action == "BUY_DEPEG_AND_REDEEM"
    assert lst.price_to_redemption_ratio < Decimal("0.97")


@pytest.mark.parametrize(
    ("overrides", "expected_reason"),
    [
        ({"redemption_rail_verified": False}, "NO_VERIFIED_ONCHAIN_REDEMPTION_RAIL"),
        ({"redemption_contract_address": ZERO_EVM_CONTRACT}, "INVALID_REDEMPTION_CONTRACT_ADDRESS"),
        ({"redemption_contract_address": "not-an-address"}, "INVALID_REDEMPTION_CONTRACT_ADDRESS"),
        ({"redemption_paused": True}, "REDEMPTION_RAIL_PAUSED"),
        ({"backing_ratio": Decimal("0.72")}, "INSOLVENT_UNDERCOLLATERALIZED_BACKING"),
        ({"redemption_days": Decimal("30")}, "REDEMPTION_WINDOW_EXCEEDS_MAX_DAYS"),
    ],
)
def test_depeg_redemption_strictly_rejects_insolvent_unbacked_and_unverified(overrides, expected_reason):
    kwargs = dict(
        asset="ALGOUSD",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.65"),           # Huge tempting discount — MUST still reject fail-closed!
        fair_redemption_value=Decimal("1.00"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
        redemption_paused=False,
        backing_ratio=Decimal("1.00"),
        redemption_days=Decimal("3"),
        redemption_capacity_usd=Decimal("5000000"),
        desired_notional_usd=Decimal("5000"),
        perp_venue_available=True,
        perp_funding_rate_hourly=Decimal("-0.0040"),  # Extreme panic funding must NEVER override solvency fail!
    )
    kwargs.update(overrides)
    res = fcd.evaluate_depeg_redemption(**kwargs)  # type: ignore[arg-type]
    assert res.action == "REJECT_INSOLVENT_OR_UNVERIFIED"
    assert res.approved_spot_notional_usd == Decimal("0.0000")
    assert expected_reason in res.reject_reasons
    assert res.coupling6_distress_carry["enabled"] is False


def test_depeg_redemption_not_below_097_skipped():
    res = fcd.evaluate_depeg_redemption(
        asset="USDC",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.98"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
    )
    assert res.action == "SKIP"
    assert "PRICE_NOT_BELOW_DEPEG_THRESHOLD" in res.reject_reasons


def test_depeg_redemption_coupling6_distress_x_carry_overlay():
    res = fcd.evaluate_depeg_redemption(
        asset="USDE",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.95"),
        fair_redemption_value=Decimal("1.00"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
        redemption_paused=False,
        backing_ratio=Decimal("1.01"),
        redemption_days=Decimal("3"),
        redemption_capacity_usd=Decimal("5000000"),
        desired_notional_usd=Decimal("10000"),
        perp_venue_available=True,
        perp_funding_rate_hourly=Decimal("-0.0010"),   # -10 bp/h panic short crowding!
    )
    c6 = res.coupling6_distress_carry
    assert res.action == "BUY_DEPEG_AND_REDEEM_WITH_CARRY"
    assert c6["enabled"] is True
    assert c6["funding_leg_side"] == "LONG_PERP_RECEIVE_PANIC_FUNDING"
    assert c6["pair_notional_usd"] == Decimal("5000.0000")
    assert c6["expected_funding_bonus_bp"] > Decimal("0")
    assert c6["combined_net_edge_bp"] > res.net_redemption_bp


# ===========================================================================
# 14. Flow Calendar prefix_sha256 Lookahead Invariance & Determinism
# ===========================================================================
def test_flow_calendar_prefix_sha256_lookahead_invariance():
    cutoff = FRIDAY_0800_MS
    decision_times = [THURSDAY_0800_MS, FRIDAY_0800_MS - HOUR_MS, FRIDAY_0800_MS, FRIDAY_0800_MS + 2 * HOUR_MS]

    ev_past = fcd.H9CalendarEvent(
        event_id="EV-PAST",
        coin="TOKENA",
        event_type="TGE_CLAIM",
        announced_at_ms=THURSDAY_0800_MS,
        tge_timestamp_ms=FRIDAY_0800_MS + 12 * HOUR_MS,
        entry_price=Decimal("1.50"),
        unlock_supply_pct_float=Decimal("0.15"),
        unlock_notional_usd=Decimal("4000000"),
        adv_24h_usd=Decimal("6000000"),
        orderbook_depth_usd=Decimal("150000"),
    )
    tw_past = fcd.TwapOrder(
        twap_id="TW-PAST",
        coin="SOL",
        side="BUY",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=FRIDAY_0800_MS - 30 * MIN_MS,
        start_ms=FRIDAY_0800_MS - 30 * MIN_MS,
        end_ms=FRIDAY_0800_MS + 30 * MIN_MS,
        total_notional_usd=Decimal("2000000"),
        remaining_notional_usd=Decimal("1200000"),
        adv_24h_usd=Decimal("80000000"),
        orderbook_depth_usd=Decimal("250000"),
    )

    h1 = fcd.flow_calendar_prefix_sha256(
        decision_times_ms=decision_times,
        cutoff_ms=cutoff,
        h9_events=[ev_past],
        twap_orders=[tw_past],
    )

    # Append future H9 announcement and future TWAP strictly after cutoff (or within 5s visibility lag of cutoff!)
    ev_future = fcd.H9CalendarEvent(
        event_id="EV-FUTURE",
        coin="TOKENB",
        event_type="AIRDROP_UNLOCK",
        announced_at_ms=cutoff + 1,
        tge_timestamp_ms=cutoff + 12 * HOUR_MS,
        entry_price=Decimal("10"),
        unlock_supply_pct_float=Decimal("0.40"),
        unlock_notional_usd=Decimal("9000000"),
        adv_24h_usd=Decimal("5000000"),
        orderbook_depth_usd=Decimal("200000"),
    )
    tw_future = fcd.TwapOrder(
        twap_id="TW-FUTURE",
        coin="ETH",
        side="SELL",
        status="ACTIVE",
        verified_onchain=True,
        recv_ms=cutoff - 2 * SEC_MS,  # Not causally visible until cutoff + 3s!
        start_ms=cutoff - 2 * SEC_MS,
        end_ms=cutoff + 60 * MIN_MS,
        total_notional_usd=Decimal("5000000"),
        remaining_notional_usd=Decimal("5000000"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("500000"),
    )

    h2 = fcd.flow_calendar_prefix_sha256(
        decision_times_ms=decision_times,
        cutoff_ms=cutoff,
        h9_events=[ev_past, ev_future],
        twap_orders=[tw_past, tw_future],
    )
    assert hmac.compare_digest(h1, h2)


def test_deterministic_snapshot_sha256_across_flow_calendar_and_funding_decisions():
    a = fcd.evaluate_depeg_redemption(
        asset="USDC",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.95"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
    )
    b = fcd.evaluate_depeg_redemption(
        asset="USDC",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.95"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
    )
    c = fcd.evaluate_depeg_redemption(
        asset="USDC",
        asset_kind="STABLECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.9501"),
        redemption_rail_verified=True,
        redemption_contract_address=VALID_EVM_CONTRACT,
    )
    assert a.snapshot_sha256 == b.snapshot_sha256
    assert a.snapshot_sha256 != c.snapshot_sha256


def test_local_data_study_runner_end_to_end_on_synthetic_parquets(tmp_path: Path):
    pd = pytest.importorskip("pandas")
    live_dir = tmp_path / "live_hl"
    fund_dir = tmp_path / "funding"
    live_dir.mkdir()
    fund_dir.mkdir()

    bars, cex, hl = _build_synthetic_h5_series(n_hours=96, drift_pre_bp=Decimal("10"), drift_post_bp=Decimal("12"))
    # Write synthetic parquets matching exact local data/ schema
    bar_idx = pd.to_datetime([b.timestamp_ms for b in bars], unit="ms")
    pd.DataFrame(
        {"close": [float(b.close) for b in bars], "volume": [float(b.volume) for b in bars]},
        index=bar_idx,
    ).to_parquet(live_dir / "BTC_1h.parquet")

    hl_idx = pd.to_datetime([f.timestamp_ms for f in hl], unit="ms")
    pd.DataFrame({"rate": [float(f.rate) for f in hl]}, index=hl_idx).to_parquet(live_dir / "BTC_funding.parquet")
    pd.DataFrame({"rate": [float(f.rate) for f in hl]}, index=hl_idx).to_parquet(fund_dir / "hyperliquid_BTC.parquet")

    bn_idx = pd.to_datetime([f.timestamp_ms for f in cex], unit="ms")
    pd.DataFrame({"rate": [float(f.rate) for f in cex]}, index=bn_idx).to_parquet(fund_dir / "binance_BTCUSDT.parquet")

    rep1 = dfl.run_local_data_study(tmp_path, control_draws=20, seed=123)
    rep2 = dfl.run_local_data_study(tmp_path, control_draws=20, seed=123)
    assert rep1["schema"] == dfl.SCHEMA
    assert rep1["paper_shadow_only"] is True
    assert rep1["live_order_capable"] is False
    assert rep1["universe"]["overlap_coins"] == ["BTC"]
    assert rep1["h5_binance_signal_on_live_hl"]["n_trades"] > 0
    assert rep1["snapshot_sha256"] == rep2["snapshot_sha256"]
    # CLI --json smoke check
    assert dfl.main(["--run-local-data", "--data-root", str(tmp_path), "--control-draws", "10", "--json"]) == 0


# ===========================================================================
# 15. Extended Edge-Case, Exact-Decimal & Fail-Closed Coverage (80+ Total)
# ===========================================================================
def _assert_no_floats(obj):
    assert not isinstance(obj, float), f"Unexpected raw float in output: {obj!r}"
    if isinstance(obj, dict):
        for v in obj.values():
            _assert_no_floats(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _assert_no_floats(v)


def test_zero_raw_floats_in_all_decision_outputs():
    from dataclasses import asdict

    h5 = dfl.evaluate_h5_settlement_drift(
        coin="BTC", now_ms=FRIDAY_0800_MS - 15 * MIN_MS, telemetry_timestamp_ms=FRIDAY_0800_MS - 15 * MIN_MS,
        cex_funding_rate=Decimal("0.001"), hl_hourly_funding_rate=Decimal("0.00002"),
    )
    h6 = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="BTC", now_ms=FRIDAY_0800_MS - 15 * MIN_MS, telemetry_timestamp_ms=FRIDAY_0800_MS - 15 * MIN_MS,
        leg_a_venue="binance", leg_b_venue="hyperliquid", leg_a_settlement_ms=FRIDAY_0800_MS,
        entry_lead_minutes=10, exit_lag_minutes=10, rate_a=Decimal("0.003"), rate_b=Decimal("0.0001"),
    )
    h7 = dfl.evaluate_h7_funding_cap_dislocation(
        coin="WIF", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.004"), prev_funding_rate_hourly=Decimal("0.005"),
        perp_spot_premium=Decimal("0.009"), prev_perp_spot_premium=Decimal("0.012"),
    )
    h8 = dfl.evaluate_h8_new_listing_carry(
        coin="NEW", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 5 * HOUR_MS, hl_funding_rate_hourly=Decimal("0.002"),
        hl_orderbook_depth_usd=Decimal("100000"), hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("100000"), desired_notional_usd=Decimal("5000"),
    )
    h13 = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="BTC", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        upbit_price_krw=Decimal("140000000"), fx_krw_per_usd=Decimal("1350"), global_price_usd=Decimal("100000"),
    )
    depeg = fcd.evaluate_depeg_redemption(
        asset="USDC", asset_kind="STABLECOIN", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.95"), redemption_rail_verified=True, redemption_contract_address=VALID_EVM_CONTRACT,
        perp_venue_available=True, perp_funding_rate_hourly=Decimal("-0.0008"),
    )
    for dec in (h5, h6, h7, h8, h13, depeg):
        _assert_no_floats(asdict(dec))


def test_h5_leg_isolation_and_hl_funding_sign():
    bars, cex, hl = _build_synthetic_h5_series(n_hours=96, drift_pre_bp=Decimal("10"), drift_post_bp=Decimal("10"))
    pre_only, pre_tr = dfl.backtest_h5_settlement_drift(
        {"BTC": bars}, {"BTC": cex}, {"BTC": hl}, include_pre=True, include_post=False, control_draws=10
    )
    post_only, post_tr = dfl.backtest_h5_settlement_drift(
        {"BTC": bars}, {"BTC": cex}, {"BTC": hl}, include_pre=False, include_post=True, control_draws=10
    )
    assert pre_only.n_post_trades == 0 and pre_only.n_pre_trades == len(pre_tr) > 0
    assert post_only.n_pre_trades == 0 and post_only.n_post_trades == len(post_tr) > 0
    # Positive HL funding: short pre-settlement trades RECEIVE funding (hl_funding_cost_bp < 0),
    # long post-settlement trades PAY funding (hl_funding_cost_bp > 0).
    assert all(t.hl_funding_cost_bp < Decimal("0") for t in pre_tr)
    assert all(t.hl_funding_cost_bp > Decimal("0") for t in post_tr)


def test_h5_hl_only_fallback_mode_and_bybit_okx_venues():
    bars, _, hl = _build_synthetic_h5_series(n_hours=96, hl_rate=Decimal("0.0001"))
    summary, _ = dfl.backtest_h5_settlement_drift({"BTC": bars}, {}, {"BTC": hl}, control_draws=10)
    assert summary.n_trades > 0

    for venue in ("bybit", "okx"):
        res = dfl.evaluate_h5_settlement_drift(
            coin="ETH",
            now_ms=FRIDAY_0800_MS - 10 * MIN_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS - 10 * MIN_MS,
            cex_funding_rate=Decimal("0.0010"),
            hl_hourly_funding_rate=Decimal("0.0000125"),
            cex_venue=venue,
            slippage_side_bp=Decimal("1"),
        )
        assert res.cex_venue == venue
        assert res.slippage_rt_bp == Decimal("2.0000")


def test_h6_shortening_8h_to_4h_and_past_settlement_and_taker_gate():
    t_0400 = WEDNESDAY_0000_MS + 4 * HOUR_MS
    res_4h = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="ENA",
        now_ms=t_0400 - 10 * MIN_MS,
        telemetry_timestamp_ms=t_0400 - 10 * MIN_MS,
        leg_a_venue="bybit",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=t_0400,
        entry_lead_minutes=10,
        exit_lag_minutes=10,
        rate_a=Decimal("0.0035"),
        rate_b=Decimal("0.0002"),
        base_interval_a_h=8,
        active_interval_a_h=4,
        use_maker_for_gate=False,
    )
    assert res_4h.interval_shortened is True
    assert res_4h.shortening_transition == "8h->4h"
    assert res_4h.action == "ENTER_SCHEDULE_CARRY"
    assert res_4h.taker_4leg_fee_bp == Decimal("20.0000")  # 2 * (5.5 + 4.5)

    past = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="BTC",
        now_ms=FRIDAY_0800_MS + 5 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 5 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=FRIDAY_0800_MS,
        entry_lead_minutes=10,
        exit_lag_minutes=10,
        rate_a=Decimal("0.0030"),
        rate_b=Decimal("0.0001"),
    )
    assert past.action == "SKIP"
    assert "SETTLEMENT_ALREADY_PASSED" in past.reject_reasons

    zero_edge = dfl.evaluate_h6_schedule_mismatch_carry(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 10 * MIN_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 10 * MIN_MS,
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        leg_a_settlement_ms=FRIDAY_0800_MS,
        entry_lead_minutes=10,
        exit_lag_minutes=10,
        rate_a=Decimal("0.0001"),
        rate_b=Decimal("0.0001"),
    )
    assert zero_edge.action == "SKIP"
    assert "ZERO_SCHEDULE_EDGE" in zero_edge.reject_reasons


def test_h7_binance_cap_and_cost_rejection_and_explicit_prior_pin():
    low_edge = dfl.evaluate_h7_funding_cap_dislocation(
        coin="ATOM",
        venue="binance",
        venue_cap_hourly=Decimal("0.0025"),
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0001"),
        prev_funding_rate_hourly=Decimal("0.0025"),
        perp_spot_premium=Decimal("0.0005"),
        prev_perp_spot_premium=Decimal("0.0030"),
        min_convergence_premium=Decimal("0.0001"),
        slippage_side_bp=Decimal("10"),
    )
    assert low_edge.action == "NO_SIGNAL"
    assert low_edge.reason == "CONVERGENCE_EDGE_BELOW_COSTS"

    explicit_pin = dfl.evaluate_h7_funding_cap_dislocation(
        coin="MOVE",
        venue="hyperliquid",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        funding_rate_hourly=Decimal("0.0030"),
        prev_funding_rate_hourly=Decimal("0.0040"),
        perp_spot_premium=Decimal("0.0070"),
        prev_perp_spot_premium=Decimal("0.0090"),
        prior_cap_pinned=True,
    )
    assert explicit_pin.regime == "CAP_RELEASE_CONVERGENCE"
    assert explicit_pin.action == "ENTER_CONVERGENCE"


def test_h8_remaining_window_truncates_hold_and_rejects_thin_zero_and_future():
    # Listed 66h ago -> only 6h left inside 72h window, so hold_hours=24 truncates to 6h!
    trunc = dfl.evaluate_h8_new_listing_carry(
        coin="LATECOIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 66 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0.0030"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("5000"),
        expected_hold_hours=Decimal("24"),
    )
    assert trunc.expected_hold_hours == Decimal("6.0000")
    assert trunc.action == "ENTER_HEDGED_CARRY"

    thin = dfl.evaluate_h8_new_listing_carry(
        coin="THIN",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 4 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0.0030"),
        hl_orderbook_depth_usd=Decimal("10000"),
        hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("10000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert thin.action == "REJECT"
    assert "INSUFFICIENT_HL_ORDERBOOK_DEPTH" in thin.reject_reasons
    assert "INSUFFICIENT_HEDGE_ORDERBOOK_DEPTH" in thin.reject_reasons

    zero_f = dfl.evaluate_h8_new_listing_carry(
        coin="FLAT",
        now_ms=FRIDAY_0800_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS,
        listing_timestamp_ms=FRIDAY_0800_MS - 4 * HOUR_MS,
        hl_funding_rate_hourly=Decimal("0"),
        hl_orderbook_depth_usd=Decimal("200000"),
        hedge_venue="binance",
        hedge_orderbook_depth_usd=Decimal("200000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert zero_f.action == "REJECT"
    assert "ZERO_HL_FUNDING" in zero_f.reject_reasons

    with pytest.raises(ValueError, match="future"):
        dfl.evaluate_h8_new_listing_carry(
            coin="FUT",
            now_ms=FRIDAY_0800_MS,
            telemetry_timestamp_ms=FRIDAY_0800_MS,
            listing_timestamp_ms=FRIDAY_0800_MS + HOUR_MS,
            hl_funding_rate_hourly=Decimal("0.002"),
            hl_orderbook_depth_usd=Decimal("200000"),
            hedge_venue="binance",
            hedge_orderbook_depth_usd=Decimal("200000"),
            desired_notional_usd=Decimal("5000"),
        )


def test_h9_post_tge_low_liquidity_small_overhang_and_bad_event_type():
    with pytest.raises(ValueError, match="event_type"):
        fcd.H9CalendarEvent(
            event_id="BAD",
            coin="X",
            event_type="UNKNOWN",
            announced_at_ms=THURSDAY_0800_MS,
            tge_timestamp_ms=FRIDAY_0800_MS,
            entry_price=Decimal("1"),
            unlock_supply_pct_float=Decimal("0.1"),
            unlock_notional_usd=Decimal("1000000"),
            adv_24h_usd=Decimal("5000000"),
            orderbook_depth_usd=Decimal("100000"),
        )

    ev_bad = fcd.H9CalendarEvent(
        event_id="LOW-LIQ",
        coin="SMALL",
        event_type="AIRDROP_UNLOCK",
        announced_at_ms=THURSDAY_0800_MS,
        tge_timestamp_ms=FRIDAY_0800_MS - HOUR_MS,
        entry_price=Decimal("1"),
        unlock_supply_pct_float=Decimal("0.01"),
        unlock_notional_usd=Decimal("50000"),
        adv_24h_usd=Decimal("500000"),
        orderbook_depth_usd=Decimal("10000"),
    )
    res = fcd.evaluate_h9_tge_airdrop_short(ev_bad, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("2000"))
    assert res.action == "REJECT"
    assert "TGE_ALREADY_PASSED" in res.reject_reasons
    assert "INSUFFICIENT_24H_ADV" in res.reject_reasons
    assert "INSUFFICIENT_ORDERBOOK_DEPTH" in res.reject_reasons
    assert "OVERHANG_BELOW_MATERIALITY_THRESHOLD" in res.reject_reasons


def test_h10_hl_delist_announced_low_oi_and_funding_squeeze_rejected():
    res = fcd.evaluate_h10_spot_delisting_vs_hl(
        coin="ALTX",
        now_ms=FRIDAY_0800_MS,
        cex_venue="binance",
        delisting_kind="CEX_SPOT",
        announced_at_ms=THURSDAY_0800_MS,
        spot_delist_effective_ms=FRIDAY_0800_MS + 48 * HOUR_MS,
        hl_perp_open=True,
        hl_delist_announced=True,
        entry_price=Decimal("1"),
        affected_cex_spot_vol_usd=Decimal("4000000"),
        total_global_spot_vol_usd=Decimal("10000000"),
        hl_oi_usd=Decimal("100000"),
        hl_depth_usd=Decimal("100000"),
        desired_notional_usd=Decimal("5000"),
        hl_funding_rate_hourly=Decimal("-0.0010"),
    )
    assert res.action == "REJECT"
    assert "HL_PERP_NOT_OPEN" in res.reject_reasons
    assert "INSUFFICIENT_HL_OPEN_INTEREST" in res.reject_reasons
    assert "SHORT_FUNDING_SQUEEZE_DRAG_EXCEEDED" in res.reject_reasons


def test_h11_zero_weight_future_effective_and_funding_drag_signs():
    zero_w = fcd.evaluate_h11_index_rebalance_flow(
        coin="BTC",
        now_ms=FRIDAY_0800_MS,
        index_name="COIN50",
        announced_at_ms=FRIDAY_0800_MS + HOUR_MS,
        effective_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        tracking_aum_usd=Decimal("1000000000"),
        current_weight=Decimal("0.05"),
        target_weight=Decimal("0.05"),
        adv_24h_usd=Decimal("100000000"),
        orderbook_depth_usd=Decimal("500000"),
        desired_notional_usd=Decimal("5000"),
    )
    assert zero_w.action == "SKIP"
    assert "REBALANCE_NOT_YET_ANNOUNCED" in zero_w.reject_reasons
    assert "ZERO_WEIGHT_CHANGE" in zero_w.reject_reasons

    # Positive funding hurts inclusion LONG (+1) and helps exclusion SHORT (-1)
    inc = fcd.evaluate_h11_index_rebalance_flow(
        coin="SOL", now_ms=FRIDAY_0800_MS, index_name="COIN50",
        announced_at_ms=THURSDAY_0800_MS, effective_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        tracking_aum_usd=Decimal("1000000000"), current_weight=Decimal("0.01"), target_weight=Decimal("0.08"),
        adv_24h_usd=Decimal("50000000"), orderbook_depth_usd=Decimal("500000"), desired_notional_usd=Decimal("5000"),
        hl_funding_rate_hourly=Decimal("0.0001"),
    )
    exc = fcd.evaluate_h11_index_rebalance_flow(
        coin="SOL", now_ms=FRIDAY_0800_MS, index_name="COIN50",
        announced_at_ms=THURSDAY_0800_MS, effective_ms=FRIDAY_0800_MS + 24 * HOUR_MS,
        tracking_aum_usd=Decimal("1000000000"), current_weight=Decimal("0.08"), target_weight=Decimal("0.01"),
        adv_24h_usd=Decimal("50000000"), orderbook_depth_usd=Decimal("500000"), desired_notional_usd=Decimal("5000"),
        hl_funding_rate_hourly=Decimal("0.0001"),
    )
    assert inc.expected_funding_drag_bp > Decimal("0")
    assert exc.expected_funding_drag_bp < Decimal("0")


def test_h12_explicit_negative_dealer_gamma_and_duplicate_strikes_and_validation():
    neg_surface = [
        fcd.OptionStrikeOI(strike_price=Decimal("95000"), call_oi_contracts=Decimal("500"), put_oi_contracts=Decimal("500"), dealer_gamma_usd_per_1pct=Decimal("-1000000")),
        fcd.OptionStrikeOI(strike_price=Decimal("100000"), call_oi_contracts=Decimal("5000"), put_oi_contracts=Decimal("5000"), dealer_gamma_usd_per_1pct=Decimal("-9000000")),
    ]
    res = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 12 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("98000"),
        oi_surface=neg_surface,
        dealer_net_gamma_positive=True,  # Negative explicit gamma MUST still fail closed!
    )
    assert res.dealer_gamma_regime == "SHORT_GAMMA_REPULSION"
    assert res.action == "NO_PIN_TRADE"

    # Outside 36h window rejected
    too_far = fcd.evaluate_h12_deribit_expiry_pin(
        coin="BTC",
        now_ms=FRIDAY_0800_MS - 72 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS - 72 * HOUR_MS,
        expiry_timestamp_ms=FRIDAY_0800_MS,
        spot_price=Decimal("98000"),
        oi_surface=[fcd.OptionStrikeOI(strike_price=Decimal("100000"), call_oi_contracts=Decimal("5000"), put_oi_contracts=Decimal("5000"))],
    )
    assert too_far.action == "NO_PIN_TRADE"
    assert "OUTSIDE_EXPIRY_PIN_WINDOW" in too_far.reject_reasons

    with pytest.raises(ValueError, match="at least one"):
        fcd.evaluate_h12_deribit_expiry_pin(
            coin="BTC", now_ms=FRIDAY_0800_MS - HOUR_MS, telemetry_timestamp_ms=FRIDAY_0800_MS - HOUR_MS,
            expiry_timestamp_ms=FRIDAY_0800_MS, spot_price=Decimal("98000"), oi_surface=[],
        )


def test_h13_upbit_btc_pair_trading_open_and_no_hl_perp():
    btc_pair = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="NEWALT",
        now_ms=FRIDAY_0800_MS + 30 * SEC_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 30 * SEC_MS,
        upbit_price_krw=Decimal("1350"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1"),
        listing_announced_at_ms=FRIDAY_0800_MS,
        listing_trading_open_ms=FRIDAY_0800_MS + HOUR_MS,
        upbit_market_pair="BTC",
        pre_pop_return_bp=Decimal("100"),
        hl_perp_available=True,
    )
    assert btc_pair.m8_cex_sniper_signal["eligible"] is True
    assert btc_pair.m8_cex_sniper_signal["urgency_tier"] == "STANDARD_POP"

    after_open = fcd.evaluate_h13_korea_premium_and_upbit(
        coin="NEWALT",
        now_ms=FRIDAY_0800_MS + 2 * HOUR_MS,
        telemetry_timestamp_ms=FRIDAY_0800_MS + 2 * HOUR_MS,
        upbit_price_krw=Decimal("1350"),
        fx_krw_per_usd=Decimal("1350"),
        global_price_usd=Decimal("1"),
        listing_announced_at_ms=FRIDAY_0800_MS + 2 * HOUR_MS - 10 * SEC_MS,
        listing_trading_open_ms=FRIDAY_0800_MS + 2 * HOUR_MS,
        hl_perp_available=False,
    )
    assert after_open.m8_cex_sniper_signal["eligible"] is False
    assert "UPBIT_TRADING_ALREADY_OPEN" in after_open.m8_cex_sniper_signal["reject_reasons"]
    assert "NO_HL_PERP_EXECUTION_RAIL" in after_open.m8_cex_sniper_signal["reject_reasons"]


def test_twap_completed_short_duration_and_coupling4_symmetric_veto():
    done_tw = fcd.TwapOrder(
        twap_id="DONE-1", coin="SOL", side="SELL", status="COMPLETED", verified_onchain=True,
        recv_ms=THURSDAY_0800_MS, start_ms=THURSDAY_0800_MS, end_ms=FRIDAY_0800_MS + HOUR_MS,
        total_notional_usd=Decimal("1000000"), remaining_notional_usd=Decimal("0"),
        adv_24h_usd=Decimal("50000000"), orderbook_depth_usd=Decimal("200000"),
    )
    done_res = fcd.evaluate_twap_follow(done_tw, now_ms=FRIDAY_0800_MS, desired_notional_usd=Decimal("5000"))
    assert done_res.action == "SKIP"
    assert "TWAP_STATUS_COMPLETED" in done_res.reject_reasons

    # Symmetric Coupling #4 veto: LONG fade (+1) blocked by active SELL TWAP (-1)
    active_sell = fcd.TwapOrder(
        twap_id="SELL-1", coin="ETH", side="SELL", status="ACTIVE", verified_onchain=True,
        recv_ms=FRIDAY_0800_MS, start_ms=FRIDAY_0800_MS, end_ms=FRIDAY_0800_MS + 60 * MIN_MS,
        total_notional_usd=Decimal("5000000"), remaining_notional_usd=Decimal("2500000"),
        adv_24h_usd=Decimal("200000000"), orderbook_depth_usd=Decimal("500000"),
    )
    v = fcd.evaluate_coupling4_weekend_fade_twap_veto(
        coin="ETH", proposed_fade_direction=1, now_ms=FRIDAY_0800_MS + 10 * SEC_MS, active_twaps=[active_sell, done_tw]
    )
    assert v.veto is True
    assert v.opposing_twap_ids == ("SELL-1",)

    with pytest.raises(ValueError, match="proposed_fade_direction"):
        fcd.evaluate_coupling4_weekend_fade_twap_veto(
            coin="ETH", proposed_fade_direction=0, now_ms=FRIDAY_0800_MS + 10 * SEC_MS, active_twaps=[]
        )


def test_depeg_capacity_positive_funding_and_invalid_sol_address():
    low_cap = fcd.evaluate_depeg_redemption(
        asset="USDC", asset_kind="STABLECOIN", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.94"), redemption_rail_verified=True, redemption_contract_address=VALID_EVM_CONTRACT,
        redemption_capacity_usd=Decimal("1000"), desired_notional_usd=Decimal("5000"),
    )
    assert low_cap.action == "SKIP"
    assert "INSUFFICIENT_REDEMPTION_CAPACITY" in low_cap.reject_reasons

    pos_fund = fcd.evaluate_depeg_redemption(
        asset="USDC", asset_kind="STABLECOIN", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.94"), redemption_rail_verified=True, redemption_contract_address=VALID_EVM_CONTRACT,
        perp_venue_available=True, perp_funding_rate_hourly=Decimal("0.0005"),
    )
    assert pos_fund.action == "BUY_DEPEG_AND_REDEEM"
    assert pos_fund.coupling6_distress_carry["enabled"] is False
    assert pos_fund.coupling6_distress_carry["funding_regime"] == "POSITIVE_FUNDING_SPOT_ONLY"

    bad_sol = fcd.evaluate_depeg_redemption(
        asset="JITOSOL", asset_kind="LST", now_ms=FRIDAY_0800_MS, telemetry_timestamp_ms=FRIDAY_0800_MS,
        market_price=Decimal("0.90"), redemption_rail_verified=True, redemption_contract_address="1" * 32,
    )
    assert bad_sol.action == "REJECT_INSOLVENT_OR_UNVERIFIED"
    assert "INVALID_REDEMPTION_CONTRACT_ADDRESS" in bad_sol.reject_reasons


def test_detective_cli_no_flags_and_missing_data_root(tmp_path: Path):
    assert dfl.main([]) == 0
    with pytest.raises(FileNotFoundError):
        dfl.run_local_data_study(tmp_path / "does_not_exist")

