from datetime import datetime, timezone

import pytest

from apex import venue_profiles as vp

D = lambda *a: datetime(*a, tzinfo=timezone.utc)     # noqa: E731


def test_hyperliquid_charges_every_hour_and_binance_at_its_three_published_times():
    hl = vp.settlements("hyperliquid", D(2026, 11, 20, 0, 30), D(2026, 11, 21, 0, 30))
    assert len(hl) == 24 and hl[0] == D(2026, 11, 20, 1)
    bn = vp.settlements("binance", D(2026, 11, 20), D(2026, 11, 21))
    assert [t.hour for t in bn] == [0, 8, 16]


def test_a_binance_symbol_on_a_shorter_interval_uses_its_own_clock():
    four = vp.settlements("binance", D(2026, 11, 20, 1), D(2026, 11, 21), interval_h=4)
    assert [t.hour for t in four] == [4, 8, 12, 16, 20]
    assert len(vp.settlements("binance", D(2026, 11, 20), D(2026, 11, 21), interval_h=1)) == 24
    with pytest.raises(ValueError):
        vp.settlements("binance", D(2026, 11, 20), D(2026, 11, 21), interval_h=5)


def test_the_same_rate_on_two_clocks_is_not_the_same_carry():
    # 0.01 % an hour on Hyperliquid is 8x 0.01 % every 8 hours on Binance
    assert vp.annualised(0.0001, 1) == pytest.approx(0.876)
    assert vp.annualised(0.0001, 8) == pytest.approx(0.1095)
    assert vp.funding_gap(0.0001, 1, 0.0001, 8) == pytest.approx(0.876 - 0.1095)
    assert vp.funding_gap(0.0008, 8, 0.0001, 1) == pytest.approx(0.0)


def test_ic_markets_rolls_over_on_weekdays_with_three_nights_on_wednesday():
    week = vp.settlements("icmarkets", D(2026, 11, 16), D(2026, 11, 23))      # Monday to Monday
    assert [t.weekday() for t in week] == [0, 1, 2, 3, 4]
    assert sum(vp.swap_nights("icmarkets", t) for t in week) == 7
    assert vp.swap_nights("icmarkets", D(2026, 11, 18, 22)) == 3
    with pytest.raises(ValueError):
        vp.swap_nights("binance", D(2026, 11, 18))


def test_cfd_commission_in_basis_points_matches_the_published_per_lot_charge():
    assert vp.cfd_commission_bp("icmarkets", 1.10) == pytest.approx(3.5 / 110_000 * 1e4)
    with pytest.raises(ValueError):
        vp.cfd_commission_bp("hyperliquid", 1.0)


def test_every_profile_says_what_is_unverified_and_nothing_here_can_trade_off_hyperliquid():
    assert vp.unverified("binance") == ["taker_bp", "maker_bp"]
    assert vp.unverified("icmarkets") == ["triple_swap_weekday", "swap_hour_utc", "swap_local"]
    assert {n for n, p in vp.PROFILES.items() if p.order_path == vp.ORDER_LIVE} == {"hyperliquid"}
    with pytest.raises(KeyError):
        vp.profile("ftx")
    src = open(vp.__file__, encoding="utf-8").read()
    assert "import requests" not in src and "ccxt" not in src          # a table of facts: it can send nothing


def test_ic_markets_rollover_follows_new_york_summer_time():
    """Server midnight is 17:00 New York: 21:00 UTC while the US is on summer time, 22:00 UTC otherwise (2026-11-20 review)."""
    summer = vp.settlements("icmarkets", D(2026, 7, 13), D(2026, 7, 20))
    assert [(t.weekday(), t.hour) for t in summer] == [(0, 21), (1, 21), (2, 21), (3, 21), (4, 21)]
    winter = vp.settlements("icmarkets", D(2026, 11, 16), D(2026, 11, 23))
    assert {t.hour for t in winter} == {22}
    assert vp.swap_nights("icmarkets", D(2026, 7, 15, 21)) == 3
