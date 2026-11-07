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
