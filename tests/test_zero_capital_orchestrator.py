"""Tests for apex.zero_capital_orchestrator (Wave 12-M1, pure Lane A)."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from dataclasses import asdict, replace
from decimal import Decimal as D, localcontext
from pathlib import Path

import pytest

from apex import zero_capital_orchestrator as zco
from apex.replay_harness import prove_causality

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_798_675_200_000
ADDRESS = "0x" + "Ab" * 20
RAW_TX_HASH = "0x" + "1a2b3c4d" * 8


def wallet(**kw) -> zco.GasWalletState:
    base = dict(
        gas_wallet_hype=D("1.50"),
        hype_price_usd=D("25.00"),
        daily_gas_hype_spent=D("0.05"),
        using_big_blocks=False,
        timestamp_ms=NOW - 1_000,
        wallet_label="hot_gas_01",
        rpc_endpoint="https://rpc.hyperliquid.xyz/evm",
    )
    base.update(kw)
    return zco.GasWalletState(**base)


def cfg(**kw) -> zco.OrchestratorConfig:
    base = dict(
        rolling_window_s=3600,
        max_rolling_revert_gas_usd=D("5.00"),
        max_rolling_loss_usd=D("10.00"),
        warn_utilization_ratio=D("0.75"),
        min_gas_floor_hype=D("0.20"),
        max_daily_gas_hype=D("0.50"),
        daily_priority_budget_usd=D("250.00"),
        max_priority_spend_per_tx_usd=D("250.00"),
    )
    base.update(kw)
    return zco.OrchestratorConfig(**base)


def tx(**kw) -> zco.TxOutcome:
    base = dict(
        tx_hash_redacted="tx-001",
        venue="hyperevm_kittenswap",
        strategy="DEX_ARB",
        status="LANDED_PROFIT",
        gross_profit_usd=D("5.00"),
        gas_cost_usd=D("0.004"),
        priority_bid_usd=D("1.00"),
        gas_hype=D("0.04016"),
        block_lag_ms=250,
        timestamp_ms=NOW - 5_000,
    )
    base.update(kw)
    return zco.TxOutcome(**base)


def cheap_revert(idx: int, *, gas_usd=D("0.002"), bid_usd=D("0"), gas_hype=D("0.00008"),
                 strategy="DEX_ARB", venue="hyperevm_kittenswap", age_ms=None) -> zco.TxOutcome:
    return tx(
        tx_hash_redacted=f"tx-rev-{idx:03d}",
        venue=venue,
        strategy=strategy,
        status="REVERTED_COMPETED",
        gross_profit_usd=D("0"),
        gas_cost_usd=gas_usd,
        priority_bid_usd=bid_usd,
        gas_hype=gas_hype,
        block_lag_ms=300 + idx,
        timestamp_ms=NOW - (10_000 - idx * 100 if age_ms is None else age_ms),
    )


def sample_frames(n: int = 12) -> list[dict]:
    out = []
    for i in range(n):
        step_now = NOW + i * 60_000
        step_txs = [
            {
                "tx_hash_redacted": f"tx-f-{i:02d}-a",
                "venue": "hyperevm_kittenswap",
                "strategy": "DEX_ARB",
                "status": "REVERTED_COMPETED",
                "gross_profit_usd": D("0"),
                "gas_cost_usd": D("0.002"),
                "priority_bid_usd": D("0.001"),
                "gas_hype": D("0.00012"),
                "block_lag_ms": 280 + i,
                "timestamp_ms": step_now - 2_000,
            }
        ]
        if i % 3 == 2:
            step_txs.append({
                "tx_hash_redacted": f"tx-f-{i:02d}-b",
                "venue": "hyperevm_morpho",
                "strategy": "MORPHO_LIQ",
                "status": "LANDED_PROFIT",
                "gross_profit_usd": D("8.00") + D(i),
                "gas_cost_usd": D("0.005"),
                "priority_bid_usd": D("2.00"),
                "gas_hype": D("0.01"),
                "block_lag_ms": 210,
                "timestamp_ms": step_now - 1_000,
            })
        out.append({
            "now_ms": step_now,
            "wallet_state": {
                "gas_wallet_hype": D("1.50") - D("0.005") * i,
                "hype_price_usd": D("25.00"),
                "daily_gas_hype_spent": D("0.01") + D("0.005") * i,
                "using_big_blocks": False,
                "timestamp_ms": step_now - 500,
                "wallet_label": "hot_gas_01",
                "rpc_endpoint": "https://rpc.hyperliquid.xyz/evm",
            },
            "txs": step_txs,
        })
    return out


# --------------------------------------------------------------------------- 1. Lane A invariants & imports


def test_lane_a_invariants():
    assert zco.PAPER_SHADOW_ONLY is True
    assert zco.LIVE_ORDER_CAPABLE is False
    assert zco.THREE_PLANE_ISOLATED is True
    assert zco.SCHEMA == "apex.zero_capital_orchestrator.v1"


def test_no_live_or_network_imports():
    tree = ast.parse((ROOT / "apex" / "zero_capital_orchestrator.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    forbidden = (
        "apex.live", "apex.desk.execution", "apex.fund.ledger", "apex.ratelimit",
        "apex.risk_guardrails", "apex.fsutil", "requests", "httpx", "aiohttp",
        "urllib", "socket", "http", "websocket", "ccxt", "web3", "eth_account",
        "solana", "solders", "time", "datetime",
    )
    assert not [n for n in names if n.startswith(forbidden)]


def test_valid_strategies_and_statuses_exact():
    assert zco.VALID_STRATEGIES == frozenset({
        "DEX_ARB", "WOOFI_ARB", "MORPHO_LIQ", "HYPERLEND_LIQ", "OEV_BID", "SOLANA_JITO",
    })
    assert zco.VALID_STATUSES == frozenset({
        "LANDED_PROFIT", "REVERTED_COMPETED", "TIMEOUT_STUCK", "AMBIGUOUS_SEND", "NONCE_COLLISION",
    })
    assert zco.HARD_HALT_STATUSES == frozenset({"TIMEOUT_STUCK", "AMBIGUOUS_SEND", "NONCE_COLLISION"})


# --------------------------------------------------------------------------- 2. Rolling revert budget & hard halts


def test_survives_five_consecutive_cheap_competitive_reverts():
    reverts = [cheap_revert(i, gas_usd=D("0.002"), bid_usd=D("0")) for i in range(5)]
    res = zco.evaluate_rolling_breaker(reverts, wallet(), cfg(), now_ms=NOW)
    assert res.state == "RUNNING"
    assert res.can_broadcast is True
    assert res.halt_recommended is False
    assert res.cooldown_recommended is False
    assert res.consecutive_reverts == 5
    assert res.max_consecutive_reverts_in_window == 5
    assert res.rolling_revert_gas_usd == D("0.010")
    assert res.rolling_net_pnl_usd == D("-0.010")
    assert res.hard_halt_triggers == ()
    assert res.rolling_triggers == ()


def test_survives_96pct_competitive_revert_rate_within_budget():
    reverts = [cheap_revert(i, gas_usd=D("0.002"), bid_usd=D("0")) for i in range(24)]
    winner = tx(
        tx_hash_redacted="tx-win-025",
        strategy="MORPHO_LIQ",
        venue="hyperevm_morpho",
        gross_profit_usd=D("12.00"),
        gas_cost_usd=D("0.005"),
        priority_bid_usd=D("3.00"),
        gas_hype=D("0.1202"),
        timestamp_ms=NOW - 500,
    )
    res = zco.evaluate_rolling_breaker(reverts + [winner], wallet(), cfg(), now_ms=NOW)
    assert res.state == "RUNNING"
    assert res.can_broadcast is True
    assert res.window_tx_count == 25
    assert res.reverted_competed_count == 24
    assert res.landed_count == 1
    assert res.consecutive_reverts == 0
    assert res.max_consecutive_reverts_in_window == 24
    assert res.rolling_revert_gas_usd == D("0.048")
    assert res.rolling_net_pnl_usd == D("8.947")


def test_exact_boundary_revert_gas_and_loss_stays_running():
    reverts = [cheap_revert(i, gas_usd=D("1.00"), bid_usd=D("0")) for i in range(5)]
    res = zco.evaluate_rolling_breaker(reverts, wallet(), cfg(max_rolling_revert_gas_usd=D("5.00")), now_ms=NOW)
    assert res.rolling_revert_gas_usd == D("5.00")
    assert res.state == "RUNNING"
    assert res.can_broadcast is True
    assert "ROLLING_REVERT_GAS_APPROACHING_CAP" in res.warnings


def test_revert_gas_breach_while_profitable_trips_cooldown_degraded():
    winner = tx(gross_profit_usd=D("25.00"), gas_cost_usd=D("0.01"), priority_bid_usd=D("2.00"),
                gas_hype=D("0.08"), timestamp_ms=NOW - 20_000)
    reverts = [cheap_revert(i, gas_usd=D("0.50"), bid_usd=D("0.60"), gas_hype=D("0.04")) for i in range(5)]
    res = zco.evaluate_rolling_breaker([winner] + reverts, wallet(), cfg(max_rolling_revert_gas_usd=D("5.00")), now_ms=NOW)
    assert res.rolling_revert_gas_usd == D("5.50")
    assert res.rolling_net_pnl_usd == D("17.49")
    assert res.state == "COOLDOWN_DEGRADED"
    assert res.can_broadcast is False
    assert res.cooldown_recommended is True
    assert res.halt_recommended is False
    assert res.recommended_action == "COOLDOWN_RECALIBRATE_BIDS"
    assert "ROLLING_REVERT_GAS_EXCEEDED" in res.rolling_triggers


def test_revert_gas_breach_while_unprofitable_trips_halt_budget_exhausted():
    reverts = [cheap_revert(i, gas_usd=D("1.00"), bid_usd=D("0.10"), gas_hype=D("0.04")) for i in range(5)]
    res = zco.evaluate_rolling_breaker(reverts, wallet(), cfg(max_rolling_revert_gas_usd=D("5.00")), now_ms=NOW)
    assert res.rolling_revert_gas_usd == D("5.50")
    assert res.rolling_net_pnl_usd == D("-5.50")
    assert res.state == "HALT_BUDGET_EXHAUSTED"
    assert res.can_broadcast is False
    assert res.halt_recommended is True
    assert res.recommended_action == "HALT_BUDGET_EXHAUSTED"


def test_rolling_net_loss_breach_trips_halt_budget_exhausted_even_without_revert_cap():
    bad_landed = tx(
        gross_profit_usd=D("1.00"),
        gas_cost_usd=D("0.50"),
        priority_bid_usd=D("12.00"),
        gas_hype=D("0.10"),
        timestamp_ms=NOW - 2_000,
    )
    res = zco.evaluate_rolling_breaker([bad_landed], wallet(), cfg(max_rolling_loss_usd=D("10.00")), now_ms=NOW)
    assert res.rolling_revert_gas_usd == D("0")
    assert res.rolling_net_pnl_usd == D("-11.50")
    assert res.state == "HALT_BUDGET_EXHAUSTED"
    assert res.halt_recommended is True
    assert "ROLLING_NET_LOSS_EXCEEDED" in res.rolling_triggers


@pytest.mark.parametrize("bad_status,expected_trigger", [
    ("TIMEOUT_STUCK", "HARD_TIMEOUT_STUCK"),
    ("AMBIGUOUS_SEND", "HARD_AMBIGUOUS_SEND"),
    ("NONCE_COLLISION", "HARD_NONCE_COLLISION"),
])
def test_hard_fault_statuses_instant_halt_even_when_deeply_profitable(bad_status, expected_trigger):
    huge_win = tx(gross_profit_usd=D("5000.00"), gas_cost_usd=D("0.01"), priority_bid_usd=D("1.00"),
                  gas_hype=D("0.04"), timestamp_ms=NOW - 3_000)
    fault = tx(
        tx_hash_redacted="tx-fault",
        status=bad_status,
        gross_profit_usd=D("0"),
        gas_cost_usd=D("0.001"),
        priority_bid_usd=D("0"),
        gas_hype=D("0.00004"),
        timestamp_ms=NOW - 1_000,
    )
    res = zco.evaluate_rolling_breaker([huge_win, fault], wallet(), cfg(), now_ms=NOW)
    assert res.state == "HALT_HARD_SAFETY"
    assert res.can_broadcast is False
    assert res.halt_recommended is True
    assert res.recommended_action == "HALT_IMMEDIATE"
    assert expected_trigger in res.hard_halt_triggers
    assert res.hard_fault_tx_count == 1


def test_using_big_blocks_true_instant_halt():
    res = zco.evaluate_rolling_breaker([tx()], wallet(using_big_blocks=True), cfg(), now_ms=NOW)
    assert res.state == "HALT_HARD_SAFETY"
    assert res.can_broadcast is False
    assert res.halt_recommended is True
    assert "HARD_BIG_BLOCKS_ENABLED" in res.hard_halt_triggers


def test_low_gas_floor_instant_halt():
    res = zco.evaluate_rolling_breaker(
        [],
        wallet(gas_wallet_hype=D("0.199999")),
        cfg(min_gas_floor_hype=D("0.20")),
        now_ms=NOW,
    )
    assert res.state == "HALT_HARD_SAFETY"
    assert res.can_broadcast is False
    assert "HARD_LOW_GAS_FLOOR" in res.hard_halt_triggers


def test_gas_at_exact_floor_warns_without_hard_halt():
    res = zco.evaluate_rolling_breaker(
        [],
        wallet(gas_wallet_hype=D("0.20")),
        cfg(min_gas_floor_hype=D("0.20")),
        now_ms=NOW,
    )
    assert res.state == "RUNNING"
    assert "GAS_WALLET_AT_FLOOR" in res.warnings


def test_daily_gas_cap_reached_instant_halt():
    res = zco.evaluate_rolling_breaker(
        [],
        wallet(daily_gas_hype_spent=D("0.50")),
        cfg(max_daily_gas_hype=D("0.50")),
        now_ms=NOW,
    )
    assert res.state == "HALT_HARD_SAFETY"
    assert res.daily_gas_hype_remaining == D("0")
    assert "HARD_DAILY_GAS_CAP" in res.hard_halt_triggers


def test_same_day_tx_gas_cannot_bypass_stale_daily_counter():
    midday_now = NOW + 60_000  # 00:01:00 UTC (same UTC day as midday_now - 10_000)
    heavy = tx(gas_hype=D("0.55"), timestamp_ms=midday_now - 10_000)
    res = zco.evaluate_rolling_breaker(
        [heavy],
        wallet(daily_gas_hype_spent=D("0.01"), timestamp_ms=midday_now - 1_000),
        cfg(max_daily_gas_hype=D("0.50")),
        now_ms=midday_now,
    )
    assert res.state == "HALT_HARD_SAFETY"
    assert res.effective_daily_gas_hype_spent == D("0.55")
    assert "HARD_DAILY_GAS_CAP" in res.hard_halt_triggers


def test_previous_utc_day_tx_gas_does_not_charge_new_utc_day_cap():
    # NOW is exact 00:00:00 UTC; NOW - 10_000 is 23:59:50 UTC of the previous day
    prev_day = tx(gas_hype=D("0.55"), timestamp_ms=NOW - 10_000)
    res = zco.evaluate_rolling_breaker(
        [prev_day],
        wallet(daily_gas_hype_spent=D("0.01")),
        cfg(max_daily_gas_hype=D("0.50")),
        now_ms=NOW,
    )
    assert res.state == "RUNNING"
    assert res.effective_daily_gas_hype_spent == D("0.01")
    assert "HARD_DAILY_GAS_CAP" not in res.hard_halt_triggers


def test_expired_txs_outside_rolling_window_do_not_trip_breaker():
    old_fault = tx(
        tx_hash_redacted="tx-old-stuck",
        status="TIMEOUT_STUCK",
        gross_profit_usd=D("0"),
        gas_cost_usd=D("0.002"),
        priority_bid_usd=D("0"),
        gas_hype=D("0.0001"),
        timestamp_ms=NOW - 3_600_001,
    )
    res = zco.evaluate_rolling_breaker([old_fault], wallet(), cfg(rolling_window_s=3600), now_ms=NOW)
    assert res.state == "RUNNING"
    assert res.window_tx_count == 0
    assert res.hard_halt_triggers == ()


def test_multiple_hard_triggers_reported_together():
    fault = tx(status="AMBIGUOUS_SEND", gross_profit_usd=D("0"), gas_cost_usd=D("0.002"),
               priority_bid_usd=D("0"), gas_hype=D("0.0001"))
    res = zco.evaluate_rolling_breaker(
        [fault],
        wallet(gas_wallet_hype=D("0.10"), daily_gas_hype_spent=D("0.60"), using_big_blocks=True),
        cfg(),
        now_ms=NOW,
    )
    assert res.state == "HALT_HARD_SAFETY"
    assert set(res.hard_halt_triggers) == {
        "HARD_BIG_BLOCKS_ENABLED",
        "HARD_LOW_GAS_FLOOR",
        "HARD_DAILY_GAS_CAP",
        "HARD_AMBIGUOUS_SEND",
    }


def test_consecutive_reverts_uses_chronological_order_not_input_order():
    t_win = tx(tx_hash_redacted="tx-win", timestamp_ms=NOW - 5_000)
    t_rev_old = cheap_revert(1, age_ms=9_000)
    t_rev_new = cheap_revert(2, age_ms=2_000)
    # Deliberately out of chronological order
    res = zco.evaluate_rolling_breaker([t_rev_new, t_rev_old, t_win], wallet(), cfg(), now_ms=NOW)
    assert res.consecutive_reverts == 1
    assert res.max_consecutive_reverts_in_window == 1


def test_empty_tx_list_is_running_with_zero_metrics():
    res = zco.evaluate_rolling_breaker([], wallet(), cfg(), now_ms=NOW)
    assert res.state == "RUNNING"
    assert res.window_tx_count == 0
    assert res.rolling_revert_gas_usd == D("0")
    assert res.rolling_net_pnl_usd == D("0")


# --------------------------------------------------------------------------- 3. Exact attribution, runway & budget mismatch


def test_exact_usd_pnl_conservation_across_strategies_venues_and_totals():
    txs = [
        tx(tx_hash_redacted="t1", venue="hyperevm_kittenswap", strategy="DEX_ARB", status="LANDED_PROFIT",
           gross_profit_usd=D("10.123456"), gas_cost_usd=D("0.004321"), priority_bid_usd=D("2.500001"),
           gas_hype=D("0.10017288"), timestamp_ms=NOW - 20_000),
        cheap_revert(2, venue="hyperevm_kittenswap", strategy="DEX_ARB",
                     gas_usd=D("0.002111"), bid_usd=D("0.003222"), gas_hype=D("0.00021332")),
        tx(tx_hash_redacted="t3", venue="hyperevm_woofi", strategy="WOOFI_ARB", status="LANDED_PROFIT",
           gross_profit_usd=D("4.50"), gas_cost_usd=D("0.003"), priority_bid_usd=D("1.10"),
           gas_hype=D("0.04412"), timestamp_ms=NOW - 15_000),
        tx(tx_hash_redacted="t4", venue="hyperevm_morpho", strategy="MORPHO_LIQ", status="LANDED_PROFIT",
           gross_profit_usd=D("35.00"), gas_cost_usd=D("0.009"), priority_bid_usd=D("10.00"),
           gas_hype=D("0.40036"), timestamp_ms=NOW - 10_000),
        cheap_revert(5, venue="hyperevm_hyperlend", strategy="HYPERLEND_LIQ",
                     gas_usd=D("0.004"), bid_usd=D("0.05"), gas_hype=D("0.00216")),
        tx(tx_hash_redacted="t6", venue="hyperevm_oev", strategy="OEV_BID", status="LANDED_PROFIT",
           gross_profit_usd=D("15.00"), gas_cost_usd=D("0.006"), priority_bid_usd=D("4.50"),
           gas_hype=D("0.18024"), timestamp_ms=NOW - 5_000),
        tx(tx_hash_redacted="t7", venue="solana_jito", strategy="SOLANA_JITO", status="LANDED_PROFIT",
           gross_profit_usd=D("3.25"), gas_cost_usd=D("0.001"), priority_bid_usd=D("0.50"),
           gas_hype=D("0"), timestamp_ms=NOW - 2_000),
    ]
    report = zco.compute_zero_cap_attribution(txs, wallet(), cfg(), now_ms=NOW)
    assert report.conservation_ok is True
    tot = report.totals
    assert tot.gross_profit_usd == D("67.873456")
    assert tot.base_gas_usd == D("0.023321")
    assert tot.priority_bid_usd == D("18.600001")
    assert tot.revert_gas_usd == D("0.059333")
    assert tot.total_gas_spent_usd == tot.base_gas_usd + tot.priority_bid_usd + tot.revert_gas_usd
    assert tot.gross_profit_usd - tot.base_gas_usd - tot.priority_bid_usd - tot.revert_gas_usd == tot.net_profit_usd
    assert tot.net_profit_usd == D("49.190801")
    assert sum((b.net_profit_usd for b in report.by_strategy), D("0")) == tot.net_profit_usd
    assert sum((b.net_profit_usd for b in report.by_venue), D("0")) == tot.net_profit_usd
    assert sum((b.gross_profit_usd for b in report.by_strategy), D("0")) == tot.gross_profit_usd
    assert sum((b.revert_gas_usd for b in report.by_venue), D("0")) == tot.revert_gas_usd
    assert len(report.by_strategy) == 6
    assert len(report.by_venue) == 6


def test_win_rate_revert_rate_and_gas_roi_exact():
    txs = [
        tx(tx_hash_redacted="t1", gross_profit_usd=D("10.00"), gas_cost_usd=D("0.50"), priority_bid_usd=D("1.00")),
        cheap_revert(2, gas_usd=D("0.25"), bid_usd=D("0.25")),
    ]
    report = zco.compute_zero_cap_attribution(txs, wallet(), cfg(), now_ms=NOW)
    tot = report.totals
    assert tot.win_rate == D("0.5")
    assert tot.revert_rate == D("0.5")
    assert tot.total_gas_spent_usd == D("2.00")
    assert tot.net_profit_usd == D("8.00")
    assert tot.gas_roi == D("4")


def test_gas_roi_none_when_zero_gas_spent():
    free_tx = tx(gross_profit_usd=D("1.00"), gas_cost_usd=D("0"), priority_bid_usd=D("0"), gas_hype=D("0"))
    report = zco.compute_zero_cap_attribution([free_tx], wallet(), cfg(), now_ms=NOW)
    assert report.totals.gas_roi is None
    assert report.totals.net_profit_usd == D("1.00")


def test_gas_runway_hours_exact_math():
    # Usable = 1.20 - 0.20 = 1.00 HYPE; burned = 0.05 HYPE in 1h -> usable runway = 20h, gross = 24h
    t1 = tx(gas_hype=D("0.05"), gas_cost_usd=D("0.25"), priority_bid_usd=D("1.00"))
    report = zco.compute_zero_cap_attribution(
        [t1],
        wallet(gas_wallet_hype=D("1.20"), hype_price_usd=D("25.00")),
        cfg(rolling_window_s=3600, min_gas_floor_hype=D("0.20"), runway_warn_hours=D("24"), runway_crit_hours=D("6")),
        now_ms=NOW,
    )
    rw = report.runway
    assert rw.usable_gas_hype == D("1.00")
    assert rw.burn_rate_hype_per_hour == D("0.05")
    assert rw.usable_runway_hours == D("20")
    assert rw.gross_runway_hours == D("24")
    assert rw.runway_alert == "WARN_LOW_RUNWAY"


def test_gas_runway_critical_and_healthy_and_idle():
    # Critical (< 6h): usable = 0.20 HYPE, burn = 0.10 HYPE/hr -> 2h
    crit = zco.compute_zero_cap_attribution(
        [tx(gas_hype=D("0.10"))],
        wallet(gas_wallet_hype=D("0.40")),
        cfg(min_gas_floor_hype=D("0.20"), runway_crit_hours=D("6")),
        now_ms=NOW,
    )
    assert crit.runway.usable_runway_hours == D("2")
    assert crit.runway.runway_alert == "CRITICAL_LOW_RUNWAY"

    # Healthy (> 24h): usable = 1.80 HYPE, burn = 0.02 HYPE/hr -> 90h
    ok = zco.compute_zero_cap_attribution(
        [tx(gas_hype=D("0.02"))],
        wallet(gas_wallet_hype=D("2.00")),
        cfg(min_gas_floor_hype=D("0.20"), runway_warn_hours=D("24")),
        now_ms=NOW,
    )
    assert ok.runway.usable_runway_hours == D("90")
    assert ok.runway.runway_alert == "HEALTHY"

    # Idle (zero HYPE burn)
    idle = zco.compute_zero_cap_attribution([], wallet(gas_wallet_hype=D("1.50")), cfg(), now_ms=NOW)
    assert idle.runway.usable_runway_hours is None
    assert idle.runway.runway_alert == "IDLE_NO_BURN"


def test_gas_runway_scales_with_non_hourly_window():
    # 30-minute window burning 0.05 HYPE -> 0.10 HYPE/hr -> usable 1.00 HYPE => 10h
    report = zco.compute_zero_cap_attribution(
        [tx(gas_hype=D("0.05"), timestamp_ms=NOW - 5_000)],
        wallet(gas_wallet_hype=D("1.20")),
        cfg(rolling_window_s=1800, min_gas_floor_hype=D("0.20")),
        now_ms=NOW,
    )
    assert report.runway.window_hours == D("0.5")
    assert report.runway.burn_rate_hype_per_hour == D("0.10")
    assert report.runway.usable_runway_hours == D("10")


def test_budget_mismatch_detected_on_default_hyperevm_config():
    # Default: 0.50 HYPE * $25 = $12.50 < $250 priority budget -> shortfall $237.50
    report = zco.compute_zero_cap_attribution([], wallet(hype_price_usd=D("25.00")), cfg(), now_ms=NOW)
    bc = report.budget_check
    assert bc.daily_gas_budget_usd == D("12.50")
    assert bc.mismatch_detected is True
    assert bc.shortfall_usd == D("237.50")
    assert bc.recommended_min_daily_gas_hype == D("10")
    assert bc.per_tx_cap_exceeds_daily_gas_usd is True
    assert bc.effective_daily_spend_cap_usd == D("12.50")


def test_budget_mismatch_clear_when_hype_budget_covers_priority_cap():
    report = zco.compute_zero_cap_attribution(
        [],
        wallet(gas_wallet_hype=D("15.0"), hype_price_usd=D("25.00")),
        cfg(max_daily_gas_hype=D("10.0"), daily_priority_budget_usd=D("250.00"), max_priority_spend_per_tx_usd=D("50.00")),
        now_ms=NOW,
    )
    bc = report.budget_check
    assert bc.mismatch_detected is False
    assert bc.shortfall_usd == D("0")
    assert bc.per_tx_cap_exceeds_daily_gas_usd is False
    assert bc.usable_wallet_covers_daily_gas_budget is True
    assert bc.effective_daily_spend_cap_usd == D("250.00")


def test_priority_bid_calibration_steps_up_when_competed_and_profitable():
    reverts = [cheap_revert(i, gas_usd=D("0.002"), bid_usd=D("0")) for i in range(8)]
    winners = [tx(tx_hash_redacted=f"w{i}", gross_profit_usd=D("10.00"), gas_cost_usd=D("0.01"),
                  priority_bid_usd=D("2.00"), timestamp_ms=NOW - 1_000 - i) for i in range(2)]
    report = zco.compute_zero_cap_attribution(reverts + winners, wallet(), cfg(), now_ms=NOW)
    cal = report.bid_calibration
    assert cal.rationale == "COMPETED_PROFITABLE_STEP_UP"
    assert cal.recommended_bid_share == D("0.35")
    assert cal.recommended_bid_share <= D("0.50")


def test_priority_bid_calibration_steps_down_when_negative_ev():
    reverts = [cheap_revert(i, gas_usd=D("0.50"), bid_usd=D("0.50")) for i in range(4)]
    report = zco.compute_zero_cap_attribution(reverts, wallet(), cfg(), now_ms=NOW)
    assert report.bid_calibration.rationale == "NEGATIVE_EV_STEP_DOWN"
    assert report.bid_calibration.recommended_bid_share == D("0.25")


def test_priority_bid_share_never_exceeds_hard_half_cap():
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([], wallet(), cfg(max_priority_bid_share=D("0.51")), now_ms=NOW)
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([], wallet(), cfg(target_priority_bid_share=D("0.55")), now_ms=NOW)


def test_isolated_60_digit_decimal_context_ignores_ambient_low_precision():
    expected = zco.compute_zero_cap_attribution([tx()], wallet(), cfg(), now_ms=NOW)
    with localcontext() as ctx:
        ctx.prec = 4
        actual = zco.compute_zero_cap_attribution([tx()], wallet(), cfg(), now_ms=NOW)
    assert actual == expected


# --------------------------------------------------------------------------- 4. Fail-closed validation (stale, NaN, Inf, bool, PII)


def test_stale_and_future_wallet_telemetry_fails_closed():
    with pytest.raises(zco.StaleTelemetryError):
        zco.evaluate_rolling_breaker([], wallet(timestamp_ms=NOW - 60_001), cfg(max_telemetry_age_ms=60_000), now_ms=NOW)
    with pytest.raises(zco.StaleTelemetryError):
        zco.evaluate_rolling_breaker([], wallet(timestamp_ms=NOW + 1), cfg(), now_ms=NOW)


def test_future_tx_timestamp_fails_closed():
    with pytest.raises(zco.StaleTelemetryError):
        zco.evaluate_rolling_breaker([tx(timestamp_ms=NOW + 1)], wallet(), cfg(), now_ms=NOW)


@pytest.mark.parametrize("field,bad_val", [
    ("gas_wallet_hype", float("nan")),
    ("gas_wallet_hype", D("NaN")),
    ("gas_wallet_hype", float("inf")),
    ("gas_wallet_hype", D("-Infinity")),
    ("gas_wallet_hype", True),
    ("gas_wallet_hype", D("-0.01")),
    ("hype_price_usd", D("0")),
    ("hype_price_usd", float("nan")),
    ("hype_price_usd", False),
    ("daily_gas_hype_spent", D("-1")),
    ("daily_gas_hype_spent", "Infinity"),
    ("using_big_blocks", 1),
    ("using_big_blocks", "false"),
    ("timestamp_ms", True),
    ("timestamp_ms", -1),
])
def test_wallet_invalid_values_fail_closed(field, bad_val):
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([], wallet(**{field: bad_val}), cfg(), now_ms=NOW)


@pytest.mark.parametrize("field,bad_val", [
    ("gross_profit_usd", float("nan")),
    ("gross_profit_usd", D("Infinity")),
    ("gross_profit_usd", True),
    ("gross_profit_usd", D("-0.01")),
    ("gas_cost_usd", float("-inf")),
    ("gas_cost_usd", D("-0.001")),
    ("gas_cost_usd", False),
    ("priority_bid_usd", "NaN"),
    ("priority_bid_usd", D("-1")),
    ("gas_hype", None),
    ("gas_hype", D("-0.0001")),
    ("block_lag_ms", -1),
    ("block_lag_ms", True),
    ("strategy", "UNKNOWN_STRAT"),
    ("status", "UNKNOWN_STATUS"),
    ("venue", "bad venue with spaces!"),
    ("tx_hash_redacted", ""),
])
def test_tx_invalid_values_fail_closed(field, bad_val):
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([tx(**{field: bad_val})], wallet(), cfg(), now_ms=NOW)


@pytest.mark.parametrize("bad_status", ["REVERTED_COMPETED", "TIMEOUT_STUCK", "AMBIGUOUS_SEND", "NONCE_COLLISION"])
def test_non_landed_tx_with_positive_gross_profit_rejected(bad_status):
    with pytest.raises(ValueError, match="gross_profit_usd"):
        zco.evaluate_rolling_breaker([tx(status=bad_status, gross_profit_usd=D("1.00"))], wallet(), cfg(), now_ms=NOW)


@pytest.mark.parametrize("bad_now", [True, False, -1, "1798675200000", 1.5, None])
def test_invalid_now_ms_rejected(bad_now):
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([], wallet(), cfg(), now_ms=bad_now)


@pytest.mark.parametrize("field,bad_val", [
    ("rolling_window_s", 59),
    ("rolling_window_s", 86_401),
    ("rolling_window_s", True),
    ("max_rolling_revert_gas_usd", D("0")),
    ("max_rolling_loss_usd", D("-5")),
    ("warn_utilization_ratio", D("1.0")),
    ("warn_utilization_ratio", D("0.0")),
    ("min_gas_floor_hype", D("-0.1")),
    ("max_daily_gas_hype", D("0")),
    ("runway_crit_hours", D("24")),
    ("min_priority_bid_share", D("0.40")),
])
def test_invalid_config_rejected(field, bad_val):
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([], wallet(), cfg(**{field: bad_val}), now_ms=NOW)


def test_dataclass_replace_does_not_bypass_validation():
    with pytest.raises(ValueError):
        zco.evaluate_rolling_breaker([replace(tx(), gas_cost_usd=D("NaN"))], wallet(), cfg(), now_ms=NOW)


# --------------------------------------------------------------------------- 5. Zero-trust redaction, RPC scrubbing & forbidden keys


def test_mask_addresses_and_redact_tx_hash():
    assert zco.mask_addresses(f"addr={ADDRESS}") == "addr=0xAbAb...AbAb"
    assert ADDRESS not in zco.mask_addresses(ADDRESS)
    redacted = zco.redact_tx_hash(RAW_TX_HASH)
    assert redacted == "0x1a2b3c...3c4d"
    assert RAW_TX_HASH not in redacted


@pytest.mark.parametrize("raw_url,secret_fragment", [
    ("https://hyperliquid-mainnet.g.alchemy.com/v2/AbCdEfGhIjKlMnOpQrStUvWxYz123456", "AbCdEfGhIjKlMnOpQrStUvWxYz123456"),
    ("https://mainnet.helius-rpc.com/?api-key=12345678-abcd-ef01-2345-6789abcdef01", "12345678-abcd-ef01-2345-6789abcdef01"),
    ("wss://hyperevm-mainnet.quiknode.pro/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4/", "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"),
    ("https://opsuser:supersecretpass@rpc.chainstack.example/evm?token=xyz999", "supersecretpass"),
    ("https://rpc.example.com/v3/myCustomProjectKey123?auth=secret123#fragToken", "myCustomProjectKey123"),
])
def test_scrub_rpc_url_strips_all_secret_forms(raw_url, secret_fragment):
    scrubbed = zco.scrub_rpc_url(raw_url)
    assert secret_fragment not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_scrub_rpc_url_preserves_clean_public_urls():
    assert zco.scrub_rpc_url("https://rpc.hyperliquid.xyz/evm") == "https://rpc.hyperliquid.xyz/evm"
    assert zco.scrub_rpc_url("https://rpc.hyperlend.finance") == "https://rpc.hyperlend.finance"
    assert zco.scrub_rpc_url("") == ""


@pytest.mark.parametrize("bad_key", [
    "private_key",
    "APEX_DEPLOYER_KEY",
    "HL_MAINNET_AGENT_KEY",
    "api_secret",
    "seed_phrase",
    "mnemonic",
    "customer_id",
    "wallet_address",
    "user_orders",
    "cloid",
    "authorization",
])
def test_forbidden_keys_refused_three_plane_isolation(bad_key):
    bad_tx = {**asdict(tx()), bad_key: "secret-or-pii"}
    with pytest.raises(zco.ThreePlaneIsolationError):
        zco.evaluate_rolling_breaker([bad_tx], wallet(), cfg(), now_ms=NOW)
    bad_wallet = {**asdict(wallet()), bad_key: "secret-or-pii"}
    with pytest.raises(zco.ThreePlaneIsolationError):
        zco.build_zero_capital_snapshot([], bad_wallet, cfg(), now_ms=NOW)


def test_snapshot_masks_addresses_tx_hashes_and_rpc_keys():
    dirty_url = "https://rpc.quiknode.example/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4/?api-key=secret_token_99999"
    snap = zco.build_zero_capital_snapshot(
        [tx(tx_hash_redacted=RAW_TX_HASH, venue=ADDRESS)],
        wallet(wallet_label=f"hot_{ADDRESS}", rpc_endpoint=dirty_url),
        cfg(),
        now_ms=NOW,
    )
    serialized = json.dumps(snap)
    assert ADDRESS not in serialized
    assert RAW_TX_HASH not in serialized
    assert "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4" not in serialized
    assert "secret_token_99999" not in serialized
    assert "0xAbAb...AbAb" in snap["wallet_telemetry"]["wallet_label"]
    assert "[REDACTED]" in snap["wallet_telemetry"]["rpc_endpoint_scrubbed"]


# --------------------------------------------------------------------------- 6. Snapshot & tamper detection


def test_snapshot_verifies_deterministic_and_float_free():
    first = zco.build_zero_capital_snapshot([cheap_revert(1), tx()], wallet(), cfg(), now_ms=NOW)
    second = zco.build_zero_capital_snapshot([cheap_revert(1), tx()], wallet(), cfg(), now_ms=NOW)
    assert first == second
    assert zco.verify_zero_capital_snapshot(first) is True
    assert zco.verify_zero_capital_snapshot(json.loads(json.dumps(first))) is True
    assert first["schema"] == zco.SCHEMA
    assert first["paper_shadow_only"] is True
    assert first["live_order_capable"] is False
    assert first["three_plane_isolated"] is True
    assert first["summary"]["conservation_ok"] is True
    assert "BUDGET_MISMATCH_DAILY_GAS_BELOW_PRIORITY_CAP" in first["warnings"]

    def assert_no_floats(obj):
        assert not isinstance(obj, float)
        if isinstance(obj, dict):
            for v in obj.values():
                assert_no_floats(v)
        elif isinstance(obj, list):
            for v in obj:
                assert_no_floats(v)

    assert_no_floats(json.loads(json.dumps(first)))


@pytest.mark.parametrize("mutate", [
    lambda s: s["summary"].__setitem__("breaker_state", "RUNNING_FORGED"),
    lambda s: s["summary"].__setitem__("net_profit_usd", "999999"),
    lambda s: s["breaker"].__setitem__("can_broadcast", False),
    lambda s: s["attribution"]["totals"].__setitem__("revert_gas_usd", "0.01"),
    lambda s: s.__setitem__("live_order_capable", True),
    lambda s: s.__setitem__("paper_shadow_only", False),
    lambda s: s.__setitem__("three_plane_isolated", False),
    lambda s: s.__setitem__("schema", "apex.zero_capital_orchestrator.v0"),
    lambda s: s["warnings"].append("INJECTED"),
    lambda s: s.__setitem__("content_sha256", "0" * 64),
    lambda s: s.__setitem__("content_sha256", "not-hex"),
    lambda s: s.pop("content_sha256"),
])
def test_snapshot_tamper_detected(mutate):
    snap = json.loads(json.dumps(zco.build_zero_capital_snapshot([tx()], wallet(), cfg(), now_ms=NOW)))
    mutate(snap)
    assert zco.verify_zero_capital_snapshot(snap) is False


@pytest.mark.parametrize("bad_snap", [None, [], "snap", 42, {}])
def test_verify_rejects_non_snapshot_objects(bad_snap):
    assert zco.verify_zero_capital_snapshot(bad_snap) is False


# --------------------------------------------------------------------------- 7. Causal replay proof & lookahead negative control


def test_digest_series_passes_prove_causality():
    frames = sample_frames(12)
    digests = zco.zero_cap_digest_series(frames, cfg())
    assert len(digests) == len(frames)
    assert all(d > 0 for d in digests)
    proof = prove_causality(lambda rows: zco.zero_cap_digest_series(rows, cfg()), frames, seed=19)
    assert proof["passed"] is True, proof
    assert proof["offending_index"] is None
    assert len(proof["prefix_sha256"]) == len(frames) - 1


def test_future_profit_lookahead_negative_control_fails_causality():
    frames = sample_frames(10)

    def leaky_future_profit_series(rows):
        # Negative control: deliberately leaks future gross profit into earlier frame digests
        base = zco.zero_cap_digest_series(rows, cfg())
        out = []
        for i, d in enumerate(base):
            future_profit = D("0")
            for later in rows[i + 1:]:
                if isinstance(later, dict):
                    for item in later.get("txs", ()):
                        if isinstance(item, dict):
                            gp = item.get("gross_profit_usd", 0)
                            if isinstance(gp, (int, D)) and not isinstance(gp, bool):
                                future_profit += D(gp)
            out.append(d + int(future_profit * 1000))
        return out

    proof = prove_causality(leaky_future_profit_series, frames, seed=19)
    assert proof["passed"] is False
    assert proof["offending_index"] is not None


def test_digest_series_invalid_or_out_of_order_frame_emits_zero_preserving_prefix():
    frames = sample_frames(6)
    clean = zco.zero_cap_digest_series(frames, cfg())

    corrupt = list(frames)
    corrupt[3] = {
        **frames[3],
        "wallet_state": {**frames[3]["wallet_state"], "gas_wallet_hype": D("NaN")},
    }
    observed_corrupt = zco.zero_cap_digest_series(corrupt, cfg())
    assert observed_corrupt[3] == 0
    assert observed_corrupt[:3] == clean[:3]

    out_of_order = list(frames)
    out_of_order[4] = {**frames[4], "now_ms": NOW - 1}
    observed_ooo = zco.zero_cap_digest_series(out_of_order, cfg())
    assert observed_ooo[4] == 0
    assert observed_ooo[:4] == clean[:4]


def test_digest_series_still_refuses_forbidden_keys():
    frames = sample_frames(3)
    frames[1] = {**frames[1], "private_key": "never-allowed"}
    with pytest.raises(zco.ThreePlaneIsolationError):
        zco.zero_cap_digest_series(frames, cfg())


# --------------------------------------------------------------------------- 8. Atomic CLI


def test_cli_offline_sample_subprocess_atomic_output(tmp_path):
    out = tmp_path / "nested" / "zero_capital_orchestrator.json"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.zero_capital_orchestrator",
            "--offline-sample",
            "--out",
            str(out),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    snap = json.loads(out.read_text(encoding="ascii"))
    assert zco.verify_zero_capital_snapshot(snap) is True
    assert snap["summary"]["breaker_state"] == "RUNNING"
    assert snap["summary"]["conservation_ok"] is True
    assert snap["summary"]["budget_mismatch_detected"] is True
    assert "SAMPLE_KEY_REDACTED_TEST" not in out.read_text(encoding="ascii")
    assert "SAMPLE_QUERY_TOKEN" not in out.read_text(encoding="ascii")
    stdout_summary = json.loads(proc.stdout)
    assert stdout_summary["content_sha256"] == snap["content_sha256"]
    assert [p.name for p in out.parent.iterdir()] == ["zero_capital_orchestrator.json"]


def test_cli_requires_offline_sample_flag(tmp_path):
    with pytest.raises(SystemExit):
        zco.main(["--out", str(tmp_path / "x.json")])


def test_cli_overwrites_existing_file_atomically(tmp_path, capsys):
    out = tmp_path / "orch.json"
    out.write_text("stale-old", encoding="ascii")
    assert zco.main(["--offline-sample", "--out", str(out)]) == 0
    capsys.readouterr()
    assert zco.verify_zero_capital_snapshot(json.loads(out.read_text(encoding="ascii")))
    assert [p.name for p in tmp_path.iterdir()] == ["orch.json"]


def test_atomic_write_failure_preserves_original_and_cleans_temp(tmp_path, monkeypatch):
    out = tmp_path / "orch.json"
    out.write_text("original-intact", encoding="ascii")

    def boom(*_args, **_kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(zco.os, "replace", boom)
    with pytest.raises(OSError):
        zco._atomic_write(out, b"replacement")
    assert out.read_text(encoding="ascii") == "original-intact"
    assert [p.name for p in tmp_path.iterdir()] == ["orch.json"]
