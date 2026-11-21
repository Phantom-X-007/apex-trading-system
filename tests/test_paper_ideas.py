"""apex/fund/paper_ideas.py and apex/fund/pilot_twin.py, and the funding recorder's Binance predictions, on synthetic data only.

No state/, data/ or network: every path is under tmp_path and every read is faked. Covers: the recorder keeps every column it had and adds
the Binance and Bybit predictions (tolerating shapes it does not know); the carry books are causal, charge their entry and every trade at
the tiered cost, and read hl_shadow's caches exactly as refresh_carry builds them; a book that is off does nothing; pilot_twin is built
from mainnet.py's own limits by import, refuses what the pilot's venue refuses, and records trips and days."""
import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import hl_scoreboard as sb
from apex import venue_recorder as vr
from apex.fund import hl_shadow as hs
from apex.fund import paper_ideas as pi
from apex.fund import pilot_twin as pt
from apex.hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP
from apex.live import hl_core_exec as hx
from apex.live import mainnet as mn
from apex.live import stack_exec as se

NOW = pd.Timestamp("2026-11-21 10:00")


def gz_lines(p):
    return [json.loads(x) for x in gzip.open(p, "rt", encoding="utf-8").read().splitlines()]


# ------------------------------------------------------------------------------------------------ the recorder
def hl_post(entries):
    def post(url, body, timeout=None):
        assert body == {"type": "predictedFundings"}
        return entries
    return post


OLD_KEYS = ("read_at", "venue_ts", "venue", "symbol", "rate", "next_settle_ms", "interval_h", "interval_src")


def test_the_recorder_keeps_its_columns_and_adds_binance_and_bybit_predictions(tmp_path):
    reply = [["BTC", [["HlPerp", {"fundingRate": "0.0000125", "nextFundingTime": 1763604000000, "fundingIntervalHours": 1}],
                      ["BinPerp", {"fundingRate": "0.0001", "nextFundingTime": 1763625600000, "fundingIntervalHours": 8}],
                      ["BybitPerp", {"fundingRate": "-0.00005", "nextFundingTime": 1763611200000, "fundingIntervalHours": 4}]]],
             ["kPEPE", [["HlPerp", {"fundingRate": "0.00002", "nextFundingTime": 1763604000000}]]],
             ["ETH", [["BinPerp", {"fundingRate": "0.0001"}]]]]                    # no HlPerp: not this venue's row, as before
    out = vr.record(tmp_path, pd.Timestamp("2026-11-21 10:00:05", tz="UTC").to_pydatetime(), lambda *a, **k: [], hl_post(reply),
                    venues={"hyperliquid": vr.read_hyperliquid})
    assert out == {"hyperliquid": 2}
    rows = {r["symbol"]: r for r in gz_lines(tmp_path / "hyperliquid" / "2026-11-21.jsonl.gz")}
    assert set(rows) == {"BTC", "kPEPE"}
    assert {k: rows["BTC"][k] for k in OLD_KEYS} == {"read_at": "2026-11-21T10:00:05+00:00", "venue_ts": None, "venue": "hyperliquid", "symbol": "BTC",
                                                      "rate": 0.0000125, "next_settle_ms": 1763604000000, "interval_h": 1, "interval_src": "reply"}
    assert {k: rows["kPEPE"][k] for k in ("rate", "interval_h", "interval_src")} == {"rate": 0.00002, "interval_h": 1, "interval_src": "default"}
    b = rows["BTC"]
    assert (b["bin_rate"], b["bin_next_ms"], b["bin_interval_h"]) == (0.0001, 1763625600000, 8)
    assert (b["bybit_rate"], b["bybit_next_ms"], b["bybit_interval_h"]) == (-0.00005, 1763611200000, 4)
    assert all(rows["kPEPE"][f] is None for f in vr.XV_FIELDS)                     # no entry for that venue: null, never 0
    assert set(rows["BTC"]) == set(OLD_KEYS) | set(vr.XV_FIELDS)
    run = gz_lines(tmp_path / "_runs" / "2026-11-21.jsonl.gz")[0]
    assert run["ok"] and run["rows"] == 2 and run["xv"] == {"bin": 1, "bybit": 1}


def test_an_unknown_shape_is_counted_and_never_written_as_a_rate(tmp_path):
    reply = [["BTC", [["HlPerp", {"fundingRate": "0.0000125", "nextFundingTime": 1}], ["BinPerp", None], ["BybitPerp", "0.0001"]]],
             ["SOL", [["HlPerp", {"fundingRate": "0.0000125", "nextFundingTime": 1}], ["BinPerp", {"rate": "0.0001"}]]]]
    vr.record(tmp_path, pd.Timestamp("2026-11-21 10:00", tz="UTC").to_pydatetime(), lambda *a, **k: [], hl_post(reply), venues={"hyperliquid": vr.read_hyperliquid})
    rows = {r["symbol"]: r for r in gz_lines(tmp_path / "hyperliquid" / "2026-11-21.jsonl.gz")}
    assert len(rows) == 2 and all(rows[c][f] is None for c in rows for f in vr.XV_FIELDS)
    xv = gz_lines(tmp_path / "_runs" / "2026-11-21.jsonl.gz")[0]["xv"]
    assert xv["unknown"] == 2 and "BybitPerp" in xv["sample"] and "bin" not in xv     # BinPerp null is "not listed there", not unknown


def test_the_existing_recorder_fixture_still_gives_the_same_row(tmp_path):
    """tests/test_venue_recorder.py's reply: one Hyperliquid row, the same values as before, the Binance prediction beside them."""
    from tests.test_venue_recorder import NOW as T, fake_get, fake_post
    vr.record(tmp_path, T, fake_get, fake_post, venues={"hyperliquid": vr.read_hyperliquid})
    (h,) = gz_lines(tmp_path / "hyperliquid" / "2026-11-20.jsonl.gz")
    assert (h["symbol"], h["rate"], h["interval_h"], h["next_settle_ms"]) == ("BTC", 0.0000125, 1, 1763604000000)
    assert h["bin_rate"] == 0.0001 and h["bybit_rate"] is None


def test_the_new_columns_are_in_the_data_contract():
    text = Path("docs/DATA_CONTRACTS.md").read_text(encoding="utf-8")
    assert all(f in text for f in vr.XV_FIELDS)
    from apex import data_contracts as dc
    c = dc.BY_NAME["venue_funding"]
    assert not set(vr.XV_FIELDS) & set(c.columns) and "XV_FIELDS" in c.note            # documented, not required: older files lack them


# ------------------------------------------------------------------------------------------------ a synthetic carry panel
def panel(days=200, coins=30, seed=1, end="2026-12-20"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(end=end, periods=days, freq="D")
    cols = [f"C{i:02d}" for i in range(coins)]
    P = pd.DataFrame(100 * np.exp(rng.normal(0, 0.02, (days, coins)).cumsum(axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(np.tile(1e7 * np.arange(coins, 0, -1), (days, 1)), index=idx, columns=cols)     # C00 largest, ranks fixed
    F = pd.DataFrame(rng.normal(1e-4, 5e-5, (days, coins)), index=idx, columns=cols)
    B = pd.DataFrame(rng.normal(3e-4, 2e-4, (days, coins)), index=idx, columns=cols)
    m = pd.DataFrame(True, index=idx, columns=cols)
    return {"P": P, "V": V * 1.0, "F": F, "B": B, "membership": m, "listed": cols, "signal": (-(B.rolling(7, min_periods=5).sum().shift(1))).where(m)}


def test_the_daily_target_is_carry_weights_own_book_on_mondays():
    d = panel()
    w = pi.daily_target(d["signal"], d["P"], d["V"])
    mon = hs.carry_weights(d["signal"], d["P"], d["V"])
    days = w.index[w.index.dayofweek == 0]
    pd.testing.assert_frame_equal(w.loc[days], mon.loc[days])
    assert (w.loc[w.index.dayofweek == 2] != mon.loc[mon.index.dayofweek == 2]).any().any()      # rebuilt every close, not held from Monday


def test_the_glide_moves_a_quarter_of_the_way_and_closes_a_coin_with_no_price():
    idx = pd.date_range("2026-11-01", periods=4)
    P = pd.DataFrame({"A": [1.0, 1.0, np.nan, 1.0], "B": 1.0}, index=idx)
    t = pd.DataFrame({"A": 1.0, "B": -1.0}, index=idx)
    g = pi.glide(t, P)
    assert g["B"].tolist() == pytest.approx([-0.25, -0.4375, -0.578125, -0.68359375])
    assert g["A"].tolist() == pytest.approx([0.25, 0.4375, 0.0, 0.25])
    assert g.iloc[-1].abs().sum() > 0                    # the newest day is held: no look at a next day's price (hl_pool.trade_slowly zeroes it)


def test_the_books_are_causal_a_changed_future_moves_nothing_before_it():
    d = panel()
    cut = d["P"].index[150]
    later = {k: (v.copy() if isinstance(v, pd.DataFrame) else v) for k, v in d.items()}
    rng = np.random.default_rng(9)
    for k in ("P", "F", "B"):
        x = later[k]
        x.loc[x.index > cut] = x.loc[x.index > cut] * (1 + rng.normal(0, 0.3, x.loc[x.index > cut].shape))
    later["signal"] = (-(later["B"].rolling(7, min_periods=5).sum().shift(1))).where(later["membership"])
    entry = d["P"].index[120]
    for build in (lambda x: pi.glide(pi.daily_target(x["signal"], x["P"], x["V"]), x["P"]), lambda x: hs.carry_weights(x["signal"], x["P"], x["V"])):
        a, b = build(d), build(later)
        pd.testing.assert_frame_equal(a.loc[:cut], b.loc[:cut])
        sa, sb_ = pi.forward_score(a, d, entry), pi.forward_score(b, later, entry)
        pd.testing.assert_frame_equal(sa.loc[:cut], sb_.loc[:cut])                   # day `cut` earns with cut's own close: still unchanged
        assert not sa.loc[cut + pd.Timedelta(days=1):].equals(sb_.loc[cut + pd.Timedelta(days=1):])


def test_the_entry_and_every_trade_are_charged_at_the_tiered_cost():
    d = panel()
    w = pi.glide(pi.daily_target(d["signal"], d["P"], d["V"]), d["P"])
    d["P"] = d["P"] * 0 + 100.0                          # then scored on flat prices with no funding: the record is only its costs
    d["F"] = d["F"] * 0.0
    entry = d["P"].index[100]
    sc = pi.forward_score(w, d, entry)
    large = d["P"].columns[:10]
    bp = pd.Series(PERP_TAKER_BP + SLIP_SMALL_BP, index=d["P"].columns)
    bp[large] = PERP_TAKER_BP + SLIP_LARGE_BP
    first = sc.index[0]
    assert first == entry + pd.Timedelta(days=1)
    entry_cost = float((w.loc[entry].abs() * bp).sum() * 1e-4)
    day_cost = float(((w.loc[first] - w.loc[entry]).abs() * bp).sum() * 1e-4)
    assert entry_cost > 0 and sc.loc[first, "cost"] == pytest.approx(entry_cost + day_cost)
    nxt = sc.index[1]
    assert sc.loc[nxt, "net"] == pytest.approx(-float(((w.loc[nxt] - w.loc[first]).abs() * bp).sum() * 1e-4))


def test_the_cache_reader_gives_what_refresh_carry_gives(tmp_path):
    """live_carry_inputs reads hl_shadow's caches; refresh_carry, with nothing new to fetch, must find exactly the same inputs."""
    root = tmp_path / "live"
    now = pd.Timestamp("2026-11-21 02:00")
    days = pd.date_range(end="2026-11-20", periods=60, freq="D")
    hours = pd.date_range(days[0], "2026-11-20 23:00", freq="h")
    rng = np.random.default_rng(3)
    coins = [f"C{i:02d}" for i in range(20)] + ["kPEPE"]
    for d_ in ("d1", "premium", "funding"):
        (root / d_).mkdir(parents=True)
    for i, c in enumerate(coins):
        px = 10 * np.exp(rng.normal(0, 0.02, len(days)).cumsum())
        pd.DataFrame({"c": px, "v": 1e6 * (i + 1), "h": px * 1.01, "l": px * 0.99}, index=days).to_parquet(root / "d1" / f"{c}.parquet")
        pd.DataFrame({"p": rng.normal(1e-4, 1e-4, len(hours) - 30)}, index=hours[:-30]).to_parquet(root / "premium" / f"{c}.parquet")
        pd.DataFrame({"rate": rng.normal(1e-5, 1e-5, len(hours))}, index=hours + pd.Timedelta(hours=1)).to_parquet(root / "funding" / f"{c}.parquet")

    class NotFound:
        status_code = 404

    def fetch(body):
        if body["type"] == "meta":
            return {"universe": [{"name": c} for c in coins]}
        return []
    ref = hs.refresh_carry(now, fetch, lambda *a, **k: NotFound(), root=root)
    mine = pi.live_carry_inputs(now, root, fetch)
    for k in ("P", "V", "F", "signal"):
        pd.testing.assert_frame_equal(mine[k], ref[k], check_freq=False, check_names=False)
    assert mine["signal"].notna().sum().sum() > 0 and mine["listed"] == sorted(coins)


# ------------------------------------------------------------------------------------------------ carry_sameday's signal
def write_predictions(root: Path, days, coins, rate=lambda c, s: 1e-4, read_lead_min=54, extra_hours=()):
    """Hourly reads as the recorder writes them, each row carrying the next Binance 8-hour settlement and its predicted rate."""
    root.mkdir(parents=True, exist_ok=True)
    for day in days:
        lines = []
        for h in range(24):
            at = day + pd.Timedelta(hours=h, minutes=60 - read_lead_min)
            nxt = (at.floor("8h") + pd.Timedelta(hours=8))
            for c in coins:
                lines.append({"read_at": at.isoformat() + "+00:00", "venue_ts": None, "venue": "hyperliquid", "symbol": c, "rate": 1e-5,
                              "next_settle_ms": 0, "interval_h": 1, "interval_src": "reply", "bin_rate": rate(c, nxt),
                              "bin_next_ms": int(nxt.tz_localize("UTC").timestamp() * 1000), "bin_interval_h": 8, "bybit_rate": None,
                              "bybit_next_ms": None, "bybit_interval_h": None})
        with gzip.open(root / f"{day:%Y-%m-%d}.jsonl.gz", "at", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in lines))


def test_a_prediction_counts_only_if_read_before_its_settlement_and_close_to_it():
    s = pd.Timestamp("2026-11-21 08:00")
    pred = pd.DataFrame({"read_at": [s - pd.Timedelta(hours=3), s - pd.Timedelta(minutes=54), s + pd.Timedelta(minutes=6)], "coin": "A",
                         "rate": [1.0, 2.0, 3.0], "settle": s, "interval_h": 8.0})
    a = pi.at_settlement(pred)
    assert a["rate"].tolist() == [2.0]
    assert pi.at_settlement(pred.iloc[[0]]).empty                   # three hours before: not that settlement's prediction


def test_a_day_counts_only_when_every_settlement_has_a_prediction_and_the_sameday_signal_is_not_lagged(tmp_path):
    days = pd.date_range("2026-11-22", periods=10)
    coins = [f"C{i:02d}" for i in range(16)]
    spike = pd.Timestamp("2026-11-27 16:00")
    write_predictions(tmp_path, days, coins, rate=lambda c, s: 0.01 if (c == "C00" and s == spike) else 1e-4)
    at = pi.read_predictions(tmp_path, pd.Timestamp("2026-12-03"), cache=tmp_path / "cache")
    Bp = pi.predicted_daily(at)
    assert Bp.loc["2026-11-23", "C01"] == pytest.approx(3e-4)       # 00, 08 and 16 UTC
    assert np.isnan(Bp.loc["2026-11-22", "C01"])                     # the 00:00 settlement of the first day was read the day before: none
    idx = pd.date_range("2026-11-01", "2026-12-01")
    m = pd.DataFrame(True, index=idx, columns=coins)
    same, late, warm = pi.sameday_signals(Bp, idx, m)
    assert warm == pd.Timestamp("2026-11-29")                        # the 7th recorded day
    assert same.loc[:"2026-11-28"].isna().all().all() and same.loc["2026-11-29"].notna().all()
    assert same.loc["2026-11-29", "C00"] < same.loc["2026-11-29", "C01"]          # the spike of the 27th is in that day's 7-day sum, at once
    pd.testing.assert_frame_equal(late.iloc[1:], same.shift(1).iloc[1:])
    changed = Bp.copy()
    changed.loc[changed.index > pd.Timestamp("2026-11-29")] *= -3.0                  # a different future: nothing up to it moves
    s2, l2, _ = pi.sameday_signals(changed, idx, m)
    pd.testing.assert_frame_equal(s2.loc[:"2026-11-29"], same.loc[:"2026-11-29"])
    pd.testing.assert_frame_equal(l2.loc[:"2026-11-30"], late.loc[:"2026-11-30"])
    again = pi.read_predictions(tmp_path, pd.Timestamp("2026-12-03"), cache=tmp_path / "cache")      # from the per-day cache: the same
    pd.testing.assert_frame_equal(again.reset_index(drop=True), at.reset_index(drop=True), check_dtype=False)
    assert len(list((tmp_path / "cache").glob("*.parquet"))) == 10


def test_sameday_collects_until_seven_days_are_recorded_then_enters_on_a_monday(tmp_path):
    d = panel(end="2026-12-20")
    venues, ideas = tmp_path / "venues", tmp_path / "ideas"
    write_predictions(venues, pd.date_range("2026-11-22", periods=5), list(d["P"].columns))
    pi.enable("carry_sameday", ideas, pd.Timestamp("2026-11-21 12:00"))
    start = pi.start_record("carry_sameday", ideas)
    assert start["first_day"] == "2026-11-22" and start["decide_on"] == "2027-11-21" and start["read_on"] == "2027-05-23"
    s = pi.score_sameday(d, start, ideas, venues, tmp_path / "raw", now=pd.Timestamp("2026-12-21 01:00"))
    assert s["verdict"] == "COLLECTING" and "4 of 7" in s["why"] and not (ideas / "carry_sameday_daily.parquet").exists()
    write_predictions(venues, pd.date_range("2026-11-27", periods=20), list(d["P"].columns))
    s = pi.score_sameday(d, start, ideas, venues, tmp_path / "raw", now=pd.Timestamp("2026-12-21 01:00"))
    assert s["entry_close"] == "2026-11-30" and pd.Timestamp(s["entry_close"]).dayofweek == 0     # warm on the 29th; the control a day later
    r = pd.read_parquet(ideas / "carry_sameday_daily.parquet")
    assert r.index[0] == pd.Timestamp("2026-12-01") and s["days"] == len(r) and s["verdict"] == "COLLECTING"
    assert (s["scored_from"], s["read_on"], s["decide_on"]) == ("2026-12-01", "2027-06-01", "2027-11-30")
    for k in ("monday", "shifted"):
        assert pd.read_parquet(ideas / f"carry_sameday_{k}_daily.parquet").index[0] == r.index[0]


def test_phase_a_waits_then_passes_on_exact_predictions_and_fails_on_noise(tmp_path):
    coins = [f"C{i:02d}" for i in range(20)]
    days = pd.date_range("2026-11-22", periods=40)
    rng = np.random.default_rng(4)
    true = {(c, s): float(rng.normal(1e-4, 1e-4)) for c in coins for s in pd.date_range("2026-11-22", periods=40 * 3 + 1, freq="8h")}
    write_predictions(tmp_path / "v", days, coins, rate=lambda c, s: true[(c, s)])
    at = pi.read_predictions(tmp_path / "v", pd.Timestamp("2027-01-05"))
    Bp = pi.predicted_daily(at)
    m = pd.DataFrame(True, index=pd.date_range("2026-11-22", "2026-12-31"), columns=coins)
    settled = {c: pd.Series({s: v for (k, s), v in true.items() if k == c}).sort_index() for c in coins}
    short = {c: s.loc[:"2026-12-10"] for c, s in settled.items()}
    assert pi.phase_a(at, Bp, short, m, days[0])["verdict"] == "WAITING"
    ok = pi.phase_a(at, Bp, settled, m, days[0])
    assert ok["verdict"] == "PASS" and ok["corr"] == pytest.approx(1.0) and ok["mae_bp"] == pytest.approx(0.0) and ok["days_compared"] >= 28
    noisy = {c: s + rng.normal(0, 5e-4, len(s)) for c, s in settled.items()}
    assert pi.phase_a(at, Bp, noisy, m, days[0])["verdict"] == "FAIL"


# ------------------------------------------------------------------------------------------------ verdicts, the switch and the hourly pass
def test_the_verdict_waits_for_52_weeks_and_then_needs_every_part_of_the_bar():
    idx = pd.date_range("2026-11-22", periods=400)
    rng = np.random.default_rng(2)
    base = pd.Series(rng.normal(0, 0.01, len(idx)), index=idx)
    good = base + 0.004
    v = pi.carry_verdict(good.iloc[:200], {"monday": base.iloc[:200]})
    assert v["verdict"] == "COLLECTING" and v["read_due"]
    v = pi.carry_verdict(good, {"monday": base})
    assert v["verdict"] == "CANDIDATE" and v["paired_nw_t"] >= 2
    assert pi.carry_verdict(good, {"monday": good + 0.001})["verdict"] == "FAILED"       # does not beat its comparator
    both = {"monday": base, "seven": good + 0.001}
    assert pi.carry_verdict(good, both)["verdict"] == "FAILED"
    assert pi.carry_verdict(good, both, must_beat=("monday",))["verdict"] == "CANDIDATE"    # glide's bar: the seven-tranche book is read beside it
    late = pd.concat([good.iloc[:364], pd.Series(-0.05, index=idx[364:])])
    assert pi.carry_verdict(late, {"monday": base})["verdict"] == "CANDIDATE"            # days after the decision decide nothing


def test_newey_west_t_is_the_plain_t_at_lag_zero_and_smaller_on_overlapping_data():
    rng = np.random.default_rng(1)
    x = pd.Series(rng.normal(0.1, 1, 500))
    assert pi.newey_west_t(x, 0) == pytest.approx(x.mean() / (x.std(ddof=0) / np.sqrt(len(x))))
    over = x.rolling(7).mean().dropna()
    assert pi.newey_west_t(over, 7) < pi.newey_west_t(over, 0)


def test_a_book_that_is_off_does_nothing_and_writes_nothing(tmp_path):
    calls = []
    out = pi.tick(NOW, tmp_path / "ideas", tmp_path / "live", tmp_path / "v", tmp_path / "raw", fetch=lambda b: calls.append(b), twin=lambda **k: calls.append(k))
    assert out == {"status": "off", "books": {}} and not calls and not (tmp_path / "ideas").exists()
    assert pt.tick(NOW, ideas=tmp_path / "ideas", state=tmp_path / "twin") == {"status": "off"} and not (tmp_path / "twin").exists()
    assert all("off" in line for line in pi.status_lines(tmp_path / "ideas"))


def test_the_switch_keeps_its_start_and_one_failing_book_does_not_stop_the_others(tmp_path):
    ideas = tmp_path / "ideas"
    pi.enable("carry_glide_late", ideas, pd.Timestamp("2026-11-21 12:00"))
    pi.enable("pilot_twin", ideas, pd.Timestamp("2026-11-21 12:00"))
    pi.enable("carry_glide_late", ideas, pd.Timestamp("2026-12-25 12:00"))             # thrown again: the first time stands
    assert pi.switched_on("carry_glide_late", ideas) == pd.Timestamp("2026-11-21 12:00")
    with pytest.raises(ValueError):
        pi.enable("not_a_book", ideas)
    d = panel(end="2026-12-20")
    import apex.fund.paper_ideas as mod

    def boom(**k):
        raise RuntimeError("twin down")
    real = mod.live_carry_inputs
    mod.live_carry_inputs = lambda now, live, fetch: d
    try:
        out = pi.tick(pd.Timestamp("2026-12-21 01:00"), ideas, tmp_path / "live", tmp_path / "v", tmp_path / "raw", fetch=lambda b: {}, twin=boom)
    finally:
        mod.live_carry_inputs = real
    assert out["books"]["pilot_twin"]["error"].startswith("RuntimeError")
    g = out["books"]["carry_glide_late"]
    assert g["first_day"] == "2026-11-22" and g["days"] == len(pd.read_parquet(ideas / "carry_glide_late_daily.parquet")) == 29
    for k in ("monday", "seven"):
        assert (ideas / f"carry_glide_late_{k}_daily.parquet").exists()
    assert "net_vol10" in pd.read_parquet(ideas / "carry_glide_late_daily.parquet").columns
    assert json.loads((ideas / "summary.json").read_text())["books"]["carry_glide_late"]["verdict"] == "COLLECTING"
    lines = pi.status_lines(ideas)
    assert lines[2].startswith("carry_glide_late: 29 days") and "failed" in lines[0] and "off" in lines[1]
    stored = pd.read_parquet(ideas / "carry_glide_late_daily.parquet")
    d2 = {**d, "P": d["P"] * 1.5}                                                    # a re-simulation that differs cannot revise a stored day
    mod.live_carry_inputs = lambda now, live, fetch: d2
    try:
        pi.tick(pd.Timestamp("2026-12-21 02:00"), ideas, tmp_path / "live", tmp_path / "v", tmp_path / "raw", fetch=lambda b: {}, twin=boom)
    finally:
        mod.live_carry_inputs = real
    pd.testing.assert_frame_equal(pd.read_parquet(ideas / "carry_glide_late_daily.parquet"), stored)


# ------------------------------------------------------------------------------------------------ pilot_twin
CFG = {**mn.DEFAULTS, "runner": "stack_core", "builder": True, "hedge": False, "cap_usd": 5000.0, "max_dd": 0.10, "max_day": 0.03}


def test_pilot_twin_takes_the_pilots_limits_from_mainnet_by_import_not_by_copy(tmp_path, monkeypatch):
    kw = pt.twin_kwargs(CFG, tmp_path)
    assert (kw["limits"].max_gross, kw["limits"].max_coin, kw["limits"].max_turnover) == (mn.MAX_GROSS, mn.MAX_COIN, mn.MAX_TURNOVER)
    assert kw["hedge"] is False and kw["max_dd"] == CFG["max_dd"] and kw["extras"] is se._core_extras and kw["targets_path"] == hx.TARGETS
    monkeypatch.setattr(mn, "MAX_COIN", 0.07)
    monkeypatch.setattr(mn, "MAX_GROSS", 1.5)
    kw = pt.twin_kwargs(CFG, tmp_path)
    assert kw["limits"].max_coin == 0.07 and kw["limits"].max_gross == 1.5
    for name in ("MAX_COIN", "MAX_GROSS", "MAX_TURNOVER", "MAINNET_CORE_CARRY_MULT", "MIN_ORDER_USD"):
        assert not hasattr(pt, name)
    assert pt.TwinVenue.min_order_usd == mn.MIN_ORDER_USD


def test_pilot_twin_carry_is_the_pilots_multiplier_throttled_on_its_own_book(tmp_path, monkeypatch):
    twin = tmp_path / "twin"
    twin.mkdir()
    (twin / "risk.json").write_text('{"peak": 100.0}')
    kw = pt.twin_kwargs(CFG, twin)
    assert se._carry_kw(kw["carry_scale"], lambda: 90.0, twin) == {"equity": 90.0, "book": twin}      # stack_exec.run hands it this book's equity
    k, note = kw["carry_scale"](NOW, **se._carry_kw(kw["carry_scale"], lambda: 90.0, twin))
    assert k == pytest.approx(mn.MAINNET_CORE_CARRY_MULT * (1 - 0.10 / 0.25)) and "throttled" in note
    monkeypatch.setattr(mn, "MAINNET_CORE_CARRY_MULT", 2.0)
    assert pt.twin_kwargs(CFG, twin)["carry_scale"](NOW, equity=100.0, book=twin)[0] == pytest.approx(2.0)


class World:
    """A pilot on paper: a targets file, the config, prices the test moves, no funding, no network."""

    def __init__(self, root: Path, monkeypatch, coins=32):
        monkeypatch.chdir(root)
        monkeypatch.setattr(se, "margin_modes", lambda *a, **k: self.modes)
        monkeypatch.setattr(se, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
        monkeypatch.setattr(se, "_core_extras", lambda now: ({}, []))
        monkeypatch.setattr(hx, "CONFIRM_S", 0)
        self.coins = [f"C{i:02d}" for i in range(coins)]
        self.mids = {"HYPE": 30.0, **{c: 10.0 + i for i, c in enumerate(self.coins)}, "ISO": 5.0, "xyz:GOLD": 100.0, "xyz:OTHER": 50.0}
        self.modes = {"ISO": {"mode": "strictIsolated"}, "xyz:GOLD": {"mode": "cross"}, "xyz:OTHER": {"mode": "noCross"}}
        perps = {c: (0.02 if i % 2 else -0.02) for i, c in enumerate(self.coins)}
        perps.update({"ISO": 0.02, "xyz:GOLD": 0.02, "xyz:OTHER": 0.02})
        self.perps = perps
        self.ideas, self.state = root / "state/fund/paper_ideas", root / "state/hl_core_exec/pilot_twin"
        self.targets(pd.Timestamp("2026-11-21"))

    def targets(self, as_of):
        p = Path(hx.TARGETS)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"as_of": str(as_of.date()), "capital": 0, "binance_sleeve_perps": self.perps,
                                 "hype_sleeve": {"spot_HYPE": 0.33, "perp_HYPE": -0.33}}), encoding="utf-8")

    def make(self, state, now, cfg):
        return pt.TwinVenue(state, now, cfg["cap_usd"], builder=mn.builder_markets(mn.UNIFIED, cfg, self.modes), modes=self.modes,
                            mids_fn=lambda: dict(self.mids), rates_fn=lambda: {c: 0.0 for c in self.mids})

    def tick(self, now, other=Path("nowhere")):
        return pt.tick(now, ideas=self.ideas, state=self.state, cfg=CFG, make=self.make, other=other)


def test_pilot_twin_holds_the_pilots_clipped_book_and_refuses_what_the_venue_refuses(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    pi.enable("pilot_twin", w.ideas, pd.Timestamp("2026-11-21 12:00"))
    assert w.tick(pd.Timestamp("2026-11-21 13:06"))["status"] == "waiting" and not w.state.exists()     # nothing before its first day
    w.targets(pd.Timestamp("2026-11-21"))
    out = w.tick(pd.Timestamp("2026-11-22 00:06"))
    book = json.loads((w.state / "paper_venue.json").read_text())
    held = {c: q * w.mids[c] / 5000.0 for c, q in book["qty"].items()}
    assert "ISO" not in held and "xyz:OTHER" not in held and "HYPE" not in held     # isolated-only, a builder market not allowed, no hedge
    assert held["xyz:GOLD"] == pytest.approx(mn.MAX_COIN, rel=0.02)                  # 0.02 x 2 x 3 = 0.12, clipped to the cap
    assert max(abs(x) for x in held.values()) <= mn.MAX_COIN * 1.0001 and sum(abs(x) for x in held.values()) <= mn.MAX_GROSS + 1e-6
    assert out["legs_at_cap"] == len(held) and out["status"] == "traded"
    from apex.desk.execution import tiered_cost_bp
    cost = sum(abs(q) * w.mids[c] * tiered_cost_bp(c) * 1e-4 for c, q in book["qty"].items())
    assert book["equity"] == pytest.approx(5000.0 - cost)
    mark = json.loads((w.ideas / "pilot_twin_marks.jsonl").read_text().splitlines()[-1])
    assert mark["not_openable"] == 2 and mark["gross"] == pytest.approx(sum(abs(x) for x in held.values()) * 5000.0 / book["equity"], abs=1e-3)
    v = w.make(w.state, pd.Timestamp("2026-11-22 01:00"), CFG)                       # the venue itself, as MainnetVenue.submit refuses
    from apex.desk.execution import Order
    assert v.submit(Order("ISO", 1, 10.0, False, 5.0, "x")).error.startswith("skipped: not open")
    assert v.submit(Order("C01", 1, 0.5, False, 11.0, "y")).error == "below venue minimum 10"     # $5.50
    assert v.submit(Order("C01", -1, 0.5, True, 11.0, "z")).ok                        # a reduction always goes


def test_pilot_twin_records_its_days_and_a_trip_then_starts_again(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    pi.enable("pilot_twin", w.ideas, pd.Timestamp("2026-11-21 12:00"))
    w.tick(pd.Timestamp("2026-11-22 00:06"))
    for c in w.coins:
        w.mids[c] *= 1.01 if w.perps[c] > 0 else 0.99                                  # every leg earns 1 %
    w.tick(pd.Timestamp("2026-11-22 23:06"))
    w.tick(pd.Timestamp("2026-11-23 00:06"))
    r = pd.read_parquet(w.ideas / "pilot_twin_daily.parquet")
    eq = json.loads((w.ideas / "pilot_twin_marks.jsonl").read_text().splitlines()[1])["equity"]
    assert r.index.tolist() == [pd.Timestamp("2026-11-22")] and r["net"].iloc[0] == pytest.approx(eq / 5000.0 - 1)     # entry cost included
    for c in w.coins:
        w.mids[c] *= 0.7 if w.perps[c] > 0 else 1.3                                    # a crash against every leg: past the 3 % day stop
    w.targets(pd.Timestamp("2026-11-23"))
    out = w.tick(pd.Timestamp("2026-11-23 05:06"))
    assert out["trips"] == 1 and json.loads((w.state / "risk.json").read_text())["tripped"]
    assert not json.loads((w.state / "paper_venue.json").read_text())["qty"]          # flattened
    w.targets(pd.Timestamp("2026-11-23"))
    assert w.tick(pd.Timestamp("2026-11-23 20:06"))["released"] is None              # held flat for 24 hours
    w.targets(pd.Timestamp("2026-11-23"))
    out = w.tick(pd.Timestamp("2026-11-24 06:06"))
    assert out["released"]["cleared_trip"].startswith("2026-11-23T05:06") and out["trips"] == 1
    st = json.loads((w.state / "risk.json").read_text())
    assert not st.get("tripped") and json.loads((w.state / "paper_venue.json").read_text())["qty"]       # trading again from a fresh peak
    assert out["verdict"] == "RECORDING" and out["read_on"] == "2027-01-17" and out["decide_on"] is None


# ------------------------------------------------------------------------------------------------ the scoreboard
def test_the_scoreboard_reads_the_books_from_their_own_folder(tmp_path):
    shadow, ideas = tmp_path / "state/fund/hl_shadow", tmp_path / "state/fund/paper_ideas"
    shadow.mkdir(parents=True)
    ideas.mkdir(parents=True)
    pd.DataFrame({"net": [0.01, -0.005]}, index=pd.date_range("2026-11-22", periods=2)).to_parquet(ideas / "carry_sameday_daily.parquet")
    files = {n: f for n, f, _ in sb.BOOKS}
    assert {n: files[n] for n in pi.NAMES} == {n: f"../paper_ideas/{n}" for n in pi.NAMES}
    r = sb.row("carry_sameday", files["carry_sameday"], shadow)
    assert r["days"] == 2 and r["total"] == pytest.approx(1.01 * 0.995 - 1)
    assert "carry_sameday" in "\n".join(sb.table(shadow)) and ("pilot_twin", "../paper_ideas/pilot_twin") in sb.RUNNERS


def test_pilot_twin_marks_the_stack_core_paper_book_beside_it_and_pairs_the_days(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    other = tmp_path / "stack_core"
    other.mkdir()
    (other / "paper_venue.json").write_text(json.dumps({"equity": 10000.0, "qty": {"C00": -200.0, "C01": 100.0}, "px": {"C00": 10.0, "C01": 11.0}}))
    pi.enable("pilot_twin", w.ideas, pd.Timestamp("2026-11-21 12:00"))
    for i, t in enumerate(("2026-11-22 00:06", "2026-11-22 23:06", "2026-11-23 23:06", "2026-11-24 23:06", "2026-11-25 00:06")):
        for c in w.coins:
            w.mids[c] *= 1.0 + 0.002 * (i % 2) * (1 if w.perps[c] > 0 else -1)
        w.targets(pd.Timestamp(t).floor("D") - pd.Timedelta(days=1))
        out = w.tick(pd.Timestamp(t), other=other)
    m = json.loads((w.ideas / "pilot_twin_marks.jsonl").read_text().splitlines()[0])["stack_core_paper"]
    assert m["equity"] == pytest.approx(10000.0) and m["gross"] == pytest.approx((2000 + 1100) / 10000.0, abs=1e-4)
    assert out["days"] == 3 and out["coverage"] == 1.0 and out["paired_days"] == 2 and out["paired_vs_stack_core_bp_day"] is not None
