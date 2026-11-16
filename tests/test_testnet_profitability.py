import pytest

from apex.live.testnet_profitability import analyse


def fill(side, qty, price, fee=0, oid="1", coin="A"):
    return dict(t="2026-11-15T00:00:00+00:00", coin=coin, kind="perp",
                side=side, filled=qty, avg_px=price, fee=fee, oid=oid, ok=True)


def test_partial_close_and_reversal_allocate_both_sides_fees():
    r = analyse([fill(1, 2, 100, 2), fill(-1, 1, 110, 1, "2"),
                 fill(-1, 2, 90, 2, "3"), fill(1, 1, 80, 1, "4")])
    assert r["summary"]["closing_fills"] == 3
    assert r["summary"]["wins"] == 2
    assert r["summary"]["net_known_fees"] == pytest.approx(4)
    assert r["summary"]["profit_factor"] == pytest.approx(16 / 12)


def test_missing_fee_does_not_become_zero_or_a_net_win():
    r = analyse([fill(1, 1, 100, None), fill(-1, 1, 101, 0, "2")])
    assert r["summary"]["unknown_fee_closes"] == 1
    assert r["summary"]["net_known_fees"] is None
    assert r["summary"]["win_rate"] is None


def test_duplicate_order_and_malformed_record_are_counted():
    a = fill(1, 1, 100)
    r = analyse([a, a, fill(-1, 1, 110, 0, "2"), fill(1, 1, float("nan"), oid="3", coin="B")])
    assert r["duplicates"] == 1 and r["invalid"] == 1
    assert r["summary"]["closing_fills"] == 1


def test_conflicting_duplicate_invalidates_the_coins_profitability():
    r = analyse([fill(1, 1, 100), fill(1, 2, 100), fill(-1, 1, 110, oid="2")])
    assert r["unreconciled_coins"] == ["A"]
    assert r["summary"]["closing_fills"] == 0


def test_no_closes_is_unavailable_not_zero_win_rate():
    assert analyse([fill(1, 1, 100)])["summary"]["win_rate"] is None


def test_reused_client_id_does_not_remove_distinct_exchange_orders():
    a, b = fill(1, 1, 100), fill(1, 1, 120, oid="2")
    a["cloid"] = b["cloid"] = "reused"
    r = analyse([a, b, fill(-1, 2, 115, oid="3")])
    assert r["accepted_fills"] == 3 and r["duplicates"] == 0
    assert r["summary"]["gross"] == pytest.approx(10)


def test_missing_opening_fee_stops_contaminating_after_full_close():
    r = analyse([fill(1, 1, 100, None), fill(-1, 1, 110, oid="2"),
                 fill(-1, 1, 120, oid="3"), fill(1, 1, 100, oid="4")])
    assert r["closes"][-1]["net"] == pytest.approx(20)


def test_first_reduce_without_entry_invalidates_coin():
    a = fill(-1, 1, 100)
    a["reduce_only"] = True
    r = analyse([a, fill(1, 1, 90, oid="2")])
    assert r["unreconciled_coins"] == ["A"]
    assert r["summary"]["closing_fills"] == 0


def test_failed_and_shadow_orders_are_excluded():
    a = fill(1, 1, 100)
    a["ok"] = False
    b = fill(1, 1, 100, oid="2")
    b["kind"] = "shadow"
    assert analyse([a, b])["accepted_fills"] == 0
