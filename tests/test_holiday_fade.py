"""holiday_fade on made-up prices: the fixed holiday table, weekend_fade's arithmetic on each closure, no look-ahead, a random-side control,
costs, and a verdict that stays shut until 15 closures exist after registration."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import holiday_fade as hf
from apex import hl_xyz as x

HOUR = pd.Timedelta(hours=1)
MARKETS = ("xyz:SKHX", "xyz:MINIMAX", "xyz:GIGADEV", "xyz:KIOXIA", "xyz:AAPL")
COST = (0.9 * 2 + 1.0 * 3) * 1e-4                 # growth-mode fee each side, top-ten slippage, twice on the way in


def world(start="2026-09-01", end="2028-01-10", usd=5e7):
    idx = pd.date_range(start, end, freq="D")
    rng = np.random.default_rng(1)
    P = pd.DataFrame(100.0, index=idx, columns=list(MARKETS)) * np.exp(pd.DataFrame(rng.normal(0, 0.001, (len(idx), len(MARKETS))), index=idx, columns=list(MARKETS)).cumsum())
    h4 = pd.date_range(idx[0], idx[-1] + 20 * HOUR, freq="4h")
    return {"P": P, "Q": pd.DataFrame(usd, index=idx, columns=list(MARKETS)), "H4": pd.DataFrame(100.0, index=h4, columns=list(MARKETS)),
            "H": pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h"), columns=list(MARKETS)),
            "F": pd.DataFrame(0.0, index=idx, columns=list(MARKETS)), "growth": pd.Series({m: True for m in MARKETS})}


def set_closure(d, coin, c, ref=100.0, entry=103.0, exit_=101.0):
    s, C = hf.stamps(c), d["H4"]
    C.loc[s["ref"]:s["entry"] - 4 * HOUR, coin] = ref
    C.loc[s["entry"]:s["exit"] - 4 * HOUR, coin] = entry
    C.loc[s["exit"]:, coin] = exit_


def find(ex, reopen):
    return next(c for c in hf.closures() if c["exchange"] == ex and c["reopen"] == pd.Timestamp(reopen))


def test_the_table_gives_the_closures_written_in_the_registration():
    got = [(c["exchange"], str(c["reopen"].date()), c["sessions"]) for c in hf.closures()]
    assert got == [("HKEX", "2027-02-10", 2), ("KRX", "2027-02-10", 2), ("HKEX", "2027-03-30", 2), ("CN", "2027-05-06", 3),
                   ("JPX", "2027-05-06", 3), ("KRX", "2027-09-17", 3), ("CN", "2027-10-08", 5), ("JPX", "2028-01-04", 2)]
    assert hf.table_hash()[:12] in hf.TABLE_VERSIONS


def test_monday_reopens_single_days_and_closures_before_registration_are_not_counted():
    reopen = {(c["exchange"], c["reopen"]) for c in hf.closures(after=pd.Timestamp("2026-01-01"))}
    assert ("CN", pd.Timestamp("2027-02-15")) not in reopen                     # Spring Festival reopens on a Monday: weekend_fade's window
    assert ("KRX", pd.Timestamp("2027-01-04")) not in reopen and ("JPX", pd.Timestamp("2027-01-04")) not in reopen
    assert not any(c["sessions"] < 2 for c in hf.closures(after=pd.Timestamp("2026-01-01")))
    past = {"KRX": ("2026-10-05", "2026-10-06", "2026-10-07"), "JPX": (), "HKEX": (), "CN": ()}
    assert hf.closures(past) == [] and len(hf.closures(past, after=pd.Timestamp("2026-09-01"))) == 1


def test_every_asian_night_market_but_indias_has_its_exchange():
    assert set(hf.EXCHANGE_OF) == set(x.NIGHT_LOCAL) - {"xyz:RELIANCE", "xyz:JIO"}
    assert {m for m, e in hf.EXCHANGE_OF.items() if e == "JPX"} == set(x.NIGHT_LATE_CLOSE)


def test_the_window_is_weekend_fades_around_the_reopen_and_japan_uses_its_later_close():
    c = find("KRX", "2027-02-10")
    s = hf.stamps(c)
    assert s["ref"] == pd.Timestamp("2027-02-05 08:00") and s["entry"] == pd.Timestamp("2027-02-09 16:00") and s["exit"] == pd.Timestamp("2027-02-10")
    assert hf.stamps(find("JPX", "2027-05-06"))["ref"] == pd.Timestamp("2027-04-30 12:00")
    assert hf.stamps(c, stale_info=True)["info"] == pd.Timestamp("2027-02-09 12:00")


def test_each_closure_is_faded_with_weekend_fades_own_arithmetic():
    d = world()
    c = find("KRX", "2027-02-10")
    set_closure(d, "xyz:SKHX", c, ref=100.0, entry=103.0, exit_=101.0)
    rows = hf.holiday_fade(d, [c])
    assert len(rows) == 1 and rows["trades"].iloc[0] == 2
    assert rows["ret"].iloc[0] == pytest.approx(-(101.0 / 103.0 - 1) - COST)
    assert hf.holiday_fade(d, [find("HKEX", "2027-02-10")]).empty                # its market did not move
    d2 = world()
    set_closure(d2, "xyz:SKHX", c, entry=100.5)                                  # under 1 %: no trade
    assert hf.holiday_fade(d2, [c]).empty


def test_no_decision_reads_anything_after_the_entry():
    c = find("CN", "2027-05-06")
    sides = []
    for exit_px, later_usd in ((101.0, 5e7), (90.0, 1.0)):
        d = world()
        set_closure(d, "xyz:GIGADEV", c, ref=100.0, entry=97.0, exit_=exit_px)
        d["Q"].loc[c["last"] + pd.Timedelta(days=1):] = later_usd                 # volume after the last home session can not decide
        d["H4"].loc[hf.stamps(c)["exit"] + 4 * HOUR:, "xyz:GIGADEV"] *= 3.0        # nor any price after the exit
        r = hf.holiday_fade(d, [c])
        assert len(r) == 1
        sides.append((r["ret"].iloc[0] + COST) / (exit_px / 97.0 - 1))
    assert sides == pytest.approx([1.0, 1.0])                                    # long after the fall, whatever came later


def test_the_control_takes_random_sides_through_the_same_arithmetic():
    d = world()
    c = find("KRX", "2027-09-17")
    set_closure(d, "xyz:SKHX", c, ref=100.0, entry=103.0, exit_=101.0)
    g = np.random.default_rng(0)
    got = {round(float(hf.holiday_fade(d, [c], rng=g)["ret"].iloc[0]), 10) for _ in range(30)}
    gross = 101.0 / 103.0 - 1
    assert got == {round(gross - COST, 10), round(-gross - COST, 10)}


def test_costs_are_charged_double_and_at_the_standard_fee():
    d = world()
    c = find("JPX", "2027-05-06")
    set_closure(d, "xyz:KIOXIA", c, ref=100.0, entry=103.0, exit_=103.0)
    assert hf.holiday_fade(d, [c])["ret"].iloc[0] == pytest.approx(-COST)
    assert hf.holiday_fade(d, [c], cost_mult=2.0)["ret"].iloc[0] == pytest.approx(-2 * COST)
    assert hf.holiday_fade(d, [c], standard_fee=True)["ret"].iloc[0] == pytest.approx(-(9.0 * 2 + 1.0 * 3) * 1e-4)


def test_closures_on_one_reopen_day_count_as_one_observation():
    rows = pd.DataFrame({"exchange": ["HKEX", "KRX", "CN"], "reopen": pd.to_datetime(["2027-02-10", "2027-02-10", "2027-05-06"]),
                         "sessions": 2, "ret": [0.01, 0.03, -0.01], "trades": 2})
    assert hf.by_reopen(rows).tolist() == pytest.approx([0.02, -0.01])


def test_the_bar_is_as_registered():
    ok = dict(n_closures=15, mean=0.001, t=1.5, late=0.0001, double=0.0001, control_mean=0.0)
    assert hf.passes(**ok)
    for k, v in (("n_closures", 14), ("mean", 0.0), ("t", 1.49), ("late", 0.0), ("double", 0.0), ("control_mean", 0.0001)):
        assert not hf.passes(**{**ok, k: v}), k


def _moved_world():
    d = world()
    for c in hf.closures():
        coin = {"KRX": "xyz:SKHX", "HKEX": "xyz:MINIMAX", "CN": "xyz:GIGADEV", "JPX": "xyz:KIOXIA"}[c["exchange"]]
        set_closure(d, coin, c)
    return d


def test_the_verdict_is_refused_until_fifteen_closures_exist_and_on_an_unregistered_table(tmp_path, monkeypatch):
    d = _moved_world()
    opened = tmp_path / "opened.txt"
    with pytest.raises(SystemExit):
        hf.run(True, load=lambda: d, reports=tmp_path, opened=opened)
    rep = json.loads(next(tmp_path.glob("holiday_fade_*.json")).read_text())
    assert rep["development"]["closures_traded"] == 8 and "8 closures of the 15" in rep["holdout"] and not opened.exists()
    assert "ret" not in json.dumps(rep["development"])                           # the stage before the verdict shows no return
    monkeypatch.setattr(hf, "MIN_CLOSURES", 8)
    monkeypatch.setattr(hf, "DRAWS", 5)
    monkeypatch.setattr(hf, "TABLE_VERSIONS", {})
    with pytest.raises(SystemExit):
        hf.run(True, load=lambda: d, reports=tmp_path / "b", opened=opened)
    assert not opened.exists()
    monkeypatch.setattr(hf, "TABLE_VERSIONS", {hf.table_hash()[:12]: "test"})
    rep = hf.run(True, load=lambda: d, reports=tmp_path / "c", opened=opened)
    assert rep["holdout"]["closures"] == 8 and rep["holdout"]["reopen_days"] == 6 and opened.read_text().split() == ["holiday_fade"]


@pytest.mark.parametrize("argv,opened", [(["run"], False), (["run", "--open-holdout"], True), (["run", "--open-holdout", "holiday_fade"], True)])
def test_the_command_line_and_the_research_queues_form_both_parse(monkeypatch, argv, opened):
    monkeypatch.setattr(hf, "run", lambda o: {"open": o})
    assert hf.main(argv) == {"open": opened}
