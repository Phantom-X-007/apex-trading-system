"""Comprehensive institutional test suite for APEX Wave 16A Engine #4:
External Venue Settlement, Fill, Funding, Transfer & Outage Reconciliation Engine.
"""
from __future__ import annotations

import copy
from decimal import Decimal
import json
import math
import pytest

from apex.desk.external_settlement_reconciler import (
    CERT_PROTOCOL_VERSION,
    DEFAULT_NOTIONAL_TOL_USD,
    EXECUTION_MODE,
    GENESIS_HASH,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SCHEMA_VERSION,
    STATUS_CLEAN,
    STATUS_INCOMPLETE_EVIDENCE_HALT,
    STATUS_RECON_BREAK_HALT,
    STATUS_WARN_FEE_DRIFT,
    InternalFill,
    InternalFundingEvent,
    InternalTransfer,
    VenueBalanceSnapshot,
    VenueFill,
    VenueFundingEvent,
    VenueTransferReceipt,
    assert_no_secrets,
    build_settlement_reconciler_summary,
    quantize_bp,
    quantize_qty,
    quantize_usd,
    reconcile_fills_and_fees,
    reconcile_funding_statements,
    reconcile_transfers_and_outage,
    run_full_settlement_reconciliation,
    verify_reconciliation_certificate,
    verify_reconciliation_chain,
)


# Fixed deterministic UTC anchor: 2026-11-22T08:00:00.000Z (aligned to 1h, 4h, and 8h clocks).
T_ANCHOR_MS = 1_795_334_400_000
T_NOW_MS = T_ANCHOR_MS + 60_000


def _clean_3venue_fixture():
    """Return a clean 3-venue ($2.5M) multi-venue settlement fixture."""
    int_fills = [
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.50000000"),
            price=Decimal("90000.00"),
            ts_ms=T_ANCHOR_MS - 1_200_000,
            cloid="0x11112222333344445555666677778888",
            trade_id="hl-tr-1001",
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
        InternalFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("50.00000000"),
            price=Decimal("3200.00"),
            ts_ms=T_ANCHOR_MS - 900_000,
            cloid="apex-bn-001",
            trade_id="bn-tr-2001",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        ),
        InternalFill(
            venue="okx",
            symbol="SOL",
            side="buy",
            qty=Decimal("400.00000000"),
            price=Decimal("200.00"),
            ts_ms=T_ANCHOR_MS - 600_000,
            cloid="apexokx001",
            trade_id="okx-tr-3001",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        ),
    ]
    ven_fills = [
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.50000000"),
            price=Decimal("90000.00"),
            ts_ms=T_ANCHOR_MS - 1_200_000,
            cloid="0x11112222333344445555666677778888",
            trade_id="hl-tr-1001",
            realized_fee_usd=Decimal("33.75"),
            liquidity="maker",
        ),
        VenueFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("50.00000000"),
            price=Decimal("3200.00"),
            ts_ms=T_ANCHOR_MS - 900_000,
            cloid="apex-bn-001",
            trade_id="bn-tr-2001",
            realized_fee_usd=Decimal("32.00"),
            liquidity="maker",
        ),
        VenueFill(
            venue="okx",
            symbol="SOL",
            side="buy",
            qty=Decimal("400.00000000"),
            price=Decimal("200.00"),
            ts_ms=T_ANCHOR_MS - 600_000,
            cloid="apexokx001",
            trade_id="okx-tr-3001",
            realized_fee_usd=Decimal("16.00"),
            liquidity="maker",
        ),
    ]
    int_funding = [
        InternalFundingEvent(
            venue="hyperliquid",
            symbol="BTC",
            settlement_id="hl-fnd-btc-0800",
            settlement_ts_ms=T_ANCHOR_MS,
            position_qty=Decimal("2.50000000"),
            mark_price=Decimal("90000.00"),
            funding_rate=Decimal("0.00002000"),
            payment_usd=Decimal("-4.50"),
            interval_h=1,
        ),
        InternalFundingEvent(
            venue="binance",
            symbol="ETH",
            settlement_id="bn-fnd-eth-0800",
            settlement_ts_ms=T_ANCHOR_MS,
            position_qty=Decimal("-50.00000000"),
            mark_price=Decimal("3200.00"),
            funding_rate=Decimal("0.00010000"),
            payment_usd=Decimal("16.00"),
            interval_h=8,
        ),
        InternalFundingEvent(
            venue="okx",
            symbol="SOL",
            settlement_id="okx-fnd-sol-0800",
            settlement_ts_ms=T_ANCHOR_MS,
            position_qty=Decimal("400.00000000"),
            mark_price=Decimal("200.00"),
            funding_rate=Decimal("-0.00005000"),
            payment_usd=Decimal("4.00"),  # Negative rate -> long receives
            interval_h=8,
        ),
    ]
    ven_funding = [
        VenueFundingEvent(
            venue=ev.venue,
            symbol=ev.symbol,
            settlement_id=ev.settlement_id,
            settlement_ts_ms=ev.settlement_ts_ms,
            position_qty=ev.position_qty,
            mark_price=ev.mark_price,
            funding_rate=ev.funding_rate,
            payment_usd=ev.payment_usd,
            interval_h=ev.interval_h,
        )
        for ev in int_funding
    ]
    int_transfers = [
        InternalTransfer(
            transfer_id="tr-arb-001",
            source_venue="hyperliquid",
            dest_venue="binance",
            asset="USDC",
            outflow_amount=Decimal("100000.00"),
            expected_fee_amount=Decimal("1.50"),
            initiated_ts_ms=T_NOW_MS - 600_000,
            tx_hash="arb-tx-001",
            rail="arbitrum_cctp",
        )
    ]
    ven_receipts = [
        VenueTransferReceipt(
            transfer_id="tr-arb-001",
            source_venue="hyperliquid",
            dest_venue="binance",
            asset="USDC",
            inflow_amount=Decimal("99998.50"),
            fee_amount=Decimal("1.50"),
            credited_ts_ms=T_NOW_MS - 180_000,
            tx_hash="arb-tx-001",
        )
    ]
    int_balances = [
        VenueBalanceSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("1000000.00"),
            positions={"BTC": Decimal("2.50000000")},
            snapshot_ts_ms=T_NOW_MS - 10_000,
            account_mode="unifiedAccount",
            spot_usdc=Decimal("1000000.00"),
            perp_account_value=Decimal("250000.00"),
        ),
        VenueBalanceSnapshot(
            venue="binance",
            equity_usd=Decimal("900000.00"),
            positions={"ETH": Decimal("-50.00000000")},
            snapshot_ts_ms=T_NOW_MS - 10_000,
        ),
        VenueBalanceSnapshot(
            venue="okx",
            equity_usd=Decimal("600000.00"),
            positions={"SOL": Decimal("400.00000000")},
            snapshot_ts_ms=T_NOW_MS - 10_000,
        ),
    ]
    ven_balances = copy.deepcopy(int_balances)
    return (
        int_fills,
        ven_fills,
        int_funding,
        ven_funding,
        int_transfers,
        ven_receipts,
        int_balances,
        ven_balances,
    )


# ---------------------------------------------------------------------------
# 1. Clean 3-Venue Reconciliation & Tamper-Evident SHA-256 Certificate
# ---------------------------------------------------------------------------

def test_clean_3venue_reconciliation_and_certificate_verification():
    fixture = _clean_3venue_fixture()
    cert = run_full_settlement_reconciliation(
        *fixture,
        now_ms=T_NOW_MS,
        funding_window_start_ms=T_ANCHOR_MS,
        funding_window_end_ms=T_ANCHOR_MS,
        run_id="clean-3venue-test",
    )

    assert cert["schema_version"] == SCHEMA_VERSION
    assert cert["protocol_version"] == CERT_PROTOCOL_VERSION
    assert cert["execution_mode"] == EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert cert["paper_shadow_only"] is PAPER_SHADOW_ONLY is True
    assert cert["live_order_capable"] is LIVE_ORDER_CAPABLE is False
    assert cert["status"] == STATUS_CLEAN
    assert cert["openings_allowed"] is True
    assert cert["reductions_allowed"] is True
    assert cert["break_codes"] == []
    assert cert["break_counts"]["total"] == 0
    assert cert["discrepancy_breakdown"]["total_abs_usd_discrepancy"] == "0.00"
    assert cert["discrepancy_breakdown"]["fill_qty_abs_discrepancy"] == "0.00000000"
    assert cert["discrepancy_breakdown"]["position_qty_abs_discrepancy"] == "0.00000000"
    assert cert["discrepancy_breakdown"]["weighted_fee_drift_bp"] == "0.0000"
    assert cert["prev_cert_hash"] == GENESIS_HASH
    assert len(cert["certificate_sha256"]) == 64
    assert len(cert["cert_payload_sha256"]) == 64

    ok, reason = verify_reconciliation_certificate(cert, expected_prev_hash=GENESIS_HASH)
    assert ok is True
    assert reason == "OK"

    # Mutating a single cent invalidates the cryptographic certificate immediately.
    tampered = copy.deepcopy(cert)
    tampered["discrepancy_breakdown"]["total_abs_usd_discrepancy"] = "0.01"
    ok_t, reason_t = verify_reconciliation_certificate(tampered)
    assert ok_t is False
    assert "sha256_mismatch" in reason_t

    # Strict RFC-8259 JSON round-trip check.
    encoded = json.dumps(cert, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded


def test_input_order_invariance_produces_identical_certificate_hash():
    int_fills, ven_fills, int_fnd, ven_fnd, int_tr, ven_rc, int_bal, ven_bal = _clean_3venue_fixture()
    cert_a = run_full_settlement_reconciliation(
        int_fills, ven_fills, int_fnd, ven_fnd, int_tr, ven_rc, int_bal, ven_bal,
        now_ms=T_NOW_MS,
        run_id="order-invariance",
    )
    cert_b = run_full_settlement_reconciliation(
        list(reversed(int_fills)),
        list(reversed(ven_fills)),
        list(reversed(int_fnd)),
        list(reversed(ven_fnd)),
        list(reversed(int_tr)),
        list(reversed(ven_rc)),
        list(reversed(int_bal)),
        list(reversed(ven_bal)),
        now_ms=T_NOW_MS,
        run_id="order-invariance",
    )
    assert cert_a["certificate_sha256"] == cert_b["certificate_sha256"]
    assert cert_a["cert_payload_sha256"] == cert_b["cert_payload_sha256"]


# ---------------------------------------------------------------------------
# 2. Ghost Fill / Missing External Fill After Outage -> Halt Openings, Keep Reductions!
# ---------------------------------------------------------------------------

def test_missing_external_fill_and_ghost_internal_fill_after_outage_halts_openings_only():
    int_fills, ven_fills, int_fnd, ven_fnd, int_tr, ven_rc, int_bal, ven_bal = _clean_3venue_fixture()

    # Add an external fill executed on Hyperliquid during WS disconnect (missing from internal OMS).
    ven_fills.append(
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("0.35000000"),
            price=Decimal("90500.00"),
            ts_ms=T_NOW_MS - 30_000,
            cloid="0xdeadbeef111122223333444455556666",
            trade_id="hl-tr-disconnect-999",
            realized_fee_usd=Decimal("14.25"),
            liquidity="taker",
        )
    )
    # Add a ghost internal fill on OKX never confirmed by venue.
    int_fills.append(
        InternalFill(
            venue="okx",
            symbol="SOL",
            side="buy",
            qty=Decimal("50.00000000"),
            price=Decimal("201.00"),
            ts_ms=T_NOW_MS - 25_000,
            cloid="apexokx-ghost-999",
            trade_id="okx-tr-ghost-999",
            modeled_fee_bp=Decimal("2.00"),
            liquidity="maker",
        )
    )
    # Post-outage venue balance reflects the unknown +0.35 BTC fill on Hyperliquid.
    ven_bal[0] = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("999825.00"),
        positions={"BTC": Decimal("2.85000000")},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("999825.00"),
        perp_account_value=Decimal("285000.00"),
    )

    cert = run_full_settlement_reconciliation(
        int_fills, ven_fills, int_fnd, ven_fnd, int_tr, ven_rc, int_bal, ven_bal,
        now_ms=T_NOW_MS,
    )
    assert cert["status"] == STATUS_RECON_BREAK_HALT
    assert cert["openings_allowed"] is False
    assert cert["reductions_allowed"] is True
    assert "MISSING_EXTERNAL_FILL" in cert["break_codes"]
    assert "GHOST_INTERNAL_FILL" in cert["break_codes"]
    assert "OUTAGE_EQUITY_DIVERGENCE" in cert["break_codes"]
    assert "OUTAGE_POSITION_DIVERGENCE" in cert["break_codes"]
    assert cert["subsystems"]["fills_and_fees"]["counts"]["missing_external_fills"] == 1
    assert cert["subsystems"]["fills_and_fees"]["counts"]["ghost_internal_fills"] == 1
    assert Decimal(cert["discrepancy_breakdown"]["abs_equity_discrepancy_usd"]) == Decimal("175.00")
    assert Decimal(cert["discrepancy_breakdown"]["position_qty_abs_discrepancy"]) == Decimal("0.35000000")


def test_cloid_partial_fill_aggregation_and_duplicate_venue_trade_id_dedup():
    # Single internal order (1.0 BTC) executed as 2 partial venue fills on same cloid + 1 WS reconnect replay.
    int_fills = [
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("1.00000000"),
            price=Decimal("90000.00"),
            ts_ms=T_ANCHOR_MS - 100_000,
            cloid="0x1234567890abcdef1234567890abcdef",
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        )
    ]
    partial_1 = VenueFill(
        venue="hyperliquid",
        symbol="BTC",
        side="buy",
        qty=Decimal("0.40000000"),
        price=Decimal("90000.00"),
        ts_ms=T_ANCHOR_MS - 100_000,
        cloid="0x1234567890abcdef1234567890abcdef",
        trade_id="hl-partial-1",
        realized_fee_usd=Decimal("5.40"),
        liquidity="maker",
    )
    partial_2 = VenueFill(
        venue="hyperliquid",
        symbol="BTC",
        side="buy",
        qty=Decimal("0.60000000"),
        price=Decimal("90000.00"),
        ts_ms=T_ANCHOR_MS - 99_500,
        cloid="0x1234567890abcdef1234567890abcdef",
        trade_id="hl-partial-2",
        realized_fee_usd=Decimal("8.10"),
        liquidity="maker",
    )
    # Re-emit exact duplicate of partial_1 (WS reconnect replay).
    res = reconcile_fills_and_fees(int_fills, [partial_1, partial_2, partial_1])
    assert res["status"] == STATUS_CLEAN
    assert res["counts"]["duplicate_venue_trade_ids_deduped"] == 1
    assert res["counts"]["matched_groups"] == 1
    assert res["totals"]["fee_drift_usd"] == "0.00"

    # Conflicting duplicate venue trade_id MUST fail closed!
    conflicting = VenueFill(
        venue="hyperliquid",
        symbol="BTC",
        side="buy",
        qty=Decimal("0.50000000"),  # conflicts with 0.40000000!
        price=Decimal("90000.00"),
        ts_ms=T_ANCHOR_MS - 100_000,
        cloid="0x1234567890abcdef1234567890abcdef",
        trade_id="hl-partial-1",
        realized_fee_usd=Decimal("6.75"),
        liquidity="maker",
    )
    res_conflict = reconcile_fills_and_fees(int_fills, [partial_1, conflicting, partial_2])
    assert res_conflict["status"] == STATUS_RECON_BREAK_HALT
    assert res_conflict["openings_allowed"] is False
    assert res_conflict["reductions_allowed"] is True
    assert any(b["code"] == "CONFLICTING_DUPLICATE_VENUE_TRADE_ID" for b in res_conflict["breaks"])


# ---------------------------------------------------------------------------
# 3. Fee-Tier & Rebate Drift (WARN vs HALT)
# ---------------------------------------------------------------------------

def test_fee_tier_drift_halt_4_5bp_vs_1_5bp_and_warn_tier_and_vip_rebate_drift():
    # Case A: 4.50 bp billed vs 1.50 bp modeled -> +3.00 bp >= 2.00 bp halt threshold -> RECON_BREAK_HALT
    int_halt = [
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("1.00000000"),
            price=Decimal("100000.00"),
            ts_ms=T_ANCHOR_MS - 60_000,
            trade_id="hl-fee-halt-1",
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        )
    ]
    ven_halt = [
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("1.00000000"),
            price=Decimal("100000.00"),
            ts_ms=T_ANCHOR_MS - 60_000,
            trade_id="hl-fee-halt-1",
            realized_fee_usd=Decimal("45.00"),  # 4.50 bp vs modeled $15.00 (1.50 bp)
            liquidity="taker",
        )
    ]
    r_halt = reconcile_fills_and_fees(
        int_halt,
        ven_halt,
        fee_drift_warn_bp=Decimal("0.50"),
        fee_drift_halt_bp=Decimal("2.00"),
    )
    assert r_halt["status"] == STATUS_RECON_BREAK_HALT
    assert r_halt["openings_allowed"] is False
    assert r_halt["reductions_allowed"] is True
    assert r_halt["totals"]["weighted_modeled_fee_bp"] == "1.5000"
    assert r_halt["totals"]["weighted_realized_fee_bp"] == "4.5000"
    assert r_halt["totals"]["weighted_fee_drift_bp"] == "3.0000"
    assert r_halt["totals"]["fee_drift_usd"] == "30.00"
    assert any(b["code"] == "FEE_DRIFT_HALT" for b in r_halt["breaks"])

    # Case B: VIP rebate drift (-0.30 bp modeled rebate vs +1.00 bp billed -> +1.30 bp -> WARN_FEE_DRIFT)
    int_warn = [
        InternalFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("100.00000000"),
            price=Decimal("3000.00"),
            ts_ms=T_ANCHOR_MS - 60_000,
            trade_id="bn-fee-warn-1",
            modeled_fee_bp=Decimal("-0.30"),  # -$9.00 VIP rebate expected
            liquidity="maker",
        )
    ]
    ven_warn = [
        VenueFill(
            venue="binance",
            symbol="ETH",
            side="sell",
            qty=Decimal("100.00000000"),
            price=Decimal("3000.00"),
            ts_ms=T_ANCHOR_MS - 60_000,
            trade_id="bn-fee-warn-1",
            realized_fee_usd=Decimal("30.00"),  # +1.00 bp charged instead of rebate
            liquidity="maker",
        )
    ]
    r_warn = reconcile_fills_and_fees(
        int_warn,
        ven_warn,
        fee_drift_warn_bp=Decimal("0.50"),
        fee_drift_halt_bp=Decimal("2.00"),
    )
    assert r_warn["status"] == STATUS_WARN_FEE_DRIFT
    assert r_warn["openings_allowed"] is True
    assert r_warn["reductions_allowed"] is True
    assert r_warn["totals"]["weighted_modeled_fee_bp"] == "-0.3000"
    assert r_warn["totals"]["weighted_realized_fee_bp"] == "1.0000"
    assert r_warn["totals"]["weighted_fee_drift_bp"] == "1.3000"
    assert r_warn["totals"]["fee_drift_usd"] == "39.00"
    assert any(b["code"] == "FEE_DRIFT_WARN" for b in r_warn["breaks"])


# ---------------------------------------------------------------------------
# 4. Funding Duplicate Settlement-ID Dedup, Sign Convention & Clock Coverage
# ---------------------------------------------------------------------------

def test_funding_duplicate_settlement_id_dedup_and_conflict_rejection():
    int_ev = InternalFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="hl-fnd-dup-001",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("2.00000000"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.00005000"),
        payment_usd=Decimal("-9.00"),
        interval_h=1,
    )
    ven_ev = VenueFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="hl-fnd-dup-001",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("2.00000000"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.00005000"),
        payment_usd=Decimal("-9.00"),
        interval_h=1,
    )
    # Identical duplicate emitted twice by venue -> deduplicated cleanly, NOT double-counted!
    res = reconcile_funding_statements([int_ev], [ven_ev, ven_ev])
    assert res["status"] == STATUS_CLEAN
    assert res["counts"]["duplicate_venue_settlement_ids_rejected"] == 1
    assert res["totals"]["internal_funding_usd"] == "-9.00"
    assert res["totals"]["venue_funding_usd"] == "-9.00"
    assert res["totals"]["net_discrepancy_usd"] == "0.00"
    assert res["duplicate_venue_settlement_ids_rejected"] == ["hyperliquid:hl-fnd-dup-001"]

    # Strict mode can also halt on any duplicate settlement ID.
    res_strict = reconcile_funding_statements([int_ev], [ven_ev, ven_ev], halt_on_duplicate_id=True)
    assert res_strict["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "DUPLICATE_FUNDING_SETTLEMENT_ID" for b in res_strict["breaks"])

    # Conflicting duplicate settlement ID ALWAYS halts regardless of strict flag!
    ven_conflict = VenueFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="hl-fnd-dup-001",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("2.00000000"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.00010000"),
        payment_usd=Decimal("-18.00"),
        interval_h=1,
    )
    res_conf = reconcile_funding_statements([int_ev], [ven_ev, ven_conflict])
    assert res_conf["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "CONFLICTING_DUPLICATE_FUNDING_ID" for b in res_conf["breaks"])


def test_funding_sign_convention_off_clock_and_interval_coverage():
    # Positive rate with LONG position booking POSITIVE payment violates `positive rate = long pays`!
    bad_sign_ev = VenueFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="bn-bad-sign",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.00010000"),
        payment_usd=Decimal("9.00"),  # WRONG SIGN: long MUST pay (-9.00)!
        interval_h=8,
    )
    res_sign = reconcile_funding_statements([], [bad_sign_ev])
    assert res_sign["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "FUNDING_SIGN_CONVENTION_BREACH" for b in res_sign["breaks"])

    # Unexpected off-clock funding window (Binance 8h symbol charged at 09:00 UTC instead of 08:00/16:00).
    off_clock_ts = T_ANCHOR_MS + 3_600_000  # 09:00 UTC
    off_clock_int = InternalFundingEvent(
        venue="binance",
        symbol="ETH",
        settlement_id="bn-off-clock",
        settlement_ts_ms=off_clock_ts,
        position_qty=Decimal("-10.00000000"),
        mark_price=Decimal("3000.00"),
        funding_rate=Decimal("0.00010000"),
        payment_usd=Decimal("3.00"),
        interval_h=8,
    )
    off_clock_ven = VenueFundingEvent(
        venue="binance",
        symbol="ETH",
        settlement_id="bn-off-clock",
        settlement_ts_ms=off_clock_ts,
        position_qty=Decimal("-10.00000000"),
        mark_price=Decimal("3000.00"),
        funding_rate=Decimal("0.00010000"),
        payment_usd=Decimal("3.00"),
        interval_h=8,
    )
    res_clock = reconcile_funding_statements([off_clock_int], [off_clock_ven])
    assert res_clock["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "UNEXPECTED_FUNDING_WINDOW" for b in res_clock["breaks"])

    # Interval coverage gap: 3-hour window on Hyperliquid (1h clock) with middle hour missing!
    h0 = T_ANCHOR_MS
    h2 = T_ANCHOR_MS + 2 * 3_600_000
    ev0 = InternalFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="hl-h0",
        settlement_ts_ms=h0,
        position_qty=Decimal("1.0"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.0000125"),
        payment_usd=Decimal("-1.13"),
        interval_h=1,
    )
    ev2 = InternalFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="hl-h2",
        settlement_ts_ms=h2,
        position_qty=Decimal("1.0"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.0000125"),
        payment_usd=Decimal("-1.13"),
        interval_h=1,
    )
    res_cov = reconcile_funding_statements(
        [ev0, ev2],
        [
            VenueFundingEvent(**ev0.__dict__),
            VenueFundingEvent(**ev2.__dict__),
        ],
        window_start_ms=h0,
        window_end_ms=h2,
    )
    assert res_cov["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "MISSING_FUNDING_INTERVAL_COVERAGE" for b in res_cov["breaks"])
    assert res_cov["interval_coverage"]["hyperliquid:BTC"]["missing_slot_timestamps_ms"] == [
        T_ANCHOR_MS + 3_600_000
    ]


# ---------------------------------------------------------------------------
# 5. Overdue Stranded Bridge Transfer, Conservation Break & Unified Account Invariant
# ---------------------------------------------------------------------------

def test_overdue_stranded_bridge_transfer_and_conservation_break():
    _, _, _, _, _, _, int_bal, ven_bal = _clean_3venue_fixture()

    # Transfer 1: Stranded past 30-min SLA (initiated 45 min ago, no receipt -> TRANSFER_OVERDUE_HALT)
    # Transfer 2: In-flight within 30-min SLA (initiated 10 min ago -> IN_TRANSIT_WITHIN_SLA, non-halting)
    stranded = InternalTransfer(
        transfer_id="tr-bridge-stranded",
        source_venue="hyperliquid",
        dest_venue="binance",
        asset="USDC",
        outflow_amount=Decimal("250000.00"),
        expected_fee_amount=Decimal("2.50"),
        initiated_ts_ms=T_NOW_MS - 2_700_000,  # 45 min > 30 min SLA
        rail="arbitrum_cctp",
    )
    within_sla = InternalTransfer(
        transfer_id="tr-bridge-pending",
        source_venue="binance",
        dest_venue="okx",
        asset="USDT",
        outflow_amount=Decimal("50000.00"),
        expected_fee_amount=Decimal("1.00"),
        initiated_ts_ms=T_NOW_MS - 600_000,    # 10 min <= 30 min SLA
        rail="cex_withdraw",
    )
    res = reconcile_transfers_and_outage(
        [stranded, within_sla],
        [],
        int_bal,
        ven_bal,
        now_ms=T_NOW_MS,
        max_transit_sla_ms=1_800_000,
    )
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert res["openings_allowed"] is False
    assert res["reductions_allowed"] is True
    assert any(b["code"] == "TRANSFER_OVERDUE_HALT" for b in res["breaks"])
    assert res["counts"]["overdue_transfers"] == 1
    assert res["counts"]["in_transit_within_sla"] == 1
    assert res["totals"]["overdue_transfer_usd"] == "250000.00"
    assert res["totals"]["in_transit_within_sla_usd"] == "50000.00"

    # Transfer conservation break: outflow ($10,000.00) != inflow ($9,950.00) + fee ($2.00)
    bad_tr = InternalTransfer(
        transfer_id="tr-cons-break",
        source_venue="hyperliquid",
        dest_venue="okx",
        asset="USDC",
        outflow_amount=Decimal("10000.00"),
        initiated_ts_ms=T_NOW_MS - 300_000,
    )
    bad_rc = VenueTransferReceipt(
        transfer_id="tr-cons-break",
        dest_venue="okx",
        asset="USDC",
        inflow_amount=Decimal("9950.00"),
        fee_amount=Decimal("2.00"),
        credited_ts_ms=T_NOW_MS - 60_000,
    )
    res_cons = reconcile_transfers_and_outage(
        [bad_tr], [bad_rc], int_bal, ven_bal, now_ms=T_NOW_MS
    )
    assert res_cons["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "TRANSFER_CONSERVATION_BREAK" for b in res_cons["breaks"])
    assert res_cons["totals"]["transfer_conservation_discrepancy_usd"] == "48.00"


def test_unified_account_double_count_fails_closed():
    # Per GROUND_TRUTH.md §1.1: under unifiedAccount, equity == spot_usdc (NEVER spot + perp).
    bad_hl = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("1250000.00"),  # Wrongly added spot + perp!
        positions={"BTC": Decimal("1.0")},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("1000000.00"),
        perp_account_value=Decimal("250000.00"),
    )
    res = reconcile_transfers_and_outage([], [], [bad_hl], [bad_hl], now_ms=T_NOW_MS)
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH" for b in res["breaks"])


# ---------------------------------------------------------------------------
# 6. Security, Execution Guards, Fail-Closed NaN/Inf/Bool/Stale Clock & Exact Decimal
# ---------------------------------------------------------------------------

def test_live_true_raises_permission_error_everywhere():
    fixture = _clean_3venue_fixture()
    with pytest.raises(PermissionError):
        reconcile_fills_and_fees(fixture[0], fixture[1], live=True)
    with pytest.raises(PermissionError):
        reconcile_funding_statements(fixture[2], fixture[3], live=True)
    with pytest.raises(PermissionError):
        reconcile_transfers_and_outage(fixture[4], fixture[5], fixture[6], fixture[7], now_ms=T_NOW_MS, live=True)
    with pytest.raises(PermissionError):
        run_full_settlement_reconciliation(*fixture, now_ms=T_NOW_MS, live=True)
    with pytest.raises(PermissionError):
        build_settlement_reconciler_summary(live=True)


def test_assert_no_secrets_rejects_keys_and_patterns_without_echoing():
    # Secret key name nested inside dict
    secret_val = "TOP-SECRET-VALUE-99999"
    with pytest.raises(ValueError) as exc_key:
        assert_no_secrets({"nested": [{"api_secret": secret_val}]})
    assert "$.nested[0].api_secret" in str(exc_key.value)
    assert secret_val not in str(exc_key.value)

    # CamelCase privateKey field name
    with pytest.raises(ValueError) as exc_camel:
        assert_no_secrets({"wallet": {"privateKey": "should-never-echo"}})
    assert "should-never-echo" not in str(exc_camel.value)

    # Embedded credential pattern in value string (constructed dynamically)
    fake_bearer = "Bearer " + "A" * 24
    with pytest.raises(ValueError) as exc_val:
        assert_no_secrets({"note": fake_bearer})
    assert fake_bearer not in str(exc_val.value)

    fake_hex_key = "0x" + ("ab" * 32)
    with pytest.raises(ValueError):
        assert_no_secrets({"memo": fake_hex_key})

    # Public on-chain tx_hash is allowed while non-tx_hash fields reject 64-hex literals.
    assert_no_secrets({"tx_hash": fake_hex_key})

    # Dict-based fill input containing secret field is rejected by reconciler.
    with pytest.raises(ValueError):
        reconcile_fills_and_fees(
            [
                {
                    "venue": "hyperliquid",
                    "symbol": "BTC",
                    "side": "buy",
                    "qty": "1",
                    "price": "90000",
                    "ts_ms": T_ANCHOR_MS,
                    "trade_id": "t1",
                    "signing_key": "never-allowed",
                }
            ],
            [],
        )


def test_nan_inf_bool_and_stale_clock_fail_closed():
    # NaN / Inf / bool rejected as numeric fields.
    for bad_num in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False):
        with pytest.raises(ValueError):
            InternalFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=bad_num,  # type: ignore[arg-type]
                price=Decimal("90000"),
                ts_ms=T_ANCHOR_MS,
                trade_id="t-bad",
            )

    # Bool rejected as timestamp / now_ms.
    with pytest.raises(ValueError):
        reconcile_transfers_and_outage([], [], [], [], now_ms=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("1"),
            price=Decimal("90000"),
            ts_ms=True,  # type: ignore[arg-type]
            trade_id="t-bad-ts",
        )

    # Stale balance snapshot -> fail-closed RECON_BREAK_HALT (STALE_SNAPSHOT_HALT).
    stale_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("100000.00"),
        positions={"BTC": Decimal("1.0")},
        snapshot_ts_ms=T_NOW_MS - 900_000,  # 15 min old > 5 min default max_snapshot_age_ms
    )
    res_stale = reconcile_transfers_and_outage([], [], [stale_snap], [stale_snap], now_ms=T_NOW_MS)
    assert res_stale["status"] == STATUS_RECON_BREAK_HALT
    assert res_stale["openings_allowed"] is False
    assert res_stale["reductions_allowed"] is True
    assert any(b["code"] == "STALE_SNAPSHOT_HALT" for b in res_stale["breaks"])

    # Missing snapshot timestamp -> fail-closed MISSING_SNAPSHOT_TIMESTAMP.
    missing_ts_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("100000.00"),
        positions={},
        snapshot_ts_ms=None,
    )
    res_missing = reconcile_transfers_and_outage([], [], [missing_ts_snap], [missing_ts_snap], now_ms=T_NOW_MS)
    assert res_missing["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "MISSING_SNAPSHOT_TIMESTAMP" for b in res_missing["breaks"])

    # Excessive clock skew (> 5,000 ms) & future timestamp -> fail-closed CLOCK_SKEW_HALT.
    skew_snap = VenueBalanceSnapshot(
        venue="binance",
        equity_usd=Decimal("100000.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS + 15_000,  # 15s in future > 5s skew limit
        clock_skew_ms=15_000,
    )
    res_skew = reconcile_transfers_and_outage([], [], [skew_snap], [skew_snap], now_ms=T_NOW_MS)
    assert res_skew["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "CLOCK_SKEW_HALT" for b in res_skew["breaks"])


def test_exact_decimal_round_half_up_cent_reconciliation():
    # Exact ROUND_HALF_UP behavior on midpoint cents and 1e-8 base qty.
    assert quantize_usd(Decimal("0.005")) == Decimal("0.01")
    assert quantize_usd(Decimal("1.235")) == Decimal("1.24")
    assert quantize_usd(Decimal("-1.235")) == Decimal("-1.24")
    assert quantize_usd(Decimal("-0.0001")) == Decimal("0.00")
    assert quantize_qty(Decimal("0.000000015")) == Decimal("0.00000002")
    assert quantize_bp(Decimal("1.23455")) == Decimal("1.2346")

    # Sub-cent multi-fill exact conservation: 3 partial fills with $0.334 fee each == $1.002 -> $1.00 exact,
    # whereas binary float / premature cent rounding ($0.33 * 3 = $0.99) would falsely drift!
    int_fills = [
        InternalFill(
            venue="hyperliquid",
            symbol="SOL",
            side="buy",
            qty=Decimal("10.00000000"),
            price=Decimal("222.66666667"),
            ts_ms=T_ANCHOR_MS - 10_000 + i,
            trade_id=f"hl-subcent-{i}",
            modeled_fee_usd=Decimal("0.334"),
            liquidity="maker",
        )
        for i in range(3)
    ]
    ven_fills = [
        VenueFill(
            venue="hyperliquid",
            symbol="SOL",
            side="buy",
            qty=Decimal("10.00000000"),
            price=Decimal("222.66666667"),
            ts_ms=T_ANCHOR_MS - 10_000 + i,
            trade_id=f"hl-subcent-{i}",
            realized_fee_usd=Decimal("0.334"),
            liquidity="maker",
        )
        for i in range(3)
    ]
    res = reconcile_fills_and_fees(int_fills, ven_fills)
    assert res["status"] == STATUS_CLEAN
    assert res["totals"]["modeled_fee_usd"] == "1.00"
    assert res["totals"]["realized_fee_usd"] == "1.00"
    assert res["totals"]["fee_drift_usd"] == "0.00"
    assert res["totals"]["weighted_fee_drift_bp"] == "0.0000"


# ---------------------------------------------------------------------------
# 7. Built-In Multi-Venue Outage Replay & Hash-Chain Summary Verification
# ---------------------------------------------------------------------------

def test_build_settlement_reconciler_summary_proves_100pct_break_detection_and_valid_chain():
    summary = build_settlement_reconciler_summary()

    assert summary["schema_version"] == SCHEMA_VERSION
    assert summary["execution_mode"] == EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert summary["paper_shadow_only"] is True
    assert summary["live_order_capable"] is False
    assert summary["is_live_data"] is False
    assert summary["live_claims"] is False
    assert summary["chain_verified"] is True
    assert summary["chain_verification_reason"] == "OK"

    audit = summary["replay_audit"]
    assert audit["detection_rate"] == "1.0000"
    assert audit["detection_rate_pct"] == "100.00"
    assert audit["duplicate_funding_settlement_deduped"] is True
    assert audit["clean_baseline_status"] == STATUS_CLEAN
    assert audit["clean_baseline_discrepancy_usd"] == "0.00"
    assert audit["incident_replay_status"] == STATUS_RECON_BREAK_HALT
    assert audit["incident_openings_allowed"] is False
    assert audit["incident_reductions_allowed"] is True

    clean_cert = summary["scenarios"]["clean_3venue_baseline"]
    incident_cert = summary["scenarios"]["multi_venue_outage_and_breaks_replay"]
    assert incident_cert["prev_cert_hash"] == clean_cert["certificate_sha256"]

    ok, reason = verify_reconciliation_chain([clean_cert, incident_cert])
    assert ok is True
    assert reason == "OK"

    # Reversing chain breaks hash-chain linkage immediately.
    bad_ok, bad_reason = verify_reconciliation_chain([incident_cert, clean_cert])
    assert bad_ok is False
    assert "prev_cert_hash_mismatch" in bad_reason

    # Determinism: calling twice produces identical hashes bit-for-bit.
    summary_2 = build_settlement_reconciler_summary()
    assert summary["certificate_chain_hashes"] == summary_2["certificate_chain_hashes"]

    # Strict RFC-8259 JSON round-trip check.
    encoded = json.dumps(summary, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["certificate_chain_hashes"] == summary["certificate_chain_hashes"]


# ---------------------------------------------------------------------------
# 8. Additional Edge-Case & Boundary Regression Tests
# ---------------------------------------------------------------------------

def test_fill_qty_price_side_symbol_mismatches_and_dict_ingestion():
    # Dict-based ingestion with qty mismatch must not raise spurious fee drift when bps match.
    r_qty = reconcile_fills_and_fees(
        [
            {
                "venue": "binance",
                "symbol": "BTC",
                "side": "buy",
                "qty": "1.00000000",
                "price": "90000.00",
                "ts_ms": T_ANCHOR_MS - 10_000,
                "trade_id": "bn-qty-1",
                "modeled_fee_bp": "2.00",
                "liquidity": "maker",
            }
        ],
        [
            {
                "venue": "binance",
                "symbol": "BTC",
                "side": "buy",
                "qty": "1.50000000",
                "price": "90000.00",
                "ts_ms": T_ANCHOR_MS - 10_000,
                "trade_id": "bn-qty-1",
                "realized_fee_bp": "2.00",
                "liquidity": "maker",
            }
        ],
    )
    assert r_qty["status"] == STATUS_RECON_BREAK_HALT
    codes = {b["code"] for b in r_qty["breaks"]}
    assert "FILL_QTY_MISMATCH" in codes
    assert "FEE_DRIFT_WARN" not in codes
    assert "FEE_DRIFT_HALT" not in codes

    # Price, side, and symbol mismatches all trigger RECON_BREAK_HALT with reductions_allowed=True.
    r_misc = reconcile_fills_and_fees(
        [
            InternalFill("okx", "ETH", "buy", Decimal("10"), Decimal("3000"), T_ANCHOR_MS, trade_id="okx-p1", modeled_fee_bp=Decimal("2.0")),
            InternalFill("okx", "SOL", "buy", Decimal("10"), Decimal("200"), T_ANCHOR_MS, trade_id="okx-s1", modeled_fee_bp=Decimal("2.0")),
        ],
        [
            VenueFill("okx", "ETH", "buy", Decimal("10"), Decimal("3015"), T_ANCHOR_MS, trade_id="okx-p1", realized_fee_bp=Decimal("2.0")),
            VenueFill("okx", "AVAX", "sell", Decimal("10"), Decimal("200"), T_ANCHOR_MS, trade_id="okx-s1", realized_fee_bp=Decimal("2.0")),
        ],
    )
    assert r_misc["status"] == STATUS_RECON_BREAK_HALT
    assert r_misc["openings_allowed"] is False
    assert r_misc["reductions_allowed"] is True
    misc_codes = {b["code"] for b in r_misc["breaks"]}
    assert {"FILL_PRICE_MISMATCH", "FILL_SYMBOL_MISMATCH", "FILL_SIDE_MISMATCH"}.issubset(misc_codes)


def test_post_outage_exact_tolerance_boundaries_and_missing_venue_snapshot():
    # Exact boundary: $1.00 equity diff and 1e-6 position diff are WITHIN tolerance -> CLEAN.
    i_ok = {
        "hyperliquid": {
            "equity_usd": "500000.00",
            "positions": {"BTC": "1.00000000"},
            "snapshot_ts_ms": T_NOW_MS - 1_000,
        }
    }
    v_ok = {
        "hyperliquid": {
            "equity_usd": "499999.00",
            "positions": {"BTC": "0.99999900"},
            "snapshot_ts_ms": T_NOW_MS - 1_000,
        }
    }
    r_ok = reconcile_transfers_and_outage([], [], i_ok, v_ok, now_ms=T_NOW_MS)
    assert r_ok["status"] == STATUS_CLEAN
    assert r_ok["openings_allowed"] is True

    # Just over boundary: $1.01 equity diff and 2e-6 position diff -> RECON_BREAK_HALT.
    v_over = {
        "hyperliquid": {
            "equity_usd": "499998.99",
            "positions": {"BTC": "0.99999800"},
            "snapshot_ts_ms": T_NOW_MS - 1_000,
        }
    }
    r_over = reconcile_transfers_and_outage([], [], i_ok, v_over, now_ms=T_NOW_MS)
    assert r_over["status"] == STATUS_RECON_BREAK_HALT
    assert r_over["openings_allowed"] is False
    assert r_over["reductions_allowed"] is True
    over_codes = {b["code"] for b in r_over["breaks"]}
    assert {"OUTAGE_EQUITY_DIVERGENCE", "OUTAGE_POSITION_DIVERGENCE"}.issubset(over_codes)

    # Missing venue snapshot after outage & unknown venue snapshot both fail closed.
    r_miss = reconcile_transfers_and_outage(
        [],
        [],
        i_ok,
        {
            "deribit": {
                "equity_usd": "100000.00",
                "positions": {},
                "snapshot_ts_ms": T_NOW_MS - 1_000,
            }
        },
        now_ms=T_NOW_MS,
    )
    assert r_miss["status"] == STATUS_RECON_BREAK_HALT
    miss_codes = {b["code"] for b in r_miss["breaks"]}
    assert {"MISSING_VENUE_SNAPSHOT", "UNKNOWN_VENUE_SNAPSHOT"}.issubset(miss_codes)


def test_sub_interval_double_charge_under_distinct_funding_ids_and_cert_safety_tamper():
    # Two distinct settlement IDs at the exact same timestamp on Binance -> UNEXPECTED_FUNDING_WINDOW!
    ev1 = VenueFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="bn-dup-a",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.0"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.0001"),
        payment_usd=Decimal("-9.00"),
        interval_h=8,
    )
    ev2 = VenueFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="bn-dup-b",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.0"),
        mark_price=Decimal("90000.00"),
        funding_rate=Decimal("0.0001"),
        payment_usd=Decimal("-9.00"),
        interval_h=8,
    )
    r_sub = reconcile_funding_statements([], [ev1, ev2])
    assert r_sub["status"] == STATUS_RECON_BREAK_HALT
    assert any(b["code"] == "UNEXPECTED_FUNDING_WINDOW" for b in r_sub["breaks"])

    # Certificate verifier rejects tampered reductions_allowed or live_order_capable.
    cert = run_full_settlement_reconciliation(*_clean_3venue_fixture(), now_ms=T_NOW_MS)
    for field_name, bad_val in (
        ("reductions_allowed", False),
        ("live_order_capable", True),
        ("execution_mode", "LIVE_MAINNET"),
        ("openings_allowed", False),
    ):
        bad_cert = copy.deepcopy(cert)
        bad_cert[field_name] = bad_val
        ok, _ = verify_reconciliation_certificate(bad_cert)
        assert ok is False


# ---------------------------------------------------------------------------
# 9. Wave 16 Adversarial Audit Regression Tests (Findings #5, #6, #19, #20)
# ---------------------------------------------------------------------------

def test_finding_5_empty_run_and_missing_expected_venue_fail_closed():
    """Finding #5: Empty 8-input run and omitted expected venues/accounts must fail closed."""
    # Probe A: All 8 inputs empty -> MUST NOT certify CLEAN; openings blocked, reductions allowed.
    empty_cert = run_full_settlement_reconciliation(
        [], [], [], [], [], [], [], [],
        now_ms=T_NOW_MS,
        run_id="audit-probe-empty-run",
    )
    assert empty_cert["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert empty_cert["status"] != STATUS_CLEAN
    assert empty_cert["openings_allowed"] is False
    assert empty_cert["reductions_allowed"] is True
    assert empty_cert["evidence_coverage"]["complete"] is False
    assert empty_cert["evidence_coverage"]["snapshot_evidence_present"] is False
    assert "EMPTY_SETTLEMENT_EVIDENCE" in empty_cert["break_codes"]
    assert empty_cert["break_counts"]["halt"] >= 1

    # The honest fail-closed HALT certificate itself verifies cryptographically...
    ok_halt, reason_halt = verify_reconciliation_certificate(empty_cert, expected_prev_hash=GENESIS_HASH)
    assert ok_halt is True
    assert reason_halt == "OK"

    # ...and forging a CLEAN status onto an empty-evidence certificate is rejected by verifier.
    forged_clean = copy.deepcopy(empty_cert)
    forged_clean["status"] = STATUS_CLEAN
    forged_clean["openings_allowed"] = True
    ok_forged, _ = verify_reconciliation_certificate(forged_clean)
    assert ok_forged is False

    # Standalone transfer/outage engine with empty balance snapshots also fails closed.
    empty_outage = reconcile_transfers_and_outage([], [], [], [], now_ms=T_NOW_MS)
    assert empty_outage["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert empty_outage["openings_allowed"] is False
    assert empty_outage["reductions_allowed"] is True
    assert any(b["code"] == "EMPTY_SETTLEMENT_EVIDENCE" for b in empty_outage["breaks"])

    # Probe B: Both internal and external snapshot feeds silently omit an expected venue ("okx").
    hl_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("500000.00"),
        positions={"BTC": Decimal("1.00000000")},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("500000.00"),
        perp_account_value=Decimal("100000.00"),
    )
    bn_snap = VenueBalanceSnapshot(
        venue="binance",
        equity_usd=Decimal("400000.00"),
        positions={"ETH": Decimal("-10.00000000")},
        snapshot_ts_ms=T_NOW_MS - 5_000,
    )
    omitted_cert = run_full_settlement_reconciliation(
        [], [], [], [], [], [],
        [hl_snap, bn_snap],
        [hl_snap, bn_snap],
        now_ms=T_NOW_MS,
        expected_venues=["hyperliquid", "binance", "okx"],
        run_id="audit-probe-missing-expected-venue",
    )
    assert omitted_cert["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert omitted_cert["status"] != STATUS_CLEAN
    assert omitted_cert["openings_allowed"] is False
    assert omitted_cert["reductions_allowed"] is True
    assert "MISSING_EXPECTED_VENUE_SNAPSHOT" in omitted_cert["break_codes"]
    assert omitted_cert["evidence_coverage"]["complete"] is False
    assert omitted_cert["evidence_coverage"]["missing_expected_internal"] == ["okx"]
    assert omitted_cert["evidence_coverage"]["missing_expected_venue"] == ["okx"]

    # Probe C: Expected account roster detects omitted subaccount on both sides, passes when complete.
    acct_main = VenueBalanceSnapshot(
        venue="binance",
        account_id="main",
        equity_usd=Decimal("300000.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
    )
    acct_sub = VenueBalanceSnapshot(
        venue="binance",
        account_id="sub1",
        equity_usd=Decimal("150000.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
    )
    res_acct_miss = reconcile_transfers_and_outage(
        [], [], [acct_main], [acct_main],
        now_ms=T_NOW_MS,
        expected_accounts=["binance:main", "binance:sub1"],
    )
    assert res_acct_miss["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert res_acct_miss["openings_allowed"] is False
    assert any(b["code"] == "MISSING_EXPECTED_ACCOUNT_SNAPSHOT" for b in res_acct_miss["breaks"])

    res_acct_ok = reconcile_transfers_and_outage(
        [], [], [acct_main, acct_sub], [acct_main, acct_sub],
        now_ms=T_NOW_MS,
        expected_accounts=["binance:main", "binance:sub1"],
    )
    assert res_acct_ok["status"] == STATUS_CLEAN
    assert res_acct_ok["openings_allowed"] is True
    assert res_acct_ok["evidence_coverage"]["complete"] is True

    # Probe D: Explicitly empty declared expected_venues roster fails closed even with snapshots.
    res_empty_roster = reconcile_transfers_and_outage(
        [], [], [bn_snap], [bn_snap],
        now_ms=T_NOW_MS,
        expected_venues=[],
    )
    assert res_empty_roster["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert res_empty_roster["openings_allowed"] is False
    assert any(b["code"] == "EMPTY_EXPECTED_ROSTER" for b in res_empty_roster["breaks"])

    # Probe E: Active fill venue omitted from both snapshot feeds fails closed even without explicit roster.
    int_fills, ven_fills, _, _, _, _, _, _ = _clean_3venue_fixture()
    res_active_omitted = run_full_settlement_reconciliation(
        int_fills, ven_fills, [], [], [], [],
        [hl_snap, bn_snap],
        [hl_snap, bn_snap],
        now_ms=T_NOW_MS,
    )
    assert res_active_omitted["status"] == STATUS_INCOMPLETE_EVIDENCE_HALT
    assert res_active_omitted["openings_allowed"] is False
    assert "MISSING_ACTIVE_VENUE_SNAPSHOT" in res_active_omitted["break_codes"]
    assert res_active_omitted["evidence_coverage"]["missing_active_venues"] == ["okx"]


def test_finding_6_funding_identity_conflict_different_instrument_hour_and_interval():
    """Finding #6: Shared settlement_id across BTC@T vs ETH@T+1h (or interval/venue mismatch) halts."""
    # Exact audit probe: internal BTC at T and external ETH at T+1h share settlement_id, qty, and -$1 cashflow.
    int_btc_t = InternalFundingEvent(
        venue="hyperliquid",
        symbol="BTC",
        settlement_id="fnd-shared-id-001",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("100000.00"),
        funding_rate=Decimal("0.00001000"),
        payment_usd=Decimal("-1.00"),
        interval_h=1,
    )
    ven_eth_t1 = VenueFundingEvent(
        venue="hyperliquid",
        symbol="ETH",
        settlement_id="fnd-shared-id-001",
        settlement_ts_ms=T_ANCHOR_MS + 3_600_000,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("2500.00"),
        funding_rate=Decimal("0.00040000"),
        payment_usd=Decimal("-1.00"),
        interval_h=1,
    )
    res = reconcile_funding_statements([int_btc_t], [ven_eth_t1])
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert res["status"] != STATUS_CLEAN
    assert res["openings_allowed"] is False
    assert res["reductions_allowed"] is True
    assert res["counts"]["funding_identity_conflicts"] == 1
    assert res["counts"]["matched_settlements"] == 0
    conflict_breaks = [b for b in res["breaks"] if b["code"] == "FUNDING_IDENTITY_CONFLICT"]
    assert len(conflict_breaks) == 1
    assert conflict_breaks[0]["severity"] == "HALT"
    assert set(conflict_breaks[0]["details"]["mismatched_fields"]) == {"symbol", "settlement_ts_ms"}
    assert Decimal(res["totals"]["abs_discrepancy_usd"]) == Decimal("2.00")

    # Interval mismatch (same venue, symbol, aligned 08:00 UTC hour, same cashflow, 1h vs 8h interval).
    int_1h = InternalFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="bn-fnd-interval-1",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("100000.00"),
        funding_rate=Decimal("0.00001000"),
        payment_usd=Decimal("-1.00"),
        interval_h=1,
    )
    ven_8h = VenueFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="bn-fnd-interval-1",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("100000.00"),
        funding_rate=Decimal("0.00001000"),
        payment_usd=Decimal("-1.00"),
        interval_h=8,
    )
    res_int = reconcile_funding_statements([int_1h], [ven_8h])
    assert res_int["status"] == STATUS_RECON_BREAK_HALT
    assert res_int["openings_allowed"] is False
    assert any(
        b["code"] == "FUNDING_IDENTITY_CONFLICT" and "interval_h" in b["details"]["mismatched_fields"]
        for b in res_int["breaks"]
    )

    # Venue mismatch sharing the same settlement_id also flags FUNDING_IDENTITY_CONFLICT.
    ven_other_venue = VenueFundingEvent(
        venue="binance",
        symbol="BTC",
        settlement_id="fnd-shared-id-001",
        settlement_ts_ms=T_ANCHOR_MS,
        position_qty=Decimal("1.00000000"),
        mark_price=Decimal("100000.00"),
        funding_rate=Decimal("0.00001000"),
        payment_usd=Decimal("-1.00"),
        interval_h=8,
    )
    res_venue = reconcile_funding_statements([int_btc_t], [ven_other_venue])
    assert res_venue["status"] == STATUS_RECON_BREAK_HALT
    assert any(
        b["code"] == "FUNDING_IDENTITY_CONFLICT" and "venue" in b["details"]["mismatched_fields"]
        for b in res_venue["breaks"]
    )


def test_finding_19_fill_identity_conflicts_and_material_dollar_notional_drift():
    """Finding #19: Contradictory fill IDs halt; $5,000 notional drift (<1bp) is reported & halts."""
    # Probe A: Same trade_id with different cloid/client_id -> FILL_IDENTITY_CONFLICT (not CLEAN).
    res_cloid_conflict = reconcile_fills_and_fees(
        [
            InternalFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1.00000000"),
                price=Decimal("100000.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-same-1",
                cloid="cid-internal-aaa",
                modeled_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
        [
            VenueFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1.00000000"),
                price=Decimal("100000.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-same-1",
                cloid="cid-external-bbb",
                realized_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
    )
    assert res_cloid_conflict["status"] == STATUS_RECON_BREAK_HALT
    assert res_cloid_conflict["status"] != STATUS_CLEAN
    assert res_cloid_conflict["openings_allowed"] is False
    assert res_cloid_conflict["reductions_allowed"] is True
    assert res_cloid_conflict["counts"]["fill_identity_conflicts"] == 1
    assert any(
        b["code"] == "FILL_IDENTITY_CONFLICT"
        and b["details"]["conflict_type"] == "cloid_mismatch_on_trade_id"
        for b in res_cloid_conflict["breaks"]
    )

    # Probe B: Same client_id/cloid with conflicting explicit trade_ids -> FILL_IDENTITY_CONFLICT (not CLEAN).
    res_tid_conflict = reconcile_fills_and_fees(
        [
            {
                "venue": "binance",
                "symbol": "BTC",
                "side": "buy",
                "qty": "1.00000000",
                "price": "100000.00",
                "ts_ms": T_ANCHOR_MS - 10_000,
                "trade_id": "bn-tr-internal-111",
                "client_id": "cid-shared-999",
                "modeled_fee_bp": "2.00",
                "liquidity": "maker",
            }
        ],
        [
            {
                "venue": "binance",
                "symbol": "BTC",
                "side": "buy",
                "qty": "1.00000000",
                "price": "100000.00",
                "ts_ms": T_ANCHOR_MS - 10_000,
                "trade_id": "bn-tr-external-222",
                "client_id": "cid-shared-999",
                "realized_fee_bp": "2.00",
                "liquidity": "maker",
            }
        ],
    )
    assert res_tid_conflict["status"] == STATUS_RECON_BREAK_HALT
    assert res_tid_conflict["status"] != STATUS_CLEAN
    assert res_tid_conflict["openings_allowed"] is False
    assert res_tid_conflict["reductions_allowed"] is True
    assert res_tid_conflict["counts"]["matched_groups"] == 0
    assert res_tid_conflict["counts"]["fill_identity_conflicts"] == 1
    assert any(
        b["code"] == "FILL_IDENTITY_CONFLICT"
        and b["details"]["conflict_type"] == "trade_id_mismatch_on_cloid"
        for b in res_tid_conflict["breaks"]
    )

    # Probe C: 1,000 units at $99,995 internally vs $100,000 externally -> 0.50 bp (< 1 bp),
    # yet EXACT $5,000.00 notional drift MUST be reported and MUST halt!
    res_drift = reconcile_fills_and_fees(
        [
            InternalFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1000.00000000"),
                price=Decimal("99995.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-notional-drift",
                cloid="cid-notional-drift",
                modeled_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
        [
            VenueFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1000.00000000"),
                price=Decimal("100000.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-notional-drift",
                cloid="cid-notional-drift",
                realized_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
    )
    assert DEFAULT_NOTIONAL_TOL_USD == Decimal("1.00")
    assert res_drift["status"] == STATUS_RECON_BREAK_HALT
    assert res_drift["status"] != STATUS_CLEAN
    assert res_drift["openings_allowed"] is False
    assert res_drift["reductions_allowed"] is True
    assert res_drift["totals"]["fill_notional_discrepancy_usd"] == "5000.00"
    assert res_drift["matched_fills"][0]["abs_notional_discrepancy_usd"] == "5000.00"
    assert res_drift["matched_fills"][0]["notional_diff_usd"] == "-5000.00"
    assert res_drift["matched_fills"][0]["price_rel_diff_bp"] == "0.5000"
    notional_breaks = [b for b in res_drift["breaks"] if b["code"] == "FILL_NOTIONAL_MISMATCH"]
    assert len(notional_breaks) == 1
    assert notional_breaks[0]["severity"] == "HALT"
    assert notional_breaks[0]["discrepancy_usd"] == "5000.00"

    # Even if notional_tol_usd is raised above $5,000, exact $5,000.00 notional discrepancy is STILL reported (never $0.00).
    res_drift_high_tol = reconcile_fills_and_fees(
        [
            InternalFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1000.00000000"),
                price=Decimal("99995.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-notional-drift",
                cloid="cid-notional-drift",
                modeled_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
        [
            VenueFill(
                venue="hyperliquid",
                symbol="BTC",
                side="buy",
                qty=Decimal("1000.00000000"),
                price=Decimal("100000.00"),
                ts_ms=T_ANCHOR_MS - 10_000,
                trade_id="hl-tr-notional-drift",
                cloid="cid-notional-drift",
                realized_fee_bp=Decimal("1.50"),
                liquidity="maker",
            )
        ],
        notional_tol_usd=Decimal("10000.00"),
    )
    assert res_drift_high_tol["totals"]["fill_notional_discrepancy_usd"] == "5000.00"


def test_finding_20_missing_unified_account_evidence_fails_closed_and_checks_equity():
    """Finding #20: Unified-account mode with missing perp_account_value/spot_usdc fails closed & flags equity mismatch."""
    # Exact audit probe: matching snapshots with $10,500 equity, $10,000 spot_usdc, perp_account_value=None.
    missing_perp_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("10500.00"),
        positions={"BTC": Decimal("0.10000000")},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("10000.00"),
        perp_account_value=None,
    )
    res = reconcile_transfers_and_outage(
        [], [], [missing_perp_snap], [missing_perp_snap], now_ms=T_NOW_MS
    )
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert res["status"] != STATUS_CLEAN
    assert res["openings_allowed"] is False
    assert res["reductions_allowed"] is True
    codes = {b["code"] for b in res["breaks"]}
    assert "MISSING_UNIFIED_ACCOUNT_EVIDENCE" in codes
    assert "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH" in codes
    inv_breaks = [b for b in res["breaks"] if b["code"] == "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH"]
    assert all(b["discrepancy_usd"] == "500.00" for b in inv_breaks)
    assert res["venues"][0]["status"] == STATUS_RECON_BREAK_HALT

    # Also verify via full settlement reconciliation end-to-end certificate.
    cert = run_full_settlement_reconciliation(
        [], [], [], [], [], [],
        [missing_perp_snap],
        [missing_perp_snap],
        now_ms=T_NOW_MS,
        expected_venues=["hyperliquid"],
    )
    assert cert["status"] == STATUS_RECON_BREAK_HALT
    assert cert["openings_allowed"] is False
    assert cert["reductions_allowed"] is True
    assert "MISSING_UNIFIED_ACCOUNT_EVIDENCE" in cert["break_codes"]
    assert "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH" in cert["break_codes"]

    # Even when equity == spot_usdc ($10,000), missing perp_account_value STILL fails closed!
    missing_perp_eq_match = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("10000.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("10000.00"),
        perp_account_value=None,
    )
    res_eq_match = reconcile_transfers_and_outage(
        [], [], [missing_perp_eq_match], [missing_perp_eq_match], now_ms=T_NOW_MS
    )
    assert res_eq_match["status"] == STATUS_RECON_BREAK_HALT
    assert res_eq_match["openings_allowed"] is False
    assert any(
        b["code"] == "MISSING_UNIFIED_ACCOUNT_EVIDENCE"
        and b["details"]["missing_fields"] == ["perp_account_value"]
        for b in res_eq_match["breaks"]
    )

    # Missing spot_usdc with perp_account_value > equity_usd flags BOTH missing evidence AND equity breach.
    missing_spot_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("10000.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=None,
        perp_account_value=Decimal("12000.00"),
    )
    res_miss_spot = reconcile_transfers_and_outage(
        [], [], [missing_spot_snap], [missing_spot_snap], now_ms=T_NOW_MS
    )
    assert res_miss_spot["status"] == STATUS_RECON_BREAK_HALT
    miss_spot_codes = {b["code"] for b in res_miss_spot["breaks"]}
    assert "MISSING_UNIFIED_ACCOUNT_EVIDENCE" in miss_spot_codes
    assert "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH" in miss_spot_codes


def test_regression_b2_19_shared_cloid_conflicting_symbols_and_sides_never_aggregate_clean():
    """Audit B2 #19: Shared cloid with internal (BTC 1, ETH 2) vs venue (BTC 2, ETH 1) @ $100
    (matching aggregate qty=3 and notional=$300) MUST NOT aggregate cleanly across symbols/sides;
    must emit FILL_IDENTITY_CONFLICT and per-(symbol, side) qty/notional breaks and HALT.
    """
    shared_cloid = "cid-shared-multi-sym-001"
    int_fills = [
        InternalFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("1.00000000"),
            price=Decimal("100.00"),
            ts_ms=T_ANCHOR_MS - 10_000,
            cloid=shared_cloid,
            trade_id=None,
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
        InternalFill(
            venue="hyperliquid",
            symbol="ETH",
            side="buy",
            qty=Decimal("2.00000000"),
            price=Decimal("100.00"),
            ts_ms=T_ANCHOR_MS - 9_000,
            cloid=shared_cloid,
            trade_id=None,
            modeled_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
    ]
    ven_fills = [
        VenueFill(
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2.00000000"),
            price=Decimal("100.00"),
            ts_ms=T_ANCHOR_MS - 10_000,
            cloid=shared_cloid,
            trade_id="hl-tr-btc-1",
            realized_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
        VenueFill(
            venue="hyperliquid",
            symbol="ETH",
            side="buy",
            qty=Decimal("1.00000000"),
            price=Decimal("100.00"),
            ts_ms=T_ANCHOR_MS - 9_000,
            cloid=shared_cloid,
            trade_id="hl-tr-eth-1",
            realized_fee_bp=Decimal("1.50"),
            liquidity="maker",
        ),
    ]

    res = reconcile_fills_and_fees(int_fills, ven_fills)
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert res["status"] != STATUS_CLEAN
    assert res["openings_allowed"] is False
    assert res["reductions_allowed"] is True
    codes = {b["code"] for b in res["breaks"]}
    assert "FILL_IDENTITY_CONFLICT" in codes
    assert "FILL_QTY_MISMATCH" in codes
    assert res["counts"]["fill_identity_conflicts"] == 1
    assert res["totals"]["fill_qty_abs_discrepancy"] == "2.00000000"
    assert res["totals"]["fill_notional_discrepancy_usd"] == "200.00"

    # Also verify conflicting sides under one cloid (BTC buy 1 + sell 2 vs buy 2 + sell 1)
    side_cloid = "cid-shared-multi-side-001"
    res_side = reconcile_fills_and_fees(
        [
            InternalFill("hyperliquid", "BTC", "buy", Decimal("1"), Decimal("100"), T_ANCHOR_MS - 5_000, cloid=side_cloid, modeled_fee_bp=Decimal("1.50")),
            InternalFill("hyperliquid", "BTC", "sell", Decimal("2"), Decimal("100"), T_ANCHOR_MS - 4_000, cloid=side_cloid, modeled_fee_bp=Decimal("1.50")),
        ],
        [
            VenueFill("hyperliquid", "BTC", "buy", Decimal("2"), Decimal("100"), T_ANCHOR_MS - 5_000, cloid=side_cloid, trade_id="hl-s-1", realized_fee_bp=Decimal("1.50")),
            VenueFill("hyperliquid", "BTC", "sell", Decimal("1"), Decimal("100"), T_ANCHOR_MS - 4_000, cloid=side_cloid, trade_id="hl-s-2", realized_fee_bp=Decimal("1.50")),
        ],
    )
    assert res_side["status"] == STATUS_RECON_BREAK_HALT
    assert res_side["openings_allowed"] is False
    assert res_side["reductions_allowed"] is True
    side_codes = {b["code"] for b in res_side["breaks"]}
    assert "FILL_IDENTITY_CONFLICT" in side_codes
    assert "FILL_QTY_MISMATCH" in side_codes
    assert res_side["totals"]["fill_qty_abs_discrepancy"] == "2.00000000"


def test_regression_b2_20_unified_account_spot_below_perp_strict_without_hidden_dollar_slack():
    """Audit B2 #20: Unified account with equity=100, spot_usdc=100, perp_account_value=100.50,
    and equity_tol_usd=0 MUST flag UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH and HALT (no hidden $1 slack).
    """
    snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("100.00"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("100.00"),
        perp_account_value=Decimal("100.50"),
    )

    res = reconcile_transfers_and_outage(
        [], [], [snap], [snap], now_ms=T_NOW_MS, equity_tol_usd=Decimal("0")
    )
    assert res["status"] == STATUS_RECON_BREAK_HALT
    assert res["status"] != STATUS_CLEAN
    assert res["openings_allowed"] is False
    assert res["reductions_allowed"] is True
    inv_breaks = [b for b in res["breaks"] if b["code"] == "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH"]
    assert len(inv_breaks) == 2
    assert all(b["details"]["spot_below_perp"] is True for b in inv_breaks)
    assert all(b["discrepancy_usd"] == "0.50" for b in inv_breaks)

    # Full settlement reconciliation end-to-end check with equity_tol_usd=0
    cert = run_full_settlement_reconciliation(
        [], [], [], [], [], [], [snap], [snap],
        now_ms=T_NOW_MS,
        equity_tol_usd=Decimal("0"),
        expected_venues=["hyperliquid"],
    )
    assert cert["status"] == STATUS_RECON_BREAK_HALT
    assert cert["openings_allowed"] is False
    assert cert["reductions_allowed"] is True
    assert "UNIFIED_ACCOUNT_EQUITY_INVARIANT_BREACH" in cert["break_codes"]

    # Boundary control: exact parity spot_usdc == perp_account_value == equity_usd passes at tol=0
    ok_snap = VenueBalanceSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("100.50"),
        positions={},
        snapshot_ts_ms=T_NOW_MS - 5_000,
        account_mode="unifiedAccount",
        spot_usdc=Decimal("100.50"),
        perp_account_value=Decimal("100.50"),
    )
    res_ok = reconcile_transfers_and_outage(
        [], [], [ok_snap], [ok_snap], now_ms=T_NOW_MS, equity_tol_usd=Decimal("0")
    )
    assert res_ok["status"] == STATUS_CLEAN
    assert res_ok["openings_allowed"] is True

