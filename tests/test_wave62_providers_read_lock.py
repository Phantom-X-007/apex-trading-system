"""Wave 62 (lane-b), W62 Opus audit A-14 of apex/live/w60_wiring_providers.py: the Polymarket balance read and the Kalshi positions
pagination did their HTTP while holding the transport's lock, the one send() takes, so a slow read delayed an exit. Now each
request is signed under the lock and sent outside it; the gates and the fail-closed answers are unchanged. Fakes only."""

from __future__ import annotations

import json
import threading
from decimal import Decimal as D

import pytest

from apex.live import deribit_mt5_pred_transports as T
from apex.live import w60_wiring_providers as P
from tests.test_wave61_b4_wiring_providers import NOW_S, kalshi, poly


class _Slow:
    """An HTTP answer that blocks until released: the read is in flight while the test checks the transport's lock."""

    def __init__(self, answer):
        self.answer, self.entered, self.release = answer, threading.Event(), threading.Event()

    def __call__(self, req):
        self.entered.set()
        assert self.release.wait(30)
        return self.answer(req)


def _lock_free_while_in_flight(t, slow, read):
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("v", read()))
    th.start()
    try:
        assert slow.entered.wait(30)
        got = t._lock.acquire(timeout=2)                      # what send() does first: never held up by the read
        if got:
            t._lock.release()
    finally:
        slow.release.set()
        th.join(30)
    return got, out.get("v")


def test_a14_polymarket_balance_http_runs_outside_the_send_lock(tmp_path):
    slow = _Slow(lambda req: (200, json.dumps({"balance": "12340000"})))
    t = poly(tmp_path, slow)
    got, value = _lock_free_while_in_flight(t, slow, lambda: P.PredictionPositionReader(polymarket=t)("polymarket", "pm-1", "YES"))
    assert got is True and value == D("12.340000")


def test_a14_polymarket_request_is_signed_under_the_lock(tmp_path, monkeypatch):
    t = poly(tmp_path, lambda req: (200, json.dumps({"balance": "1"})))
    real, held = T.polymarket_l2_headers, []

    def signing(**kw):
        held.append(t._lock._is_owned())
        return real(**kw)
    monkeypatch.setattr(T, "polymarket_l2_headers", signing)
    assert P.PredictionPositionReader(polymarket=t)("polymarket", "pm-1", "YES") == D("0.000001") and held == [True]
    assert t._http.seen[0].headers["POLY_SIGNATURE"] == T.polymarket_hmac_signature(t._api_secret.reveal(), NOW_S, "GET",
                                                                                     P.POLY_BALANCE_PATH)


def _kalshi_pages(req):
    if "cursor=c1" in req.url:
        return 200, json.dumps({"market_positions": [{"ticker": "K-1", "position": 3, "position_fp": "3"}], "cursor": ""})
    return 200, json.dumps({"market_positions": [{"ticker": "K-0", "position": 9}], "cursor": "c1"})


def test_a14_kalshi_pages_run_outside_the_send_lock_and_sign_under_it():
    slow = _Slow(_kalshi_pages)
    held = []
    t = kalshi(slow)
    t._signer = lambda m: (held.append(t._lock._is_owned()), "c2ln")[1]
    got, value = _lock_free_while_in_flight(t, slow, lambda: P.PredictionPositionReader(kalshi=t)("kalshi", "K-1", "YES"))
    assert got is True and value == D(3) and held == [True, True]           # two pages, each signed under the lock


def test_a14_kalshi_split_request_is_the_transports_own_request_byte_for_byte():
    seen = []
    t = kalshi(lambda req: (seen.append(req), (200, json.dumps({"market_positions": [], "cursor": ""})))[1])
    query = {"ticker": "K-1", "limit": 2, "cursor": "c 1/x"}
    assert P.PredictionPositionReader._kalshi_get(t, P.KALSHI_POSITIONS_PATH, query) == t._request("GET", P.KALSHI_POSITIONS_PATH,
                                                                                                    query=query)
    assert seen[0] == seen[1]


@pytest.mark.parametrize("status", [500, 503, 408, 425, 499])
def test_a14_kalshi_split_request_keeps_the_fail_closed_statuses(status):
    t = kalshi(lambda req: (status, ""))
    for call in (lambda: P.PredictionPositionReader._kalshi_get(t, P.KALSHI_POSITIONS_PATH, {"ticker": "K"}),
                 lambda: t._request("GET", P.KALSHI_POSITIONS_PATH, query={"ticker": "K"})):
        with pytest.raises(T.TransportError) as e:
            call()
        assert e.value.reason == f"HTTP_{status}"
    assert P.PredictionPositionReader(kalshi=t)("kalshi", "K", "YES") is None
