"""whale_exit (cluster 281): events, clusters, the two measures and the verdict, on synthetic snapshots and bars. Shadow only, no network."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import wallet_book
from apex import whale_exit as we

H = pd.Timedelta(hours=1)
H0 = pd.Timestamp("2026-11-25 10:00")          # a Wednesday


def _snap(rows):
    """rows: (wallet, cohort, av, coin, value); a wallet with coin "" is read and flat."""
    d = pd.DataFrame([{"wallet": w, "cohort": g, "av": av, "coin": c, "szi": v / 100.0 if c else 0.0, "value": v, "entry": 100.0, "liq": np.nan}
                      for w, g, av, c, v in rows], columns=wallet_book.SNAP_COLS)
    return d


def _cohort(btc_value, n=6, extra=()):
    rows = [(f"0x{i}", "ranked", 1e6, "BTC" if btc_value[i] else "", btc_value[i]) for i in range(n)]
    return _snap(rows + list(extra))


def test_a_long_cut_by_half_in_one_hour_is_an_event_and_forty_percent_is_not():
    prev = _cohort([1e6] * 6)
    half = _cohort([1e6, 1e6, 1e6, 0, 0, 0])
    some = _cohort([1e6, 1e6, 1e6, 1e6, 6e5, 0])
    ev = we.detect(prev, half, H0, {})
    assert [(e["coin"], e["side"], e["holders"]) for e in ev] == [("BTC", 1, 6)]
    assert we.detect(prev, some, H0, {}) == []


def test_a_short_covered_by_half_is_the_mirror_event():
    ev = we.detect(_cohort([-1e6] * 6), _cohort([-1e6, -1e6, 0, 0, 0, 0]), H0, {})
    assert [(e["coin"], e["side"]) for e in ev] == [("BTC", -1)]


def test_fewer_than_five_holders_big_wallets_and_unread_wallets_are_not_events():
    assert we.detect(_cohort([1e6] * 4 + [0, 0]), _cohort([0] * 6), H0, {}) == []
    big = [(f"0xb{i}", "big", 1e6, "ETH", 1e6) for i in range(6)]
    assert we.detect(_cohort([1e6] * 6, extra=big), _cohort([1e6] * 6), H0, {}) == []     # the big cohort left ETH: not ranked
    prev = _cohort([1e6] * 6)
    unread = _cohort([1e6] * 6)
    unread = unread[~unread["wallet"].isin(["0x0", "0x1", "0x2", "0x3"])]               # four wallets not read this hour
    assert we.detect(prev, unread, H0, {}) == []                                       # only two left in common: under five holders


def test_one_event_per_coin_per_24_hours():
    seen = {}
    prev, cut = _cohort([1e6] * 6), _cohort([1e6, 1e6, 1e6, 0, 0, 0])
    assert len(we.detect(prev, cut, H0, seen)) == 1
    assert we.detect(prev, cut, H0 + 23 * H, seen) == []
    assert len(we.detect(prev, cut, H0 + 24 * H, seen)) == 1


def _write(state, hour, d):
    p = wallet_book.snap_path(state, hour)
    p.parent.mkdir(parents=True, exist_ok=True)
    d.assign(started=hour).to_parquet(p, index=False)


def test_scan_reads_pairs_after_start_once_and_skips_a_missing_hour(tmp_path):
    w, s = tmp_path / "w", tmp_path / "s"
    full, cut = _cohort([1e6] * 6), _cohort([1e6, 1e6, 1e6, 0, 0, 0])
    _write(w, we.START - H, full)
    _write(w, we.START, cut)                                    # a pair ending at START counts
    _write(w, H0, full)
    _write(w, H0 + 2 * H, cut)                                  # h-1 missing: no pair
    assert we.scan(s, w) == 1
    assert we.scan(s, w) == 0                                   # scanned hours are not read again
    _write(w, H0 + 3 * H, full)
    _write(w, H0 + 4 * H, cut)
    assert we.scan(s, w) == 1
    ev = [json.loads(x) for x in (s / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["h"] for e in ev] == [str(we.START), str(H0 + 4 * H)]


def _core(tmp_path, ran, equity, qty, px):
    core = tmp_path / "core"
    core.mkdir(exist_ok=True)
    (core / "last_watch.json").write_text(json.dumps({"ran": str(ran)}), encoding="utf-8")
    (core / "paper_venue.json").write_text(json.dumps({"equity": equity, "qty": qty, "px": px}), encoding="utf-8")
    return core


def test_legs_are_recorded_once_per_pass_and_the_paper_book_is_left_alone(tmp_path):
    core = _core(tmp_path, H0, 10_000.0, {"BTC": 0.1, "ETH": -1.0}, {"BTC": 100_000.0, "ETH": 4_000.0})
    before = {p.name: p.read_bytes() for p in core.iterdir()}
    assert we.record_legs(core, tmp_path / "s")["status"] == "ok"
    assert we.record_legs(core, tmp_path / "s")["status"] == "already recorded"
    assert {p.name: p.read_bytes() for p in core.iterdir()} == before
    rec = json.loads((tmp_path / "s" / "legs.jsonl").read_text(encoding="utf-8"))
    assert rec["legs"] == {"BTC": 10_000.0, "ETH": -4_000.0} and rec["equity"] == 10_000.0
    assert we.legs_at([rec], H0 + 3 * H)["t"] == str(H0) and we.legs_at([rec], H0 + 4 * H) is None


def test_core_path_is_stack_cores():
    from apex.live import stack_exec
    assert we.CORE == stack_exec.STATE_CORE


def _bars(h, seed=0, drop_after=0.0, days=40):
    """Hourly closes for BTC, ETH (BTC plus a little noise), DOGE (its own walk); after bar h, BTC and ETH fall by drop_after in a day."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(h - pd.Timedelta(days=days), h + pd.Timedelta(days=8), freq="h")
    base = rng.normal(0, 0.01, len(idx))
    after = idx > h
    drift = np.where(after & (idx <= h + 24 * H), np.log(1 - drop_after) / 24, 0.0)
    btc = 100_000 * np.exp(np.cumsum(base + drift))
    eth = 4_000 * np.exp(np.cumsum(base + rng.normal(0, 0.002, len(idx)) + drift))
    doge = 0.2 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    return {"BTC": pd.Series(btc, idx), "ETH": pd.Series(eth, idx), "DOGE": pd.Series(doge, idx)}


def test_the_cluster_is_coins_correlated_at_point_eight_over_thirty_days_closed_by_h():
    b = _bars(H0)
    assert we.cluster(b, "BTC", H0, ["BTC", "ETH", "DOGE"]) == ["BTC", "ETH"]
    short = {k: v[v.index > H0 - pd.Timedelta(days=10)] for k, v in b.items()}
    assert we.cluster(short, "BTC", H0, ["ETH", "DOGE"]) == ["BTC"]            # under MIN_CORR_OBS hours: c alone
    later = {k: v.copy() for k, v in b.items()}
    later["DOGE"][later["DOGE"].index > H0] = later["BTC"][later["BTC"].index > H0] / 1e6    # moves with BTC only after h
    assert we.cluster(later, "BTC", H0, ["ETH", "DOGE"]) == ["BTC", "ETH"]     # bars after h are not read


def test_measure_a_rewards_a_long_cut_before_a_fall_against_random_hours_in_the_week():
    b = _bars(H0, drop_after=0.05)
    a = we.measure_a(b, {"h": str(H0), "side": 1}, ["BTC", "ETH"])
    assert a["a"] > 0.03 and set(a["a_coins"]) == {"BTC", "ETH"}
    assert we.measure_a(b, {"h": str(H0), "side": -1}, ["BTC", "ETH"])["a"] < -0.03
    again = we.measure_a(b, {"h": str(H0), "side": 1}, ["BTC", "ETH"])
    assert again == a                                          # the control draw is seeded


def test_measure_b_halves_only_the_cohort_side_legs_in_the_cluster_and_pays_both_ways():
    b = _bars(H0, drop_after=0.05)
    legs = [{"t": str(H0 + k * H - pd.Timedelta(minutes=55)), "equity": 10_000.0,
             "legs": {"BTC": 10_000.0, "ETH": -5_000.0, "DOGE": 10_000.0}} for k in range(0, 26)]
    m = we.measure_b(b, {"h": str(H0), "side": 1}, ["BTC", "ETH"], legs)
    assert m["acted"] and m["cut"] == pytest.approx(0.5)                    # BTC only: ETH is short, DOGE is not in the cluster
    btc = b["BTC"]
    hourly = sum(float(btc[H0 + k * H] / btc[H0 + (k - 1) * H] - 1) for k in range(1, 25))
    assert m["b"] == pytest.approx(-0.5 * hourly - 2 * 0.5 * we.COST_BP * 1e-4)       # the leg's size each hour, cut and restore paid
    assert m["b"] > 0.02                                                                 # the fall was mostly avoided
    none = we.measure_b(b, {"h": str(H0), "side": 1}, ["DOGE"], [dict(r, legs={"DOGE": -1.0}) for r in legs])
    assert none == {"b": 0.0, "acted": False, "cut": 0.0, "cost": 0.0, "missing_bars": 0}
    assert we.measure_b(b, {"h": str(H0), "side": 1}, ["BTC"], legs[:10]) is None          # stack_core not recorded through the window


def _post_from(bars, calls):
    def post(body):
        req = body["req"]
        calls.append(req["coin"])
        s = bars.get(req["coin"])
        if s is None:
            return []
        lo, hi = pd.Timestamp(req["startTime"], unit="ms"), pd.Timestamp(req["endTime"], unit="ms")
        s = s[(s.index >= lo) & (s.index <= hi)]
        return [{"t": int(t.timestamp() * 1000), "c": str(x)} for t, x in s.items()]
    return post


def test_score_waits_for_the_week_then_scores_once(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    ev = {"h": str(H0), "coin": "BTC", "side": 1, "prev": 1.0, "cur": 0.4, "holders": 6, "universe": ["BTC", "ETH", "DOGE"]}
    (s / "events.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    legs = [{"t": str(H0 + k * H), "equity": 10_000.0, "legs": {"BTC": 10_000.0}} for k in range(0, 26)]
    (s / "legs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in legs), encoding="utf-8")
    calls = []
    post = _post_from(_bars(H0, drop_after=0.05), calls)
    assert we.ready_at(ev) == pd.Timestamp("2026-11-29 23:00") + 25 * H       # the week of Monday 23 Nov: its last start is Sunday 23:00
    assert we.score(H0 + 30 * H, s, post) == 0 and calls == []              # the week's control windows have not closed
    now = we.ready_at(ev) + pd.Timedelta(minutes=10)
    assert we.score(now, s, post) == 1 and we.score(now, s, post) == 0
    sc = json.loads((s / "scores.jsonl").read_text(encoding="utf-8"))
    assert sc["cluster"] == ["BTC", "ETH"] and sc["a"] > 0 and sc["acted"] and sc["b"] > 0


def test_verdict_at_twelve_weeks_needs_the_overlay_t_and_measure_a():
    rng = np.random.default_rng(3)
    good = [{"a": 0.01, "b": float(x), "acted": True} for x in rng.normal(0.004, 0.004, 40)]
    noise = [{"a": 0.01, "b": float(x), "acted": True} for x in rng.normal(0.0, 0.004, 40)]
    idle = [{"a": 0.01, "b": 0.0, "acted": False}] * 10
    at = we.START + pd.Timedelta(weeks=12)
    assert we.verdict(good, at - pd.Timedelta(days=1))["verdict"] == "COLLECTING"
    v = we.verdict(good + idle, at)
    assert v["verdict"] == "CANDIDATE" and v["b_events"] == 40 and v["a_events"] == 50
    assert we.verdict([dict(x, a=-0.01) for x in good], at)["verdict"] == "FAILED"
    assert we.verdict(noise, at)["verdict"] == "FAILED"


def test_tick_runs_end_to_end_and_writes_only_its_own_folder(tmp_path):
    w, s = tmp_path / "w", tmp_path / "s"
    _write(w, H0 - H, _cohort([1e6] * 6))
    _write(w, H0, _cohort([1e6, 1e6, 1e6, 0, 0, 0]))
    core = _core(tmp_path, H0, 10_000.0, {"BTC": 0.1}, {"BTC": 100_000.0})
    out = we.tick(H0 + 2 * H, s, w, core, post=_post_from({}, []))
    assert out == {"legs": "ok", "events": 1, "scored": 0, "verdict": "COLLECTING"}
    assert sorted(p.name for p in s.iterdir()) == ["events.jsonl", "legs.jsonl", "scan.json", "summary.json"]
    assert "shadow, cluster 281" in we.status_line(s)


def test_the_module_has_no_order_path():
    src = open(we.__file__, encoding="utf-8").read()
    for word in ("submit(", "exchange", "order(", "private_key", "run.ps1"):
        assert word not in src
