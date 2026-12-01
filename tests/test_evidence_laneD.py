"""FOUNDRY audit 2026-11-18, lane D (docs/HL_EDGE.md section 95): each evidence correction, as a regression test.

Every test here fails on the code before section 95. Offline, temporary state only. The auditor's ledger proof (/tmp/laneD/ledger_gap.py) is
test_an_unstamped_loss_counts_in_drawdown_and_worst_day, run on ledger_verify's own functions as the auditor ran it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import strat_lab as L
from apex import tv_gold as g
from apex.fund import estate_shadow as es
from apex.fund import ledger_verify as lv

ROOT = Path(__file__).resolve().parents[1]


def hourly(n, seed=1, start="2026-06-01", drift=0.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="1h")
    c = 100 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c, "volume": 1.0}, index=idx)


def rates(start, end, r=1e-4):
    return pd.Series(r, index=pd.date_range(start, end, freq="1h"))


# ------------------------------------------------------------------------------------------------ 3. funding on the estate trade rules
def test_a_superatr_lot_pays_the_funding_settled_while_it_is_held():
    d = hourly(24 * 20, seed=3)
    sig = pd.Series(0, index=d.index)
    sig.iloc[10] = 1                                                        # long from bar 11's open
    sig.iloc[200] = -1                                                      # reversed at bar 201's open
    prm = {**g.SUPERATR_STOP, "atr_tp": (), "pct_tp": (), "stop_atr": None}
    r = rates(d.index[0], d.index[-1] + pd.Timedelta(hours=1), 1e-4)
    t = g.simulate_superatr(d, sig, prm, rate=r)
    lot = t.iloc[0]
    assert lot["side"] == 1 and lot["exit"] == d.index[201]
    assert lot["fund"] == pytest.approx(-1e-4 * 190)                         # settlements in (bar 11, bar 201]: 190 hours long
    flat = g.simulate_superatr(d, sig, prm)
    assert (flat["fund"] == 0).all()                                        # no rates given: research as before
    a, b = (g.daily(x[~x["open"]], 10.0, d.index[0], d.index[-1]) for x in (t, flat))
    assert a.sum() == pytest.approx(b.sum() - 190e-4)


def test_a_lab_trade_pays_funding_in_its_held_span():
    d = hourly(24 * 10, seed=4)
    side = pd.Series(0, index=d.index)
    side.iloc[5] = 1
    t = L.simulate(d, side, "hold", 24, rates(d.index[0], d.index[-1], 2e-5))
    row = t.iloc[0]
    assert row["exit"] == d.index[6 + 23] + pd.Timedelta(hours=1)           # a hold exit at a close: the bar's end
    assert row["fund"] == pytest.approx(-2e-5 * 24)
    assert L.basket({"X": t}, d.index[0], d.index[-1]).sum() == pytest.approx(row["gross"] + row["fund"] - L.COST_BP * 1e-4)


def test_a_trade_whose_funding_is_not_in_holds_its_day_back(tmp_path):
    coins = ("BTC", "ETH")
    hrs = {c: hourly(24 * 170, seed=i + 5) for i, c in enumerate(coins)}
    start, now = pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-17 03:00")
    full, short = tmp_path / "full", tmp_path / "short"
    for f, end in ((full, now), (short, pd.Timestamp("2026-10-20"))):
        f.mkdir()
        for c in coins:
            pd.DataFrame({"rate": 1e-5}, index=pd.date_range("2026-06-01", end, freq="1h")).to_parquet(f / f"{c}_funding.parquet")
    own = tmp_path / "empty"                                                # no own funding copy: data/live_estate on this PC must not leak in
    a = es.score_breadth(hrs, now, start, store=tmp_path / "a", funding_root=full, funding_own=own)
    b = es.score_breadth(hrs, now, start, store=tmp_path / "b", funding_root=short, funding_own=own)
    c = es.score_breadth(hrs, now, start, store=tmp_path / "c", funding_root=tmp_path / "none", funding_own=own)
    assert a["stored_days"] > b["stored_days"] > 0 and b["stored_through"] < "2026-10-20"
    stored_c = pd.read_parquet(tmp_path / "c" / "superatr_breadth_daily.parquet")["net"]
    assert c["stored_days"] < b["stored_days"] and (stored_c == 0).all()   # no funding at all: only days with no trade, never a trade at zero funding
    zero = tmp_path / "zero"
    zero.mkdir()
    for x in coins:
        pd.DataFrame({"rate": 0.0}, index=pd.date_range("2026-06-01", now, freq="1h")).to_parquet(zero / f"{x}_funding.parquet")
    z = es.score_breadth(hrs, now, start, store=tmp_path / "z", funding_root=zero, funding_own=own)
    assert z["stored_days"] == a["stored_days"] and z["total_net"] != a["total_net"]   # the funding is charged


def test_the_lab_books_pay_funding_too(tmp_path):
    coins = ("BTC", "ETH", "SOL")
    hrs = {c: hourly(24 * 170, seed=i + 11) for i, c in enumerate(coins)}
    start, now = pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-10 03:00")
    for name, r in (("zero", 0.0), ("paid", 2e-4)):
        (tmp_path / name).mkdir()
        for c in coins:
            pd.DataFrame({"rate": r}, index=pd.date_range("2026-06-01", now, freq="1h")).to_parquet(tmp_path / name / f"{c}_funding.parquet")
    own = tmp_path / "empty"                                                # no own funding copy: data/live_estate on this PC must not leak in
    z = es.score_lab(hrs, now, start=start, funding_root=tmp_path / "zero", funding_own=own)
    p = es.score_lab(hrs, now, start=start, funding_root=tmp_path / "paid", funding_own=own)
    assert any(p[k]["total_net"] != z[k]["total_net"] for k in z if k != "lab_blend")


# ------------------------------------------------------------------------------------------------ 4. macro_shadow appends, never rewrites
def test_macro_days_are_appended_once_and_carry_their_venue_snapshot(tmp_path):
    from apex.fund import macro_shadow as ms
    days = pd.date_range(ms.START, periods=5, freq="D")
    px = {"SPY": pd.Series(100.0, index=days)}

    def fresh(v):
        return pd.DataFrame({"gross": v, "fund": 0.0, "cost": 0.0, "net": v, "gross_exposure": 1.0}, index=days)
    now = days[3] + pd.Timedelta(hours=12)                                  # days[3] is today: not finished
    a = ms.store(tmp_path, fresh(0.01), {"taken": "snap-1", "markets": {}}, {"SPY": 1.0}, px, now)
    assert list(a.index) == list(days[:3]) and set(a["venue_taken"]) == {"snap-1"}
    b = ms.store(tmp_path, fresh(-0.05), {"taken": "snap-2", "markets": {}}, {"SPY": 9.0}, px, now + pd.Timedelta(days=1))
    assert b.loc[days[:3], "net"].tolist() == [0.01] * 3                     # a later snapshot cannot rewrite a stored day
    assert b.loc[days[3], "net"] == -0.05 and b.loc[days[3], "venue_taken"] == "snap-2"
    used = [json.loads(x) for x in (tmp_path / "venue_used.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [u["taken"] for u in used] == ["snap-1", "snap-2"] and used[1]["days"] == [str(days[3].date())] * 2


# ------------------------------------------------------------------------------------------------ 5. statarb waits for complete bars
def test_complete_until_reads_the_refresh_and_carries_it_over_days(tmp_path, monkeypatch):
    from apex import hl_xyz as x
    from apex.fund import statarb_shadow as ss
    from apex.fund import xyz_shadow as zs
    assert ss.complete_until(tmp_path) is None                              # no refresh recorded: nothing is scored
    listed = {dex: [] for dex in x.DEXES}
    assert zs.refresh(pd.Timestamp("2026-11-18 01:00"), tmp_path, fetch_meta=lambda dex: listed[dex])
    assert ss.complete_until(tmp_path) == pd.Timestamp("2026-11-18")
    listed["xyz"] = [{"name": "xyz:TSLA"}]                                  # the next day's refresh runs out of time
    assert not zs.refresh(pd.Timestamp("2026-11-19 01:00"), tmp_path, budget_s=0.0, fetch_meta=lambda dex: listed[dex])
    assert ss.complete_until(tmp_path) == pd.Timestamp("2026-11-18")        # so 11-18 is still not scored


def test_a_tape_trade_closing_at_2355_is_kept_on_its_day(tmp_path):
    from apex.fund import statarb_shadow as ss
    from apex import twin_tape as tt
    d = pd.Timestamp("2026-11-17")
    ms = lambda t: int(pd.Timestamp(t).value // 1_000_000)
    early = {"last_t": ms(d + pd.Timedelta(hours=23, minutes=50)), "trades": []}
    assert ss.book_complete_until(early) == d                               # decisions stop at 23:50: 11-17 is not complete
    trade = {"close": ms(d + pd.Timedelta(hours=23, minutes=55)), "net_usd": 5.0}
    done = {"last_t": ms(d + pd.Timedelta(days=1, hours=1)), "trades": [trade]}
    assert ss.book_complete_until(done) == d + pd.Timedelta(days=1)
    assert tt.daily(done["trades"], d, d).iloc[0] == pytest.approx(5.0 / tt.BOOK_USD)


# ------------------------------------------------------------------------------------------------ 6. the ledger: unproven losses, verdict, genesis
def _gap_case():
    """/tmp/laneD/ledger_gap.py: five hourly lines, the book loses 8 % between lines 2 and 3, and line 3 is not stamped."""
    t = ["2026-11-18T0%d:00:00Z" % i for i in range(6)]
    eq = [10000, 10020, 10040, 9237, 9255, 9274]
    path = [(t[i], eq[i], {}) for i in range(6)]
    stamp = [lv.ts(x) + 30 for x in t]
    skip = stamp[:]
    skip[3] = None

    def covered(times):
        out, run = [None] * len(times), None
        for i in range(len(times) - 1, -1, -1):
            if times[i] is not None:
                run = times[i] if run is None else min(run, times[i])
            out[i] = run
        return out
    return path, covered(stamp), covered(skip)


def test_an_unstamped_loss_counts_in_drawdown_and_worst_day():
    path, all_ok, gap = _gap_case()
    rule = {"weeks": 0, "max_dd": 0.10, "worst_day": -0.03, "min_ann": 0.04}
    full = lv.stats(lv.proven(path, all_ok))
    iv = lv.proven(path, gap)
    s = lv.stats(iv)
    assert full["max_dd"] == pytest.approx(0.08, abs=1e-3)
    assert s["max_dd"] == pytest.approx(full["max_dd"], abs=1e-9)           # the unstamped -8 % is still in the drawdown
    assert s["worst_day"] < -0.03 and lv.verdict(rule, s) == "FAILED"
    old = lv.stats([x for x in iv if x[4]])                                 # how it was: the loss dropped out of every figure
    assert old["max_dd"] < 0.01 and old["worst_day"] > 0
    assert s["total"] == pytest.approx(old["total"])                        # return is still from proven intervals only


def test_unproven_gains_count_nowhere_and_over_5pc_unproven_is_UNPROVEN():
    t = [f"2026-11-{1 + i // 24:02d}T{i % 24:02d}:00:00Z" for i in range(41)]
    eq = [10000 * (1.001 ** i) for i in range(41)]
    path = [(t[i], eq[i], {}) for i in range(41)]
    cov = [lv.ts(x) + 30 for x in t]
    cov[20] = None                                                           # one line unstamped: two of 40 intervals, 5.0 %
    cov = [cov[i] if cov[i] is not None else None for i in range(41)]
    iv = lv.proven(path, cov)
    s = lv.stats(iv)
    assert s["unproven_share"] == pytest.approx(2 / 40) and s["max_dd"] == 0.0
    rule = {"weeks": 0, "max_dd": 0.10}
    assert lv.verdict(rule, s) == "CANDIDATE"                                 # 5 % exactly is allowed
    cov[30] = None
    s2 = lv.stats(lv.proven(path, cov))
    assert s2["unproven_share"] > lv.UNPROVEN_MAX and lv.verdict(rule, s2) == "UNPROVEN"
    assert s2["total"] < s["total"]                                         # the unproven gains add nothing


def _genesis_ledger(folder: Path, equity: float = 10000.0) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    e = {"seq": 0, "prev": lv.FIRST_PREV, "t": "2026-11-18T00:00:00Z", "kind": "genesis", "registry": {"equity": equity, "books": {}}}
    (folder / "ledger.jsonl").write_bytes(lv.dumps(e) + b"\n")


def test_the_first_line_is_pinned_on_first_verify_and_a_new_start_fails(tmp_path):
    _genesis_ledger(tmp_path)
    r = lv.replay(tmp_path)
    pin = json.loads((tmp_path / lv.GENESIS).read_text(encoding="utf-8"))
    assert not r["problems"] and pin["hash"] == r["hashes"][0]
    assert not lv.replay(tmp_path)["problems"]
    _genesis_ledger(tmp_path, equity=20000.0)                               # the chain started again from a new line 0
    bad = lv.replay(tmp_path)["problems"]
    assert any("pinned" in p for p in bad)
    assert not lv.replay(tmp_path, pin=False)["problems"]                   # the chain on its own cannot see it


# ------------------------------------------------------------------------------------------------ 8. a big move is P&L unless an event says otherwise
def _journal(p: Path, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_a_one_cycle_loss_over_10pc_is_kept_without_a_recorded_reset(tmp_path):
    from apex import hl_scoreboard as sb
    p = tmp_path / "j.jsonl"
    _journal(p, [{"ran": "2026-11-10T00:00:00", "equity": 10000.0}, {"ran": "2026-11-10T01:00:00", "equity": 8500.0},
                 {"ran": "2026-11-10T02:00:00", "equity": 8600.0}])
    r = sb.runner_row(p, now=pd.Timestamp("2026-11-10 03:00"))
    assert r["transfers"] == 0 and r["large_moves_kept"] == 1 and r["dd"] == pytest.approx(0.15) and r["total"] == pytest.approx(-0.14)
    q = sb.runner_row(p, now=pd.Timestamp("2026-11-10 03:00"), resets=[pd.Timestamp("2026-11-10 00:30")])
    assert q["transfers"] == 1 and q["dropped"][0]["why"] == "testnet count reset" and q["dd"] == 0.0
    small = sb.runner_row(p, now=pd.Timestamp("2026-11-10 03:00"), resets=[pd.Timestamp("2026-11-10 01:30")])
    assert small["transfers"] == 0                                         # a +1.2 % move at a reset is not a transfer by size
    desk = tmp_path / "desk.json"
    desk.write_text(json.dumps({"testnet_since": "2026-11-10T00:30:00Z", "previous_resets": [{"testnet_since": "2026-11-01T00:00:00Z"}]}), encoding="utf-8")
    assert sb.desk_resets(desk) == [pd.Timestamp("2026-11-01"), pd.Timestamp("2026-11-10 00:30")]


def test_the_profit_lock_keeps_a_big_move_unless_the_journal_records_a_reset(tmp_path):
    from apex import profit_lock as pl
    from apex import hl_scoreboard as sb
    assert pl.RESET_EVENTS == sb.RESET_EVENTS
    import tests.test_profit_lock as tpl
    t = tpl.Trial(tmp_path)
    t.at("2026-11-17 23:07", 10_000.0)
    t.at("2026-11-18 00:07", 10_000.0)
    r = t.at("2026-11-18 01:07", 8_800.0)                                     # -12 % in one mark, no reset written
    assert r["gain"] == pytest.approx(-0.12) and any("kept as a return" in e for e in r["events"])


# ------------------------------------------------------------------------------------------------ 9. a coin whose data stops: exit booked going forward
def _carry_panel(days: int = 60, stop_at: int = 50):
    idx = pd.date_range("2026-10-01", periods=days, freq="D")
    rng = np.random.default_rng(7)
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (days, 3)).cumsum(axis=0)), index=idx, columns=["A", "B", "C"])
    P.loc[idx[stop_at]:, "C"] = np.nan                                       # C's data stops after idx[stop_at - 1]
    V = pd.DataFrame(1e7, index=idx, columns=P.columns).where(P.notna())
    F = pd.DataFrame(1e-4, index=idx, columns=P.columns).where(P.notna())
    w = pd.DataFrame({"A": 0.3, "B": -0.2, "C": 0.5}, index=idx)
    return P, V, F, w


def test_the_forward_record_books_a_stopped_coin_on_the_day_it_stops_and_never_rewrites_earlier_days():
    from apex.fund import hl_shadow as h
    from apex.hl_edge import DELIST_PENALTY_BP, SLIP_LARGE_BP, PERP_TAKER_BP
    P, V, F, w = _carry_panel()
    start = P.index[0]
    last = P.index[49]
    cut = lambda X, end: X[X.index <= end]
    # the record as written on the day C's last price came in, and later
    then = h.carry_score(cut(w, last), cut(P, last), cut(V, last), cut(F, last), start=start)
    wf = w.where(h.delist_mask(P, True), 0.0)
    later = h.carry_score(wf, P, V, F, start=start)
    pd.testing.assert_series_equal(then["net"].loc[:last], later["net"].loc[:last])     # no frozen day changes
    gone = P.index[50]
    assert later.loc[gone, "cost"] == pytest.approx(0.5 * (SLIP_LARGE_BP + PERP_TAKER_BP + DELIST_PENALTY_BP) * 1e-4)   # C still ranks large
    # research, as before: the day before the data stops is rewritten to an exit at normal cost
    wr = w.where(h.delist_mask(P, False), 0.0)
    old = h.carry_score(wr, P, V, F, start=start, delist_exit=False)
    assert old["net"].loc[last] != pytest.approx(then["net"].loc[last])


def test_research_can_turn_the_conservative_exit_on():
    from apex import hl_edge as he
    P, V, F, w = _carry_panel()
    held = w.where(he.delist_mask(P, True), 0.0).shift(1).fillna(0.0)
    pen = he.delist_penalty(held, P)
    assert pen.loc[P.index[50]] == pytest.approx(0.5 * he.DELIST_PENALTY_BP * 1e-4) and pen.drop(P.index[50]).abs().sum() == 0


def test_the_xyz_carry_charges_a_stopped_market_forward_only():
    from apex import hl_xyz as x
    idx = pd.date_range("2026-09-07", periods=40, freq="D")                 # a Monday
    rng = np.random.default_rng(2)
    names = [f"xyz:S{i:02d}" for i in range(20)]
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.01, (40, 20)).cumsum(axis=0)), index=idx, columns=names)
    P.iloc[30:, 0] = np.nan                                                  # S00's data stops after idx[29]
    Q = pd.DataFrame(1e8, index=idx, columns=names)
    F = pd.DataFrame(rng.normal(0, 1e-4, (40, 20)), index=idx, columns=names)
    F[names[0]] = -1e-3                                                      # the lowest funding: held long
    F = F.where(P.notna())
    d = {"P": P, "Q": Q, "F": F, "growth": pd.Series(True, index=names)}
    held = x.carry_weights(d, delist_exit=True)[names[0]].shift(1).fillna(0.0)
    assert held.loc[idx[30]] > 0                                            # held into the first day without data
    fwd, research = x.carry(d, delist_exit=True)[0], x.carry(d)[0]
    gap = fwd.loc[idx[30]] - research.loc[idx[30]]
    assert gap < 0                                                           # the exit and its penalty are booked that day
    assert x.carry_weights(d)[names[0]].loc[idx[29]] == 0.0                  # research: closed the day before, with hindsight


# ------------------------------------------------------------------------------------------------ 10. the allocator
def _decide(recs=None, verd=None, prev=None, carry=None, turbo=None, day=pd.Timestamp("2026-12-16"), ran=None):
    from apex.live import dynamic as D
    e = pd.Series(dtype=float)
    return D.decide(prev or {}, day, recs or {}, verd or {}, carry if carry is not None else e, turbo if turbo is not None else e, ran=ran)


def test_a_stale_scorer_glides_back_to_its_start_and_never_up():
    from apex.live import dynamic as D
    day = pd.Timestamp("2026-12-16")
    good = pd.Series(np.random.default_rng(1).normal(0.004, 0.002, 40), index=pd.date_range(end=day - pd.Timedelta(days=1), periods=40))
    old = {"bayes_band": day - pd.Timedelta(days=4)}                         # the scorer last ran four days ago
    hi = _decide({"bayes_band": good}, prev={"sleeves": {"bayes_band": {"share": 0.18}}}, day=day, ran=old)["sleeves"]["bayes_band"]
    assert hi["share"] == pytest.approx(0.18 - D.DAY_STEP * 0.12) and hi["why"].startswith("stale")
    lo = _decide({"bayes_band": good}, prev={"sleeves": {"bayes_band": {"share": 0.08}}}, day=day, ran=old)["sleeves"]["bayes_band"]
    assert lo["share"] == pytest.approx(0.08)                                # never up while stale
    up = _decide({"bayes_band": good}, prev={"sleeves": {"bayes_band": {"share": 0.12}}}, day=day,
                 ran={"bayes_band": day - pd.Timedelta(hours=2)})["sleeves"]["bayes_band"]
    assert up["share"] > 0.12                                               # the same record, its scorer running, still tilts


def test_a_trade_rule_holding_for_days_is_not_stale_while_its_scorer_runs(tmp_path):
    """Review of HL_EDGE 95 (t_dyn.py): staleness was read from the last stored day, so a rule holding an open trade 6 days read as stopped."""
    from apex.live import dynamic as D
    day = pd.Timestamp("2026-11-23")
    r = pd.Series(np.random.default_rng(3).normal(0.003, 0.002, 40), index=pd.date_range(end=day - pd.Timedelta(days=6), periods=40))
    summ = tmp_path / "summary.json"
    summ.write_text(json.dumps({"ran": "2026-11-23T00:07:00"}), encoding="utf-8")
    ran = D.scorer_ran("superatr_stop_1h", None, {"superatr_stop_1h": summ})
    assert ran == pd.Timestamp("2026-11-23 00:07")
    d = _decide({"superatr_stop_1h": r}, prev={"sleeves": {"superatr_stop_1h": {"share": 0.12}}}, day=day, ran={"superatr_stop_1h": ran})
    assert not d["sleeves"]["superatr_stop_1h"]["why"].startswith("stale")
    rec = tmp_path / "rec.parquet"
    r.to_frame("net").to_parquet(rec)
    assert D.scorer_ran("x", rec, {}) is not None                            # no summary: the record file's time


def test_failed_verdicts_for_ml_and_macro_are_found_and_cut(tmp_path):
    from apex.live import dynamic as D
    (tmp_path / "hl_shadow").mkdir()
    (tmp_path / "macro_shadow").mkdir()
    (tmp_path / "hl_shadow" / "summary.json").write_text(json.dumps({"xs_ml_net": {"verdict": "FAILED"}, "hl_core": {"verdict": "COLLECTING"}}), encoding="utf-8")
    (tmp_path / "macro_shadow" / "summary.json").write_text(json.dumps({"ran": "x", "verdict": "FAILED", "weeks": 60}), encoding="utf-8")
    v = D.verdicts((tmp_path / "hl_shadow" / "summary.json", tmp_path / "macro_shadow" / "summary.json"))
    assert v["ml"] == "FAILED" and v["macro"] == "FAILED" and "trend" not in v
    out = _decide(verd=v)["sleeves"]
    assert out["ml"]["share"] == 0.0 and out["macro"]["share"] == 0.0 and out["trend"]["share"] == 1.0
    assert out["ml"]["why"] == "cut: verdict FAILED"


def test_the_carry_lever_waits_for_28_days_on_both_books():
    from apex.live import dynamic as D
    day = pd.Timestamp("2026-12-16")
    mk = lambda n, m, seed: pd.Series(np.random.default_rng(seed).normal(m, 0.001, n), index=pd.date_range(end=day - pd.Timedelta(days=1), periods=n))
    prev = {"carry": {"mult": D.CARRY_START, "week": "2026-12-07"}}
    short = _decide(prev=prev, carry=mk(20, 0.0001, 1), turbo=mk(40, 0.004, 2), day=day)["carry"]
    assert short["mult"] == D.CARRY_START and short["why"].startswith("held")
    both = _decide(prev=prev, carry=mk(28, 0.0001, 1), turbo=mk(28, 0.004, 2), day=day)["carry"]
    assert both["mult"] == D.CARRY_START + D.CARRY_STEP
    down = _decide(prev=prev, carry=mk(40, 0.002, 1), turbo=mk(12, 0.0, 2), day=day)["carry"]     # review t_dyn.py: a down-step needs no wait
    assert down["mult"] == D.CARRY_START - D.CARRY_STEP


# ------------------------------------------------------------------------------------------------ low: trial counts, composites
def test_the_trial_count_is_the_registrys_latest():
    from apex import hl_edge, perp_book, statarb, twin_tape
    from apex.trials import REGISTRY_TRIALS
    text = (ROOT / "docs" / "HL_EDGE.md").read_text(encoding="utf-8")
    latest = [int(m) for m in re.findall(r"[Tt]rial count (?:\d+ to |goes to |)(\d{3})", text)][-1]
    assert REGISTRY_TRIALS == latest          # one number to raise (apex/trials.py) beside the registry text; no third copy here
    assert hl_edge.FIRM_TRIALS == statarb.TRIALS == twin_tape.TRIALS == perp_book.FIRM_TRIALS == REGISTRY_TRIALS


def test_a_composite_holds_its_day_back_while_a_component_lags():
    from apex.fund import xyz_shadow as zs
    days = pd.date_range("2026-11-10", periods=4)
    base, part = pd.Series(0.01, index=days), pd.Series(0.002, index=days[:2])
    r = zs.held_back(base + part.reindex(days).fillna(0.0), base, part)
    assert list(r.index) == list(days[:2])
    assert list(zs.held_back(base, until=days[3]).index) == list(days[:3])


def test_the_gold_rules_controls_pay_the_same_funding(tmp_path, monkeypatch):
    seen = []
    rule = dict(es.RULES["superatr_stop_1h"])
    real = rule["control"]
    rule["control"] = lambda b5, sig, rate=None: (seen.append(rate), real(b5, sig, rate))[1]
    monkeypatch.setitem(es.RULES, "superatr_stop_1h", rule)
    monkeypatch.setattr(es, "CONTROLS", 2)
    idx = pd.date_range("2026-11-09", periods=12 * 24 * 6, freq="5min")
    px = 3000 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.001, len(idx))))
    b5 = pd.DataFrame({"open": px, "high": px * 1.0006, "low": px * 0.9994, "close": px, "volume": 1.0}, index=idx)
    (tmp_path / "f").mkdir()
    pd.DataFrame({"rate": 1e-5}, index=pd.date_range("2026-11-01", "2026-11-20", freq="1h")).to_parquet(tmp_path / "f" / "PAXG_funding.parquet")
    r = es.score("superatr_stop_1h", b5, rule["start"] + pd.Timedelta(weeks=27), funding_root=tmp_path / "f", funding_own=tmp_path / "empty")
    assert "control_p95" in r and len(seen) == 2 and all(isinstance(x, pd.Series) and len(x) for x in seen)



# ------------------------------------------------------------------------------------------------ the independent review of 876c39b (/tmp/revD)
def test_a_macro_market_that_stopped_does_not_freeze_the_record(tmp_path):
    from apex.fund import macro_shadow as ms
    days = pd.date_range("2026-11-05", "2026-11-24", freq="D")
    px = {"SPY": pd.Series(1.0, index=days), "TLT": pd.Series(1.0, index=days[days <= "2026-11-15"])}
    fresh = pd.DataFrame({"gross": 0.001, "fund": 0.0, "cost": 0.0, "net": 0.001, "gross_exposure": 1.0}, index=days)
    info: dict = {}
    k = ms.store(tmp_path, fresh, {"taken": "s", "markets": {}}, {"SPY": 1.0}, px, pd.Timestamp("2026-11-25 05:00"), info)
    assert k.index.max() == pd.Timestamp("2026-11-24") and info["stopped_markets"] == {"TLT": "2026-11-15"}
    lag = {"SPY": px["SPY"], "TLT": pd.Series(1.0, index=days[:-2])}           # two days behind: late, not stopped, still waited for
    k2 = ms.store(tmp_path / "b", fresh, {"taken": "s", "markets": {}}, {"SPY": 1.0}, lag, pd.Timestamp("2026-11-25 05:00"))
    assert k2.index.max() == days[-3]


def test_one_missing_newest_price_of_a_listed_coin_holds_the_day_not_a_delisting():
    from apex.fund import hl_shadow as hs
    from apex import hl_edge as he
    idx = pd.date_range("2026-11-01", "2026-11-18", freq="D")
    P = pd.DataFrame({"A": np.linspace(100, 110, len(idx)), "B": np.linspace(50, 52, len(idx))}, index=idx)
    V = pd.DataFrame(1e9, index=idx, columns=P.columns)
    F = pd.DataFrame(0.0001, index=idx, columns=P.columns)
    w = pd.DataFrame({"A": 0.5, "B": -0.5}, index=idx)
    P2, F2 = P.copy(), F.copy()
    P2.iloc[-1, 0], F2.iloc[-1, 0] = np.nan, np.nan                          # review t_gap.py: a per-coin fetch hiccup
    with pytest.raises(ValueError, match="held back"):
        hs.carry_score(w.where(P2.notna(), 0.0), P2, V, F2, start=idx[5])
    gone = hs.carry_score(w.where(P2.notna(), 0.0), P2, V, F2, start=idx[5], listed=["B"])    # off the venue's list: a stop
    assert gone["cost"].iloc[-1] > hs.carry_score(w, P, V, F, start=idx[5])["cost"].iloc[-1]
    P3, F3 = P.copy(), F.copy()
    P3.iloc[-2:, 0], F3.iloc[-2:, 0] = np.nan, np.nan                        # two trailing rows: confirmed
    out = hs.carry_score(w.where(P3.notna(), 0.0), P3, V, F3, start=idx[5])
    held = w.where(P3.notna(), 0.0).shift(1).fillna(0.0)
    assert he.delist_penalty(held, P3).iloc[-2] == pytest.approx(0.5 * he.DELIST_PENALTY_BP * 1e-4) and out["cost"].iloc[-2] > 0


def _fade_panel(stop_hours_after_exit: float, live=None):
    """A weekend: 20 builder markets on 4-hour bars, the first with no bar from the Monday exit on."""
    from apex import hl_xyz as x
    sunday = pd.Timestamp("2026-11-15")
    exit_ = sunday + 24 * x.HOUR
    h4 = pd.date_range(sunday - pd.Timedelta(days=40), exit_ + stop_hours_after_exit * x.HOUR, freq="4h")
    rng = np.random.default_rng(5)
    names = [f"xyz:S{i:02d}" for i in range(20)]
    C = pd.DataFrame(100 * np.exp(rng.normal(0, 0.01, (len(h4), 20)).cumsum(axis=0)), index=h4, columns=names)
    C.loc[sunday + 16 * x.HOUR, names] = C.loc[sunday - 28 * x.HOUR, names] * 1.05     # a 5 % weekend move on every market
    C.loc[C.index >= exit_, names[0]] = np.nan
    days = pd.date_range(h4[0].floor("D"), h4[-1].floor("D"), freq="D")
    P = C.resample("D").last().reindex(days)
    d = {"H4": C, "P": P, "Q": pd.DataFrame(1e8, index=days, columns=names), "H": pd.DataFrame(0.0, index=h4, columns=names),
         "growth": pd.Series(True, index=names), "live": live if live is not None else names}
    return d, exit_


def test_a_fade_market_without_its_exit_bar_waits_until_the_stop_is_confirmed():
    from apex import hl_xyz as x
    d, exit_ = _fade_panel(4)                                                 # the newest bar is only 4 h past the exit
    monday = exit_.floor("D")
    assert monday not in x.weekend_fade(d, delist_exit=True)[0].index         # the weekend waits
    d6, _ = _fade_panel(8)                                                    # 8 h past the exit: the stop is confirmed
    assert monday in x.weekend_fade(d6, delist_exit=True)[0].index
    gone, _ = _fade_panel(4, live=[c for c in d["H4"].columns if c != "xyz:S00"])   # delisted in universe.json: confirmed at once
    assert monday in x.weekend_fade(gone, delist_exit=True)[0].index


def test_a_component_stopped_over_5_days_adds_zero_and_is_flagged(tmp_path):
    from apex.fund import xyz_shadow as zs
    from apex import hl_status
    days = pd.date_range(zs.START, periods=12)
    now = days[-1] + pd.Timedelta(days=1)
    pd.DataFrame({"net": 0.01}, index=days).to_parquet(tmp_path / "full_stack_c_daily.parquet")
    pd.DataFrame({"net": 0.002}, index=days[:4]).to_parquet(tmp_path / "unlock_hl_daily.parquet")      # stopped 8 days before the newest
    r = zs.score_stack_u(tmp_path, now)
    kept = pd.read_parquet(tmp_path / "full_stack_u_daily.parquet")["net"]
    assert len(kept) == 12 and kept.iloc[-1] == pytest.approx(0.01) and kept.iloc[0] == pytest.approx(0.012)
    assert r["stopped_components"] == {"unlock_hl_daily.parquet": str(days[3].date())}
    src = Path(hl_status.__file__).read_text(encoding="utf-8")
    assert 'xyz.get("stopped_components")' in src                             # the health page names it


def test_the_fade_composites_stop_waiting_for_a_fade_that_has_not_scored_for_5_days(tmp_path):
    from apex.fund import xyz_shadow as zs
    root = tmp_path / "bars"
    root.mkdir()
    now = pd.Timestamp("2026-11-30 06:00")
    out: dict = {}
    assert zs.fade_until(tmp_path, root, now, False, out) == pd.Timestamp.min        # no record yet: wait
    (tmp_path / zs.FADE_OK).write_text(json.dumps({"ran": "2026-11-28T06:00:00"}), encoding="utf-8")
    assert zs.fade_until(tmp_path, root, now, False, out) == pd.Timestamp.min        # two days of faults: still waits
    (tmp_path / zs.FADE_OK).write_text(json.dumps({"ran": "2026-11-22T06:00:00"}), encoding="utf-8")
    assert zs.fade_until(tmp_path, root, now, False, out) is None and "fade composites" in out["stopped_components"]
    (root / "refresh.json").write_text(json.dumps({"day": "2026-11-30", "done": [], "complete": "2026-11-30"}), encoding="utf-8")
    assert zs.fade_until(tmp_path, root, now, True, {}) == pd.Timestamp("2026-11-30")


def test_the_estate_reads_whichever_funding_copy_is_fresher_and_refreshes_its_own_when_the_feed_is_old(tmp_path):
    feed, own = tmp_path / "feed", tmp_path / "own"
    feed.mkdir()
    own.mkdir()
    now = pd.Timestamp("2026-11-18 12:30")
    pd.DataFrame({"rate": 1e-5}, index=pd.date_range("2026-11-01", "2026-11-18 08:00", freq="1h")).to_parquet(feed / "BTC_funding.parquet")
    pd.DataFrame({"rate": 2e-5}, index=pd.date_range("2026-11-01", "2026-11-18 12:00", freq="1h")).to_parquet(own / "BTC_funding.parquet")
    assert es.feed_stale("BTC", now, feed) and not es.feed_stale("BTC", pd.Timestamp("2026-11-18 09:30"), feed)
    r = es._hl_funding("BTC", feed, own)
    assert r.index[-1] == pd.Timestamp("2026-11-18 12:00") and r.iloc[-1] == 2e-5
    assert es.feed_stale("ETH", now, feed)                                    # no feed file at all


def test_the_board_names_proven_and_judged_drawdowns_apart():
    path, _, gap = _gap_case()
    iv = lv.proven(path, gap)
    s = lv.stats(iv)
    assert s["proven_max_dd"] < 0.01 and s["max_dd"] > 0.07 and s["proven_worst_day"] > 0
