"""The provisional daily mark of open trades (HL_EDGE amendment 2026-11-17, "three records never store a day").

estate_shadow writes it; dynamic reads it for one thing, the 10 % cut of a sleeve with no stored day, behind state/fund/dynamic/MARK_CUTS.
What must hold: it is never written into a scored record, never raises a share, never admits a sleeve, and never changes a sleeve that
already stores days."""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from apex import strat_lab as L
from apex import tv_gold as g
from apex.fund import estate_shadow as es
from apex.live import dynamic as D


@pytest.fixture(autouse=True)
def _no_real_funding(tmp_path, monkeypatch):
    """The estate rules pay funding from data/live_hl and data/live_estate (HL_EDGE 95): on the owner's PC those hold real files, which
    these synthetic-price tests must not read (2026-11-19: the basket mark test failed there and passed here)."""
    monkeypatch.setattr(es, "HL_FUNDING", tmp_path / "no_live_hl")
    monkeypatch.setattr(es, "HOURS_DIR", tmp_path / "no_live_estate")

DAY = pd.Timestamp("2026-12-16")
COINS = ("BTC", "ETH", "SOL")


def hourly(n, seed, start="2026-06-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="1h")
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c, "volume": rng.uniform(1, 2, n)}, index=idx)


def five_minute(n, seed, start="2026-10-20"):
    rng = np.random.default_rng(seed)
    px = 3000 * np.exp(np.cumsum(rng.normal(0.00005, 0.001, n)))
    return pd.DataFrame({"open": px, "high": px * 1.0006, "low": px * 0.9994, "close": px, "volume": 1.0}, index=pd.date_range(start, periods=n, freq="5min"))


def read_mark(folder, name):
    j = json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
    return j, pd.Series({pd.Timestamp(k): v for k, v in j["days"].items()}, dtype=float)


def files(folder):
    return {p.name: pd.read_parquet(p)["net"] for p in sorted(folder.iterdir())}


# ------------------------------------------------------------------------------------------------ the scorer writes it, and only it
def test_the_gold_rules_mark_is_its_record_with_the_open_lots_closed_at_the_last_bar(tmp_path):
    now = pd.Timestamp("2026-11-20")
    b = five_minute(31 * 288, seed=1)
    rule = es.RULES["superatr_stop_1h"]
    tr = rule["run"](b)
    assert tr["open"].any()                                                  # this fixture ends holding a lot: the case the mark exists for
    r = es.score("superatr_stop_1h", b, now, store=tmp_path / "estate", marks=tmp_path / "marks")
    j, m = read_mark(tmp_path / "marks", "superatr_stop_1h")
    lots = tr[(tr["time"] >= rule["start"]) & tr["open"]]
    closed = g.daily(tr[~tr["open"]], es.COST_BP, rule["start"], now)
    assert j["open"] == r["open"] == len(lots) and j["ran"] == "2026-11-20T00:00:00"
    assert m.sum() == pytest.approx(closed.sum() + float((lots["gross"] - lots["units"] * es.COST_BP / 2 * 1e-4).sum()), abs=1e-7)
    assert m.index[0] == rule["start"] and m.index[-1] == now.floor("D")     # every day from the rule's start, whether stored yet or not


def test_the_mark_never_reaches_a_stored_day_a_total_or_a_verdict(tmp_path, monkeypatch):
    """The same runs with marks and with the mark switched off entirely: every stored file and every summary row is identical, at the first
    run and at a later one that finds the earlier mark on disk."""
    hrs = {c: hourly(24 * 170, seed=i + 5) for i, c in enumerate(COINS)}
    b = five_minute(31 * 288, seed=1)
    start = pd.Timestamp("2026-10-01")

    def run(folder, marks, now):
        cut = {c: h[h.index + es.HOUR <= now] for c, h in hrs.items()}
        return {"gold": es.score("superatr_stop_1h", b[b.index + es.FIVE <= now], now, store=folder, marks=marks),
                "breadth": es.score_breadth(cut, now, start, store=folder, marks=marks),
                **es.score_lab(cut, now, start=start, store=folder, marks=marks)}
    for now in (pd.Timestamp("2026-11-12 03:00"), pd.Timestamp("2026-11-17 03:00")):
        with_marks = run(tmp_path / "a" / "estate", tmp_path / "a" / "estate_marks", now)
        without = run(tmp_path / "b" / "estate", None, now)
        assert with_marks == without                                         # no row of the summary knows a mark was written
        a, bb = files(tmp_path / "a" / "estate"), files(tmp_path / "b" / "estate")
        assert a.keys() == bb.keys() and all(n.endswith("_daily.parquet") for n in a)
        for n in a:
            pd.testing.assert_series_equal(a[n], bb[n])
    marks = sorted(p.name for p in (tmp_path / "a" / "estate_marks").iterdir())
    assert marks == sorted(f"{n}.json" for n in ("superatr_stop_1h", "superatr_breadth", *(f"lab_{f}" for f in es.LAB)))
    assert not list((tmp_path / "a" / "estate").glob("*.json")) and not (tmp_path / "b" / "estate_marks").exists()
    assert set(n[:-5] for n in marks) <= set(D.START)                        # a mark only for rules the allocator sizes: lab_blend has none


def test_the_basket_and_lab_marks_add_exactly_the_open_trades(tmp_path):
    hrs = {c: hourly(24 * 170, seed=i + 5) for i, c in enumerate(COINS)}
    start, now = pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-17 03:00")
    cut = {c: h[h.index + es.HOUR <= now] for c, h in hrs.items()}
    es.score_breadth(cut, now, start, marks=tmp_path)
    real = {c: g.simulate_superatr(h, prm=g.SUPERATR_STOP) for c, h in cut.items()}
    want = sum(g.daily(t, 9.0, start, now) for t in real.values()) / len(cut)
    j, m = read_mark(tmp_path, "superatr_breadth")
    assert j["open"] == sum(int(((t["time"] >= start) & t["open"]).sum()) for t in real.values()) > 0
    np.testing.assert_allclose(m.to_numpy(), want.to_numpy(), atol=1e-7)
    closed_only = sum(g.daily(t[~t["open"]], 9.0, start, now) for t in real.values()) / len(cut)
    assert abs(m.sum() - closed_only.sum()) > 1e-6                           # the open trades are in the mark and not in the record

    now = pd.Timestamp("2026-11-10 03:00")                                   # a fixture and an hour at which two lab families hold a position
    cut = {c: h[h.index + es.HOUR <= now] for c, h in {c: hourly(24 * 170, seed=i + 11) for i, c in enumerate(COINS)}.items()}
    es.score_lab(cut, now, start=start, marks=tmp_path)
    seen_open = 0
    for fam, (tf, ex, flt) in es.LAB.items():
        extra, held = 0.0, 0
        closed = {}
        for coin, raw in cut.items():
            raw = es.complete_4h(raw) if tf == "4h" else raw
            d = L.clock(raw.assign(volume=raw.get("volume", 1.0)), tf)
            t = L.simulate(d, L.filtered(L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt), ex, L.HOLD[tf])
            closed[coin] = t[t["time"] >= start]
            if t.attrs["pos"] and t.attrs["since"] >= start:
                held += 1
                extra += t.attrs["pos"] * (d["close"].iloc[-1] / d["open"].loc[t.attrs["since"]] - 1) - L.COST_BP * 1e-4
        j, m = read_mark(tmp_path, f"lab_{fam}")
        assert j["open"] == held
        assert m.sum() == pytest.approx(L.basket(closed, start, now).sum() + extra / len(cut), abs=1e-7)
        seen_open += held
    assert seen_open == 2                                                    # so the sum above was tested on open positions


def test_no_mark_from_a_short_basket_and_a_mark_fault_costs_only_the_mark(tmp_path):
    hrs = {c: hourly(24 * 170, seed=i + 5) for i, c in enumerate(COINS)}
    start, now = pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-17 03:00")
    r = es.score_breadth(hrs, now, start, store=tmp_path / "estate", marks=tmp_path / "marks", hold="coins not read this hour: SUI")
    assert r["held_back"] and not (tmp_path / "marks").exists()              # a basket short a coin is not marked either
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the marks folder should be", encoding="utf-8")
    fund = tmp_path / "funding"                                              # settled funding through `now` (HL_EDGE 95: no funding, no stored day)
    fund.mkdir()
    for c in COINS:
        pd.DataFrame({"rate": 0.0}, index=pd.date_range("2026-06-01", now, freq="1h")).to_parquet(fund / f"{c}_funding.parquet")
    r = es.score_breadth(hrs, now, start, store=tmp_path / "estate", marks=blocked, funding_root=fund)
    assert r["mark_error"] and r["stored_days"] > 0 and "sharpe" in r        # the record was stored and scored; only the mark is missing


def test_run_writes_the_marks_beside_the_records_never_among_them(tmp_path):
    now = pd.Timestamp("2026-11-12")
    hrs = hourly(24 * 160, seed=3, start="2026-06-05")
    rows = [{"t": int(t.timestamp() * 1000), "o": r.open, "h": r.high, "l": r.low, "c": r.close, "v": r.volume} for t, r in hrs.iterrows()]
    b5 = five_minute(17 * 288, seed=1, start=now - pd.Timedelta(days=17))
    rows5 = [{"t": int(t.timestamp() * 1000), "o": r.open, "h": r.high, "l": r.low, "c": r.close, "v": r.volume} for t, r in b5.iterrows()]

    def post(body):
        if body.get("type") == "fundingHistory":
            return []
        return [r for r in (rows if body["req"]["interval"] == "1h" else rows5) if r["t"] >= body["req"]["startTime"]]
    out = es.run(tmp_path / "estate_shadow", now, post=post, bars_path=tmp_path / "b.parquet", hours_root=tmp_path / "h")
    assert not any("mark_error" in v for v in out["rules"].values())
    assert {p.suffix for p in (tmp_path / "estate").iterdir()} == {".parquet"}
    assert {p.name for p in (tmp_path / "estate_marks").iterdir()} == {f"{n}.json" for n in D.START if n.startswith(("lab_", "superatr_"))}
    assert D.MARKS.name == "estate_marks" and D.ESTATE.name == "estate"      # where the allocator looks for each


# ------------------------------------------------------------------------------------------------ the allocator: cuts only
def rec(days, mean, sd=0.002, seed=1, end=DAY - pd.Timedelta(days=1)):
    rng = np.random.default_rng(seed)
    return pd.Series(rng.normal(mean, sd, days), index=pd.date_range(end=end, periods=days, freq="D"))


def none():
    return pd.Series(dtype=float)


def decide(recs=None, marks=None, prev=None, day=DAY, verd=None, **kw):
    return D.decide(prev or {}, day, recs or {}, verd or {}, none(), none(), marks=marks, **kw)


FALLING = pd.Series([-0.04, -0.04, -0.04], index=pd.date_range("2026-12-13", periods=3))      # 11.5 % down
SHALLOW = pd.Series([-0.03, -0.03, -0.03], index=pd.date_range("2026-12-13", periods=3))      # 8.7 % down
SOARING = pd.Series(np.r_[np.full(20, 0.01), np.full(20, 0.012)], index=pd.date_range(end="2026-12-15", periods=40))


def test_a_sleeve_with_no_stored_day_is_cut_on_its_mark_for_28_days():
    plain = decide()
    out = decide(marks={"superatr_breadth": FALLING})
    s = out["sleeves"]["superatr_breadth"]
    assert plain["sleeves"]["superatr_breadth"]["share"] == 0.12
    assert s["share"] == 0 and s["cut_until"] == "2027-01-13" and "provisional" in s["why"] and s["mark_dd"] == pytest.approx(0.11526, abs=1e-5)
    assert s["days"] == 0 and s["total"] == 0 and s["sharpe"] == 0           # the sleeve's statistics are its stored record's: none
    for k in D.START:
        if k != "superatr_breadth":
            assert out["sleeves"][k] == plain["sleeves"][k]
    later = decide(marks={"superatr_breadth": SOARING}, prev=out, day=DAY + pd.Timedelta(days=10))
    assert later["sleeves"]["superatr_breadth"]["share"] == 0 and "cut until" in later["sleeves"]["superatr_breadth"]["why"]


def test_a_mark_under_ten_percent_changes_nothing_but_its_own_note():
    plain = decide()
    out = decide(marks={"superatr_breadth": SHALLOW})
    s = dict(out["sleeves"]["superatr_breadth"])
    assert s.pop("mark_dd") == pytest.approx(0.08733, abs=1e-5)
    assert s == plain["sleeves"]["superatr_breadth"]


def test_a_mark_never_admits_a_sleeve_and_never_raises_a_share():
    marks = {k: SOARING for k in D.START}                                    # the best mark there could be, on every sleeve
    for confirm in (False, True):
        plain, out = decide(confirm=confirm), decide(marks=marks, confirm=confirm)
        for k, start in D.START.items():
            s = dict(out["sleeves"][k])
            assert s.pop("mark_dd") == 0.0
            assert s == plain["sleeves"][k]                                  # share, reason, every statistic: as without a mark
            if start == 0.0:
                assert s["share"] == 0 and s["why"].startswith("waiting: 0 days")      # not admitted, not even READY for the owner
    # a real record that falls just short of admission is not helped over the line by a mark either
    short = rec(27, 0.003)
    assert decide({"lab_super_volume": short}, marks={"lab_super_volume": SOARING})["sleeves"]["lab_super_volume"] == decide({"lab_super_volume": short})["sleeves"]["lab_super_volume"]


def test_a_sleeve_that_stores_days_is_never_touched_by_a_mark():
    crash = pd.Series([-0.5, -0.5], index=pd.date_range("2026-12-14", periods=2))
    for days in (1, 6, 7, 40):
        recs = {k: rec(days, 0.001, seed=i) for i, k in enumerate(D.START)}
        assert decide(recs, marks={k: crash for k in D.START}) == decide(recs)          # the whole decision, key for key
    one_idle_day = {"superatr_breadth": pd.Series([0.0], index=[DAY - pd.Timedelta(days=1)])}
    assert decide(one_idle_day, marks={"superatr_breadth": crash}) == decide(one_idle_day)


def test_over_random_cases_a_mark_only_ever_cuts_and_only_where_no_day_is_stored():
    rng = np.random.default_rng(77)
    cuts = 0
    for trial in range(300):
        recs, marks, prev = {}, {}, {"sleeves": {}}
        for k, start in D.START.items():
            if rng.random() < 0.5:
                recs[k] = rec(int(rng.integers(1, 60)), rng.normal(0.0005, 0.002), sd=float(rng.uniform(0.001, 0.02)), seed=int(rng.integers(1 << 30)))
            if rng.random() < 0.8:
                n = int(rng.integers(1, 30))
                marks[k] = pd.Series(rng.normal(rng.normal(0, 0.02), 0.03, n), index=pd.date_range(end=DAY, periods=n))
            if rng.random() < 0.6:
                prev["sleeves"][k] = {"share": float(rng.choice([0.0, start, start * 0.5, start * 1.5, 0.12])),
                                      "cut_until": str((DAY + pd.Timedelta(days=int(rng.integers(-5, 20)))).date()) if rng.random() < 0.2 else None}
        over = {k: str(rng.choice(["in", "out"])) for k in D.START if rng.random() < 0.1}
        verd = {k: "FAILED" for k in D.START if rng.random() < 0.05}
        confirm = bool(rng.random() < 0.3)
        plain = D.decide(prev, DAY, recs, verd, none(), none(), over=over, confirm=confirm)
        out = D.decide(prev, DAY, recs, verd, none(), none(), over=over, confirm=confirm, marks=marks)
        assert out["carry"] == plain["carry"]
        for k in D.START:
            a, b = dict(out["sleeves"][k]), plain["sleeves"][k]
            dd = a.pop("mark_dd", None)
            assert a["share"] <= b["share"]                                  # never higher
            if a != b:                                                       # and different only as a cut, of a sleeve with no stored day
                assert b["days"] == 0 and dd is not None and dd >= D.CUT_DD and a["share"] == 0 and "provisional" in a["why"]
                assert {x: a[x] for x in a if x not in ("share", "why", "cut_until")} == {x: b[x] for x in b if x not in ("share", "why", "cut_until")}
                cuts += 1
    assert cuts > 20                                                         # the cases above did include provisional cuts


def test_a_stale_missing_or_broken_mark_is_no_mark(tmp_path):
    now = pd.Timestamp("2026-12-16 00:09")

    def put(ran, days):
        (tmp_path / "x.json").write_text(json.dumps({"ran": ran, "rule": "x", "open": 1, "days": days}), encoding="utf-8")
        return D.mark(tmp_path / "x.json", now)
    assert len(put("2026-12-15T23:07:00", {"2026-12-14": -0.2, "2026-12-13": 0.01})) == 2
    assert list(put("2026-12-15T23:07:00", {"2026-12-14": -0.2, "2026-12-13": 0.01}).index) == [pd.Timestamp("2026-12-13"), pd.Timestamp("2026-12-14")]
    assert not len(put("2026-12-15T18:00:00", {"2026-12-14": -0.2}))         # older than six hours: the scorer has stopped
    assert not len(put("2026-12-16T02:00:00", {"2026-12-14": -0.2}))         # from the future
    assert not len(put("2026-12-15T23:07:00", {"2026-12-14": float("nan")}))
    assert not len(put("2026-12-15T23:07:00", {"not a day": -0.2}))
    assert not len(put("yesterday-ish", {"2026-12-14": -0.2}))
    assert not len(put("2026-12-15T23:07:00", [-0.2]))
    assert not len(D.mark(tmp_path / "absent.json", now))
    (tmp_path / "x.json").write_text("{", encoding="utf-8")
    assert not len(D.mark(tmp_path / "x.json", now))


# ------------------------------------------------------------------------------------------------ allocate: off by default, never higher over time
@pytest.fixture
def alloc_env(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "RECORDS", {})                            # allocate reads `records or RECORDS`: an empty dict fell through to the machine's real forward records (found on the PC, 2026-11-18)
    monkeypatch.setattr(D, "CARRY_RECORD", tmp_path / "none.parquet")
    monkeypatch.setattr(D, "TURBO_RECORD", tmp_path / "none.parquet")
    monkeypatch.setattr(D, "VERDICTS", ())
    monkeypatch.setattr(D, "MODE", tmp_path / "mode.json")
    monkeypatch.setattr(D, "OVERRIDES", tmp_path / "over.json")
    monkeypatch.setattr(D, "MARKS", tmp_path / "estate_marks")
    monkeypatch.setattr(D, "scorer_ran", lambda *a, **k: None)      # simulated dates: the scorers' real run times would read as stale (HL_EDGE 95)
    (tmp_path / "estate_marks").mkdir()
    return tmp_path


def write_mark(folder, name, now, series):
    (folder / "estate_marks" / f"{name}.json").write_text(json.dumps({"ran": now.isoformat(timespec="seconds"), "rule": name, "open": 1,
                                                                       "days": {str(d.date()): float(v) for d, v in series.items()}}), encoding="utf-8")


def test_without_the_flag_no_mark_is_read_and_the_decision_is_as_before(alloc_env, monkeypatch):
    now = DAY + pd.Timedelta(minutes=9)
    write_mark(alloc_env, "superatr_breadth", now, FALLING)
    monkeypatch.setattr(D, "mark", lambda *a, **k: pytest.fail("a mark was read with no MARK_CUTS flag"))
    out = D.allocate(now, state=alloc_env / "dyn", records={})
    assert "unmarked" not in out and not any("mark_dd" in v for v in out["sleeves"].values())
    assert {k: v["share"] for k, v in out["sleeves"].items()} == D.START
    want = D.decide({}, DAY, {}, {}, none(), none())
    assert out["sleeves"] == want["sleeves"] and out["carry"] == want["carry"]


def test_with_the_flag_the_cut_applies_and_reaches_mainnet_as_a_cut_only(alloc_env):
    state = alloc_env / "dyn"
    state.mkdir()
    (state / "MARK_CUTS").write_text("on", encoding="utf-8")
    now = DAY + pd.Timedelta(minutes=9)
    write_mark(alloc_env, "superatr_breadth", now - pd.Timedelta(hours=1), FALLING)
    write_mark(alloc_env, "lab_robot_momentum", now - pd.Timedelta(hours=1), SOARING)
    out = D.allocate(now, state=state, records={})
    assert out["sleeves"]["superatr_breadth"]["share"] == 0 and out["sleeves"]["lab_robot_momentum"]["share"] == 0
    assert out["unmarked"]["sleeves"]["superatr_breadth"]["share"] == 0.12   # what the rule holds without marks, kept beside it
    assert [c["sleeve"] for c in out["changes"]] == ["superatr_breadth"]
    plain = D.decide({}, DAY, {}, {}, none(), none())
    approved = alloc_env / "approved.json"
    D.approve("all", approved, plain)                                        # the owner approved the book as it stood before the cut
    with_cut, without = D.mainnet_shares(out, approved), D.mainnet_shares(plain, approved)
    assert with_cut["sleeves"]["superatr_breadth"] == pytest.approx(0.06) and without["sleeves"]["superatr_breadth"] == pytest.approx(0.12)      # the governed half goes at once
    assert all(with_cut["sleeves"][k] <= without["sleeves"][k] for k in D.START) and with_cut["proposals"] == [] and with_cut["carry"] == without["carry"]


def test_over_sixty_days_no_share_is_ever_above_the_rule_without_marks(alloc_env, monkeypatch):
    """The one path by which a cut could later leave a share higher: a sleeve cut on its mark comes back at its starting share (section 77)
    while the same sleeve, never cut, has by then been tilted below it. allocate holds every share at the unmarked rule's, so it cannot."""
    monkeypatch.setattr(D, "CONF_DAYS", 7)       # the path needs a tilt before the cut ends; since 2026-11-18 tilts wait 28 days by default
    on, off = alloc_env / "on", alloc_env / "off"
    on.mkdir()
    (on / "MARK_CUTS").write_text("on", encoding="utf-8")
    day0 = pd.Timestamp("2026-12-01")
    poor = pd.Series(np.r_[np.tile([-0.004, 0.002], 30)], index=pd.date_range(day0 + pd.Timedelta(days=4), periods=60))     # stored from day 5: a losing record
    capped = lower = 0
    for i in range(60):
        now = day0 + pd.Timedelta(days=i, minutes=9)
        stored = poor[poor.index < now.floor("D")]
        path = alloc_env / "superatr_breadth_daily.parquet"
        stored.to_frame("net").to_parquet(path)
        write_mark(alloc_env, "superatr_breadth", now - pd.Timedelta(hours=1), FALLING if i < 4 else SOARING)
        a = D.allocate(now, state=on, records={"superatr_breadth": path})
        b = D.allocate(now, state=off, records={"superatr_breadth": path})
        for k in D.START:
            assert a["sleeves"][k]["share"] <= b["sleeves"][k]["share"] + 1e-12, (i, k)
        assert a["unmarked"]["sleeves"] == b["sleeves"]                      # the chain kept beside it is the rule exactly as it runs without marks
        capped += "where the rule stands without marks" in a["sleeves"]["superatr_breadth"]["why"]
        lower += a["sleeves"]["superatr_breadth"]["share"] < b["sleeves"]["superatr_breadth"]["share"]
    assert lower >= 28 and capped >= 1                                       # it was cut for its 28 days, and its return was held down
    (on / "MARK_CUTS").unlink()
    now = day0 + pd.Timedelta(days=60, minutes=9)
    a, b = D.allocate(now, state=on, records={"superatr_breadth": path}), D.allocate(now, state=off, records={"superatr_breadth": path})
    assert a["sleeves"] == b["sleeves"] and "unmarked" not in a              # flag removed: back to the rule as if marks had never been read
