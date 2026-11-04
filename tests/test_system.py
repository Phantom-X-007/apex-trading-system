import numpy as np
import pandas as pd
import pytest

from apex.combine_test import asof, consensus, evaluate, partial_exit_r
from apex.desk import shadow
from apex.registry import FUNDED, REGISTRY, RETIRED, SHADOW, allocation
from apex.throne_test import BAR, WINDOW


def test_only_funded_parts_get_capital():
    a = allocation()
    assert sum(a.values()) == pytest.approx(1.0)
    assert set(a) == {p.name for p in REGISTRY if p.status == FUNDED}
    assert not set(a) & {p.name for p in REGISTRY if p.status in (SHADOW, RETIRED)}


def test_registry_names_are_unique_and_have_evidence():
    names = [p.name for p in REGISTRY]
    assert len(names) == len(set(names)) and all(p.evidence and p.source for p in REGISTRY)


def _t(rows):
    t = pd.DataFrame(rows, columns=["strategy", "coin", "dir", "t_in"])
    t["t_in"] = pd.to_datetime(t["t_in"])
    return t.sort_values("t_in").reset_index(drop=True)


def test_consensus_looks_back_only_and_vetoes_conflict():
    t = _t([("a", "BTC", 1, "2025-01-01 00:00"), ("b", "BTC", 1, "2025-01-01 00:30"), ("c", "BTC", 1, "2025-01-01 03:00"),
            ("d", "BTC", -1, "2025-01-01 03:15"), ("a", "ETH", 1, "2025-01-01 00:30")])
    c = consensus(t, 1)
    got = {(r.strategy, r.coin): bool(v) for r, v in zip(t.itertuples(), c)}
    assert got[("a", "BTC")] is False and got[("b", "BTC")] is True          # the first one has seen nothing yet
    assert got[("c", "BTC")] is False and got[("d", "BTC")] is False          # alone, then opposed
    assert got[("a", "ETH")] is False                                         # other coins do not count


def test_consensus_counts_distinct_other_strategies():
    t = _t([("a", "BTC", 1, "2025-01-01 00:00"), ("a", "BTC", 1, "2025-01-01 00:15"), ("a", "BTC", 1, "2025-01-01 00:30")])
    assert not consensus(t, 1).any()


def test_asof_never_reads_a_prediction_from_the_entry_minute():
    s = pd.Series([1.0, 2.0, 3.0], index=pd.to_datetime(["2025-01-01 00:00", "2025-01-01 00:05", "2025-01-01 00:10"]))
    t = _t([("a", "BTC", 1, "2025-01-01 00:10"), ("a", "BTC", 1, "2025-01-01 00:11"), ("a", "BTC", 1, "2024-12-31 23:00")])
    v = asof(t, {"BTC": s}, pd.Timedelta(minutes=1))
    assert np.isnan(v.iloc[0]) and v.iloc[1] == 2.0 and v.iloc[2] == 3.0


def test_partial_exit_arithmetic(monkeypatch):
    idx = pd.date_range("2025-01-01", periods=30, freq="15min")
    c = np.full(30, 100.0)
    b = pd.DataFrame({"open": c, "high": c + 0.1, "low": c - 0.1, "close": c, "qvol": 1.0}, index=idx)
    b.iloc[20, b.columns.get_loc("high")] = 115.0                             # TP1 at 115 hit
    b.iloc[22, b.columns.get_loc("low")] = 99.0                               # then the breakeven stop
    monkeypatch.setattr("apex.combine_test.load_bars", lambda coin: b)
    t = pd.DataFrame({"coin": ["BTC"], "t_in": [idx[15]], "dir": [1], "entry": [100.0], "sl_dist": [10.0]})
    r = partial_exit_r(t, cost_bp=0.0).iloc[0]
    assert r == pytest.approx(0.40 * 1.5)                                     # 40 % at 1.5 R, the rest out at entry


def test_partial_exit_stop_is_checked_first(monkeypatch):
    idx = pd.date_range("2025-01-01", periods=10, freq="15min")
    c = np.full(10, 100.0)
    b = pd.DataFrame({"open": c, "high": c + 20.0, "low": c - 20.0, "close": c, "qvol": 1.0}, index=idx)   # both levels in one bar
    monkeypatch.setattr("apex.combine_test.load_bars", lambda coin: b)
    t = pd.DataFrame({"coin": ["BTC"], "t_in": [idx[2]], "dir": [1], "entry": [100.0], "sl_dist": [10.0]})
    assert partial_exit_r(t, cost_bp=0.0).iloc[0] == pytest.approx(-1.0)


def test_evaluate_requires_every_check():
    idx = pd.date_range("2024-10-02", "2025-12-30", periods=400)
    rng = np.random.default_rng(1)
    r = pd.Series(rng.normal(0.5, 1.0, 400))
    assert evaluate(r, pd.Series(idx), "good")["pass"] is True
    assert evaluate(-r, pd.Series(idx), "bad")["pass"] is False
    assert evaluate(r.iloc[:20], pd.Series(idx).iloc[:20], "few")["pass"] is False


def test_shadow_verdict_rules():
    good = np.random.default_rng(0).normal(0.5, 1.0, 200)
    assert shadow.verdict(good, 9)["verdict"] == "CANDIDATE"
    assert shadow.verdict(good, 2)["verdict"] == "COLLECTING"                 # too few weeks
    assert shadow.verdict(good[:50], 9)["verdict"] == "COLLECTING"            # too few trades
    assert shadow.verdict(-good, 9)["verdict"] == "FAILED"
    assert shadow.verdict(np.array([]), 9)["verdict"] == "COLLECTING"


def _candles(n, start):
    rng = np.random.default_rng(3)
    px = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
    return [{"t": int((start + BAR * i).timestamp() * 1000), "o": str(p), "h": str(p * 1.003), "l": str(p * 0.997), "c": str(p), "v": "1000"} for i, p in enumerate(px)]


def test_shadow_counts_only_trades_after_start_and_is_repeatable(tmp_path):
    begin = shadow.START - BAR * (WINDOW + 4)
    candles = _candles(WINDOW + 500, begin)
    now = begin + BAR * (WINDOW + 500)

    def post(body):
        lo, hi = body["req"]["startTime"], body["req"]["endTime"]
        return [c for c in candles if lo <= c["t"] <= hi]
    kw = dict(state_dir=str(tmp_path / "s"), cache_dir=str(tmp_path / "c"), now=now, coins=["BTC"], names=["scalping"], workers=1, post=post, pause=0)
    a = shadow.run(**kw)
    t = pd.read_parquet(tmp_path / "s" / "trades.parquet")
    b = shadow.run(**kw)
    assert a["strategies"] == b["strategies"]
    assert t.empty or pd.to_datetime(t["t_in"]).min() >= shadow.START


def test_fetch_drops_the_unfinished_bar(tmp_path):
    begin = shadow.START
    candles = _candles(5, begin)
    df = shadow.fetch_15m("BTC", tmp_path, begin + BAR * 4 + pd.Timedelta(minutes=1), post=lambda body: candles)
    assert len(df) == 4 and df.index[-1] == begin + BAR * 3
