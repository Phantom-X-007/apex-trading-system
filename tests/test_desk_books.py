"""The desk's daily paper strategies: the holding band, one decision a day at live prices, and returns that charge cost and funding. No network, no real state."""
import numpy as np
import pandas as pd
import pytest

from apex import desk_books as db
from apex import tape_lab as tl

COINS = [f"C{i:02d}" for i in range(20)]
DAY = pd.Timestamp("2026-11-12")


def _panel(hours=30, funding=0.0):
    idx = pd.date_range(DAY - pd.Timedelta(hours=hours), periods=hours + 30, freq="h")
    frame = lambda v: pd.DataFrame(v, index=idx, columns=COINS)
    return {"mid_close": frame(100.0), "ntl": frame(1e6), "spread_bp": frame(1.0), "funding": frame(funding), "skill_flow": frame(0.0)}


def _sig(order):
    """A signal that ranks the coins in the given order, lowest first."""
    return lambda row, p: {b: pd.Series(np.arange(len(order), dtype=float), index=order) for b in db.BOOKS}


def test_a_coin_enters_in_the_top_fifth_and_stays_until_it_leaves_the_top_two_fifths():
    s = pd.Series(np.arange(20, dtype=float), index=COINS)
    w = db.target(s, {})
    assert sorted(c for c, v in w.items() if v > 0) == COINS[16:] and sorted(c for c, v in w.items() if v < 0) == COINS[:4]
    assert sum(abs(v) for v in w.values()) == pytest.approx(1.0) and sum(w.values()) == pytest.approx(0.0)
    moved = s.copy()
    moved["C19"], moved["C12"] = 12.5, 19.5                   # C19 slips to the 60 % band, C12 jumps to the top
    w2 = db.target(moved, w)
    assert w2["C19"] > 0 and w2["C12"] > 0 and len([v for v in w2.values() if v > 0]) == 5       # kept, not sold at the edge
    moved["C19"] = 5.5
    assert "C19" not in db.target(moved, w)                   # out once it leaves the top two fifths
    assert db.target(s.iloc[:tl.MIN_COINS - 1], {}) == {}


def test_one_decision_a_day_marks_yesterday_at_live_prices_less_cost_and_funding(tmp_path):
    p = _panel(funding=0.0001)
    px = {c: 100.0 for c in COINS}
    r = db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: dict(px), _sig(COINS))
    assert r["status"] == "ok" and r["held"]["whale_follow"] == 8
    assert db.decide(tmp_path, DAY + pd.Timedelta(hours=1), p, lambda: dict(px), _sig(COINS))["status"] == "decided today"
    first = [j for j in db.journal(tmp_path) if j["book"] == "whale_follow"][0]
    assert first["cost"] == pytest.approx(7e-4) and first["net"] == pytest.approx(-7e-4) and not first["scored"]      # the build pays its cost and is not a scored day
    px2 = {c: 100.0 for c in COINS}
    for c in COINS[16:]:
        px2[c] = 102.0                                         # every long up 2 %
    db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: dict(px2), _sig(COINS))
    second = [j for j in db.journal(tmp_path) if j["book"] == "whale_follow"][1]
    assert second["gross"] == pytest.approx(0.01) and second["cost"] == pytest.approx(0.0) and second["scored"]
    assert second["funding"] == pytest.approx(0.0)             # half long and half short at one rate nets to nothing
    assert second["equity"] == pytest.approx((1 - 7e-4) * 1.01)
    s = {r["book"]: r for r in db.summary(tmp_path)}
    assert s["whale_follow"]["days"] == 1 and s["whale_follow"]["verdict"] == "COLLECTING" and s["whale_follow"]["held"] == 8
    assert "whale_follow +0.93%" in db.status_line(tmp_path) and "First look at 28 days" in db.status_line(tmp_path)
    row = next(l for l in db.table(tmp_path).splitlines() if l.startswith("whale_follow"))
    assert "+0.93%" in row and "+0.00" not in row and "COLLECTING" in row       # one scored day: the t column is blank, not a zero


def test_funding_is_charged_to_the_side_that_pays(tmp_path):
    p = _panel()
    p["funding"][COINS[16:]] = 0.0002                          # only the longs' coins carry a rate
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: dict(px), _sig(COINS))
    db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: dict(px), _sig(COINS))
    j = [x for x in db.journal(tmp_path) if x["book"] == "learner_day"][1]
    assert j["funding"] == pytest.approx(0.5 * 0.0002 * 24) and j["net"] == pytest.approx(-0.5 * 0.0002 * 24)


def test_no_decision_late_in_the_day_before_the_tape_has_the_hour_or_without_a_reading(tmp_path):
    p = _panel()
    px = lambda: {c: 100.0 for c in COINS}
    assert db.decide(tmp_path, DAY + pd.Timedelta(hours=db.LAST_HOUR), p, px, _sig(COINS))["status"] == "past the hour for today"
    short = {k: v[v.index < DAY - pd.Timedelta(hours=2)] for k, v in p.items()}
    assert db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), short, px, _sig(COINS))["status"] == "waiting for the 23:00 hour"
    assert db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, px, lambda row, p: {})["status"] == "no reading for today"
    assert db.journal(tmp_path) == [] and db.status_line(tmp_path) == ""


def test_signals_fall_back_an_hour_when_the_recorder_missed_one_and_blend_needs_three(tmp_path, monkeypatch):
    p = _panel()
    row = DAY - pd.Timedelta(hours=1)
    p["ntl"].loc[row] = 0.0                                    # the 23:00 hour is a gap
    flow = pd.Series(np.arange(20, dtype=float), index=COINS)
    p["skill_flow"].loc[row - pd.Timedelta(hours=1)] = flow
    monkeypatch.setattr(db, "FLOW_MIN", 1)
    s = db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k")
    assert s["informed_flow"].idxmax() == "C19" and "desk_blend" not in s and "whale_follow" not in s      # one signal is not a blend
    s = db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k", tmp_path / "f", tmp_path / "lc")
    assert "twap_abort" not in s and "informed_flow" in s       # no lifecycle poll in the given state: the real one is not read
    p["ntl"].loc[row - pd.Timedelta(hours=2):row] = 0.0
    assert db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k") == {}


def test_the_price_model_book_reads_the_newest_forecast_and_joins_the_wallets_only_where_both_speak(tmp_path, monkeypatch):
    p = _panel()
    row = DAY - pd.Timedelta(hours=1)
    made = row - pd.Timedelta(hours=3)                         # the 20:00 forecast, carried to the 23:00 reading
    d = tmp_path / "k" / "preds" / str(made.date())
    d.mkdir(parents=True)
    pd.DataFrame({"coin": COINS, "k4": 0.0, "k24": np.arange(20, dtype=float), "written": made}).to_parquet(d / f"{made.hour:02d}.parquet")
    s = db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k")
    assert s["kronos_day"].idxmax() == "C19" and "kronos_whale" not in s and "gbm_day" not in s          # no wallets read, no learner: no joint book
    held = pd.Series(np.arange(20, dtype=float)[::-1], index=COINS)
    monkeypatch.setattr(db.wallet_book, "signals", lambda idx, state: {"ranked_pos": pd.DataFrame([held], index=[row])})
    monkeypatch.setattr(db.wallet_book, "snap_path", lambda state, t: tmp_path / "snap.parquet")
    pd.DataFrame({"wallet": ["a"], "cohort": ["ranked"], "av": [1e5], "coin": ["C00"], "szi": [1.0], "value": [1e4]}).to_parquet(tmp_path / "snap.parquet")
    s = db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k")
    assert s["kronos_whale"].abs().max() == pytest.approx(0.0) and len(s["kronos_whale"]) == 20           # opposite ranks cancel on every coin
    stale = tmp_path / "k2" / "preds" / str(made.date())
    stale.mkdir(parents=True)
    pd.DataFrame({"coin": COINS, "k4": 0.0, "k24": 1.0, "written": made}).to_parquet(stale / f"{made.hour - 4:02d}.parquet")
    assert "kronos_day" not in db.signals(row, p, tmp_path / "w", tmp_path / "l", tmp_path / "t", tmp_path / "k2")   # a forecast 7 hours old is not carried


def test_breadth_counts_wallets_not_dollars(monkeypatch):
    monkeypatch.setattr(db.wallet_book, "MIN_HOLDERS", 2)
    d = pd.DataFrame({"wallet": ["a", "b", "c", "d", "a"], "cohort": ["ranked"] * 5, "av": [1e5] * 5, "coin": ["BTC", "BTC", "BTC", "", "ETH"], "szi": [1.0, 0.1, -50.0, 0.0, 1.0]})
    b = db.breadth(d)
    assert b["BTC"] == pytest.approx((2 - 1) / 4) and "ETH" not in b      # two long and one short of four wallets read; one holder is too few


@pytest.mark.parametrize("bad_mid", [None, 0.0, float("nan"), float("inf")])
def test_a_missing_or_invalid_mid_never_drops_a_leg_or_writes_a_decision(tmp_path, bad_mid):
    p = _panel()
    px = {c: 100.0 for c in COINS}
    if bad_mid is None:
        px.pop("C19")
    else:
        px["C19"] = bad_mid
    result = db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: px, _sig(COINS))
    assert result["status"] == "missing or invalid mids"
    assert result["coins"] == ["C19"]
    assert db.journal(tmp_path) == []


def test_a_missing_mid_for_a_held_leg_with_no_tape_close_blocks_its_unpriced_exit(tmp_path):
    p = _panel()
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: px, _sig(COINS))
    before = (tmp_path / "journal.jsonl").read_bytes()
    px.pop("C19")
    p["mid_close"]["C19"] = np.nan                             # no recorded close either: the exit has no price at all
    result = db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: px, lambda row, p: {"whale_follow": pd.Series(dtype=float)})
    assert result["status"] == "missing or invalid mids" and result["coins"] == ["C19"]
    assert (tmp_path / "journal.jsonl").read_bytes() == before


def test_a_held_coin_gone_from_all_mids_is_closed_at_its_last_tape_close(tmp_path):
    """Delisted or renamed: absent from allMids for good. Closed at the last recorded close with the normal cost, and journalled."""
    p = _panel()
    longer = pd.date_range(p["mid_close"].index[0], DAY + pd.Timedelta(days=3), freq="h")
    p = {k: v.reindex(longer).ffill() for k, v in p.items()}   # room for a third decision
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: dict(px), _sig(COINS))
    now = DAY + pd.Timedelta(days=1, minutes=6)
    p["mid_close"].loc[DAY + pd.Timedelta(hours=10), "C19"] = 90.0
    p["mid_close"].loc[DAY + pd.Timedelta(hours=11):, "C19"] = np.nan      # the tape stopped at the delisting
    p["mid_close"].loc[now + pd.Timedelta(hours=1), "C19"] = 500.0         # after the decision: never read
    px.pop("C19")
    order = [c for c in COINS if c != "C19"]                   # the venue no longer lists it, so no book signals it
    r = db.decide(tmp_path, now, p, lambda: dict(px), _sig(order))
    assert r["status"] == "ok"
    j = [x for x in db.journal(tmp_path) if x["book"] == "whale_follow"][-1]
    assert j["closed_unpriced"] == ["C19"] and "C19" not in j["weights"]
    assert j["gross"] == pytest.approx(0.125 * (90.0 / 100.0 - 1))       # one of four longs at 0.5 / 4, marked at the last close
    assert j["cost"] > 0 and j["scored"]
    again = db.decide(tmp_path, now + pd.Timedelta(days=1), p, lambda: dict(px), _sig(order))
    assert again["status"] == "ok"                             # not held any more: no book is blocked by it again
    assert "closed_unpriced" not in [x for x in db.journal(tmp_path) if x["book"] == "whale_follow"][-1]


def test_a_coin_gone_from_all_mids_still_blocks_while_a_book_wants_it(tmp_path):
    p = _panel()
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: dict(px), _sig(COINS))
    before = (tmp_path / "journal.jsonl").read_bytes()
    px.pop("C19")
    r = db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: dict(px), _sig(COINS))
    assert r["status"] == "missing or invalid mids" and r["coins"] == ["C19"]
    assert (tmp_path / "journal.jsonl").read_bytes() == before


def test_reported_total_includes_the_initial_build_cost(tmp_path):
    p = _panel()
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: px, _sig(COINS))
    db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: px, _sig(COINS))
    row = next(r for r in db.summary(tmp_path) if r["book"] == "whale_follow")
    last = [j for j in db.journal(tmp_path) if j["book"] == "whale_follow"][-1]
    assert row["total"] == pytest.approx(last["equity"] - 1)
    assert row["total"] == pytest.approx(-7e-4)


@pytest.mark.parametrize("gap", ["coin", "hour", "rate"])
def test_missing_funding_is_estimated_and_counted_not_a_stall(tmp_path, gap):
    p = _panel(funding=0.0001)
    px = {c: 100.0 for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: px, _sig(COINS))
    before = (tmp_path / "journal.jsonl").read_bytes()
    if gap == "coin":
        p["funding"] = p["funding"].drop(columns="C19")
    elif gap == "hour":
        p["funding"] = p["funding"].drop(index=DAY + pd.Timedelta(hours=3))
    else:
        p["funding"].loc[DAY + pd.Timedelta(hours=3), "C19"] = np.nan
    result = db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, lambda: px, _sig(COINS))
    assert result["status"] == "ok"                            # section 56: a gap the window can never fill no longer blocks every book for good
    j = [x for x in db.journal(tmp_path) if x["book"] == "whale_follow"][-1]
    assert j["funding_estimated_h"] == (24 if gap == "coin" else 1 if gap == "rate" else 8)
    if gap != "coin":                                          # a missing hour is charged the coin's mean rate, so half long half short at one rate nets to 0
        assert j["funding"] == pytest.approx(0.0, abs=1e-12)
    assert (tmp_path / "journal.jsonl").read_bytes() != before

def test_unavailable_abort_source_does_not_close_or_score_and_can_retry_same_day(tmp_path):
    p = _panel()
    mids = lambda: {c: 100. for c in COINS}
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, mids, _sig(COINS))
    prior = [j for j in db.journal(tmp_path) if j['book'] == 'twap_abort'][-1]
    missing = lambda row, data: {k:v for k,v in _sig(COINS)(row,data).items() if k != 'twap_abort'}
    db.decide(tmp_path, DAY + pd.Timedelta(days=1, minutes=6), p, mids, missing)
    assert [j for j in db.journal(tmp_path) if j['book'] == 'twap_abort'] == [prior]
    r = db.decide(tmp_path, DAY + pd.Timedelta(days=1, hours=1), p, mids, _sig(COINS))
    assert list(r['held']) == ['twap_abort']
    assert len([j for j in db.journal(tmp_path) if j['book'] == 'whale_follow']) == 2
    assert len([j for j in db.journal(tmp_path) if j['book'] == 'twap_abort']) == 2


def test_verdict_statistic_includes_initial_build_cost(tmp_path):
    import json
    rows = [{"book": "whale_follow", "day": "2026-11-11", "scored": False, "net": -0.0007, "cost": 0.0007, "equity": 0.9993, "weights": {"BTC": 0.5}}]
    eq = 0.9993
    for i in range(28):
        eq *= 1.001
        rows.append({"book": "whale_follow", "day": str((pd.Timestamp("2026-11-12") + pd.Timedelta(days=i)).date()), "scored": True, "net": 0.001, "cost": 0., "equity": eq, "weights": {"BTC": 0.5}})
    (tmp_path / "journal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    result = next(r for r in db.summary(tmp_path) if r["book"] == "whale_follow")
    assert result["days"] == 28
    assert result["look_t"] == pytest.approx(38.96003996)


def test_abort_book_values_abandoned_units_at_the_actual_decision_mid(tmp_path):
    p = _panel()
    px = {c: 100.0 for c in COINS}
    px["C19"] = 0.01
    db.decide(tmp_path, DAY + pd.Timedelta(minutes=6), p, lambda: px, _sig(COINS))
    rows = {r["book"]: r for r in db.journal(tmp_path)}
    # Its abandoned-unit/volume score is highest, but its decision-dollar value
    # belongs in the bottom fifth. Other books keep their registered signals.
    assert rows["twap_abort"]["weights"]["C19"] < 0
    assert rows["whale_follow"]["weights"]["C19"] > 0
