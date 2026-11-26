"""Regression tests for audit E08: route all unmetered Hyperliquid REST readers through apex.ratelimit
so background research/verification jobs yield to live trading and cannot exhaust the 1,200 weight/min IP budget."""
from __future__ import annotations

import json

import pytest

from apex import ratelimit as rl


class _Resp:
    def __init__(self, body, ok: bool = True, code: int = 200):
        self._body = body
        self.ok = ok
        self.status_code = code
        self.content = json.dumps(body).encode("utf-8")

    def raise_for_status(self):
        pass

    def json(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def spy_rl(monkeypatch):
    calls = {"acquire": [], "charge": []}

    def acq(weight, priority="research", bucket="mainnet", block=True):
        calls["acquire"].append((weight, priority, bucket))
        return True

    def chg(weight, bucket="mainnet"):
        calls["charge"].append((weight, bucket))

    monkeypatch.setattr(rl, "acquire", acq)
    monkeypatch.setattr(rl, "charge", chg)
    return calls


def test_e08_ledger_verify_info_meters_research_and_items(monkeypatch, spy_rl):
    from apex.fund import ledger_verify as lv

    rows = [{"time": i, "fundingRate": "0.0001"} for i in range(40)]
    monkeypatch.setattr(lv, "_http", lambda url, body=None, timeout=30: json.dumps(rows).encode())
    body = {"type": "fundingHistory", "coin": "BTC", "startTime": 0, "endTime": 100}
    out = lv.info(body, pause=0.0, sleep=lambda s: None)
    assert len(out) == 40
    assert spy_rl["acquire"] == [(20, "research", "mainnet")]
    assert spy_rl["charge"] == [(2, "mainnet")]


def test_e08_venue_recorder_post_meters_hyperliquid_only(monkeypatch, spy_rl):
    import requests
    from apex import venue_recorder as vr

    monkeypatch.setattr(requests, "post", lambda url, json=None, timeout=15, headers=None: _Resp([["BTC", []]]))
    vr._post(vr.HYPERLIQUID, {"type": "predictedFundings"})
    assert spy_rl["acquire"] == [(20, "research", "mainnet")]

    spy_rl["acquire"].clear()
    vr._post("https://api.bybit.com/v5/market/tickers", {"type": "other"})
    assert spy_rl["acquire"] == []


def test_e08_vault_book_state_meters_research(monkeypatch, spy_rl):
    import requests
    from apex import vault_book as vb

    monkeypatch.setattr(vb.time, "sleep", lambda s: None)
    monkeypatch.setattr(requests, "post", lambda url, json=None, timeout=30: _Resp({"assetPositions": []}))
    assert vb._state("0x" + "1" * 40) == {"assetPositions": []}
    assert spy_rl["acquire"] == [(2, "research", "mainnet")]


def test_e08_crypto_book_post_meters_research_and_items(monkeypatch, spy_rl):
    from apex.live import crypto_book as cb

    bars = [{"t": i, "c": "100", "v": "1"} for i in range(120)]
    monkeypatch.setattr(cb, "_get", lambda url, data=None: json.dumps(bars).encode())
    body = {"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1h", "startTime": 0, "endTime": 100}}
    out = cb._post(body)
    assert len(out) == 120
    assert spy_rl["acquire"] == [(20, "research", "mainnet")]
    assert spy_rl["charge"] == [(2, "mainnet")]


def test_e08_hl_outcomes_post_meters_research(monkeypatch, spy_rl):
    from apex import hl_outcomes as ho

    monkeypatch.setattr(ho, "_read", lambda body: {"ok": True})
    assert ho.post({"type": "l2Book", "coin": "BTC"}) == {"ok": True}
    assert spy_rl["acquire"] == [(2, "research", "mainnet")]


def test_e08_fast_watch_builder_rates_meters_as_trade(spy_rl):
    from apex.live import fast_watch as fw

    fake_post = lambda url, json=None, timeout=15: _Resp([{"universe": [{"name": "xyz:NVDA"}]}, [{"funding": "0.0001"}]])
    rates = fw.builder_rates(post=fake_post)
    assert rates == {"xyz:NVDA": 0.0001}
    assert spy_rl["acquire"] == [(20, "trade", "mainnet")]
