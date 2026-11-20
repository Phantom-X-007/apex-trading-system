"""copy_book: vetting rules, an hour of latency, the auto-stop, the random control and the shadow record. Synthetic snapshots, no network."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import copy_book as cb
from apex import vault_book, wallet_book

T0 = pd.Timestamp("2026-12-01 00:00")
H = pd.Timedelta(hours=1)
MS = lambda t: int(pd.Timestamp(t).timestamp() * 1000)


def _wallet_hour(state, hour, accts):
    """accts: list of (wallet, cohort, av, [(coin, szi, px)])."""
    rows = []
    for w, g, av, pos in accts:
        rows.append({"wallet": w, "cohort": g, "av": av, "coin": "", "szi": 0.0, "value": 0.0, "entry": np.nan, "liq": np.nan})
        rows += [{"wallet": w, "cohort": g, "av": av, "coin": c, "szi": s, "value": float(s * px), "entry": px, "liq": np.nan} for c, s, px in pos]
    d = pd.DataFrame(rows, columns=wallet_book.SNAP_COLS)
    d["started"] = hour + pd.Timedelta(minutes=5)
    p = wallet_book.snap_path(state, hour)
    p.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(p, index=False)


def _vault_hour(state, hour, vaults):
    rows = []
    for v, g, av, pos in vaults:
        rows.append({"vault": v, "group": g, "av": av, "coin": "", "szi": 0.0, "value": 0.0, "entry": np.nan, "lev": np.nan, "upnl": 0.0})
        rows += [{"vault": v, "group": g, "av": av, "coin": c, "szi": s, "value": float(s * px), "entry": px, "lev": 2.0, "upnl": 0.0} for c, s, px in pos]
    d = pd.DataFrame(rows, columns=vault_book.SNAP_COLS)
    d["started"] = hour + pd.Timedelta(minutes=6)
    p = vault_book.snap_path(state, hour)
    p.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(p, index=False)


def _portfolio(start, at, dd=0.0, step=0.001):
    """allTime history: a point a day from start to at; PnL grows by step of account value a day, with one fall of dd mid-way.
    A deposit doubles the account value half-way: it must not read as a return."""
    days = pd.date_range(start, at, freq="D")
    av, pnl, p = [], [], 0.0
    for i, t in enumerate(days):
        base = 1e6 if i < len(days) // 2 else 2e6
        p += base * (-dd if dd and i == len(days) // 3 else step)
        av.append([MS(t), str(base)])
        pnl.append([MS(t), str(p)])
    return [["day", {}], ["allTime", {"accountValueHistory": av, "pnlHistory": pnl, "vlm": "1"}]]


BALANCED = [("BTC", 1.0, 100_000.0), ("ETH", -25.0, 4_000.0)]      # 100k and 100k: largest coin half the gross


def _universe(tmp_path, hours=100, flip=True):
    ws, vs = tmp_path / "w", tmp_path / "v"
    for i in range(hours):
        h = T0 + i * H
        s = 5.0 if i % 2 else -5.0
        _wallet_hour(ws, h, [("0xgood", "ranked", 1e6, BALANCED), ("0xflip", "ranked", 1e6, [("BTC", s if flip else 1.0, 100_000.0), ("ETH", -25.0, 4_000.0)]),
                             ("0xone", "big", 1e6, [("BTC", 2.0, 100_000.0)]), ("0xyoung", "ranked", 1e6, BALANCED), ("0xdd", "big", 1e6, BALANCED),
                             ("0xdanger", "ranked", 1e6, BALANCED), ("0xbusy", "big", 1e6, BALANCED), ("0xsmall", "big", 5_000.0, BALANCED),
                             ("0xflat", "big", 1e6, [])])
        _vault_hour(vs, h, [(vault_book.HLP, "hlp", 1e8, [("BTC", -50.0, 100_000.0), ("ETH", 100.0, 4_000.0)]), ("0xvault", "user", 5e5, BALANCED)])
    return ws, vs


def _fakes(at):
    seen = {"post": [], "fills": []}

    def post(body):
        a = body["user"]
        seen["post"].append(a)
        start = at - pd.Timedelta(days=30 if a == "0xyoung" else 200)
        return _portfolio(start, at, dd=0.5 if a == "0xdd" else 0.0)

    def fills(a, start_ms):
        seen["fills"].append(a)
        if a == "0xbusy":
            return None
        if a == "0xdanger":
            return [{"coin": "BTC", "side": "B", "sz": "1", "px": "100000", "time": start_ms + 1, "startPosition": "0"}]
        return []
    return post, fills, seen


def test_targets_clip_each_coin_scale_gross_and_ignore_tiny_accounts():
    f = pd.DataFrame({"acct": ["a", "a", "b", "c"], "kind": "wallet", "av": [1e5, 1e5, 1e5, 500.0], "coin": ["BTC", "ETH", "BTC", "BTC"],
                      "szi": [5.0, -1.0, 1.0, 1.0], "value": [5e5, -2e5, 1e5, 1e3]})
    t = cb.targets(f)
    assert t["a"]["BTC"] / t["a"]["ETH"] == pytest.approx(cb.MAX_LEVER / -2.0)        # 5x clipped to 3x, then the 5x gross scaled to 3x
    assert sum(abs(x) for x in t["a"].values()) == pytest.approx(cb.MAX_GROSS)
    assert t["b"] == {"BTC": pytest.approx(1.0)} and t["c"] == {}


def test_marks_are_the_median_value_over_size():
    f = pd.DataFrame({"acct": ["a", "b", "c"], "kind": "wallet", "av": 1e5, "coin": ["BTC", "BTC", "BTC"], "szi": [1.0, -2.0, 1.0],
                      "value": [100.0, -204.0, 101.0]})
    assert cb.marks(f) == {"BTC": pytest.approx(101.0)}


def test_history_reads_pnl_not_account_value_so_a_deposit_is_not_a_return():
    at = pd.Timestamp("2026-12-01")
    h = cb.history(_portfolio(at - pd.Timedelta(days=200), at), at)
    assert h["days"] == pytest.approx(200) and h["dd"] == pytest.approx(0.0) and h["pace"] == pytest.approx(0.001, rel=0.05)
    bad = cb.history(_portfolio(at - pd.Timedelta(days=200), at, dd=0.4), at)
    assert bad["dd"] == pytest.approx(0.4, abs=0.01)
    assert cb.history([], at) is None


def test_vet_applies_each_named_rule_and_draws_random_accounts_of_the_same_size(tmp_path, monkeypatch):
    ws, vs = _universe(tmp_path)
    at = T0 + 99 * H + pd.Timedelta(minutes=30)
    post, fills, seen = _fakes(at)
    real = cb.provider_audit.audit
    monkeypatch.setattr(cb.provider_audit, "audit", lambda f, s=None: {**real(f, s), "verdict": "DANGEROUS"} if len(f) else real(f, s))
    out = cb.vet(at, tmp_path / "s", ws, vs, post=post, fills=fills)
    assert out["status"] == "ok"
    v = json.loads(cb.vet_files(tmp_path / "s")[0].read_text(encoding="utf-8"))
    assert v["followed"] == ["0xgood", "0xvault"]
    r = v["reasons"]
    assert "turnover" in r["0xflip"] and "largest coin" in r["0xone"] and "flat" in r["0xflat"]
    assert "history" in r["0xyoung"] and "drawdown" in r["0xdd"] and "DANGEROUS" in r["0xdanger"] and "too active" in r["0xbusy"]
    assert "0xsmall" not in v["universe"] and vault_book.HLP not in v["universe"]
    assert len(v["random"]) == cb.CONTROL_DRAWS and all(len(d) == 2 and set(d) <= set(v["universe"]) for d in v["random"])
    assert set(seen["post"]).isdisjoint({"0xflip", "0xone", "0xflat"})                 # the cheap rules run before any network read
    assert set(seen["fills"]).isdisjoint({"0xyoung", "0xdd"})
    assert not cb.vet_due(tmp_path / "s", at + pd.Timedelta(days=6)) and cb.vet_due(tmp_path / "s", at + pd.Timedelta(days=7))


def test_a_sub_book_trades_an_hour_late_and_pays_the_cost():
    g = [T0 + i * H for i in range(4)]
    px = {g[0]: {"BTC": 100.0}, g[1]: {"BTC": 110.0}, g[2]: {"BTC": 121.0}, g[3]: {"BTC": 121.0}}
    want = {g[0]: {"a": {"BTC": 1.0}}, g[1]: {"a": {"BTC": 1.0}}, g[2]: {"a": {"BTC": 1.0}}}
    ret, gross = cb.sub_book("a", g, g[0], px, want)
    cost = cb.COST_BP * 1e-4
    assert ret[g[0]] == 0.0                                    # the account went long in hour 0; the book cannot have it yet
    assert ret[g[1]] == pytest.approx(-cost)                   # the 100 -> 110 move is missed: bought at 110, an hour late
    assert ret[g[2]] == pytest.approx(0.1 / (1 - cost))        # the 110 -> 121 move is earned
    assert gross[g[2]] == pytest.approx(1.0, abs=2 * cb.MIN_TRADE)


def test_an_account_missing_from_last_hour_trades_nothing():
    g = [T0 + i * H for i in range(3)]
    px = {t: {"BTC": 100.0} for t in g}
    ret, _ = cb.sub_book("a", g, g[0], px, {g[0]: {"b": {"BTC": 1.0}}, g[1]: {"a": {"BTC": 1.0}}})
    assert ret[g[1]] == 0.0 and ret[g[2]] == pytest.approx(-cb.COST_BP * 1e-4)


def test_the_auto_stop_drops_an_account_that_trails_its_record_and_shares_its_equity():
    g = [T0 + i * H for i in range(12)]
    subs = {"a": ({t: -0.02 for t in g}, {t: 1.0 for t in g}), "b": ({t: 0.0 for t in g}, {t: 1.0 for t in g})}
    E, stops = cb.run_book(g, [(g[0], ["a", "b"], {"a": 0.0, "b": 0.0})], subs, stop=True)
    assert [s["acct"] for s in stops] == ["a"] and stops[0]["live"] < -cb.STOP_GAP
    after = E[pd.Timestamp(stops[0]["t"]):]
    assert after.iloc[1:].nunique() == 1                       # only b is left, and b does not move
    E2, none = cb.run_book(g, [(g[0], ["a", "b"], {})], subs, stop=False)
    assert none == [] and E2.iloc[-1] < E.iloc[-1]             # the control has no stop and keeps losing on a
    _, again = cb.run_book(g, [(g[0], ["a", "b"], {}), (g[8], ["a", "b"], {})], subs, stop=True)
    assert [s["acct"] for s in again] == ["a"]                 # a dropped account stays dropped at the next vet


def test_run_writes_the_shadow_format_appends_only_and_scores_against_random(tmp_path, monkeypatch):
    ws, vs = _universe(tmp_path, hours=24 * 6 + 1, flip=False)
    at = T0 + 80 * H + pd.Timedelta(minutes=30)
    post, fills, _ = _fakes(at)
    cb.vet(at, tmp_path / "s", ws, vs, post=post, fills=fills)
    shadow = tmp_path / "shadow"
    first_day = pd.Timestamp("2026-12-05")
    shadow.mkdir()
    pd.DataFrame({"net": [0.5]}, index=pd.DatetimeIndex([first_day])).to_parquet(shadow / "copy_book_daily.parquet")
    out = cb.run(T0 + 24 * 6 * H + pd.Timedelta(minutes=30), tmp_path / "s", ws, vs, shadow)
    assert out["status"] == "ok" and out["verdict"] == "COLLECTING"
    d = pd.read_parquet(shadow / "copy_book_daily.parquet")
    assert list(d.columns) == ["net"] and d.loc[first_day, "net"] == 0.5          # a stored day is never rewritten
    r = pd.read_parquet(shadow / "copy_random_daily.parquet")["net"]
    assert r.index.min() == pd.Timestamp("2026-12-05") and r.index.max() == pd.Timestamp("2026-12-06")
    s = json.loads((shadow / cb.SUMMARY).read_text(encoding="utf-8"))
    assert s["copy_book"]["paper_only"] and s["copy_book"]["first_day"] == "2026-12-05" and s["copy_random"]["draws"] == cb.CONTROL_DRAWS
    from apex.hl_scoreboard import row
    assert row("copy_book", "copy_book", shadow)["days"] >= 1 and row("copy_random", "copy_random", shadow)["days"] == 2
    assert "Copy book (paper)" in cb.status_line(shadow)


def test_nothing_is_scored_before_start_or_before_the_first_vet(tmp_path):
    assert cb.run(T0, tmp_path / "s", tmp_path / "w", tmp_path / "v", tmp_path / "sh") == {"status": "waiting for the first vet"}
    E = pd.Series(1.0, index=pd.date_range("2026-11-19", periods=24 * 4, freq="h"))
    assert cb.daily(E, max(cb.START, pd.Timestamp("2026-11-19 05:00").ceil("D")), E.index[-1]).index.min() == cb.START


def test_verdict_needs_eight_weeks_a_positive_mean_and_t_of_two():
    days = pd.date_range("2026-12-01", periods=60, freq="D")
    rng = np.random.default_rng(1)
    control = pd.Series(rng.normal(0, 0.01, 60), index=days)
    good = control + 0.004 + pd.Series(rng.normal(0, 0.002, 60), index=days)
    now = days[0] + pd.Timedelta(weeks=8, days=1)
    assert cb.verdict(good, control, days[0], days[0] + pd.Timedelta(weeks=7))["verdict"] == "COLLECTING"
    assert cb.verdict(good, control, days[0], now)["verdict"] == "CANDIDATE"
    assert cb.verdict(control - 0.004, control, days[0], now)["verdict"] == "FAILED"
    assert cb.verdict(control + pd.Series(rng.normal(0, 0.01, 60), index=days), control, days[0], now)["t"] < cb.T_BAR


def test_the_module_has_no_order_path():
    src = open(cb.__file__, encoding="utf-8").read()
    for word in ("submit(", "exchange", "order(", "private_key", "run.ps1"):
        assert word not in src
