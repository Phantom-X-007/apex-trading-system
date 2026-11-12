from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_outcomes as o

NOW = pd.Timestamp("2026-11-10 12:00")   # a Tuesday


def row(outcome=1, perp="xyz:GOLD", K=4000.0, px=4000.0, bid=0.48, ask=0.52, hours=24, bid_usd=500.0, ask_usd=500.0):
    return {"outcome": outcome, "perp": perp, "K": K, "px": px, "bid": bid, "ask": ask, "expiry": NOW + pd.Timedelta(hours=hours), "bid_usd": bid_usd, "ask_usd": ask_usd}


def test_contract_reads_both_forms_and_leaves_out_others():
    a = o.contract("template:binaryPrice", "perp:xyz:CL|priceDescription:mark|seconds:60|threshold:90.085|time:20261107-2200")
    assert a == {"perp": "xyz:CL", "K": 90.085, "expiry": pd.Timestamp("2026-11-07 22:00")}
    b = o.contract("Recurring", "class:priceBinary|underlying:ETH|expiry:20261107-0600|targetPrice:2225|period:1d")
    assert b == {"perp": "ETH", "K": 2225.0, "expiry": pd.Timestamp("2026-11-07 06:00")}
    assert o.contract("template:sportsContestWinner", "competition:NBA") is None
    assert o.contract("template:priceTouch", "perp:xyz:CL|target:105|time:20261201-0000") is None
    assert o.contract("Recurring", "index:1") is None
    assert o.contract("template:binaryPrice", "perp:BTC") is None


def test_touch_reads_best_prices_and_empty_sides():
    b = {"levels": [[{"px": "0.4", "sz": "100"}, {"px": "0.3", "sz": "9"}], [{"px": "0.6", "sz": "50"}]]}
    assert o.touch(b) == {"bid": 0.4, "ask": 0.6, "bid_usd": pytest.approx(40.0), "ask_usd": pytest.approx(30.0)}
    e = o.touch({"levels": [[], []]})
    assert np.isnan(e["bid"]) and e["ask_usd"] == 0


def test_session_marks_shut_hours():
    t = pd.DatetimeIndex(["2026-11-06 20:00", "2026-11-06 21:00", "2026-11-07 12:00", "2026-11-08 21:00", "2026-11-08 22:00", "2026-11-10 12:00"])
    assert o.session(t).tolist() == [False, True, True, True, False, False]


def test_bucket_variance_keeps_sessions_apart():
    idx = pd.date_range("2026-09-01", periods=24 * 45, freq="h")
    rng = np.random.default_rng(1)
    shut = o.session(idx)
    r = rng.normal(0, 1, len(idx)) * np.where(shut, 0.001, 0.01)
    s, op = o.bucket_variance(pd.Series(100 * np.exp(np.cumsum(r)), index=idx))
    assert op > 30 * s


def test_expected_variance_counts_each_hour_at_its_session_and_parts_of_hours():
    assert o.expected_variance(NOW, NOW + pd.Timedelta(hours=2), 1.0, 4.0) == pytest.approx(8.0)
    fri = pd.Timestamp("2026-11-06 20:00")
    assert o.expected_variance(fri, fri + pd.Timedelta(hours=2), 1.0, 4.0) == pytest.approx(4.0 + 1.0)
    assert o.expected_variance(NOW + pd.Timedelta(minutes=30), NOW + pd.Timedelta(hours=2), 0.0, 4.0) == pytest.approx(6.0)
    assert o.expected_variance(NOW, NOW - pd.Timedelta(hours=1), 1.0, 1.0) == 0


def test_fair_yes_shape():
    assert o.fair_yes(100.0, 100.0, 0.0001) == pytest.approx(0.5, abs=0.01)
    assert o.fair_yes(110.0, 100.0, 0.0001) > 0.99
    assert o.fair_yes(90.0, 100.0, 0.0001) < 0.01
    assert o.fair_yes(101.0, 100.0, 0.0) == 1.0 and o.fair_yes(99.0, 100.0, 0.0) == 0.0
    assert o.fair_yes(105.0, 100.0, 0.01) < o.fair_yes(105.0, 100.0, 0.001)


def cand(*rows, v=(1e-6, 1e-4)):
    d = pd.DataFrame(rows)
    return o.candidates(d, NOW, {"xyz:GOLD": v})


def test_candidates_buy_yes_when_cheap_and_no_when_rich():
    cheap = cand(row(px=4100.0, bid=0.40, ask=0.44))       # about 0.98 fair at this variance
    assert cheap.iloc[0]["side"] == "yes" and cheap.iloc[0]["cost"] == 0.44
    rich = cand(row(px=3900.0, bid=0.40, ask=0.44))
    assert rich.iloc[0]["side"] == "no" and rich.iloc[0]["cost"] == pytest.approx(0.60)


def test_candidates_need_a_real_market_time_depth_and_edge():
    assert len(cand(row(px=4100.0, bid=0.30, ask=0.44))) == 0                      # spread over 8 cents
    assert len(cand(row(px=4100.0, bid=0.40, ask=0.44, hours=1))) == 0
    assert len(cand(row(px=4100.0, bid=0.40, ask=0.44, hours=169))) == 0
    assert len(cand(row(px=4100.0, bid=0.40, ask=0.44, ask_usd=99.0))) == 0
    assert len(cand(row(px=3900.0, bid=0.40, ask=0.44, bid_usd=99.0))) == 0
    assert len(cand(row(px=4000.0, bid=0.48, ask=0.52))) == 0                      # the model is inside the market
    assert len(cand(row(perp="BTC", px=4100.0, bid=0.40, ask=0.44))) == 0          # no variance for it
    assert len(cand(row(px=float("nan"), bid=0.40, ask=0.44))) == 0


def test_candidates_at_a_weekend_use_the_shut_variance():
    sat = pd.Timestamp("2026-11-07 06:00")
    r = {**row(px=4020.0, K=4000.0, bid=0.60, ask=0.64), "expiry": sat + pd.Timedelta(hours=12)}
    calm = o.candidates(pd.DataFrame([r]), sat, {"xyz:GOLD": (1e-8, 1e-3)})
    assert calm.iloc[0]["side"] == "yes" and calm.iloc[0]["fair"] > 0.99           # shut hours at a very low variance


def test_enter_keeps_the_first_sighting_only():
    a = pd.DataFrame([{"outcome": 1, "cost": 0.4}])
    b = pd.DataFrame([{"outcome": 1, "cost": 0.3}, {"outcome": 2, "cost": 0.5}])
    t = o.enter(b, o.enter(a, pd.DataFrame()))
    assert t["outcome"].tolist() == [1, 2] and t["cost"].tolist() == [0.4, 0.5]
    assert len(o.enter(pd.DataFrame(), t)) == 2


def trade(side="yes", K=100.0, cost=0.4, hours=-1):
    return {"outcome": 1, "perp": "BTC", "K": K, "side": side, "cost": cost, "expiry": NOW + pd.Timedelta(hours=hours)}


def test_settle_pays_by_side_and_waits_for_expiry_and_a_price():
    for side, px, pay in (("yes", 101.0, 1.0), ("yes", 100.0, 0.0), ("no", 100.0, 1.0), ("no", 101.0, 0.0)):
        t = o.settle(pd.DataFrame([trade(side)]), NOW, lambda p, t: px)
        assert t.iloc[0]["payoff"] == pay and t.iloc[0]["settle_px"] == px
    assert np.isnan(o.settle(pd.DataFrame([trade(hours=1)]), NOW, lambda p, t: 101.0).iloc[0]["payoff"])
    assert np.isnan(o.settle(pd.DataFrame([trade()]), NOW, lambda p, t: None).iloc[0]["payoff"])


def test_settle_does_not_reprice_what_is_done():
    t = o.settle(pd.DataFrame([trade()]), NOW, lambda p, t: 101.0)
    assert o.settle(t, NOW, lambda p, t: 1.0).iloc[0]["payoff"] == 1.0


def test_verdict_rules():
    assert o.verdict(pd.DataFrame())["verdict"] == "COLLECTING"
    n = o.MIN_SETTLED
    g = np.random.default_rng(1)
    good = pd.DataFrame({"cost": 0.4, "payoff": (g.random(n) < 0.6).astype(float)})
    assert o.verdict(good)["verdict"] == "CANDIDATE" and o.verdict(good)["mean_per_contract"] > 0
    assert o.verdict(good.iloc[:n - 1])["verdict"] == "COLLECTING"
    bad = pd.DataFrame({"cost": 0.5, "payoff": (g.random(n) < 0.5).astype(float)})
    assert o.verdict(bad)["verdict"] == "FAILED"
    mix = pd.DataFrame({"cost": [0.5, 0.5, 0.5], "payoff": [1.0, np.nan, np.nan]})
    assert o.verdict(mix)["settled"] == 1 and o.verdict(mix)["open"] == 2


def test_verdict_dollars_are_at_a_fixed_size():
    t = pd.DataFrame({"cost": [0.5], "payoff": [1.0]})
    assert o.verdict(t)["usd_at_100"] == pytest.approx(100.0)


def test_question_gaps_need_every_named_bid_and_size_is_the_smallest():
    b = pd.DataFrame({"outcome": [1, 2, 3], "bid": [0.5, 0.3, 0.21], "bid_usd": [100.0, 40.0, 200.0]})
    g = o.question_gaps([{"question": 9, "namedOutcomes": [1, 2, 3], "settledNamedOutcomes": []}], b)
    assert g.iloc[0]["edge"] == pytest.approx(0.01) and g.iloc[0]["size_usd"] == 40.0
    assert len(o.question_gaps([{"question": 9, "namedOutcomes": [1, 2, 4], "settledNamedOutcomes": []}], b)) == 0
    b2 = b.copy()
    b2.loc[0, "bid"] = float("nan")
    assert len(o.question_gaps([{"question": 9, "namedOutcomes": [1, 2, 3], "settledNamedOutcomes": []}], b2)) == 0
    assert o.question_gaps([{"question": 9, "namedOutcomes": [1, 2, 3], "settledNamedOutcomes": [3]}], b).iloc[0]["n"] == 2


def test_question_score_counts_a_gap_once_a_day_at_its_best(tmp_path):
    (tmp_path / "questions").mkdir()
    day = pd.Timestamp("2026-11-07")
    pd.DataFrame({"ts": [day, day + pd.Timedelta(hours=1), day], "question": [1, 1, 2], "n": 3, "sum_bids": 1.0, "edge": [0.01, 0.02, -0.01], "size_usd": [100.0, 100.0, 100.0]}).to_parquet(tmp_path / "questions" / "2026-11-07.parquet")
    s = o.question_score(tmp_path)
    assert s["gaps"] == 1 and s["usd_a_day"] == pytest.approx(2.0) and s["days"] == 1


def fake_fetch(calls):
    def fetch(body):
        calls.append(body)
        t = body["type"]
        if t == "outcomeMeta":
            return {"outcomes": [{"outcome": 7, "name": "template:binaryPrice", "description": "perp:BTC|threshold:100|time:20261111-1200"}, {"outcome": 8, "name": "template fallback", "description": "other"}], "questions": [{"question": 1, "fallbackOutcome": 8, "namedOutcomes": [7], "settledNamedOutcomes": []}]}
        if t == "allMids":
            return {"BTC": "110"}
        if t == "l2Book":
            return {"levels": [[{"px": "0.40", "sz": "1000"}], [{"px": "0.44", "sz": "1000"}]]}
        if t == "candleSnapshot":
            base = int(pd.Timestamp("2026-10-01").timestamp() * 1000)
            return [{"t": base + i * 3_600_000, "o": "110", "c": str(110 + (i % 2)), "h": "1", "l": "1"} for i in range(500)]
        raise ValueError(t)
    return fetch


def test_snapshot_leaves_out_fallbacks_uses_the_yes_coin_and_files_by_day(tmp_path):
    calls = []
    d = o.snapshot(NOW, fake_fetch(calls), tmp_path, pause=0)
    assert d["outcome"].tolist() == [7]
    assert {"type": "l2Book", "coin": "#70"} in calls and {"type": "l2Book", "coin": "#80"} not in calls
    assert d.iloc[0]["px"] == 110.0
    o.snapshot(NOW + pd.Timedelta(minutes=10), fake_fetch(calls), tmp_path, pause=0)
    assert len(pd.read_parquet(tmp_path / f"{NOW.date()}.parquet")) == 2


def test_tick_enters_once_and_writes_a_summary(tmp_path):
    calls = []
    now = NOW
    fetch = fake_fetch(calls)
    o.tick(now, tmp_path / "s", tmp_path / "r", fetch)
    s = o.tick(now + pd.Timedelta(minutes=10), tmp_path / "s", tmp_path / "r", fetch)
    t = pd.read_parquet(tmp_path / "s" / "outcome_fair.parquet")
    assert len(t) == 1 and t.iloc[0]["side"] == "yes" and t.iloc[0]["cost"] == 0.44
    assert s["outcome_fair"]["open"] == 1 and s["books"] == 1
    assert (tmp_path / "s" / "summary.json").exists()


def test_candle_variances_drop_the_forming_bar():
    now = pd.Timestamp("2026-10-01") + pd.Timedelta(hours=100, minutes=30)
    seen = {}

    def fetch(body):
        base = int(pd.Timestamp("2026-10-01").timestamp() * 1000)
        c = [{"t": base + i * 3_600_000, "c": str(100 + (i % 2) * 0.1)} for i in range(100)] + [{"t": base + 100 * 3_600_000, "c": "1000"}]
        return c

    v = o.candle_variances(["BTC"], now, fetch, pause=0)
    assert max(v["BTC"]) < 1e-4                    # the forming bar's 1000 would be a huge variance


def test_candle_price_takes_the_open_of_the_hour_at_expiry():
    t = pd.Timestamp("2026-11-07 22:00")
    a = int(t.timestamp() * 1000)

    def fetch(body):
        return [{"t": a - 3_600_000, "o": "1"}, {"t": a, "o": "2"}, {"t": a + 3_600_000, "o": "3"}]

    assert o.candle_price(fetch)("BTC", t) == 2.0
    assert o.candle_price(lambda b: [])("BTC", t) is None
    assert o.candle_price(lambda b: [{"t": a - 3_600_000, "o": "1"}])("BTC", t) is None


def test_the_edge_is_measured_from_the_price_paid():
    # fair about 0.50: 6 cents over the bid and only 2 over the ask, so there is nothing to buy
    assert len(cand(row(px=4000.0, bid=0.44, ask=0.48))) == 0
    assert len(cand(row(px=4000.0, bid=0.52, ask=0.56))) == 0


def test_all_mids_ask_each_builder_market_a_contract_uses():
    calls = []

    def fetch(body):
        calls.append(body)
        return {"xyz:GOLD": "4000"} if body.get("dex") == "xyz" else {"BTC": "70000"}

    meta = {"outcomes": [{"outcome": 1, "name": "template:binaryPrice", "description": "perp:xyz:GOLD|threshold:4000|time:20261111-1200"}, {"outcome": 2, "name": "template:binaryPrice", "description": "perp:BTC|threshold:1|time:20261111-1200"}, {"outcome": 3, "name": "template:sportsContestWinner", "description": "x:y"}]}
    m = o.all_mids(meta, fetch)
    assert m == {"BTC": "70000", "xyz:GOLD": "4000"}
    assert calls == [{"type": "allMids"}, {"type": "allMids", "dex": "xyz"}]


def test_trade_row_states_every_print_as_yes():
    a = o.trade_row({"coin": "#70", "side": "B", "px": "0.4", "sz": "10", "time": 1, "tid": 5, "users": ["b", "s"]})
    assert a == {"outcome": 7, "px": 0.4, "sz": 10.0, "taker_buys": True, "time": 1, "tid": 5, "buyer": "b", "seller": "s"}
    b = o.trade_row({"coin": "#71", "side": "B", "px": "0.4", "sz": "10", "time": 1, "tid": 6})
    assert b["outcome"] == 7 and b["px"] == pytest.approx(0.6) and b["taker_buys"] is False and b["buyer"] is None


def test_outcome_class():
    assert [o.outcome_class(x) for x in ("template:binaryPrice", "Recurring", "template:priceTouch", "template:sportsContestWinner", "template:companyIpoConfirmed")] == ["price", "price", "touch", "sports", "other"]


def snaps():
    t0, t1 = pd.Timestamp("2026-11-07 00:00"), pd.Timestamp("2026-11-07 01:00")
    return pd.DataFrame([
        {"ts": t0, "outcome": 1, "name": "template:binaryPrice", "bid": 0.95, "ask": 0.97},
        {"ts": t0, "outcome": 2, "name": "template:sportsContestWinner", "bid": 0.02, "ask": 0.04},
        {"ts": t0, "outcome": 3, "name": "template:sportsContestWinner", "bid": 0.48, "ask": 0.52},
        {"ts": t0, "outcome": 4, "name": "template:binaryPrice", "bid": 0.97, "ask": 0.99},
        {"ts": t1, "outcome": 4, "name": "template:binaryPrice", "bid": 0.48, "ask": 0.52},
    ])


def test_results_only_read_what_has_gone_and_reached_an_end():
    r = o.results(snaps()).set_index("outcome")
    assert r.loc[1, "payoff"] == 1.0 and r.loc[2, "payoff"] == 0.0
    assert 3 not in r.index                        # vanished in between
    assert 4 not in r.index                        # still listed


def test_maker_score_is_the_taker_loss():
    res = pd.DataFrame({"outcome": [1, 2], "name": ["template:binaryPrice", "template:sportsContestWinner"], "payoff": [1.0, 0.0]})
    tr = pd.DataFrame([
        {"outcome": 1, "px": 0.6, "sz": 10.0, "taker_buys": True, "tid": 1},   # the maker sold at 0.6 and it paid 1: lost 4
        {"outcome": 2, "px": 0.3, "sz": 10.0, "taker_buys": True, "tid": 2},   # sold at 0.3 and it paid 0: made 3
        {"outcome": 2, "px": 0.3, "sz": 10.0, "taker_buys": True, "tid": 2},   # the same print after a reconnect
    ])
    s = o.maker_score(tr, res)
    assert s["trades"] == 2 and s["usd"] == pytest.approx(9.0)
    assert s["maker_gain_per_usd"] == pytest.approx(-1.0 / 9.0, abs=1e-4)
    assert s["by_class"]["sports"]["maker_gain_per_usd"] == pytest.approx(1.0)
    assert s["by_class"]["price"]["maker_gain_per_usd"] == pytest.approx(round(-4.0 / 6.0, 4))
    sell = pd.DataFrame([{"outcome": 1, "px": 0.6, "sz": 10.0, "taker_buys": False, "tid": 3}])
    assert o.maker_score(sell, res)["maker_gain_per_usd"] == pytest.approx(round(4.0 / 6.0, 4))    # the maker bought at 0.6 and it paid 1


def test_maker_verdict_needs_enough_and_a_real_t():
    n = 3 * o.MIN_MAKER_OUTCOMES
    g = np.random.default_rng(2)
    res = pd.DataFrame({"outcome": range(n), "name": "template:binaryPrice", "payoff": (g.random(n) < 0.30).astype(float)})     # takers pay 0.5 for what is worth 0.3
    rows = [{"outcome": i, "px": 0.5, "sz": 10.0, "taker_buys": True, "tid": i * 100 + j} for i in range(n) for j in range(20)]
    s = o.maker_score(pd.DataFrame(rows), res)
    assert s["verdict"] == "CANDIDATE" and s["maker_gain_per_usd"] > 0
    assert o.maker_score(pd.DataFrame(rows[:100]), res)["verdict"] == "COLLECTING"
    few = res.iloc[:o.MIN_MAKER_OUTCOMES - 1]
    assert o.maker_score(pd.DataFrame(rows), few)["verdict"] == "COLLECTING"
    bad = pd.DataFrame(rows).assign(taker_buys=False)
    assert o.maker_score(bad, res)["verdict"] == "FAILED"
    assert o.maker_score(pd.DataFrame(), res)["verdict"] == "COLLECTING"


def test_results_leave_out_a_listed_market_even_at_an_extreme_price():
    t0, t1 = pd.Timestamp("2026-11-07 00:00"), pd.Timestamp("2026-11-07 01:00")
    d = pd.DataFrame([{"ts": t0, "outcome": 9, "name": "x", "bid": 0.97, "ask": 0.99}, {"ts": t1, "outcome": 9, "name": "x", "bid": 0.97, "ask": 0.99}, {"ts": t1, "outcome": 8, "name": "x", "bid": 0.4, "ask": 0.6}])
    assert len(o.results(d)) == 0


def test_maker_verdict_fails_a_small_gain_that_luck_could_explain():
    n = 2 * o.MIN_MAKER_OUTCOMES
    res = pd.DataFrame({"outcome": range(n), "name": "template:binaryPrice", "payoff": [0.0] * (n // 2 + 1) + [1.0] * (n // 2 - 1)})
    rows = [{"outcome": i, "px": 0.5, "sz": 10.0, "taker_buys": True, "tid": i * 100 + j} for i in range(n) for j in range(20)]
    s = o.maker_score(pd.DataFrame(rows), res)
    assert s["maker_gain_per_usd"] > 0 and s["t"] < o.MIN_MAKER_T and s["verdict"] == "FAILED"


def test_unique_trade_lines_leave_the_maker_score_as_it_was(tmp_path):
    import json
    n = 2 * o.MIN_MAKER_OUTCOMES
    g = np.random.default_rng(5)
    res = pd.DataFrame({"outcome": range(n), "name": ["template:binaryPrice", "template:sportsX"] * (n // 2), "payoff": (g.random(n) < 0.4).astype(float)})
    rows = [{"outcome": i, "px": round(float(g.uniform(0.1, 0.9)), 3), "sz": 10.0, "taker_buys": bool(j % 2), "time": j, "tid": i * 100 + j, "buyer": "0xa", "seller": None}
            for i in range(n) for j in range(20)]
    (tmp_path / "trades").mkdir()
    lines = [json.dumps(r) for r in rows]
    # a reconnect writes the same prints again, two streams overlap, and one trade id also comes back with a different line
    day1 = lines[:700] + lines[300:500] + [json.dumps({**rows[10], "px": 0.99})]
    day2 = lines[600:] + lines[650:900] + [""]
    (tmp_path / "trades" / "2026-11-08.jsonl").write_text("\n".join(day1) + "\n", encoding="utf-8")
    (tmp_path / "trades" / "2026-11-09.jsonl").write_text("\n".join(day2), encoding="utf-8")
    full, once = o.load_trades(tmp_path), o.load_trades(tmp_path, unique=True)
    assert len(once) < len(full)
    pd.testing.assert_frame_equal(full.drop_duplicates("tid").reset_index(drop=True), once.drop_duplicates("tid").reset_index(drop=True))
    assert o.maker_score(full, res) == o.maker_score(once, res)
    assert o.load_trades(tmp_path / "none", unique=True).empty


HAMMER = """
import sys, pandas as pd
from pathlib import Path
from apex import hl_outcomes as o
path, tag, n = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
for i in range(n):
    o.append(path, pd.DataFrame({"tag": [tag] * 3, "i": [i] * 3, "k": [0, 1, 2]}))
"""


def test_two_processes_appending_the_same_day_file_lose_no_rows(tmp_path):
    """The recorder and the hourly tick wrote the same day's file at once and one side's rows were lost (two reads, two replaces)."""
    import subprocess
    import sys
    path, n = tmp_path / "2026-11-12.parquet", 40
    ps = [subprocess.Popen([sys.executable, "-c", HAMMER, str(path), tag, str(n)], cwd=Path(__file__).resolve().parents[1]) for tag in ("a", "b", "c")]
    assert [p.wait(timeout=240) for p in ps] == [0, 0, 0]
    d = pd.read_parquet(path)
    assert len(d) == 3 * n * 3
    assert d.groupby("tag")["i"].nunique().to_dict() == {"a": n, "b": n, "c": n}


def test_threads_appending_the_same_day_file_lose_no_rows(tmp_path):
    import threading
    path, n = tmp_path / "q.parquet", 25
    errors = []

    def go(tag):
        try:
            for i in range(n):
                o.append(path, pd.DataFrame({"tag": [tag], "i": [i]}))
        except Exception as e:                  # pragma: no cover - reported below
            errors.append(e)

    ts = [threading.Thread(target=go, args=(t,)) for t in "abcd"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == [] and len(pd.read_parquet(path)) == 4 * n


def test_a_killed_holder_leaves_no_stale_lock(tmp_path):
    import subprocess
    import sys
    import time
    path = tmp_path / "x.parquet"
    code = "import sys, time; from pathlib import Path; from apex import hl_outcomes as o\nwith o.locked(Path(sys.argv[1])):\n    print('held', flush=True); time.sleep(120)"
    p = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True, cwd=Path(__file__).resolve().parents[1])
    assert p.stdout.readline().strip() == "held"
    with pytest.raises(TimeoutError):
        with o.locked(path, wait=0.3):
            pass
    p.kill()
    p.wait(timeout=30)
    started = time.monotonic()
    with o.locked(path, wait=10):
        pass
    assert time.monotonic() - started < 5


def test_score_keeps_a_trade_the_other_process_entered_while_it_read_the_venue(tmp_path):
    first = []
    o.tick(NOW, tmp_path / "other", tmp_path / "r0", fake_fetch(first))
    foreign = pd.read_parquet(tmp_path / "other" / "outcome_fair.parquet").assign(outcome=99)
    state, base, wrote = tmp_path / "s", fake_fetch([]), []

    def fetch(body):
        if body["type"] == "candleSnapshot" and not wrote:          # the recorder's tick lands while this one waits on candles
            state.mkdir(parents=True, exist_ok=True)
            foreign.to_parquet(state / "outcome_fair.parquet")
            wrote.append(1)
        return base(body)

    o.tick(NOW, state, tmp_path / "r", fetch)
    t = pd.read_parquet(state / "outcome_fair.parquet")
    assert sorted(t["outcome"]) == [7, 99]


def test_score_reads_each_settling_price_once():
    calls = []
    at = o._once(lambda perp, t: calls.append(perp) or 1.0)
    assert at("BTC", NOW) == at("BTC", NOW) == 1.0 and at("ETH", NOW) == 1.0
    assert calls == ["BTC", "ETH"]


def test_a_half_written_trade_line_is_skipped_and_whole_files_read_as_before(tmp_path):
    import json
    (tmp_path / "trades").mkdir()
    rows = [{"outcome": 1, "px": 0.5, "sz": 1.0, "taker_buys": True, "time": i, "tid": i, "buyer": None, "seller": None} for i in range(5)]
    whole = "".join(json.dumps(r) + "\n" for r in rows)
    f = tmp_path / "trades" / "2026-11-12.jsonl"
    f.write_text(whole, encoding="utf-8")
    before = o.load_trades(tmp_path, unique=True)
    f.write_text(whole + json.dumps(rows[0])[:17], encoding="utf-8")       # the feed is mid-write
    pd.testing.assert_frame_equal(o.load_trades(tmp_path, unique=True), before)
    pd.testing.assert_frame_equal(o.load_trades(tmp_path), before)
