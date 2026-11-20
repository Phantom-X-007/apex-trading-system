"""Resting closes (owner's go 2026-11-20): a whole close the thin testnet book cannot take now rests as a reduce-only post-only limit,
survives between passes and while the PC is away, and is cancelled before the next pass reads the account."""
import json

import pandas as pd
import pytest

from apex.live import hl_core_exec as hx
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401
from tests.test_testnet_handoff import go


class RestEx(X.FakeEx):
    """The stand-in exchange with resting limit orders and cancels by client id."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.cancelled = []

    def market(self, sym):
        return {"precision": {"price": 0.01}}

    def create_order(self, sym, kind, side, amount, price, params):
        if kind == "limit":
            assert params["reduceOnly"] is True and params["postOnly"] is True and tn.is_resting_cloid(params["clientOrderId"])
            self.open.append({"clientOrderId": params["clientOrderId"], "symbol": sym, "side": side, "amount": amount, "price": price,
                              "info": {"coin": sym.split("/")[0], "cloid": params["clientOrderId"]}})
            return {"id": "r" + str(len(self.open))}
        return super().create_order(sym, kind, side, amount, price, params)

    def cancel_orders(self, ids, sym, params):
        cids = set(params["clientOrderId"])
        self.cancelled += sorted(cids)
        self.open = [o for o in self.open if o["clientOrderId"] not in cids]

    def fill_resting(self, cid):
        """A taker arrives while the runner is away: the resting order fills in full."""
        o = next(o for o in self.open if o["clientOrderId"] == cid)
        self.open.remove(o)
        c, sgn = o["info"]["coin"], 1 if o["side"] == "buy" else -1
        self.pos[c] = self.pos.get(c, 0.0) + sgn * o["amount"]
        self.fills.append({"coin": c, "sz": str(o["amount"]), "side": "B" if sgn > 0 else "A", "cloid": cid, "oid": 9000 + len(self.fills),
                           "tid": 9000 + len(self.fills), "time": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000), "fee": "0",
                           "feeToken": "USDC"})


def test_the_price_rests_inside_the_spread_never_past_the_band_from_the_mark():
    assert tn.resting_price(1, 100.0, 95.0, 104.0, 0.01, 0.05) == pytest.approx(103.99)       # one tick under the offer
    assert tn.resting_price(1, 100.0, 95.0, 110.0, 0.01, 0.05) == pytest.approx(105.0)        # capped at the band from the mark
    assert tn.resting_price(-1, 100.0, 96.0, 104.0, 0.01, 0.05) == pytest.approx(96.01)
    assert tn.resting_price(-1, 100.0, 90.0, 104.0, 0.01, 0.05) == pytest.approx(95.0)
    assert tn.resting_price(1, 100.0, 99.0, None, 0.01, 0.05) == pytest.approx(100.0)         # nothing offered: at the mark
    assert tn.resting_price(1, 100.0, 101.0, 101.005, 0.01, 0.05) == pytest.approx(100.995)   # a tight book: just under the offer
    assert tn.resting_price(1, 0.0, 1, 2, 0.01, 0.05) is None


def _stuck(tmp_path, monkeypatch, ex):
    sw = tmp_path / "RESTING_CLOSES"
    sw.write_text("owner go", encoding="utf-8")
    monkeypatch.setattr(tn, "RESTING_SWITCH", sw)
    go(tmp_path, ex, X.SAT)
    v, _spot = tn.open_venue("stack_c", tmp_path / "stack_c" / "testnet", X.SAT, X.KEYS, X.fake_info(ex), ex, lambda: X.MIDS, lambda: {})
    v.real_account()
    c = next(k for k, q in ex.pos.items() if q and k != "HYPE")
    v.__dict__["stuck_now"] = {c: 5000.0}
    ex.books = {c: [[{"px": str(X.TN_MIDS.get(c, 100.0) * 0.93), "sz": "1", "n": 1}],
                    [{"px": str(X.TN_MIDS.get(c, 100.0) * 1.07), "sz": "1", "n": 1}]]}
    return v, c


def test_a_stuck_whole_close_rests_reduce_only_for_the_whole_position(tmp_path, monkeypatch):
    ex = RestEx()
    v, c = _stuck(tmp_path, monkeypatch, ex)
    r = v.rest_closes()
    assert r[c]["ok"] and len(ex.open) == 1
    o = ex.open[0]
    assert o["amount"] == pytest.approx(abs(ex.pos[c]), rel=1e-6) and o["side"] == ("sell" if ex.pos[c] > 0 else "buy")
    owned = hx._load(tmp_path / "stack_c" / "testnet" / tn.OWNED)
    assert o["clientOrderId"].lower() in owned["cloids"]                                    # owned before it went
    assert hx._load(tmp_path / "stack_c" / "testnet" / tn.RESTING)["resting"]


def test_a_fill_while_away_is_the_runners_own_and_the_next_pass_cancels_what_is_left_first(tmp_path, monkeypatch):
    ex = RestEx()
    v, c = _stuck(tmp_path, monkeypatch, ex)
    v.rest_closes()
    ex.fill_resting(ex.open[0]["clientOrderId"])
    assert not ex.pos.get(c)
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert r["status"] in ("traded", "watched", "ok"), r.get("reason")


def test_open_resting_orders_are_cancelled_before_the_account_is_read(tmp_path, monkeypatch):
    ex = RestEx()
    v, c = _stuck(tmp_path, monkeypatch, ex)
    v.rest_closes()
    cid = ex.open[0]["clientOrderId"]
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert cid in ex.cancelled and r["status"] != "refused", r.get("reason")


def test_without_the_switch_an_open_order_still_refuses_the_start(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, "RESTING_SWITCH", tmp_path / "absent")
    ex = RestEx()
    go(tmp_path, ex, X.SAT)
    ex.open.append({"clientOrderId": "0x" + "ab" * 16, "info": {"coin": "BTC", "cloid": "0x" + "ab" * 16}})
    r = go(tmp_path, ex, X.SAT + X.HOUR, force=True)
    assert r["status"] == "refused"


def test_the_end_of_a_pass_and_a_limits_pass_leave_the_resting_close_on_the_book(tmp_path, monkeypatch):
    ex = RestEx()
    v, c = _stuck(tmp_path, monkeypatch, ex)
    v.rest_closes()
    cid = ex.open[0]["clientOrderId"]
    tn.save_owned(v, None, tmp_path / "stack_c" / "testnet")
    assert cid not in ex.cancelled and len(ex.open) == 1
    st = tmp_path / "stack_c" / "testnet"
    v2, _ = tn.open_venue("stack_c", st, X.SAT, X.KEYS, X.fake_info(ex), ex, lambda: X.MIDS, lambda: {}, cancel_resting=False)
    assert cid not in ex.cancelled and len(ex.open) == 1
