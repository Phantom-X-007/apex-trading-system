from datetime import datetime, timezone

import pytest

from apex import venue_calendar as vc

U = lambda *a: datetime(*a, tzinfo=timezone.utc)     # noqa: E731


def test_nyse_core_session_in_winter_and_summer_time_holidays_and_early_closes():
    assert vc.us_equity_open(U(2026, 11, 20, 14, 30)) and not vc.us_equity_open(U(2026, 11, 20, 14, 29))    # 09:30 New York in winter
    assert vc.us_equity_open(U(2026, 7, 15, 13, 30)) and not vc.us_equity_open(U(2026, 7, 15, 20, 0))       # 09:30-16:00 in summer
    assert not vc.us_equity_open(U(2026, 11, 26, 16, 0))                                                     # Thanksgiving
    assert vc.us_equity_open(U(2026, 11, 27, 17, 59)) and not vc.us_equity_open(U(2026, 11, 27, 18, 0))     # early close 13:00
    assert not vc.us_equity_open(U(2026, 11, 21, 16, 0))                                                     # Saturday
    with pytest.raises(ValueError):
        vc.us_equity_open(U(2029, 1, 3, 16, 0))


def test_fx_week_and_builder_stock_oracles():
    assert not vc.fx_open(U(2026, 11, 21, 12)) and not vc.fx_open(U(2026, 11, 22, 21)) and vc.fx_open(U(2026, 11, 22, 22, 1))
    assert vc.fx_open(U(2026, 11, 20, 21, 59)) and not vc.fx_open(U(2026, 11, 20, 22, 0))
    s = vc.status("hyperliquid", "xyz:NVDA", U(2026, 11, 21, 16))
    assert s["open"] and not s["price_live"]
    assert vc.status("hyperliquid", "xyz:GOLD", U(2026, 11, 21, 16))["price_live"]
    assert vc.status("binance", "BTCUSDT", U(2026, 11, 21, 16))["price_live"]
    with pytest.raises(KeyError):
        vc.status("ftx")
    src = open(vc.__file__, encoding="utf-8").read()
    assert "import requests" not in src and "ccxt" not in src
