"""The pair executor's Hyperliquid leg on the REAL shared HL order path (ccxt.hyperliquid signing, apex.desk.execution.send_batch and
its cloid lookup) with only HTTP faked (tests/fake_hyperliquid.py). Testnet host only; no live orders."""
from __future__ import annotations

import time
from dataclasses import replace
from decimal import Decimal as Dm

import pytest

from apex.carry_exec import engine as E
from apex.carry_exec import gate
from apex.carry_exec import hl_perp as H
from tests import fake_hyperliquid as fakehl

ccxt = pytest.importorskip("ccxt")

ADDR = "0x" + "1" * 40
KEY = "0x" + "3" * 64
CFG = E.Config()


@pytest.fixture
def hlw(monkeypatch):
    w = fakehl.standard_world(testnet_addr=ADDR, testnet_usdc=5000.0)
    fakehl.install(w, monkeypatch)
    leg = H.HlPerp.testnet(ADDR, KEY, sleep=lambda s: None)
    return w, leg


def intent(leg, side, qty, seq=1, attempt=0, ts=None):
    book = leg.book("ETH")
    return E.Intent(E.client_id(E.HL, CFG, "ETH", seq, E.LEAD, attempt), E.HL, "ETH", "ETH", side, Dm(qty), book.mid, None, Dm("30"),
                    side == E.BUY, E.LEAD, E.OPEN, seq, attempt, ts if ts is not None else int(time.time() * 1000))


def actions(w):
    return [a for a in w.log_actions if a["net"] == "test" and a["type"] == "order"]


def test_rules_and_book_come_from_the_venue(hlw):
    w, leg = hlw
    r = leg.rules("ETH")
    assert r.step == Dm("0.0001") and r.min_notional == Dm("10")
    b = leg.book("ETH")
    assert b.bids[0][0] < b.asks[0][0] and b.exch_ms
    with pytest.raises(E.DataError):
        leg.rules("NOPE")


def test_open_the_short_then_reduce_it(hlw):
    w, leg = hlw
    out = leg.send(intent(leg, E.SELL, "0.01"))
    assert out.state == E.DONE and out.filled == Dm("0.01") and out.fee_ccy == "USDC"
    assert leg.positions() == {"ETH": Dm("-0.01")}
    out = leg.send(intent(leg, E.BUY, "0.01", seq=2))
    assert out.state == E.DONE and out.filled == Dm("0.01")
    assert leg.positions() == {}
    av, ntl = leg.account()
    assert av > 0


def test_a_perp_buy_that_is_not_reduce_only_is_never_sent(hlw):
    w, leg = hlw
    n = len(actions(w))
    bad = replace(intent(leg, E.BUY, "0.01"), reduce_only=False)
    assert leg.send(bad).state == E.UNSENT and len(actions(w)) == n
    bad = replace(intent(leg, E.SELL, "0.01"), reduce_only=True)
    assert leg.send(bad).state == E.UNSENT and len(actions(w)) == n


def test_a_size_off_the_venue_step_is_never_sent(hlw):
    w, leg = hlw
    n = len(actions(w))
    out = leg.send(intent(leg, E.SELL, "0.00001"))
    assert out.state == E.UNSENT and "disagree" in out.reason and len(actions(w)) == n


def test_a_lost_answer_is_looked_up_by_client_id_and_never_resent(hlw):
    w, leg = hlw
    w.ambiguous_after = w.actions                                          # the next action executes and its answer is lost
    it = intent(leg, E.SELL, "0.01")
    out = leg.send(it)
    assert out.state == E.DONE and out.filled == Dm("0.01") and out.via == "lookup"
    assert len(actions(w)) == 1
    w.ambiguous_after = None
    again = leg.lookup(it)                                                 # what a restart asks: the same fill, nothing sent
    assert again.state == E.DONE and again.filled == Dm("0.01") and len(actions(w)) == 1


def test_an_id_never_sent_is_unsent_only_past_the_actions_expiry_on_hls_clock(hlw):
    w, leg = hlw
    now = int(time.time() * 1000)
    fresh = intent(leg, E.SELL, "0.01", seq=9, ts=now)
    assert leg.lookup(fresh).state == E.UNKNOWN                            # it might still land
    old = intent(leg, E.SELL, "0.01", seq=10, ts=now - 200_000)
    out = leg.lookup(old)
    assert out.state == E.UNSENT and out.via == "expired"
    assert actions(w) == []


def test_the_production_host_is_refused_in_this_build(monkeypatch):
    w = fakehl.standard_world(testnet_addr=ADDR)
    fakehl.install(w, monkeypatch)
    ex = ccxt.hyperliquid({"walletAddress": ADDR, "privateKey": KEY, "options": {"builderFee": False, "refSet": True}})
    with pytest.raises(gate.GateRefused):
        H.HlPerp(ex, ADDR, lambda body: {})


# ------------------------------------------------------------------------------------------------ funding and margin reads (PR #5)
class _TestnetEx:
    urls = {"api": {"public": f"https://{gate.HL_TESTNET_HOST}", "private": f"https://{gate.HL_TESTNET_HOST}"}}


def _leg(answers):
    seen = []

    def info(body):
        seen.append(body)
        return answers[body["type"]]
    return H.HlPerp(_TestnetEx(), ADDR, info), seen


def test_funding_rates_are_exact_and_an_unreadable_rate_is_left_out():
    meta = {"universe": [{"name": "ETH", "szDecimals": 4}, {"name": "ZRO", "szDecimals": 1}, {"name": "BAD", "szDecimals": 1},
                         {"name": "NAN", "szDecimals": 1}]}
    ctxs = [{"funding": "0.0000125"}, {"funding": "-0.0041"}, {}, {"funding": "NaN"}]
    leg, seen = _leg({"metaAndAssetCtxs": [meta, ctxs]})
    rates = leg.funding_rates()
    assert rates == {"ETH": Dm("0.0000125"), "ZRO": Dm("-0.0041")} and seen == [{"type": "metaAndAssetCtxs"}]
    assert all(isinstance(v, Dm) for v in rates.values())
    for bad in ({"universe": []}, [meta, ctxs[:2]], [meta], [[], []]):
        leg, _ = _leg({"metaAndAssetCtxs": bad})
        with pytest.raises(E.DataError):
            leg.funding_rates()


def test_margin_used_reads_total_margin_used_and_refuses_junk():
    leg, _ = _leg({})
    assert leg.margin_used({"marginSummary": {"accountValue": "1000", "totalMarginUsed": "412.5"}}) == Dm("412.5")
    for bad in ({"marginSummary": {}}, {"marginSummary": {"totalMarginUsed": "Infinity"}}, {"marginSummary": {"totalMarginUsed": "-1"}},
                {}):
        with pytest.raises(E.DataError):
            leg.margin_used(bad)
