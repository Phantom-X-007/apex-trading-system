"""Offline regressions at the boundary between order gating and submission."""
import json

import pandas as pd
import pytest

from apex.desk.execution import Executioner, Fill, Order, HyperliquidTestnetVenue
from apex.desk.risk import RiskDecision
from apex.live import order_gate as og


NOW = pd.Timestamp("2026-11-12 03:20")


class RecordingVenue:
    name = "test"

    def __init__(self, state):
        self.state = state
        self.sent = []
        self.reserved = []

    def tradable(self):
        return {"BTC", "ETH", "DOGE"}

    def mids(self):
        return {"BTC": 100.0, "ETH": 100.0, "DOGE": 1.0}

    def refresh(self):
        pass

    def submit(self, order):
        self.sent.append(order)
        count = self.state / og.GATE_FILE
        self.reserved.append(json.loads(count.read_text())["orders"] if count.exists() else None)
        return Fill(order.coin, True, order.qty, order.mid)


def execute(venue, gate, targets=None, pos=None, sliced=True):
    return Executioner(venue, band=0, min_notional=1, gate=gate,
                       slice_usd=100 if sliced else None, pause=lambda _: None).execute(
        RiskDecision(True, {"BTC": 0.3} if targets is None else targets, cycle_id="test"),
        1000, pos or {}, venue.mids())


def gate(state, **kwargs):
    return og.OrderGate(state, NOW, 1.25, 1000, 0.08, **kwargs)


@pytest.mark.parametrize("mode", ["duplicate", "reverse", "mutate"])
def test_gate_cannot_duplicate_reorder_or_inject_submissions(tmp_path, mode):
    class AlteringGate:
        def check(self, orders, *args):
            if mode == "duplicate":
                return orders + orders, {}, {}
            if mode == "reverse":
                return list(reversed(orders)), {}, {}
            orders.append(Order("DOGE", 1, 1000, False, 1, "injected"))
            return orders, {}, {}

    venue = RecordingVenue(tmp_path)
    execute(venue, AlteringGate(), pos={"ETH": 2}, sliced=False)
    assert [(o.coin, o.reduce_only) for o in venue.sent] == [("ETH", True), ("BTC", False)]
    assert len({o.cloid for o in venue.sent}) == len(venue.sent)


def test_all_child_submissions_are_reserved_before_the_first_submit(tmp_path):
    venue = RecordingVenue(tmp_path)
    result = execute(venue, gate(tmp_path))
    assert len(venue.sent) == 3
    assert venue.reserved == [3, 3, 3]
    assert result["gate"]["sent_today"] == 3
    assert result["sliced"] == 2


@pytest.mark.parametrize("existing,cap", [(0, 2), (1, 3)])
def test_day_cap_must_fit_all_children_of_an_opening_order(tmp_path, existing, cap):
    (tmp_path / og.GATE_FILE).write_text(json.dumps({"day": str(NOW.date()), "orders": existing}))
    venue = RecordingVenue(tmp_path)
    result = execute(venue, gate(tmp_path, max_orders_day=cap))
    assert venue.sent == []
    assert "day count" in result["skipped"]["BTC"]
    assert result["gate"]["sent_today"] == existing


def test_exact_daily_capacity_allows_all_children(tmp_path):
    venue = RecordingVenue(tmp_path)
    execute(venue, gate(tmp_path, max_orders_day=3))
    assert len(venue.sent) == 3 and venue.reserved == [3, 3, 3]


def test_cycle_limit_counts_children_but_still_allows_reductions(tmp_path):
    venue = RecordingVenue(tmp_path)
    result = execute(venue, gate(tmp_path, max_orders_cycle=3), pos={"ETH": 2})
    assert [(o.coin, o.reduce_only) for o in venue.sent] == [("ETH", True)] * 2
    assert "cycle" in result["skipped"]["BTC"]
    assert venue.reserved == [2, 2]


def test_reduction_children_can_exceed_daily_limit_and_are_counted(tmp_path):
    venue = RecordingVenue(tmp_path)
    execute(venue, gate(tmp_path, max_orders_day=0), targets={}, pos={"ETH": 3})
    assert len(venue.sent) == 3 and all(o.reduce_only for o in venue.sent)
    assert venue.reserved == [3, 3, 3]


@pytest.mark.parametrize("failure", ["tickets", "count"])
def test_persistence_failure_sends_only_reductions(tmp_path, monkeypatch, failure):
    if failure == "tickets":
        (tmp_path / og.TICKETS).mkdir()
    else:
        def disk_full(*args):
            raise OSError("disk full")
        monkeypatch.setattr(og, "_save", disk_full)
    venue = RecordingVenue(tmp_path)
    result = execute(venue, gate(tmp_path), pos={"ETH": 2})
    assert len(venue.sent) == 2 and all(o.reduce_only for o in venue.sent)
    assert "reductions only" in result["skipped"]["BTC"]


@pytest.mark.parametrize("state", [
    {}, {"day": str(NOW.date())}, {"orders": 1},
    {"day": str(NOW.date()), "orders": 1.5},
    {"day": str(NOW.date()), "orders": True},
    {"day": str(NOW.date()), "orders": "2"},
    {"day": "not-a-day", "orders": 0},
    {"day": "2026-11-13", "orders": 0},
])
def test_invalid_counter_cannot_reset_daily_capacity(tmp_path, state):
    (tmp_path / og.GATE_FILE).write_text(json.dumps(state))
    venue = RecordingVenue(tmp_path)
    result = execute(venue, gate(tmp_path), pos={"ETH": 2})
    assert len(venue.sent) == 2 and all(o.reduce_only for o in venue.sent)
    assert "unreadable" in result["skipped"]["BTC"]


@pytest.mark.parametrize("url", [
    "https://api.hyperliquid-testnet.xyz.evil.example",
    "https://evil.example/hyperliquid-testnet",
    "https://api.hyperliquid.xyz?next=hyperliquid-testnet",
    "https://hyperliquid-testnet@evil.example",
    "http://api.hyperliquid-testnet.xyz",
    "https://api.hyperliquid-testnet.xyz:444",
])
def test_venue_rejects_testnet_lookalikes_before_loading_markets(url):
    class Exchange:
        urls = {"api": {"public": url, "private": url}}

        def load_markets(self):
            pytest.fail("must reject URL before contacting a venue")

    with pytest.raises(RuntimeError, match="testnet"):
        HyperliquidTestnetVenue(exchange=Exchange())


def test_venue_rejects_empty_api_endpoints():
    class Exchange:
        urls = {"api": {}}

        def load_markets(self):
            pytest.fail("empty endpoint configuration must be rejected")

    with pytest.raises(RuntimeError, match="testnet"):
        HyperliquidTestnetVenue(exchange=Exchange())
