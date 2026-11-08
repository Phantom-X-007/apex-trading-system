"""Cluster 246 `bn_listing_long`: parsing, timing and P&L, all offline and with no lookahead."""
import io
import urllib.error
import zipfile

import numpy as np
import pandas as pd
import pytest

import apex.listing_long as ll
from apex.data.notices import listing_coins, listing_events, listing_kind


# ---------- catalog parsing ----------

@pytest.mark.parametrize("title,kind,coins", [
    ("Binance Will List Predict (PREDICT) with Seed Tag Applied", "spot", ["PREDICT"]),
    ("Binance Will List Radiant Capital (RDNT) in the Innovation Zone", "spot", ["RDNT"]),
    ("Introducing Plasma (XPL) on Binance HODLer Airdrops! Earn XPL With Retroactive BNB Simple Earn Subscriptions", "spot", ["XPL"]),
    ("Introducing Radiant Capital (RDNT) on Binance Launchpool! Farm RDNT by Staking BNB and TUSD", "spot", ["RDNT"]),
    ("Binance Announced the Second Batch of Vote to List Results and Will List Ondo (ONDO), Big Time (BIGTIME)", "spot", ["ONDO", "BIGTIME"]),
    ("Binance Futures Will Launch USDⓈ-M JOE Perpetual Contract with Up to 20X Leverage", "perp", ["JOE"]),
    ("Binance Futures Will Launch USDT-Margined AMB, LEVER and TLM Perpetual Contracts with Up to 20X Leverage", "perp", ["AMB", "LEVER", "TLM"]),
    ("Binance Futures Will Launch USDⓈ-Margined NEIROUSDT and 1MBABYDOGEUSDT Perpetual Contracts With up to 75x Leverage", "perp", ["NEIRO", "BABYDOGE"]),
    ("Binance Futures Will Launch USDⓈ-M 1000SATS Perpetual Contract With Up to 50x Leverage", "perp", ["SATS"]),
    ("Binance Futures Will Launch GIGADEVUSDT USDⓈ-Margined Perpetual Contract (2026-08-03)", "perp", ["GIGADEV"]),
    ("Binance Futures Will Launch USDⓈ-Margined DATAIPUSDT and DATAIPUSDC Perpetual Contracts (2026-07-03)", "perp", ["DATAIP"]),
])
def test_listing_titles(title, kind, coins):
    assert listing_kind(title) == kind
    assert listing_coins(title, kind) == coins


@pytest.mark.parametrize("title", [
    "Binance Will Add Hyperliquid (HYPE) on Earn, Buy Crypto, Convert, VIP Loan & Margin",
    "Binance Futures Will Launch Multiple TradFi USDⓈ-Margined Perpetual Contracts (2026-10-29)",
    "Binance Futures Will Launch USDⓈ-Margined PREDICTUSDT Perpetual Contract Pre-Market Trading (2026-10-25)",
    "Binance Futures Will List USDⓈ-M & COIN-M Quarterly 0326 Delivery Contracts",
    "Binance Exchange Adds GoPro (GPROB) and Reddit (RDDTB) bStocks Trading Pairs on Binance Spot/Convert - 2026-09-16",
    "Binance Margin Will Add New Pairs - 2026-09-23",
])
def test_not_listings(title):
    assert listing_kind(title) is None


def test_multi_contract_reads_body():
    title = "Binance Futures Will Launch Multiple USDⓈ-Margined Perpetual Contracts (2026-09-18)"
    assert listing_kind(title) == "perp_multi"
    body = '{"node":"root","child":[{"node":"text","text":"Binance Futures will launch FOOUSDT and BARUSDT perpetual contracts"}]}'
    e = listing_events([{"title": title, "release_ms": 1789714803437, "code": "x"}], body=lambda code: body)
    assert sorted(e["coin"]) == ["BAR", "FOO"] and set(e["arm"]) == {"perp"}


# ---------- timing ----------

@pytest.mark.parametrize("released,entry", [
    ("2024-03-01 10:00:00", "2024-03-01 11:00"),
    ("2024-03-01 10:00:00.400", "2024-03-01 11:00"),
    ("2024-03-01 10:59:59.999", "2024-03-01 11:00"),
    ("2024-03-01 23:30:00", "2024-03-02 00:00"),
])
def test_entry_is_first_full_hour_after(released, entry):
    t = ll.entry_hour(pd.Timestamp(released))
    assert t == pd.Timestamp(entry) and t > pd.Timestamp(released)


def _daily_pair(n=200, beta=2.0, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    rb = rng.normal(0, 0.03, n)
    rc = beta * rb + rng.normal(0, 0.005, n)
    return pd.Series(100 * np.exp(np.cumsum(rc)), idx), pd.Series(30000 * np.exp(np.cumsum(rb)), idx)


def test_beta_recovers_slope_and_reads_only_the_past():
    coin, btc = _daily_pair()
    day = coin.index[120]
    b = ll.beta_at(coin, btc, day)
    assert abs(b - 2.0) < 0.1
    coin2, btc2 = coin.copy(), btc.copy()
    coin2[coin2.index >= day] *= 5.0
    btc2[btc2.index >= day] *= 0.2
    assert ll.beta_at(coin2, btc2, day) == b


def test_beta_short_history_defaults_to_one():
    coin, btc = _daily_pair(n=20)
    assert ll.beta_at(coin, btc, coin.index[-1]) == 1.0


# ---------- one event ----------

def _hours(start="2024-05-01 20:00", n=60):
    return pd.date_range(start, periods=n, freq="h")


def test_event_pnl_cost_and_day_split():
    h = _hours()
    coin = pd.Series(np.linspace(100, 130, len(h)), h)
    btc = pd.Series(50000.0, h)
    entry = h[2]                                   # 22:00, so 2 hours on the first day and 22 on the next
    out = ll.event_daily(coin, btc, entry, beta=1.0)
    gross = coin[entry + pd.Timedelta(hours=24)] / coin[entry] - 1
    assert out.sum() == pytest.approx(gross - ll.COST_RT * 2)
    assert list(out.index) == [pd.Timestamp("2024-05-01"), pd.Timestamp("2024-05-02")]
    step = (coin.iloc[1] - coin.iloc[0]) / coin[entry]
    assert out.iloc[0] == pytest.approx(2 * step - ll.COST_RT, rel=1e-9)


def test_event_pnl_hedge_cancels_btc_moves():
    h = _hours()
    btc = pd.Series(np.linspace(50000, 60000, len(h)), h)
    coin = btc / 500.0
    out = ll.event_daily(coin, btc, h[0], beta=1.0, cost_rt=0.0)
    assert abs(out.sum()) < 1e-12


def test_event_pnl_ignores_bars_after_exit_and_needs_both_ends():
    h = _hours()
    coin = pd.Series(np.linspace(100, 110, len(h)), h)
    btc = pd.Series(50000.0, h)
    a = ll.event_daily(coin, btc, h[0], beta=0.5)
    coin2 = coin.copy()
    coin2[coin2.index > h[24]] = 1e6
    pd.testing.assert_series_equal(a, ll.event_daily(coin2, btc, h[0], beta=0.5))
    assert ll.event_daily(coin.drop(h[0]), btc, h[0], beta=0.5) is None
    assert ll.event_daily(coin.drop(h[24]), btc, h[0], beta=0.5) is None


def test_funding_charged_only_inside_the_hold():
    h = _hours("2024-05-01 00:00")
    flat = pd.Series(100.0, h)
    rates = pd.Series([0.01, 0.02, 0.04], pd.to_datetime(["2024-05-01 00:00", "2024-05-01 08:00", "2024-05-02 00:00"]))
    out = ll.event_daily(flat, flat, h[0], beta=0.0, cost_rt=0.0, coin_rates=rates)
    assert out.sum() == pytest.approx(-0.06)        # 00:00 is the entry, not inside (entry, exit]
    btc_rates = pd.Series([0.01], pd.to_datetime(["2024-05-01 16:00"]))
    out = ll.event_daily(flat, flat, h[0], beta=2.0, cost_rt=0.0, btc_rates=btc_rates)
    assert out.sum() == pytest.approx(0.02)


def test_daily_funding_fallback_prorated():
    h = _hours("2024-05-01 12:00")
    flat = pd.Series(100.0, h)
    daily = pd.Series([0.024, 0.048], pd.to_datetime(["2024-05-01", "2024-05-02"]))
    out = ll.event_daily(flat, flat, h[0], beta=0.0, cost_rt=0.0, coin_daily_rate=daily)
    assert out.sum() == pytest.approx(-(0.024 * 12 / 24 + 0.048 * 12 / 24))


# ---------- events and controls ----------

def _daily(perp_first, spot_first, n=120, qvol=5e6):
    idx = pd.date_range("2024-01-01", periods=n, freq="D")

    def panel(firsts):
        close = pd.DataFrame({s: pd.Series(1.0, idx).where(idx >= f) for s, f in firsts.items()})
        return close, (close * 0 + qvol)

    pc, pq = panel({"BTCUSDT": idx[0], **perp_first})
    sc, sq = panel(spot_first)
    return {"perp": {"close": pc, "qvol": pq, "funding": pc * 0}, "spot": {"close": sc, "qvol": sq}}


def _listing(arm, coin, when):
    return pd.DataFrame([{"released": pd.Timestamp(when), "arm": arm, "coin": coin, "title": "t", "code": ""}])


def test_spot_arm_needs_an_old_perp_and_no_spot():
    d = _daily({"FOOUSDT": pd.Timestamp("2024-01-01"), "NEWUSDT": pd.Timestamp("2024-03-15")}, {"OLDUSDT": pd.Timestamp("2024-01-01")})
    d["perp"]["close"]["OLDUSDT"] = 1.0
    d["perp"]["qvol"]["OLDUSDT"] = 5e6
    when = "2024-04-01 09:30"
    assert len(ll.eligible_events(_listing("spot", "FOO", when), d)) == 1
    assert len(ll.eligible_events(_listing("spot", "NEW", when), d)) == 0            # perp under 30 days old
    assert len(ll.eligible_events(_listing("spot", "OLD", when), d)) == 0            # already on spot
    e = ll.eligible_events(_listing("spot", "FOO", when), d).iloc[0]
    assert e["kind"] == "perp" and e["entry"] == pd.Timestamp("2024-04-01 10:00")


def test_perp_arm_trades_spot_and_needs_no_prior_perp():
    d = _daily({"BARUSDT": pd.Timestamp("2024-01-01")}, {"FOOUSDT": pd.Timestamp("2024-01-01"), "BARUSDT": pd.Timestamp("2024-01-01")})
    when = "2024-04-01 09:30"
    e = ll.eligible_events(_listing("perp", "FOO", when), d)
    assert len(e) == 1 and e.iloc[0]["kind"] == "spot" and e.iloc[0]["sym"] == "FOOUSDT"
    assert len(ll.eligible_events(_listing("perp", "BAR", when), d)) == 0


def test_floor_uses_only_days_before():
    d = _daily({"FOOUSDT": pd.Timestamp("2024-01-01")}, {}, qvol=1e6)
    d["perp"]["qvol"].loc["2024-04-01":, "FOOUSDT"] = 1e9                          # the announcement day and after
    assert len(ll.eligible_events(_listing("spot", "FOO", "2024-04-01 09:30"), d)) == 0


def test_random_hours_stay_before_the_notice():
    ev = pd.DataFrame({"released": [pd.Timestamp("2024-04-01 09:30:12")]})
    draws = ll.draw_random_hours(ev, draws=300, seed=1)
    ts = [d[0][1] for d in draws]
    assert max(ts) + pd.Timedelta(hours=ll.HOLD_H) < ev["released"][0]
    assert min(ts) >= ev["released"][0] - pd.Timedelta(days=30)
    assert all(t == t.floor("h") for t in ts)


def test_random_coins_exclude_event_coin_and_recent_listings():
    d = _daily({c: pd.Timestamp("2024-01-01") for c in ("FOOUSDT", "AUSDT", "BUSDT", "CUSDT")}, {})
    lst = pd.concat([_listing("spot", "FOO", "2024-04-01 09:30"), _listing("spot", "B", "2024-04-02 09:30")])
    ev = ll.eligible_events(lst.iloc[:1], d)
    draws = ll.draw_random_coins(ev, lst, d, draws=100, seed=3)
    picked = {sym for draw in draws for _, sym in draw}
    assert picked == {"AUSDT", "CUSDT"}


def test_pass_rule():
    assert ll.passes(1.0, 0.1, 0.5, 0.6, 30)
    assert not ll.passes(1.0, 0.1, 0.5, 0.6, 29)
    assert not ll.passes(0.7, 0.1, 0.5, 0.6, 40)
    assert not ll.passes(1.0, -0.1, 0.5, 0.6, 40)
    assert not ll.passes(1.0, 0.1, 1.1, 0.6, 40)
    assert not ll.passes(1.0, 0.1, 0.5, float("nan"), 40)


def test_book_fills_empty_days_and_sharpe():
    s = ll.book([pd.Series([0.01], [pd.Timestamp("2024-01-02")])], pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-05"))
    assert len(s) == 5 and s.sum() == pytest.approx(0.01)
    assert np.isnan(ll.sharpe(pd.Series([0.0, 0.0])))


# ---------- archive ----------

def _zip(text: str) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.csv", text)
    return b.getvalue()


def test_parse_zip_bare_header_and_microseconds():
    bare = "1704067200000,1.0,2,0.5,1.5,10,1704070799999,15,3,5,7,0\n"
    hdr = "open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_volume,taker_buy_quote_volume,ignore\n1735689600000000,2.0,3,1,2.5,1,1,1,1,1,1,0\n"
    a, b = ll.parse_zip(_zip(bare)), ll.parse_zip(_zip(hdr))
    assert a.index[0] == pd.Timestamp("2024-01-01") and a["open"].iloc[0] == 1.0 and a["close"].iloc[0] == 1.5
    assert b.index[0] == pd.Timestamp("2025-01-01") and b["open"].iloc[0] == 2.0


def test_fetch_month_caches_404_as_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(ll, "H1", tmp_path)
    calls = []

    def get(url):
        calls.append(url)
        raise urllib.error.HTTPError(url, 404, "nf", {}, None)

    assert ll.fetch_month("perp", "FOOUSDT", "2024-01", get) == "none"
    assert ll.fetch_month("perp", "FOOUSDT", "2024-01", get) == "kept" and len(calls) == 1
    assert ll.Bars(tmp_path).opens("perp", "FOOUSDT").empty


def test_fetch_month_raises_other_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(ll, "H1", tmp_path)

    def get(url):
        raise urllib.error.HTTPError(url, 451, "blocked", {}, None)

    with pytest.raises(urllib.error.HTTPError):
        ll.fetch_month("perp", "FOOUSDT", "2024-01", get)
