"""lockup_short: no look-ahead, a like-for-like control, costs and funding charged, rows fixed before prices, and the forward reading locked
behind development."""
import json

import numpy as np
import pandas as pd

from apex import lockup_short as ls

HOUR = pd.Timedelta(hours=1)
DEV = [("xyz:IPO1", "2025-06-02"), ("xyz:IPO2", "2025-08-04"), ("xyz:IPO3", "2025-10-01"), ("xyz:IPO4", "2026-03-02")]
FWD = [(f"xyz:IPO{i + 5}", str((pd.Timestamp("2026-12-07") + pd.Timedelta(weeks=3 * i)).date())) for i in range(10)]
CTRL = [f"xyz:CTL{i}" for i in range(6)]


def world(drop=0.10, noise=0.005, seed=0, fund=0.0):
    idx = pd.date_range("2025-01-01", "2027-09-30", freq="D")
    rng = np.random.default_rng(seed)
    cols = ["xyz:SP500"] + [m for m, _ in DEV + FWD] + CTRL
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, noise, (len(idx), len(cols))), axis=0)), index=idx, columns=cols)
    S = ls.sessions(idx)
    for m, e in DEV + FWD:
        w = ls.window(m, pd.Timestamp(e), S)
        k = (P.index > w.entry) & (P.index <= w.exit)
        path = np.ones(len(idx))
        path[k] = np.linspace(1 - drop / k.sum(), 1 - drop, k.sum())
        path[P.index > w.exit] = 1 - drop
        P[m] = P[m] * path
    H = pd.DataFrame(fund, index=pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h"), columns=cols)
    return {"P": P, "H": H}


def table(path, rows, added="2025-01-01"):
    lines = ["market,ipo_date,expiry,lockup_days,source,added"] + [f"{m},,{e},,test,{added if a is None else a}" for m, e, a in rows]
    path.write_text("\n".join(lines) + "\n")
    return path


def all_rows(fwd_added="2026-11-20"):
    return [(m, e, None) for m, e in DEV] + [(m, e, fwd_added) for m, e in FWD]


def test_table_expiry_and_window_on_sessions(tmp_path):
    p = tmp_path / "ev.csv"
    p.write_text("# a comment\nmarket,ipo_date,expiry,lockup_days,source,added\nxyz:A,2025-06-05,,,s,2025-06-06\nxyz:B,2025-01-02,2025-05-01,,s,2025-01-03\n"
                 "xyz:C,2025-01-02,,90,s,2025-01-03\n")
    t = ls.read_events(p)
    assert list(t["expiry_at"]) == [pd.Timestamp("2025-12-02"), pd.Timestamp("2025-05-01"), pd.Timestamp("2025-04-02")]
    S = ls.sessions(pd.date_range("2025-11-01", "2025-12-31"))
    w = ls.window("xyz:A", pd.Timestamp("2025-12-02"), S)          # a Tuesday
    assert (w.first, w.entry, w.exit) == (pd.Timestamp("2025-11-25"), pd.Timestamp("2025-11-24"), pd.Timestamp("2025-12-09"))
    assert w.entry.dayofweek < 5 and w.exit.dayofweek < 5


def test_no_lookahead_size_and_hedge_fixed_at_entry():
    d = world(seed=1)
    S = ls.sessions(d["P"].index)
    w = ls.window("xyz:IPO1", pd.Timestamp("2025-06-02"), S)
    beta = ls.stock_beta(d["P"].drop(columns=["xyz:SP500"]), d["P"]["xyz:SP500"])
    a = ls.event_return(d, "xyz:IPO1", w, beta)
    d2 = {"P": d["P"].copy(), "H": d["H"]}
    later = d2["P"].index > w.entry
    d2["P"].loc[later] *= np.exp(np.random.default_rng(3).normal(0, 0.05, (later.sum(), d2["P"].shape[1])))
    beta2 = ls.stock_beta(d2["P"].drop(columns=["xyz:SP500"]), d2["P"]["xyz:SP500"])
    b = ls.event_return(d2, "xyz:IPO1", w, beta2)
    assert a["size"] == b["size"] and a["beta"] == b["beta"] and a["net"] != b["net"]
    # which period an event is in, and whether it counts, comes from dates alone
    assert ls.period_of(w) == "development" and ls.counts_valid(w, "development")[0]


def test_costs_and_funding_are_charged():
    d = world(drop=0.0, noise=0.004, seed=2, fund=0.0001)
    S = ls.sessions(d["P"].index)
    w = ls.window("xyz:IPO2", pd.Timestamp("2025-08-04"), S)
    d["P"].loc[d["P"].index > w.entry - pd.Timedelta(days=1)] = d["P"].loc[w.entry - pd.Timedelta(days=1)].to_numpy()   # flat from before entry
    beta = ls.stock_beta(d["P"].drop(columns=["xyz:SP500"]), d["P"]["xyz:SP500"])
    r = ls.event_return(d, "xyz:IPO2", w, beta)
    hours = int((w.exit - w.entry) / HOUR)
    assert np.isclose(r["cost"], 2 * (r["size"] + r["size"] * r["beta"]) * ls.SIDE_BP * 1e-4)
    assert np.isclose(r["funding"], (-r["size"] + r["size"] * r["beta"]) * 0.0001 * hours)     # the short receives, the hedge pays
    assert np.isclose(r["net"], -r["funding"] - r["cost"])
    assert np.isclose(ls.event_return(d, "xyz:IPO2", w, beta, cost_mult=2.0)["net"], -r["funding"] - 2 * r["cost"])


def test_control_is_the_same_window_on_quiet_stocks(tmp_path):
    d = world(drop=0.0, seed=4)
    for c in CTRL:
        d["P"][c] = d["P"]["xyz:IPO1"]                 # control stocks priced exactly as the event stock
    ev = ls.read_events(table(tmp_path / "ev.csv", all_rows()))
    S = ls.sessions(d["P"].index)
    all_w = ls.windows(ev, S)
    w = [x for x in all_w if x.market == "xyz:IPO1"]
    beta = ls.stock_beta(d["P"].drop(columns=["xyz:SP500"]), d["P"]["xyz:SP500"])
    c = ls.controls(d, w, all_w, CTRL, beta, S, draws=20)
    assert np.allclose(c, ls.event_return(d, "xyz:IPO1", w[0], beta)["net"])      # same window, same sizing, same costs
    assert ls.control_pool(d, ev) == sorted(CTRL)                              # event stocks and the index are never controls
    assert not ls.quiet("xyz:IPO1", w[0], all_w, S) and ls.quiet("xyz:CTL0", w[0], all_w, S)


def test_forward_row_added_after_its_window_opened_does_not_count(tmp_path):
    d = world()
    ev = ls.read_events(table(tmp_path / "ev.csv", [(m, e, "2027-07-01") for m, e in FWD]))
    m = ls.evaluate(d, ev, "forward", draws=5)
    assert m["events"] == 0 and len(m["not_counted"]) == len(FWD)
    c = ls.count(ev, ls.sessions(d["P"].index), now=pd.Timestamp("2027-09-01"))
    assert c["forward"] == 0 and c["forward_not_counted"] == len(FWD)


def test_forward_reading_refused_unless_development_passed_and_ten_closed(tmp_path):
    kw = dict(draws=30, frozen=tmp_path / "frozen.txt", opened=tmp_path / "opened.txt")
    ev = table(tmp_path / "ev.csv", all_rows())
    flat = world(drop=0.0, seed=5)
    out = ls.run(open_holdout=True, data=lambda: flat, events=ev, now=pd.Timestamp("2027-09-01"), **kw)
    assert not out["development"]["passes"] and "refused" in out["holdout"] and not (tmp_path / "opened.txt").exists()
    (tmp_path / "frozen.txt").unlink()
    d = world(seed=6)
    out = ls.run(open_holdout=True, data=lambda: d, events=ev, now=pd.Timestamp("2027-01-15"), **kw)
    assert out["development"]["passes"], out["development"]
    assert out["holdout"]["refused"].startswith("2 of 10") and not (tmp_path / "opened.txt").exists()
    out = ls.run(open_holdout=True, data=lambda: d, events=ev, now=pd.Timestamp("2027-09-01"), **kw)
    assert out["holdout"]["events"] == 10 and out["holdout"]["passes"] and (tmp_path / "opened.txt").read_text().split() == ["lockup_short"]


def test_development_events_are_frozen_at_the_first_reading(tmp_path):
    kw = dict(draws=5, frozen=tmp_path / "frozen.txt", opened=tmp_path / "opened.txt")
    d = world(seed=7)
    empty = table(tmp_path / "empty.csv", [])
    assert ls.run(data=lambda: d, events=empty, **kw)["development"]["events"] == 0 and not (tmp_path / "frozen.txt").exists()
    ev = table(tmp_path / "ev.csv", all_rows())
    assert ls.run(data=lambda: d, events=ev, **kw)["development"]["events"] == 4
    more = table(tmp_path / "more.csv", all_rows() + [("xyz:CTL0", "2025-04-01", None)])
    out = ls.run(data=lambda: d, events=more, **kw)
    assert out["development"]["refused"] == "the development events changed after the first reading"


def test_cli_count_and_run_write_nothing_a_book_reads(tmp_path, monkeypatch, capsys):
    d = world(seed=8)
    monkeypatch.setattr(ls.x, "load", lambda: d)
    monkeypatch.setattr(ls, "EVENTS", table(tmp_path / "ev.csv", all_rows()))
    monkeypatch.setattr(ls, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(ls, "FROZEN", tmp_path / "frozen.txt")
    monkeypatch.setattr(ls, "OPENED", tmp_path / "opened.txt")
    assert ls.main(["count"]) == 0 and '"development": 4' in capsys.readouterr().out
    assert ls.main(["run"]) == 0
    files = list((tmp_path / "reports").glob("lockup_short_*.json"))
    assert len(files) == 1 and json.loads(files[0].read_text())["holdout"] is None
