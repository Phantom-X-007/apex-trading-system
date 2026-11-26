"""Tests for CCXTBroker.modify_sl place-then-cancel stop safety (apex/execution/brokers.py)."""
from __future__ import annotations

import logging

import pytest

from apex.execution.brokers import BrokerPosition, CCXTBroker


class FakeExchange:
    def __init__(self, *, fail_create: bool = False, fail_cancel: bool = False):
        self.fail_create = fail_create
        self.fail_cancel = fail_cancel
        self.events = []
        self._seq = 100

    def price_to_precision(self, symbol, price):
        return f"{float(price):.2f}"

    def create_order(self, symbol, order_type, side, amount, params=None):
        self.events.append(("create", symbol, order_type, side, amount, dict(params or {})))
        if self.fail_create:
            raise RuntimeError("exchange rejected replacement stop")
        self._seq += 1
        return {"id": f"stop-{self._seq}"}

    def cancel_order(self, order_id, symbol):
        self.events.append(("cancel", order_id, symbol))
        if self.fail_cancel:
            raise RuntimeError("cancel failed")
        return {"id": order_id, "status": "canceled"}


def _broker(ex: FakeExchange, *, existing_stop: str | None = None, pos: list[BrokerPosition] | None = None) -> CCXTBroker:
    b = CCXTBroker.__new__(CCXTBroker)
    b.ex = ex
    b.sandbox = True
    b._stops = {"BTC/USDT:USDT": existing_stop} if existing_stop else {}
    b.positions = lambda sym: list(pos or [])  # type: ignore[method-assign]
    return b


def test_modify_sl_places_new_stop_before_cancelling_old_stop():
    ex = FakeExchange()
    b = _broker(ex, existing_stop="stop-old")
    assert b.modify_sl("BTC/USDT:USDT", 1, 59_500.0, side=1, lots=0.5) is True
    assert [e[0] for e in ex.events] == ["create", "cancel"]
    assert ex.events[0][2:5] == ("STOP_MARKET", "sell", 0.5)
    assert ex.events[0][5] == {"stopPrice": "59500.00", "reduceOnly": True}
    assert ex.events[1] == ("cancel", "stop-old", "BTC/USDT:USDT")
    assert b._stops["BTC/USDT:USDT"] == "stop-101"


def test_modify_sl_failed_create_leaves_old_stop_intact_and_never_cancels():
    ex = FakeExchange(fail_create=True)
    b = _broker(ex, existing_stop="stop-old")
    with pytest.raises(RuntimeError, match="rejected replacement stop"):
        b.modify_sl("BTC/USDT:USDT", 1, 59_500.0, side=1, lots=0.5)
    assert [e[0] for e in ex.events] == ["create"]
    assert b._stops["BTC/USDT:USDT"] == "stop-old"


def test_modify_sl_logs_cancel_failure_and_keeps_new_stop_tracked(caplog):
    ex = FakeExchange(fail_cancel=True)
    b = _broker(ex, existing_stop="stop-old")
    with caplog.at_level(logging.WARNING):
        assert b.modify_sl("BTC/USDT:USDT", 1, 61_000.0, side=-1, lots=0.25) is True
    assert [e[0] for e in ex.events] == ["create", "cancel"]
    assert ex.events[0][3] == "buy"
    assert b._stops["BTC/USDT:USDT"] == "stop-101"
    assert "failed to cancel old stop stop-old" in caplog.text


def test_modify_sl_returns_false_when_flat_and_touches_nothing():
    ex = FakeExchange()
    b = _broker(ex, existing_stop="stop-old", pos=[])
    assert b.modify_sl("BTC/USDT:USDT", 1, 59_500.0) is False
    assert ex.events == []
    assert b._stops["BTC/USDT:USDT"] == "stop-old"
