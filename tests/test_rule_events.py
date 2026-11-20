"""apex/rule_events.py: delisting notices and their sector peers. Offline fixtures only: peers are picked and excluded as registered, the
measure enters after the release, a planted fall of the peers is found on development and its side fixed, and noise is not."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import rule_events as re_


def test_base_names_drop_the_quote_and_the_size_prefix():
    assert re_.base("XYZUSDT") == "XYZ" and re_.base("1000PEPEUSDT") == "PEPE" and re_.base("1MBABYDOGEUSDT") == "BABYDOGE"
    assert re_.base("1INCHUSDT") == "1INCH"                       # a "1" that is not a size prefix stays


def test_floor_mask_is_the_same_as_warned_shorts():
    from apex import hl_notice
    idx = pd.date_range("2024-01-01", periods=120, freq="D")
    P = pd.DataFrame({"AUSDT": np.r_[np.full(10, np.nan), np.ones(110)], "BUSDT": 1.0}, index=idx)
    Q = pd.DataFrame({"AUSDT": 3e6, "BUSDT": np.linspace(0, 4e6, 120)}, index=idx)
    pd.testing.assert_frame_equal(re_.floor_mask(P, Q), hl_notice.floor_mask(P, Q))
    assert re_.FLOOR == hl_notice.FLOOR and re_.MIN_AGE == hl_notice.MIN_AGE


def _frame(day, cols, val=True):
    return pd.DataFrame(val, index=pd.DatetimeIndex([day]), columns=cols)


def test_peers_rank_by_shared_sectors_then_volume_and_keep_the_rules():
    day = pd.Timestamp("2024-05-01")
    cols = ["GONEUSDT", "AUSDT", "BUSDT", "CUSDT", "DUSDT", "BTCUSDT", "NOISYUSDT", "THINUSDT"]
    sectors = {"s1": {"GONE", "A", "B", "C", "BTC", "NOISY", "THIN"}, "s2": {"GONE", "B"}, "s3": {"D"}}
    elig = _frame(day, cols)
    elig["THINUSDT"] = False
    liq = pd.DataFrame([[1, 5, 1, 9, 9, 9, 9, 9]], index=pd.DatetimeIndex([day]), columns=cols, dtype=float)
    noticed = {"NOISYUSDT": [day - pd.Timedelta(days=10)]}
    p = re_.peers("GONEUSDT", day, sectors, elig, liq, noticed)
    assert p == ["BUSDT", "CUSDT", "AUSDT"]          # B shares two sectors; C before A on volume; BTC is the hedge; NOISY had a notice; THIN under the floor
    assert re_.peers("ZZZUSDT", day, sectors, elig, liq, noticed) == []


def test_window_enters_at_the_close_and_nets_btc_and_funding():
    idx = pd.date_range("2024-01-01", periods=10, freq="D")
    P = pd.DataFrame({"BTCUSDT": 100.0, "AUSDT": [10, 10, 9, 9, 9, 9, 9, 9, 9, 9], "BUSDT": [20, 20, 20, 18, 18, 18, 18, 18, 18, 18]}, index=idx, dtype=float)
    F = pd.DataFrame(0.0, index=idx, columns=P.columns)
    F.loc[idx[2], "AUSDT"] = 0.001
    r, f = re_.window(P, F, ["AUSDT", "BUSDT"], idx[1], 3)
    assert r == pytest.approx(-0.10) and f == pytest.approx(0.0005)
    assert re_.window(P, F, ["AUSDT", "BUSDT"], idx[8], 3) is None
    t = re_.trade(pd.DataFrame({"ar_7": [r], "fund_7": [f], "ar_late": [r], "fund_late": [f]}), -1.0)
    assert t.iloc[0] == pytest.approx(0.10 + 0.0005 - re_.COST_RT)   # short peers: gains the fall and is paid the peers' funding


def world(seed=0, effect=-0.02, n_days=1300, n_coins=40, n_events=60):
    """40 coins in 5 sectors of 8; a delisting every few weeks on a coin of one sector. With `effect`, the other coins of its sector move
    by `effect` a day for 7 days after the notice's close."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-01", periods=n_days, freq="D")
    cols = [f"C{i}USDT" for i in range(n_coins)] + ["BTCUSDT"]
    R = pd.DataFrame(rng.normal(0, 0.02, (n_days, n_coins + 1)), index=idx, columns=cols)
    R["BTCUSDT"] = rng.normal(0, 0.005, n_days)
    sectors = {f"s{k}": {f"C{i}" for i in range(8 * k, 8 * k + 8)} for k in range(5)}
    days = sorted(rng.choice(np.arange(120, n_days - 30), n_events, replace=False))
    rows = []
    for j, d in enumerate(days):
        k = j % 5
        gone = f"C{8 * k}USDT"
        day = idx[d]
        rows.append({"date": day, "released": day + pd.Timedelta(hours=10), "kind": "delist", "coin": gone, "title": "Binance Will Delist"})
        if effect:
            for i in range(8 * k + 1, 8 * k + 8):
                R.iloc[d + 1:d + 8, R.columns.get_loc(f"C{i}USDT")] += effect
    P = 100 * np.exp(R.cumsum())
    Q = pd.DataFrame(1e7, index=idx, columns=cols)
    F = pd.DataFrame(0.0001, index=idx, columns=cols)
    notices = pd.DataFrame(rows)
    return P, Q, F, notices, {k: sorted(v) for k, v in sectors.items()}


def _sectors(raw):
    return {k: set(v) for k, v in raw.items()}


def test_event_days_need_two_peers_and_are_split_two_thirds(tmp_path):
    P, Q, F, notices, sectors = world()
    elig = re_.floor_mask(P, Q)
    ev = re_.event_days(notices, _sectors(sectors), elig, Q.rolling(30, min_periods=20).median().shift(1))
    assert len(ev) == 60 and (ev["basket"].map(len) == 7).all()
    sp = re_.split_of(ev, tmp_path / "split.json")
    assert sp["dev_days"] == 40 and sp["holdout_days"] == 20
    again = re_.split_of(ev.iloc[:10], tmp_path / "split.json")       # frozen: a later, different event list does not move it
    assert again["split"] == sp["split"]


def test_a_planted_fall_passes_development_with_the_short_side_and_the_holdout_opens_once(tmp_path):
    P, Q, F, notices, sectors = world(effect=-0.02)
    kw = dict(P=P, Q=Q, F=F, notices=notices, sectors=_sectors(sectors), split_file=tmp_path / "s.json", opened=tmp_path / "o.txt",
              report=tmp_path / "r.json")
    out = re_.run("run", **kw)
    d = out["development"]
    assert d["passes"] and d["side"] == -1.0 and d["event_less_control"] < -0.05, d
    h = re_.run("run", open_holdout=True, **kw)["holdout"]
    assert h["side"] == -1.0 and h["passes"]
    assert (tmp_path / "o.txt").read_text().split() == [re_.NAME]


def test_noise_fails_and_its_holdout_stays_locked(tmp_path):
    P, Q, F, notices, sectors = world(seed=3, effect=0.0)
    kw = dict(P=P, Q=Q, F=F, notices=notices, sectors=_sectors(sectors), split_file=tmp_path / "s.json", opened=tmp_path / "o.txt",
              report=tmp_path / "r.json")
    assert not re_.run("run", **kw)["development"]["passes"]
    with pytest.raises(SystemExit):
        re_.run("run", open_holdout=True, **kw)
    assert not (tmp_path / "o.txt").exists()


def test_count_reads_no_return(tmp_path):
    P, Q, F, notices, sectors = world()
    out = re_.run("count", P=P, Q=Q, F=F * np.nan, notices=notices, sectors=_sectors(sectors), split_file=tmp_path / "s.json",
                  opened=tmp_path / "o.txt", report=tmp_path / "r.json")
    assert out["dev_event_days"] == 40 and "development" not in out and json.loads((tmp_path / "s.json").read_text())["dev_days"] == 40


def test_controls_keep_away_from_event_days():
    pool = pd.date_range("2024-01-01", periods=100, freq="D")
    far = re_.far_days(pool, [pd.Timestamp("2024-02-01")])
    assert all(abs((d - pd.Timestamp("2024-02-01")).days) >= re_.QUIET_DAYS for d in far) and len(far) == 100 - 27
