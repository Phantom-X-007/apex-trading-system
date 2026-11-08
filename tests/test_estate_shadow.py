"""The estate shadow: rules from the owner's other projects, run forward on their venue, scored only on closed trades after their start."""
import json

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
    monkeypatch.setitem(es.RULES, "broken", {**es.RULES["superatr_stop_1h"], "run": lambda b: (_ for _ in ()).throw(ValueError("bad"))})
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
        if body["req"]["coin"] == "SUI":
            raise ConnectionError("down")
        if body["req"]["interval"] == "1h":
            return [r for r in hourly if r["t"] >= body["req"]["startTime"]]
        return candles(now - pd.Timedelta(days=3), 3 * 288)
    out = es.run(tmp_path / "s", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    b = out["rules"]["superatr_breadth"]
    assert b["coins"] == len(es.BREADTH) - 1 and b["missing"] == ["SUI: ConnectionError"] and b["verdict"] == "COLLECTING"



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
