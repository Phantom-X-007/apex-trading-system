"""vol_band_matched: no look-ahead, matched average risk, the paper book's own costs and funding, 249's control, and the forward reading
locked behind development and 26 weeks."""
import json

import numpy as np
import pandas as pd

from apex import bayes_v2 as bv
from apex import vol_band as vb
from apex import vol_band_matched as vm
from apex.fund import estate_shadow as es


def _r(n=900, seed=1, start="2020-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="D")
    vol = np.where(np.arange(n) % 200 < 50, 0.03, 0.01)
    return pd.Series(rng.normal(0.0005, 1, n) * vol, index=idx)


def test_no_lookahead_matched_scale_through_t_unchanged():
    r = _r()
    s = vm.matched_scale(r)
    for t in (150, 400, 800):
        r2 = r.copy()
        r2.iloc[t:] = r2.iloc[t:] * 7 - 0.03
        assert np.allclose(s.iloc[: t + 1], vm.matched_scale(r2).iloc[: t + 1])     # day t's scale uses returns through t-1


def test_matched_scale_is_249s_over_its_own_trailing_mean():
    r = _r()
    s249, s = vb.scale_series(r), vm.matched_scale(r)
    t = 700
    assert np.isclose(s.iloc[t], s249.iloc[t] / s249.iloc[t - 365:t].mean())
    assert (s.iloc[:60] == s249.iloc[:60]).all()                    # divisor 1 until 60 values of the scale exist
    late = slice(450, None)
    off249, off = abs(s249.iloc[late].mean() - 1.0), abs(s.iloc[late].mean() - 1.0)
    assert off249 > 0.03 and off < off249 / 2                       # average exposure brought back to that of the unscaled book


def test_resizing_cost_is_charged():
    idx = pd.date_range("2024-01-01", periods=5)
    r, g = pd.Series(0.0, index=idx), pd.Series(2.0, index=idx)
    s = pd.Series([1.0, 1.2, 1.2, 0.9, 1.0], index=idx)
    assert np.allclose(vb.apply_scale(r, g, s), -np.array([0.0, 0.2, 0.0, 0.3, 0.1]) * 2.0 * vb.SIDE_COST)


def _hours(days, seed, start="2026-04-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=24 * days, freq="h")
    c = 100 * np.exp(np.cumsum(rng.normal(0.0002, 0.006, len(idx))))
    return pd.DataFrame({"open": np.r_[c[0], c[:-1]], "high": c * 1.002, "low": c * 0.998, "close": c, "volume": 1.0}, index=idx)


def _live(days=160, start="2026-04-01"):
    hrs = {"BTC": _hours(days, 1, start), "ETH": _hours(days, 2, start)}
    fund = {c: pd.Series(0.00002, index=h.index + pd.Timedelta(hours=1)) for c, h in hrs.items()}
    return hrs, fund


def test_live_record_is_the_paper_books_own_net_with_costs_and_funding(tmp_path):
    hrs, fund = _live()
    books = vm.live_books(hrs)
    final = vm.final_day(books, fund, pd.Timestamp("2026-12-01"))
    rec = vm.live_record(books, fund, final)
    # estate_shadow.score_bayes_band's basket: bayes_v2.continuous_daily per slot (4.5 bp a side, funding), over 20 coins x 3 lengths
    days = rec.index
    paper = sum(bv.continuous_daily(d, w, fund[c]).reindex(days, fill_value=0.0) for (c, n), (d, w) in books.items()) / (len(es.LAB_COINS) * 3)
    assert np.allclose(rec["r"], paper, atol=1e-12) and rec["g"].max() > 0
    free = vm.live_record(books, {c: f * 0 for c, f in fund.items()}, final)
    assert (free["r"] - rec["r"]).sum() > 0                          # funding paid while long in a rising market
    paper.rename("r").to_frame().to_parquet(tmp_path / "bayes_band_daily.parquet")
    chk = vm.paper_check(rec, tmp_path / "bayes_band_daily.parquet")
    assert chk["days"] == len(rec) and chk["max_abs_diff"] < 1e-12


def test_control_is_249s_shifted_scale_through_the_same_costs():
    r = _r(400)
    g = pd.Series(1.0, index=r.index)
    s = vm.matched_scale(r)
    c = vm.shifted_controls(r, g, s, draws=3)
    rng = np.random.default_rng(vb.SEED * 1000 + 0)
    sh = int(rng.integers(30, len(s) - 30))
    from apex import strat_lab as sl
    assert np.isclose(c[0], sl.sharpe(vb.apply_scale(r, g, pd.Series(np.roll(s.to_numpy(), sh), index=s.index))))


def _books(seed=0):
    out = {}
    for i, (p, start) in enumerate((("build", "2024-01-01"), ("test", "2020-01-01"), ("fresh", "2020-01-01"), ("y2026", "2026-01-01"))):
        r = _r(730 if p != "y2026" else 300, seed + i, start)
        out[p] = pd.DataFrame({"r": r, "g": 1.0})
    return out


def test_development_reads_249s_six_checks():
    dev = vm.development(_books(), draws=5)
    assert list(dev["checks"]) == ["sharpe_up_test", "sharpe_up_fresh", "sharpe_up_y2026", "max_dd_smaller_test", "longest_dd_shorter_test", "bootstrap_p_below_0.1_test"]
    assert dev["passes"] == all(dev["checks"].values())


def test_forward_reading_refused_unless_development_passed_and_26_weeks(tmp_path):
    opened = tmp_path / "opened.txt"
    fail = lambda: {"checks": {"x": False}, "passes": False}
    ok = lambda: {"checks": {"x": True}, "passes": True}
    calls = []

    def live(days):
        def f():
            calls.append(days)
            return _live(days)
        return f
    out = vm.run(open_holdout=True, dev_fn=fail, live_fn=live(450), now=pd.Timestamp("2027-07-01"), opened=opened, draws=3)
    assert out["holdout"] == {"refused": "development did not pass, so the forward reading stays locked"} and not calls and not opened.exists()
    out = vm.run(open_holdout=True, dev_fn=ok, live_fn=live(300), now=pd.Timestamp("2027-07-01"), opened=opened, draws=3)
    assert out["holdout"]["refused"].endswith("of 26 forward weeks are final; nothing read") and not opened.exists()
    out = vm.run(open_holdout=True, dev_fn=ok, live_fn=live(450), now=pd.Timestamp("2027-07-01"), opened=opened, draws=3, paper=tmp_path / "none.parquet")
    assert out["holdout"]["weeks"] >= 26 and opened.read_text().split() == ["vol_band_matched"]
    assert out["holdout"]["period"]["days"] >= 26 * 7 and out["holdout"]["paper_check"] is None
    out = vm.run(open_holdout=False, dev_fn=ok, live_fn=live(450), opened=opened)
    assert out["holdout"] is None and opened.read_text().split() == ["vol_band_matched"]


def test_cli_writes_a_timed_report(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "development", lambda: {"checks": {"x": False}, "passes": False})
    monkeypatch.setattr(vm, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(vm, "OPENED", tmp_path / "opened.txt")
    assert vm.main(["run", "--open-holdout"]) == 0
    files = list((tmp_path / "reports").glob("vol_band_matched_*.json"))
    assert len(files) == 1 and "refused" in json.loads(files[0].read_text())["holdout"]
