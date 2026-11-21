"""crowd_gate: fills fetched and appended, no look-ahead, a like-for-like random-spell control, costs and funding charged, and the forward
reading locked behind development and 12 weeks."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import bayes_v2 as bv
from apex import crowd_gate as cg
from apex.hl_edge import T0

HOUR = pd.Timedelta(hours=1)


def ms(t):
    return int(pd.Timestamp(t).timestamp() * 1000)


def fill(coin, side, sz, start, t):
    return {"coin": coin, "side": side, "sz": str(sz), "startPosition": str(start), "time": ms(t)}


VENUE = {
    "0xa": [fill("BTC", "B", 2, 0, "2026-04-20 05:10"), fill("BTC", "A", 4, 2, "2026-08-01 10:00"), fill("ETH", "B", 10, 0, "2026-12-01 03:00")],
    "0xb": [fill("ETH", "A", 30, 0, "2026-04-25 01:00"), fill("BTC", "B", 1, 0, "2026-09-01 00:30")],
    "0xc": None,                                            # more than 10,000 fills since T0: dropped, as cluster 39 dropped them
}


def fake_get(upto):
    def get(a, start):
        f = VENUE[a]
        if f is None:
            return None
        return [x for x in f if start <= x["time"] <= ms(upto)]
    return get


def scores():
    return pd.DataFrame({"av0": [1e5, 2e5, 5e4]}, index=pd.Index(["0xa", "0xb", "0xc"], name="address"))


def _hours(days, seed, start="2026-04-01", flat=False):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=24 * days, freq="h")
    c = 100 * np.exp(np.cumsum(rng.normal(0.0001, 0.006, len(idx)))) if not flat else np.full(len(idx), 100.0)
    return pd.DataFrame({"open": np.r_[c[0], c[:-1]], "high": c * 1.002, "low": c * 0.998, "close": c, "volume": 1.0}, index=idx)


def live(days=340, flat=False, rate=0.00001):
    hrs = {"BTC": _hours(days, 1, flat=flat), "ETH": _hours(days, 2, flat=flat)}
    return hrs, {c: pd.Series(rate, index=h.index + HOUR) for c, h in hrs.items()}


def test_download_freezes_the_list_drops_overflow_and_appends(tmp_path):
    m = cg.download(tmp_path, get=fake_get("2026-11-20"), scores=scores, now=pd.Timestamp("2026-11-20 12:00"))
    assert m["dropped"] == ["0xc"] and m["wallets"] == 3
    assert len(json.loads((tmp_path / "0xa.json").read_text())) == 2
    asked = []

    def get(a, start):
        asked.append((a, start))
        return fake_get("2027-01-01")(a, start)
    m = cg.download(tmp_path, get=get, scores=lambda: pytest.fail("the list is frozen"), now=pd.Timestamp("2027-01-01"))
    assert dict(asked)["0xa"] == ms("2026-08-01 10:00") + 1 and "0xc" not in dict(asked)       # only what is new
    assert len(json.loads((tmp_path / "0xa.json").read_text())) == 3
    m = cg.download(tmp_path, get=lambda a, s: None, now=pd.Timestamp("2027-01-02"))
    assert set(m["stale_from"]) == {"0xa", "0xb"}


def test_crowd_is_39s_clipped_exposure_and_stale_counts_zero(tmp_path):
    cg.download(tmp_path, get=fake_get("2027-01-01"), scores=scores, now=pd.Timestamp("2027-01-01"))
    hrs, _ = live(300, flat=True)
    E, cover = cg.crowd(cg.prices(hrs), tmp_path)
    assert cover["kept"] == 2 and cover["dropped"] == 1
    assert E.loc["2026-04-20 04:00", "BTC"] == 0 and np.isclose(E.loc["2026-04-20 05:00", "BTC"], (2 * 100 / 1e5) / 2)
    assert np.isclose(E.loc["2026-05-01 00:00", "ETH"], -min(30 * 100 / 2e5, 3.0) / 2)
    assert np.isclose(E.loc["2026-08-02 00:00", "BTC"], (-2 * 100 / 1e5) / 2)                      # flipped short
    meta = json.loads((tmp_path / "meta.json").read_text())
    meta["stale_from"]["0xb"] = ms("2026-06-01")
    (tmp_path / "meta.json").write_text(json.dumps(meta))
    E2, _ = cg.crowd(cg.prices(hrs), tmp_path)
    assert E2.loc["2026-07-01 00:00", "ETH"] == 0 and E2.loc["2026-05-01 00:00", "ETH"] == E.loc["2026-05-01 00:00", "ETH"]


def test_no_lookahead_the_gate_reads_the_crowd_an_hour_before_the_close():
    hrs, _ = live(120)
    d, w = cg.legs(hrs)[("BTC", 60)]
    idx = pd.date_range(hrs["BTC"].index[0], hrs["BTC"].index[-1], freq="h")
    E = pd.Series(np.random.default_rng(3).normal(size=len(idx)), index=idx)
    shut = cg.gate_shut(w, cg.crowd_at(d, E))
    s = d.index[300]
    one = pd.Series(0.0, index=idx)
    one[s + 2 * HOUR] = 1.0
    at = cg.crowd_at(d, one)
    assert at[s] == 1.0 and at.drop(s).abs().sum() == 0               # bar s uses the hour stamped s + 2 h, which ends an hour before its close
    for cut in (d.index[200] + 3 * HOUR, d.index[400]):
        E2 = E.copy()
        E2[E2.index >= cut] = -E2[E2.index >= cut]
        shut2 = cg.gate_shut(w, cg.crowd_at(d, E2))
        known = d.index + cg.LAG < cut
        assert (shut[known] == shut2[known]).all() and (shut[~known] != shut2[~known]).any()
    # the legs themselves: a bar's weight uses bars closed by then
    hrs2 = {c: h.copy() for c, h in hrs.items()}
    cut = hrs["BTC"].index[24 * 80]
    hrs2["BTC"].loc[hrs2["BTC"].index >= cut, ["open", "high", "low", "close"]] *= 1.4
    d2, w2 = cg.legs(hrs2)[("BTC", 60)]
    done = d.index + 4 * HOUR <= cut
    assert np.allclose(w[done], w2.reindex(d.index)[done])


def test_control_shuts_as_many_held_bars_in_the_same_spells():
    idx = pd.date_range("2026-05-01", periods=40, freq="4h")
    w = pd.Series([0, 1, 1, 1, 1, 0, 0, -1, -1, -1, -1, -1, 0, 1, 1, 1, 0, 0, 0, 0] * 2, index=idx, dtype=float)
    shut = pd.Series(False, index=idx)
    shut.iloc[[2, 3, 8, 9, 10, 14]] = True
    shut.iloc[[22, 23, 28]] = True
    sums = []
    for seed in range(50):
        c = cg.control_shut(w, shut, np.random.default_rng(seed))
        assert c.sum() <= shut.sum() and (w[c] != 0).all()             # only bars the leg holds, never more than the gate shut
        sums.append(c.sum())
    assert np.mean(sums) > 0.7 * shut.sum()                          # spells may overlap, so a draw can shut a little less


def test_costs_and_funding_are_the_paper_books_own():
    hrs, fund = live(150)
    L = cg.legs(hrs)
    days = pd.date_range("2026-05-15", "2026-08-20", freq="D")
    rng = np.random.default_rng(5)
    shut = {k: pd.Series(rng.random(len(w)) < 0.3, index=w.index) & (w != 0) for k, (d, w) in L.items()}
    mine = cg.book(L, fund, days, shut)
    paper = sum(bv.continuous_daily(d, cg.gated(w, shut[k]), fund[k[0]]).reindex(days, fill_value=0.0) for k, (d, w) in L.items()) / 6
    assert np.allclose(mine, paper)
    from apex import bayes_band_audit as ba
    parts = sum(ba.components(d, cg.gated(w, shut[k]), fund[k[0]]).reindex(days, fill_value=0.0) for k, (d, w) in L.items()) / 6
    gross = parts["gL"] + parts["gS"]
    charged = (parts["tL"] + parts["tS"]) * 4.5e-4 - (parts["fL"] + parts["fS"])
    assert np.allclose(gross - mine, charged) and (parts["tL"] + parts["tS"]).sum() > 0 and (parts["fL"] + parts["fS"]).abs().sum() > 0


def test_forward_reading_refused_unless_development_passed_and_12_weeks(tmp_path, monkeypatch):
    opened = tmp_path / "opened.txt"
    out = cg.run(open_holdout=True, live_fn=lambda: live(340), fills=tmp_path / "none", opened=opened)
    assert out["development"]["refused"].startswith("no fills") and "refused" in out["holdout"]
    cg.download(tmp_path, get=fake_get("2027-03-01"), scores=scores, now=pd.Timestamp("2027-03-01"))
    out = cg.run(open_holdout=True, live_fn=lambda: live(340), fills=tmp_path, now=pd.Timestamp("2027-03-01"), draws=5, opened=opened)
    if not out["development"]["passes"]:
        assert out["holdout"] == {"refused": "development did not pass, so the forward reading stays locked"} and not opened.exists()
    monkeypatch.setattr(cg, "passes", lambda m: True)
    out = cg.run(open_holdout=True, live_fn=lambda: live(270), fills=tmp_path, now=pd.Timestamp("2027-03-01"), draws=5, opened=opened)
    assert out["holdout"]["refused"].endswith("of 12 forward weeks are final; nothing read") and not opened.exists()
    out = cg.run(open_holdout=True, live_fn=lambda: live(340), fills=tmp_path, now=pd.Timestamp("2027-03-01"), draws=5, opened=opened)
    assert out["holdout"]["weeks"] >= 12 and out["holdout"]["days"] >= 84 and opened.read_text().split() == ["crowd_gate"]


def test_development_waits_for_its_last_day(tmp_path):
    cg.download(tmp_path, get=fake_get("2026-11-10"), scores=scores, now=pd.Timestamp("2026-11-10"))
    out = cg.run(live_fn=lambda: live(340), fills=tmp_path, now=pd.Timestamp("2027-03-01"), draws=3, opened=tmp_path / "o.txt")
    assert out["development"]["refused"].startswith("development needs final days through 2026-11-20")


def test_cli_download_and_run(tmp_path, monkeypatch):
    monkeypatch.setattr(cg, "FILLS", tmp_path / "fills")
    monkeypatch.setattr(cg.hl_data, "fills", fake_get("2027-03-01"))
    monkeypatch.setattr(cg.hw, "wallet_scores", scores)
    monkeypatch.setattr(cg, "load_live", lambda: live(340))
    monkeypatch.setattr(cg, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(cg, "OPENED", tmp_path / "opened.txt")
    assert cg.main(["download"]) == 0
    assert cg.main(["run"]) == 0
    files = list((tmp_path / "reports").glob("crowd_gate_*.json"))
    assert len(files) == 1 and json.loads(files[0].read_text())["wallets"]["kept"] == 2
