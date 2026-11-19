"""The estate shadow: rules from the owner's other projects, run forward on their venue, scored only on closed trades after their start."""
import json
import urllib.error

import numpy as np
import pandas as pd
import pytest

from apex.fund import estate_shadow as es


def candles(start, n, drift=0.0, seed=1):
    rng = np.random.default_rng(seed)
    px = 3000 * np.exp(np.cumsum(rng.normal(drift, 0.001, n)))
    t = pd.date_range(start, periods=n, freq="5min")
    return [{"t": int(x.timestamp() * 1000), "o": p, "h": p * 1.0006, "l": p * 0.9994, "c": p, "v": 1.0} for x, p in zip(t, px)]


def test_bars_are_topped_up_closed_only_and_deduplicated(tmp_path):
    now = pd.Timestamp("2026-11-08 12:00")
    rows = candles(now - pd.Timedelta(days=17), 17 * 288)
    asked = []

    def post(body):
        asked.append(body)
        s = body["req"]["startTime"]
        return [r for r in rows if r["t"] >= s]
    p = tmp_path / "b.parquet"
    d = es.refresh(now, p, post)
    assert d.index.max() + es.FIVE <= now and not d.index.duplicated().any()
    d2 = es.refresh(now, p, post)
    assert len(d2) == len(d) and asked[1]["req"]["startTime"] == int(d.index[-1].timestamp() * 1000)


def test_only_closed_trades_after_the_start_count_and_the_verdict_waits(tmp_path):
    now = pd.Timestamp("2026-11-20")
    b = pd.DataFrame(candles("2026-10-20", 31 * 288, drift=0.00005)).assign(t=lambda x: pd.to_datetime(x.t, unit="ms")).set_index("t")
    b = b.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    r = es.score("superatr_stop_1h", b, now)
    tr = es.RULES["superatr_stop_1h"]["run"](b)
    assert r["closed"] == int(((tr.time >= es.RULES["superatr_stop_1h"]["start"]) & ~tr.open).sum())
    assert r["verdict"] == "COLLECTING" and r["weeks"] < 26


def test_a_rule_fault_is_recorded_and_the_summary_is_written(tmp_path, monkeypatch):
    now = pd.Timestamp("2026-11-08 12:00")
    rows = candles(now - pd.Timedelta(days=5), 5 * 288)
    monkeypatch.setitem(es.RULES, "broken", {**es.RULES["superatr_stop_1h"], "run": lambda b, rate=None: (_ for _ in ()).throw(ValueError("bad"))})
    out = es.run(tmp_path / "s", now, post=lambda body: rows, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    assert "error" in out["rules"]["broken"] and "closed" in out["rules"]["superatr_stop_1h"]
    assert json.loads((tmp_path / "s" / "summary.json").read_text(encoding="utf-8"))["rules"]["broken"]["error"].startswith("ValueError")
    assert not es.due(tmp_path / "s", now + pd.Timedelta(minutes=30)) and es.due(tmp_path / "s", now + pd.Timedelta(hours=1))


def test_both_ticks_run_the_estate_shadow():
    from pathlib import Path
    assert '"estate": estate' in Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert 'isolated("estate", estate)' in Path("scripts/fund_tick.py").read_text(encoding="utf-8")



def test_the_breadth_basket_scores_every_coin_and_names_one_that_fails(tmp_path):
    now = pd.Timestamp("2026-11-20")
    hourly = [{**r, "t": r["t"]} for r in candles("2026-05-01", 200 * 24, seed=3)]
    for r, t in zip(hourly, pd.date_range("2026-05-01", periods=len(hourly), freq="1h")):
        r["t"] = int(t.timestamp() * 1000)

    def post(body):
        if body["req"]["coin"] == "SUI":                     # the venue answers with an error for this coin; no answer at all stops the reads
            raise urllib.error.HTTPError("https://api.hyperliquid.xyz/info", 500, "Internal Server Error", {}, None)
        if body["req"]["interval"] == "1h":
            return [r for r in hourly if r["t"] >= body["req"]["startTime"]]
        return candles(now - pd.Timedelta(days=3), 3 * 288)
    out = es.run(tmp_path / "s", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    b = out["rules"]["superatr_breadth"]
    assert b["coins"] == len(es.BREADTH) - 1 and b["missing"] == ["SUI: HTTPError"] and b["verdict"] == "COLLECTING"



def test_a_rule_is_scored_only_on_the_market_it_was_designed_for():
    b = pd.DataFrame(candles("2026-10-20", 3 * 288)).assign(t=lambda x: pd.to_datetime(x.t, unit="ms")).set_index("t")
    b = b.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    with pytest.raises(ValueError, match="designed for gold"):
        es.score("superatr_stop_1h", b, pd.Timestamp("2026-11-08"), market="crypto")
    assert es.score("superatr_stop_1h", b, pd.Timestamp("2026-11-08"), market="gold")["verdict"] == "COLLECTING"


def test_the_lab_books_score_each_rule_and_a_blend():
    now = pd.Timestamp("2026-11-20")
    rows = candles("2026-05-01", 200 * 24, seed=4)
    for r, t in zip(rows, pd.date_range("2026-05-01", periods=len(rows), freq="1h")):
        r["t"] = int(t.timestamp() * 1000)
    b = pd.DataFrame(rows).assign(t=lambda x: pd.to_datetime(x.t, unit="ms")).set_index("t").rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    out = es.score_lab({"BTC": b, "ETH": b * 1.0}, now)
    assert set(out) == {f"lab_{k}" for k in es.LAB} | {"lab_blend"}
    assert all(v["verdict"] == "COLLECTING" for v in out.values())


def hourly(n, seed=0, start="2026-06-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="1h")
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def test_a_stored_day_is_never_rewritten_and_the_verdict_reads_the_stored_rows(tmp_path):
    h = hourly(24 * 150, seed=7)
    start = pd.Timestamp("2026-10-01")
    now1 = pd.Timestamp("2026-10-15 01:00")
    r1 = es.score_bayes_band({"BTC": h[h.index + es.HOUR <= now1]}, now1, start=start, funding_root=tmp_path / "f", store=tmp_path / "d")
    stored = pd.read_parquet(tmp_path / "d" / "bayes_band_daily.parquet")["net"]
    assert r1["stored_through"] == str(stored.index[-1].date()) and stored.index[-1] < now1.floor("D")
    revised = h.copy()
    revised.loc[revised.index < "2026-10-10", ["open", "high", "low", "close"]] *= np.linspace(1.0, 1.3, int((revised.index < "2026-10-10").sum()))[:, None]
    now2 = pd.Timestamp("2026-10-20 01:00")
    r2 = es.score_bayes_band({"BTC": revised[revised.index + es.HOUR <= now2]}, now2, start=start, funding_root=tmp_path / "f", store=tmp_path / "d")
    again = pd.read_parquet(tmp_path / "d" / "bayes_band_daily.parquet")["net"]
    pd.testing.assert_series_equal(again.loc[stored.index], stored)            # the revised bars could not reach a stored day
    assert again.index[-1] > stored.index[-1] and r2["total_net"] == round(float(again.sum()), 5)
    held = es.score_bayes_band({"BTC": revised}, now2 + pd.Timedelta(days=3), start=start, funding_root=tmp_path / "f", store=tmp_path / "d", hold="coins not read")
    assert held["held_back"] == "coins not read" and len(pd.read_parquet(tmp_path / "d" / "bayes_band_daily.parquet")) == len(again)


def test_a_day_is_final_only_when_every_live_coin_has_closed_it_and_no_trade_from_it_is_open():
    now = pd.Timestamp("2026-11-20 05:00")
    assert es.final_from(now, [pd.Timestamp("2026-11-20 04:00")]) == pd.Timestamp("2026-11-20")
    assert es.final_from(now, [pd.Timestamp("2026-11-20 04:00"), pd.Timestamp("2026-11-19 23:00")]) == pd.Timestamp("2026-11-19")
    assert es.final_from(now, [pd.Timestamp("2026-11-20 04:00"), pd.Timestamp("2026-06-15")]) == pd.Timestamp("2026-11-20")   # a delisted coin
    assert es.final_from(now, [pd.Timestamp("2026-11-20 04:00")], [pd.Timestamp("2026-11-17 08:00")]) == pd.Timestamp("2026-11-17")


def test_run_stores_each_rule_and_holds_back_when_a_coin_was_not_read(tmp_path):
    now = pd.Timestamp("2026-11-20")
    rows = candles("2026-05-01", 200 * 24, seed=3)
    for r, t in zip(rows, pd.date_range("2026-05-01", periods=len(rows), freq="1h")):
        r["t"] = int(t.timestamp() * 1000)

    def post(body):
        if body.get("type") == "fundingHistory":
            return []
        if body["req"]["interval"] == "1h":
            return [r for r in rows if r["t"] >= body["req"]["startTime"]]
        return candles(now - pd.Timedelta(days=3), 3 * 288)
    out = es.run(tmp_path / "s", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    for name in ("superatr_breadth", "bayes_band", "chassis_robot_breakout", "lab_blend", "lab_scalper_dd", "superatr_stop_1h"):
        assert "error" not in out["rules"][name], out["rules"][name]
        assert (tmp_path / "estate" / f"{name}_daily.parquet").exists()
    assert set(out["rules"]) <= set(es.MARKET_OF_RULE)                          # every scored rule has a recorded market

    def post2(body):
        if body.get("req", {}).get("coin") == "SUI":
            raise ConnectionError("down")
        return post(body)
    out2 = es.run(tmp_path / "s", now + pd.Timedelta(days=2), post=post2, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    assert out2["rules"]["bayes_band"]["held_back"].startswith("coins not read") and "held_back" in out2["rules"]["superatr_breadth"]


def test_each_rule_gets_only_coins_of_its_market():
    assert es.MARKET_OF_RULE["chassis_refined_gold"] == "crypto" and es.MARKET_OF_RULE["lab_blend"] == "crypto"
    assert all(es.MARKET_OF_RULE[f"lab_{f}"] == "crypto" for f in es.LAB)
    es.market_check("bayes_band", es.LAB_COINS)
    es.market_check("superatr_stop_1h", ["PAXG"])
    with pytest.raises(ValueError, match="crypto rule"):
        es.market_check("lab_blend", ["BTC", "PAXG"])
    with pytest.raises(ValueError, match="gold rule"):
        es.market_check("superatr_stop_1h", ["BTC"])
    with pytest.raises(ValueError, match="no market"):
        es.market_check("unknown_rule", ["BTC"])
    with pytest.raises(ValueError, match="bayes_band is a crypto rule"):
        es.bayes_band_extras(pd.Timestamp("2026-11-09"), coins=("BTC", "PAXG"))
