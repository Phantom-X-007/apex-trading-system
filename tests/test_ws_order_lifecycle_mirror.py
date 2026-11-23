"""Comprehensive offline tests for APEX Wave 16B Engine #1:
Read-Only WebSocket Private Order Lifecycle Mirror & Paper Post-Only Execution Router.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
import sys

import pytest

from apex.desk.ws_order_lifecycle_mirror import (
    ADVISORY_ONLY,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    GENESIS_CHAIN_HASH,
    LIVE_ORDER_CAPABLE,
    MAX_BBO_AGE_MS,
    SCHEMA_VERSION,
    VENUE_FEE_SCHEDULES,
    BookQuote,
    DuplicateCloidError,
    FeedHaltError,
    FeedHealthState,
    MarketStep,
    OrderLifecycleMirror,
    OrderSide,
    OrderState,
    OrphanFallbackStatus,
    OverfillError,
    PaperPostOnlyRouter,
    PaperRouteRequest,
    PreSendJournalRecord,
    QuantityConservationError,
    RestFillRecord,
    RestOrderSnapshot,
    StaleQuoteError,
    UnarrivedQuoteError,
    WsEventType,
    WsOrderEvent,
    assert_no_secrets,
    build_ws_lifecycle_mirror_summary,
    encode_deterministic_cloid,
    sanitize_for_strict_json,
    to_decimal,
    to_strict_json,
    validate_book_quote,
)


MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "apex" / "desk" / "ws_order_lifecycle_mirror.py"
)


def _fresh_book(
    *,
    coin: str = "BTC",
    bid: str = "64000.00",
    ask: str = "64008.00",
    book_ts_ms: int = 1_763_000_000_000,
    arrival_ts_ms: int = 1_763_000_000_050,
    tick_size: str = "0.50",
    lot_size: str = "0.001",
) -> BookQuote:
    return BookQuote(
        coin=coin,
        bid=Decimal(bid),
        ask=Decimal(ask),
        bid_sz=Decimal("5.0"),
        ask_sz=Decimal("5.0"),
        book_ts_ms=book_ts_ms,
        arrival_ts_ms=arrival_ts_ms,
        tick_size=Decimal(tick_size),
        lot_size=Decimal(lot_size),
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Venue Metadata & live=True PermissionError
# ---------------------------------------------------------------------------
def test_constitutional_constants_and_live_true_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert ADVISORY_ONLY is True
    assert MAX_BBO_AGE_MS == 30_000

    for sched in VENUE_FEE_SCHEDULES.values():
        assert sched.fee_schedule_verified is False

    with pytest.raises(PermissionError):
        OrderLifecycleMirror(live=True)
    with pytest.raises(PermissionError):
        PaperPostOnlyRouter(live=True)
    with pytest.raises(PermissionError):
        build_ws_lifecycle_mirror_summary(live=True)

    bk = _fresh_book()
    with pytest.raises(PermissionError):
        PaperRouteRequest(
            cycle_id="c1",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.1"),
            decision_ts_ms=bk.arrival_ts_ms + 10,
            arrival_book=bk,
            live=True,
        )

    router = PaperPostOnlyRouter(live=False)
    req = PaperRouteRequest(
        cycle_id="c1",
        coin="BTC",
        side=OrderSide.BUY,
        target_qty=Decimal("0.1"),
        decision_ts_ms=bk.arrival_ts_ms + 10,
        arrival_book=bk,
    )
    with pytest.raises(PermissionError):
        router.route_order(req, live=True)

    with pytest.raises(TypeError):
        OrderLifecycleMirror(live="yes")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Sequence-Gap Halt & Clean REST Snapshot Reconciliation Recovery
# ---------------------------------------------------------------------------
def test_sequence_gap_halt_and_rest_snapshot_reconcile_recovery() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    router = PaperPostOnlyRouter(venue="hyperliquid", mirror=mirror, live=False)

    cid_1 = encode_deterministic_cloid("hyperliquid", "seq-test-1", "BTC", "a")
    bk = _fresh_book(book_ts_ms=t0 - 100, arrival_ts_ms=t0 - 50)
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_1,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("0.500"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        ),
        book=bk,
        now_ms=t0,
    )

    # Contiguous seq 1 -> ACK succeeds
    r1 = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 30,
            cloid=cid_1,
            venue_order_id="oid-1",
        ),
        now_ms=t0 + 30,
    )
    assert r1.accepted is True
    assert r1.feed_health == FeedHealthState.HEALTHY
    assert r1.openings_allowed is True
    assert r1.reductions_allowed is True
    assert mirror.last_seq == 1

    # Gap: seq jumps from 1 -> 4 (missing 2, 3) -> immediate SEQUENCE_GAP_HALT
    r_gap = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 100,
            arrival_ts_ms=t0 + 120,
            cloid=cid_1,
            fill_id="fill-gapped",
            fill_qty=Decimal("0.200"),
            fill_px=Decimal("64000.00"),
        ),
        now_ms=t0 + 120,
    )
    assert r_gap.accepted is False
    assert r_gap.status == "SEQUENCE_GAP_HALT"
    assert r_gap.expected_seq == 2
    assert r_gap.seq_num == 4
    assert r_gap.feed_health == FeedHealthState.SEQUENCE_GAP_HALT
    assert r_gap.openings_allowed is False
    assert r_gap.reductions_allowed is True
    assert r_gap.reconcile_required is True
    assert mirror.openings_allowed is False
    assert mirror.reductions_allowed is True
    assert mirror.last_seq == 1  # Gapped delta was NOT silently applied!
    assert mirror.get_order(cid_1).filled_qty == Decimal("0")  # type: ignore[union-attr]

    # While halted: new openings are blocked on both mirror and router
    cid_open = encode_deterministic_cloid("hyperliquid", "seq-test-2", "BTC", "open")
    with pytest.raises(FeedHaltError):
        mirror.register_intent(
            PreSendJournalRecord(
                venue="hyperliquid",
                cloid=cid_open,
                coin="BTC",
                side=OrderSide.BUY,
                qty=Decimal("0.100"),
                limit_px=Decimal("64000.00"),
                reduce_only=False,
                sent_ts_ms=t0 + 200,
            ),
            now_ms=t0 + 200,
        )

    blocked_route = router.route_order(
        PaperRouteRequest(
            cycle_id="seq-test-2",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.100"),
            decision_ts_ms=t0 + 200,
            arrival_book=_fresh_book(book_ts_ms=t0 + 150, arrival_ts_ms=t0 + 180),
            reduce_only=False,
        )
    )
    assert blocked_route.status == "REJECTED"
    assert blocked_route.reject_reason == "OPENINGS_BLOCKED_SEQUENCE_GAP_HALT"

    # While halted: risk-reducing orders are NEVER blocked!
    cid_reduce = encode_deterministic_cloid("hyperliquid", "seq-test-2", "BTC", "reduce")
    red_order = mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_reduce,
            coin="BTC",
            side=OrderSide.SELL,
            qty=Decimal("0.100"),
            limit_px=Decimal("64008.00"),
            reduce_only=True,
            sent_ts_ms=t0 + 210,
        ),
        now_ms=t0 + 210,
    )
    assert red_order.state == OrderState.INTENT_RECORDED
    reduce_route = router.route_order(
        PaperRouteRequest(
            cycle_id="seq-test-2",
            coin="BTC",
            side=OrderSide.SELL,
            target_qty=Decimal("0.100"),
            decision_ts_ms=t0 + 210,
            arrival_book=_fresh_book(book_ts_ms=t0 + 180, arrival_ts_ms=t0 + 200),
            reduce_only=True,
            leg="reduce",
        )
    )
    assert reduce_route.status != "REJECTED"
    assert reduce_route.filled_total_qty == Decimal("0.100")

    # Subsequent WS frame while still unreconciled is rejected
    r_blocked_ws = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 250,
            arrival_ts_ms=t0 + 260,
            cloid=cid_reduce,
        ),
        now_ms=t0 + 260,
    )
    assert r_blocked_ws.accepted is False
    assert r_blocked_ws.status == "FEED_HALTED_RECONCILE_REQUIRED"

    # Stale REST snapshot rejected fail-closed
    with pytest.raises(StaleQuoteError):
        mirror.reconcile_rest_snapshot(
            snapshot_seq_num=4,
            order_snapshots=[],
            now_ms=t0 + 50_000,
            snapshot_ts_ms=t0 + 10_000,
        )

    # Rewound snapshot_seq_num rejected fail-closed
    with pytest.raises(ValueError):
        mirror.reconcile_rest_snapshot(snapshot_seq_num=0, order_snapshots=[], now_ms=t0 + 300)

    # Clean authoritative REST snapshot reconciles partial fill and accounts for cid_reduce
    rec = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid_1,
                coin="BTC",
                status=OrderState.PARTIALLY_FILLED,
                filled_qty=Decimal("0.200"),
                avg_fill_px=Decimal("64000.00"),
                venue_order_id="oid-1",
                fill_ids=("fill-gapped",),
            ),
            RestOrderSnapshot(
                cloid=cid_reduce,
                coin="BTC",
                status=OrderState.OPEN,
                filled_qty=Decimal("0"),
                venue_order_id="oid-reduce-1",
            ),
        ],
        now_ms=t0 + 400,
        snapshot_ts_ms=t0 + 350,
        arrival_ts_ms=t0 + 380,
    )
    assert rec.reconciled is True
    assert rec.status == "RECONCILED_HEALTHY"
    assert rec.feed_health == FeedHealthState.HEALTHY
    assert rec.openings_allowed is True
    assert rec.reductions_allowed is True
    assert rec.reconcile_required is False
    assert mirror.last_seq == 4
    assert mirror.get_order(cid_1).filled_qty == Decimal("0.200")  # type: ignore[union-attr]
    assert mirror.get_order(cid_1).open_qty == Decimal("0.300")  # type: ignore[union-attr]

    # Contiguous seq 5 resumes cleanly after recovery!
    r5 = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 500,
            arrival_ts_ms=t0 + 520,
            cloid=cid_1,
            fill_id="fill-final",
            fill_qty=Decimal("0.300"),
            fill_px=Decimal("64000.00"),
        ),
        now_ms=t0 + 520,
    )
    assert r5.accepted is True
    assert r5.order_state == OrderState.FILLED
    assert mirror.get_order(cid_1).filled_qty == Decimal("0.500")  # type: ignore[union-attr]
    assert mirror.verify_event_chain() is True


def test_out_of_order_seq_and_disconnect_halt_openings() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="binance", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("binance", "c-ooo", "ETH", "1")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="binance",
            cloid=cid,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("1.0"),
            limit_px=Decimal("3000.0"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="binance",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 20,
            cloid=cid,
        ),
        now_ms=t0 + 20,
    )
    # Replayed seq_num=1 (out-of-order <= last_seq) halts openings
    dup_seq = mirror.ingest_event(
        WsOrderEvent(
            venue="binance",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 25,
            arrival_ts_ms=t0 + 30,
            cloid=cid,
        ),
        now_ms=t0 + 30,
    )
    assert dup_seq.status == "SEQUENCE_GAP_HALT"
    assert dup_seq.openings_allowed is False
    assert dup_seq.reductions_allowed is True

    # Reconcile with fresh authoritative REST snapshot accounting for open order, then test DISCONNECT frame
    rec_ooo = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=1,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="ETH",
                status=OrderState.OPEN,
                filled_qty=Decimal("0"),
            )
        ],
        now_ms=t0 + 40,
        snapshot_ts_ms=t0 + 35,
        arrival_ts_ms=t0 + 38,
    )
    assert rec_ooo.reconciled is True
    disc = mirror.ingest_event(
        WsOrderEvent(
            venue="binance",
            seq_num=2,
            event_type=WsEventType.DISCONNECT,
            event_ts_ms=t0 + 50,
            arrival_ts_ms=t0 + 55,
            reason="socket_eof",
        ),
        now_ms=t0 + 55,
    )
    assert disc.status == "DISCONNECTED_HALT"
    assert disc.openings_allowed is False
    assert disc.reductions_allowed is True
    assert mirror.disconnect_count == 1


# ---------------------------------------------------------------------------
# 3. Cancel-vs-Fill Race & Duplicate Fill / Overfill Guards
# ---------------------------------------------------------------------------
def test_cancel_vs_fill_race_preserves_exact_qty_and_ignores_stale_cancel_ack() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "race-1", "SOL", "leg")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="SOL",
            side=OrderSide.SELL,
            qty=Decimal("25.0"),
            limit_px=Decimal("180.50"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id="pair-race-guard",
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid,
        ),
        now_ms=t0 + 15,
    )

    # Cancel sent -> enters CANCEL_PENDING_UNCERTAIN (never assumes cancelled!)
    uncertain = mirror.record_cancel_sent(cid, now_ms=t0 + 1_000)
    assert uncertain.state == OrderState.CANCEL_PENDING_UNCERTAIN
    assert uncertain.exposure_uncertain is True
    assert uncertain.remaining_qty == Decimal("25.0")
    assert mirror.can_submit_order(reduce_only=False, pair_id="pair-race-guard").allowed is False

    # Partial fill arrives while cancel is in flight -> stays CANCEL_PENDING_UNCERTAIN
    pf = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 1_005,
            arrival_ts_ms=t0 + 1_015,
            cloid=cid,
            fill_id="race-f1",
            fill_qty=Decimal("10.0"),
            fill_px=Decimal("180.50"),
        ),
        now_ms=t0 + 1_015,
    )
    assert pf.accepted is True
    assert pf.order_state == OrderState.CANCEL_PENDING_UNCERTAIN
    assert mirror.get_order(cid).filled_qty == Decimal("10.0")  # type: ignore[union-attr]
    assert mirror.get_order(cid).remaining_qty == Decimal("15.0")  # type: ignore[union-attr]

    # Duplicate replay of race-f1 -> ignored cleanly, zero double-count
    dup = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=3,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 1_005,
            arrival_ts_ms=t0 + 1_020,
            cloid=cid,
            fill_id="race-f1",
            fill_qty=Decimal("10.0"),
            fill_px=Decimal("180.50"),
        ),
        now_ms=t0 + 1_020,
    )
    assert dup.duplicate_fill_ignored is True
    assert mirror.get_order(cid).filled_qty == Decimal("10.0")  # type: ignore[union-attr]

    # Final fill arrives before CANCEL_ACK -> CANCEL_REJECTED_FILLED
    fin = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 1_012,
            arrival_ts_ms=t0 + 1_025,
            cloid=cid,
            fill_id="race-f2",
            fill_qty=Decimal("15.0"),
            fill_px=Decimal("180.50"),
        ),
        now_ms=t0 + 1_025,
    )
    assert fin.status == "CANCEL_REJECTED_FILLED"
    assert fin.order_state == OrderState.CANCEL_REJECTED_FILLED
    order = mirror.get_order(cid)
    assert order is not None
    assert order.filled_qty == Decimal("25.0")
    assert order.remaining_qty == Decimal("0")
    assert order.open_qty == Decimal("0")
    assert order.cancel_race_resolved is True
    assert order.exposure_uncertain is False

    # Late stale CANCEL_ACK arrives -> ignored without corrupting state or position qty!
    stale_ack = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t0 + 1_020,
            arrival_ts_ms=t0 + 1_035,
            cloid=cid,
        ),
        now_ms=t0 + 1_035,
    )
    assert stale_ack.stale_cancel_ack_ignored is True
    assert stale_ack.order_state == OrderState.CANCEL_REJECTED_FILLED
    assert order.filled_qty == Decimal("25.0")
    assert mirror.position_qty_by_coin()["SOL"] == Decimal("-25.00000000")
    assert mirror.cancel_race_resolved_count == 1
    assert mirror.duplicate_fill_count == 1


def test_partial_fill_during_cancel_then_cancel_ack_conserves_qty_and_overfill_fails_closed() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "race-partial-cancel", "ETH", "1")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("10.0"),
            limit_px=Decimal("3000.0"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 5,
            arrival_ts_ms=t0 + 10,
            cloid=cid,
        ),
        now_ms=t0 + 10,
    )
    mirror.record_cancel_sent(cid, now_ms=t0 + 100)
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 102,
            arrival_ts_ms=t0 + 110,
            cloid=cid,
            fill_id="pf-1",
            fill_qty=Decimal("3.5"),
            fill_px=Decimal("3000.0"),
        ),
        now_ms=t0 + 110,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=3,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t0 + 115,
            arrival_ts_ms=t0 + 125,
            cloid=cid,
        ),
        now_ms=t0 + 125,
    )
    order = mirror.get_order(cid)
    assert order is not None
    assert order.state == OrderState.CANCELLED
    assert order.filled_qty == Decimal("3.5")
    assert order.cancelled_qty == Decimal("6.5")
    assert order.open_qty == Decimal("0")
    assert order.filled_qty + order.cancelled_qty + order.open_qty == order.sent_qty

    # Overfill protection fails closed and halts openings
    cid2 = encode_deterministic_cloid("hyperliquid", "overfill", "ETH", "2")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid2,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("1.0"),
            limit_px=Decimal("3000.0"),
            reduce_only=False,
            sent_ts_ms=t0 + 200,
        )
    )
    with pytest.raises(OverfillError):
        mirror.ingest_event(
            WsOrderEvent(
                venue="hyperliquid",
                seq_num=4,
                event_type=WsEventType.PARTIAL_FILL,
                event_ts_ms=t0 + 210,
                arrival_ts_ms=t0 + 215,
                cloid=cid2,
                fill_id="over-1",
                fill_qty=Decimal("1.5"),
                fill_px=Decimal("3000.0"),
            ),
            now_ms=t0 + 215,
        )
    assert mirror.openings_allowed is False
    assert mirror.reductions_allowed is True


# ---------------------------------------------------------------------------
# 4. Stale-Book (> 30s) & Unarrived Quote Rejection Tests
# ---------------------------------------------------------------------------
def test_stale_book_and_unarrived_quote_rejections() -> None:
    t0 = 1_763_000_000_000
    router = PaperPostOnlyRouter(venue="hyperliquid", max_bbo_age_ms=MAX_BBO_AGE_MS, live=False)

    # Exact 30_000 ms age boundary passes
    boundary_book = _fresh_book(book_ts_ms=t0 - 30_000, arrival_ts_ms=t0 - 29_900)
    validate_book_quote(boundary_book, decision_ts_ms=t0)

    # 30_001 ms age (> 30s) rejected fail-closed
    stale_book = _fresh_book(book_ts_ms=t0 - 30_001, arrival_ts_ms=t0 - 29_900)
    with pytest.raises(StaleQuoteError):
        validate_book_quote(stale_book, decision_ts_ms=t0)

    stale_rep = router.route_order(
        PaperRouteRequest(
            cycle_id="stale-1",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.100"),
            decision_ts_ms=t0,
            arrival_book=stale_book,
        )
    )
    assert stale_rep.status == "REJECTED"
    assert stale_rep.reject_reason == "STALE_BOOK_REJECTED"
    assert stale_rep.filled_total_qty == Decimal("0")

    # Unarrived quote (arrival_ts_ms > decision_ts_ms) rejected fail-closed even for reduce_only
    future_book = _fresh_book(book_ts_ms=t0 - 10, arrival_ts_ms=t0 + 1)
    with pytest.raises(UnarrivedQuoteError):
        validate_book_quote(future_book, decision_ts_ms=t0)

    unarrived_rep = router.route_order(
        PaperRouteRequest(
            cycle_id="unarrived-1",
            coin="BTC",
            side=OrderSide.SELL,
            target_qty=Decimal("0.100"),
            decision_ts_ms=t0,
            arrival_book=future_book,
            reduce_only=True,
        )
    )
    assert unarrived_rep.status == "REJECTED"
    assert unarrived_rep.reject_reason == "UNARRIVED_QUOTE_REJECTED"

    # Mirror ingest_event also rejects unarrived WS frame (frame.arrival_ts_ms > now_ms)
    mirror = OrderLifecycleMirror(venue="hyperliquid", live=False)
    cid = encode_deterministic_cloid("hyperliquid", "c-arr", "BTC", "1")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("0.1"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    with pytest.raises(UnarrivedQuoteError):
        mirror.ingest_event(
            WsOrderEvent(
                venue="hyperliquid",
                seq_num=1,
                event_type=WsEventType.ACK,
                event_ts_ms=t0 + 10,
                arrival_ts_ms=t0 + 100,
                cloid=cid,
            ),
            now_ms=t0 + 50,
        )

    # Stale fallback book at TTL expiry refuses fabricated fallback fill
    fresh_start = _fresh_book(book_ts_ms=t0 - 10_000, arrival_ts_ms=t0 - 9_950)
    stale_fb_rep = router.route_order(
        PaperRouteRequest(
            cycle_id="stale-fb",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.100"),
            decision_ts_ms=t0,
            arrival_book=fresh_start,
            ttl_ms=25_000,  # At deadline t0+25s, book age is 35s > 30s!
        ),
        market_steps=[],
    )
    assert stale_fb_rep.status == "UNFILLED_STALE_FALLBACK"
    assert stale_fb_rep.unfilled_qty == Decimal("0.100")
    assert stale_fb_rep.savings_vs_ioc_bp is None


# ---------------------------------------------------------------------------
# 5. One-Leg Orphan Exposure Detection + Mandatory Taker Fallback Cost
# ---------------------------------------------------------------------------
def test_one_leg_orphan_exposure_triggers_mandatory_taker_fallback_cross() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(
        venue="hyperliquid",
        initial_seq=0,
        default_max_orphan_usd=Decimal("250.00"),
        live=False,
    )
    pair_id = "pair-eth-basis-42"
    mirror.register_pair(pair_id, max_orphan_usd=Decimal("250.00"))

    eth_book = _fresh_book(
        coin="ETH",
        bid="3000.00",
        ask="3003.00",
        book_ts_ms=t0 - 100,
        arrival_ts_ms=t0 - 50,
        tick_size="0.10",
        lot_size="0.01",
    )
    cid_a = encode_deterministic_cloid("hyperliquid", "pair-42", "ETH", "legA")
    cid_b = encode_deterministic_cloid("hyperliquid", "pair-42", "ETH", "legB")

    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_a,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("4.00"),
            limit_px=Decimal("3000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="LEG_A",
        ),
        book=eth_book,
        now_ms=t0,
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_b,
            coin="ETH",
            side=OrderSide.SELL,
            qty=Decimal("4.00"),
            limit_px=Decimal("3003.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="LEG_B",
        ),
        book=eth_book,
        now_ms=t0,
    )

    # Leg A fills (+4 ETH = +$12,006 at mid $3,001.50); Leg B still pending -> no orphan trigger yet
    r_a = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 30,
            cloid=cid_a,
            fill_id="orphan-f-a",
            fill_qty=Decimal("4.00"),
            fill_px=Decimal("3000.00"),
            book=eth_book,
        ),
        now_ms=t0 + 30,
    )
    assert r_a.orphan_actions == ()

    # Leg B fails with POST_ONLY_REJECT -> IMMEDIATE mandatory ORPHAN_FALLBACK_CROSS!
    r_b = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.POST_ONLY_REJECT,
            event_ts_ms=t0 + 40,
            arrival_ts_ms=t0 + 50,
            cloid=cid_b,
            reason="post_only_would_cross",
            book=eth_book,
        ),
        now_ms=t0 + 50,
    )
    assert len(r_b.orphan_actions) == 1
    act = r_b.orphan_actions[0]
    assert act.action_type == "ORPHAN_FALLBACK_CROSS"
    assert act.reduce_only is True
    assert act.side == OrderSide.SELL  # Opposite of long orphan Leg A!
    assert act.orphan_qty == Decimal("4.00000000")
    assert act.net_orphan_usd == Decimal("12006.000000")
    assert act.reference_mid_px == Decimal("3001.50000000")
    # Strict no-mid-fill verification: SELL crosses bid * (1 - 2bp) = 3000 * 0.9998 = 2999.40
    assert act.fallback_cross_px == Decimal("2999.40000000")
    assert act.half_spread_cost_usd == Decimal("6.000000")  # 4 * (3001.50 - 3000.00)
    assert act.impact_cost_usd == Decimal("2.400000")  # 4 * (3000.00 - 2999.40)
    expected_fee = (Decimal("4") * Decimal("2999.40") * Decimal("0.00045")).quantize(
        Decimal("0.000001")
    )
    assert act.taker_fee_usd == expected_fee
    assert act.total_orphan_cost_usd == act.half_spread_cost_usd + act.impact_cost_usd + act.taker_fee_usd
    assert act.total_orphan_cost_bp > Decimal("0")
    assert act.book_derived is True
    assert act.execution_mode == "PAPER_SHADOW_ONLY"
    assert act.live_order_capable is False
    assert act.fee_schedule_verified is False

    # Re-evaluating BEFORE fallback fill confirmation STILL flags unmitigated exposure (never credits on emit!)
    esc = mirror.evaluate_orphan_exposure(pair_id, t0 + 55, book_by_coin={"ETH": eth_book})
    assert esc is not None
    assert esc.attempt_number == 2
    assert esc.escalation_level == "ESCALATED_REEMIT"
    assert act.fallback_id in esc.prior_pending_fallback_ids

    # Reconcile confirmed fallback fill (and failed escalated duplicate) -> residual clears to 0
    mirror.reconcile_orphan_fallback(
        act.fallback_id,
        status=OrphanFallbackStatus.FILLED,
        confirmed_filled_qty=act.orphan_qty,
        avg_fill_px=act.fallback_cross_px,
        fill_ids=("ofb-eth-fill-1",),
        now_ms=t0 + 58,
    )
    mirror.reconcile_orphan_fallback(
        esc.fallback_id,
        status=OrphanFallbackStatus.FAILED,
        confirmed_filled_qty=Decimal("0"),
        now_ms=t0 + 59,
    )
    assert mirror.evaluate_orphan_exposure(pair_id, t0 + 60, book_by_coin={"ETH": eth_book}) is None


def test_short_orphan_buy_fallback_and_conservative_no_book_fallback() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(
        venue="hyperliquid",
        initial_seq=0,
        default_max_orphan_usd=Decimal("100.00"),
        live=False,
    )
    pair_id = "pair-short-orphan-1"
    cid_a = encode_deterministic_cloid("hyperliquid", "short-orp", "SOL", "A")
    cid_b = encode_deterministic_cloid("hyperliquid", "short-orp", "SOL", "B")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_a,
            coin="SOL",
            side=OrderSide.SELL,
            qty=Decimal("10.0"),
            limit_px=Decimal("200.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            max_orphan_usd=Decimal("100.00"),
        )
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_b,
            coin="SOL",
            side=OrderSide.BUY,
            qty=Decimal("10.0"),
            limit_px=Decimal("199.90"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            max_orphan_usd=Decimal("100.00"),
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_a,
            fill_id="short-orp-a",
            fill_qty=Decimal("10.0"),
            fill_px=Decimal("200.00"),
        ),
        now_ms=t0 + 15,
    )
    # Leg B expires unfilled with NO book attached -> conservative half-spread + impact BUY cross!
    res = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.EXPIRED,
            event_ts_ms=t0 + 50,
            arrival_ts_ms=t0 + 60,
            cloid=cid_b,
            reason="ioc_unfilled",
        ),
        now_ms=t0 + 60,
    )
    assert len(res.orphan_actions) == 1
    act = res.orphan_actions[0]
    assert act.side == OrderSide.BUY  # Opposite of short orphan!
    assert act.reduce_only is True
    assert act.book_derived is False
    assert act.fallback_cross_px > act.reference_mid_px  # Never mid!
    assert act.total_orphan_cost_usd == act.half_spread_cost_usd + act.impact_cost_usd + act.taker_fee_usd
    assert act.total_orphan_cost_usd > Decimal("0")


def test_foreign_order_halt_and_adverse_drift_abort_router() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", live=False)
    foreign = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 20,
            cloid="0x" + "f" * 32,
            fill_id="foreign-fill-1",
            fill_qty=Decimal("1.0"),
            fill_px=Decimal("100.0"),
        ),
        now_ms=t0 + 20,
    )
    assert foreign.accepted is False
    assert foreign.status == "FOREIGN_ORDER_HALT"
    assert foreign.feed_health == FeedHealthState.FOREIGN_ORDER_HALT
    assert foreign.openings_allowed is False
    assert foreign.reductions_allowed is True

    # Unacknowledged foreign order in REST reconcile keeps halt active
    bad_rec = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=1,
        order_snapshots=[
            RestOrderSnapshot(
                cloid="0x" + "f" * 32,
                coin="BTC",
                status=OrderState.FILLED,
                filled_qty=Decimal("1.0"),
                avg_fill_px=Decimal("100.0"),
            )
        ],
        now_ms=t0 + 50,
        acknowledge_foreign=False,
    )
    assert bad_rec.reconciled is False
    assert bad_rec.openings_allowed is False

    # C318 hard adverse-drift abort stops chasing when mid moves >= abort_drift_bp
    router = PaperPostOnlyRouter(
        venue="hyperliquid",
        default_ttl_ms=10_000,
        abort_drift_bp=Decimal("15.0"),
        live=False,
    )
    bk = _fresh_book(coin="ETH", bid="3000.00", ask="3001.00", book_ts_ms=t0 - 50, arrival_ts_ms=t0 - 20)
    aborted = router.route_order(
        PaperRouteRequest(
            cycle_id="c318-abort",
            coin="ETH",
            side=OrderSide.BUY,
            target_qty=Decimal("1.0"),
            decision_ts_ms=t0,
            arrival_book=bk,
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t0 + 1_000,
                arrival_ts_ms=t0 + 1_020,
                bid=Decimal("3005.50"),
                ask=Decimal("3006.50"),
            ),
            MarketStep(
                event_ts_ms=t0 + 5_000,
                arrival_ts_ms=t0 + 5_020,
                bid=Decimal("3030.00"),
                ask=Decimal("3031.00"),
            ),
        ],
    )
    assert aborted.status == "ADVERSE_DRIFT_ABORT_FALLBACK_IOC"
    assert aborted.aborted_adverse_drift is True
    assert aborted.completed_ts_ms == t0 + 1_020  # Stopped early before 3030 blow-out!
    assert aborted.savings_vs_ioc_bp is not None and aborted.savings_vs_ioc_bp < Decimal("0")


# ---------------------------------------------------------------------------
# 6. Implementation Shortfall vs Immediate IOC (Exact Decimal & C318 Honesty)
# ---------------------------------------------------------------------------
def test_implementation_shortfall_exact_decimal_conservation_and_c318_honesty() -> None:
    t0 = 1_763_000_000_000
    router = PaperPostOnlyRouter(venue="hyperliquid", default_ttl_ms=10_000, live=False)

    # Order 1 (BUY): full passive maker fill -> beats immediate IOC (positive savings)
    bk_buy = _fresh_book(
        coin="ETH",
        bid="3000.00",
        ask="3001.00",
        book_ts_ms=t0 - 100,
        arrival_ts_ms=t0 - 50,
        tick_size="0.10",
        lot_size="0.01",
    )
    rep_good = router.route_order(
        PaperRouteRequest(
            cycle_id="is-1",
            coin="ETH",
            side=OrderSide.BUY,
            target_qty=Decimal("2.00"),
            decision_ts_ms=t0,
            arrival_book=bk_buy,
            queue_ahead_qty=Decimal("0.50"),
        ),
        market_steps=[
            # Same-side BUY aggressor at touch must NOT fill our resting BUY bid
            MarketStep(
                event_ts_ms=t0 + 500,
                arrival_ts_ms=t0 + 520,
                bid=Decimal("3000.00"),
                ask=Decimal("3001.00"),
                trade_px=Decimal("3000.00"),
                trade_sz=Decimal("10.00"),
                aggressor_side=OrderSide.BUY,
            ),
            # Opposing SELL aggressor at 3000.00 drains 0.50 queue + fills 2.00
            MarketStep(
                event_ts_ms=t0 + 1_000,
                arrival_ts_ms=t0 + 1_020,
                bid=Decimal("3000.00"),
                ask=Decimal("3001.00"),
                trade_px=Decimal("3000.00"),
                trade_sz=Decimal("2.50"),
                aggressor_side=OrderSide.SELL,
            ),
        ],
    )
    assert rep_good.status == "MAKER_FILLED"
    assert rep_good.filled_maker_qty == Decimal("2.00000000")
    assert rep_good.filled_taker_qty == Decimal("0")
    assert rep_good.unfilled_qty == Decimal("0")
    assert rep_good.immediate_ioc_px > rep_good.arrival_mid_px  # Never mid!
    assert rep_good.savings_vs_ioc_bp is not None and rep_good.savings_vs_ioc_bp > Decimal("0")

    # Order 2 (BUY): adverse upward drift -> partial maker + expensive fallback IOC -> NEGATIVE savings!
    rep_adverse = router.route_order(
        PaperRouteRequest(
            cycle_id="is-2",
            coin="ETH",
            side=OrderSide.BUY,
            target_qty=Decimal("2.00"),
            decision_ts_ms=t0 + 20_000,
            arrival_book=_fresh_book(
                coin="ETH",
                bid="3000.00",
                ask="3001.00",
                book_ts_ms=t0 + 19_900,
                arrival_ts_ms=t0 + 19_950,
                tick_size="0.10",
                lot_size="0.01",
            ),
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t0 + 21_000,
                arrival_ts_ms=t0 + 21_020,
                bid=Decimal("3000.00"),
                ask=Decimal("3001.00"),
                trade_px=Decimal("3000.00"),
                trade_sz=Decimal("0.50"),
                aggressor_side=OrderSide.SELL,
            ),
            MarketStep(
                event_ts_ms=t0 + 29_000,
                arrival_ts_ms=t0 + 29_030,
                bid=Decimal("3009.00"),
                ask=Decimal("3010.00"),
            ),
        ],
    )
    assert rep_adverse.status == "PARTIAL_MAKER_FALLBACK_IOC"
    assert rep_adverse.filled_maker_qty == Decimal("0.50000000")
    assert rep_adverse.filled_taker_qty == Decimal("1.50000000")
    assert rep_adverse.savings_vs_ioc_bp is not None and rep_adverse.savings_vs_ioc_bp < Decimal("0")
    assert rep_adverse.savings_vs_ioc_usd is not None and rep_adverse.savings_vs_ioc_usd < Decimal("0")

    # Order 3 (SELL): passive maker fill on SELL side -> positive savings on SELL side
    rep_sell = router.route_order(
        PaperRouteRequest(
            cycle_id="is-3",
            coin="ETH",
            side=OrderSide.SELL,
            target_qty=Decimal("2.00"),
            decision_ts_ms=t0 + 40_000,
            arrival_book=_fresh_book(
                coin="ETH",
                bid="3000.00",
                ask="3001.00",
                book_ts_ms=t0 + 39_900,
                arrival_ts_ms=t0 + 39_950,
                tick_size="0.10",
                lot_size="0.01",
            ),
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t0 + 41_000,
                arrival_ts_ms=t0 + 41_020,
                bid=Decimal("3000.00"),
                ask=Decimal("3001.00"),
                trade_px=Decimal("3001.50"),
                trade_sz=Decimal("3.00"),
                aggressor_side=OrderSide.BUY,
            )
        ],
    )
    assert rep_sell.status == "MAKER_FILLED"
    assert rep_sell.savings_vs_ioc_bp is not None and rep_sell.savings_vs_ioc_bp > Decimal("0")

    # Exact Decimal conservation on EVERY executed report
    for rep in (rep_good, rep_adverse, rep_sell):
        assert rep.filled_maker_qty + rep.filled_taker_qty + rep.unfilled_qty == rep.target_qty
        assert rep.total_price_cost_usd == rep.maker_price_cost_usd + rep.taker_price_cost_usd
        assert rep.total_fee_usd == rep.maker_fee_usd + rep.taker_fee_usd
        assert rep.total_is_usd == rep.total_price_cost_usd + rep.total_fee_usd + rep.orphan_cost_usd
        assert rep.immediate_ioc_is_usd == rep.immediate_ioc_price_cost_usd + rep.immediate_ioc_fee_usd
        assert rep.savings_vs_ioc_usd == rep.immediate_ioc_is_usd - rep.total_is_usd
        assert rep.total_is_bp is not None
        assert rep.savings_vs_ioc_bp == rep.immediate_ioc_is_bp - rep.total_is_bp

    # Aggregate summary reports side-specific C318 honesty cleanly (BUY negative, SELL positive!)
    stats = router.summarize()
    assert stats.overall.executed_count == 3
    assert stats.overall.p95_is_bp is not None
    assert stats.overall.p95_is_bp >= stats.overall.mean_is_bp  # type: ignore[operator]
    assert stats.by_side["BUY"].mean_savings_vs_ioc_bp is not None
    assert stats.by_side["BUY"].mean_savings_vs_ioc_bp < Decimal("0")
    assert stats.by_side["BUY"].negative_savings_detected is True
    assert stats.by_side["SELL"].mean_savings_vs_ioc_bp is not None
    assert stats.by_side["SELL"].mean_savings_vs_ioc_bp > Decimal("0")
    assert "C318 HONESTY" in stats.c318_honesty_note


def test_sent_journal_dict_bridge_and_duplicate_cloid_rejection() -> None:
    t0 = 1_763_000_000_000
    cid = encode_deterministic_cloid("hyperliquid", "hlcore-2026-11-22-00", "BTC", "buy")
    assert cid.startswith("0x") and len(cid) == 34

    journal_row = {
        "t_ms": t0,
        "venue": "hyperliquid",
        "client_id": cid,
        "coin": "BTC",
        "side": "buy",
        "qty": 0.25,
        "reduce_only": False,
        "status": "intent",
    }
    mirror = OrderLifecycleMirror(venue="hyperliquid", live=False)
    st = mirror.register_sent_journal_dict(journal_row, limit_px=Decimal("64000.00"))
    assert st.cloid == cid
    assert st.sent_qty == Decimal("0.25")

    with pytest.raises(DuplicateCloidError):
        mirror.register_sent_journal_dict(journal_row, limit_px=Decimal("64000.00"))


# ---------------------------------------------------------------------------
# 7. NaN / Inf / Bool Fail-Closed & Recursive Secret Guard Tests
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_val",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        True,
        False,
        None,
        "",
        "not-a-number",
    ],
)
def test_nan_inf_bool_fail_closed_in_decimal_validator(bad_val: object) -> None:
    with pytest.raises(ValueError):
        to_decimal("price", bad_val)


def test_bool_timestamps_and_secret_fields_rejected() -> None:
    with pytest.raises(ValueError):
        BookQuote(
            coin="BTC",
            bid=Decimal("100"),
            ask=Decimal("101"),
            bid_sz=Decimal("1"),
            ask_sz=Decimal("1"),
            book_ts_ms=True,  # type: ignore[arg-type]
            arrival_ts_ms=1000,
        )

    with pytest.raises(ValueError):
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=True,  # type: ignore[arg-type]
            event_type=WsEventType.ACK,
            event_ts_ms=100,
            arrival_ts_ms=100,
            cloid="0x" + "a" * 32,
        )

    secret_val = "super-sensitive-material-never-echo"
    with pytest.raises(ValueError) as exc_info:
        assert_no_secrets({"nested": {"privateKey": secret_val}})
    assert secret_val not in str(exc_info.value)
    assert "$.nested.privateKey" in str(exc_info.value)

    with pytest.raises(ValueError):
        sanitize_for_strict_json({"bad": float("nan")})
    with pytest.raises(ValueError):
        sanitize_for_strict_json({"bad": float("inf")})
    assert sanitize_for_strict_json({"neg_zero": -0.0})["neg_zero"] == 0.0
    assert to_strict_json({"neg_zero": -0.0}) == '{"neg_zero": 0.0}'


# ---------------------------------------------------------------------------
# 8. AST Pure Python Stdlib Purity Check
# ---------------------------------------------------------------------------
def test_ast_pure_stdlib_purity_zero_io_network_or_wall_clock() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    forbidden_modules = {
        "os",
        "sys",
        "pathlib",
        "io",
        "time",
        "datetime",
        "socket",
        "urllib",
        "http",
        "ssl",
        "subprocess",
        "shutil",
        "tempfile",
        "sqlite3",
        "pickle",
        "marshal",
        "ctypes",
        "importlib",
        "asyncio",
        "threading",
        "multiprocessing",
        "numpy",
        "pandas",
        "scipy",
        "ccxt",
        "requests",
        "websockets",
        "aiohttp",
        "eth_account",
        "web3",
        "hyperliquid",
    }
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in sys.stdlib_module_names, f"Non-stdlib import: {alias.name}"
                assert top not in forbidden_modules, f"Forbidden module import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, "Relative imports forbidden in pure stdlib module"
            assert node.module is not None
            top = node.module.split(".")[0]
            assert top in sys.stdlib_module_names, f"Non-stdlib import: {node.module}"
            assert top not in forbidden_modules, f"Forbidden module import: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"


# ---------------------------------------------------------------------------
# 9. Deterministic Replay Summary, Strict RFC-8259 JSON & Chain Integrity
# ---------------------------------------------------------------------------
def test_build_ws_lifecycle_mirror_summary_deterministic_and_strict_json() -> None:
    s1 = build_ws_lifecycle_mirror_summary(live=False)
    s2 = build_ws_lifecycle_mirror_summary(live=False)

    raw1 = json.dumps(s1, allow_nan=False, sort_keys=True)
    raw2 = json.dumps(s2, allow_nan=False, sort_keys=True)
    assert raw1 == raw2
    assert s1["summary_sha256"] == s2["summary_sha256"]
    assert len(s1["summary_sha256"]) == 64

    assert s1["schema_version"] == SCHEMA_VERSION
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["is_live_data"] is False

    # Verify all 5 mandatory replay scenarios executed as expected
    sc = s1["scenarios"]
    assert sc["normal_maker_fill"]["route"]["status"] == "MAKER_FILLED"
    assert sc["normal_maker_fill"]["route"]["savings_vs_ioc_bp"] > 0.0

    assert sc["partial_fill_and_fallback_ioc"]["duplicate_replay_ingest"]["duplicate_fill_ignored"] is True
    assert sc["partial_fill_and_fallback_ioc"]["route"]["status"] == "PARTIAL_MAKER_FALLBACK_IOC"
    assert sc["partial_fill_and_fallback_ioc"]["route"]["savings_vs_ioc_bp"] < 0.0

    assert sc["cancel_vs_fill_race"]["state_after_cancel_sent"] == "CANCEL_PENDING_UNCERTAIN"
    assert sc["cancel_vs_fill_race"]["late_fill_ingest"]["status"] == "CANCEL_REJECTED_FILLED"
    assert sc["cancel_vs_fill_race"]["stale_cancel_ack_ingest"]["stale_cancel_ack_ignored"] is True

    assert sc["sequence_gap_and_rest_recovery"]["gap_ingest"]["status"] == "SEQUENCE_GAP_HALT"
    assert sc["sequence_gap_and_rest_recovery"]["openings_gate_during_halt"]["allowed"] is False
    assert sc["sequence_gap_and_rest_recovery"]["reductions_gate_during_halt"]["allowed"] is True
    assert sc["sequence_gap_and_rest_recovery"]["rest_reconcile"]["status"] == "RECONCILED_HEALTHY"

    assert sc["one_leg_orphan_fallback_cross"]["orphan_fallback_action"]["action_type"] == "ORPHAN_FALLBACK_CROSS"
    assert sc["one_leg_orphan_fallback_cross"]["orphan_fallback_action"]["reduce_only"] is True
    assert sc["one_leg_orphan_fallback_cross"]["orphan_fallback_action"]["total_orphan_cost_usd"] > 0.0

    assert sc["quote_guards"]["stale_book_rejection"]["reject_reason"] == "STALE_BOOK_REJECTED"
    assert sc["quote_guards"]["unarrived_quote_rejection"]["reject_reason"] == "UNARRIVED_QUOTE_REJECTED"

    ms = s1["mirror_snapshot"]
    assert ms["chain_valid"] is True
    assert len(ms["chain_digest"]) == 64
    assert ms["chain_digest"] != GENESIS_CHAIN_HASH
    assert ms["sequence_gap_count"] == 1
    assert ms["cancel_race_resolved_count"] == 1
    assert ms["orphan_fallback_count"] == 1

    # Multi-asset maker_fill_rate must be USD-notional-weighted (~65.3%), never raw coin-unit sum
    rs = s1["router_summary"]["overall"]
    assert 0.60 < rs["maker_fill_rate"] < 0.70
    assert abs((rs["maker_fill_rate"] + rs["taker_fallback_notional_share"]) - 1.0) < 1e-6
    assert rs["negative_savings_detected"] is True
    assert rs["mean_savings_vs_ioc_bp"] < 0.0


def test_event_chain_detects_tampering() -> None:
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", live=False)
    cid = encode_deterministic_cloid("hyperliquid", "tamper-1", "BTC", "1")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("0.1"),
            limit_px=Decimal("64000.0"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    assert mirror.verify_event_chain() is True
    # Tamper with an entry in the chain -> verification MUST fail!
    mirror._chain_entries[0][2]["payload"]["qty"] = "999.0"
    assert mirror.verify_event_chain() is False


# ---------------------------------------------------------------------------
# 10. Wave 16 Adversarial Audit Regression Probes (Bugs #7, #8, #9)
# ---------------------------------------------------------------------------
def test_audit_bug7_empty_rest_snapshot_keeps_halt_for_unresolved_orders() -> None:
    """Audit Bug #7: Empty REST snapshot after WS gap MUST NOT clear halt while orders are unresolved."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "bug7-probe", "BTC", "intent")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("1.0"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    assert mirror.get_order(cid).state == OrderState.INTENT_RECORDED  # type: ignore[union-attr]

    # Trigger WS sequence gap while tracked order is still INTENT_RECORDED.
    gap = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 50,
            arrival_ts_ms=t0 + 60,
            cloid=cid,
        ),
        now_ms=t0 + 60,
    )
    assert gap.status == "SEQUENCE_GAP_HALT"
    assert mirror.openings_allowed is False
    assert mirror.last_seq == 0

    # Probe 7a: Empty REST snapshot WITHOUT snapshot_ts_ms -> MUST stay halted & not advance seq.
    rec_no_ts = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        now_ms=t0 + 150,
    )
    assert rec_no_ts.reconciled is False
    assert rec_no_ts.status != "RECONCILED_HEALTHY"
    assert rec_no_ts.openings_allowed is False
    assert rec_no_ts.reconcile_required is True
    assert cid in rec_no_ts.unresolved_orders
    assert mirror.last_seq == 0
    assert mirror.openings_allowed is False

    # Probe 7b: Empty REST snapshot WITH fresh snapshot_ts_ms -> STILL halted with unresolved omitted order!
    rec_empty = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        now_ms=t0 + 200,
        snapshot_ts_ms=t0 + 170,
        arrival_ts_ms=t0 + 190,
    )
    assert rec_empty.reconciled is False
    assert rec_empty.status == "RECONCILE_INCOMPLETE_UNRESOLVED_ORDERS"
    assert rec_empty.status != "RECONCILED_HEALTHY"
    assert rec_empty.openings_allowed is False
    assert rec_empty.reductions_allowed is True
    assert rec_empty.reconcile_required is True
    assert rec_empty.unresolved_orders == (cid,)
    assert mirror.last_seq == 0
    assert mirror.get_order(cid).state == OrderState.INTENT_RECORDED  # type: ignore[union-attr]

    # New opening admissions remain strictly blocked; reductions stay allowed.
    cid_new_open = encode_deterministic_cloid("hyperliquid", "bug7-probe", "ETH", "open")
    with pytest.raises(FeedHaltError):
        mirror.register_intent(
            PreSendJournalRecord(
                venue="hyperliquid",
                cloid=cid_new_open,
                coin="ETH",
                side=OrderSide.BUY,
                qty=Decimal("1.0"),
                limit_px=Decimal("3000.00"),
                reduce_only=False,
                sent_ts_ms=t0 + 210,
            ),
            now_ms=t0 + 210,
        )
    assert mirror.can_submit_order(reduce_only=True).allowed is True

    # Probe 7c: Mismatched fill + position evidence (0 fills but exchange position = 1 BTC) -> STILL halted!
    rec_bad_pos = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        now_ms=t0 + 250,
        snapshot_ts_ms=t0 + 220,
        arrival_ts_ms=t0 + 240,
        reconciled_fills=[],
        reconciled_positions_by_coin={"BTC": Decimal("1.0")},
    )
    assert rec_bad_pos.reconciled is False
    assert rec_bad_pos.openings_allowed is False
    assert any("POSITION_RECONCILIATION_MISMATCH" in c for c in rec_bad_pos.conflicts)
    assert mirror.last_seq == 0

    # Probe 7d: Explicit confirmed terminal outcome clears halt cleanly.
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        terminal_order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("0"),
            )
        ],
        now_ms=t0 + 300,
        snapshot_ts_ms=t0 + 270,
        arrival_ts_ms=t0 + 290,
    )
    assert rec_ok.reconciled is True
    assert rec_ok.status == "RECONCILED_HEALTHY"
    assert rec_ok.openings_allowed is True
    assert rec_ok.unresolved_orders == ()
    assert mirror.last_seq == 5
    ord_after = mirror.get_order(cid)
    assert ord_after is not None
    assert ord_after.state == OrderState.CANCELLED
    assert ord_after.cancelled_qty == Decimal("1.0")
    assert ord_after.open_qty == Decimal("0")

    # Probe 7e: Complete fill + position evidence resolves omitted INTENT_RECORDED order cleanly.
    cid2 = encode_deterministic_cloid("hyperliquid", "bug7-probe-2", "BTC", "fill-pos")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid2,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("2.0"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=t0 + 320,
        ),
        now_ms=t0 + 320,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=9,  # gap from 5 -> 9
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 340,
            arrival_ts_ms=t0 + 350,
            cloid=cid2,
        ),
        now_ms=t0 + 350,
    )
    assert mirror.openings_allowed is False
    rec_fp = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=9,
        order_snapshots=[],
        reconciled_fills=[
            RestFillRecord(
                cloid=cid2,
                coin="BTC",
                fill_id="rest-fill-cid2-1",
                fill_qty=Decimal("1.5"),
                fill_px=Decimal("64000.00"),
                is_maker=True,
            )
        ],
        reconciled_positions_by_coin={"BTC": Decimal("1.5")},
        now_ms=t0 + 400,
        snapshot_ts_ms=t0 + 370,
        arrival_ts_ms=t0 + 390,
    )
    assert rec_fp.reconciled is True
    assert rec_fp.status == "RECONCILED_HEALTHY"
    assert mirror.openings_allowed is True
    o2 = mirror.get_order(cid2)
    assert o2 is not None
    assert o2.state == OrderState.RECONCILED_TERMINAL
    assert o2.filled_qty == Decimal("1.5")
    assert o2.open_qty == Decimal("0")
    assert o2.cancelled_qty == Decimal("0.5")
    assert o2.filled_qty + o2.open_qty + o2.cancelled_qty == o2.sent_qty
    assert mirror.verify_event_chain() is True


def test_audit_bug8_exact_quantity_conservation_ws_late_fill_and_rest_filled() -> None:
    """Audit Bug #8: Cancel-then-late-fill & inconsistent REST FILLED enforce sent==filled+open+cancelled."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)

    # Probe 8a: 2-unit order -> ACK -> CANCEL_ACK -> late 1-unit fill!
    cid_a = encode_deterministic_cloid("hyperliquid", "bug8-a", "BTC", "cancel-late-fill")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_a,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("65000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_a,
        ),
        now_ms=t0 + 15,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 25,
            cloid=cid_a,
        ),
        now_ms=t0 + 25,
    )
    ord_a = mirror.get_order(cid_a)
    assert ord_a is not None
    assert ord_a.state == OrderState.CANCELLED
    assert ord_a.filled_qty == Decimal("0")
    assert ord_a.open_qty == Decimal("0")
    assert ord_a.cancelled_qty == Decimal("2")

    # Late 1-unit fill arrives after CANCEL_ACK -> MUST preserve terminal CANCELLED, open=0, cancelled=1!
    late_res = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=3,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 30,
            arrival_ts_ms=t0 + 35,
            cloid=cid_a,
            fill_id="late-fill-1",
            fill_qty=Decimal("1"),
            fill_px=Decimal("65000.00"),
        ),
        now_ms=t0 + 35,
    )
    assert late_res.accepted is True
    assert late_res.status == "LATE_FILL_ON_TERMINAL_ORDER"
    assert ord_a.state == OrderState.CANCELLED
    assert ord_a.is_terminal is True
    assert ord_a.filled_qty == Decimal("1")
    assert ord_a.open_qty == Decimal("0")
    assert ord_a.cancelled_qty == Decimal("1")
    assert ord_a.filled_qty + ord_a.open_qty + ord_a.cancelled_qty == ord_a.sent_qty == Decimal("2")

    # Late fill exceeding remaining cancelled_qty (1.5 > 1) -> fails closed into halt without mutating order!
    with pytest.raises(OverfillError):
        mirror.ingest_event(
            WsOrderEvent(
                venue="hyperliquid",
                seq_num=4,
                event_type=WsEventType.PARTIAL_FILL,
                event_ts_ms=t0 + 40,
                arrival_ts_ms=t0 + 45,
                cloid=cid_a,
                fill_id="late-fill-over",
                fill_qty=Decimal("1.5"),
                fill_px=Decimal("65000.00"),
            ),
            now_ms=t0 + 45,
        )
    assert mirror.openings_allowed is False
    assert mirror.reconcile_required is True
    assert ord_a.filled_qty == Decimal("1")
    assert ord_a.open_qty == Decimal("0")
    assert ord_a.cancelled_qty == Decimal("1")
    assert ord_a.filled_qty + ord_a.open_qty + ord_a.cancelled_qty == ord_a.sent_qty

    # Probe 8b: Inconsistent REST FILLED snapshot with only 1 unit filled on a 2-unit order -> REJECTED!
    mirror_b = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid_b = encode_deterministic_cloid("hyperliquid", "bug8-b", "ETH", "rest-filled-under")
    mirror_b.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_b,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("3000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror_b.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_b,
        ),
        now_ms=t0 + 15,
    )
    # Force gap, then supply inconsistent REST FILLED (1 of 2 filled, open=0, cancelled=0 -> sum=1 != 2).
    mirror_b.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 25,
            cloid=cid_b,
        ),
        now_ms=t0 + 25,
    )
    bad_rest = mirror_b.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid_b,
                coin="ETH",
                status=OrderState.FILLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("3000.00"),
            )
        ],
        now_ms=t0 + 100,
        snapshot_ts_ms=t0 + 80,
        arrival_ts_ms=t0 + 90,
    )
    assert bad_rest.reconciled is False
    assert bad_rest.status == "RECONCILE_FAILED_HALT_MAINTAINED"
    assert bad_rest.openings_allowed is False
    assert bad_rest.reconcile_required is True
    assert any("QUANTITY_CONSERVATION_VIOLATION" in c for c in bad_rest.conflicts)
    assert mirror_b.last_seq == 1
    ord_b = mirror_b.get_order(cid_b)
    assert ord_b is not None
    assert ord_b.state == OrderState.OPEN
    assert ord_b.filled_qty == Decimal("0")
    assert ord_b.open_qty == Decimal("2")
    assert ord_b.cancelled_qty == Decimal("0")
    assert ord_b.filled_qty + ord_b.open_qty + ord_b.cancelled_qty == ord_b.sent_qty

    # Valid REST CANCELLED with 1 filled / 1 cancelled on the 2-unit order DOES satisfy conservation!
    good_rest = mirror_b.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid_b,
                coin="ETH",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("3000.00"),
                fill_ids=("fill-eth-bug8b",),
            )
        ],
        now_ms=t0 + 120,
        snapshot_ts_ms=t0 + 110,
        arrival_ts_ms=t0 + 115,
    )
    assert good_rest.reconciled is True
    assert good_rest.status == "RECONCILED_HEALTHY"
    assert ord_b.state == OrderState.CANCELLED
    assert ord_b.filled_qty == Decimal("1")
    assert ord_b.open_qty == Decimal("0")
    assert ord_b.cancelled_qty == Decimal("1")
    assert ord_b.filled_qty + ord_b.open_qty + ord_b.cancelled_qty == ord_b.sent_qty
    assert mirror_b.verify_event_chain() is True

    # Probe 8c: Live terminal FILL underfill fails closed WITHOUT mutating order quantities!
    mirror_c = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid_c = encode_deterministic_cloid("hyperliquid", "bug8-c", "SOL", "underfill-terminal")
    mirror_c.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_c,
            coin="SOL",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("180.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror_c.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_c,
        ),
        now_ms=t0 + 15,
    )
    with pytest.raises(QuantityConservationError):
        mirror_c.ingest_event(
            WsOrderEvent(
                venue="hyperliquid",
                seq_num=2,
                event_type=WsEventType.FILL,
                event_ts_ms=t0 + 20,
                arrival_ts_ms=t0 + 25,
                cloid=cid_c,
                fill_id="underfill-1",
                fill_qty=Decimal("1"),
                fill_px=Decimal("180.00"),
            ),
            now_ms=t0 + 25,
        )
    assert mirror_c.openings_allowed is False
    assert mirror_c.last_seq == 1
    ord_c = mirror_c.get_order(cid_c)
    assert ord_c is not None
    assert ord_c.filled_qty == Decimal("0")
    assert ord_c.open_qty == Decimal("2")
    assert ord_c.cancelled_qty == Decimal("0")
    assert ord_c.filled_qty + ord_c.open_qty + ord_c.cancelled_qty == ord_c.sent_qty
    assert mirror_c.verify_event_chain() is True


def test_audit_bug9_orphan_mitigation_requires_confirmed_fill_and_revalues_mark() -> None:
    """Audit Bug #9: Unconfirmed fallback MUST NOT clear 2 BTC residual; only confirmed fills credit."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(
        venue="hyperliquid",
        initial_seq=0,
        default_max_orphan_usd=Decimal("250.00"),
        live=False,
    )
    pair_id = "pair-btc-bug9"
    mirror.register_pair(pair_id, max_orphan_usd=Decimal("250.00"))

    cid_long = encode_deterministic_cloid("hyperliquid", "bug9", "BTC", "legA")
    cid_hedge = encode_deterministic_cloid("hyperliquid", "bug9", "BTC", "legB")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_long,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("60000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="PRIMARY",
        )
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_hedge,
            coin="BTC",
            side=OrderSide.SELL,
            qty=Decimal("2"),
            limit_px=Decimal("60010.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="HEDGE",
        )
    )

    # Leg A fills +2 BTC @ $60,000; Leg B cancels with 0 filled -> initial fallback emitted.
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_long,
            fill_id="bug9-fill-a",
            fill_qty=Decimal("2"),
            fill_px=Decimal("60000.00"),
            mark_px=Decimal("60000.00"),
        ),
        now_ms=t0 + 15,
    )
    cancel_res = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 25,
            cloid=cid_hedge,
            mark_px=Decimal("60000.00"),
        ),
        now_ms=t0 + 25,
    )
    assert len(cancel_res.orphan_actions) == 1
    act1 = cancel_res.orphan_actions[0]
    assert act1.fallback_id.startswith("ofb-")
    assert act1.attempt_number == 1
    assert act1.escalation_level == "INITIAL"
    assert act1.side == OrderSide.SELL
    assert act1.orphan_qty == Decimal("2.00000000")
    assert act1.net_orphan_usd == Decimal("120000.000000")
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("2.00000000")
    assert len(mirror.pending_orphan_fallbacks(pair_id)) == 1

    # Subsequent evaluation BEFORE fallback fill confirmation, with BTC mark moved to $65,000:
    # Exposure is NOT cleared; residual revalues dynamically to $130,000 and escalates!
    act2 = mirror.evaluate_orphan_exposure(
        pair_id,
        t0 + 100,
        mark_px_by_coin={"BTC": Decimal("65000.00")},
    )
    assert act2 is not None
    assert act2.fallback_id != act1.fallback_id
    assert act2.attempt_number == 2
    assert act2.escalation_level == "ESCALATED_REEMIT"
    assert act2.prior_pending_fallback_ids == (act1.fallback_id,)
    assert act2.orphan_qty == Decimal("2.00000000")
    assert act2.net_orphan_usd == Decimal("130000.000000")
    fb1_state = mirror.get_orphan_fallback(act1.fallback_id)
    assert fb1_state is not None
    assert fb1_state.status == OrphanFallbackStatus.AMBIGUOUS
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("2.00000000")

    # Reconciling FILLED with partial confirmed qty must fail closed (quantity conservation!).
    with pytest.raises(QuantityConservationError):
        mirror.reconcile_orphan_fallback(
            act1.fallback_id,
            status=OrphanFallbackStatus.FILLED,
            confirmed_filled_qty=Decimal("1"),
            avg_fill_px=Decimal("64950.00"),
            now_ms=t0 + 110,
        )
    assert mirror.openings_allowed is False

    # Reconcile act1 as FAILED (0 filled) and act2 as PARTIALLY_FILLED (1 BTC confirmed filled).
    mirror.reconcile_orphan_fallback(
        act1.fallback_id,
        status=OrphanFallbackStatus.FAILED,
        confirmed_filled_qty=Decimal("0"),
        now_ms=t0 + 120,
        reason="ioc_no_liquidity",
    )
    mirror.reconcile_orphan_fallback(
        act2.fallback_id,
        status=OrphanFallbackStatus.PARTIALLY_FILLED,
        confirmed_filled_qty=Decimal("1"),
        avg_fill_px=Decimal("64950.00"),
        now_ms=t0 + 130,
        fill_ids=("ofb-fill-1",),
    )
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("1.00000000")

    # Next evaluation at mark $70,000 revalues ONLY the 1 remaining naked BTC -> $70,000!
    act3 = mirror.evaluate_orphan_exposure(
        pair_id,
        t0 + 150,
        mark_px_by_coin={"BTC": Decimal("70000.00")},
    )
    assert act3 is not None
    assert act3.attempt_number == 3
    assert act3.escalation_level == "ESCALATED_CRITICAL"
    assert act3.orphan_qty == Decimal("1.00000000")
    assert act3.net_orphan_usd == Decimal("70000.000000")

    # Close act2 remainder as FAILED (preserving its 1 BTC confirmed fill) and confirm act3 FILLED (1 BTC).
    mirror.reconcile_orphan_fallback(
        act2.fallback_id,
        status=OrphanFallbackStatus.FAILED,
        confirmed_filled_qty=Decimal("1"),
        now_ms=t0 + 160,
        reason="partial_remainder_cancelled",
    )
    mirror.reconcile_orphan_fallback(
        act3.fallback_id,
        status=OrphanFallbackStatus.FILLED,
        confirmed_filled_qty=Decimal("1"),
        avg_fill_px=Decimal("69950.00"),
        now_ms=t0 + 170,
        fill_ids=("ofb-fill-2",),
    )
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("0.00000000")
    assert mirror.pending_orphan_fallbacks(pair_id) == ()

    # Now residual exposure is 0 -> re-evaluation cleanly returns None!
    assert (
        mirror.evaluate_orphan_exposure(
            pair_id,
            t0 + 200,
            mark_px_by_coin={"BTC": Decimal("75000.00")},
        )
        is None
    )
    assert mirror.verify_event_chain() is True
    # Snapshot remains strictly RFC-8259 JSON serializable.
    json.dumps(mirror.snapshot(), allow_nan=False)


# ---------------------------------------------------------------------------
# 11. Wave 16 Audit B2 Regression Probes (#7, #8, #9)
# ---------------------------------------------------------------------------
def test_audit_b2_bug7_rest_snapshot_predating_unresolved_intent_keeps_halt() -> None:
    """Audit B2 #7: Empty REST snapshot timestamped 1ms BEFORE intent_ts MUST NOT resolve order or reopen gate."""
    intent_ts = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "b2-bug7", "BTC", "intent")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("1.0"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=intent_ts,
        )
    )

    # Trigger WS sequence gap at seq=5, event_ts=intent_ts + 50
    gap = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.ACK,
            event_ts_ms=intent_ts + 50,
            arrival_ts_ms=intent_ts + 60,
            cloid=cid,
        ),
        now_ms=intent_ts + 60,
    )
    assert gap.status == "SEQUENCE_GAP_HALT"
    assert mirror.openings_allowed is False

    # Repro: Empty REST snapshot timestamped 1ms BEFORE intent_ts with empty fills & zero position!
    rec_pre_intent = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        reconciled_fills=[],
        reconciled_positions_by_coin={"BTC": Decimal("0")},
        now_ms=intent_ts + 100,
        snapshot_ts_ms=intent_ts - 1,
        arrival_ts_ms=intent_ts + 90,
    )
    assert rec_pre_intent.reconciled is False
    assert rec_pre_intent.openings_allowed is False
    assert rec_pre_intent.reconcile_required is True
    assert cid in rec_pre_intent.unresolved_orders
    assert any("REST_SNAPSHOT_PREDATES_UNRESOLVED_INTENT" in c for c in rec_pre_intent.conflicts)
    ord_state = mirror.get_order(cid)
    assert ord_state is not None
    assert ord_state.is_terminal is False
    assert ord_state.state == OrderState.INTENT_RECORDED
    assert mirror.can_submit_order(reduce_only=False).allowed is False
    assert mirror.can_submit_order(reduce_only=True).allowed is True
    assert mirror.last_seq == 0

    # Also predating last_known_event_ts_ms (intent_ts + 49 < intent_ts + 50) MUST keep halt active!
    rec_pre_ev = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        reconciled_fills=[],
        reconciled_positions_by_coin={"BTC": Decimal("0")},
        now_ms=intent_ts + 120,
        snapshot_ts_ms=intent_ts + 49,
        arrival_ts_ms=intent_ts + 110,
    )
    assert rec_pre_ev.reconciled is False
    assert rec_pre_ev.openings_allowed is False
    assert cid in rec_pre_ev.unresolved_orders
    assert ord_state.is_terminal is False

    # Also sequence watermark predating observed gap seq (4 < 5) MUST keep halt active!
    rec_pre_seq = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[],
        reconciled_fills=[],
        reconciled_positions_by_coin={"BTC": Decimal("0")},
        now_ms=intent_ts + 130,
        snapshot_ts_ms=intent_ts + 60,
        arrival_ts_ms=intent_ts + 125,
    )
    assert rec_pre_seq.reconciled is False
    assert rec_pre_seq.openings_allowed is False
    assert any("REST_SNAPSHOT_SEQ_PREDATES_INTENT" in c for c in rec_pre_seq.conflicts)
    assert ord_state.is_terminal is False

    # Authoritative snapshot covering both intent_ts, last_known_event_ts_ms, and seq_num=5 recovers cleanly!
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=5,
        order_snapshots=[],
        reconciled_fills=[],
        reconciled_positions_by_coin={"BTC": Decimal("0")},
        now_ms=intent_ts + 150,
        snapshot_ts_ms=intent_ts + 60,
        arrival_ts_ms=intent_ts + 140,
    )
    assert rec_ok.reconciled is True
    assert rec_ok.openings_allowed is True
    assert ord_state.state == OrderState.RECONCILED_TERMINAL
    assert mirror.verify_event_chain() is True


def test_audit_b2_bug8_rest_reconciled_fill_ids_retained_dedupes_delayed_ws_frame() -> None:
    """Audit B2 #8: REST 1-unit partial fill with reconciled_fills=[fill_1] dedupes delayed WS frame fill_1."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "b2-bug8", "BTC", "partial-dedupe")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("65000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid,
        ),
        now_ms=t0 + 15,
    )
    # Trigger sequence gap at seq=4
    gap = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 30,
            arrival_ts_ms=t0 + 35,
            cloid=cid,
        ),
        now_ms=t0 + 35,
    )
    assert gap.status == "SEQUENCE_GAP_HALT"

    # Unreconciled fill increase (reconciled_fills=[] does not explain +1 delta) -> halt stays active!
    rec_missing_evidence = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.PARTIALLY_FILLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("65000.00"),
            )
        ],
        reconciled_fills=[],
        now_ms=t0 + 80,
        snapshot_ts_ms=t0 + 60,
        arrival_ts_ms=t0 + 75,
    )
    assert rec_missing_evidence.reconciled is False
    assert rec_missing_evidence.openings_allowed is False
    assert any("REST_FILL_EVIDENCE_MISMATCH" in c for c in rec_missing_evidence.conflicts)
    ord_state = mirror.get_order(cid)
    assert ord_state is not None
    assert ord_state.filled_qty == Decimal("0")
    assert ord_state.open_qty == Decimal("2")

    # REST 1-unit partial fill WITH reconciled_fills=[fill_1] commits cleanly & retains fill_1!
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.PARTIALLY_FILLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("65000.00"),
            )
        ],
        reconciled_fills=[
            RestFillRecord(
                cloid=cid,
                coin="BTC",
                fill_id="fill_1",
                fill_qty=Decimal("1"),
                fill_px=Decimal("65000.00"),
                is_maker=True,
            )
        ],
        now_ms=t0 + 100,
        snapshot_ts_ms=t0 + 90,
        arrival_ts_ms=t0 + 95,
    )
    assert rec_ok.reconciled is True
    assert rec_ok.openings_allowed is True
    assert ord_state.filled_qty == Decimal("1")
    assert ord_state.open_qty == Decimal("1")
    assert "fill_1" in ord_state.fill_ids
    assert mirror.confirmed_fill_attribution["fill_1"] == f"order:{cid}"

    # Delayed WS frame arrives at seq=5 carrying the SAME fill_1 -> cleanly deduplicated (NO 1 -> 2 jump!)
    delayed_ws = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 25,
            arrival_ts_ms=t0 + 120,
            cloid=cid,
            fill_id="fill_1",
            fill_qty=Decimal("1"),
            fill_px=Decimal("65000.00"),
        ),
        now_ms=t0 + 120,
    )
    assert delayed_ws.accepted is True
    assert delayed_ws.duplicate_fill_ignored is True
    assert delayed_ws.status == "DUPLICATE_FILL_IGNORED"
    assert ord_state.state == OrderState.PARTIALLY_FILLED
    assert ord_state.filled_qty == Decimal("1")
    assert ord_state.open_qty == Decimal("1")
    assert ord_state.cancelled_qty == Decimal("0")
    assert mirror.verify_event_chain() is True


def test_audit_b2_bug9_global_fill_id_attribution_blocks_double_credit_across_fallbacks() -> None:
    """Audit B2 #9: Confirming same fill_id (1 BTC) on fallback #1 then #2 MUST reject #2 & keep +1 BTC residual."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(
        venue="hyperliquid",
        initial_seq=0,
        default_max_orphan_usd=Decimal("250.00"),
        live=False,
    )
    pair_id = "pair-btc-b2-bug9"
    mirror.register_pair(pair_id, max_orphan_usd=Decimal("250.00"))
    cid_a = encode_deterministic_cloid("hyperliquid", "b2-bug9", "BTC", "legA")
    cid_b = encode_deterministic_cloid("hyperliquid", "b2-bug9", "BTC", "legB")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_a,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("2"),
            limit_px=Decimal("60000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="PRIMARY",
        )
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid_b,
            coin="BTC",
            side=OrderSide.SELL,
            qty=Decimal("2"),
            limit_px=Decimal("60010.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            pair_id=pair_id,
            leg_role="HEDGE",
        )
    )

    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid_a,
            fill_id="legA-fill-2btc",
            fill_qty=Decimal("2"),
            fill_px=Decimal("60000.00"),
            mark_px=Decimal("60000.00"),
        ),
        now_ms=t0 + 15,
    )
    res_cancel = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t0 + 20,
            arrival_ts_ms=t0 + 25,
            cloid=cid_b,
            mark_px=Decimal("60000.00"),
        ),
        now_ms=t0 + 25,
    )
    fb1 = res_cancel.orphan_actions[0]
    fb2 = mirror.evaluate_orphan_exposure(pair_id, t0 + 50, mark_px_by_coin={"BTC": Decimal("60000.00")})
    assert fb2 is not None and fb2.fallback_id != fb1.fallback_id

    # Confirm 1 BTC on fallback #1 with venue fill_id="shared-venue-fill-1"
    mirror.reconcile_orphan_fallback(
        fb1.fallback_id,
        status=OrphanFallbackStatus.PARTIALLY_FILLED,
        confirmed_filled_qty=Decimal("1"),
        avg_fill_px=Decimal("59950.00"),
        now_ms=t0 + 60,
        fill_ids=("shared-venue-fill-1",),
    )
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("1.00000000")
    assert mirror.confirmed_fill_attribution["shared-venue-fill-1"] == f"fallback:{fb1.fallback_id}"

    # Attempt to attribute the EXACT SAME venue fill_id to fallback #2 -> REJECTED before updating qty!
    with pytest.raises(QuantityConservationError, match="DUPLICATE_FILL_ATTRIBUTION"):
        mirror.reconcile_orphan_fallback(
            fb2.fallback_id,
            status=OrphanFallbackStatus.PARTIALLY_FILLED,
            confirmed_filled_qty=Decimal("1"),
            avg_fill_px=Decimal("59950.00"),
            now_ms=t0 + 70,
            fill_ids=("shared-venue-fill-1",),
        )

    # Fallback #2 remains uncredited (0 confirmed), residual stays +1 BTC, and escalation continues!
    fb2_state = mirror.get_orphan_fallback(fb2.fallback_id)
    assert fb2_state is not None
    assert fb2_state.confirmed_filled_qty == Decimal("0")
    assert "shared-venue-fill-1" not in fb2_state.fill_ids
    assert mirror.position_qty_by_coin()["BTC"] == Decimal("1.00000000")

    fb3 = mirror.evaluate_orphan_exposure(pair_id, t0 + 90, mark_px_by_coin={"BTC": Decimal("61000.00")})
    assert fb3 is not None
    assert fb3.attempt_number == 3
    assert fb3.escalation_level == "ESCALATED_CRITICAL"
    assert fb3.orphan_qty == Decimal("1.00000000")
    assert fb3.net_orphan_usd == Decimal("61000.000000")
    assert mirror.verify_event_chain() is True


def test_audit_b3_bug7_stale_explicit_rest_row_cannot_reopen_gate() -> None:
    """Audit B3 #7: Explicit REST rows MUST enforce the same timestamp and sequence floors as omitted orders."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "b3-bug7", "BTC", "explicit-stale")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("1"),
            limit_px=Decimal("65000"),
            reduce_only=False,
            post_only=True,
            sent_ts_ms=t0,
        )
    )
    # Observe WS gap at seq=4 and event_ts=t0+50 -> halts feed
    gap_res = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 50,
            arrival_ts_ms=t0 + 55,
            cloid=cid,
        ),
        now_ms=t0 + 55,
    )
    assert gap_res.status == "SEQUENCE_GAP_HALT"
    assert mirror.openings_allowed is False

    # Stale sequence (seq=3 < 4, ts=t0+60) on explicit CANCELLED row -> MUST stay halted!
    rec_stale_seq = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("0"),
            )
        ],
        now_ms=t0 + 70,
        snapshot_ts_ms=t0 + 60,
        arrival_ts_ms=t0 + 65,
    )
    assert rec_stale_seq.reconciled is False
    assert rec_stale_seq.openings_allowed is False
    assert any("REST_SNAPSHOT_SEQ_PREDATES_INTENT" in c for c in rec_stale_seq.conflicts)

    # Stale timestamp (seq=4, ts=t0+20 < t0+50) on explicit CANCELLED row -> MUST stay halted!
    rec_stale_ts = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("0"),
            )
        ],
        now_ms=t0 + 70,
        snapshot_ts_ms=t0 + 20,
        arrival_ts_ms=t0 + 65,
    )
    assert rec_stale_ts.reconciled is False
    assert rec_stale_ts.openings_allowed is False
    assert any("REST_SNAPSHOT_PREDATES_UNRESOLVED_INTENT" in c for c in rec_stale_ts.conflicts)

    # Authoritative snapshot covering BOTH floors (seq=4, ts=t0+60) reconciles cleanly!
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=4,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="BTC",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("0"),
            )
        ],
        now_ms=t0 + 70,
        snapshot_ts_ms=t0 + 60,
        arrival_ts_ms=t0 + 65,
    )
    assert rec_ok.reconciled is True
    assert rec_ok.openings_allowed is True


def test_audit_b3_bug8_terminal_rest_requires_fill_ids_and_rejects_conflicting_rest_fills() -> None:
    """Audit B3 #8: Terminal REST positive deltas require attributable fill_ids and consistent fill details."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid = encode_deterministic_cloid("hyperliquid", "b3-bug8", "ETH", "term-fill-id")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cid,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("3"),
            limit_px=Decimal("3000"),
            reduce_only=False,
            post_only=True,
            sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=3,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10,
            arrival_ts_ms=t0 + 15,
            cloid=cid,
        ),
        now_ms=t0 + 15,
    )

    # Probe 8a: Terminal CANCELLED with 1 filled unit and NO fill_ids MUST fail closed!
    rec_no_id = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="ETH",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("3000"),
            )
        ],
        now_ms=t0 + 30,
        snapshot_ts_ms=t0 + 25,
        arrival_ts_ms=t0 + 28,
    )
    assert rec_no_id.reconciled is False
    assert rec_no_id.openings_allowed is False
    assert any("REST_FILL_EVIDENCE_MISSING" in c for c in rec_no_id.conflicts)

    # Probe 8b: Conflicting quantities/prices under the SAME REST fill_id MUST fail closed!
    rec_conflict = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="ETH",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("3000"),
                fill_ids=("f-dup-1",),
            )
        ],
        reconciled_fills=[
            RestFillRecord(cloid=cid, coin="ETH", fill_id="f-dup-1", fill_qty=Decimal("1"), fill_px=Decimal("3000")),
            RestFillRecord(cloid=cid, coin="ETH", fill_id="f-dup-1", fill_qty=Decimal("2"), fill_px=Decimal("3050")),
        ],
        now_ms=t0 + 40,
        snapshot_ts_ms=t0 + 35,
        arrival_ts_ms=t0 + 38,
    )
    assert rec_conflict.reconciled is False
    assert any("REST_FILL_CONFLICTING_EVIDENCE" in c for c in rec_conflict.conflicts)

    # Probe 8c: Consistent attributable fill reconciles cleanly and dedupes delayed WS frame!
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid,
                coin="ETH",
                status=OrderState.CANCELLED,
                filled_qty=Decimal("1"),
                avg_fill_px=Decimal("3000"),
                fill_ids=("f-eth-1",),
            )
        ],
        reconciled_fills=[
            RestFillRecord(cloid=cid, coin="ETH", fill_id="f-eth-1", fill_qty=Decimal("1"), fill_px=Decimal("3000")),
        ],
        now_ms=t0 + 50,
        snapshot_ts_ms=t0 + 45,
        arrival_ts_ms=t0 + 48,
    )
    assert rec_ok.reconciled is True
    dup_ws = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 55,
            arrival_ts_ms=t0 + 58,
            cloid=cid,
            fill_id="f-eth-1",
            fill_qty=Decimal("1"),
            fill_px=Decimal("3000"),
            is_maker=True,
        ),
        now_ms=t0 + 58,
    )
    assert dup_ws.status == "DUPLICATE_FILL_IGNORED"
    assert mirror.get_order(cid).filled_qty == Decimal("1")  # type: ignore[union-attr]


def test_audit_b3_bug9_fallback_requires_new_unique_fill_ids_for_positive_delta() -> None:
    """Audit B3 #9: Fallback positive confirmed_filled_qty deltas require NEW globally unique fill_ids."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(
        venue="hyperliquid", initial_seq=0, default_max_orphan_usd=Decimal("100"), live=False
    )
    pair_id = "pair-b3-bug9"
    cid_a = encode_deterministic_cloid("hyperliquid", "b3-bug9", "BTC", "A")
    cid_b = encode_deterministic_cloid("hyperliquid", "b3-bug9", "BTC", "B")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid", cloid=cid_a, coin="BTC", side=OrderSide.BUY,
            qty=Decimal("2"), limit_px=Decimal("60000"), reduce_only=False, post_only=True,
            sent_ts_ms=t0, pair_id=pair_id, leg_role="A",
        )
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid", cloid=cid_b, coin="BTC", side=OrderSide.SELL,
            qty=Decimal("2"), limit_px=Decimal("60000"), reduce_only=False, post_only=True,
            sent_ts_ms=t0, pair_id=pair_id, leg_role="B",
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=1, event_type=WsEventType.FILL,
            event_ts_ms=t0 + 10, arrival_ts_ms=t0 + 12, cloid=cid_a,
            fill_id="leg-a-1", fill_qty=Decimal("2"), fill_px=Decimal("60000"), is_maker=True,
        ),
        now_ms=t0 + 12,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=2, event_type=WsEventType.POST_ONLY_REJECT,
            event_ts_ms=t0 + 15, arrival_ts_ms=t0 + 18, cloid=cid_b,
        ),
        now_ms=t0 + 18,
    )
    fb1 = mirror.evaluate_orphan_exposure(pair_id, t0 + 20, mark_px_by_coin={"BTC": Decimal("60000")})
    assert fb1 is not None

    # Confirm 1 unit under f1
    mirror.reconcile_orphan_fallback(
        fb1.fallback_id,
        status=OrphanFallbackStatus.PARTIALLY_FILLED,
        confirmed_filled_qty=Decimal("1"),
        avg_fill_px=Decimal("59950"),
        fill_ids=("f1",),
        now_ms=t0 + 25,
    )
    # Exact replay of (1, ("f1",)) remains idempotent!
    mirror.reconcile_orphan_fallback(
        fb1.fallback_id,
        status=OrphanFallbackStatus.PARTIALLY_FILLED,
        confirmed_filled_qty=Decimal("1"),
        avg_fill_px=Decimal("59950"),
        fill_ids=("f1",),
        now_ms=t0 + 26,
    )
    assert mirror.get_orphan_fallback(fb1.fallback_id).confirmed_filled_qty == Decimal("1")  # type: ignore[union-attr]

    # Increasing cumulative confirmed qty to 2 reusing ONLY ("f1",) MUST fail closed!
    with pytest.raises(QuantityConservationError, match="FALLBACK_FILL_EVIDENCE_REQUIRED"):
        mirror.reconcile_orphan_fallback(
            fb1.fallback_id,
            status=OrphanFallbackStatus.FILLED,
            confirmed_filled_qty=Decimal("2"),
            avg_fill_px=Decimal("59950"),
            fill_ids=("f1",),
            now_ms=t0 + 27,
        )
    assert mirror.get_orphan_fallback(fb1.fallback_id).confirmed_filled_qty == Decimal("1")  # type: ignore[union-attr]

    # Second fallback attempting positive credit with NO fill_ids MUST fail closed!
    fb2 = mirror.evaluate_orphan_exposure(pair_id, t0 + 30, mark_px_by_coin={"BTC": Decimal("60000")})
    assert fb2 is not None
    with pytest.raises(QuantityConservationError, match="FALLBACK_FILL_EVIDENCE_REQUIRED"):
        mirror.reconcile_orphan_fallback(
            fb2.fallback_id,
            status=OrphanFallbackStatus.FILLED,
            confirmed_filled_qty=Decimal("1"),
            avg_fill_px=Decimal("59950"),
            fill_ids=(),
            now_ms=t0 + 35,
        )
    assert mirror.get_orphan_fallback(fb2.fallback_id).confirmed_filled_qty == Decimal("0")  # type: ignore[union-attr]


def test_audit_b4_bug8_single_id_snapshot_persists_fill_details_and_multi_id_requires_itemized_fills() -> None:
    """Audit B4 #8: Single-ID REST snapshot persists fill details so later conflicting RestFillRecord fails; multi-ID requires reconciled_fills."""
    t0 = 1_763_000_000_000
    mirror = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid1 = encode_deterministic_cloid("hyperliquid", "b4-bug8-1", "ETH", "single-id")
    cid2 = encode_deterministic_cloid("hyperliquid", "b4-bug8-2", "ETH", "multi-id")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid", cloid=cid1, coin="ETH", side=OrderSide.BUY,
            qty=Decimal("2"), limit_px=Decimal("3000"), reduce_only=False, post_only=True, sent_ts_ms=t0,
        )
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid", cloid=cid2, coin="ETH", side=OrderSide.BUY,
            qty=Decimal("2"), limit_px=Decimal("3000"), reduce_only=False, post_only=True, sent_ts_ms=t0,
        )
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=3, event_type=WsEventType.ACK,
            event_ts_ms=t0 + 10, arrival_ts_ms=t0 + 12, cloid=cid1,
        ),
        now_ms=t0 + 12,
    )
    # Multi-ID delta without itemized reconciled_fills MUST fail closed (ambiguous attribution)!
    rec_ambig = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(cloid=cid1, coin="ETH", status=OrderState.CANCELLED, filled_qty=Decimal("1"), avg_fill_px=Decimal("3000"), fees_paid_usd=Decimal("1"), fill_ids=("f-single-1",)),
            RestOrderSnapshot(cloid=cid2, coin="ETH", status=OrderState.CANCELLED, filled_qty=Decimal("2"), avg_fill_px=Decimal("3000"), fill_ids=("f-m1", "f-m2")),
        ],
        now_ms=t0 + 25,
        snapshot_ts_ms=t0 + 20,
        arrival_ts_ms=t0 + 22,
    )
    assert rec_ambig.reconciled is False
    assert any("REST_FILL_EVIDENCE_AMBIGUOUS" in c for c in rec_ambig.conflicts)

    # Single-ID snapshot reconciles and persists (qty=1, px=3000, fee=1) for "f-single-1"
    rec_ok = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(cloid=cid1, coin="ETH", status=OrderState.CANCELLED, filled_qty=Decimal("1"), avg_fill_px=Decimal("3000"), fees_paid_usd=Decimal("1"), fill_ids=("f-single-1",)),
            RestOrderSnapshot(cloid=cid2, coin="ETH", status=OrderState.OPEN, filled_qty=Decimal("0")),
        ],
        now_ms=t0 + 30,
        snapshot_ts_ms=t0 + 25,
        arrival_ts_ms=t0 + 28,
    )
    assert rec_ok.reconciled is True

    # Trigger another halt and submit conflicting RestFillRecord for "f-single-1" (qty=2, px=3100, fee=9) -> MUST FAIL CLOSED!
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=6, event_type=WsEventType.ACK,
            event_ts_ms=t0 + 40, arrival_ts_ms=t0 + 42, cloid=cid2,
        ),
        now_ms=t0 + 42,
    )
    rec_conflict = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=6,
        order_snapshots=[
            RestOrderSnapshot(cloid=cid2, coin="ETH", status=OrderState.CANCELLED, filled_qty=Decimal("0")),
        ],
        reconciled_fills=[
            RestFillRecord(cloid=cid1, coin="ETH", fill_id="f-single-1", fill_qty=Decimal("2"), fill_px=Decimal("3100"), fee_usd=Decimal("9")),
        ],
        now_ms=t0 + 50,
        snapshot_ts_ms=t0 + 45,
        arrival_ts_ms=t0 + 48,
    )
    assert rec_conflict.reconciled is False
    assert any("REST_FILL_CONFLICTING_EVIDENCE" in c for c in rec_conflict.conflicts)

    # Audit B5 #8: Cumulative 2 @ $3,000 snapshot after 1 @ $2,800 ($0.42 fee) with 1 new fill ID
    # and no fee total MUST store implied $3,200 fill ($0.48 maker fee) AND update aggregate fees to $0.90!
    m2 = OrderLifecycleMirror(venue="hyperliquid", initial_seq=0, live=False)
    cid_fee = encode_deterministic_cloid("hyperliquid", "b5-bug8", "ETH", "implied-fee")
    m2.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid", cloid=cid_fee, coin="ETH", side=OrderSide.BUY,
            qty=Decimal("2"), limit_px=Decimal("3200"), reduce_only=False, post_only=True, sent_ts_ms=t0,
        )
    )
    m2.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=1, event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t0 + 10, arrival_ts_ms=t0 + 12, cloid=cid_fee,
            fill_id="f-first-2800", fill_qty=Decimal("1"), fill_px=Decimal("2800"), is_maker=True,
            fee_usd=Decimal("0.42"),
        ),
        now_ms=t0 + 12,
    )
    m2.ingest_event(
        WsOrderEvent(
            venue="hyperliquid", seq_num=3, event_type=WsEventType.ACK,
            event_ts_ms=t0 + 20, arrival_ts_ms=t0 + 22, cloid=cid_fee,
        ),
        now_ms=t0 + 22,
    )
    rec_imp = m2.reconcile_rest_snapshot(
        snapshot_seq_num=3,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cid_fee, coin="ETH", status=OrderState.FILLED,
                filled_qty=Decimal("2"), avg_fill_px=Decimal("3000"),
                fill_ids=("f-first-2800", "f-second-3200"),
            )
        ],
        now_ms=t0 + 30,
        snapshot_ts_ms=t0 + 25,
        arrival_ts_ms=t0 + 28,
    )
    assert rec_imp.reconciled is True
    ord_fee = m2.get_order(cid_fee)
    assert ord_fee is not None
    assert ord_fee.fees_paid_usd == Decimal("0.900000")
