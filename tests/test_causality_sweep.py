"""Causality sweep (2026-11-20, docs/QUANT_SWEEP_2026-11-20.md): every book that passed, is a CANDIDATE or runs forward on paper or in shadow,
through its real functions on synthetic data.

Two checks per book, one cut each:
  mutate    every input stamped after the cut is replaced by fresh random numbers (positive data stays positive, a gap stays a gap);
  arrive    every input stamped after the cut is removed, as it would be on the day the cut was the newest data.
What the book decided, held or scored at or before the cut must be bit-for-bit the same under both. "Stamped" is the time a value can first
be known: a daily bar labelled d closes at d + 1 day (00:00 UTC), a 4-hour bar labelled t closes at t + 4 h, an hourly funding settlement or
premium is known at its own time, a snapshot at the close of the hour it is filed under.

The arrive check is the one that catches a book whose stored forward day differs from the same day re-read later (the forward records are
append-only, so the first reading is the one kept). Two books failed it before this sweep: rotation_calm (hl_search2.rotation_book closed
every position on the newest day) and xs_ml_net (hl_quant.neutral_weights(live=True) zeroed the weight the day before a coin's data stopped,
with hindsight). The data-arrival tests at the end cover snapshots filed under an hour they finished after, and TWAP orders known before they
started. Each fix is an amendment in docs/pending/sweep_amendments.md.
"""
from __future__ import annotations

import json
import zlib
from pathlib import Path
from typing import Callable, Dict, List, Tuple

import numpy as np
import pandas as pd
import pytest

DAY, HOUR = pd.Timedelta(days=1), pd.Timedelta(hours=1)
CASES: Dict[str, Callable[[np.random.Generator], List[tuple]]] = {}


def case(name: str):
    def reg(fn):
        CASES[name] = fn
        return fn
    return reg


# ------------------------------------------------------------------------------------------------ helpers
def later(x, after, rng):
    """x with every row stamped after `after` replaced by fresh random numbers. attrs are carried unchanged (the caller cuts them)."""
    if isinstance(x, pd.Series):
        y = later(x.to_frame("v"), after, rng)["v"].rename(x.name)
        y.attrs = dict(x.attrs)
        return y
    y = x.copy()
    m = np.asarray(y.index > after)
    if not m.any():
        return y
    num = [c for c in y.columns if pd.api.types.is_float_dtype(y[c])]
    if not num:
        return y
    old = y.loc[m, num].to_numpy(float)
    new = old.copy()
    for j in range(old.shape[1]):                       # column by column: positive data stays positive, signed data keeps its scale
        col = old[:, j]
        fin = col[np.isfinite(col)]
        if not len(fin):
            continue
        if fin.min() > 0:
            new[:, j] = col * np.exp(rng.normal(0.0, 0.5, col.shape))
        else:
            new[:, j] = col + rng.normal(0.0, float(np.std(fin)) * 3 + 1e-4, col.shape)
    new = np.where(np.isfinite(old), new, np.nan)
    y.loc[m, num] = new                                 # one assignment, so the frame keeps its memory layout and sums round as before
    y.attrs = dict(x.attrs)
    return y


def upto(x, at):
    """x as it stood when `at` was the newest stamp."""
    y = x[x.index <= at].copy()
    y.attrs = dict(x.attrs)
    return y


def same(a, b, through, label: str = "") -> None:
    """a and b identical, bit for bit, at and before `through`. The compared part must hold something, or the check would prove nothing."""
    if isinstance(a, (pd.Series, pd.DataFrame)):
        a2, b2 = a[a.index <= through], b[b.index <= through]
        assert len(a2), f"{label}: nothing at or before the cut"
        vals = a2.to_numpy(dtype=float) if not isinstance(a2, pd.DataFrame) or all(pd.api.types.is_numeric_dtype(t) for t in a2.dtypes) else None
        if vals is not None:
            assert np.nansum(np.abs(vals)) > 0, f"{label}: all zero at or before the cut"
        if isinstance(a2, pd.Series) and len(b2) < len(a2) and a2.index[:len(b2)].equals(b2.index) and (a2.iloc[len(b2):] == 0.0).all():
            a2 = a2.iloc[:len(b2)]                      # a flat day not yet written when the cut was newest: append_days adds it later as 0
        if isinstance(a2, pd.Series):
            pd.testing.assert_series_equal(a2, b2, check_exact=True, check_freq=False, check_names=False, obj=label)
        else:
            pd.testing.assert_frame_equal(a2, b2, check_exact=True, check_freq=False, obj=label)
    else:
        assert a == b, label


def run_case(name: str) -> None:
    rng = np.random.default_rng(zlib.crc32(name.encode()))
    pairs = CASES[name](rng)
    assert pairs, name
    for k, (a, b, through, label) in enumerate(pairs):
        same(a, b, through, f"{name} [{label}]")


# ------------------------------------------------------------------------------------------------ synthetic data
def daily_panel(rng, days: int = 300, coins: int = 60, start: str = "2025-11-01"):
    idx = pd.date_range(start, periods=days, freq="D")
    cols = [f"C{i:02d}" for i in range(coins)]
    P = pd.DataFrame(10 * np.exp(np.cumsum(rng.normal(0, 0.03, (days, coins)), axis=0)), idx, cols)
    V = pd.DataFrame(np.exp(rng.normal(np.log(5e6), 0.8, (days, coins))), idx, cols)
    F = pd.DataFrame(rng.normal(1e-4, 3e-4, (days, coins)), idx, cols)
    return P, V, F


def pair_frame(rng, idx, funding_mean: float = 3e-5) -> pd.DataFrame:
    p = 50 * np.exp(np.cumsum(rng.normal(0, 0.04, len(idx))))
    d = pd.DataFrame({"spot": p * np.exp(rng.normal(0, 2e-3, len(idx))), "usd": np.exp(rng.normal(np.log(2e6), 0.3, len(idx))), "perp": p},
                     index=idx)
    d["h"] = d["perp"] * np.exp(np.abs(rng.normal(0, 0.03, len(idx))))
    d["l"] = d["perp"] * np.exp(-np.abs(rng.normal(0, 0.03, len(idx))))
    hours = pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h")
    slow = np.sin(np.arange(len(hours)) / 300.0) * 4e-5
    d.attrs["funding"] = pd.Series(funding_mean + slow + rng.normal(0, 1e-5, len(hours)), index=hours)
    return d


def pairs_data(rng, coins=("BTC", "ETH", "SOL", "HYPE", "ZEC", "PUMP", "ENA"), days: int = 260):
    idx = pd.date_range("2026-01-01", periods=days, freq="D")
    return {c: pair_frame(rng, idx, 4e-5 + 2e-5 * k) for k, c in enumerate(coins)}


def cut_pairs(data, c, how, rng):
    """Daily rows after day c changed or gone; funding settled after c's last hour (c + 23 h) the same."""
    out = {}
    for k, d in data.items():
        f = d.attrs["funding"]
        if how == "mutate":
            nd, nf = later(d, c, rng), later(f, c + 23 * HOUR, rng)
        else:
            nd, nf = upto(d, c), upto(f, c + 23 * HOUR)
        nd.attrs = {"funding": nf}
        out[k] = nd
    return out


XYZ = (["xyz:XYZ100", "xyz:SP500", "xyz:SKHX", "xyz:SKHY", "xyz:KR200", "xyz:EWY", "xyz:SOXL", "xyz:SMH", "xyz:SMSN", "xyz:CATL", "xyz:GOLD",
        "xyz:SILVER", "xyz:NVDA", "xyz:AMD", "xyz:AAPL", "xyz:MSFT", "xyz:CL", "xyz:BRENTOIL"] + [f"xyz:S{i:02d}" for i in range(26)] + ["para:XYZ100", "para:SKHX"])


def xyz_data(rng, days: int = 110, start: str = "2026-06-01") -> Dict[str, object]:
    """A builder-market panel shaped as hl_xyz.load gives it: 4-hour bars by opening time, daily bars, hourly funding and premium."""
    h4 = pd.date_range(start, periods=days * 6, freq="4h")
    n = len(h4)
    common = np.cumsum(rng.normal(0, 0.006, n))
    cols = {}
    for k, c in enumerate(XYZ):
        cols[c] = 100 * np.exp(0.6 * common + np.cumsum(rng.normal(0, 0.008, n)))
    for a, b in (("xyz:SKHY", "xyz:SKHX"), ("xyz:EWY", "xyz:KR200"), ("para:XYZ100", "xyz:XYZ100"), ("para:SKHX", "xyz:SKHX"), ("xyz:SILVER", "xyz:GOLD"),
                 ("xyz:BRENTOIL", "xyz:CL"), ("xyz:AMD", "xyz:NVDA"), ("xyz:MSFT", "xyz:AAPL")):
        cols[a] = cols[b] * np.exp(np.cumsum(rng.normal(0, 0.002, n)) * 0.3 + rng.normal(0, 0.012, n))
    smh = np.log(cols["xyz:SMH"])
    cols["xyz:SOXL"] = 50 * np.exp(3 * (smh - smh[0]) + rng.normal(0, 0.02, n))
    H4 = pd.DataFrame(cols, index=h4)
    day = pd.date_range(start, periods=days, freq="D")
    P = H4[H4.index.hour == 20].copy()
    P.index = P.index.floor("D")
    P = P.reindex(day)
    Q = pd.DataFrame(np.exp(rng.normal(np.log(8e6), 0.5, P.shape)), index=day, columns=XYZ)
    hours = pd.date_range(start, periods=days * 24, freq="h")
    H = pd.DataFrame(rng.normal(1e-5, 3e-5, (len(hours), len(XYZ))), index=hours, columns=XYZ)
    H[[c for c in XYZ if c.startswith("para:")]] += 6e-5                # the other dex pays more, so dex_gap has a gap to trade
    PREM = pd.DataFrame(rng.normal(0, 2e-3, (len(hours), len(XYZ))), index=hours, columns=XYZ)
    return {"P": P, "Q": Q, "HI": P * 1.01, "LO": P * 0.99, "H4": H4, "H": H, "PREM": PREM,
            "F": H.groupby(H.index.floor("D")).sum(min_count=1).reindex(index=P.index, columns=P.columns), "growth": pd.Series(True, index=XYZ),
            "live": list(XYZ), "unreadable": []}


def cut_xyz(d, T, how, rng):
    """T is a UTC midnight: 4-hour bars closing after it, daily bars closing after it, settlements and premiums after it, changed or gone."""
    f = (lambda x, at: later(x, at, rng)) if how == "mutate" else upto
    out = dict(d)
    out["H4"] = f(d["H4"], T - 4 * HOUR)
    for k in ("P", "Q", "HI", "LO"):
        out[k] = f(d[k], T - DAY)
    out["H"], out["PREM"] = f(d["H"], T), f(d["PREM"], T)
    H = out["H"]
    out["F"] = H.groupby(H.index.floor("D")).sum(min_count=1).reindex(index=out["P"].index, columns=out["P"].columns)
    return out


def hourly_bars(rng, hours: int = 24 * 220, start: str = "2026-03-01", drift: float = 0.0) -> pd.DataFrame:
    idx = pd.date_range(start, periods=hours, freq="h")
    c = 100 * np.exp(np.cumsum(rng.normal(drift, 0.008, hours)))
    o = np.r_[c[0], c[:-1]]
    spread = np.abs(rng.normal(0, 0.004, hours))
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * (1 + spread), "low": np.minimum(o, c) * (1 - spread), "close": c,
                         "volume": np.exp(rng.normal(8, 0.5, hours))}, index=idx)


def cut_bars(raw: pd.DataFrame, T, how, rng):
    """Hourly bars by opening time: a bar opened at or after T has not closed by T."""
    return later(raw, T - HOUR, rng) if how == "mutate" else upto(raw, T - HOUR)


def hourly_rate(rng, raw: pd.DataFrame) -> pd.Series:
    idx = pd.date_range(raw.index[0] + HOUR, raw.index[-1] + HOUR, freq="h")
    return pd.Series(rng.normal(1e-5, 2e-5, len(idx)), index=idx)


def both(fn, make_inputs, cut, through, label="", how=("mutate", "arrive")):
    """[(fn on the original inputs, fn on changed inputs, through, label) for each way of cutting]."""
    base = fn(make_inputs(None))
    return [(base, fn(make_inputs(h)), through, f"{label} {h}") for h in how]


# ------------------------------------------------------------------------------------------------ hl_shadow: binance_carry, hl_core, the pm_core family
@case("hl_shadow.carry_weights+carry_score (binance_carry, hl_core sleeve)")
def _(rng):
    from apex.fund import hl_shadow as hs
    P, V, F = daily_panel(rng)
    sig = -F.rolling(7, min_periods=5).sum().shift(1)
    c = P.index[-40]
    start = P.index[60]

    def inputs(how):
        if how is None:
            return sig, P, V, F
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(sig), f(P), f(V), f(F)

    def weights(x):
        return hs.carry_weights(x[0], x[1], x[2])

    def score(x):
        return hs.carry_score(hs.carry_weights(x[0], x[1], x[2]), x[1], x[2], x[3], start=start)
    return both(weights, inputs, c, c, "weights") + both(score, inputs, c, c, "score")


@case("hl_shadow seven-weekday, 100-name carry (pm_core_7, pm_core_w, pm_core_c, unlock books, netted books)")
def _(rng):
    from apex.fund import hl_shadow as hs
    P, V, F = daily_panel(rng, coins=110)
    sig = -F.rolling(7, min_periods=5).sum().shift(1)
    c, start = P.index[-30], P.index[60]

    def inputs(how):
        if how is None:
            return sig, P, V, F
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(sig), f(P), f(V), f(F)

    def capped(x):
        w = hs.carry_weights(x[0], x[1], x[2], days=tuple(range(7)), top=hs.WIDE_TOP, floor=1e6)
        raw = hs.carry_score(w, x[1], x[2], x[3], start=start)["net"]
        scale = hs.sleeve_scale(raw, start, hs.WIDE_SCALE)
        held = w.mul(scale.reindex(w.index).fillna(scale.iloc[0]), axis=0).clip(-hs.COIN_CAP, hs.COIN_CAP)
        return hs.carry_score(held, x[1], x[2], x[3], start=start)
    return both(capped, inputs, c, c, "capped")


@case("hl_shadow.trend_weights (trend sleeve of multi_*, stack_max's trend targets)")
def _(rng):
    from apex.fund import hl_shadow as hs
    P, V, F = daily_panel(rng)
    c, start = P.index[-25], P.index[150]

    def inputs(how):
        if how is None:
            return P, V, F
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(P), f(V), f(F)

    def score(x):
        return hs.carry_score(hs.trend_weights(x[0], x[1]), x[0], x[1], x[2], start=start)
    return both(lambda x: hs.trend_weights(x[0], x[1]), inputs, c, c, "weights") + both(score, inputs, c, c, "score")


@case("hl_shadow.core_score, turbo_score, multi_score (hl_core, core_turbo_20/30, multi_10/20/30)")
def _(rng):
    from apex.fund import hl_shadow as hs
    idx = pd.date_range("2026-01-01", periods=200, freq="D")
    carry, hype, trend = (pd.Series(rng.normal(3e-4, 4e-3, len(idx)), index=idx) for _ in range(3))
    c, start = idx[-30], idx[20]

    def inputs(how):
        if how is None:
            return carry, hype, trend
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(carry), f(hype), f(trend)
    out = both(lambda x: hs.core_score(x[0], x[1], start=start), inputs, c, c, "core")
    out += both(lambda x: hs.turbo_score(x[0], x[1], 0.30, start=start), inputs, c, c, "turbo")
    for vol in (0.10, 0.30):
        out += both(lambda x, v=vol: hs.multi_score(x[0], x[2], x[1], v, start=start), inputs, c, c, f"multi {vol}")
    return out


@case("hl_turnover.band_path, sticky_scale and hl_onchain.mix_share (pm_core_band, pm_core_slow, pm_core_m)")
def _(rng):
    from apex.hl_onchain import mix_share
    from apex.hl_turnover import BAND_NARROW, band_path, sticky_scale
    idx = pd.date_range("2026-01-01", periods=300, freq="D")
    target = pd.DataFrame(rng.normal(0, 0.01, (len(idx), 12)), index=idx).round(3)
    scale = pd.Series(np.exp(rng.normal(1.3, 0.2, len(idx))), index=idx)
    spread = pd.Series(np.abs(rng.normal(0.1, 0.05, len(idx))), index=idx)
    c = idx[-40]

    def cut(x, how):
        return x if how is None else (later(x, c, rng) if how == "mutate" else upto(x, c))
    return (both(lambda x: band_path(x, BAND_NARROW), lambda h: cut(target, h), c, c, "band")
            + both(sticky_scale, lambda h: cut(scale, h), c, c, "sticky") + both(mix_share, lambda h: cut(spread, h), c, c, "mix"))


@case("hl_shadow.rebuild_funding and the one-day-late signal (binance_carry's signal)")
def _(rng):
    from apex.fund import hl_shadow as hs
    hours = pd.date_range("2026-08-01", periods=24 * 90, freq="h")
    prem = pd.DataFrame(rng.normal(2e-5, 3e-4, (len(hours), 8)), index=hours, columns=[f"C{i}" for i in range(8)])
    c = pd.Timestamp("2026-10-15")

    days = pd.date_range("2026-08-01", "2026-10-29", freq="D")

    def signal(p):                                      # refresh_carry reindexes the rebuilt rates to the price grid, then shifts a day
        B = pd.concat({k: hs.rebuild_funding(p[k]) for k in p.columns}, axis=1).reindex(days)
        return -B.rolling(7, min_periods=5).sum().shift(1)
    # at day c's close (c + 1 day 00:00) Binance has not yet published day c's file: every premium hour of day c onward may differ
    return both(signal, lambda h: prem if h is None else (later(prem, c - HOUR, rng) if h == "mutate" else upto(prem, c - HOUR)), c, c, "signal")


@case("hl_edge.carry_book, hl_search2.fixed_with_margin, hl_pm.pm_hype (floor_carry, hype_carry, pm_core_10/15/20)")
def _(rng):
    from apex.hl_pm import pm_hype
    from apex.hl_search2 import CORE, fixed_with_margin
    data = pairs_data(rng)
    c = data["BTC"].index[-30]

    def inputs(how):
        return data if how is None else cut_pairs(data, c, how, rng)
    out = both(lambda x: fixed_with_margin(x, sorted(CORE))[0], inputs, c, c, "floor_carry")
    out += both(lambda x: fixed_with_margin(x, ["HYPE"])[0], inputs, c, c, "hype_carry")
    out += both(lambda x: pm_hype(x["HYPE"], 1.5, borrow=0.05)[0], inputs, c, c, "pm_hype 1.5")
    return out


@case("hl_search2.rotation_book with margin and max_rise (rotation_calm), as the forward record reads it")
def _(rng):
    from apex.hl_search2 import MAX_RISE, rotation_book
    data = pairs_data(rng)
    c = data["BTC"].index[-30]
    return both(lambda x: rotation_book(x, margin=True, max_rise=MAX_RISE, live=True)[0], lambda h: data if h is None else cut_pairs(data, c, h, rng),
                c, c, "rotation_calm")


@case("hl_quant.neutral_weights(live=True) (xs_ml_net's weights), with a coin whose data stops")
def _(rng):
    from apex.hl_quant import neutral_weights
    P, V, F = daily_panel(rng, days=260, coins=60)
    sig = pd.DataFrame(rng.normal(0, 1, P.shape), index=P.index, columns=P.columns)
    c = P.index[-20]
    P = P.copy()
    P.loc[P.index > c, "C03"] = np.nan                 # C03's data stops after c: on the day c was newest, its weight was what the record kept
    gone = P.index[-35]
    P.loc[P.index > gone, "C07"] = np.nan

    def inputs(how):
        if how is None:
            return sig, P, V
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(sig), f(P), f(V)
    out = both(lambda x: neutral_weights(x[0], x[1], x[2], live=True), inputs, c, c, "weights c")

    def at(day):                                        # the weights as each newest day saw them, against the full record's
        cut = (upto(sig, day), upto(P, day), upto(V, day))
        return neutral_weights(*cut, live=True)
    full = neutral_weights(sig, P, V, live=True)
    for day in (gone, P.index[-34], c):
        out.append((full.loc[[day]], at(day).loc[[day]], day, f"newest day {day.date()}"))
    return out


class _SumModel:
    """A stand-in for the frozen model: any function of the features will do for causality."""

    def predict(self, X):
        return np.nansum(np.asarray(X, float) * np.linspace(-1, 1, X.shape[1]), axis=1)


@case("hl_quant.live_signal through features and ranks (xs_ml_net's signal)")
def _(rng):
    from apex.hl_quant import live_signal
    P, V, F = daily_panel(rng, days=200, coins=60)
    P = P.rename(columns={"C00": "BTC"})
    V, F = V.rename(columns={"C00": "BTC"}), F.rename(columns={"C00": "BTC"})
    c = P.index[-25]

    def inputs(how):
        if how is None:
            return P, V, F
        f = (lambda x: later(x, c, rng)) if how == "mutate" else (lambda x: upto(x, c))
        return f(P), f(V), f(F)
    return both(lambda x: live_signal(_SumModel(), x[0], x[1], x[2]), inputs, c, c, "signal")


@case("hl_size.unlock_signal and hl_supply.blend_signal (unlock_hl, unlock_30_hl, pm_core_b/n/90): the schedule is read as published")
def _(rng):
    from apex.hl_size import unlock_signal
    from apex.hl_supply import blend_signal
    idx = pd.date_range("2026-01-01", periods=300, freq="D")
    cols = [f"C{i:02d}" for i in range(40)]
    U = pd.DataFrame(np.cumsum(np.abs(rng.normal(1e5, 5e4, (len(idx), len(cols)))), axis=0) + 1e7, index=idx, columns=cols)
    mask = pd.DataFrame(True, index=idx[:200], columns=cols)
    c = idx[150]
    out = []
    for days in (14, 30, 90):                           # the signal at t reads the schedule to t + days, which is published in advance
        out += both(lambda u, n=days: unlock_signal(u, idx[:200], cols, n), lambda h, n=days: U if h is None else (later(U, c + n * DAY, rng) if h == "mutate" else upto(U, c + n * DAY)),
                    c, c, f"unlock {days}")
    out += both(lambda u: blend_signal(u, mask, idx[:200], cols), lambda h: U if h is None else (later(U, c + 90 * DAY, rng) if h == "mutate" else upto(U, c + 90 * DAY)),
                c, c, "blend")
    return out


# ------------------------------------------------------------------------------------------------ xyz_shadow: the builder-market books
def _xyz_case(rng, fn, label, weekday: int = 1):
    d = xyz_data(rng)
    days = d["P"].index
    T = [t for t in days[-30:] if t.dayofweek == weekday][0]       # a UTC midnight; the day before it is the last one compared
    return both(fn, lambda h: d if h is None else cut_xyz(d, T, h, rng), T, T - DAY, label)


@case("hl_xyz.weekend_fade(delist_exit=True) (weekend_fade, multi_fade_*, full_stack*, stack_guard)")
def _(rng):
    from apex import hl_xyz as x
    return _xyz_case(rng, lambda d: x.weekend_fade(d, delist_exit=True)[0], "weekend_fade")


@case("hl_xyz.weekend_fade skipping holidays (weekend_nh)")
def _(rng):
    from apex import hl_xyz as x
    return _xyz_case(rng, lambda d: x.weekend_fade(d, skip_holidays=True, delist_exit=True)[0], "weekend_nh")


@case("hl_xyz.carry(delist_exit=True) and its vol target (xyz_carry, xyz_crowd)")
def _(rng):
    from apex import hl_xyz as x
    from apex.portfolio import vol_target
    return (_xyz_case(rng, lambda d: vol_target(x.carry(d, delist_exit=True)[0], 0.10, 365), "xyz_carry")
            + _xyz_case(rng, lambda d: vol_target(x.carry(d, flip=True, delist_exit=True)[0], 0.10, 365), "xyz_crowd"))


@case("hl_xyz night_fade, overnight and its held control (forward on paper after failing)")
def _(rng):
    from apex import hl_xyz as x
    return (_xyz_case(rng, lambda d: x.night_fade(d)[0], "night_fade", weekday=4) + _xyz_case(rng, lambda d: x.overnight(d)[0], "overnight", weekday=4)
            + _xyz_case(rng, lambda d: x.held(d), "overnight_held"))


@case("hl_xyz twin_gap, lever_gap, premium_fade, dex_gap (forward on paper after failing)")
def _(rng):
    from apex import hl_xyz as x
    return (_xyz_case(rng, lambda d: x.twin_gap(d)[0], "twin_gap") + _xyz_case(rng, lambda d: x.lever_gap(d)[0], "lever_gap")
            + _xyz_case(rng, lambda d: x.premium_fade(d)[0], "premium_fade", weekday=3) + _xyz_case(rng, lambda d: x.dex_gap(d)[0], "dex_gap"))


@case("hl_xyz stack_return, stack_guard, combine (full_stack, stack_guard, multi_fade_*)")
def _(rng):
    from apex import hl_xyz as x
    idx = pd.date_range("2026-06-01", periods=150, freq="D")
    core = pd.Series(rng.normal(4e-4, 5e-3, len(idx)), index=idx)
    fade = pd.Series(np.where(idx.dayofweek == 0, rng.normal(1e-3, 1e-2, len(idx)), 0.0), index=idx)
    c = idx[-20]

    def inputs(h):
        if h is None:
            return core, fade
        f = (lambda s: later(s, c, rng)) if h == "mutate" else (lambda s: upto(s, c))
        return f(core), f(fade)
    return (both(lambda z: x.stack_return(*z), inputs, c, c, "stack") + both(lambda z: x.stack_guard(*z), inputs, c, c, "guard")
            + both(lambda z: x.combine(z[0], z[1], 0.5), inputs, c, c, "combine"))


# ------------------------------------------------------------------------------------------------ statarb_shadow: cross-asset spreads and gated gaps
@case("statarb.run on prepare (xa_pairs, xa_pairs_gated)")
def _(rng):
    from apex import statarb as sa
    return (_xyz_case(rng, lambda d: sa.run(sa.prepare(d))[0], "xa_pairs") + _xyz_case(rng, lambda d: sa.run(sa.prepare(d), gated=True)[0], "xa_pairs_gated"))


@case("statarb twin_gated, lever_gated")
def _(rng):
    from apex import statarb as sa
    return _xyz_case(rng, lambda d: sa.twin_gated(d)[0], "twin_gated") + _xyz_case(rng, lambda d: sa.lever_gated(d)[0], "lever_gated")


# ------------------------------------------------------------------------------------------------ the twin books on the recorded tape
def _tape(rng, start: pd.Timestamp, hours: int):
    """bbo every 10 s and prints for SKHX/SKHY, the second tracking the first with a gap that wanders past 1 %."""
    from apex.maker_exec import Market
    t = pd.date_range(start, periods=hours * 360, freq="10s")
    ms = t.values.astype("datetime64[ms]").astype(np.int64)
    base = 100 * np.exp(np.cumsum(rng.normal(0, 2e-4, len(t))))
    gap = 0.02 * np.sin(np.arange(len(t)) / 500.0) + rng.normal(0, 5e-4, len(t))
    out = {}
    for coin, mid in (("xyz:SKHX", base), ("xyz:SKHY", base * np.exp(gap))):
        half = mid * 2e-4
        bbo = pd.DataFrame({"time": ms, "bid": mid - half, "ask": mid + half, "bid_sz": 50.0, "ask_sz": 50.0, "coin": coin})
        k = rng.random(len(t)) < 0.3
        side = np.where(rng.random(k.sum()) < 0.5, "A", "B")
        px = np.where(side == "A", (mid - half)[k], (mid + half)[k])
        trades = pd.DataFrame({"time": ms[k] + 5000, "px": px, "sz": 20.0, "side": side, "coin": coin})
        out[coin] = (bbo, trades)
    return out


@case("twin_tape.Book.run (twin_tape, twin_maker, twin_tight): trades closed before the cut")
def _(rng):
    from apex import twin_tape as tt
    from apex.maker_exec import Market
    start = pd.Timestamp("2026-11-06")
    raw = _tape(rng, start, 48)
    h4 = pd.date_range(start - pd.Timedelta(days=40), start + pd.Timedelta(days=2), freq="4h")
    lvl = 100 * np.exp(np.cumsum(rng.normal(0, 1e-3, len(h4))))
    H4 = pd.DataFrame({"xyz:SKHX": lvl, "xyz:SKHY": lvl * np.exp(rng.normal(0, 1e-3, len(h4)))}, index=h4)
    base = tt.baselines(H4)
    hrs = pd.date_range(start, periods=48, freq="h")
    F = pd.DataFrame({"xyz:SKHX": 1e-5, "xyz:SKHY": -1e-5}, index=hrs)
    T = start + pd.Timedelta(hours=30)
    t0, t1 = int(start.value // 1_000_000), int((start + pd.Timedelta(hours=47)).value // 1_000_000)
    Tms = int(T.value // 1_000_000)

    def markets(how):
        M = {}
        for coin, (bbo, trades) in raw.items():
            if how == "mutate":
                b, tr = bbo.copy(), trades.copy()
                m = b["time"] > Tms
                jig = np.exp(rng.normal(0, 0.01, m.sum()))
                b.loc[m, "bid"] *= jig
                b.loc[m, "ask"] *= jig
                tr.loc[tr["time"] > Tms, "px"] *= np.exp(rng.normal(0, 0.01, int((tr["time"] > Tms).sum())))
            elif how == "arrive":
                b, tr = bbo[bbo["time"] <= Tms], trades[trades["time"] <= Tms]
            else:
                b, tr = bbo, trades
            M[coin] = Market(b.copy(), tr.copy(), None)
        return M

    out = []
    for rule in tt.RULES:
        def book(how, rule=rule):
            bk = tt.Book(rule, {"xyz:SKHX": True, "xyz:SKHY": True})
            bk.run(markets(how), base, F, t0, t1 if how != "arrive" else Tms)
            done = [x for x in bk.state["trades"] if x["close"] + 10 * 60_000 <= Tms]     # a resting order's deadline is 5 minutes on
            return pd.DataFrame(done, index=pd.to_datetime([x["close"] for x in done], unit="ms")).drop(columns=["pair"])
        a = book(None)
        assert len(a) >= 2, f"{rule}: the synthetic tape opened too few trades to test"
        out += [(a, book(h), T, f"{rule} {h}") for h in ("mutate", "arrive")]
    return out


# ------------------------------------------------------------------------------------------------ estate_shadow: the owner's rules forward
@case("tv_gold.simulate_superatr with a stop and funding (superatr_stop_1h, superatr_breadth): trades closed before the cut")
def _(rng):
    from apex import tv_gold as g
    raw = hourly_bars(rng, hours=24 * 60)
    rate = hourly_rate(rng, raw)
    T = raw.index[-24 * 10]

    def closed(how):
        b = raw if how is None else cut_bars(raw, T, how, rng)
        r = rate if how is None else (later(rate, T, rng) if how == "mutate" else upto(rate, T))
        t = g.simulate_superatr(b, prm=g.SUPERATR_STOP, rate=r)
        t = t[~t["open"].astype(bool) & (t["exit"] < T)]
        return t.set_index("time").sort_index()
    a = closed(None)
    assert len(a) >= 3
    return [(a, closed(h), T, f"superatr {h}") for h in ("mutate", "arrive")]


@case("strat_lab.simulate through clock and filters (lab_bayesian_trend, lab_scalper_dd and the other lab rules)")
def _(rng):
    from apex import strat_lab as L
    from apex.fund.estate_shadow import LAB, complete_4h
    raw = hourly_bars(rng, hours=24 * 150, drift=2e-4)
    rate = hourly_rate(rng, raw)
    T = raw.index[-24 * 15].floor("D")
    out = []
    for fam, (tf, ex, flt) in LAB.items():
        def closed(how, fam=fam, tf=tf, ex=ex, flt=flt):
            b = raw if how is None else cut_bars(raw, T, how, rng)
            r = rate if how is None else (later(rate, T, rng) if how == "mutate" else upto(rate, T))
            b = complete_4h(b) if tf == "4h" else b
            d = L.clock(b, tf)
            side = L.filtered(L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
            t = L.simulate(d, side, ex, L.HOLD[tf], r)
            t["exit"] = t["exit"].astype("datetime64[ns]")      # the column's unit is inferred from what is in it; the instants are compared
            t = t[t["exit"] <= T]
            return t.set_index("time").sort_index()
        a = closed(None)
        if len(a) < 2:
            continue
        out += [(a, closed(h), T, f"{fam} {h}") for h in ("mutate", "arrive")]
    assert len(out) >= 4
    return out


@case("bayes_v2.positions band_vt and continuous_daily with funding (bayes_band)")
def _(rng):
    from apex import bayes_v2 as bv
    from apex.fund.estate_shadow import bayes_band_book
    raw = hourly_bars(rng, hours=24 * 200, drift=1e-4)
    rate = hourly_rate(rng, raw)
    D = raw.index[-24 * 12].floor("D")
    T = D + DAY + 4 * HOUR                                # the next day's first 4-hour bar has closed, so day D's last bar has its exit open
    out = []
    for n in (30, 60, 120):
        def run(how, n=n):
            b = raw if how is None else cut_bars(raw, T, how, rng)
            r = rate if how is None else (later(rate, T, rng) if how == "mutate" else upto(rate, T))
            d, w = bayes_band_book(b, n)
            return w, bv.continuous_daily(d, w, r)
        a = run(None)
        for h in ("mutate", "arrive"):
            b = run(h)
            out.append((a[0], b[0], T - 4 * HOUR, f"weights {n} {h}"))
            out.append((a[1], b[1], D, f"daily {n} {h}"))
    return out


@case("fund.ma_trend daily closes, signal and book with funding (ma50_trend and its held control)")
def _(rng):
    from apex.fund import ma_trend as mt
    raw = hourly_bars(rng, hours=24 * 120, drift=2e-4)
    rate = hourly_rate(rng, raw)
    D = raw.index[-24 * 8].floor("D")
    T = D + DAY

    def run(how):
        b = raw if how is None else cut_bars(raw, T, how, rng)
        r = rate if how is None else (later(rate, T, rng) if how == "mutate" else upto(rate, T))
        closes = mt.daily_closes(b)
        sig = mt.signal(closes)
        fund = mt.day_funding(r, closes.index)
        return mt.coin_daily(closes, sig, fund, raw.index[0] + 60 * DAY), mt.coin_daily(closes, pd.Series(1.0, index=closes.index), fund, raw.index[0] + 60 * DAY)
    a = run(None)
    out = []
    for h in ("mutate", "arrive"):
        b = run(h)
        out += [(a[0], b[0], D, f"ma50 {h}"), (a[1], b[1], D, f"hold {h}")]
    return out


# ------------------------------------------------------------------------------------------------ the outcome books
@case("outcome_taker.decide (outcome_taker and its random-side control)")
def _(rng):
    from apex import outcome_taker as ot
    H = pd.Timestamp("2026-11-15 10:00")
    n = 400
    t_ms = int((H - HOUR).value // 1_000_000) + np.sort(rng.integers(0, 2 * 3_600_000, n))
    trades = pd.DataFrame({"outcome": rng.integers(1, 6, n), "px": rng.uniform(0.2, 0.8, n), "sz": rng.uniform(100, 2000, n),
                           "taker_buys": rng.random(n) < 0.7, "time": t_ms, "tid": np.arange(n)})
    ts = pd.date_range(H - HOUR, H + HOUR, freq="5min")
    books = pd.DataFrame([{"ts": t, "outcome": o, "name": "Recurring", "bid": 0.45, "ask": 0.48, "bid_usd": 500.0, "ask_usd": 500.0,
                           "expiry": H + pd.Timedelta(days=1)} for t in ts for o in range(1, 6)])
    books["bid"] = books["bid"] + rng.normal(0, 0.02, len(books))
    books["ask"] = books["bid"] + 0.03
    Hms = int(H.value // 1_000_000)

    def rows(how):
        tr, bk = trades.copy(), books.copy()
        if how == "mutate":
            m = tr["time"] >= Hms
            tr.loc[m, "taker_buys"] = ~tr.loc[m, "taker_buys"]
            tr.loc[m, "sz"] *= 10
            b = bk["ts"] > H + ot.BOOK_WITHIN
            bk.loc[b, "bid"] = 0.05
            bk.loc[b, "ask"] = 0.95
        elif how == "arrive":
            tr, bk = tr[tr["time"] < Hms], bk[bk["ts"] <= H + ot.BOOK_WITHIN]
        d = ot.decide(H, tr, bk, set())
        assert d["rows"], "the synthetic flow made no position"
        return pd.DataFrame(d["rows"], index=[pd.Timestamp(r["hour"]) for r in d["rows"]])
    return [(rows(None), rows(h), H, h) for h in ("mutate", "arrive")]


# ------------------------------------------------------------------------------------------------ the forward desk's sources
def _tape_panel(rng, hours: int = 24 * 6, coins: int = 30, start: str = "2026-12-05"):
    idx = pd.date_range(start, periods=hours, freq="h")
    cols = [f"C{i:02d}" for i in range(coins)]
    close = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.004, (hours, coins)), axis=0)), idx, cols)
    ntl = pd.DataFrame(np.exp(rng.normal(np.log(2e5), 0.5, (hours, coins))), idx, cols)
    return {"mid_close": close, "ntl": ntl, "spread_bp": close * 0 + 2.0}


@case("tape_lab.book_returns (every fwd_desk cell: wallet, vault, fresh, declared, model, learner)")
def _(rng):
    from apex import tape_lab as tl
    p = _tape_panel(rng)
    f = pd.DataFrame(rng.normal(0, 1, p["mid_close"].shape), index=p["mid_close"].index, columns=p["mid_close"].columns)
    t = p["mid_close"].index[-30]
    out = []
    for h in (1, 4, 24):
        def run(how, h=h):
            if how is None:
                return tl.book_returns(f, p["mid_close"], h)
            if how == "mutate":            # row t is earned from the close of t to the close of t + 1: the close of t + 1 is the last one read
                return tl.book_returns(later(f, t, rng), later(p["mid_close"], t + HOUR, rng), h)
            return tl.book_returns(upto(f, t + HOUR), upto(p["mid_close"], t + HOUR), h)    # aligned frames; row t + 1 of f reaches only row t + 1
        out += [(run(None), run(k), t, f"hold {h} {k}") for k in ("mutate", "arrive")]
    return out


def _write_snaps(state: Path, hours, rng, cols, mutate_after=None, rng2=None):
    from apex import wallet_book as wb
    for hr in hours:
        r = rng2 if (mutate_after is not None and hr > mutate_after) else rng
        rows = []
        for k in range(40):
            av = float(np.exp(r.normal(13, 0.5)))
            for c in cols:
                if r.random() < 0.6:
                    v = float(r.normal(0, 0.5) * av)
                    rows.append({"wallet": f"w{k}", "cohort": "ranked" if k < 25 else "big", "av": av, "coin": c, "szi": v / 100, "value": v,
                                 "entry": 100.0, "liq": np.nan})
        p = wb.snap_path(state, hr)
        p.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows, columns=wb.SNAP_COLS).assign(started=hr + 10 * pd.Timedelta(minutes=1)).to_parquet(p, index=False)


@case("wallet_book.signals (ranked_pos, ranked_chg, edge_pos; whale_* desk books; learner inputs)")
def _(rng):
    from apex import wallet_book as wb
    import tempfile
    root = Path(tempfile.mkdtemp())
    hours = pd.date_range("2026-11-12", periods=60, freq="h")
    cols = [f"C{i:02d}" for i in range(12)]
    t = hours[40]
    seed = int(rng.integers(1 << 30))
    _write_snaps(root / "a", hours, np.random.default_rng(seed), cols)
    _write_snaps(root / "b", hours, np.random.default_rng(seed), cols, t, np.random.default_rng(seed + 1))
    _write_snaps(root / "c", [h for h in hours if h <= t], np.random.default_rng(seed), cols)
    a, b, c = (wb.signals(hours, root / k, cache=False) for k in "abc")
    return [(a[s], b[s], t, f"{s} mutate") for s in wb.SIGNALS] + [(a[s], c[s], t, f"{s} arrive") for s in wb.SIGNALS]


@case("vault_book.signals (vault_pos, hlp_pos)")
def _(rng):
    from apex import vault_book as vb
    import tempfile
    root = Path(tempfile.mkdtemp())
    hours = pd.date_range("2026-12-10", periods=50, freq="h")
    cols = [f"C{i:02d}" for i in range(12)]
    t = hours[30]
    p = {"mid_close": pd.DataFrame(1.0, index=hours, columns=cols)}

    def write(state, gen, gen2=None, only_to=None):
        for hr in hours:
            if only_to is not None and hr > only_to:
                continue
            r = gen2 if (gen2 is not None and hr > t) else gen
            rows = []
            for k in range(20):
                group = "hlp" if k < 2 else "user"
                av = float(np.exp(r.normal(14, 0.5)))
                for c in cols:
                    if r.random() < 0.7:
                        v = float(r.normal(0, 0.4) * av)
                        rows.append({"vault": f"v{k}", "group": group, "av": av, "coin": c, "szi": v / 100, "value": v, "entry": 100.0, "lev": 2.0, "upnl": 0.0})
            f = vb.snap_path(state, hr)
            f.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(rows, columns=vb.SNAP_COLS).to_parquet(f, index=False)
    seed = int(rng.integers(1 << 30))
    write(root / "a", np.random.default_rng(seed))
    write(root / "b", np.random.default_rng(seed), np.random.default_rng(seed + 1))
    write(root / "c", np.random.default_rng(seed), only_to=t)
    a, b, c = (vb.signals(p, root / k, defined_from=hours[0]) for k in "abc")
    return [(a[s], b[s], t, f"{s} mutate") for s in vb.SIGNALS] + [(a[s], c[s], t, f"{s} arrive") for s in vb.SIGNALS]


@case("declared_flow.signal (twap_ahead; twap_follow desk book)")
def _(rng):
    from apex import declared_flow as df
    import tempfile
    root = Path(tempfile.mkdtemp())
    p = _tape_panel(rng, hours=72, coins=12, start="2026-11-12")
    idx = p["mid_close"].index
    t = idx[40]
    rows = []
    for k in range(300):
        seen = idx[0] + pd.Timedelta(minutes=int(rng.integers(0, 72 * 60)))
        start = seen - pd.Timedelta(minutes=int(rng.integers(0, 120)))
        rows.append({"hash": f"h{k}", "start_ms": int(start.value // 1_000_000), "user": "u", "coin": f"C{int(rng.integers(0, 12)):02d}",
                     "side": int(rng.choice([-1, 1])), "size": float(rng.uniform(1, 100)), "minutes": float(rng.integers(30, 600)), "seen": str(seen)})

    def run(how):
        st = root / str(how)
        st.mkdir(parents=True, exist_ok=True)
        use = []
        for r in rows:
            r = dict(r)
            known = pd.Timestamp(r["seen"]) > t + HOUR       # row t closes at t + 1 h: an order seen after that cannot be in it
            if known and how == "arrive":
                continue
            if known and how == "mutate":
                r["size"] *= 50.0
                r["side"] = -r["side"]
            use.append(r)
        (st / "twaps.jsonl").write_text("".join(json.dumps(r) + "\n" for r in use), encoding="utf-8")
        q = p if how is None else {k: (later(v, t, rng) if how == "mutate" else upto(v, t)) for k, v in p.items()}
        return df.signal(q, st)
    a = run(None)
    return [(a, run(h), t, h) for h in ("mutate", "arrive")]


@case("fresh_flow.update and signal (fresh_flow; fresh_fade desk book)")
def _(rng):
    from apex import fresh_flow as ff
    from apex import tape_lab as tl
    import tempfile
    root = Path(tempfile.mkdtemp())
    hours = pd.date_range("2026-12-03", periods=60, freq="h")
    cols = [f"C{i:02d}" for i in range(10)]
    t = hours[40]
    p = {"mid_close": pd.DataFrame(1.0, index=hours, columns=cols), "ntl": pd.DataFrame(1e5, index=hours, columns=cols)}

    def lab(path: Path, gen, gen2=None, only_to=None):
        for h in hours:
            if only_to is not None and h > only_to:
                continue
            r = gen2 if (gen2 is not None and h > t) else gen
            w = pd.DataFrame({"coin": [cols[int(i)] for i in r.integers(0, 10, 80)], "wallet": [f"w{int(i)}" for i in r.integers(0, 400, 80)],
                              "net": r.normal(0, 5e3, 80)})
            for kind, frame in (("wallets", w), ("hours", pd.DataFrame({"coin": cols, "x": 0.0}))):
                f = tl._hour_path(path, kind, h)
                f.parent.mkdir(parents=True, exist_ok=True)
                frame.to_parquet(f, index=False)
    seed = int(rng.integers(1 << 30))
    out = {}
    for k, args in (("a", ()), ("b", (np.random.default_rng(seed + 1),)), ("c", (None, t))):
        lab(root / f"lab_{k}", np.random.default_rng(seed), *args)
        ff.update(root / f"lab_{k}", root / f"st_{k}")
        out[k] = ff.signal(p, root / f"st_{k}", defined_from=hours[0])
    return [(out["a"], out["b"], t, "mutate"), (out["a"], out["c"], t, "arrive")]


@case("tape_learner.fit_day purges every label that ends after the fit (ridge_h, gbm_h; learner_day, gbm_day desk books)")
def _(rng):
    from apex import tape_learner as tlr
    hours = pd.date_range("2026-11-20", periods=24 * 5, freq="h")
    coins = [f"C{i:02d}" for i in range(30)]
    ix = pd.MultiIndex.from_product([hours, coins])
    D = pd.DataFrame(rng.uniform(-0.5, 0.5, (len(ix), 4)), index=ix, columns=["a", "b", "c", "d"])
    y = pd.Series(rng.uniform(-0.5, 0.5, len(ix)), index=ix)
    day = hours[-1].floor("D")
    probe = D.loc[hours[-5]]
    out = []
    for h in (1, 4, 24):
        def fit(how, h=h):
            yy = y.copy()
            ends = ix.get_level_values(0) + pd.Timedelta(hours=h + 1)
            if how == "mutate":
                m = ends > day
                yy[m] = rng.uniform(-0.5, 0.5, int(m.sum()))
            elif how == "arrive":
                yy = yy[ends <= day]
            m = tlr.fit_day(day, D, yy, h)
            pr = tlr.predict(m, probe)
            return pr.set_index(pd.DatetimeIndex([day] * len(pr)))
        out += [(fit(None), fit(k), day, f"h {h} {k}") for k in ("mutate", "arrive")]
    return out


@case("kronos_fwd.signals (k4, k24; kronos_day, kronos_whale desk books)")
def _(rng):
    from apex import kronos_fwd as kf
    import tempfile
    root = Path(tempfile.mkdtemp())
    grid = pd.date_range("2026-11-12", periods=48, freq="h")
    t = grid[30]
    coins = [f"C{i:02d}" for i in range(8)]

    def write(st, gen, gen2=None, only_to=None):
        for h in grid[::4]:
            if only_to is not None and h > only_to:
                continue
            r = gen2 if (gen2 is not None and h > t) else gen
            f = st / "preds" / f"{h:%Y-%m-%d}" / f"{h:%H}.parquet"
            f.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"coin": coins, "k4": r.normal(0, 0.01, 8), "k24": r.normal(0, 0.02, 8)}).to_parquet(f, index=False)
    seed = int(rng.integers(1 << 30))
    write(root / "a", np.random.default_rng(seed))
    write(root / "b", np.random.default_rng(seed), np.random.default_rng(seed + 1))
    write(root / "c", np.random.default_rng(seed), only_to=t)
    a, b, c = (kf.signals(grid, root / k) for k in "abc")
    return [(a[s], b[s], t, f"{s} mutate") for s in kf.SIGNALS] + [(a[s], c[s], t, f"{s} arrive") for s in kf.SIGNALS]


# ------------------------------------------------------------------------------------------------ the books built on 2026-11-20
@case("copy_book.sub_book and run_book (copy_book, copy_random)")
def _(rng):
    from apex import copy_book as cb
    grid = list(pd.date_range("2026-11-21", periods=96, freq="h"))
    coins = ["BTC", "ETH", "SOL", "HYPE"]
    accts = [f"a{i}" for i in range(6)]
    t = grid[60]

    def make(gen, gen2=None, only_to=None):
        px, want, lvl = {}, {}, {c: 100.0 for c in coins}
        for h in [grid[0] - HOUR] + grid:
            if only_to is not None and h > only_to:
                continue
            r = gen2 if (gen2 is not None and h > t) else gen
            lvl = {c: v * float(np.exp(r.normal(0, 0.01))) for c, v in lvl.items()}
            px[h] = dict(lvl)
            want[h] = {a: {c: float(r.normal(0, 0.5)) for c in coins if r.random() < 0.6} for a in accts}
        return px, want
    seed = int(rng.integers(1 << 30))
    full, mut, cut = make(np.random.default_rng(seed)), make(np.random.default_rng(seed), np.random.default_rng(seed + 1)), make(np.random.default_rng(seed), only_to=t)

    def book(pw, g):
        subs = {a: cb.sub_book(a, g, grid[0], *pw) for a in accts}
        periods = [(grid[0], accts[:4], {a: 0.001 for a in accts}), (grid[40], accts[1:5], {a: 0.001 for a in accts})]
        E, _ = cb.run_book(g, periods, subs, stop=True)
        return pd.DataFrame({a: pd.Series(subs[a][0]) for a in accts}), E
    a = book(full, grid)
    b = book(mut, grid)
    c = book(cut, [h for h in grid if h <= t])
    return [(a[0], b[0], t, "sub mutate"), (a[0], c[0], t, "sub arrive"), (a[1], b[1], t, "book mutate"), (a[1], c[1], t, "book arrive")]


@case("whale_exit.cluster and measure inputs (whale_exit): bars closed by the event")
def _(rng):
    from apex import whale_exit as we
    idx = pd.date_range("2026-10-01", periods=24 * 60, freq="h")
    common = np.cumsum(rng.normal(0, 0.005, len(idx)))
    bars = {f"C{i}": pd.Series(100 * np.exp(common * (1.0 if i < 4 else 0.2) + np.cumsum(rng.normal(0, 0.0015 if i < 4 else 0.005, len(idx)))), index=idx)
            for i in range(8)}
    h = idx[-24 * 5]
    out = []
    for how in ("mutate", "arrive"):
        cut = {k: (later(s, h, rng) if how == "mutate" else upto(s, h)) for k, s in bars.items()}
        a, b = we.cluster(bars, "C0", h, list(bars)), we.cluster(cut, "C0", h, list(bars))
        assert len(a) > 1, "no correlated coin in the synthetic cluster"
        out.append((a, b, h, how))
    return out


@case("alloc_shadow.replay (alloc_shadow): each day's shares from returns before it")
def _(rng):
    from apex.fund import alloc_shadow as al
    idx = pd.date_range("2026-08-01", periods=120, freq="D")
    base = rng.normal(0, 0.01, len(idx))
    returns = {"trend": pd.Series(base + rng.normal(0, 0.001, len(idx)), index=idx), "ml": pd.Series(base + rng.normal(0, 0.001, len(idx)), index=idx),
               "macro": pd.Series(rng.normal(0, 0.01, len(idx)), index=idx), "bayes_band": pd.Series(rng.normal(0, 0.01, len(idx)), index=idx)}
    legs = {"trend": {"BTC": 0.5, "ETH": 0.3}, "ml": {"BTC": 0.4, "SOL": -0.2}, "macro": {"xyz:SP500": 0.6}, "bayes_band": {"BTC": 0.5}}
    shares = {"trend": 1.0, "ml": 1.0, "macro": 1.0, "bayes_band": 0.5}
    t = idx[-30]

    def run(how):
        r = returns if how is None else {k: (later(s, t - DAY, rng) if how == "mutate" else upto(s, t - DAY)) for k, s in returns.items()}
        return al.replay(r, shares, legs, caps=(1.0, 0.5))[1]
    a = run(None)
    assert (a.loc[:t] != pd.Series(shares)).any().any(), "the guard never cut: the check would prove nothing"
    return [(a, run(h), t - DAY, h) for h in ("mutate", "arrive")]


# ------------------------------------------------------------------------------------------------ the sweep
@pytest.mark.parametrize("name", sorted(CASES))
def test_nothing_after_the_cut_reaches_what_was_decided_at_it(name):
    run_case(name)


def test_the_sweep_covers_every_book_family():
    """A book added to the forward record needs a case here (docs/QUANT_SWEEP_2026-11-20.md lists which case covers which book)."""
    text = " ".join(CASES)
    for book in ("binance_carry", "hl_core", "pm_core_7", "pm_core_w", "pm_core_c", "multi_", "core_turbo", "pm_core_band", "pm_core_slow", "pm_core_m",
                 "floor_carry", "hype_carry", "rotation_calm", "xs_ml_net", "unlock_hl", "weekend_fade", "weekend_nh", "xyz_carry", "xyz_crowd",
                 "night_fade", "overnight", "twin_gap", "lever_gap", "premium_fade", "dex_gap", "full_stack", "stack_guard", "xa_pairs", "twin_gated",
                 "lever_gated", "twin_tape", "twin_maker", "twin_tight", "superatr_stop_1h", "superatr_breadth", "lab_", "bayes_band", "ma50_trend",
                 "outcome_taker", "ranked_pos", "vault_pos", "twap_ahead", "fresh_flow", "ridge_h", "k4", "copy_book", "whale_exit", "alloc_shadow"):
        assert book in text, book


# ------------------------------------------------------------------------------------------------ data arrival: records filed before they existed
def test_wallet_snapshot_that_runs_past_its_hour_is_not_filed_under_it(tmp_path):
    """A snapshot is filed under the hour it started in and read as known at that hour's close (wallet_book's registered design). One that
    started at 10:59 and finished reading wallets at 11:02 holds positions read after 11:00, so filing it under 10:00 would let the 10:00
    row see three minutes of the next hour. As kronos_fwd.run already does for a forecast, it is not stored."""
    from apex import wallet_book as wb
    start = pd.Timestamp("2026-11-20 10:59")
    clock = iter([start + pd.Timedelta(minutes=3)])
    lb = lambda: [{"ethAddress": f"0x{k:040x}", "accountValue": "200000", "windowPerformances": [["month", {"pnl": str(1000 + k), "vlm": "1000000"}],
                                                                                                 ["allTime", {"pnl": "5000"}]]} for k in range(4)]
    read = lambda w: {"marginSummary": {"accountValue": "200000"}, "assetPositions": [{"position": {"coin": "BTC", "szi": "1", "positionValue": "90000",
                                                                                                    "entryPx": "90000", "liquidationPx": None}}]}
    r = wb.snap(tmp_path, start, read, lb, clock=lambda: next(clock))
    assert "past the hour" in r["status"]
    assert not wb.snap_hours(tmp_path)
    ok = wb.snap(tmp_path, start - pd.Timedelta(minutes=30), read, lb, clock=lambda: start - pd.Timedelta(minutes=28))
    assert ok["status"] == "ok" and wb.snap_hours(tmp_path) == [pd.Timestamp("2026-11-20 10:00")]
    d = pd.read_parquet(wb.snap_path(tmp_path, pd.Timestamp("2026-11-20 10:00")))
    assert (pd.to_datetime(d["finished"]) == start - pd.Timedelta(minutes=28)).all()


def test_vault_snapshot_that_runs_past_its_hour_is_not_filed_under_it(tmp_path):
    from apex import vault_book as vb
    start = pd.Timestamp("2026-12-11 10:59")
    vaults = [{"summary": {"vaultAddress": vb.HLP, "name": "HLP", "tvl": "1e8", "isClosed": False, "relationship": {"type": "parent", "data": {"childAddresses": []}},
                           "leader": "0x0", "createTimeMillis": 0}}] + [
        {"summary": {"vaultAddress": f"0x{k:040x}", "name": f"v{k}", "tvl": str(1e6 + k), "isClosed": False, "relationship": {"type": "normal"},
                     "leader": "0x0", "createTimeMillis": 0}} for k in range(1, 7)]
    read = lambda v: {"marginSummary": {"accountValue": "1000000"}, "assetPositions": [{"position": {"coin": "BTC", "szi": "1", "positionValue": "90000",
                                                                                                      "entryPx": "90000", "leverage": {"value": 2}, "unrealizedPnl": "0"}}]}
    r = vb.record(tmp_path, start, read=read, fetch=lambda: vaults, clock=lambda: start + pd.Timedelta(minutes=2))
    assert "past the hour" in r["status"], r
    assert not vb.snap_hours(tmp_path)
    ok = vb.record(tmp_path, start - pd.Timedelta(minutes=30), read=read, fetch=lambda: vaults, clock=lambda: start - pd.Timedelta(minutes=29))
    assert ok["status"] == "ok", ok


def test_twap_order_is_not_known_before_it_starts(tmp_path):
    """record() stamps `seen` with the clock taken before the feed is read. An order placed while the read is in flight is in the answer with
    a start after its own `seen`, and so was counted in the hour's row before it existed. It is known from its start at the earliest."""
    from apex import declared_flow as df
    close_at = pd.Timestamp("2026-11-20 11:00")
    seen = close_at - pd.Timedelta(seconds=20)
    start = close_at + pd.Timedelta(seconds=15)
    d = pd.DataFrame([{"hash": "h", "start_ms": int(start.value // 1_000_000), "user": "u", "coin": "BTC", "side": 1, "size": 10.0, "minutes": 120.0,
                       "seen": str(seen)}])
    (tmp_path / "twaps.jsonl").write_text(d.to_json(orient="records", lines=True), encoding="utf-8")
    got = df.scheduled(df.load(tmp_path), close_at, 4)
    assert got.empty or float(got.get("BTC", 0.0)) == 0.0
    later_on = df.scheduled(df.load(tmp_path), close_at + HOUR, 4)
    assert float(later_on["BTC"]) > 0


def test_forward_desk_sources_on_hyperliquid_never_use_an_eight_hour_funding_clock():
    """The coordinator's lead (2026-11-20): hl_flow.window_book and edges.funding_clock read funding on a 00/08/16 UTC clock. Neither scores a
    forward or passing book (window_book is cluster 189, failed, on Binance's 8-hour BTC and ETH; funding_clock failed in MASTER_PLAN). The
    forward books that do use apex.edges (crypto_book's xs_carry, xs_mom, ts_trend through run_edge, and fund.py's pods) charge every
    settlement on the bar that ends at it, whatever the interval. Pinned here on hourly Hyperliquid-style funding."""
    from apex import edges
    idx = pd.date_range("2026-10-01", periods=24 * 20, freq="h")
    P = pd.DataFrame({"A": 100.0, "B": 100.0}, index=idx)
    F = pd.DataFrame({"A": 1e-5, "B": -2e-5}, index=idx)                 # a settlement every hour, on the bar that ends at it
    W = pd.DataFrame({"A": 1.0, "B": -1.0}, index=idx)
    r = edges.run_edge("x", P, P * 0 + 1e6, F, P * 0 + 0.01, fn=lambda *a: W, cost_bp=0.0)
    paid = r["fund_daily"].iloc[1:-1]
    assert np.allclose(paid, 24 * (1e-5 * 1.0 + (-2e-5) * -1.0))          # 24 settlements a full day, the long paying and the short paying
    f7 = F.fillna(0.0).rolling(24 * 7).sum().where(F.notna().rolling(24 * 7).sum() >= 15)
    sig = edges.xs_carry(P, P, F, P * 0 + 0.01)
    assert f7.notna().any().any() and sig.notna().any().any()


# ------------------------------------------------------------------------------------------------ the two fixed leaks, shown directly
def test_rotation_calm_newest_day_charges_no_exit_it_never_made():
    """Before the fix the newest day's eligibility asked for tomorrow's price (S.shift(-1)), which no newest day has, so every position was
    closed on it and the stored forward day paid the whole book's exit cost; the next run, re-read with one more day, held it again for free."""
    from apex.hl_search2 import MAX_RISE, rotation_book
    rng = np.random.default_rng(50)
    data = pairs_data(rng)
    c = data["BTC"].index[-30]
    full = rotation_book(data, margin=True, max_rise=MAX_RISE, live=True)[0]
    first = rotation_book(cut_pairs(data, c, "arrive", rng), margin=True, max_rise=MAX_RISE, live=True)[0]
    assert full[c] == first[c]
    research = rotation_book(data, margin=True, max_rise=MAX_RISE)[0]
    assert research[:data["BTC"].index[-2]].equals(full[:data["BTC"].index[-2]])      # research is unchanged before its own last day
