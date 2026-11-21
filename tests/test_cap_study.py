"""apex/cap_study.py on synthetic weights and returns: the clipping is risk.review's, the metrics are right, and nothing reads ahead."""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex import cap_study as cs
from apex.desk.risk import RiskLimits, review
from apex.fund import estate_shadow as es
from apex.live import mainnet as mn
from apex.live import stack_exec as se

BAND_COINS = ("BTC", "ETH", "SOL")


def synth(days: int = 200, n: int = 24, seed: int = 1, start: str = "2024-01-01") -> dict:
    """A daily Hyperliquid-like panel (close, volume, funding, open/high/low), Binance funding for the signal and 1h bars for three lab coins."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=days, freq="D")
    coins = list(BAND_COINS) + [f"C{k:02d}" for k in range(n - len(BAND_COINS))]
    r = rng.normal(0, 0.04, (days, n))
    P = pd.DataFrame(100 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=coins)
    O = P.shift(1) * (1 + rng.normal(0, 0.005, (days, n)))
    O.iloc[0] = P.iloc[0]
    H = np.maximum(O, P) * (1 + np.abs(rng.normal(0, 0.03, (days, n))))
    L = np.minimum(O, P) * (1 - np.abs(rng.normal(0, 0.03, (days, n))))
    V = pd.DataFrame(np.outer(np.ones(days), np.linspace(5e7, 2e6, n)) * (1 + 0.1 * rng.random((days, n))), index=idx, columns=coins)
    F = pd.DataFrame(rng.normal(1e-4, 2e-4, (days, n)), index=idx, columns=coins)
    level = rng.normal(0, 3e-4, n)
    BF = pd.DataFrame(level + rng.normal(0, 1e-4, (days, n)), index=idx, columns=coins)
    hours = pd.date_range(start, periods=days * 24, freq="h")
    bars = {}
    for c in BAND_COINS:
        cl = 100 * np.exp(np.cumsum(rng.normal(0.0002, 0.008, len(hours))))
        op = np.r_[cl[0], cl[:-1]]
        bars[c] = pd.DataFrame({"open": op, "high": np.maximum(op, cl) * 1.002, "low": np.minimum(op, cl) * 0.998, "close": cl,
                                "volume": 1000 + rng.random(len(hours))}, index=hours)
    return {"P": P, "V": V, "F": F, "O": O, "H": H, "L": L, "BF": BF, "bars": bars}


@pytest.fixture(scope="module")
def data():
    return synth()


@pytest.fixture(scope="module")
def prep(data):
    return cs.prepare(data)


# ------------------------------------------------------------------------------------------------ the limits and the clipping
def test_limits_are_the_pilots():
    lim = cs.limits_for(0.05)
    assert lim == RiskLimits(max_gross=mn.MAX_GROSS, max_coin=0.05, max_turnover=mn.MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h)
    assert (mn.MAX_GROSS, mn.MAX_TURNOVER, mn.MAINNET_CORE_CARRY_MULT, se.CORE_BAND_WEIGHT) == (2.0, 4.0, 3.0, 0.25)
    assert cs.limits_for(None).max_coin == se.LIMITS_MAX.max_coin
    assert cs.CAPS == (0.25, 0.10, 0.075, 0.05, 0.04, 0.03)


def _clip_by_hand(tgt: dict, cap: float, gross_cap: float = 2.0) -> dict:
    """The rule written out: each coin to the cap, then the whole book down to the gross cap."""
    out = {c: math.copysign(min(abs(v), cap), v) for c, v in tgt.items()}
    g = sum(abs(v) for v in out.values())
    return {c: v * gross_cap / g for c, v in out.items()} if g > gross_cap else out


def test_first_day_targets_and_clipping_match_review(prep):
    start = prep["P"].index[60]
    for cap in (0.25, 0.05, 0.03):
        wo: dict = {}
        sim = cs.simulate(prep, cap, start=start, end=prep["P"].index[-1], weights_out=wo)
        # day 0's targets by hand: hl_core's file (0.5 x weight x scale, 5 decimals), doubled, times 3 (no drawdown yet), plus the band cut to
        # its 10 % net cap
        w, s = prep["w"].loc[start], float(prep["scale"].loc[start])
        carry = {c: 2 * 3.0 * round(float(v) * s * 0.5, 5) for c, v in w.items() if v != 0}
        band = {c: float(v) for c, v in prep["band"].loc[start].items() if v != 0}
        net = sum(band.values())
        k = min(1.0, 0.10 / abs(net)) if net else 1.0
        tgt = dict(carry)
        for c, v in band.items():
            tgt[c] = tgt.get(c, 0.0) + v * k
        assert tgt and wo["asked"][0]["targets"] == pytest.approx(tgt, abs=1e-9)
        d = review(tgt, {}, 1.0, 0.0, cycle_id="t", limits=cs.limits_for(cap))
        got = wo["weights"].iloc[0]
        for c in got.index:
            assert got[c] == pytest.approx(d.targets.get(c, 0.0), abs=1e-12)
        assert d.targets == pytest.approx(_clip_by_hand(tgt, cap), abs=1e-12)
        assert sim["pre_clip_gross"].iloc[0] == pytest.approx(sum(abs(v) for v in tgt.values()))


def test_every_day_is_review_of_its_targets(prep):
    wo: dict = {}
    start = prep["P"].index[60]
    cs.simulate(prep, 0.05, start=start, end=prep["P"].index[-1], weights_out=wo)
    W = wo["weights"]
    for i, a in enumerate(wo["asked"]):
        d = review(a["targets"], a["current"], 1.0, 0.0, cycle_id="t", limits=cs.limits_for(0.05))
        want = pd.Series(d.targets).reindex(W.columns).fillna(0.0) if d.approved else pd.Series(a["current"]).reindex(W.columns).fillna(0.0)
        assert np.allclose(W.iloc[i].to_numpy(), want.to_numpy(), atol=1e-12)
    assert (W.abs().max(axis=1) <= 0.05 + 1e-12).all()
    assert (W.abs().sum(axis=1) <= 2.0 + 1e-9).all()


def test_gross_scaled_to_two_when_the_cap_is_loose(prep):
    start = prep["P"].index[60]
    sim = cs.simulate(prep, None, start=start, end=prep["P"].index[-1], mult=30.0)
    big = sim["pre_clip_gross"] > 2.0
    assert big.any()
    assert np.allclose(sim.loc[big, "gross"], 2.0)


def test_turnover_over_the_limit_holds_the_cycle():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    p = _tiny(idx, {"A": -1.0, "B": -1.0})            # 2x short
    p["P"].loc[idx[1:]] = 110.0                        # both up 10 %: the book loses 20 % and each short drifts to 1.375x equity
    p["w"].iloc[1:] = [5.0, 5.0]                       # the targets flip long; throttled to 1/5 and cut to 2x gross: turnover 4.75
    sim = cs.simulate(p, None, start=idx[0], end=idx[-1], mult=1.0)
    assert sim["held"].iloc[1] and sim["turnover"].iloc[1] == 0.0
    assert sim["gross"].iloc[1] == pytest.approx(2.75)  # held where it is: review sends nothing, no exit either
    assert not sim["held"].iloc[0]


# ------------------------------------------------------------------------------------------------ accounting on a hand-made book
def _tiny(idx, w0: dict, scale: float = 1.0) -> dict:
    """Two coins whose book weights are w0 exactly at multiplier 1 (core_targets' 0.5 x stack_targets' 2), no band, no funding, flat prices."""
    cols = list(w0)
    P = pd.DataFrame(100.0, index=idx, columns=cols)
    z = pd.DataFrame(0.0, index=idx, columns=cols)
    w = pd.DataFrame([list(w0.values())] * len(idx), index=idx, columns=cols, dtype=float)
    return {"P": P, "F": z.copy(), "O": P.copy(), "H": P.copy(), "L": P.copy(), "w": w, "scale": pd.Series(scale, index=idx),
            "band": pd.DataFrame(index=idx), "bp": pd.DataFrame(6.5, index=idx, columns=cols)}


def test_returns_costs_drift_and_stops_by_hand():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    p = _tiny(idx, {"A": 0.04, "B": -0.04})
    # day 1: A opens -1 %, trades down to -12 %, closes -5 %; B closes +2 % with a high of +3 %
    p["P"].loc[idx[1:], "A"] = 95.0
    p["O"].loc[idx[1], "A"], p["H"].loc[idx[1], "A"], p["L"].loc[idx[1], "A"] = 99.0, 99.0, 88.0
    p["P"].loc[idx[1:], "B"] = 102.0
    p["O"].loc[idx[1], "B"], p["H"].loc[idx[1], "B"], p["L"].loc[idx[1], "B"] = 100.0, 103.0, 100.0
    p["O"].loc[idx[2]], p["H"].loc[idx[2]], p["L"].loc[idx[2]] = p["P"].loc[idx[2]], p["P"].loc[idx[2]], p["P"].loc[idx[2]]
    sim = cs.simulate(p, 0.25, start=idx[0], end=idx[-1], mult=1.0)
    bp = 6.5e-4
    assert sim["ret"].iloc[0] == pytest.approx(-0.08 * bp)                     # opening 4 % long and 4 % short
    pnl = 0.04 * -0.05 + -0.04 * 0.02
    a, b = 0.04 * 0.95 / (1 + pnl), -0.04 * 1.02 / (1 + pnl)                     # drifted, then traded back to 4 % each
    cost = (abs(0.04 - a) + abs(-0.04 - b)) * bp
    assert sim["ret"].iloc[1] == pytest.approx((1 + pnl) * (1 - cost) - 1)
    assert sim["turnover"].iloc[1] == pytest.approx(abs(0.04 - a) + abs(-0.04 - b))
    assert sim["worst_coin"].iloc[1] == pytest.approx(-0.002) and sim["worst_coin_name"].iloc[1] == "A"
    assert sim["stop_n"].iloc[1] == 1                                           # A's low passed 10 %; B's high did not
    assert sim["stop_loss"].iloc[1] == pytest.approx(0.04 * -0.10)
    assert sim["stop_net"].iloc[1] == pytest.approx(0.04 * -0.10 - 0.04 * -0.05 - 2 * 0.04 * bp)
    assert sim["wstop_n"].iloc[1] == 0                                          # by weight: 0.5 % / 4 % = 12.5 %, not reached at -12 %
    m = cs.metrics(sim, 0.25)
    assert m["worst_coin_day"] == pytest.approx(0.002) and m["worst_coin_day_coin"] == "A"
    assert m["stop10_fires"] == 1 and m["stop10_loss_per_position"] == pytest.approx(0.025)


def test_throttle_follows_the_books_own_drawdown():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    p = _tiny(idx, {"A": 0.25, "B": 0.25})
    p["P"].loc[idx[1:]] = 80.0                                                   # both longs lose 20 %: the book about 10 %
    sim = cs.simulate(p, 0.25, start=idx[0], end=idx[-1], mult=1.0)
    eq = (1 + sim["ret"]).cumprod()
    eq_pre = eq.iloc[0] * (1 + 0.5 * -0.2)
    dd = 1 - eq_pre / 1.0
    assert sim["carry_k"].iloc[0] == 1.0
    assert sim["carry_k"].iloc[1] == pytest.approx(1 - dd / 0.25)


def test_a_coin_whose_price_stops_is_closed_at_its_last_price_with_the_penalty():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    p = _tiny(idx, {"A": 0.04, "B": -0.04})
    p["P"].loc[idx[1:], "A"] = np.nan
    sim = cs.simulate(p, 0.25, start=idx[0], end=idx[-1], mult=1.0)
    assert sim["ret"].iloc[1] == pytest.approx(-0.04 * cs.DELIST_PENALTY_BP * 1e-4, abs=1e-8)   # less a hair of throttle trading
    assert sim["gross"].iloc[1] == pytest.approx(0.04, abs=1e-4) and sim["max_w"].iloc[1] == pytest.approx(0.04, abs=1e-4)


def test_stop_fill_and_distance_by_weight():
    assert cs.stop_fill(0.05, 100, 98, 101, 89, 0.10) == pytest.approx(-0.10)
    assert cs.stop_fill(0.05, 100, 85, 90, 84, 0.10) == pytest.approx(-0.15)     # opened past the trigger: filled at the open
    assert cs.stop_fill(0.05, 100, 98, 101, 91, 0.10) is None
    assert cs.stop_fill(-0.05, 100, 101, 111, 99, 0.10) == pytest.approx(0.10)
    assert cs.stop_fill(-0.05, 100, 115, 116, 99, 0.10) == pytest.approx(0.15)
    assert cs.stop_fill(0.0, 100, 50, 50, 50, 0.10) is None
    assert cs.weight_dist(0.05) == pytest.approx(0.10)
    assert cs.weight_dist(0.04) == pytest.approx(0.125)
    assert cs.weight_dist(0.01) == pytest.approx(0.20)
    assert cs.weight_dist(-0.25) == pytest.approx(0.10)


# ------------------------------------------------------------------------------------------------ metrics
def test_metrics_on_a_known_series():
    idx = pd.date_range("2024-01-01", periods=10, freq="D")
    r = pd.Series([0.10, -0.50, 0.20, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.01], index=idx)
    assert cs.max_drawdown(r) == pytest.approx(0.5)
    assert cs.max_drawdown(pd.Series([-0.1, 0.05], index=idx[:2])) == pytest.approx(0.1)     # the start counts as a peak
    wk = min(np.prod(1 + r.iloc[i:i + 7]) - 1 for i in range(4))
    assert cs.worst_week(r) == pytest.approx(wk)
    c = pd.Series(0.001, index=pd.date_range("2024-01-01", periods=730, freq="D"))
    assert cs.annual(c) == pytest.approx(1.001 ** 365 - 1)
    sim = pd.DataFrame({"ret": r, "gross": 1.5, "pre_clip_gross": 3.0, "turnover": 0.2, "carry_k": [3.0] * 9 + [2.0], "held": False,
                        "at_cap": 4, "worst_coin": [0.0, -0.012, -0.003] + [0.0] * 7, "worst_coin_name": ["", "X", "Y"] + [""] * 7,
                        "max_w": 0.05, "stop_n": [0, 2] + [0] * 8, "stop_loss": [0.0, -0.01] + [0.0] * 8, "stop_net": [0.0, -0.002] + [0.0] * 8,
                        "wstop_n": 0, "wstop_loss": 0.0, "wstop_net": 0.0}, index=idx)
    m = cs.metrics(sim, 0.05)
    assert m["max_dd"] == pytest.approx(0.5) and m["worst_day"] == pytest.approx(-0.5)
    assert m["worst_coin_day"] == pytest.approx(0.012) and m["worst_coin_day_coin"] == "X" and m["worst_coin_day_on"] == "2024-01-02"
    assert m["stop10_fires"] == 2 and m["stop10_loss_total"] == pytest.approx(-0.01) and m["stop10_loss_mean"] == pytest.approx(-0.005)
    assert m["avg_gross"] == pytest.approx(1.5) and m["turnover_annual"] == pytest.approx(73.0)
    assert m["days_throttled"] == 1 and m["pilot_3pct_day_hits"] == 1 and m["pilot_10pct_dd_first_hit"] == "2024-01-02"
    assert m["sharpe"] == pytest.approx(float(r.mean() / r.std(ddof=1) * math.sqrt(365)), abs=1e-3)
    assert m["stop10_loss_per_position"] == pytest.approx(0.005)
    assert not cs.passes(m)


def test_the_bar_picks_the_largest_passing_cap():
    row = lambda cap, coin, dd: {"cap": cap, "worst_coin_day": coin, "max_dd": dd}
    rows = {"25%": row(0.25, 0.03, 0.12), "10%": row(0.10, 0.012, 0.08), "7.5%": row(0.075, 0.009, 0.09), "5%": row(0.05, 0.006, 0.07),
            cs.CONTROL: row(None, 0.001, 0.01)}
    assert cs.choose(rows) == 0.075
    assert cs.choose({"5%": row(0.05, 0.02, 0.05), cs.CONTROL: row(None, 0.0, 0.0)}) is None
    assert cs.passes(row(0.05, 0.0099, 0.10)) and not cs.passes(row(0.05, 0.01, 0.05)) and not cs.passes(row(0.05, 0.005, 0.1001))


# ------------------------------------------------------------------------------------------------ no look-ahead
def test_carry_signal_is_known_a_day_late():
    idx = pd.date_range("2024-01-01", periods=20, freq="D")
    bf = pd.DataFrame({"A": np.arange(20, dtype=float)}, index=idx)
    s = cs.carry_signal(bf)
    assert s["A"].iloc[10] == pytest.approx(-sum(range(3, 10)))                # days 3..9 for the decision at day 10's close
    bf2 = bf.copy()
    bf2.iloc[10:] = 1e6
    assert cs.carry_signal(bf2)["A"].iloc[10] == s["A"].iloc[10]


def _poison(d: dict, after: pd.Timestamp, seed: int = 9) -> dict:
    rng = np.random.default_rng(seed)
    out = {}
    for k, v in d.items():
        if k == "bars":
            out[k] = {}
            for c, b in v.items():
                b = b.copy()
                late = b.index >= after + pd.Timedelta(days=1)
                b.loc[late, ["open", "high", "low", "close"]] *= rng.uniform(0.3, 3.0, (int(late.sum()), 1))
                out[k][c] = b
        else:
            v = v.copy()
            late = v.index > after
            v.loc[late] = v.loc[late].to_numpy() * rng.uniform(0.2, 5.0, v.loc[late].shape)
            out[k] = v
    return out


def test_future_data_changes_nothing_before_it(data):
    t = data["P"].index[140]
    start, end = data["P"].index[60], data["P"].index[-1]
    a, b = cs.prepare(data), cs.prepare(_poison(data, t))
    for k in ("w", "scale", "band"):
        assert np.allclose(a[k].loc[:t].to_numpy(), b[k].loc[:t].to_numpy(), equal_nan=True), k
    wa, wb = {}, {}
    sa = cs.simulate(a, 0.05, start=start, end=end, weights_out=wa)
    sb = cs.simulate(b, 0.05, start=start, end=end, weights_out=wb)
    assert np.allclose(sa.loc[:t, "ret"], sb.loc[:t, "ret"]) and np.allclose(wa["weights"].loc[:t], wb["weights"].loc[:t])
    assert not np.allclose(sa.loc[t:, "ret"].iloc[2:], sb.loc[t:, "ret"].iloc[2:])     # the poison did reach the later days


def test_band_weights_use_only_bars_closed_by_the_day_end(data):
    day = data["P"].index[120]
    full = cs.band_daily(data["bars"])
    cut = cs.band_daily({c: b[b.index < day + pd.Timedelta(days=1)] for c, b in data["bars"].items()})
    assert np.allclose(full.loc[:day].to_numpy(), cut.loc[:day].to_numpy())
    per_coin_max = se.CORE_BAND_WEIGHT / len(es.BAYES_BAND_LENGTHS) / len(es.LAB_COINS) * 2.0 * len(es.BAYES_BAND_LENGTHS)
    assert (full.abs() <= per_coin_max + 1e-12).all().all() and (full.abs().sum(axis=1) > 0).any()


# ------------------------------------------------------------------------------------------------ the run and the holdout
@pytest.fixture()
def short_periods(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "START", pd.Timestamp("2024-03-01"))
    monkeypatch.setattr(cs, "DEV_END", pd.Timestamp("2024-05-15"))
    monkeypatch.setattr(cs, "END", pd.Timestamp("2024-07-18"))
    monkeypatch.setattr(cs, "OPENED", tmp_path / "opened.txt")
    return tmp_path


def test_development_reads_nothing_of_the_holdout(data, short_periods, capsys):
    now = pd.Timestamp("2026-11-20 12:00")
    r1 = cs.run(lambda: data, now=now, out_dir=short_periods / "a", caps=(0.25, 0.05))
    r2 = cs.run(lambda: _poison(data, cs.DEV_END), now=now, out_dir=short_periods / "b", caps=(0.25, 0.05))
    assert r1["development"] == r2["development"]
    assert "holdout" not in r1 and not cs.OPENED.exists()
    assert r1["development"]["5%"]["to"] == "2024-05-15"
    saved = json.loads((short_periods / "a" / "cap_study_20261120T120000Z.json").read_text(encoding="utf-8"))
    assert saved["development"]["5%"]["annual_return"] == r1["development"]["5%"]["annual_return"]
    assert set(saved["development"]) == {"25%", "5%", cs.CONTROL}
    out = capsys.readouterr().out
    assert "cap_study development" in out and "HOLDOUT" not in out


def test_holdout_opens_once_and_only_for_a_chosen_cap(data, short_periods, monkeypatch, capsys):
    monkeypatch.setattr(cs, "COIN_DAY_BAR", 1.0)          # every cap passes on this synthetic book
    monkeypatch.setattr(cs, "MAX_DD_BAR", 1.0)
    r = cs.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-20"), out_dir=short_periods, caps=(0.25, 0.05))
    assert r["chosen_cap"] == 0.25 and r["holdout"]["25%"]["from"] == "2024-05-16" and r["holdout"]["25%"]["to"] == "2024-07-18"
    assert "holdout_confirms" in r and cs.OPENED.read_text(encoding="utf-8").split() == ["cap_study"]
    with pytest.raises(SystemExit, match="opened before"):                 # a second opening is refused, not re-read (audit S06)
        cs.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-20 01:00"), out_dir=short_periods, caps=(0.25, 0.05))
    assert cs.OPENED.read_text(encoding="utf-8").split() == ["cap_study"]
    monkeypatch.setattr(cs, "COIN_DAY_BAR", -1.0)         # none passes: the holdout stays shut
    cs.OPENED.unlink()
    r = cs.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-20 02:00"), out_dir=short_periods, caps=(0.25, 0.05))
    assert r["chosen_cap"] is None and "holdout" not in r and not cs.OPENED.exists()


def test_cli_accepts_the_queues_reading_name(data, short_periods, monkeypatch):
    seen = {}
    monkeypatch.setattr(cs, "run", lambda load, open_holdout=False: seen.update(open=open_holdout))
    assert cs.main(["run"], load=lambda: data) == 0 and seen["open"] is False
    assert cs.main(["run", "--open-holdout", "cap_study"], load=lambda: data) == 0 and seen["open"] is True
    assert cs.main(["run", "--open-holdout"], load=lambda: data) == 0 and seen["open"] is True


def test_load_history_joins_the_repo_loaders(tmp_path, monkeypatch):
    import apex.hl_edge as he
    import apex.hl_search3 as h3
    idx = pd.date_range("2024-01-01", periods=5, freq="D")
    P = pd.DataFrame({"BTC": 1.0, "ZZZ": 2.0}, index=idx)
    monkeypatch.setattr(h3, "extended_panel", lambda end: {"P": P, "V": P * 1e6, "F": P * 0.0})
    monkeypatch.setattr(he, "binance_funding", lambda coins, i: pd.DataFrame({"BTC": 1e-4}, index=i))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data/hl/d1").mkdir(parents=True)
    pd.DataFrame({"o": 0.9, "h": 1.1, "l": 0.8, "c": 1.0, "v": 5.0}, index=idx).to_parquet(tmp_path / "data/hl/d1/BTC.parquet")
    hours = pd.date_range("2024-01-01", periods=48, freq="h", tz="UTC")
    bar = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=hours)
    for root, part in (("build", bar.iloc[:30]), ("y2026", bar.iloc[24:])):
        (tmp_path / "data/lab" / root).mkdir(parents=True)
        part.to_parquet(tmp_path / "data/lab" / root / "BTC.parquet")
    d = cs.load_history(pd.Timestamp("2024-01-05"))
    assert d["L"]["BTC"].eq(0.8).all() and d["H"]["ZZZ"].isna().all() and list(d["BF"].columns) == ["BTC", "ZZZ"]
    b = d["bars"]["BTC"]
    assert len(b) == 48 and b.index.is_unique and b.index.tz is None


def drawdown_then_holdout(days: int = 40, h: int = 20) -> tuple:
    """A long and a short; the long falls 30 % in development (the book about 13 %), then another 15 % across the holdout."""
    idx = pd.date_range("2024-01-01", periods=days, freq="D")
    p = _tiny(idx, {"A": 0.05, "B": -0.05})
    p["P"].loc[idx[5]:, "A"] = 70.0
    p["P"].loc[idx[h]:, "A"] = np.linspace(70, 60, days - h)
    for k in ("O", "H", "L"):
        p[k] = p["P"].copy()
    return p, idx, idx[h]


def test_holdout_is_also_read_from_a_fresh_start_at_the_full_multiplier():
    """Audit S03: replayed from development, the throttle enters the holdout cut by the development drawdown, so the holdout measures a
    less levered book than the pilot would arm, and its drawdown looks smaller. The fresh-start reading starts at a new peak and full size."""
    p, idx, h0 = drawdown_then_holdout()
    cont = cs.measure(p, idx[0], idx[-1], report_from=h0, caps=(0.25,))["25%"]
    fresh = cs.measure(p, idx[0], idx[-1], report_from=h0, caps=(0.25,), fresh=True)["25%"]
    assert cont["from"] == fresh["from"] == str(h0.date()) and cont["days"] == fresh["days"]
    assert cont["days_throttled"] == cont["days"]                    # every holdout day ran below 3x
    assert fresh["avg_gross"] > cont["avg_gross"] and fresh["max_dd"] > cont["max_dd"]
    print(f"\ncap_study fixture holdout: continuous gross {cont['avg_gross']} max_dd {cont['max_dd']} throttled {cont['days_throttled']}/{cont['days']}; "
          f"fresh start gross {fresh['avg_gross']} max_dd {fresh['max_dd']} throttled {fresh['days_throttled']}/{fresh['days']}")


def test_run_decides_the_holdout_on_the_fresh_start(data, short_periods, monkeypatch):
    monkeypatch.setattr(cs, "COIN_DAY_BAR", 1.0)
    monkeypatch.setattr(cs, "MAX_DD_BAR", 1.0)
    seen = []
    real = cs.measure
    monkeypatch.setattr(cs, "measure", lambda *a, **k: seen.append(k.get("fresh", False)) or real(*a, **k))
    r = cs.run(lambda: data, open_holdout=True, now=pd.Timestamp("2026-11-20"), out_dir=short_periods, caps=(0.25, 0.05))
    assert seen == [False, True, False]                                # development, then the holdout fresh and continuous
    assert r["holdout"]["25%"]["from"] == r["holdout_continuous_from_development"]["25%"]["from"] == "2024-05-16"
    assert r["holdout_confirms"] == cs.passes(r["holdout"]["25%"])
