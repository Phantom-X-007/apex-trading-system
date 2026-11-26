"""The legacy ccxt broker opens positions only in sandbox mode (fenced 2026-11-26); risk reductions always go through."""
from __future__ import annotations

import sys
import types

import pytest


def _fake_ccxt():
    m = types.ModuleType("ccxt")

    class Ex:
        def __init__(self, cfg):
            self.cfg, self.sandbox, self.orders, self.cancels = cfg, False, [], []

        def set_sandbox_mode(self, on):
            self.sandbox = on

        def load_markets(self):
            return {}

        def create_order(self, symbol, typ, side, amount, *a, **kw):
            self.orders.append((symbol, typ, side, amount, kw.get("params") or (a[1] if len(a) > 1 else None)))
            return {"id": str(len(self.orders)), "average": 100.0}

        def cancel_order(self, oid, symbol):
            self.cancels.append(oid)

        def fetch_positions(self, symbols=None):
            return [{"symbol": "BTC/USDT:USDT", "contracts": 0.1, "side": "long", "entryPrice": 100.0}]

        def fetch_ticker(self, symbol):
            return {"bid": 99.9, "ask": 100.0}

    m.binanceusdm = Ex
    return m


@pytest.fixture
def make(monkeypatch):
    def _make(sandbox, override=None):
        monkeypatch.setitem(sys.modules, "ccxt", _fake_ccxt())
        if override is None:
            monkeypatch.delenv("APEX_CCXT_ALLOW_LIVE", raising=False)
        else:
            monkeypatch.setenv("APEX_CCXT_ALLOW_LIVE", override)
        from apex.execution.brokers import CCXTBroker
        return CCXTBroker("binanceusdm", "", "", sandbox=sandbox)
    return _make


def test_live_exchange_cannot_open(make):
    b = make(sandbox=False)
    r = b.market_order("BTC/USDT:USDT", 1, 0.1, 0)
    assert not r.ok and "sandbox-only" in r.error and b.ex.orders == []


def test_sandbox_opens(make):
    b = make(sandbox=True)
    assert b.market_order("BTC/USDT:USDT", 1, 0.1, 0).ok and len(b.ex.orders) == 1


def test_only_an_exact_owner_override_unlocks_live(make):
    b = make(sandbox=False, override="yes")
    assert not b.market_order("BTC/USDT:USDT", 1, 0.1, 0).ok and b.ex.orders == []
    b = make(sandbox=False, override="1")
    assert b.market_order("BTC/USDT:USDT", 1, 0.1, 0).ok


def test_open_block_reason_is_none_only_when_allowed(make):
    assert make(sandbox=True).open_block_reason() is None
    assert make(sandbox=False).open_block_reason()
