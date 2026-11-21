"""Trial clusters 129 to 131 and 132 to 138: sharpening carry_wide, and more to add. Rules are in docs/HL_EDGE.md sections 18 and 19, committed before any of this ran.

python -m apex.hl_plus run [--only NAME ...]   development only
python -m apex.hl_plus run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
python -m apex.hl_plus pm_btc                  cluster 137
python -m apex.hl_plus stack_max               cluster 138
python -m apex.hl_plus cap                     cluster 141
python -m apex.hl_plus more [--open-holdout NAME]    clusters 142 to 144
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import RISK_UNIT
from .hl_angles import HL_DEV, HL_HOLD, hl_net, hl_weights
from .hl_edge import TARGET_VOL, balanced, binance_funding, universe
from .hl_more import SPIKE, Sleeve, random_sides, spike_weights
from .hl_pool import trade_slowly
from .hl_search3 import extended_panel
from .portfolio import vol_target

OPENED = Path("reports/hl_plus_holdouts_opened.txt")
TOP = 100
COIN_CAP, CAP_GIVE = 0.05, 0.2
SEASON_DAYS = 90
PM_BTC_SPLIT, PM_BTC_END = "2025-12-31", "2026-09-30"
PM_BTC_DEV, PM_BTC_HOLD, PM_BTC_RISE = 0.08, 0.06, 1.0


def filled_funding(fb: pd.DataFrame, fh: pd.DataFrame) -> pd.DataFrame:
    """Binance's funding where it has one, this venue's where it does not, so coins Binance never listed can be ranked too."""
    return fb.where(fb.notna(), fh.reindex_like(fb))


def daily_target(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], top: int = TOP) -> pd.DataFrame:
    """The whole book's target at each close, at inverse volatility and 1 % daily risk, with no weekly hold."""
    P, V = D["P"], D["V"]
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(sig.where(universe(V, top)[0])) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    return w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT


def spike_sides_hl(fb: pd.DataFrame, V: pd.DataFrame, top: int = TOP, btc: str = "BTC") -> Tuple[pd.DataFrame, pd.DataFrame]:
    """funding_spike's rule among this venue's largest coins, read on Binance's funding as carry is."""
    elig = universe(V, top)[0].reindex_like(fb).fillna(False).copy()
    if btc in elig:
        elig[btc] = False
    return (-1.0 * (fb >= SPIKE) + 1.0 * (fb <= -SPIKE)).where(elig, 0.0).fillna(0.0), elig


def wide_signals(P: pd.DataFrame, V: pd.DataFrame, OI: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """Clusters 132 to 136. Higher means long, from data through its own day."""
    r = P.pct_change(fill_method=None)
    adv = V.rolling(30, min_periods=10).mean()
    return {"hl_mom28": np.log(P.shift(1)) - np.log(P.shift(28)),
            "hl_amihud": (r.abs() / V.where(V > 0)).rolling(30, min_periods=10).mean(),
            "hl_turnover": -(V.rolling(7, min_periods=5).mean() / adv),
            "hl_quiet": -(r.rolling(7, min_periods=5).std() / r.rolling(60, min_periods=30).std()),
            "hl_oi_fade": -(np.log(OI) - np.log(OI.shift(7))).reindex_like(P)}


def load_oi() -> pd.DataFrame:
    o = pd.read_parquet("data/hl/stats/open_interest.parquet")
    o["time"] = pd.to_datetime(o["time"])
    return o.pivot_table(index="time", columns="coin", values="open_interest")


def pm_btc_book(d: pd.DataFrame, fund_mult: float = 1.0, cost_mult: float = 1.0, delay_days: int = 0) -> pd.Series:
    """Cluster 137: pm_hype's rule on wrapped BTC, one unit per unit of capital, borrowing nothing. The documentation's +100 % is where a resize is forced, at BTC's lower loan to value."""
    from .hl_pm import pm_hype
    x = d
    if delay_days:
        x = d.copy()
        x.attrs["funding"] = d.attrs["funding"].shift(24 * delay_days).dropna()
    return pm_hype(x, 1.0, fund_mult=fund_mult, cost_mult=cost_mult, rise=PM_BTC_RISE)[0]


def passes_pm_btc(dev: float, hold: float, half: float, double: float) -> bool:
    return dev > PM_BTC_DEV and hold > PM_BTC_HOLD and half > 0 and double > 0


def _annual(r: pd.Series) -> float:
    r = r.dropna()
    return float((1 + r).prod() ** (365 / max(len(r), 1)) - 1) if len(r) else 0.0


def run_pm_btc() -> bool:
    from .hl_search2 import load_pairs
    d = load_pairs(quiet=True)["BTC"]
    r, half, double, late = pm_btc_book(d), pm_btc_book(d, fund_mult=0.5), pm_btc_book(d, cost_mult=2.0), pm_btc_book(d, delay_days=1)
    dev, hold = _annual(r[:PM_BTC_SPLIT]), _annual(r[pd.Timestamp(PM_BTC_SPLIT) + pd.Timedelta(days=1):PM_BTC_END])
    ok = passes_pm_btc(dev, hold, _annual(half[:PM_BTC_END]), _annual(double[:PM_BTC_END]))
    h = r[pd.Timestamp(PM_BTC_SPLIT) + pd.Timedelta(days=1):PM_BTC_END]
    print(f"pm_btc {r.index[0].date()} to {PM_BTC_END}: to {PM_BTC_SPLIT} {dev:+.1%} a year, after it {hold:+.1%}, funding halved {_annual(half[:PM_BTC_END]):+.1%}, double cost {_annual(double[:PM_BTC_END]):+.1%}, a day late {_annual(late[:PM_BTC_END]):+.1%}, worst day {r.min():+.2%}, DD {(1 - (1 + h).cumprod() / (1 + h).cumprod().cummax()).max():.2%}, Sharpe after {sharpe(h, 365):.2f}. {'PASSES' if ok else 'FAILS'}", flush=True)
    return ok


def run_stack_max() -> None:
    from . import hl_quant as q
    from . import hl_xyz as x
    from .broad import load_universe, run as broad_run, sleeves as broad_sleeves
    from .hl_multi import HOLD_END
    from .hl_pm import pm_hype
    from .hl_search2 import load_pairs
    D = extended_panel(HL_HOLD[1])
    P, cols = D["P"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    wide = vol_target(hl_net(hl_weights(sig, D, top=TOP), D)[0], TARGET_VOL, 365)
    d = x.load()
    fade = x.weekend_fade(d)[0]
    hy = pm_hype(load_pairs(quiet=True)["HYPE"], 1.0)[0]
    ten = pd.date_range(fade[fade != 0].index[0], HOLD_END)
    core = (0.5 * wide + 0.5 * hy).dropna().reindex(ten).dropna()
    PB, QB, FB = load_universe()
    raw_trend = broad_run(broad_sleeves(PB, QB, FB, 50)["ts_trend"], PB, QB, FB, 50)["net"]
    trend = vol_target(raw_trend, TARGET_VOL, 365)
    print("trend median scale", round(float((trend / raw_trend.replace(0, np.nan)).dropna().median()), 2))
    ml = q.neutral_book(pd.read_parquet("data/hl/quant/ml_net_sig.parquet").reindex(index=PB.index, columns=PB.columns), PB, QB, FB)[0]
    macro = pd.read_parquet("reports/fund/perp_book_returns.parquet")["macro"]

    def show(label, a):
        r = stack_sum(core, fade, a, trend, ml, macro)
        eq = (1 + r).cumprod()
        print(f"  {label:34s} annual {eq.iloc[-1] ** (365 / len(r)) - 1:+7.1%}, Sharpe {sharpe(r, 365):5.2f}, max DD {(1 - eq / eq.cummax()).max():6.2%}, worst day {r.min():+.2%}", flush=True)

    idx = core.index
    print("each on these dates:", {k: (round(sharpe(v.reindex(idx).fillna(0), 365), 2), round(float(v.reindex(idx).fillna(0).mean() * 365), 3)) for k, v in (("wide", wide), ("hype", hy), ("fade", fade), ("trend", trend), ("ml", ml), ("macro", macro))})
    print("correlations\n" + pd.DataFrame({"core": core, "fade": fade.reindex(idx).fillna(0), "trend": trend.reindex(idx), "ml": ml.reindex(idx), "macro": macro.reindex(idx)}).corr().round(2).to_string())
    for a in (0.0, 0.5, 1.0):
        show(f"full_stack_w + {a:.1f} of each", a)
    for name, fm in (("half the fade", 0.5), ("no fade", 0.0)):
        r = stack_sum(core, fade * fm, 1.0, trend, ml, macro)
        eq = (1 + r).cumprod()
        print(f"  1.0 of each, {name:21s} annual {eq.iloc[-1] ** (365 / len(r)) - 1:+7.1%}, Sharpe {sharpe(r, 365):5.2f}, max DD {(1 - eq / eq.cummax()).max():6.2%}", flush=True)


def stack_sum(core: pd.Series, fade: pd.Series, share: float, *others: pd.Series) -> pd.Series:
    """full_stack's return plus share of each added book. These add. A book with no record that day adds nothing. Margin use rises with them, and that is measured elsewhere."""
    from . import hl_xyz as x
    r = x.stack_return(core, fade)
    for o in others:
        r = r + share * o.reindex(r.index).fillna(0.0)
    return r


def capped(w: pd.DataFrame, scale: pd.Series, cap: float = COIN_CAP) -> pd.DataFrame:
    """Positions as a share of capital after the book's vol scale, none past the cap. What is cut is not moved elsewhere."""
    return w.mul(scale.reindex(w.index).fillna(1.0), axis=0).clip(-cap, cap)


def passes_cap(dev: float, wide_dev: float, hold: float, wide_hold: float, late: float, double: float, squeeze: float, wide_squeeze: float) -> bool:
    return dev >= wide_dev - CAP_GIVE and hold >= wide_hold - CAP_GIVE and late > 0 and double > 0 and squeeze > wide_squeeze / 2


def run_cap() -> bool:
    from .hl_hold import shock_squeeze, vol_scale
    D = extended_panel(HL_HOLD[1])
    P, cols = D["P"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    w0 = hl_weights(sig, D, top=TOP)
    raw = hl_net(w0, D)[0]
    scale = vol_scale(raw)
    wide = raw * scale.reindex(raw.index)

    def book(delay=0, c=1.0):
        return hl_net(capped(hl_weights(sig, D, delay, top=TOP), scale), D, c)[0]

    r = book()
    dev, wdev, hold, whold = [sharpe(x[a:b], 365) for x, (a, b) in ((r, HL_DEV), (wide, HL_DEV), (r, HL_HOLD), (wide, HL_HOLD))]
    late, double = sharpe(book(1)[HL_HOLD[0]:HL_HOLD[1]], 365), sharpe(book(0, 2.0)[HL_HOLD[0]:HL_HOLD[1]], 365)
    days = w0.loc[HL_HOLD[0]:HL_HOLD[1]].index
    wc, wu = capped(w0, scale), w0.mul(scale.reindex(w0.index).fillna(1.0), axis=0)
    sq = lambda w, n, m: min(shock_squeeze(w.loc[t], n, m) for t in days)
    ok = passes_cap(dev, wdev, hold, whold, late, double, sq(wc, 1, 3.0), sq(wu, 1, 3.0))
    h = r[HL_HOLD[0]:HL_HOLD[1]]
    print(f"carry_cap at {COIN_CAP:.0%} a coin: development {dev:.2f} against {wdev:.2f}, holdout {hold:.2f} against {whold:.2f}, late {late:.2f}, double {double:.2f}, annual on the holdout {(1 + h).prod() ** (365 / len(h)) - 1:+.1%} against {(1 + wide[HL_HOLD[0]:HL_HOLD[1]]).prod() ** (365 / len(h)) - 1:+.1%}, DD {(1 - (1 + h).cumprod() / (1 + h).cumprod().cummax()).max():.2%}. {'PASSES' if ok else 'FAILS'}", flush=True)
    print(f"  largest position, median and most: uncapped {wu[days[0]:days[-1]].abs().max(axis=1).median():.1%}, {wu[days[0]:days[-1]].abs().max(axis=1).max():.1%}. Capped {wc[days[0]:days[-1]].abs().max(axis=1).max():.1%}", flush=True)
    for n, m, lab in ((1, 3.0, "largest short +300 %"), (5, 1.0, "5 largest shorts +100 %"), (5, 0.5, "5 largest shorts +50 %")):
        print(f"  {lab:26s} worst: uncapped {sq(wu, n, m):+.2%}, capped {sq(wc, n, m):+.2%}", flush=True)
    return ok


def trend_z(P: pd.DataFrame) -> pd.DataFrame:
    """The trend rule's score: 20, 60 and 120-day returns, each in units of its own expected size."""
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    return sum(((np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3


def trend_target(P: pd.DataFrame, V: pd.DataFrame, top: int = TOP, floor: float = 1e6, delay: int = 0) -> pd.DataFrame:
    """Cluster 142. Each coin long or short by the sign of its own trend, rebuilt daily, on the wider list."""
    z = trend_z(P)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (np.sign(z) / dvol).where(universe(V, top, floor)[0] & z.notna(), 0.0).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    return w.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)


def agree_weights(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], delay: int = 0, top: int = TOP) -> pd.DataFrame:
    """Cluster 143. carry_wide's sides, kept only where the coin's own trend agrees: a short on a falling coin, a long on a rising one. All seven weekdays."""
    P, V = D["P"], D["V"]
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    side = balanced(sig.where(universe(V, top)[0]))
    z = trend_z(P)
    keep = ((side > 0) & (z > 0)) | ((side < 0) & (z < 0))
    w = (side.where(keep, 0.0) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    out = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in range(7)) / 7
    return out.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)


def seasoned(sig: pd.DataFrame, P: pd.DataFrame, days: int = SEASON_DAYS) -> pd.DataFrame:
    """Cluster 144. A coin enters the book after this many days with a price here."""
    return sig.where(P.notna().cumsum() >= days)


def capped_book(w: pd.DataFrame, D: Dict[str, pd.DataFrame], cost_mult: float = 1.0, keep: Optional[pd.DataFrame] = None) -> Tuple[pd.Series, int]:
    """Sized by the book's own trailing volatility, then no coin past the cap, as in cluster 141. keep (True where a position stays)
    zeroes positions after the scale and the cap, so what it removes is not given to other coins (cluster `event_blacklist`, 2026-11-20)."""
    from .hl_hold import vol_scale
    raw = hl_net(w, D)[0]
    pos = capped(w, vol_scale(raw))
    if keep is not None:
        pos = pos.where(keep.reindex(index=pos.index, columns=pos.columns).fillna(True).astype(bool), 0.0)
    return hl_net(pos, D, cost_mult)


def run_more(open_holdout: Optional[str] = None) -> None:
    from .fund.hl_shadow import trend_weights
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)

    def noise(g):
        return capped_book(hl_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D, top=TOP), D)[0]

    base = capped_book(hl_weights(sig, D, top=TOP), D)[0]
    trend50 = capped_book(trend_weights(P, V, delist_exit=False), D)[0]      # research (HL_EDGE 95)
    out = [
        (Sleeve("hl_trend100", lambda d, c: capped_book(trend_target(P, V, delay=d), D, c), noise, HL_DEV, HL_HOLD, 365, False, 142), trend50, "trend on 50 coins"),
        (Sleeve("carry_agree", lambda d, c: capped_book(agree_weights(sig, D, d), D, c), noise, HL_DEV, HL_HOLD, 365, False, 143), base, "carry_cap"),
        (Sleeve("carry_seasoned", lambda d, c: capped_book(hl_weights(seasoned(sig, P), D, d, top=TOP), D, c), noise, HL_DEV, HL_HOLD, 365, False, 144), base, "carry_cap"),
    ]
    for s, ref, label in out:
        if open_holdout and s.name != open_holdout:
            continue
        ok = s.judge()
        a, b = s.dev
        mine, other = sharpe(s.book(0, 1.0)[0][a:b], 365), sharpe(ref[a:b], 365)
        ok = ok and mine > other
        print(f"{'':26s} must beat {label} on the same dates: {mine:.2f} against {other:.2f}. {'Beats it' if mine > other else 'FAILS on this, so its holdout stays locked'}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{s.name} did not pass development, so its holdout stays locked")
            _note_opened(s.name)
            s.open_holdout()
            a, b = s.hold
            print(f"{'':26s} {label} on the same dates: {sharpe(ref[a:b], 365):.2f}", flush=True)


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def sleeves() -> Tuple[Dict[str, Sleeve], Dict[str, pd.Series]]:
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fb = binance_funding(cols, P.index).reindex(columns=cols)
    plain = -fb.rolling(7, min_periods=5).sum()
    fill = -filled_funding(fb, D["F"]).rolling(7, min_periods=5).sum()
    target = daily_target(plain, D)
    sides, elig = spike_sides_hl(fb, V)

    def sized(w, c):
        raw, n = hl_net(w, D, c)
        return vol_target(raw, TARGET_VOL, 365), n

    def noise(g):
        return sized(hl_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D, top=TOP), 1.0)[0]

    out = {
        "carry_fill": Sleeve("carry_fill", lambda d, c: sized(hl_weights(fill, D, d, top=TOP), c), noise, HL_DEV, HL_HOLD, 365, False, 129),
        "carry_daily": Sleeve("carry_daily", lambda d, c: sized(trade_slowly(target, P, delay=d), c), noise, HL_DEV, HL_HOLD, 365, False, 130),
        "hl_spike": Sleeve("hl_spike", lambda d, c: hl_net(spike_weights(sides, P, d, btc="BTC"), D, c), lambda g: hl_net(spike_weights(random_sides(sides, elig, g), P, btc="BTC"), D)[0], HL_DEV, HL_HOLD, 365, False, 131),
    }
    wide = sized(hl_weights(plain, D, top=TOP), 1.0)[0]
    for i, (name, sg) in enumerate(wide_signals(P, V, load_oi()).items()):
        out[name] = Sleeve(name, lambda d, c, sg=sg: sized(hl_weights(sg, D, d, top=TOP), c), noise, HL_DEV, HL_HOLD, 365, False, 132 + i)
    return out, {"carry_fill": wide, "carry_daily": wide}


def run(open_holdout: Optional[str] = None, only=()) -> None:
    all_, bars = sleeves()
    for name, s in all_.items():
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue
        ok = s.judge()
        if name in bars:
            a, b = s.dev
            mine, wide = sharpe(s.book(0, 1.0)[0][a:b], 365), sharpe(bars[name][a:b], 365)
            ok = ok and mine > wide
            print(f"{'':26s} must beat carry_wide on the same dates: {mine:.2f} against {wide:.2f}. {'Beats it' if mine > wide else 'FAILS on this, so its holdout stays locked'}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            s.open_holdout()
            if name in bars:
                a, b = s.hold
                print(f"{'':26s} carry_wide on the same dates: {sharpe(bars[name][a:b], 365):.2f}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run", "pm_btc", "stack_max", "cap", "more"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    if v.cmd == "pm_btc":
        run_pm_btc()
    elif v.cmd == "stack_max":
        run_stack_max()
    elif v.cmd == "cap":
        run_cap()
    elif v.cmd == "more":
        run_more(v.open_holdout)
    else:
        run(v.open_holdout, v.only)
