"""Offline deterministic unit & microstructure tests for apex/sim/matching_engine_sim.py."""
from __future__ import annotations

from decimal import Decimal
import json

import pytest

from apex.sim.matching_engine_sim import (
    DeterministicCLOB,
    LatencyEventQueue,
    OrderAck,
    OrderSpec,
    OrderStatus,
    OrderType,
    SCENARIO_CALM_TWO_SIDED,
    SCENARIO_FLASH_CRASH_VACUUM,
    SCENARIO_HAWKES_TOXIC_BURST,
    SCENARIO_LIQUIDATION_CASCADE_REBOUND,
    SCENARIO_NAMES,
    STPMode,
    Side,
    generate_synthetic_market_scenario,
    make_passive_mm_callback,
    run_clob_replay_benchmark,
)


# ---------------------------------------------------------------------------
# 1. Exact Decimal Tick/Lot Validation, Idempotency & Zero-Sum Conservation
# ---------------------------------------------------------------------------


def test_strict_decimal_tick_lot_validation_and_idempotency() -> None:
    clob = DeterministicCLOB(
        symbol="ETH-PERP",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("0.01"),
        min_notional=Decimal("10"),
    )

    # Off-tick price rejected without mutating book or sequence
    bad_tick = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="1.00", price="100.03")
    )
    assert bad_tick.status == OrderStatus.REJECTED
    assert bad_tick.reject_reason == "INVALID_TICK"
    assert clob.seq == 0

    # Off-lot quantity rejected
    bad_lot = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="1.005", price="100.05")
    )
    assert bad_lot.status == OrderStatus.REJECTED
    assert bad_lot.reject_reason == "INVALID_LOT"
    assert clob.seq == 0

    # Non-positive or non-finite rejected
    zero_qty = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="0", price="100.05")
    )
    assert zero_qty.status == OrderStatus.REJECTED
    assert zero_qty.reject_reason == "INVALID_LOT"

    nan_px = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="1.00", price=float("nan"))
    )
    assert nan_px.status == OrderStatus.REJECTED
    assert nan_px.reject_reason == "INVALID_TICK"

    # Below min_notional rejected
    too_small = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="0.05", price="100.00")
    )
    assert too_small.status == OrderStatus.REJECTED
    assert too_small.reject_reason == "MIN_NOTIONAL"

    # Valid order with client_order_id succeeds; exact duplicate rejected
    ok = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="1.00",
            price="100.05",
            client_order_id="cloid-001",
        ),
        ts_ms=100,
    )
    assert ok.status == OrderStatus.NEW
    dup = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="1.00",
            price="100.05",
            client_order_id="cloid-001",
        ),
        ts_ms=101,
    )
    assert dup.status == OrderStatus.REJECTED
    assert dup.reject_reason == "DUPLICATE_CLIENT_ORDER_ID"
    assert len(clob.open_orders("alice")) == 1
    clob.check_invariants()


# ---------------------------------------------------------------------------
# 2. Strict FIFO Queue Priority & Modify Priority Semantics
# ---------------------------------------------------------------------------


def test_strict_fifo_queue_priority_at_identical_price_ticks() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))

    # Three resting makers at identical price 100.00 in strict order: alice, bob, carol
    a1 = clob.submit_order(
        OrderSpec("alice", Side.SELL, OrderType.LIMIT, qty="2.0", price="100.00"),
        ts_ms=10,
    )
    b1 = clob.submit_order(
        OrderSpec("bob", Side.SELL, OrderType.LIMIT, qty="3.0", price="100.00"),
        ts_ms=11,
    )
    c1 = clob.submit_order(
        OrderSpec("carol", Side.SELL, OrderType.LIMIT, qty="4.0", price="100.00"),
        ts_ms=12,
    )
    assert a1.seq < b1.seq < c1.seq

    # Incoming buyer sweeps 3.5 -> must fill ALL 2.0 of alice first, then 1.5 of bob, 0 of carol
    taker_ack = clob.submit_order(
        OrderSpec("dave", Side.BUY, OrderType.LIMIT, qty="3.5", price="100.05"),
        ts_ms=20,
    )
    assert taker_ack.status == OrderStatus.FILLED
    assert taker_ack.filled_qty == Decimal("3.5")
    assert len(taker_ack.fills) == 2

    # Strictly priced at resting maker's price 100.00 (never taker limit 100.05 or mid)
    assert taker_ack.fills[0].maker_owner_id == "alice"
    assert taker_ack.fills[0].maker_order_id == a1.order_id
    assert taker_ack.fills[0].qty == Decimal("2.0")
    assert taker_ack.fills[0].price == Decimal("100.00")

    assert taker_ack.fills[1].maker_owner_id == "bob"
    assert taker_ack.fills[1].maker_order_id == b1.order_id
    assert taker_ack.fills[1].qty == Decimal("1.5")
    assert taker_ack.fills[1].price == Decimal("100.00")

    # Bob has 1.5 left ahead of Carol's 4.0
    bob_ord = clob.get_order(b1.order_id)
    carol_ord = clob.get_order(c1.order_id)
    assert bob_ord is not None and bob_ord.remaining_qty == Decimal("1.5")
    assert carol_ord is not None and carol_ord.remaining_qty == Decimal("4.0")
    assert clob.get_order(a1.order_id) is None
    clob.check_invariants()


def test_modify_order_downsize_preserves_fifo_upsize_loses_fifo() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))

    first = clob.submit_order(
        OrderSpec("alice", Side.BUY, OrderType.LIMIT, qty="5.0", price="99.00"),
        ts_ms=10,
    )
    second = clob.submit_order(
        OrderSpec("bob", Side.BUY, OrderType.LIMIT, qty="5.0", price="99.00"),
        ts_ms=11,
    )
    assert first.order_id is not None and second.order_id is not None

    # Downsize alice from 5.0 -> 3.0 at same price: MUST preserve FIFO priority ahead of bob
    mod_down = clob.modify_order(first.order_id, new_qty="3.0", owner_id="alice", ts_ms=12)
    assert mod_down.status == OrderStatus.NEW
    assert mod_down.remaining_qty == Decimal("3.0")
    assert clob.get_order(first.order_id).seq < clob.get_order(second.order_id).seq

    # Upsize alice from 3.0 -> 4.0 at same price: MUST lose FIFO priority behind bob
    mod_up = clob.modify_order(first.order_id, new_qty="4.0", owner_id="alice", ts_ms=13)
    assert mod_up.remaining_qty == Decimal("4.0")
    assert clob.get_order(first.order_id).seq > clob.get_order(second.order_id).seq

    # Now an aggressive sell of 5.0 must fill bob completely before touching alice
    sell_ack = clob.submit_order(
        OrderSpec("taker", Side.SELL, OrderType.MARKET, qty="5.0"),
        ts_ms=14,
    )
    assert len(sell_ack.fills) == 1
    assert sell_ack.fills[0].maker_owner_id == "bob"
    assert sell_ack.fills[0].qty == Decimal("5.0")
    clob.check_invariants()


# ---------------------------------------------------------------------------
# 3. POST_ONLY (ALO), IOC, FOK, STOP_MARKET, REDUCE_ONLY
# ---------------------------------------------------------------------------


def test_post_only_rejects_crossing_or_locking_touch() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    clob.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="5.0", price="99.90"), ts_ms=1
    )
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="5.0", price="100.10"), ts_ms=2
    )
    seq_before = clob.seq

    # BUY at 100.10 (locks ask) and 100.15 (crosses ask) both rejected atomically
    lock_buy = clob.submit_order(
        OrderSpec("maker", Side.BUY, OrderType.POST_ONLY, qty="1.0", price="100.10"),
        ts_ms=3,
    )
    cross_buy = clob.submit_order(
        OrderSpec("maker", Side.BUY, OrderType.POST_ONLY, qty="1.0", price="100.15"),
        ts_ms=4,
    )
    # SELL at 99.90 (locks bid) and 99.85 (crosses bid) both rejected atomically
    lock_sell = clob.submit_order(
        OrderSpec("maker", Side.SELL, OrderType.POST_ONLY, qty="1.0", price="99.90"),
        ts_ms=5,
    )
    cross_sell = clob.submit_order(
        OrderSpec("maker", Side.SELL, OrderType.POST_ONLY, qty="1.0", price="99.85"),
        ts_ms=6,
    )

    for ack in (lock_buy, cross_buy, lock_sell, cross_sell):
        assert ack.status == OrderStatus.REJECTED
        assert ack.reject_reason == "POST_ONLY_WOULD_CROSS"
        assert ack.fills == ()
    assert clob.seq == seq_before

    # Touch-safe POST_ONLY inside spread (99.95 bid, 100.05 ask) accepted cleanly
    ok_bid = clob.submit_order(
        OrderSpec("maker", Side.BUY, OrderType.POST_ONLY, qty="1.0", price="99.95"),
        ts_ms=7,
    )
    ok_ask = clob.submit_order(
        OrderSpec("maker", Side.SELL, OrderType.POST_ONLY, qty="1.0", price="100.05"),
        ts_ms=8,
    )
    assert ok_bid.status == OrderStatus.NEW
    assert ok_ask.status == OrderStatus.NEW
    assert clob.bbo()["bid_price"] == "99.95"
    assert clob.bbo()["ask_price"] == "100.05"
    clob.check_invariants()


def test_ioc_partial_fill_and_instant_cancel_of_residual() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="2.0", price="100.00"), ts_ms=1
    )
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="3.0", price="100.05"), ts_ms=2
    )

    # IOC buy up to 100.02 for qty 5.0 -> fills 2.0 at 100.00, cancels residual 3.0 immediately
    ioc_ack = clob.submit_order(
        OrderSpec("taker", Side.BUY, OrderType.IOC, qty="5.0", price="100.02"), ts_ms=3
    )
    assert ioc_ack.status == OrderStatus.CANCELLED
    assert ioc_ack.reject_reason == "IOC_PARTIAL_CANCELLED"
    assert ioc_ack.filled_qty == Decimal("2.0")
    assert ioc_ack.remaining_qty == Decimal("0")
    assert ioc_ack.avg_fill_price == Decimal("100.00")
    assert len(clob.open_orders("taker")) == 0
    assert clob.bbo()["bid_price"] is None
    assert clob.bbo()["ask_price"] == "100.05"

    # IOC with no crossing liquidity -> 0 filled, cancelled immediately, never rests
    ioc_miss = clob.submit_order(
        OrderSpec("taker", Side.BUY, OrderType.IOC, qty="1.0", price="100.00"), ts_ms=4
    )
    assert ioc_miss.status == OrderStatus.CANCELLED
    assert ioc_miss.reject_reason == "IOC_NO_LIQUIDITY"
    assert ioc_miss.filled_qty == Decimal("0")
    assert len(clob.open_orders("taker")) == 0
    clob.check_invariants()


def test_fok_atomic_rejection_leaves_book_completely_untouched() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    a1 = clob.submit_order(
        OrderSpec("mm1", Side.SELL, OrderType.LIMIT, qty="2.0", price="100.00"), ts_ms=1
    )
    a2 = clob.submit_order(
        OrderSpec("mm2", Side.SELL, OrderType.LIMIT, qty="2.5", price="100.02"), ts_ms=2
    )
    snap_before = clob.l2_snapshot(depth=10)
    seq_before = clob.seq

    # FOK buy 5.0 at 100.02 (only 4.5 available) -> atomic reject, ZERO mutation
    fok_fail = clob.submit_order(
        OrderSpec("taker", Side.BUY, OrderType.FOK, qty="5.0", price="100.02"), ts_ms=3
    )
    assert fok_fail.status == OrderStatus.REJECTED
    assert fok_fail.reject_reason == "FOK_INSUFFICIENT_LIQUIDITY"
    assert fok_fail.filled_qty == Decimal("0")
    assert fok_fail.fills == ()
    assert clob.seq == seq_before
    snap_after = clob.l2_snapshot(depth=10)
    snap_before_cmp = {k: v for k, v in snap_before.items() if k != "ts_ms"}
    snap_after_cmp = {k: v for k, v in snap_after.items() if k != "ts_ms"}
    assert snap_after_cmp == snap_before_cmp
    assert clob.get_order(a1.order_id).remaining_qty == Decimal("2.0")
    assert clob.get_order(a2.order_id).remaining_qty == Decimal("2.5")

    # FOK buy 4.5 at 100.02 -> fills atomically across both levels
    fok_ok = clob.submit_order(
        OrderSpec("taker", Side.BUY, OrderType.FOK, qty="4.5", price="100.02"), ts_ms=4
    )
    assert fok_ok.status == OrderStatus.FILLED
    assert fok_ok.filled_qty == Decimal("4.5")
    assert len(fok_ok.fills) == 2
    assert clob.bbo()["ask_price"] is None
    clob.check_invariants()


def test_stop_market_trigger_execution_and_reduce_only_enforcement() -> None:
    clob = DeterministicCLOB(
        tick_size=Decimal("0.01"),
        lot_size=Decimal("0.1"),
        min_notional=Decimal("10"),
    )

    # Flat account cannot place REDUCE_ONLY order
    ro_flat = clob.submit_order(
        OrderSpec(
            "trader",
            Side.SELL,
            OrderType.LIMIT,
            qty="1.0",
            price="100.00",
            reduce_only=True,
        ),
        ts_ms=1,
    )
    assert ro_flat.status == OrderStatus.REJECTED
    assert ro_flat.reject_reason == "REDUCE_ONLY_WOULD_INCREASE"

    # Build resting book & establish long +2.0 position for trader at 100.00
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="5.0", price="100.00"), ts_ms=2
    )
    clob.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="3.0", price="94.90"), ts_ms=3
    )
    clob.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="5.0", price="94.80"), ts_ms=4
    )
    open_long = clob.submit_order(
        OrderSpec("trader", Side.BUY, OrderType.MARKET, qty="2.0"), ts_ms=5
    )
    assert open_long.status == OrderStatus.FILLED
    assert Decimal(clob.account_state("trader")["position"]) == Decimal("2.0")

    # Same-side REDUCE_ONLY BUY rejected while long
    ro_same = clob.submit_order(
        OrderSpec(
            "trader",
            Side.BUY,
            OrderType.LIMIT,
            qty="1.0",
            price="99.00",
            reduce_only=True,
        ),
        ts_ms=6,
    )
    assert ro_same.status == OrderStatus.REJECTED
    assert ro_same.reject_reason == "REDUCE_ONLY_WOULD_INCREASE"

    # Protective REDUCE_ONLY STOP_MARKET SELL at trigger 95.00 (even with qty 5.0 > pos 2.0, clamped to 2.0!)
    stop_ack = clob.submit_order(
        OrderSpec(
            "trader",
            Side.SELL,
            OrderType.STOP_MARKET,
            qty="5.0",
            trigger_price="95.00",
            reduce_only=True,
        ),
        ts_ms=7,
    )
    assert stop_ack.status == OrderStatus.TRIGGER_PENDING
    assert stop_ack.qty == Decimal("2.0")
    assert len(clob.stop_orders("trader")) == 1
    # Stop is NOT in L2 book
    assert clob.bbo()["ask_price"] == "100"

    # Mark price above trigger (96.00) does NOT fire SELL stop
    fired_none = clob.trigger_stops(Decimal("96.00"), ts_ms=8)
    assert fired_none == []
    assert len(clob.stop_orders("trader")) == 1

    # Mark price crosses trigger (95.00) -> fires and closes exactly 2.0 (never flips short!)
    fired = clob.trigger_stops(Decimal("95.00"), ts_ms=9)
    assert len(fired) == 1
    assert fired[0].status == OrderStatus.FILLED
    assert fired[0].filled_qty == Decimal("2.0")
    assert fired[0].avg_fill_price == Decimal("94.90")
    assert Decimal(clob.account_state("trader")["position"]) == Decimal("0")
    assert len(clob.stop_orders("trader")) == 0
    clob.check_invariants()

    # Full-position reduce-only close below min_notional ($10) MUST be allowed (GROUND_TRUTH §1.1)
    clob2 = DeterministicCLOB(
        tick_size=Decimal("0.01"),
        lot_size=Decimal("0.01"),
        min_notional=Decimal("10"),
    )
    clob2.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="1.00", price="100.00"), ts_ms=1
    )
    clob2.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="1.00", price="99.00"), ts_ms=2
    )
    # Open 0.15 ($15 >= $10), close 0.10 ($9.90? Wait: open 0.25, close 0.20, leaving 0.05 = $4.95 < $10)
    clob2.submit_order(
        OrderSpec("u", Side.BUY, OrderType.MARKET, qty="0.25"), ts_ms=3
    )
    clob2.submit_order(
        OrderSpec("u", Side.SELL, OrderType.MARKET, qty="0.20", reduce_only=True), ts_ms=4
    )
    assert Decimal(clob2.account_state("u")["position"]) == Decimal("0.05")
    # Remaining 0.05 * 99 = $4.95 < $10, but full-position reduce-only close MUST pass!
    close_dust = clob2.submit_order(
        OrderSpec("u", Side.SELL, OrderType.MARKET, qty="0.05", reduce_only=True), ts_ms=5
    )
    assert close_dust.status == OrderStatus.FILLED
    assert Decimal(clob2.account_state("u")["position"]) == Decimal("0")
    clob2.check_invariants()


# ---------------------------------------------------------------------------
# 4. Self-Trade Prevention (All 3 STP Modes)
# ---------------------------------------------------------------------------


def test_stp_cancel_newest_preserves_resting_order_and_prevents_self_trade() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    # External ask at 99.99 (qty 1.0) + self ask at 100.00 (qty 2.0)
    clob.submit_order(
        OrderSpec("bob", Side.SELL, OrderType.LIMIT, qty="1.0", price="99.99"), ts_ms=1
    )
    self_rest = clob.submit_order(
        OrderSpec("alice", Side.SELL, OrderType.LIMIT, qty="2.0", price="100.00"), ts_ms=2
    )

    ack = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="5.0",
            price="100.00",
            stp_mode=STPMode.CANCEL_NEWEST,
        ),
        ts_ms=3,
    )
    # Filled 1.0 against bob, then aborted on alice's own resting order; zero self-trades!
    assert ack.status == OrderStatus.CANCELLED
    assert ack.reject_reason == "STP_CANCEL_NEWEST"
    assert ack.filled_qty == Decimal("1.0")
    assert ack.remaining_qty == Decimal("0")
    assert len(ack.fills) == 1
    assert ack.fills[0].maker_owner_id == "bob"
    assert all(f.maker_owner_id != f.taker_owner_id for f in clob.trades())

    # Alice's resting ask is completely untouched in queue
    still_resting = clob.get_order(self_rest.order_id)
    assert still_resting is not None
    assert still_resting.remaining_qty == Decimal("2.0")
    assert still_resting.seq == self_rest.seq
    clob.check_invariants()


def test_stp_cancel_oldest_cancels_resting_and_continues_matching() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    self_rest = clob.submit_order(
        OrderSpec("alice", Side.SELL, OrderType.LIMIT, qty="2.0", price="100.00"), ts_ms=1
    )
    bob_rest = clob.submit_order(
        OrderSpec("bob", Side.SELL, OrderType.LIMIT, qty="1.5", price="100.00"), ts_ms=2
    )

    ack = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="3.0",
            price="100.00",
            stp_mode=STPMode.CANCEL_OLDEST,
        ),
        ts_ms=3,
    )
    # Alice's resting ask cancelled, matched 1.5 with bob, residual 1.5 rests on bid book
    assert self_rest.order_id in ack.stp_cancelled_order_ids
    assert clob.get_order(self_rest.order_id) is None
    assert clob.get_order(bob_rest.order_id) is None
    assert ack.status == OrderStatus.PARTIALLY_FILLED
    assert ack.filled_qty == Decimal("1.5")
    assert ack.remaining_qty == Decimal("1.5")
    assert len(ack.fills) == 1
    assert ack.fills[0].maker_owner_id == "bob"
    assert all(f.maker_owner_id != f.taker_owner_id for f in clob.trades())
    assert clob.bbo()["bid_price"] == "100"
    assert clob.bbo()["bid_qty"] == "1.5"
    clob.check_invariants()


def test_stp_decrement_and_cancel_reduces_both_without_trade_or_fee() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))

    # Case A: resting larger than incoming (resting 3.0 vs incoming 2.0 -> resting becomes 1.0)
    r1 = clob.submit_order(
        OrderSpec("alice", Side.SELL, OrderType.LIMIT, qty="3.0", price="100.00"), ts_ms=1
    )
    ack_a = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="2.0",
            price="100.00",
            stp_mode=STPMode.DECREMENT_AND_CANCEL,
        ),
        ts_ms=2,
    )
    assert ack_a.status == OrderStatus.CANCELLED
    assert ack_a.reject_reason == "STP_DECREMENT_AND_CANCEL"
    assert ack_a.fills == ()
    assert ack_a.stp_decremented_qty == Decimal("2.0")
    assert clob.get_order(r1.order_id).remaining_qty == Decimal("1.0")
    assert Decimal(clob.account_state("alice")["fees_paid"]) == Decimal("0")
    assert Decimal(clob.account_state("alice")["position"]) == Decimal("0")

    # Case B: incoming larger than remaining resting (incoming 2.5 vs resting 1.0 + bob 1.0)
    clob.submit_order(
        OrderSpec("bob", Side.SELL, OrderType.LIMIT, qty="1.0", price="100.00"), ts_ms=3
    )
    ack_b = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.LIMIT,
            qty="2.5",
            price="100.00",
            stp_mode=STPMode.DECREMENT_AND_CANCEL,
        ),
        ts_ms=4,
    )
    assert r1.order_id in ack_b.stp_cancelled_order_ids
    assert clob.get_order(r1.order_id) is None
    assert ack_b.stp_decremented_qty == Decimal("1.0")
    assert ack_b.filled_qty == Decimal("1.0")
    assert ack_b.remaining_qty == Decimal("0.5")
    assert ack_b.status == OrderStatus.PARTIALLY_FILLED
    assert len(ack_b.fills) == 1
    assert ack_b.fills[0].maker_owner_id == "bob"
    assert all(f.maker_owner_id != f.taker_owner_id for f in clob.trades())
    clob.check_invariants()


def test_fok_stp_conflict_rejects_atomically_without_touching_self_order() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    self_ord = clob.submit_order(
        OrderSpec("alice", Side.SELL, OrderType.LIMIT, qty="5.0", price="100.00"), ts_ms=1
    )
    seq_before = clob.seq

    for mode in (STPMode.CANCEL_NEWEST, STPMode.CANCEL_OLDEST, STPMode.DECREMENT_AND_CANCEL):
        ack = clob.submit_order(
            OrderSpec(
                "alice",
                Side.BUY,
                OrderType.FOK,
                qty="3.0",
                price="100.00",
                stp_mode=mode,
            ),
            ts_ms=2,
        )
        assert ack.status == OrderStatus.REJECTED
        assert ack.reject_reason == "FOK_INSUFFICIENT_LIQUIDITY"
        assert clob.seq == seq_before
        assert clob.get_order(self_ord.order_id).remaining_qty == Decimal("5.0")


# ---------------------------------------------------------------------------
# 5. Deterministic Latency Race & Adverse Pick-Off Tests
# ---------------------------------------------------------------------------


def test_latency_event_queue_direct_cancel_vs_sweep_race() -> None:
    """Direct discrete-event proof: low cancel_latency beats informed sweep; high loses."""

    def _run_single_race(cancel_latency_ms: int) -> tuple[OrderAck, OrderAck]:
        clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
        q = LatencyEventQueue(
            order_latency_ms=5,
            cancel_latency_ms=cancel_latency_ms,
            md_latency_ms=0,
        )
        # Maker has resting bid at 100.00 prior to shock at t=1000
        rest = clob.submit_order(
            OrderSpec("maker", Side.BUY, OrderType.POST_ONLY, qty="2.0", price="100.00"),
            ts_ms=500,
        )
        assert rest.order_id is not None

        # At t=1000, shock hits: informed taker sweeps with 15ms wire latency; maker cancels
        q.schedule_order(
            1000,
            OrderSpec("informed_taker", Side.SELL, OrderType.MARKET, qty="2.0"),
            latency_ms=15,
            source="informed_taker",
        )
        q.schedule_cancel(
            1000,
            order_id=rest.order_id,
            owner_id="maker",
            source="maker",
        )

        taker_ack: OrderAck | None = None
        cancel_ack: OrderAck | None = None
        for ev in q.drain():
            if ev.event_type == "SUBMIT_ORDER":
                taker_ack = clob.submit_order(ev.payload, ts_ms=ev.deliver_ts_ms)
            elif ev.event_type == "CANCEL_ORDER":
                p = ev.payload
                cancel_ack = clob.cancel_order(
                    order_id=p["order_id"],
                    owner_id=p["owner_id"],
                    ts_ms=ev.deliver_ts_ms,
                )
        assert taker_ack is not None and cancel_ack is not None
        return taker_ack, cancel_ack

    # Fast cancel (5ms < 15ms taker): maker cancels cleanly, 0 adverse fills!
    fast_taker, fast_cancel = _run_single_race(cancel_latency_ms=5)
    assert fast_cancel.status == OrderStatus.CANCELLED
    assert fast_taker.filled_qty == Decimal("0")

    # Slow cancel (50ms > 15ms taker): taker sweeps maker FIRST, cancel arrives late & fails!
    slow_taker, slow_cancel = _run_single_race(cancel_latency_ms=50)
    assert slow_taker.status == OrderStatus.FILLED
    assert slow_taker.filled_qty == Decimal("2.0")
    assert slow_cancel.status == OrderStatus.REJECTED
    assert slow_cancel.reject_reason == "ORDER_NOT_FOUND"


def test_higher_cancel_latency_increases_adverse_pickoffs_in_toxic_bursts() -> None:
    """Prove in full CLOB replay that higher cancel_latency_ms increases cancel-race adverse fills."""
    cb_fast = make_passive_mm_callback(
        quote_size="2.0",
        half_spread_ticks=1,
        toxic_cancel_threshold=0.55,
        requote_drift_ticks=1,
    )
    cb_slow = make_passive_mm_callback(
        quote_size="2.0",
        half_spread_ticks=1,
        toxic_cancel_threshold=0.55,
        requote_drift_ticks=1,
    )

    fast = run_clob_replay_benchmark(
        cb_fast,
        SCENARIO_HAWKES_TOXIC_BURST,
        latency_ms=5,
        seed=42,
        n_steps=200,
        order_latency_ms=5,
        cancel_latency_ms=2,
        md_latency_ms=2,
    )
    slow = run_clob_replay_benchmark(
        cb_slow,
        SCENARIO_HAWKES_TOXIC_BURST,
        latency_ms=80,
        seed=42,
        n_steps=200,
        order_latency_ms=5,
        cancel_latency_ms=80,
        md_latency_ms=2,
    )

    assert fast["latency_race"]["cancels_sent"] > 0
    assert slow["latency_race"]["cancels_sent"] > 0
    assert (
        slow["latency_race"]["cancel_race_adverse_fills"]
        > fast["latency_race"]["cancel_race_adverse_fills"]
    )
    assert slow["latency_race"]["late_cancels"] > fast["latency_race"]["late_cancels"]
    assert slow["latency_race"]["adverse_pnl_impact"] < fast["latency_race"]["adverse_pnl_impact"]


# ---------------------------------------------------------------------------
# 6. All 4 Synthetic Scenarios, Bit-for-Bit Determinism & JSON Safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario_name", SCENARIO_NAMES)
def test_all_scenarios_bit_for_bit_deterministic_and_json_safe(scenario_name: str) -> None:
    s1 = generate_synthetic_market_scenario(scenario_name, n_steps=120, seed=77, initial_mid=100.0)
    s2 = generate_synthetic_market_scenario(scenario_name, n_steps=120, seed=77, initial_mid=100.0)

    j1 = json.dumps(s1, sort_keys=True, allow_nan=False)
    j2 = json.dumps(s2, sort_keys=True, allow_nan=False)
    assert j1 == j2
    assert len(s1["steps"]) == 120

    # Benchmark bit-for-bit determinism across repeated runs with identical seed
    r1 = run_clob_replay_benchmark(
        make_passive_mm_callback(),
        scenario_name,
        latency_ms=25,
        seed=77,
        n_steps=120,
    )
    r2 = run_clob_replay_benchmark(
        make_passive_mm_callback(),
        scenario_name,
        latency_ms=25,
        seed=77,
        n_steps=120,
    )
    rj1 = json.dumps(r1, sort_keys=True, allow_nan=False)
    rj2 = json.dumps(r2, sort_keys=True, allow_nan=False)
    assert rj1 == rj2

    # Sanity-check scenario-specific microstructure signatures
    if scenario_name == SCENARIO_CALM_TWO_SIDED:
        assert s1["summary"]["toxic_step_count"] == 0
        assert s1["summary"]["mean_liquidity_multiplier"] > 0.90
    elif scenario_name == SCENARIO_HAWKES_TOXIC_BURST:
        assert s1["summary"]["toxic_step_count"] > 0
    elif scenario_name == SCENARIO_FLASH_CRASH_VACUUM:
        assert s1["summary"]["max_drawdown_bps"] > 500.0
        assert min(st["liquidity_multiplier"] for st in s1["steps"]) < 0.20
    elif scenario_name == SCENARIO_LIQUIDATION_CASCADE_REBOUND:
        assert s1["summary"]["liquidation_step_count"] > 0
        assert s1["summary"]["max_drawdown_bps"] > 500.0
        assert Decimal(s1["summary"]["end_fair_price"]) > Decimal(s1["summary"]["min_fair_price"])


def test_snapshots_acks_fills_and_accounts_are_strictly_json_safe() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.01"))
    ack1 = clob.submit_order(
        OrderSpec("maker", Side.SELL, OrderType.POST_ONLY, qty="2.50", price="100.05"),
        ts_ms=10,
    )
    ack2 = clob.submit_order(
        OrderSpec("taker", Side.BUY, OrderType.IOC, qty="1.25", price="100.10"),
        ts_ms=20,
    )
    assert len(ack2.fills) == 1

    payload = {
        "ack1": ack1.to_dict(),
        "ack2": ack2.to_dict(),
        "fill": ack2.fills[0].to_dict(),
        "bbo": clob.bbo(),
        "l2": clob.l2_snapshot(depth=20),
        "maker_account": clob.account_state("maker"),
        "taker_account": clob.account_state("taker"),
        "open_orders": clob.open_orders(),
        "stop_orders": clob.stop_orders(),
    }
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["bbo"]["ask_price"] == "100.05"
    assert decoded["bbo"]["ask_qty"] == "1.25"
    assert decoded["maker_account"]["position"] == "-1.25"
    assert decoded["taker_account"]["position"] == "1.25"
    clob.check_invariants()


def test_stop_market_buy_stop_fifo_order_and_stale_reduce_only_cancel() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    # Two ask levels: 105.00 (2.0) and 105.50 (5.0)
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="2.0", price="105.00"), ts_ms=1
    )
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="5.0", price="105.50"), ts_ms=2
    )
    clob.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="5.0", price="100.00"), ts_ms=3
    )

    # Establish short -2.0 for alice and -2.0 for bob
    clob.submit_order(OrderSpec("alice", Side.SELL, OrderType.MARKET, qty="2.0"), ts_ms=4)
    clob.submit_order(OrderSpec("bob", Side.SELL, OrderType.MARKET, qty="2.0"), ts_ms=5)

    # Alice places BUY stop at 105.00 FIRST; Bob places BUY stop at 105.00 SECOND
    s_alice = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.STOP_MARKET,
            qty="2.0",
            trigger_price="105.00",
            reduce_only=True,
        ),
        ts_ms=6,
    )
    s_bob = clob.submit_order(
        OrderSpec(
            "bob",
            Side.BUY,
            OrderType.STOP_MARKET,
            qty="2.0",
            trigger_price="105.00",
            reduce_only=True,
        ),
        ts_ms=7,
    )
    assert s_alice.seq < s_bob.seq

    # Trigger at 105.00 -> Alice MUST fire first and get 105.00, Bob gets 105.50
    acks = clob.trigger_stops(Decimal("105.00"), ts_ms=10)
    assert len(acks) == 2
    assert acks[0].owner_id == "alice" and acks[0].avg_fill_price == Decimal("105.00")
    assert acks[1].owner_id == "bob" and acks[1].avg_fill_price == Decimal("105.50")
    assert Decimal(clob.account_state("alice")["position"]) == Decimal("0")
    assert Decimal(clob.account_state("bob")["position"]) == Decimal("0")
    clob.check_invariants()


def test_reduce_only_resting_orders_auto_trim_after_partial_close() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    clob.submit_order(
        OrderSpec("mm", Side.SELL, OrderType.LIMIT, qty="5.0", price="100.00"), ts_ms=1
    )
    clob.submit_order(
        OrderSpec("mm", Side.BUY, OrderType.LIMIT, qty="5.0", price="99.00"), ts_ms=2
    )
    # Trader goes long +5.0
    clob.submit_order(OrderSpec("trader", Side.BUY, OrderType.MARKET, qty="5.0"), ts_ms=3)
    # Places two resting reduce-only SELL limits: 3.0 @ 101.00 and 4.0 @ 102.00 (total capped to 5.0!)
    r1 = clob.submit_order(
        OrderSpec(
            "trader",
            Side.SELL,
            OrderType.LIMIT,
            qty="3.0",
            price="101.00",
            reduce_only=True,
        ),
        ts_ms=4,
    )
    r2 = clob.submit_order(
        OrderSpec(
            "trader",
            Side.SELL,
            OrderType.LIMIT,
            qty="4.0",
            price="102.00",
            reduce_only=True,
        ),
        ts_ms=5,
    )
    # Cumulative resting reduce-only qty cannot exceed +5.0 -> r1 keeps 3.0, r2 trimmed to 2.0
    assert clob.get_order(r1.order_id).remaining_qty == Decimal("3.0")
    assert clob.get_order(r2.order_id).remaining_qty == Decimal("2.0")

    # Trader closes 4.0 at market -> position drops to +1.0 -> r1 trimmed to 1.0, r2 cancelled!
    clob.submit_order(
        OrderSpec("trader", Side.SELL, OrderType.MARKET, qty="4.0", reduce_only=True),
        ts_ms=6,
    )
    assert Decimal(clob.account_state("trader")["position"]) == Decimal("1.0")
    assert clob.get_order(r1.order_id).remaining_qty == Decimal("1.0")
    assert clob.get_order(r2.order_id) is None
    clob.check_invariants()


def test_cancel_by_client_order_id_ownership_and_stop_cancel() -> None:
    clob = DeterministicCLOB(tick_size=Decimal("0.01"), lot_size=Decimal("0.1"))
    ord_ack = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.POST_ONLY,
            qty="1.0",
            price="99.00",
            client_order_id="alice-bid-1",
        ),
        ts_ms=1,
    )
    stop_ack = clob.submit_order(
        OrderSpec(
            "alice",
            Side.BUY,
            OrderType.STOP_MARKET,
            qty="1.0",
            trigger_price="105.00",
            client_order_id="alice-stop-1",
        ),
        ts_ms=2,
    )

    # Bob cannot cancel Alice's order
    wrong_owner = clob.cancel_order(ord_ack.order_id, owner_id="bob", ts_ms=3)
    assert wrong_owner.status == OrderStatus.REJECTED
    assert wrong_owner.reject_reason == "ORDER_NOT_OWNED"

    # Alice cancels both resting and stop orders by client_order_id
    c1 = clob.cancel_order(client_order_id="alice-bid-1", owner_id="alice", ts_ms=4)
    c2 = clob.cancel_order(client_order_id="alice-stop-1", owner_id="alice", ts_ms=5)
    assert c1.status == OrderStatus.CANCELLED
    assert c2.status == OrderStatus.CANCELLED
    assert clob.open_orders("alice") == []
    assert clob.stop_orders("alice") == []
    clob.check_invariants()


def test_causal_clock_separation_in_replay_benchmark() -> None:
    """Verify strategy only observes MD from md_event_ts_ms <= now_ms - md_latency_ms."""
    observed_ages: list[int] = []
    md_ts_seen: list[int] = []

    def _observer(obs: dict) -> list:
        observed_ages.append(obs["md_age_ms"])
        md_ts_seen.append(obs["md_event_ts_ms"])
        assert obs["now_ms"] == obs["md_event_ts_ms"] + obs["md_age_ms"]
        assert obs["bbo"]["ts_ms"] == obs["md_event_ts_ms"]
        assert obs["l2"]["ts_ms"] == obs["md_event_ts_ms"]
        return []

    rep = run_clob_replay_benchmark(
        _observer,
        SCENARIO_CALM_TWO_SIDED,
        latency_ms=30,
        md_latency_ms=15,
        seed=11,
        n_steps=40,
    )
    assert len(observed_ages) == 40
    assert all(age == 15 for age in observed_ages)
    assert md_ts_seen == sorted(md_ts_seen)
    assert rep["l2_spread_stats"]["samples"] == 40
