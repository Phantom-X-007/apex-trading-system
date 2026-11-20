"""apex/outcome_basis.py: the hedged outcome-vs-perp gap on recorded snapshots. Offline fixtures only: a planted gap at listing is found and
beats random entry times; a market with no gap gives no positions; the split freezes only once development has enough; the holdout waits."""
import json
import math

import numpy as np
import pandas as pd
import pytest

from apex import hl_outcomes as ho
from apex import outcome_basis as ob

T0 = pd.Timestamp("2026-11-02 00:00")


def _fair(px, K, var):
    return ho.fair_yes(px, K, var)


def synth(tmp_path, gap=0.6, days=20, sd_h=0.004, seed=0):
    """Hourly snapshots of one perp with 24-hour binaries listed every 6 hours, three strikes each, from day 3. The book sits at the
    model's fair value, except (gap > 0) in the hour it is listed, when Yes is offered at (1 - gap) of it. The last row before expiry shows
    the result, as the venue's book does before it is taken down."""
    rng = np.random.default_rng(seed)
    hours = pd.date_range(T0, periods=days * 24 + 1, freq="h")
    px = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, sd_h, len(hours)))), index=hours)
    rows, oid = [], 1
    listings = [T0 + pd.Timedelta(hours=72 + 6 * k) for k in range(int((days * 24 - 72 - 24) / 6))]
    for lt in listings:
        exp = lt + pd.Timedelta(hours=24)
        for m in (0.99, 1.0, 1.01):
            K = round(float(px[lt]) * m, 4)
            won = float(px[exp]) > K
            for t in pd.date_range(lt, exp - pd.Timedelta(hours=1), freq="h"):
                left = (exp - t) / pd.Timedelta(hours=1)
                f = _fair(float(px[t]), K, sd_h ** 2 * left)
                if t == exp - pd.Timedelta(hours=1):
                    bid, ask = (0.94, 0.96) if won else (0.04, 0.06)
                else:
                    mid = f * (1 - gap) if (gap and t == lt) else f
                    mid = min(max(mid, 0.03), 0.97)
                    bid, ask = mid - 0.02, mid + 0.02
                rows.append({"ts": t, "outcome": oid, "name": "template:binaryPrice", "description": "", "bid": bid, "ask": ask,
                             "bid_usd": 500.0, "ask_usd": 500.0, "perp": "BTC", "K": K, "expiry": exp, "px": float(px[t])})
            oid += 1
    for t in hours:                                    # a sports book every hour keeps the perp's price recorded through the warm-up
        rows.append({"ts": t, "outcome": 99999, "name": "template:sportsContestWinner", "description": "", "bid": 0.4, "ask": 0.6,
                     "bid_usd": 50.0, "ask_usd": 50.0, "perp": "BTC", "K": np.nan, "expiry": pd.NaT, "px": float(px[t])})
    d = pd.DataFrame(rows)
    root = tmp_path / "outcomes"
    root.mkdir(parents=True, exist_ok=True)
    for day, g in d.groupby(d["ts"].dt.date):
        g.to_parquet(root / f"{day}.parquet")
    return root, px


def test_delta_is_the_slope_of_the_fair_value():
    px, K, var = 100.0, 101.0, 0.0004
    h = 1e-4
    num = (ho.fair_yes(px + h, K, var) - ho.fair_yes(px - h, K, var)) / (2 * h)
    assert ob.delta(px, K, var) == pytest.approx(num, rel=1e-4)
    assert ob.delta(px, K, 0.0) == 0.0


def test_fees_come_from_the_venue_profile_and_builder_markets_pay_the_standard_rate():
    from apex.venue_profiles import profile
    assert ob.perp_cost_bp("BTC") == profile("hyperliquid").taker_bp + ob.SLIP_BP
    assert ob.perp_cost_bp("xyz:GOLD") == 9.0 + ob.SLIP_BP
    from apex import hl_xyz
    assert ob.BUILDER_TAKER_BP == hl_xyz.STANDARD_TAKER_BP and ob.OUTCOME_FEE == 0.0


def test_settled_needs_the_book_gone_for_an_hour():
    s = pd.DataFrame({"ts": pd.to_datetime(["2026-11-10 10:00", "2026-11-10 10:00", "2026-11-10 11:30", "2026-11-10 12:00"]),
                      "outcome": [1, 2, 2, 3], "bid": [0.94, 0.5, 0.03, 0.5], "ask": [0.96, 0.6, 0.05, 0.6]})
    assert ob.settled(s) == {1: 1.0}                     # 2 left only 30 minutes ago; 3 is still listed


def test_a_flat_perp_and_a_won_yes_pays_the_shares_less_costs():
    idx = pd.date_range("2026-11-10 00:00", periods=25, freq="h")
    px = pd.Series(100.0, index=idx)
    r = ob.simulate("yes", 0.40, 100.0, idx[-1], idx[0], 100.0, (1e-5, 1e-5), px, payoff=1.0, perp="BTC")
    assert r["hedge_pnl"] == 0.0
    assert r["unhedged"] == pytest.approx(100 / 0.40 / 100 - 1)
    assert r["net"] == pytest.approx(r["unhedged"] - r["perp_cost"] - r["funding"])
    assert r["perp_cost"] > 0 and r["hedge_trades"] >= 1
    no = ob.simulate("no", 0.60, 100.0, idx[-1], idx[0], 100.0, (1e-5, 1e-5), px, payoff=1.0, perp="BTC")
    assert no["unhedged"] == pytest.approx(-1.0)        # No loses when Yes settles


def test_the_hedge_takes_out_most_of_the_perps_move():
    idx = pd.date_range("2026-11-10 00:00", periods=25, freq="h")
    up = pd.Series(np.linspace(100, 103, 25), index=idx)
    r = ob.simulate("no", 0.5, 101.0, idx[-1], idx[0], 100.0, (4e-5, 4e-5), up, payoff=1.0, perp="BTC")
    assert r["hedge_pnl"] > 0                            # long No is short the perp's direction; the hedge is long the perp
    assert ob.simulate("yes", 0.5, 101.0, idx[-1], idx[0], 100.0, (4e-5, 4e-5), up.iloc[:10], payoff=1.0) is None   # no closing price


def test_hedge_is_capped_and_last_hour_is_held():
    idx = pd.date_range("2026-11-10 00:00", periods=5, freq="h")
    px = pd.Series(100.0, index=idx)
    pts = ob.hedge_points(px, idx[0], idx[-1])
    assert [t for t, _ in pts] == list(idx[1:4])        # 01:00 to 03:00; 04:00 is expiry, inside the last hour
    r = ob.simulate("yes", 0.5, 100.0, idx[-1], idx[0], 100.0, (1e-8, 1e-8), px, payoff=0.0, perp="BTC")
    assert r["perp_cost"] <= 2 * ob.HEDGE_CAP * (ob.perp_cost_bp("BTC") * 1e-4) + 1e-12   # in at the cap and out, nothing between


def test_control_seeds_are_fixed_by_the_outcome():
    assert ob.control_draws(7) == ob.control_draws(7) and ob.control_draws(7) != ob.control_draws(8)
    assert len(ob.control_draws(7)) == ob.CONTROL_DRAWS


def test_entries_need_a_recorded_variance_and_take_an_outcome_once(tmp_path):
    root, _ = synth(tmp_path)
    snaps = ob.load(root)
    prices = ob.perp_prices(snaps)
    v = ob.Vars(prices)
    assert v.at("BTC", T0 + pd.Timedelta(hours=40)) is None          # under 72 hourly returns recorded
    assert v.at("BTC", T0 + pd.Timedelta(hours=80)) is not None
    e = ob.entries(snaps, v)
    assert len(e) and e["outcome"].is_unique and (e["ts"] >= T0 + pd.Timedelta(hours=72)).all()


def test_a_planted_gap_passes_development_and_beats_random_entry_times(tmp_path):
    root, _ = synth(tmp_path)
    split, opened, report = tmp_path / "split.json", tmp_path / "opened.txt", tmp_path / "r.json"
    out = ob.run(root=root, split_file=split, opened=opened, report=report)
    d = out["development"]
    assert d["positions"] >= ob.MIN_DEV_POSITIONS and d["passes"], d
    assert d["beat_control"] > 0 and d["mean_net"] > d["control_mean"]
    assert split.exists() and json.loads(split.read_text())["split"] == out["split"]["split"]
    with pytest.raises(SystemExit):                                   # the holdout's last positions have not had their week to settle
        ob.run(open_holdout=True, root=root, split_file=split, opened=opened, report=report)
    assert not opened.exists()


def test_no_gap_gives_nothing_to_trade_and_no_frozen_split(tmp_path):
    root, _ = synth(tmp_path, gap=0.0, seed=1)
    split = tmp_path / "split.json"
    out = ob.run(root=root, split_file=split, opened=tmp_path / "o.txt", report=tmp_path / "r.json")
    assert out["verdict"] == "COLLECTING" and not split.exists()


def test_group_t_counts_strikes_of_one_expiry_once():
    x = pd.Series([1.0, 1.0, 1.0, -1.0])
    g = pd.Series(["a", "a", "a", "b"])
    mean, t, n = ob.group_t(x, g)
    assert mean == 0.5 and n == 2 and t == 0.0
