"""Offline deterministic test suite for apex/ops_reconcile.py.

Verifies:
1. Clean 3-way multi-venue position match (status="OK", 0 breaks, HIP-3 colon symbols, dust tolerance).
2. Legitimate SentJournal in-flight intents (full fill, partial fill, unlanded, raw stream folding,
   live SentJournal integration, overshoot, opposite-side surprise, terminal exclusion, stale cutoff).
3. Real position drift escalation: WARN vs single-symbol CRITICAL vs portfolio aggregate CRITICAL
   vs unpriced drift CRITICAL.
4. Orders & fills: orphan exchange orders (unknown/missing/terminal cloids), missing fills
   (exchange-only, internal-only, attribute mismatch), duplicate fill IDs, and fee-tier overcharges.
5. Multi-venue funding reconciliation (BREAK_FUNDING_MISMATCH).
6. Shadow-vs-live slippage blowout detection (buy & sell adverse slippage, price improvement, VWAP partials).
7. Exact zero-residual 8-component PnL attribution identity + deliberate residual injection detection.
8. Unified run_full_reconciliation report, executive summary, and permutation-invariant determinism.
9. Strict JSON safety (allow_nan=False) and non-finite/bool input rejection.
10. AST pure-stdlib, zero-network, zero-disk-I/O, zero-wall-clock static audit.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re
import sys

import pytest

from apex.desk.venue_spine import SentJournal, encode_client_id
from apex.ops_reconcile import (
    BREAK_DUPLICATE_FILL,
    BREAK_FEE_OVERCHARGE,
    BREAK_FUNDING_MISMATCH,
    BREAK_MISSING_FILL,
    BREAK_ORPHAN_EXCHANGE_ORDER,
    BREAK_PNL_RESIDUAL,
    BREAK_POSITION_DRIFT,
    BREAK_SHADOW_SLIPPAGE_BLOWOUT,
    PnlComponents,
    ReconcileBreak,
    ReconcileReport,
    SEVERITY_CRITICAL,
    SEVERITY_OK,
    SEVERITY_WARN,
    attribute_pnl_waterfall,
    fold_sent_journal_records,
    reconcile_funding,
    reconcile_orders_and_fills,
    reconcile_positions,
    reconcile_shadow_vs_live,
    run_full_reconciliation,
)

MODULE_PATH = Path(__file__).resolve().parents[1] / "apex" / "ops_reconcile.py"


def _assert_strict_json(report: ReconcileReport) -> dict:
    payload = report.to_dict()
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    reparsed = json.loads(encoded)
    assert reparsed["section"] == report.section
    assert reparsed["status"] == report.status
    assert report.to_json(indent=None) == encoded
    return reparsed


# ---------------------------------------------------------------------------
# 1. Clean 3-Way Position Match
# ---------------------------------------------------------------------------


def test_clean_three_way_position_match_multi_venue() -> None:
    internal = {
        ("hyperliquid", "BTC"): 0.75,
        ("hyperliquid", "xyz:NVDA"): -20.0,
        ("binance", "ETH"): 12.5,
        ("bybit", "SOL"): -100.0,
    }
    # Tiny float/lot dust within qty_tol=1e-6 on BTC; sub-USD tol ($12 <= $25) on SOL
    exchange = {
        ("hyperliquid", "BTC"): 0.7500004,
        ("hyperliquid", "xyz:NVDA"): -20.0,
        ("binance", "ETH"): 12.5,
        ("bybit", "SOL"): -100.08,
    }
    marks = {
        ("hyperliquid", "BTC"): 95_000.0,
        ("hyperliquid", "xyz:NVDA"): 140.0,
        ("binance", "ETH"): 3_200.0,
        ("bybit", "SOL"): 150.0,  # 0.08 * 150 = $12 <= $25 usd_tol
    }
    rep = reconcile_positions(internal, exchange, marks, pending_journal_intents=[])
    assert rep.status == SEVERITY_OK
    assert rep.is_clean
    assert not rep.halt_recommended
    assert rep.break_count == 0
    assert rep.metrics["positions_checked"] == 4
    assert rep.metrics["matched_count"] == 3
    assert rep.metrics["within_usd_tol_count"] == 1
    assert math.isclose(rep.metrics["aggregate_unexplained_usd"], 12.0, abs_tol=1e-9)
    # Builder symbol with colon is preserved intact
    symbols = {(r["venue"], r["symbol"]) for r in rep.metrics["positions"]}
    assert ("hyperliquid", "xyz:NVDA") in symbols
    _assert_strict_json(rep)


def test_nested_dict_and_symbol_fallback_mark_prices() -> None:
    internal = {"hyperliquid": {"BTC": 1.0}, "binance": {"BTC": -1.0}}
    exchange = {"hyperliquid": {"BTC": 1.0}, "binance": {"BTC": -1.0}}
    marks = {"BTC": 100_000.0}
    rep = reconcile_positions(internal, exchange, marks)
    assert rep.status == SEVERITY_OK
    assert rep.break_count == 0
    assert rep.metrics["matched_count"] == 2
    _assert_strict_json(rep)


# ---------------------------------------------------------------------------
# 2. Legitimate In-Flight SentJournal Intents (No False Alarm)
# ---------------------------------------------------------------------------


def test_inflight_sent_journal_intents_full_partial_and_unlanded() -> None:
    internal = {
        ("hyperliquid", "BTC"): 1.0,
        ("binance", "ETH"): 5.0,
        ("okx", "SOL"): 0.0,
    }
    exchange = {
        ("hyperliquid", "BTC"): 1.5,   # +0.5 buy fully landed on exchange
        ("binance", "ETH"): 3.2,       # -1.8 partial fill of a -3.0 sell intent
        ("okx", "SOL"): 0.0,           # +10.0 buy intent not yet landed on exchange
    }
    marks = {"BTC": 90_000.0, "ETH": 3_000.0, "SOL": 200.0}
    intents = [
        {"venue": "hyperliquid", "client_id": "0x1111", "coin": "BTC", "side": "buy", "qty": 0.5, "status": "intent"},
        {"venue": "binance", "client_id": "apx-2222", "coin": "ETH", "side": "sell", "qty": 3.0, "status": "unknown"},
        {"venue": "okx", "client_id": "apx3333", "coin": "SOL", "side": "buy", "qty": 10.0, "status": "intent"},
    ]
    rep = reconcile_positions(internal, exchange, marks, pending_journal_intents=intents)
    assert rep.status == SEVERITY_OK
    assert rep.is_clean
    assert rep.break_count == 0
    assert rep.metrics["inflight_explained_count"] == 2
    assert rep.metrics["matched_count"] == 1
    assert math.isclose(rep.metrics["aggregate_unexplained_usd"], 0.0, abs_tol=1e-12)
    assert math.isclose(rep.metrics["aggregate_explained_usd"], 0.5 * 90_000.0 + 1.8 * 3_000.0, abs_tol=1e-9)
    _assert_strict_json(rep)


def test_sent_journal_integration_and_raw_unknown_folding(tmp_path: Path) -> None:
    """Real SentJournal from apex.desk.venue_spine works end-to-end including timeout->unknown folding."""
    journal = SentJournal(tmp_path / "sent.jsonl")
    cid_btc = encode_client_id("hyperliquid", "2026-11-22T15", "BTC", "open")
    cid_eth = encode_client_id("binance", "2026-11-22T15", "ETH", "open")

    rec_btc_intent = journal.record_intent("hyperliquid", cid_btc, "BTC", "buy", 0.25, reduce_only=False, now_ms=1000)
    rec_eth_intent = journal.record_intent("binance", cid_eth, "ETH", "sell", 2.0, reduce_only=False, now_ms=1010)
    # Simulate timeout-after-accept on ETH (record_outcome omits coin/side/qty)
    rec_eth_unknown = journal.record_outcome("binance", cid_eth, "unknown", detail="TimeoutError", now_ms=1050)

    # 1. Passing journal.pending_unknown() directly explains BTC intent cleanly
    rep_direct = reconcile_positions(
        {("hyperliquid", "BTC"): 0.0},
        {("hyperliquid", "BTC"): 0.25},
        {"BTC": 100_000.0},
        pending_journal_intents=journal.pending_unknown("hyperliquid"),
    )
    assert rep_direct.status == SEVERITY_OK
    assert rep_direct.break_count == 0

    # 2. Passing raw JSONL lines (even out of order!) folds ETH intent+unknown without losing coin/side/qty
    raw_lines_shuffled = [rec_eth_unknown, rec_btc_intent, rec_eth_intent]
    folded = fold_sent_journal_records(raw_lines_shuffled)
    assert len(folded) == 2
    rep_folded = reconcile_positions(
        {("hyperliquid", "BTC"): 0.0, ("binance", "ETH"): 2.0},
        {("hyperliquid", "BTC"): 0.25, ("binance", "ETH"): 0.0},
        {"BTC": 100_000.0, "ETH": 3_000.0},
        pending_journal_intents=raw_lines_shuffled,
    )
    assert rep_folded.status == SEVERITY_OK
    assert rep_folded.break_count == 0
    assert rep_folded.metrics["inflight_explained_count"] == 2

    # 3. Once BTC intent is closed as 'cancelled', the same +0.25 BTC on exchange MUST trigger CRITICAL drift!
    rec_btc_cancel = journal.record_outcome("hyperliquid", cid_btc, "cancelled", now_ms=1200)
    rep_after_cancel = reconcile_positions(
        {("hyperliquid", "BTC"): 0.0},
        {("hyperliquid", "BTC"): 0.25},
        {"BTC": 100_000.0},
        pending_journal_intents=[rec_btc_intent, rec_btc_cancel],
    )
    assert rep_after_cancel.status == SEVERITY_CRITICAL
    assert rep_after_cancel.halt_recommended
    assert rep_after_cancel.break_count == 1
    assert rep_after_cancel.breaks[0].code == BREAK_POSITION_DRIFT
    assert math.isclose(rep_after_cancel.breaks[0].usd_diff or 0.0, 25_000.0, abs_tol=1e-9)
    assert rep_after_cancel.metrics["ignored_terminal_intents"] == 1


def test_inflight_overshoot_wrong_direction_and_stale_cutoff() -> None:
    marks = {"BTC": 10_000.0, "ETH": 2_000.0, "SOL": 100.0}
    internal = {
        ("hyperliquid", "BTC"): 0.0,
        ("hyperliquid", "ETH"): 0.0,
        ("hyperliquid", "SOL"): 0.0,
    }
    exchange = {
        ("hyperliquid", "BTC"): 0.12,   # buy intent is 0.10 -> +0.02 overshoot ($200 -> WARN)
        ("hyperliquid", "ETH"): -0.10,  # buy intent is +0.50, CANNOT explain a -0.10 short (-$200 -> WARN)
        ("hyperliquid", "SOL"): 2.0,    # buy intent is +2.0, but stale -> +$200 unexplained -> WARN
    }
    intents = [
        {"venue": "hyperliquid", "client_id": "c1", "coin": "BTC", "side": "buy", "qty": 0.10, "t_ms": 100_000},
        {"venue": "hyperliquid", "client_id": "c2", "coin": "ETH", "side": "buy", "qty": 0.50, "t_ms": 100_000},
        {"venue": "hyperliquid", "client_id": "c3", "coin": "SOL", "side": "buy", "qty": 2.00, "t_ms": 1_000},
    ]
    # Total unexplained = $200 + $200 + $200 = $600 > $500 -> escalates to CRITICAL via aggregate!
    rep = reconcile_positions(
        internal,
        exchange,
        marks,
        pending_journal_intents=intents,
        now_ms=105_000,
        max_intent_age_ms=30_000,
    )
    assert rep.status == SEVERITY_CRITICAL
    assert rep.halt_recommended
    assert len(rep.metrics["stale_intents"]) == 1
    assert rep.metrics["stale_intents"][0]["symbol"] == "SOL"
    by_sym = {b.symbol: b for b in rep.breaks}
    assert math.isclose(by_sym["BTC"].qty_diff or 0.0, 0.02, abs_tol=1e-12)
    assert math.isclose(by_sym["ETH"].qty_diff or 0.0, -0.10, abs_tol=1e-12)
    assert math.isclose(by_sym["SOL"].qty_diff or 0.0, 2.0, abs_tol=1e-12)
    assert "PORTFOLIO" in by_sym
    assert by_sym["PORTFOLIO"].severity == SEVERITY_CRITICAL
    _assert_strict_json(rep)


# ---------------------------------------------------------------------------
# 3. Position Drift: WARN vs CRITICAL_HALT_RECOMMENDED Escalation
# ---------------------------------------------------------------------------


def test_position_drift_warn_vs_critical_and_aggregate_escalation() -> None:
    marks = {"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 200.0}

    # Case A: Single WARN drift ($150: > $25, <= $500)
    rep_warn = reconcile_positions(
        {("hyperliquid", "ETH"): 1.0},
        {("hyperliquid", "ETH"): 1.05},  # +0.05 ETH = +$150
        marks,
    )
    assert rep_warn.status == SEVERITY_WARN
    assert not rep_warn.halt_recommended
    assert rep_warn.break_count == 1
    assert rep_warn.breaks[0].code == BREAK_POSITION_DRIFT
    assert rep_warn.breaks[0].severity == SEVERITY_WARN
    assert math.isclose(rep_warn.breaks[0].qty_diff or 0.0, 0.05, abs_tol=1e-12)
    assert math.isclose(rep_warn.breaks[0].usd_diff or 0.0, 150.0, abs_tol=1e-9)

    # Case B: Single CRITICAL drift (-$750: > $500)
    rep_crit = reconcile_positions(
        {("hyperliquid", "ETH"): 1.0},
        {("hyperliquid", "ETH"): 0.75},  # -0.25 ETH = -$750
        marks,
    )
    assert rep_crit.status == SEVERITY_CRITICAL
    assert rep_crit.halt_recommended
    assert rep_crit.break_count == 1
    assert rep_crit.breaks[0].severity == SEVERITY_CRITICAL
    assert math.isclose(rep_crit.breaks[0].usd_diff or 0.0, -750.0, abs_tol=1e-9)

    # Case C: Death-by-a-thousand-cuts: 26 coins each drifting $20 (<= $25 per coin, sum=$520 > $500)
    int_many = {("hyperliquid", f"COIN{i:02d}"): 0.0 for i in range(26)}
    exch_many = {("hyperliquid", f"COIN{i:02d}"): 2.0 for i in range(26)}
    marks_many = {f"COIN{i:02d}": 10.0 for i in range(26)}
    rep_agg = reconcile_positions(int_many, exch_many, marks_many, usd_tol=25.0, critical_usd_tol=500.0)
    assert rep_agg.status == SEVERITY_CRITICAL
    assert rep_agg.halt_recommended
    assert rep_agg.break_count == 1
    assert rep_agg.breaks[0].symbol == "PORTFOLIO"
    assert math.isclose(rep_agg.metrics["aggregate_unexplained_usd"], 520.0, abs_tol=1e-9)

    # Case D: Missing mark price on non-zero drift -> CRITICAL (never silently $0)
    rep_unpriced = reconcile_positions(
        {("hyperliquid", "UNKNOWN_COIN"): 0.0},
        {("hyperliquid", "UNKNOWN_COIN"): 5.0},
        mark_prices={},
    )
    assert rep_unpriced.status == SEVERITY_CRITICAL
    assert rep_unpriced.halt_recommended
    assert rep_unpriced.metrics["has_unpriced_drift"] is True
    assert rep_unpriced.breaks[0].usd_diff is None
    _assert_strict_json(rep_unpriced)


# ---------------------------------------------------------------------------
# 4. Orders, Fills, Duplicate Fill IDs & Fee-Tier Overcharges
# ---------------------------------------------------------------------------


def test_orders_and_fills_clean_match_with_maker_rebate() -> None:
    fee_schedule = {
        "hyperliquid": {"maker": -0.5, "taker": 4.5},
        ("hyperliquid", "xyz:NVDA"): {"maker": 0.3, "taker": 0.9},
    }
    int_orders = [
        {"venue": "hyperliquid", "cloid": "0xABCD1234", "symbol": "BTC", "status": "open"},
    ]
    exch_open = [
        {"venue": "hyperliquid", "cloid": "0xabcd1234", "oid": "901", "symbol": "BTC", "qty": 0.1, "price": 90_000.0},
    ]
    int_fills = [
        {"venue": "hyperliquid", "fill_id": "f1", "cloid": "0x1111", "symbol": "BTC", "side": "B", "qty": 0.2, "price": 90_000.0, "fee_usd": -0.90, "is_maker": True},
        {"venue": "hyperliquid", "fill_id": "f2", "cloid": "0x2222", "symbol": "xyz:NVDA", "side": "A", "qty": 10.0, "price": 140.0, "fee_usd": 0.126, "liquidity": "taker"},
    ]
    exch_fills = [
        {"venue": "hyperliquid", "tid": "f1", "cloid": "0x1111", "coin": "BTC", "side": "buy", "sz": 0.2, "px": 90_000.0, "fee": -0.90, "liquidity": "maker"},
        {"venue": "hyperliquid", "tid": "f2", "cloid": "0x2222", "coin": "xyz:NVDA", "side": "sell", "sz": 10.0, "px": 140.0, "fee": 0.126, "is_maker": False},
    ]
    rep = reconcile_orders_and_fills(int_orders, exch_open, int_fills, exch_fills, fee_schedule_bp=fee_schedule)
    assert rep.status == SEVERITY_OK
    assert rep.is_clean
    assert rep.break_count == 0
    assert rep.metrics["matched_open_orders"] == 1
    assert rep.metrics["matched_fills"] == 2
    assert rep.metrics["fees_checked"] == 2
    _assert_strict_json(rep)


def test_orphan_orders_missing_fills_duplicate_fills_and_fee_overcharges() -> None:
    fee_schedule = {
        "hyperliquid": {"maker": 1.5, "taker": 4.5},
        ("hyperliquid", "xyz:NVDA"): {"maker": 0.3, "taker": 0.9},
    }
    int_orders = [
        {"venue": "hyperliquid", "cloid": "0xknown_open", "symbol": "BTC", "status": "open"},
        {"venue": "hyperliquid", "cloid": "0xknown_cancelled", "symbol": "ETH", "status": "cancelled"},
    ]
    exch_open = [
        # 1. Unknown cloid ($200 notional -> WARN)
        {"venue": "hyperliquid", "cloid": "0xrogue_bot", "oid": "101", "symbol": "SOL", "qty": 1.0, "price": 200.0},
        # 2. Missing cloid (manual order, $9,000 notional -> CRITICAL)
        {"venue": "hyperliquid", "cloid": "", "oid": "102", "symbol": "BTC", "qty": 0.1, "price": 90_000.0},
        # 3. Terminal internal order still open on exchange ($300 -> WARN)
        {"venue": "hyperliquid", "cloid": "0xknown_cancelled", "oid": "103", "symbol": "ETH", "qty": 0.1, "price": 3_000.0},
    ]
    int_fills = [
        # Matched fill with HIP-3 growth-mode deactivation overcharge on exchange (0.9 -> 9.0 bp = +8.1 bp -> CRITICAL)
        {"venue": "hyperliquid", "fill_id": "f_hip3", "symbol": "xyz:NVDA", "side": "buy", "qty": 10.0, "price": 140.0, "fee_usd": 0.126, "liquidity": "taker"},
        # Matched fill with unintended taker fee (1.5 -> 4.5 bp = +3.0 bp -> WARN)
        {"venue": "hyperliquid", "fill_id": "f_maker_hit", "symbol": "ETH", "side": "sell", "qty": 1.0, "price": 3_000.0, "fee_usd": 0.45, "liquidity": "maker"},
        # Duplicate internal fill ID!
        {"venue": "hyperliquid", "fill_id": "f_dup", "symbol": "SOL", "side": "buy", "qty": 1.0, "price": 200.0, "fee_usd": 0.09, "liquidity": "taker"},
        {"venue": "hyperliquid", "fill_id": "f_dup", "symbol": "SOL", "side": "buy", "qty": 1.0, "price": 200.0, "fee_usd": 0.09, "liquidity": "taker"},
        # Phantom internal fill missing on exchange ($300 -> WARN)
        {"venue": "hyperliquid", "fill_id": "f_phantom", "symbol": "SOL", "side": "sell", "qty": 1.5, "price": 200.0, "fee_usd": 0.135},
    ]
    exch_fills = [
        # HIP-3 growth mode ended: charged 9.0 bp ($1.26) instead of 0.9 bp ($0.126)
        {"venue": "hyperliquid", "fill_id": "f_hip3", "symbol": "xyz:NVDA", "side": "buy", "qty": 10.0, "price": 140.0, "fee_usd": 1.26, "liquidity": "taker"},
        # Maker order unexpectedly charged taker 4.5 bp ($1.35) instead of 1.5 bp ($0.45)
        {"venue": "hyperliquid", "fill_id": "f_maker_hit", "symbol": "ETH", "side": "sell", "qty": 1.0, "price": 3_000.0, "fee_usd": 1.35, "liquidity": "maker"},
        {"venue": "hyperliquid", "fill_id": "f_dup", "symbol": "SOL", "side": "buy", "qty": 1.0, "price": 200.0, "fee_usd": 0.09, "liquidity": "taker"},
        # Unrecorded exchange fill missing in internal OMS ($9,000 -> CRITICAL)
        {"venue": "hyperliquid", "fill_id": "f_missed", "symbol": "BTC", "side": "buy", "qty": 0.1, "price": 90_000.0, "fee_usd": 4.05, "liquidity": "taker"},
    ]

    rep = reconcile_orders_and_fills(int_orders, exch_open, int_fills, exch_fills, fee_schedule_bp=fee_schedule)
    assert rep.status == SEVERITY_CRITICAL
    assert rep.halt_recommended

    codes = [b.code for b in rep.breaks]
    assert codes.count(BREAK_ORPHAN_EXCHANGE_ORDER) == 3
    assert codes.count(BREAK_DUPLICATE_FILL) == 1
    assert codes.count(BREAK_MISSING_FILL) == 2
    assert codes.count(BREAK_FEE_OVERCHARGE) == 2

    fee_breaks = {b.fill_id: b for b in rep.breaks if b.code == BREAK_FEE_OVERCHARGE}
    assert fee_breaks["f_hip3"].severity == SEVERITY_CRITICAL
    assert math.isclose(fee_breaks["f_hip3"].bps_diff or 0.0, 8.1, abs_tol=1e-9)
    assert fee_breaks["f_maker_hit"].severity == SEVERITY_WARN
    assert math.isclose(fee_breaks["f_maker_hit"].bps_diff or 0.0, 3.0, abs_tol=1e-9)

    missing_breaks = {b.fill_id: b for b in rep.breaks if b.code == BREAK_MISSING_FILL}
    assert missing_breaks["f_missed"].severity == SEVERITY_CRITICAL
    assert missing_breaks["f_missed"].details["direction"] == "missing_in_internal"
    assert missing_breaks["f_phantom"].severity == SEVERITY_WARN
    assert missing_breaks["f_phantom"].details["direction"] == "missing_on_exchange"
    _assert_strict_json(rep)


def test_fill_attribute_mismatch_and_exchange_duplicate_detected() -> None:
    int_fills = [
        {"venue": "binance", "fill_id": "b1", "symbol": "BTC", "side": "buy", "qty": 0.5, "price": 90_000.0},
    ]
    exch_fills = [
        {"venue": "binance", "fill_id": "b1", "symbol": "BTC", "side": "buy", "qty": 0.6, "price": 90_000.0},
        {"venue": "binance", "fill_id": "b1", "symbol": "BTC", "side": "buy", "qty": 0.6, "price": 90_000.0},
    ]
    rep = reconcile_orders_and_fills([], [], int_fills, exch_fills)
    assert rep.status == SEVERITY_CRITICAL
    codes = {b.code for b in rep.breaks}
    assert BREAK_DUPLICATE_FILL in codes
    assert BREAK_MISSING_FILL in codes
    mismatch = next(b for b in rep.breaks if b.code == BREAK_MISSING_FILL)
    assert mismatch.details["direction"] == "fill_attribute_mismatch"
    assert math.isclose(mismatch.qty_diff or 0.0, 0.1, abs_tol=1e-12)


# ---------------------------------------------------------------------------
# 5. Funding Reconciliation
# ---------------------------------------------------------------------------


def test_funding_reconciliation_clean_warn_and_critical() -> None:
    rep_ok = reconcile_funding(
        [{"venue": "hyperliquid", "symbol": "BTC", "funding_usd": 12.50}],
        [{"venue": "hyperliquid", "symbol": "BTC", "usdc": 12.10}],
        usd_tol=1.0,
    )
    assert rep_ok.status == SEVERITY_OK
    assert rep_ok.break_count == 0

    rep_warn = reconcile_funding(
        {("hyperliquid", "BTC"): 10.0, ("binance", "ETH"): -5.0},
        {("hyperliquid", "BTC"): 10.0, ("binance", "ETH"): -20.0},
        usd_tol=1.0,
        critical_usd_tol=100.0,
    )
    assert rep_warn.status == SEVERITY_WARN
    assert rep_warn.break_count == 1
    assert rep_warn.breaks[0].code == BREAK_FUNDING_MISMATCH
    assert math.isclose(rep_warn.breaks[0].usd_diff or 0.0, -15.0, abs_tol=1e-9)

    rep_crit = reconcile_funding(
        {("hyperliquid", "BTC"): 4.0},
        {("hyperliquid", "BTC"): -479.0},  # mimics 2026-11-18 testnet funding shock
        usd_tol=1.0,
        critical_usd_tol=100.0,
    )
    assert rep_crit.status == SEVERITY_CRITICAL
    assert rep_crit.halt_recommended
    assert rep_crit.breaks[0].code == BREAK_FUNDING_MISMATCH
    assert math.isclose(rep_crit.breaks[0].usd_diff or 0.0, -483.0, abs_tol=1e-9)
    _assert_strict_json(rep_crit)


# ---------------------------------------------------------------------------
# 6. Shadow-vs-Live Slippage Blowout Detection
# ---------------------------------------------------------------------------


def test_shadow_vs_live_clean_and_price_improvement() -> None:
    shadow = [
        {"venue": "hyperliquid", "symbol": "BTC", "cloid": "0x1", "side": "buy", "qty": 1.0, "price": 100_000.0},
        {"venue": "hyperliquid", "symbol": "ETH", "cloid": "0x2", "side": "sell", "qty": 10.0, "price": 3_000.0},
    ]
    live = [
        # Paid $50 less on buy (-5 bp improvement)
        {"venue": "hyperliquid", "symbol": "BTC", "cloid": "0x1", "side": "buy", "qty": 1.0, "price": 99_950.0},
        # Sold $1.50 lower on sell (+5 bp adverse, within 10 bp warn tol)
        {"venue": "hyperliquid", "symbol": "ETH", "cloid": "0x2", "side": "sell", "qty": 10.0, "price": 2_998.50},
    ]
    rep = reconcile_shadow_vs_live(shadow, live, warn_slip_diff_bp=10.0, critical_slip_diff_bp=30.0)
    assert rep.status == SEVERITY_OK
    assert rep.is_clean
    assert rep.break_count == 0
    assert rep.metrics["matched_count"] == 2
    _assert_strict_json(rep)


def test_shadow_vs_live_slippage_blowout_buy_sell_and_vwap_partials() -> None:
    shadow = [
        # Buy expected @ 100,000; live splits across 2 partials -> VWAP = 100,400 (+40 bp -> CRITICAL)
        {"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xbuy1", "side": "buy", "qty": 1.0, "price": 100_000.0},
        # Sell expected @ 200; live fills @ 199.64 (+18 bp adverse -> WARN)
        {"venue": "hyperliquid", "symbol": "SOL", "cloid": "0xsell1", "side": "sell", "qty": 50.0, "price": 200.0},
        # Sell expected @ 3,000; live fills @ 2,985 (+50 bp adverse -> CRITICAL)
        {"venue": "binance", "symbol": "ETH", "cloid": "apx-sell2", "side": "sell", "qty": 2.0, "price": 3_000.0},
    ]
    live = [
        {"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xbuy1", "side": "buy", "qty": 0.4, "price": 100_250.0},
        {"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xbuy1", "side": "buy", "qty": 0.6, "price": 100_500.0},
        {"venue": "hyperliquid", "symbol": "SOL", "cloid": "0xsell1", "side": "sell", "qty": 50.0, "price": 199.64},
        {"venue": "binance", "symbol": "ETH", "cloid": "apx-sell2", "side": "sell", "qty": 2.0, "price": 2_985.0},
    ]
    rep = reconcile_shadow_vs_live(shadow, live, warn_slip_diff_bp=10.0, critical_slip_diff_bp=30.0)
    assert rep.status == SEVERITY_CRITICAL
    assert rep.halt_recommended
    assert rep.break_count == 3
    by_sym = {b.symbol: b for b in rep.breaks}
    assert by_sym["BTC"].code == BREAK_SHADOW_SLIPPAGE_BLOWOUT
    assert by_sym["BTC"].severity == SEVERITY_CRITICAL
    assert math.isclose(by_sym["BTC"].bps_diff or 0.0, 40.0, abs_tol=1e-9)
    assert math.isclose(by_sym["BTC"].usd_diff or 0.0, 400.0, abs_tol=1e-9)

    assert by_sym["SOL"].severity == SEVERITY_WARN
    assert math.isclose(by_sym["SOL"].bps_diff or 0.0, 18.0, abs_tol=1e-9)

    assert by_sym["ETH"].severity == SEVERITY_CRITICAL
    assert math.isclose(by_sym["ETH"].bps_diff or 0.0, 50.0, abs_tol=1e-9)
    assert math.isclose(by_sym["ETH"].usd_diff or 0.0, 30.0, abs_tol=1e-9)
    _assert_strict_json(rep)


def test_shadow_vs_live_side_inversion_is_critical() -> None:
    rep = reconcile_shadow_vs_live(
        [{"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xinv", "side": "buy", "qty": 1.0, "price": 100_000.0}],
        [{"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xinv", "side": "sell", "qty": 1.0, "price": 100_000.0}],
    )
    assert rep.status == SEVERITY_CRITICAL
    assert rep.halt_recommended
    assert rep.breaks[0].details["reason"] == "side_mismatch"


# ---------------------------------------------------------------------------
# 7. Exact Zero-Residual PnL Attribution Waterfall
# ---------------------------------------------------------------------------


def test_pnl_waterfall_exact_zero_residual_identity_and_decimal_precision() -> None:
    # Start $100,000, deposit +$10,000, strategy net PnL = +$2,500.00 -> End = $112,500.00
    # 3100 + 420.50 + 180.25 + 45.10 - 620.35 - 480.20 - 95.10 - 50.20 = 2500.00 exact!
    comps = PnlComponents(
        price_alpha_usd=3100.00,
        funding_carry_usd=420.50,
        spread_capture_usd=180.25,
        maker_rebates_usd=45.10,
        taker_fees_usd=620.35,
        slippage_impact_usd=480.20,
        borrow_financing_usd=95.10,
        collateral_haircut_fx_usd=50.20,
    )
    rep = attribute_pnl_waterfall(
        start_equity_usd=100_000.0,
        end_equity_usd=112_500.0,
        components=comps,
        external_flows_usd=10_000.0,
    )
    assert rep.status == SEVERITY_OK
    assert rep.is_clean
    assert rep.break_count == 0
    assert rep.metrics["identity_holds"] is True
    assert rep.metrics["residual_usd"] == 0.0
    assert math.isclose(rep.metrics["total_net_pnl_usd"], 2500.0, abs_tol=1e-12)
    assert math.isclose(rep.metrics["attributed_net_pnl_usd"], 2500.0, abs_tol=1e-12)
    assert math.isclose(rep.metrics["total_return_bps"], 250.0, abs_tol=1e-12)

    wf = rep.metrics["waterfall"]
    assert len(wf) == 8
    assert math.isclose(sum(r["usd"] for r in wf), 2500.0, abs_tol=1e-12)
    assert math.isclose(sum(r["pct_share"] for r in wf), 100.0, abs_tol=1e-12)
    assert math.isclose(sum(r["bps_of_start_equity"] for r in wf), 250.0, abs_tol=1e-12)

    # Classic binary float trap: 0.1 + 0.2 - 0.3 == 0.0 exactly under Decimal(str(x))
    rep_float_trap = attribute_pnl_waterfall(
        start_equity_usd=1000.0,
        end_equity_usd=1000.3,
        components={"price_alpha": 0.1, "funding_carry": 0.2},
    )
    assert rep_float_trap.status == SEVERITY_OK
    assert rep_float_trap.metrics["residual_usd"] == 0.0
    _assert_strict_json(rep)


def test_pnl_waterfall_deliberate_residual_injection_detection() -> None:
    # Micro residual (5e-6 > 1e-6 tolerance) -> WARN BREAK_PNL_RESIDUAL
    rep_micro = attribute_pnl_waterfall(
        start_equity_usd=50_000.0,
        end_equity_usd=50_100.000005,
        components={"price_alpha_usd": 100.0},
    )
    assert rep_micro.status == SEVERITY_WARN
    assert not rep_micro.halt_recommended
    assert rep_micro.metrics["identity_holds"] is False
    assert rep_micro.break_count == 1
    assert rep_micro.breaks[0].code == BREAK_PNL_RESIDUAL
    assert math.isclose(rep_micro.breaks[0].usd_diff or 0.0, 5e-6, abs_tol=1e-12)

    # Large residual ($275 unexplained leak > $100 critical) -> CRITICAL_HALT_RECOMMENDED
    rep_leak = attribute_pnl_waterfall(
        start_equity_usd=50_000.0,
        end_equity_usd=49_725.0,  # -$275 net loss
        components={"price_alpha_usd": 100.0, "taker_fees_usd": 100.0},  # attributed = $0 -> residual = -$275
    )
    assert rep_leak.status == SEVERITY_CRITICAL
    assert rep_leak.halt_recommended
    assert rep_leak.breaks[0].code == BREAK_PNL_RESIDUAL
    assert math.isclose(rep_leak.breaks[0].usd_diff or 0.0, -275.0, abs_tol=1e-9)

    # Zero start equity and zero net PnL must stay finite without ZeroDivisionError
    rep_zero = attribute_pnl_waterfall(0.0, 0.0, {})
    assert rep_zero.status == SEVERITY_OK
    _assert_strict_json(rep_zero)

    # Unknown component typo must raise loudly
    with pytest.raises(ValueError, match="Unknown PnL attribution component"):
        attribute_pnl_waterfall(1000.0, 1010.0, {"price_alfa": 10.0})


# ---------------------------------------------------------------------------
# 8. Unified run_full_reconciliation & Permutation-Invariant Determinism
# ---------------------------------------------------------------------------


def test_run_full_reconciliation_clean_and_combined_critical_and_determinism() -> None:
    # Clean unified run across all 5 sections
    clean = run_full_reconciliation(
        internal_positions={("hyperliquid", "BTC"): 0.5, ("binance", "ETH"): -2.0},
        exchange_positions={("hyperliquid", "BTC"): 0.7, ("binance", "ETH"): -2.0},
        mark_prices={"BTC": 95_000.0, "ETH": 3_000.0},
        pending_journal_intents=[
            {"venue": "hyperliquid", "client_id": "0xaa", "coin": "BTC", "side": "buy", "qty": 0.2, "status": "intent"}
        ],
        internal_orders=[{"venue": "hyperliquid", "cloid": "0xaa", "status": "open"}],
        exchange_open_orders=[{"venue": "hyperliquid", "cloid": "0xaa", "symbol": "BTC", "qty": 0.2, "price": 95_000.0}],
        internal_fills=[{"venue": "binance", "fill_id": "bf1", "symbol": "ETH", "side": "sell", "qty": 2.0, "price": 3_000.0, "fee_usd": 3.0}],
        exchange_fills=[{"venue": "binance", "fill_id": "bf1", "symbol": "ETH", "side": "sell", "qty": 2.0, "price": 3_000.0, "fee_usd": 3.0}],
        fee_schedule_bp={"binance": {"maker": 2.0, "taker": 5.0}},
        internal_funding={("hyperliquid", "BTC"): 4.25},
        exchange_funding={("hyperliquid", "BTC"): 4.25},
        shadow_fills=[{"venue": "binance", "symbol": "ETH", "cloid": "apx-1", "side": "sell", "qty": 2.0, "price": 3_000.0}],
        live_fills=[{"venue": "binance", "symbol": "ETH", "cloid": "apx-1", "side": "sell", "qty": 2.0, "price": 2_999.0}],
        pnl_start_equity_usd=50_000.0,
        pnl_end_equity_usd=50_101.25,
        pnl_components={"price_alpha": 100.0, "funding_carry": 4.25, "taker_fees": 3.0},
        as_of_ms=1_795_000_000_000,
    )
    assert clean.status == SEVERITY_OK
    assert clean.is_clean
    assert not clean.halt_recommended
    assert clean.break_count == 0
    assert clean.metrics["sections_checked"] == [
        "funding",
        "orders_and_fills",
        "pnl_attribution",
        "positions",
        "shadow_vs_live",
    ]
    assert clean.metrics["venues_checked"] == ["binance", "hyperliquid"]
    assert "VERDICT: OK" in clean.summary
    _assert_strict_json(clean)

    # Combined multi-break critical run + permutation invariance check
    intents_a = [
        {"venue": "hyperliquid", "client_id": "0x1", "coin": "BTC", "side": "buy", "qty": 0.1, "status": "intent", "t_ms": 10},
        {"venue": "hyperliquid", "client_id": "0x1", "status": "cancelled", "t_ms": 20},
    ]
    exch_fills_a = [
        {"venue": "hyperliquid", "fill_id": "hf1", "symbol": "BTC", "side": "buy", "qty": 0.1, "price": 90_000.0, "fee_usd": 4.05},
        {"venue": "binance", "fill_id": "bf2", "symbol": "ETH", "side": "sell", "qty": 1.0, "price": 3_000.0, "fee_usd": 4.50, "liquidity": "taker"},
    ]
    int_fills_a = [
        {"venue": "binance", "fill_id": "bf2", "symbol": "ETH", "side": "sell", "qty": 1.0, "price": 3_000.0, "fee_usd": 1.50, "liquidity": "taker"},
    ]
    kwargs_a = dict(
        internal_positions={("hyperliquid", "BTC"): 0.0},
        exchange_positions={("hyperliquid", "BTC"): 0.1},
        mark_prices={"BTC": 90_000.0},
        pending_journal_intents=intents_a,
        internal_orders=[],
        exchange_open_orders=[{"venue": "hyperliquid", "cloid": "0xorphan", "symbol": "SOL", "qty": 1.0, "price": 150.0}],
        internal_fills=int_fills_a,
        exchange_fills=exch_fills_a,
        fee_schedule_bp={"binance": {"taker": 5.0}, "hyperliquid": {"taker": 4.5}},
        internal_funding={("hyperliquid", "BTC"): 1.0},
        exchange_funding={("hyperliquid", "BTC"): -15.0},
        shadow_fills=[{"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xs", "side": "buy", "qty": 0.1, "price": 90_000.0}],
        live_fills=[{"venue": "hyperliquid", "symbol": "BTC", "cloid": "0xs", "side": "buy", "qty": 0.1, "price": 90_450.0}],
        pnl_start_equity_usd=50_000.0,
        pnl_end_equity_usd=50_050.0,
        pnl_components={"price_alpha": 40.0},
        as_of_ms=1_795_000_000_000,
    )
    kwargs_b = dict(
        kwargs_a,
        pending_journal_intents=list(reversed(intents_a)),
        exchange_fills=list(reversed(exch_fills_a)),
    )
    rep_a = run_full_reconciliation(**kwargs_a)
    rep_b = run_full_reconciliation(**kwargs_b)
    assert rep_a.status == SEVERITY_CRITICAL
    assert rep_a.halt_recommended
    assert "HALT" in rep_a.summary
    assert rep_a.to_json() == rep_b.to_json()
    expected_codes = {
        BREAK_POSITION_DRIFT,
        BREAK_ORPHAN_EXCHANGE_ORDER,
        BREAK_MISSING_FILL,
        BREAK_FEE_OVERCHARGE,
        BREAK_FUNDING_MISMATCH,
        BREAK_SHADOW_SLIPPAGE_BLOWOUT,
        BREAK_PNL_RESIDUAL,
    }
    assert expected_codes.issubset(set(rep_a.metrics["break_counts_by_code"]))
    _assert_strict_json(rep_a)


# ---------------------------------------------------------------------------
# 9. Input Validation & Strict JSON Safety
# ---------------------------------------------------------------------------


def test_rejects_nan_inf_and_bool_inputs() -> None:
    with pytest.raises(ValueError):
        reconcile_positions({("hyperliquid", "BTC"): float("nan")}, {}, {"BTC": 100.0})
    with pytest.raises(ValueError):
        reconcile_positions({("hyperliquid", "BTC"): 1.0}, {}, {"BTC": float("inf")})
    with pytest.raises(ValueError):
        reconcile_positions({("hyperliquid", "BTC"): True}, {}, {"BTC": 100.0})
    with pytest.raises(ValueError):
        attribute_pnl_waterfall(1000.0, float("nan"), {})
    with pytest.raises(ValueError):
        ReconcileBreak(code=BREAK_POSITION_DRIFT, severity=SEVERITY_WARN, venue="hl", symbol="BTC", message="bad", usd_diff=float("nan"))
    with pytest.raises(ValueError):
        run_full_reconciliation(pnl_start_equity_usd=1000.0)


# ---------------------------------------------------------------------------
# 10. AST Pure-Stdlib, Zero-Network, Zero-Disk-I/O Static Safety Audit
# ---------------------------------------------------------------------------


def test_ast_pure_stdlib_zero_network_zero_io_audit() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
    forbidden_modules = {
        "os",
        "pathlib",
        "io",
        "shutil",
        "tempfile",
        "subprocess",
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "ccxt",
        "numpy",
        "pandas",
        "scipy",
        "time",
        "datetime",
        "random",
        "apex",
    }
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__"}

    imported_roots: set[str] = set()
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, f"Relative import forbidden in pure stdlib module: {ast.dump(node)}"
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called_names.add(node.func.id)

    assert imported_roots.issubset(stdlib_names), f"Non-stdlib imports found: {imported_roots - stdlib_names}"
    assert imported_roots.isdisjoint(forbidden_modules), f"Forbidden imports found: {imported_roots & forbidden_modules}"
    assert called_names.isdisjoint(forbidden_calls), f"Forbidden calls found: {called_names & forbidden_calls}"

    forbidden_patterns = (
        r"https?://",
        r"wss?://",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bapi_secret\b",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, f"Forbidden literal pattern {pat!r} found"
