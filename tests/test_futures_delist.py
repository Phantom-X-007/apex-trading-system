"""futures_delist on made-up notices and bars: the title parser and the delisting time read from the body, entry at the first full hour and
exit two hours before the delisting or after 72, sizing and costs as C204's, funding on both legs, nothing after a trade's exit or a sizing
day moving it, C204's control and the same-coin control drawn from (seed, draw, event) alone, the book's risk cap, the premise refusals, the
count's stop, and the holdout opened once, only after development passed, recorded first."""
import json
import zlib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import futures_delist as fd

HOUR = pd.Timedelta(hours=1)
MS = lambda t: int(pd.Timestamp(t).value // 1_000_000)


# ------------------------------------------------------------------------------------------------ the title parser
@pytest.mark.parametrize("title,status,tickers", [
    ("Binance Futures Will Delist USDⓈ-M SCUSDT Perpetual Contract", "event", ["SCUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M CVCUSDT and BTSUSDT Perpetual Contracts", "event", ["CVCUSDT", "BTSUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M 1000XECUSDT, OMGUSDT & REEFUSDT Perpetual Contracts", "event", ["1000XECUSDT", "OMGUSDT", "REEFUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M XYZUSDT Perpetual Contract and Update Leverage & Margin Tiers", "event", ["XYZUSDT"]),
    ("Binance Futures Will Delist USDT-Margined AMB, LEVER and TLM Perpetual Contracts", "event", ["AMBUSDT", "LEVERUSDT", "TLMUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M XYZUSDT and XYZUSDC Perpetual Contracts", "event", ["XYZUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M ABCUSDC Perpetual Contract", "excluded", []),
    ("Binance Futures Will Delist COIN-Margined XYZUSD Perpetual Contract", "excluded", []),
    ("Binance Futures Will Delist USDⓈ-M BTCUSDT Quarterly 0329 Delivery Contract", "excluded", []),
    ("Binance Futures Will Delist USDⓈ-M TSLAUSDT TradFi Perpetual Contract", "excluded", []),
    ("Binance Futures Will Delist Multiple USDⓈ-M Perpetual Contracts", "multiple", []),
    ("Binance Will Delist XYZ on 2024-01-15", "other", []),
    # amendment 2026-11-21: the forms in the 447 real catalog-161 titles the PC fetched
    ("Binance Futures Will Delist 1000BTTC and YFII USDT-Margined Contracts", "event", ["1000BTTCUSDT", "YFIIUSDT"]),
    ("Binance Futures Will Delist LUNA USDT-Margined Contract", "event", ["LUNAUSDT"]),
    ("Binance Futures Will Delist USDT-Margined ANC Perpetual Contract", "event", ["ANCUSDT"]),
    ("Binance Futures Will Delist RAYUSDT and SRMUSDT Perpetual Futures Contracts", "event", ["RAYUSDT", "SRMUSDT"]),
    ("Binance Futures Will Delist and Update the Leverage & Margin Tiers of CVCUSDT Perpetual Futures Contract", "event", ["CVCUSDT"]),
    ("Binance Futures Will Delist and Update the Leverage & Margin Tiers of USDⓈ-M STPTUSDT, SNTUSDT, MBLUSDT, RADUSDT and CVXUSDT "
     "Perpetual Contracts", "event", ["STPTUSDT", "SNTUSDT", "MBLUSDT", "RADUSDT", "CVXUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M XEMUSDT, ORBSUSDT and LOOMUSDT Perpetual Contracts (2024-12-09)", "event", ["XEMUSDT", "ORBSUSDT", "LOOMUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M DEFIUSDT and MEMEFI Perpetual Contracts (2025-08-11)", "event", ["DEFIUSDT", "MEMEFIUSDT"]),
    ("Binance Futures Will Delist USDⓈ-M SLERFUSDT and COIN-M CHZUSD Perpetual Contracts (2025-10-20 & 2025-10-21)", "event", ["SLERFUSDT"]),
    ("Binance Futures Will Delist AIAUSDT USDⓈ-M Perpetual Contract (2025-12-11)", "event", ["AIAUSDT"]),
    ("Binance Futures Will Delist USDⓈ-Margined IPUSDT and IPUSDC Perpetual Contracts (2026-06-28)", "event", ["IPUSDT"]),
    ("Binance Futures Will Delist Multiple USDⓈ-M and COIN-M Perpetual Contracts (2026-03-17 & 2026-03-18)", "multiple", []),
    ("Binance Futures Will Delist USDⓈ-M Multiple Perpetual Contracts (2026-04-28)", "multiple", []),
    ("Binance Futures Will Delist Multiple Perpetual Contracts", "multiple", []),
    ("Binance Futures Will Delist and Update the Leverage & Margin Tiers of USDⓈ-M CVXBUSD, GALBUSD and WAVESBUSD Perpetual Contracts",
     "excluded", []),
    ("Binance Futures Will Delist FTTBUSD USDT-Margined Contract", "excluded", []),
    ("Binance Futures Will Delist CRV Coin-Margined Perpetual Contract", "excluded", []),
    ("Binance Futures Will Delist COIN-M GALAUSD, ZILUSD and VETUSD Perpetual Contracts", "excluded", []),
    ("Delisting of USDⓈ-M OMGUSDT Perpetual Contract Postponed", "other", []),
    ("Binance Futures to Suspend Trading on USDT-Margined MINA Perpetual Contract", "other", []),
])
def test_the_parser_takes_the_registered_title_form_only(title, status, tickers):
    assert fd.parse_title(title) == (status, tickers)


def body_json(*sentences: str) -> str:
    return json.dumps({"node": "root", "child": [{"node": "element", "tag": "p", "child": [{"node": "text", "text": s}]} for s in sentences]})


def test_the_delisting_time_is_the_settlement_sentences_and_ambiguity_is_no_time():
    b = body_json("Binance Futures will close all positions and conduct an automatic settlement on the USDⓈ-M XYZUSDT Perpetual Contract at "
                  "2023-02-15 09:00 (UTC). Users will not be able to open new positions from 2023-02-15 08:30 (UTC).",
                  "The contract will be delisted after the settlement is complete.")
    assert fd.delist_times(fd.body_sentences(b), ["XYZUSDT"]) == {"XYZUSDT": pd.Timestamp("2023-02-15 09:00")}
    two = body_json("Binance Futures will conduct an automatic settlement on the USDⓈ-M AAAUSDT Perpetual Contract at 2023-03-01 09:00 (UTC).",
                    "Binance Futures will conduct an automatic settlement on the USDⓈ-M 1000BBBUSDT Perpetual Contract at 2023-03-02 09:00 (UTC).")
    assert fd.delist_times(fd.body_sentences(two), ["AAAUSDT", "1000BBBUSDT"]) == {"AAAUSDT": pd.Timestamp("2023-03-01 09:00"),
                                                                                  "1000BBBUSDT": pd.Timestamp("2023-03-02 09:00")}
    assert fd.delist_times(fd.body_sentences(two), ["CCCUSDT"]) == {"CCCUSDT": None}          # two times, neither naming it
    html = "<p>Binance Futures will delist the USD&#9416;-M XYZUSDT Perpetual Contract at 2024-01-29 at 09:00 (UTC).</p>"
    assert fd.delist_times(fd.body_sentences(html), ["XYZUSDT"]) == {"XYZUSDT": pd.Timestamp("2024-01-29 09:00")}
    assert fd.delist_times(fd.body_sentences(body_json("Nothing dated here.")), ["XYZUSDT"]) == {"XYZUSDT": None}


def test_entry_is_the_first_full_hour_and_exit_two_hours_before_the_delisting_or_72_hours_on():
    e, x = fd.entry_exit(pd.Timestamp("2023-02-13 10:15"), pd.Timestamp("2023-02-15 09:00"))
    assert e == pd.Timestamp("2023-02-13 11:00") and x == pd.Timestamp("2023-02-15 07:00")
    e, x = fd.entry_exit(pd.Timestamp("2023-02-13 10:00"), pd.Timestamp("2023-02-20 08:30"))
    assert e == pd.Timestamp("2023-02-13 11:00") and x == e + 72 * HOUR
    e, x = fd.entry_exit(pd.Timestamp("2023-02-13 10:00"), pd.Timestamp("2023-02-13 13:00"))
    assert x - e == 0 * HOUR                                                       # too little warning: left out by eligible_events


# ------------------------------------------------------------------------------------------------ synthetic market
COINS = [f"C{i:02d}USDT" for i in range(40)] + ["BTCUSDT"]
HOURS = pd.date_range("2021-06-01", "2026-10-31 23:00", freq="h")
_cache = {}


def opens(sym: str) -> pd.Series:
    if sym not in _cache:
        rng = np.random.default_rng(zlib.crc32(sym.encode()))
        _cache[sym] = pd.Series(10 * np.exp(np.cumsum(rng.normal(0, 0.004, len(HOURS)))), index=HOURS)
    return _cache[sym]


def daily():
    days = pd.date_range("2021-06-01", "2026-10-31", freq="D")
    P = pd.DataFrame({s: opens(s).groupby(HOURS.floor("D")).last().reindex(days).to_numpy() for s in COINS}, index=days)
    Q = pd.DataFrame(5e6, index=days, columns=COINS)
    Q["C39USDT"] = 1e5                                                             # under the floor
    F = pd.DataFrame(3e-4, index=days, columns=COINS)
    return P, Q, F


def market(n_dev=24, n_hold=4, no_time=(), extra_rows=(), extra_bodies=None):
    """n_dev notices released in development and n_hold in the holdout, each on its own coin, settlement 50 h after release."""
    P, Q, F = daily()
    rows, bodies = [], {}
    rel = [pd.Timestamp("2022-04-04 10:15") + k * pd.Timedelta(days=30) for k in range(n_dev)]
    rel += [pd.Timestamp("2025-02-03 06:40") + k * pd.Timedelta(days=60) for k in range(n_hold)]
    for k, t in enumerate(rel):
        sym = COINS[k]
        code = f"a{k}"
        rows.append({"title": f"Binance Futures Will Delist USDⓈ-M {sym} Perpetual Contract", "release_ms": MS(t), "code": code, "catalog": 161})
        at = (t + pd.Timedelta(hours=50)).floor("h")
        bodies[code] = body_json(f"Binance Futures will close all positions and conduct an automatic settlement on the USDⓈ-M {sym} Perpetual "
                                 f"Contract at {at:%Y-%m-%d %H:%M} (UTC).") if k not in no_time else body_json("No time.")
    rows += list(extra_rows)
    bodies.update(extra_bodies or {})
    notices = pd.DataFrame([{"date": pd.Timestamp("2022-04-01"), "released": pd.Timestamp("2022-04-01 03:00"), "kind": "tag", "coin": "C00USDT",
                             "title": "tag"},
                            {"date": pd.Timestamp("2022-04-01"), "released": pd.Timestamp("2022-04-01 03:00"), "kind": "tag", "coin": "C30USDT",
                             "title": "tag"}])
    return {"rows": rows, "body": lambda c: bodies.get(c, ""), "P": P, "Q": Q, "F": F, "notices": notices, "leverage": None,
            "opens": opens, "raw": lambda s: None, "hl_coins": {"C00", "C01"}}


# ------------------------------------------------------------------------------------------------ events and trades
def test_eligibility_takes_the_first_notice_per_coin_over_the_floor_and_flags_a_recent_tag():
    later = body_json("Binance Futures will conduct an automatic settlement on the USDⓈ-M C00USDT and C39USDT Perpetual Contracts at "
                      "2022-09-03 09:00 (UTC).")
    data = market(n_dev=3, n_hold=0, extra_bodies={"b0": later}, extra_rows=[
        {"title": "Binance Futures Will Delist USDⓈ-M C00USDT and C39USDT Perpetual Contracts", "release_ms": MS("2022-09-01 10:00"),
         "code": "b0", "catalog": 161}])
    ev, info = fd.notice_events(data["rows"], data["body"], data["P"].columns)
    elig, left = fd.eligible_events(ev, data["P"], data["Q"], data["notices"])
    assert list(elig["sym"]) == ["C00USDT", "C01USDT", "C02USDT"] and left["repeat"] == 1 and left["under_floor"] == 1
    assert list(elig["flagged"]) == [True, False, False]                           # C00's tag three days before is flagged, not excluded
    assert (elig["exit"] - elig["entry"]).iloc[0] == 47 * HOUR                     # 10:15 + 50 h, floored, less 2 h, from 11:00


def test_a_trade_is_the_hedged_short_with_c204s_costs_and_funding_on_both_legs():
    data = market()
    data["Q"] = data["Q"].copy()
    data["Q"]["BTCUSDT"], data["Q"]["C05USDT"], data["Q"]["C06USDT"] = 1e9, 5e8, 1e4
    eng = fd.Engine(data)
    entry, exit_ = pd.Timestamp("2023-05-10 11:00"), pd.Timestamp("2023-05-12 07:00")
    w, beta, sc_, sb = eng.sizing("C05USDT", entry)
    day = pd.Timestamp("2023-05-09")
    assert w == pytest.approx(fd.SPIKE_RISK / eng.dvol.at[day, "C05USDT"]) and 0.1 <= beta <= 3.0
    assert (sc_, sb) == (2.0, 2.0) and eng.slip("C06USDT", entry) == 5.0           # ranks 1 and 2 pay 2 bp; rank 41 of 41 pays 5
    r = eng.trade("C05USDT", entry, exit_)
    o, b = opens("C05USDT"), opens("BTCUSDT")
    gross = -w * ((o[exit_] / o[entry] - 1) - beta * (b[exit_] / b[entry] - 1))
    hours = int((exit_ - entry) / HOUR)
    fund = w * hours * 3e-4 / 24 - w * beta * hours * 3e-4 / 24                    # the short receives, the BTC long pays
    cost = 2 * (2 * (fd.TAKER_BP + sc_) * w + (fd.TAKER_BP + sb) * w * beta) * 1e-4
    assert r["gross"] == pytest.approx(gross) and r["funding"] == pytest.approx(fund) and r["cost"] == pytest.approx(cost)
    assert r["net"] == pytest.approx(gross + fund - cost) and r["path"].sum() == pytest.approx(r["net"])
    assert eng.trade("C05USDT", entry, exit_, cost_mult=2.0)["cost"] == pytest.approx(2 * cost)


def test_the_settlement_at_the_entry_is_not_paid_and_the_one_at_the_exit_is():
    data = market()
    entry, exit_ = pd.Timestamp("2023-05-10 08:00"), pd.Timestamp("2023-05-10 16:00")
    raw = pd.Series([1e-3, 2e-3, 4e-3], index=[pd.Timestamp("2023-05-10 08:00:00.004"), pd.Timestamp("2023-05-10 12:00"),
                                                pd.Timestamp("2023-05-10 16:00:00.002")])
    data["raw"] = lambda s: raw if s == "C05USDT" else pd.Series([0.0, 0.0], index=pd.to_datetime(["2023-01-01", "2026-01-01"]))
    eng = fd.Engine(data)
    w = eng.sizing("C05USDT", entry)[0]
    assert eng.trade("C05USDT", entry, exit_)["funding"] == pytest.approx(w * (2e-3 + 4e-3))


def test_nothing_after_the_exit_or_after_the_sizing_day_changes_a_trade():
    data = market()
    entry, exit_ = pd.Timestamp("2023-05-10 11:00"), pd.Timestamp("2023-05-12 07:00")
    a = fd.Engine(data).trade("C05USDT", entry, exit_)
    d2 = dict(data)
    d2["opens"] = lambda s: opens(s).where(opens(s).index <= exit_, opens(s) * 5.0)
    for k, start in (("P", "2023-05-10"), ("Q", "2023-05-10"), ("F", "2023-05-13")):   # prices and volume from the entry's own day on;
        x = data[k].copy()                                                         # funding after the exit (inside the hold it is paid)
        x.loc[x.index >= pd.Timestamp(start)] *= 3.0
        d2[k] = x
    b = fd.Engine(d2).trade("C05USDT", entry, exit_)
    assert a["net"] == b["net"] and a["path"].equals(b["path"])
    d3 = dict(data, opens=lambda s: opens(s).drop(exit_))
    assert fd.Engine(d3).trade("C05USDT", entry, exit_) is None                    # no bar at the exit: no trade


def test_c204s_control_avoids_noticed_coins_and_its_draw_is_fixed_by_seed_draw_and_event():
    data = market()
    prep = fd.prepare(data)
    eng, elig = prep["engine"], prep["eligible"]
    e = elig.iloc[0]
    ex = fd.noticed_syms(e, data["notices"], None, prep["events"])
    pool = fd.control_pool(eng, e, ex)
    assert "C00USDT" not in pool and "C30USDT" not in pool and "BTCUSDT" not in pool and "C39USDT" not in pool
    assert "C01USDT" in pool                                                       # its notice is 30 days later
    picks = [fd.control_pick(pool, e, d) for d in range(30)]
    assert picks == [fd.control_pick(list(pool), elig.iloc[0], d) for d in range(30)] and len(set(picks)) > 5
    assert fd.control_pick(pool, elig.iloc[1], 0) == fd.control_pick(pool, elig.iloc[1], 0) and fd.control_pick([], e, 0) is None
    s = fd.placebo_starts(e)
    assert len(s) == fd.PLACEBOS and s == fd.placebo_starts(elig.iloc[0])
    assert all(e.released - pd.Timedelta(days=180) <= t <= e.released - pd.Timedelta(days=30) for t in s)


def test_the_book_caps_open_risk_at_risk_unit():
    t0 = pd.Timestamp("2023-01-02 10:00")
    path = pd.Series([0.001], index=[t0.floor("D")])
    rs = [{"entry": t0, "exit": t0 + 5 * HOUR, "path": path} for _ in range(12)] + [{"entry": t0 + 6 * HOUR, "exit": t0 + 9 * HOUR, "path": path}]
    rec, scales = fd.capped_book(rs, "2023-01-01", "2023-01-05")
    assert scales[:12] == [pytest.approx(10 / 12)] * 12 and scales[12] == 1.0
    assert rec[t0.floor("D")] == pytest.approx(0.001 * (10 + 1))


def test_events_released_on_one_day_are_one_observation():
    x = fd.pooled([1.0, 3.0, 5.0], [pd.Timestamp("2023-01-01")] * 2 + [pd.Timestamp("2023-01-04")])
    assert list(x) == [2.0, 5.0]


# ------------------------------------------------------------------------------------------------ premises and the count
def test_the_premises_refuse_rather_than_guess():
    d = market()
    assert fd.prepare(d)["refuse"] == []
    moved = market(extra_rows=[{"title": "Binance Futures Will Delist USDⓈ-M C35USDT Perpetual Contract", "release_ms": MS("2023-06-01"),
                                "code": "z", "catalog": 49}])
    assert any("catalog 49" in x for x in fd.prepare(moved)["refuse"])
    assert any("no parsable delisting time" in x for x in fd.prepare(market(no_time=range(15)))["refuse"])
    assert any("archive" in x for x in fd.prepare(dict(d, opens=lambda s: pd.Series(dtype=float)))["refuse"])
    assert any("holds no title" in x for x in fd.prepare(dict(d, rows=[]))["refuse"])
    assert any("run `python -m apex.futures_delist fetch`" in x for x in fd.prepare(dict(d, body=lambda c: None))["refuse"])


def test_the_count_reads_no_return_and_too_few_stops_the_test(tmp_path):
    d = market(n_dev=12)
    touched = []
    d["opens"] = lambda s: (touched.append(s), opens(s))[1]
    r = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("too few") and "development" not in r
    text = (tmp_path / "futures_delist_count.txt").read_text(encoding="utf-8")
    assert '"with_bars": 12' in text and "Binance Futures Will Delist USDⓈ-M C00USDT" in text
    assert fd.count_of(fd.prepare(d), fd.DEV_START, fd.DEV_END)["flagged"] == 1


def test_missing_funding_refuses_before_any_return(tmp_path):
    d = market()
    d["F"] = d["F"][["BTCUSDT"]]
    r = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("refused") and "funding" in r["status"] and "development" not in r


def test_the_measure_reports_the_bar_and_every_condition():
    d = market()
    prep = fd.prepare(fd.cut(d, fd.DEV_END))
    m = fd.measure(prep["engine"], prep["eligible"], fd.DEV_START, fd.DEV_END, d["notices"], None, prep["events"], draws=3)
    assert m["priced"] == 24 and m["control_other_coins"]["draws"] == 3 and m["control_same_coin_earlier"]["placebos"] > 0
    v = fd.passes(m, development=True)
    assert set(v["conditions"]) == {"at_least_20_events", "mean_net_above_0_t_at_least_2", "above_other_coins_mean_plus_2sd",
                                    "above_same_coin_earlier_mean", "late_above_0", "double_cost_above_0", "mc95_dd_under_0.25",
                                    "max_dd_under_0.15"}
    assert v["pass"] == all(v["conditions"].values())


def test_development_reads_nothing_of_the_holdout(tmp_path):
    d = market()
    a = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    edge = pd.Timestamp(fd.DEV_END) + fd.SPILL
    d2 = dict(d)
    d2["opens"] = lambda s: opens(s).where(opens(s).index <= edge, opens(s) * 4.0)
    for k in ("P", "Q", "F"):
        x = d[k].copy()
        x.loc[x.index > pd.Timestamp(fd.DEV_END)] *= 2.0
        d2[k] = x
    b = fd.run(load=lambda: d2, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert a["development"] == b["development"] and a["holdout_status"] == "locked"


def test_the_holdout_is_refused_after_a_failed_development_and_opens_once_after_a_pass(tmp_path, monkeypatch):
    d = market()
    opened = tmp_path / "opened.txt"
    fail = lambda m, development: {"conditions": {}, "pass": False, "dsr": 0.0, "dsr_trials": 1, "firm_dsr_gate_met": False}
    monkeypatch.setattr(fd, "passes", fail)
    r = fd.run(open_holdout=True, load=lambda: d, reports=tmp_path, opened=opened, draws=2)
    assert r["holdout_status"].startswith("refused") and not opened.exists() and "holdout" not in r
    seen = {}
    real = fd.measure

    def spy(*a, **k):
        if a[2] == fd.HOLD_START:
            seen["first"] = opened.exists()
        return real(*a, **k)

    monkeypatch.setattr(fd, "measure", spy)
    monkeypatch.setattr(fd, "passes", lambda m, development: {**fail(m, development), "pass": True})
    r = fd.run(open_holdout=True, load=lambda: d, reports=tmp_path, opened=opened, draws=2)
    assert r["holdout_status"] == "opened" and seen["first"] and (tmp_path / "futures_delist_holdout.json").exists()
    assert r["holdout"]["priced"] == 4 and r["holdout"]["book"]["scale_to_10pct_vol"] == r["development"]["book"]["scale_to_10pct_vol"]
    again = fd.run(open_holdout=True, load=lambda: d, reports=tmp_path, opened=opened, draws=2)
    assert "opened before" in again["holdout_status"] and "holdout" not in again
    assert opened.read_text().split().count("futures_delist") == 1


def test_fetch_asks_both_catalogs_and_only_the_registered_bodies(tmp_path, monkeypatch):
    pages = {161: [{"title": "Binance Futures Will Delist USDⓈ-M C01USDT Perpetual Contract", "releaseDate": MS("2023-01-05"), "code": "x1"},
                   {"title": "Binance Will Delist ABC on 2023-01-10", "releaseDate": MS("2023-01-04"), "code": "x2"}],
             49: [{"title": "Some news", "releaseDate": MS("2023-01-03"), "code": "x3"}]}
    monkeypatch.setattr(fd, "ROWS", tmp_path / "rows.json")
    asked = []
    monkeypatch.setattr(fd, "load_data", lambda: (_ for _ in ()).throw(RuntimeError("stop after the titles and bodies")))
    with pytest.raises(RuntimeError):
        fd.fetch(get_page=lambda c, p: {"articles": pages[c] if p == 1 else []}, detail=lambda code: asked.append(code) or "")
    rows = json.loads((tmp_path / "rows.json").read_text(encoding="utf-8"))
    assert sorted(r["catalog"] for r in rows) == [49, 161, 161] and asked == ["x1"]


def test_the_cli_takes_the_queues_reading_name(monkeypatch):
    seen = {}
    monkeypatch.setattr(fd, "run", lambda open_holdout=False: seen.setdefault("open", open_holdout))
    fd.main(["run", "--open-holdout", "futures_delist"])
    assert seen["open"] is True


# ------------------------------------------------------------------------------------------------ amendment 2026-11-21: real article bodies
FIXTURES = Path(__file__).parent / "fixtures" / "futures_delist"


def fixture(name):
    d = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return d["row"], d["body"]


@pytest.mark.parametrize("name,want", [
    ("anc_2022_am_split_nodes", {"ANCUSDT": "2022-05-13 04:00"}),                  # the time is its own text node, in AM form
    ("stpt_2024_two_times_one_sentence", {"STPTUSDT": "2024-05-13 09:00", "SNTUSDT": "2024-05-13 09:00", "MBLUSDT": "2024-05-13 09:00",
                                          "RADUSDT": "2024-05-14 09:00", "CVXUSDT": "2024-05-14 09:00"}),   # not the tier update, not 08:30
    ("slerf_2025_list_with_coin_m", {"SLERFUSDT": "2025-10-20 09:00"}),             # the settlement list, not the COIN-M line or tier times
    ("aergo_2026_list_and_order_stop_list", {"AERGOUSDT": "2026-07-24 06:30"}),     # not the 06:00 order-stop list below it
])
def test_real_bodies_give_their_settlement_times(name, want):
    row, body = fixture(name)
    status, tickers = fd.parse_title(row["title"])
    assert status == "event" and tickers == list(want)
    assert fd.delist_times(fd.body_blocks(body), tickers) == {k: pd.Timestamp(v) for k, v in want.items()}


def test_a_paragraph_split_across_text_nodes_is_one_block_and_pm_is_afternoon():
    row, body = fixture("anc_2022_am_split_nodes")
    assert any("delist this contract at 2022-05-13 04:00 AM (UTC)" in b for b in fd.body_blocks(body))
    assert fd.times_in("at 2023-01-05 04:30 PM (UTC)") == [pd.Timestamp("2023-01-05 16:30")]
    assert fd.times_in("at 2023-01-05 12:00 AM (UTC)") == [pd.Timestamp("2023-01-05 00:00")]


def test_a_multiple_notice_takes_its_usdt_tickers_from_the_settlement_list():
    body = body_json("Binance Futures will close all positions and conduct an automatic settlement on the following perpetual contract(s) as below:",
                     "2025-11-21 09:00 (UTC): USDⓈ-M C01USDT, 1000C02USDT and C03USDT Perpetual Contracts",
                     "2025-11-21 10:00 (UTC): COIN-M C04USD Perpetual Contract",
                     "The contract(s) will be delisted after the settlement is complete.",
                     "Users are not allowed to open new positions for the aforementioned contract(s) as below:",
                     "2025-11-21 08:30 (UTC): USDⓈ-M C01USDT, 1000C02USDT and C03USDT Perpetual Contracts")
    blocks = fd.body_blocks(body)
    assert fd.body_tickers(blocks) == ["C01USDT", "1000C02USDT", "C03USDT"]
    rows = [{"title": "Binance Futures Will Delist Multiple USDⓈ-M Perpetual Contracts (2025-11-21)", "release_ms": MS("2025-11-18 04:00"),
             "code": "m", "catalog": 161}]
    ev, info = fd.notice_events(rows, lambda c: body, ["C01USDT", "C02USDT", "1000C02USDT", "C03USDT"])
    assert list(ev["sym"]) == ["1000C02USDT", "C01USDT", "C03USDT"] and (ev["delist_at"] == pd.Timestamp("2025-11-21 09:00")).all()
    ev, info = fd.notice_events(rows, lambda c: body_json("Nothing here."), ["C01USDT"])
    assert ev.empty and info["tally"]["no_ticker"] == 1


# ------------------------------------------------------------------------------------------------ 2026-11-21: the fundingRate archive for missing legs
import io
import urllib.error
import zipfile

from apex import cap_switch
from apex.shock_cross import hourly_funding


def funding_zip(rows, header=True):
    text = ("calc_time,funding_interval_hours,last_funding_rate\n" if header else "") + "".join(f"{MS(t) + 4},8,{r}\n" for t, r in rows)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X-fundingRate.csv", text)
    return buf.getvalue()


SETTLE = [("2022-05-10 00:00", 1e-4), ("2022-05-10 08:00", -2e-4), ("2022-05-10 16:00", 3e-4), ("2022-05-11 00:00", 5e-5)]


def test_an_archive_month_is_parsed_as_funding_raw_is_built_and_a_404_says_the_archive_has_none(tmp_path):
    asked = []

    def get(url):
        asked.append(url)
        if "2022-06" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return funding_zip(SETTLE)

    assert fd.fetch_funding_month("C05USDT", "2022-05", get, tmp_path) == "done"
    assert fd.fetch_funding_month("C05USDT", "2022-06", get, tmp_path) == "none"
    assert fd.fetch_funding_month("C05USDT", "2022-05", get, tmp_path) == "kept" and len(asked) == 2
    assert asked[0] == cap_switch.URL.format(s="C05USDT", m="2022-05")
    assert fd.archive_months("C05USDT", tmp_path) == {"2022-05": 4, "2022-06": 0}
    want = cap_switch.parse_csv(zipfile.ZipFile(io.BytesIO(funding_zip(SETTLE))).read("X-fundingRate.csv"))
    got = fd._raw_reader(tmp_path / "none", tmp_path)("C05USDT")
    assert list(got.to_numpy()) == list(want["rate"]) and list(got.index) == list(want["t"])        # same parser, same units and sign
    # the same settlements already in data/funding_raw (cap_switch's file) are kept once, and give the same hourly charge
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    want.iloc[:2].to_parquet(raw_dir / "C05USDT.parquet", index=False)
    both = fd._raw_reader(raw_dir, tmp_path)("C05USDT")
    assert len(both) == 4 and both.equals(got)
    hours = pd.date_range("2022-05-09 20:00", "2022-05-10 23:00", freq="h")
    pd.testing.assert_series_equal(hourly_funding(both, None, hours), hourly_funding(_series(want), None, hours))
    assert hourly_funding(both, None, hours)[pd.Timestamp("2022-05-10 07:00")] == pytest.approx(-2e-4)   # the 08:00 print ends the 07:00 bar
    assert fd._raw_reader(tmp_path / "none", tmp_path / "none")("C05USDT") is None


def _series(d):
    return pd.Series(d["rate"].to_numpy(float), index=pd.to_datetime(d["t"]))


def test_a_short_receives_the_archive_rate_as_it_receives_funding_raws():
    d = market()
    entry, exit_ = pd.Timestamp("2022-05-10 01:00"), pd.Timestamp("2022-05-10 20:00")
    rec = _series(cap_switch.parse_csv(zipfile.ZipFile(io.BytesIO(funding_zip(SETTLE))).read("X-fundingRate.csv")))
    btc = pd.Series([0.0, 0.0], index=[pd.Timestamp("2022-05-09"), pd.Timestamp("2022-05-12")])
    eng = fd.Engine(dict(d, raw=lambda s: rec if s == "C05USDT" else btc))
    w = eng.sizing("C05USDT", entry)[0]
    assert eng.trade("C05USDT", entry, exit_)["funding"] == pytest.approx(w * (-2e-4 + 3e-4))     # 08:00 and 16:00, received by the short


def test_legs_without_funding_are_named_with_what_the_archive_gave_and_the_archive_closes_the_gap(tmp_path, capsys):
    d = market()
    d["F"] = d["F"].drop(columns=["C03USDT", "C07USDT"])                      # two coins with no day sums and no settlement record
    months = {"C03USDT": {}, "C07USDT": {}}
    d["funding_months"] = lambda s: months.get(s, {})
    r = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"].startswith("refused") and "C03USDT" in r["status"] and "C07USDT" in r["status"] and "development" not in r
    assert "'not fetched'" in r["status"] or "not fetched" in r["status"]
    assert "leg without funding" in capsys.readouterr().out
    assert "lack a record for some bar" in (tmp_path / "futures_delist_count.txt").read_text()
    full = pd.Series(1e-4, index=pd.date_range("2021-06-01", "2026-10-31", freq="8h"))   # the archive's settlements for both
    d["raw"] = lambda s: full if s in ("C03USDT", "C07USDT") else None
    r = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"] == "development run" and r["development"]["funding"]["legs_without_funding"] == 0


def test_fetch_asks_the_funding_archive_for_the_same_symbol_months_as_the_bars(tmp_path, monkeypatch):
    from apex import listing_long as ll
    d = market(n_dev=3, n_hold=0)
    monkeypatch.setattr(fd, "ROWS", tmp_path / "rows.json")
    monkeypatch.setattr(fd, "load_data", lambda: d)
    bars, fund = [], []
    monkeypatch.setattr(ll, "fetch_month", lambda kind, sym, m, **kw: bars.append((sym, m)) or "done")
    monkeypatch.setattr(fd, "fetch_funding_month", lambda sym, m, get=None: fund.append((sym, m)) or "done")
    out = fd.fetch(get_page=lambda c, p: {"articles": []}, detail=lambda code: "", threads=2)
    assert sorted(bars) == sorted(fund) and ("BTCUSDT", "2022-04") in fund and ("C00USDT", "2022-04") in fund
    assert out["funding"] == {"done": len(fund)}


def test_the_proposed_zero_rule_is_off_and_when_on_charges_zero_only_inside_months_the_archive_lists(monkeypatch):
    assert fd.ZERO_WHEN_ARCHIVE_LISTS_NONE is False
    d = market()
    d["F"] = d["F"].drop(columns=["C05USDT"])
    rec = pd.Series([1e-4], index=[pd.Timestamp("2023-05-01 00:00")])               # the record ends before the hold
    d["raw"] = lambda s: rec if s == "C05USDT" else None
    d["funding_months"] = lambda s: {"2023-05": 93} if s == "C05USDT" else {}
    labels = pd.date_range("2023-05-31 20:00", "2023-06-01 03:00", freq="h")
    assert fd.Engine(d).funding("C05USDT", labels).isna().all()                      # off: missing, so the refusal still counts it
    legs, miss, which = fd.funding_gaps(fd.prepare(d), fd.DEV_START, fd.DEV_END)
    assert [w["sym"] for w in which] == ["C05USDT"] and which[0]["closed_by_the_proposed_zero_rule"] is False   # its hold is in 2022-09
    monkeypatch.setattr(fd, "ZERO_WHEN_ARCHIVE_LISTS_NONE", True)
    f = fd.Engine(d).funding("C05USDT", labels)
    assert (f[labels < pd.Timestamp("2023-06-01")] == 0).all()                      # May: the archive's file lists settlements, none here
    assert f[labels >= pd.Timestamp("2023-06-01")].isna().all()                      # June: no file, so still missing


# ------------------------------------------------------------------------------------------------ amendment 2026-11-21: events with no funding anywhere
def unfunded(market_data, syms, archive=0):
    """Remove every funding source for `syms`: no day sums, no settlement record, and the archive fetched with no file (0) for each month."""
    d = dict(market_data)
    d["F"] = d["F"].drop(columns=list(syms))
    d["raw"] = lambda s: None
    d["funding_months"] = lambda s: (lambda m: m)({str(m): archive for m in pd.period_range("2021-06", "2026-10", freq="M")}) if s in syms else {}
    return d


def test_an_event_with_no_funding_anywhere_is_dropped_listed_and_left_out_of_the_book_and_controls(tmp_path):
    d = unfunded(market(), ["C03USDT", "C07USDT"])
    prep = fd.prepare(d)
    assert [x["sym"] for x in prep["dropped_no_funding"]] == ["C03USDT", "C07USDT"] and prep["left_out"]["no_funding_anywhere"] == 2
    assert "C03USDT" not in set(prep["eligible"]["sym"]) and fd._gap_refusal(prep, fd.DEV_START, fd.DEV_END) is None
    r = fd.run(load=lambda: d, reports=tmp_path, opened=tmp_path / "o.txt", draws=2)
    assert r["status"] == "development run" and r["development"]["priced"] == 22
    assert [x["sym"] for x in r["dropped_no_funding"]] == ["C03USDT", "C07USDT"]
    assert not {"C03USDT", "C07USDT"} & {x["sym"] for x in r["development"]["events_list"]}
    assert r["development"]["control_same_coin_earlier"]["events"] <= 22                   # controls are drawn per kept event only
    assert "dropped, no funding record anywhere" in (tmp_path / "futures_delist_count.txt").read_text()


def test_a_partial_gap_or_an_unfetched_month_is_not_dropped_and_still_counts_toward_the_refusal(tmp_path):
    base = market()
    part = unfunded(base, ["C03USDT", "C07USDT"])
    e = fd.prepare(base)["eligible"].set_index("sym")
    mid = e.loc["C03USDT", "entry"] + 10 * HOUR
    one = pd.Series([1e-4], index=[mid])                                                   # one settlement inside the hold: a partial record
    part["raw"] = lambda s: one if s == "C03USDT" else None
    prep = fd.prepare(part)
    assert [x["sym"] for x in prep["dropped_no_funding"]] == ["C07USDT"]                   # C03 has a record for some bars, so it stays
    legs, miss, which = fd.funding_gaps(prep, fd.DEV_START, fd.DEV_END)
    assert [w["sym"] for w in which] == ["C03USDT"] and 0 < which[0]["bars_missing"] < which[0]["bars"]
    assert fd._gap_refusal(prep, fd.DEV_START, fd.DEV_END) is not None                      # 1 of 46 legs is over 2 %: still refused
    unknown = unfunded(base, ["C03USDT"], archive="not fetched")
    unknown["funding_months"] = lambda s: {}                                                 # never fetched: not proof of no funding
    prep = fd.prepare(unknown)
    assert prep["dropped_no_funding"] == [] and fd._gap_refusal(prep, fd.DEV_START, fd.DEV_END) is not None
    assert fd.ZERO_WHEN_ARCHIVE_LISTS_NONE is False
