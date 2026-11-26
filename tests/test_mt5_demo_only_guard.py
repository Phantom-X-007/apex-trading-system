"""MT5Broker opens positions only on a demo account (owner rule 2026-11-26); risk reductions are never blocked."""
from __future__ import annotations

import sys
import types

import pytest


class _Res:
    def __init__(self, retcode, price=100.0, volume=0.1, order=7):
        self.retcode, self.price, self.volume, self.order, self.comment = retcode, price, volume, order, ""


def _fake_mt5(trade_mode, account_ok=True):
    m = types.ModuleType("MetaTrader5")
    m.ACCOUNT_TRADE_MODE_DEMO, m.ACCOUNT_TRADE_MODE_CONTEST, m.ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
    m.TRADE_RETCODE_DONE = 10009
    m.TRADE_ACTION_DEAL, m.TRADE_ACTION_SLTP = 1, 6
    m.ORDER_TYPE_BUY, m.ORDER_TYPE_SELL = 0, 1
    m.POSITION_TYPE_BUY = 0
    m.ORDER_FILLING_IOC, m.ORDER_FILLING_FOK, m.ORDER_FILLING_RETURN, m.ORDER_TIME_GTC = 1, 0, 2, 0
    m.sent = []
    m.initialize = lambda **kw: True
    m.last_error = lambda: (0, "ok")
    m.account_info = (lambda: types.SimpleNamespace(trade_mode=trade_mode, equity=1000.0)) if account_ok else (lambda: None)
    m.symbol_select = lambda s, on: True
    m.symbol_info = lambda s: types.SimpleNamespace(trade_contract_size=100, volume_min=0.01, volume_step=0.01, volume_max=100,
                                                    trade_tick_size=0.01, spread=10, point=0.01, swap_long=0, swap_short=0,
                                                    filling_mode=2)
    m.symbol_info_tick = lambda s: types.SimpleNamespace(bid=99.9, ask=100.0, time=0)
    m.positions_get = lambda symbol=None: [types.SimpleNamespace(ticket=7, type=0, volume=0.1, price_open=100.0, sl=0.0, magic=2340919)]

    def order_send(req):
        m.sent.append(dict(req))
        return _Res(m.TRADE_RETCODE_DONE)

    m.order_send = order_send
    return m


@pytest.fixture
def broker_with(monkeypatch):
    def make(trade_mode, account_ok=True, override=None):
        fake = _fake_mt5(trade_mode, account_ok)
        monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
        if override is None:
            monkeypatch.delenv("APEX_MT5_ALLOW_LIVE", raising=False)
        else:
            monkeypatch.setenv("APEX_MT5_ALLOW_LIVE", override)
        from apex.execution.brokers import MT5Broker
        return MT5Broker(), fake
    return make


def test_real_account_cannot_open(broker_with):
    b, fake = broker_with(trade_mode=2)
    r = b.market_order("XAUUSD", 1, 0.1, 0)
    assert not r.ok and "not a demo" in r.error and fake.sent == []


def test_contest_account_cannot_open(broker_with):
    b, fake = broker_with(trade_mode=1)
    assert not b.market_order("XAUUSD", -1, 0.1, 0).ok and fake.sent == []


def test_unreadable_account_fails_closed(broker_with):
    b, fake = broker_with(trade_mode=0, account_ok=False)
    r = b.market_order("XAUUSD", 1, 0.1, 0)
    assert not r.ok and "fail closed" in r.error and fake.sent == []


def test_demo_account_opens(broker_with):
    b, fake = broker_with(trade_mode=0)
    r = b.market_order("XAUUSD", 1, 0.1, 0)
    assert r.ok and len(fake.sent) == 1


def test_only_an_exact_owner_override_unlocks_live(broker_with):
    b, fake = broker_with(trade_mode=2, override="true")
    assert not b.market_order("XAUUSD", 1, 0.1, 0).ok and fake.sent == []
    b, fake = broker_with(trade_mode=2, override="1")
    assert b.market_order("XAUUSD", 1, 0.1, 0).ok and len(fake.sent) == 1


def test_a_relogin_to_a_real_account_is_caught_on_the_next_order(broker_with):
    b, fake = broker_with(trade_mode=0)
    assert b.market_order("XAUUSD", 1, 0.1, 0).ok
    fake.account_info = lambda: types.SimpleNamespace(trade_mode=2, equity=1000.0)
    assert not b.market_order("XAUUSD", 1, 0.1, 0).ok and len(fake.sent) == 1


def test_risk_reductions_are_never_blocked_on_a_real_account(broker_with):
    b, fake = broker_with(trade_mode=2)
    assert b.close("XAUUSD", 7, 0.1).ok
    assert b.modify_sl("XAUUSD", 7, 99.0) is True
    assert len(fake.sent) == 2
