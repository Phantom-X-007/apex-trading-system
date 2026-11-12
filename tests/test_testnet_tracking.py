"""Tracking diagnostics and order-size boundaries, using only temporary state."""
import json
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from apex.desk.execution import VENUE_SKIP, Order
from apex.live import stack_testnet as tn
from apex.live import testnet_gap as tg


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access in offline tracking test")
    monkeypatch.setattr(requests.Session, "request", refuse)


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def venue(tmp_path, held=0):
    sent = []
    ex = SimpleNamespace(
        amount_to_precision=lambda sym, qty: str(int(qty)),
        price_to_precision=lambda sym, px: str(px),
        create_order=lambda *args: sent.append(args) or {"filled": args[3], "average": args[4], "fee": {"cost": 0}},
    )
    v = object.__new__(tn.StackTestnetVenue)
    v.ex, v.state, v.fills_path, v.runner = ex, tmp_path / "testnet", tmp_path / "fills.jsonl", "stack_max"
    v.state.mkdir()
    v.guard = lambda: None
    v.real_coin = lambda c: True
    v.real_account = lambda: (1000, {"LIT": held})
    return v, sent


@pytest.mark.parametrize("side,qty,mid", [(-1, 3.46, 3.11), (-1, 10, 1), (1, 3.46, 3.11)])
def test_minimum_uses_rounded_quantity_and_sent_limit(tmp_path, side, qty, mid):
    v, sent = venue(tmp_path)
    f = v.submit(Order("LIT", side, qty, False, mid, "0x1"))
    assert not f.ok and f.filled_qty == 0 and f.error.startswith(VENUE_SKIP)      # a skip, reported as one: not ok, and not a failure
    assert sent == [] and not (v.state / tn.OWNED).exists()
    skipped = tg._lines(tmp_path / tn.SKIPPED)
    assert len(skipped) == 1 and skipped[0]["usd"] < tn.MIN_ORDER_USD


def test_rounded_minimum_preserves_full_reduce_only_closes(tmp_path):
    v, sent = venue(tmp_path, held=3)
    f = v.submit(Order("LIT", -1, 3, True, 3.11, "0x1"))
    assert f.ok and f.filled_qty == 3 and len(sent) == 1
    assert sent[0][-1]["reduceOnly"] is True


def test_valid_rounded_order_still_sends(tmp_path):
    v, sent = venue(tmp_path)
    f = v.submit(Order("LIT", -1, 4.1, False, 3.11, "0x1"))
    assert f.ok and f.filled_qty == 4 and len(sent) == 1


def world(tmp_path, start="2026-11-09 05:10", end="2026-11-09 08:10"):
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    state = tmp_path / "stack_max"
    rows = [{"ran": t.isoformat(), "equity": 1000} for t in (start, end)]
    write_lines(state / "journal.jsonl", rows)
    write_lines(state / "testnet/journal.jsonl", rows)
    def closes(coins, begin, stop, url):
        return pd.DataFrame({c: 100.0 for c in coins}, index=pd.date_range(begin, stop, freq="h"))
    return state, start, end, closes


@pytest.mark.parametrize("end", ["2026-11-09 05:20", "2026-11-09 06:20"])
def test_gap_waits_for_two_hourly_marks(tmp_path, end):
    _, _, _, _ = world(tmp_path, end=end)
    def no_prices(*args):
        pytest.fail("no hourly return interval exists yet")
    assert tg.gap("stack_max", tmp_path, no_prices)["status"] == "not enough hourly marks yet"


def test_gap_costs_and_execution_counts_use_journal_window(tmp_path):
    state, start, end, closes = world(tmp_path)
    def fill(t, fee):
        return {"t": t.isoformat(), "coin": "AAA", "kind": "perp", "side": 1,
                "ok": True, "filled": 1, "avg_px": 100, "fee": fee, "slippage_bp": 10}
    rows = [fill(start - pd.Timedelta(hours=1), 100), fill(start, 1), fill(end + pd.Timedelta(minutes=1), 100)]
    rows += [{"t": start.isoformat(), "coin": "BBB", "ok": False, "error": "Order must have minimum value of $10"},
             {"t": end.isoformat(), "coin": "CCC", "ok": False, "error": "Order could not immediately match against any resting orders"}]
    write_lines(state / tn.FILLS, rows)
    write_lines(state / tn.SKIPPED, [{"t": start.isoformat(), "coin": "BBB", "usd": 6, "why": "under the $10 minimum"}])
    g = tg.gap("stack_max", tmp_path, closes, minutes=lambda wants, url: {}, rates=lambda *a: {}, user_funding=None)
    assert g["parts"]["fees"] == pytest.approx(-0.001)
    assert g["fill_notional"] == 100
    assert g["execution"]["minimum_rejections"] == 1
    assert g["execution"]["no_book_rejections"] == 1
    assert g["execution"]["minimum_skips"] == 1
    assert g["execution"]["filled_orders"] == 1
    assert any("minimum" in line and "skipped" in line for line in tg.lines(g))
