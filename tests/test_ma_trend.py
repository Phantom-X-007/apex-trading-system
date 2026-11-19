"""ma50_trend (cluster 264, HL_EDGE section 93): signal timing, costs and funding, stored days, verdict, start and market. Offline only."""
import numpy as np
import pandas as pd
import pytest

from apex.fund import estate_shadow as es
from apex.fund import ma_trend as mt


def hourly_from_daily(daily_close, start, seed=0, wiggle=0.0):
    """1-hour bars whose 23:00 close is each day's close; the other hours walk towards it."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=24 * len(daily_close), freq="1h")
    prev = np.r_[daily_close[0], daily_close[:-1]]
    frac = np.tile((np.arange(24) + 1) / 24.0, len(daily_close))
    c = np.repeat(prev, 24) * (np.repeat(np.asarray(daily_close) / prev, 24) ** frac)
    if wiggle:
        c = c * (1 + rng.normal(0, wiggle, len(c)) * (frac < 1))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c, "volume": 1.0}, index=idx)


def walk(n, seed=0, vol=0.02, drift=0.0):
    rng = np.random.default_rng(seed)
    return 100 * np.exp(np.cumsum(rng.normal(drift, vol, n)))


def regimes(n, seed=0):
    """Long rises and falls of random length, little noise: the kind of series a moving-average rule is built for."""
    rng = np.random.default_rng(seed)
    r, sign = [], 1.0
    while len(r) < n:
        k = int(rng.integers(40, 90))
        r += list(rng.normal(sign * 0.012, 0.004, k))
        sign = -sign
    return 100 * np.exp(np.cumsum(r[:n]))


def test_the_signal_uses_only_closes_up_to_the_day():
    h = hourly_from_daily(walk(150, seed=1), "2026-06-01", wiggle=0.002)
    closes = mt.daily_closes(h)
    assert closes.index[-1] == pd.Timestamp("2026-06-01") + pd.Timedelta(days=149)
    assert closes.iloc[3] == h["close"].iloc[24 * 4 - 1]                       # the 23:00 bar's close
    t = closes.index[100]
    later = h.copy()
    later.loc[(later.index >= t + pd.Timedelta(days=1)), ["open", "high", "low", "close"]] *= 1.5   # day t+1 and after jump
    c2 = mt.daily_closes(later)
    s1, s2 = mt.signal(closes), mt.signal(c2)
    pd.testing.assert_series_equal(s1.loc[:t], s2.loc[:t])
    b1 = mt.coin_daily(closes, s1, pd.Series(dtype=float), closes.index[0])
    b2 = mt.coin_daily(c2, s2, pd.Series(dtype=float), closes.index[0])
    nxt = t + pd.Timedelta(days=1)
    assert b1.loc[nxt, "pos"] == b2.loc[nxt, "pos"] == s1.loc[t]              # held on t+1 is decided at t's close
    pd.testing.assert_series_equal(b1.loc[:t, "net"], b2.loc[:t, "net"])
    assert s1.iloc[: mt.MA_DAYS - 1].isna().all() and s1.iloc[mt.MA_DAYS - 1:].notna().all()
    # an incomplete last day is not a close
    assert mt.daily_closes(h.iloc[:-1]).index[-1] == closes.index[-2]


def test_nine_bp_a_switch_and_funding_only_while_long():
    days = pd.date_range("2026-11-19", periods=6, freq="D")
    closes = pd.Series([100.0, 100.0, 110.0, 110.0, 99.0, 99.0], index=days)
    sig = pd.Series([1.0, 1.0, 0.0, 0.0, 1.0, 0.0], index=days)
    hours = pd.date_range(days[0], days[-1] + pd.Timedelta(days=1), freq="1h")
    rate = pd.Series(0.0001, index=hours)
    fund = mt.day_funding(rate, days)
    assert fund.loc[days[1]] == pytest.approx(24 * 0.0001)                     # (D, D+1]: 24 settlements
    b = mt.coin_daily(closes, sig, fund, days[0])
    assert list(b["pos"]) == [0.0, 1.0, 1.0, 0.0, 0.0, 1.0]
    assert list(b["turn"]) == [0.0, 1.0, 0.0, 1.0, 0.0, 1.0]
    assert b["net"].iloc[0] == 0.0
    assert b["net"].iloc[1] == pytest.approx(0.0 - 24e-4 - 4.5e-4)               # entered: flat day, a day's funding, one switch
    assert b["net"].iloc[2] == pytest.approx(0.10 - 24e-4)                     # long through +10 %
    assert b["net"].iloc[3] == pytest.approx(-4.5e-4)                            # out: the switch, no return, no funding
    assert b["net"].iloc[4] == 0.0                                             # cash through -10 %: nothing
    # positive funding is paid by a long; negative funding is earned
    b2 = mt.coin_daily(closes, sig, mt.day_funding(-rate, days), days[0])
    assert b2["net"].iloc[2] == pytest.approx(0.10 + 24e-4)


def test_basket_is_a_fixed_twentieth_a_coin_and_nothing_before_start(tmp_path):
    h = hourly_from_daily(walk(220, seed=2), "2026-05-01")
    early = pd.Timestamp("2026-11-18 12:00")
    r0 = mt.score({"BTC": h[h.index + es.HOUR <= early]}, early, funding_root=tmp_path / "f", funding_own=tmp_path / "o", store=tmp_path / "d")
    assert r0["verdict"] == "COLLECTING" and "total_net" not in r0 and not (tmp_path / "d" / "ma50_trend_daily.parquet").exists()
    now = pd.Timestamp("2026-11-25 01:00")
    r = mt.score({"BTC": h[h.index + es.HOUR <= now]}, now, funding_root=tmp_path / "f", funding_own=tmp_path / "o", store=tmp_path / "d")
    stored = pd.read_parquet(tmp_path / "d" / "ma50_trend_daily.parquet")["net"]
    assert stored.index[0] == mt.START and stored.index[-1] == pd.Timestamp("2026-11-24")
    one = mt.coin_daily(mt.daily_closes(h), mt.signal(mt.daily_closes(h)), pd.Series(dtype=float), mt.START)["net"]
    pd.testing.assert_series_equal(stored, (one.loc[stored.index] / len(es.LAB_COINS)).rename("net"), check_freq=False)
    assert r["verdict"] == "COLLECTING" and r["start"] == "2026-11-19" and r["controls"] == mt.DRAWS
    for k in ("cluster", "weeks", "total_net", "sharpe", "closed", "open", "coins", "design", "hold_sharpe", "control_p95", "stored_days"):
        assert k in r
    assert r["cluster"] == 264
    assert (tmp_path / "d" / "ma50_trend_hold_daily.parquet").exists()


def test_a_stored_day_is_never_rewritten(tmp_path):
    h = hourly_from_daily(walk(240, seed=3), "2026-05-01", wiggle=0.001)
    kw = dict(funding_root=tmp_path / "f", funding_own=tmp_path / "o", store=tmp_path / "d")
    now1 = pd.Timestamp("2026-12-01 03:00")
    mt.score({"ETH": h[h.index + es.HOUR <= now1]}, now1, **kw)
    first = pd.read_parquet(tmp_path / "d" / "ma50_trend_daily.parquet")["net"]
    hold1 = pd.read_parquet(tmp_path / "d" / "ma50_trend_hold_daily.parquet")["net"]
    assert first.index[-1] == pd.Timestamp("2026-11-30") and first.abs().sum() > 0
    revised = h.copy()
    m = revised.index < "2026-11-29"
    revised.loc[m, ["open", "high", "low", "close"]] *= np.linspace(1.0, 1.4, int(m.sum()))[:, None]
    now2 = pd.Timestamp("2026-12-06 03:00")
    r2 = mt.score({"ETH": revised[revised.index + es.HOUR <= now2]}, now2, **kw)
    again = pd.read_parquet(tmp_path / "d" / "ma50_trend_daily.parquet")["net"]
    pd.testing.assert_series_equal(again.loc[first.index], first)
    pd.testing.assert_series_equal(pd.read_parquet(tmp_path / "d" / "ma50_trend_hold_daily.parquet")["net"].loc[hold1.index], hold1)
    assert again.index[-1] == pd.Timestamp("2026-12-05") and r2["total_net"] == round(float(again.sum()), 5)
    held = mt.score({"ETH": revised}, now2 + pd.Timedelta(days=3), hold="coins not read", **kw)
    assert held["held_back"] == "coins not read" and len(pd.read_parquet(tmp_path / "d" / "ma50_trend_daily.parquet")) == len(again)


def test_a_day_waits_for_its_funding(tmp_path):
    h = hourly_from_daily(walk(220, seed=4), "2026-05-01")
    now = pd.Timestamp("2026-11-25 01:00")
    (tmp_path / "f").mkdir()
    rate = pd.Series(0.00001, index=pd.date_range("2026-05-01", "2026-11-22 12:00", freq="1h"), name="rate")
    rate.to_frame().to_parquet(tmp_path / "f" / "BTC_funding.parquet")
    r = mt.score({"BTC": h[h.index + es.HOUR <= now]}, now, funding_root=tmp_path / "f", funding_own=tmp_path / "o", store=tmp_path / "d")
    assert r["stored_through"] == "2026-11-21" and r["no_funding"] == []


def test_verdict_rule():
    assert mt.verdict(1.2, 0.8, 0.9) == "CANDIDATE"
    assert mt.verdict(0.74, 0.1, 0.2) == "FAILED"            # under the bar
    assert mt.verdict(1.2, 1.3, 0.9) == "FAILED"             # holding the same coins did better: control A
    assert mt.verdict(1.2, 1.2, 0.9) == "FAILED"             # equal is not above
    assert mt.verdict(1.2, 0.8, 1.25) == "FAILED"            # inside the shifted timings: control B


def _book(series_fn, coins, start="2026-04-01"):
    n = (mt.START + pd.Timedelta(weeks=27) - pd.Timestamp(start)).days
    return {c: hourly_from_daily(series_fn(n, seed=10 + i), start) for i, c in enumerate(coins)}


def test_verdict_on_synthetic_series(tmp_path, monkeypatch):
    now = mt.START + pd.Timedelta(weeks=26, hours=2)
    coins = es.LAB_COINS[:6]
    kw = dict(funding_root=tmp_path / "f", funding_own=tmp_path / "o", draws=40)
    good = mt.score({c: b[b.index + es.HOUR <= now] for c, b in _book(regimes, coins).items()}, now, **kw)
    assert good["weeks"] >= 26 and good["verdict"] == "CANDIDATE", good
    assert good["sharpe"] >= 0.75 and good["sharpe"] > good["hold_sharpe"] and good["sharpe"] > good["control_p95"]
    # a noisy steady rise: the rule's exits only cost it, so it does not beat holding the same coins (control A). Control B is made
    # harmless (every shifted timing in cash) so that control A alone decides: the Sharpe clears the bar and control B, and still FAILED
    up_bars = {c: b[b.index + es.HOUR <= now] for c, b in _book(lambda n, seed: walk(n, seed, vol=0.02, drift=0.003), coins).items()}
    with monkeypatch.context() as m:
        m.setattr(mt, "_shift", lambda sig, rng: sig * 0.0)
        up = mt.score(up_bars, now, **kw)
    assert up["sharpe"] >= 0.75 and up["sharpe"] > up["control_p95"] and up["sharpe"] < up["hold_sharpe"] and up["verdict"] == "FAILED", up
    # no trend at all: under the bar
    flat = mt.score({c: b[b.index + es.HOUR <= now] for c, b in _book(lambda n, seed: walk(n, seed, vol=0.03), coins).items()}, now, **kw)
    assert flat["verdict"] == mt.verdict(flat["sharpe"], flat["hold_sharpe"], flat["control_p95"])
    early = mt.score({c: b[b.index + es.HOUR <= now - pd.Timedelta(weeks=2)] for c, b in _book(regimes, coins).items()}, now - pd.Timedelta(weeks=2), **kw)
    assert early["verdict"] == "COLLECTING"


def test_market_check_accepts_its_coins_and_run_scores_it(tmp_path, monkeypatch):
    monkeypatch.setattr(es, "HL_FUNDING", tmp_path / "no_funding_feed")     # the PC's real data/live_hl must not reach the test (its funding
                                                                           # stops before these synthetic days and held every day back)
    es.market_check("ma50_trend", es.LAB_COINS)
    assert es.MARKET_OF_RULE["ma50_trend"] == "crypto"
    with pytest.raises(ValueError, match="ma50_trend is a crypto rule"):
        es.market_check("ma50_trend", ["BTC", "PAXG"])
    start = pd.Timestamp("2026-05-01")
    h = hourly_from_daily(walk(205, seed=5), start)
    rows = [{"t": int(t.timestamp() * 1000), "o": str(r.open), "h": str(r.high), "l": str(r.low), "c": str(r.close), "v": "1"} for t, r in h.iterrows()]
    now = pd.Timestamp("2026-11-21")

    def post(body):
        if body.get("type") == "fundingHistory":
            return []
        if body["req"]["interval"] == "1h":
            return [r for r in rows if r["t"] >= body["req"]["startTime"]]
        t0 = now - pd.Timedelta(days=3)
        return [{"t": int((t0 + pd.Timedelta(minutes=5 * i)).timestamp() * 1000), "o": "2000", "h": "2001", "l": "1999", "c": "2000", "v": "1"} for i in range(3 * 288)]
    out = es.run(tmp_path / "s", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    r = out["rules"]["ma50_trend"]
    assert "error" not in r, r
    assert r["coins"] == len(es.LAB_COINS) and r["stored_through"] == "2026-11-20"
    assert set(out["rules"]) <= set(es.MARKET_OF_RULE)
    stored = pd.read_parquet(tmp_path / "estate" / "ma50_trend_daily.parquet")
    assert stored.index[0] == mt.START


def test_the_first_hours_of_the_start_day_score_without_error(tmp_path):
    """2026-11-19: on START's own day every coin's book is empty (RangeIndex) and comparing it with the final day raised TypeError."""
    import pandas as pd
    from apex.fund import ma_trend as mt
    idx = pd.date_range("2026-09-01", "2026-11-19 03:00", freq="h")
    hrs = {"BTC": pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)}
    r = mt.score(hrs, pd.Timestamp("2026-11-19 04:06"), funding_root=tmp_path, funding_own=tmp_path, store=tmp_path / "daily", draws=2)
    assert r["verdict"] == "COLLECTING" and "error" not in r
