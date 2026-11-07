"""Trial clusters 182 to 189: who is trading, on which side and at what hour. Rules are in docs/HL_EDGE.md section 27, committed before any of this was downloaded.

python -m apex.data.hourly                 downloads the bars
python -m apex.hl_flow run                 development only
python -m apex.hl_flow run --open-holdout NAME   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import load_universe
from .data.hourly import FEATURES, HOURS
from .hl_angles import HL_DEV, HL_HOLD, hl_weights
from .hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP, TARGET_VOL
from .hl_more import Sleeve
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import TOP, capped_book
from .hl_pool import stagger_weights
from .hl_search3 import extended_panel
from .hl_supply import LIST_TOP
from .portfolio import vol_target

OPENED = Path("reports/hl_flow_holdouts_opened.txt")
SPOT = Path("data/binance_spot")
FAST, SLOW, SLOW_MIN = 7, 90, 45
TUG_DAYS, TUG_MIN = 28, 21
SMOOTH_DAYS, SMOOTH_MIN = 56, 42
WINDOW, WINDOW_DAYS = 6, 365
HOUR_COINS = ("BTCUSDT", "ETHUSDT")
FEATURE_NAMES = ("ret", "ret_us", "up", "down", "n", "m2", "m3", "qvol", "qvol_us", "trades", "taker")


def load_features(index: pd.DatetimeIndex, columns, root: Path = FEATURES) -> Dict[str, pd.DataFrame]:
    """A panel per feature, on the book's dates and coins. A coin without bars stays blank."""
    rows = {p.stem: pd.read_parquet(p) for p in Path(root).glob("*.parquet")}
    return {k: pd.concat({c: d[k] for c, d in rows.items()}, axis=1).reindex(index=index, columns=columns) for k in FEATURE_NAMES}


def _sums(x: pd.DataFrame, days: int, m: int) -> pd.DataFrame:
    return x.rolling(days, min_periods=m).sum()


def _fast_slow(top: pd.DataFrame, bottom: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """The same ratio over a week and over 90 days, ended the day before. Both sides blank together, so a missing day is not read as a zero."""
    t, b = top.where(bottom.notna()), bottom.where(top.notna())
    fast = _sums(t, FAST, FAST - 2) / _sums(b, FAST, FAST - 2).where(lambda x: x > 0)
    slow = _sums(t, SLOW, SLOW_MIN) / _sums(b, SLOW, SLOW_MIN).where(lambda x: x > 0)
    return fast.shift(1), slow.shift(1)


def size_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 182. Dollars a trade this week against 90 days. Long where the trades are growing, short where small traders are arriving."""
    a, b = _fast_slow(f["qvol"], f["trades"].where(f["trades"] > 0))
    return np.log(a.where(a > 0) / b.where(b > 0))


def taker_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 183. Minus the buyers' share of taker volume this week against 90 days. Short the coin being chased."""
    a, b = _fast_slow(f["taker"], f["qvol"])
    return -(a - b)


def tug_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 184. 28 days of return in US hours less 28 days in the other hours. Long the coin US hours are buying."""
    us = _sums(f["ret_us"], TUG_DAYS, TUG_MIN)
    return (us - (_sums(f["ret"], TUG_DAYS, TUG_MIN) - us)).shift(1)


def skew_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 185. Minus 28 days' realised skew of hourly returns, as sqrt(N) sum r^3 / (sum r^2)^1.5. Short the lottery."""
    n, m2, m3 = _sums(f["n"], TUG_DAYS, TUG_MIN), _sums(f["m2"], TUG_DAYS, TUG_MIN), _sums(f["m3"], TUG_DAYS, TUG_MIN)
    return (-(np.sqrt(n) * m3 / m2.where(m2 > 0) ** 1.5)).shift(1)


def smooth_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 186. 56 days of up hours less down hours, as a share of hours. Long the coin rising in many small steps, short the one falling so."""
    return ((_sums(f["up"], SMOOTH_DAYS, SMOOTH_MIN) - _sums(f["down"], SMOOTH_DAYS, SMOOTH_MIN)) / _sums(f["n"], SMOOTH_DAYS, SMOOTH_MIN).where(lambda x: x > 0)).shift(1)


def us_share_signal(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Cluster 187. Share of a coin's dollars traded in US hours this week against 90 days. Long where it rises."""
    a, b = _fast_slow(f["qvol_us"], f["qvol"])
    return a - b


def spot_volume(index: pd.DatetimeIndex, columns, root: Path = SPOT) -> pd.DataFrame:
    """Daily spot dollars under the perp's name. 1000PEPEUSDT trades as PEPEUSDT on spot."""
    out = {}
    for c in columns:
        for name in (c, c[4:] if c.startswith("1000") else c):
            p = Path(root) / f"{name}.parquet"
            if p.exists():
                out[c] = pd.read_parquet(p)["qvol"]
                break
    return pd.concat(out, axis=1).reindex(index=index, columns=columns) if out else pd.DataFrame(np.nan, index=index, columns=columns)


def leverage_signal(perp: pd.DataFrame, spot: pd.DataFrame) -> pd.DataFrame:
    """Cluster 188. Minus the perp's share of perp and spot dollars this week against 90 days. Short where the trading is turning to leverage. A coin with no spot on the venue has no signal."""
    both = perp.where(perp > 0) + spot.where(spot > 0)
    a, b = _fast_slow(perp.where(both.notna()), both)
    return -(a - b)


def to_venue(sig: pd.DataFrame, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """A signal from Binance's flow read onto this venue's coins. Binance's 1000PEPEUSDT is kPEPE here."""
    names = {}
    for c in sig.columns:
        x = c[:-4] if c.endswith("USDT") else c
        names[c] = f"k{x[4:]}" if x.startswith("1000") and not x.startswith("1000000") else x
    s = sig.rename(columns=names)
    return s.loc[:, ~s.columns.duplicated()].reindex(index=index, columns=columns)


def hour_table(close: pd.Series) -> pd.DataFrame:
    """Days by 24 hours. Each cell is the log return from the last close before that hour to that hour's close."""
    r = np.log(close).diff()
    return pd.DataFrame({"r": r, "day": r.index.floor("D"), "h": r.index.hour}).pivot(index="day", columns="h", values="r").reindex(columns=range(24))


def window_starts(table: pd.DataFrame, length: int = WINDOW, days: int = WINDOW_DAYS) -> pd.Series:
    """Cluster 189. Each day, from the year up to the day before, the run of hours with the best mean return, wrapping past midnight. Blank when even that was not positive, or before a year of record. A tie goes to the earliest hour."""
    a = table.rolling(days, min_periods=days).mean().shift(1).to_numpy()
    runs = sum(np.roll(a, -k, axis=1) for k in range(length))
    start = pd.Series(np.nan, index=table.index)
    ok = ~np.isnan(runs).any(axis=1)
    best = np.argmax(np.where(np.isnan(runs), -np.inf, runs), axis=1)
    pos = np.take_along_axis(runs, best[:, None], axis=1)[:, 0] > 0
    start[ok & pos] = best[ok & pos]
    return start


def window_book(close: pd.DataFrame, funding: pd.DataFrame, start: pd.Series, delay: int = 0, cost_mult: float = 1.0, length: int = WINDOW, cost_bp: float = PERP_TAKER_BP + SLIP_LARGE_BP) -> Tuple[pd.Series, int]:
    """Long the coins equally at 1x for the window, flat otherwise, recorded on the day it opened. A new window while one is still open is skipped. delay opens and closes that many hours late. Each side costs cost_bp, and funding, a daily sum over three stamps, is paid at each stamp at 00, 08 and 16 UTC at or inside the window."""
    lg = np.log(close.resample("h").last())
    F = funding.reindex(columns=close.columns)
    out = pd.Series(0.0, index=start.index)
    trades, free = 0, pd.Timestamp.min
    for day, h in zip(start.index, start.to_numpy()):
        if np.isnan(h):
            continue
        a = day + pd.Timedelta(hours=int(h) + delay)
        a0, b0 = a - pd.Timedelta(hours=1), a + pd.Timedelta(hours=length - 1)      # a window's return runs from the close before its first hour to the close of its last
        if a < free or a0 not in lg.index or b0 not in lg.index:
            continue
        move = np.expm1(lg.loc[b0] - lg.loc[a0])
        if move.isna().any():
            continue
        stamps = sum(1 for k in range(length + 1) if (a + pd.Timedelta(hours=k)).hour % 8 == 0)
        paid = float(F.asof(day).fillna(0.0).mean()) * stamps / 3 if len(F) else 0.0
        out[day] = float(move.mean()) - (2 * cost_bp * 1e-4 + paid) * cost_mult
        trades += 1
        free = a + pd.Timedelta(hours=length)
    return out, trades


def random_starts(start: pd.Series, g: np.random.Generator) -> pd.Series:
    """The control: the same days in the market at random hours."""
    return start.where(start.isna(), pd.Series(g.integers(0, 24, len(start)).astype(float), index=start.index))


def load_hours(root: Path = HOURS, coins=HOUR_COINS) -> pd.DataFrame:
    return pd.concat({c: pd.read_parquet(Path(root) / f"{c}.parquet")["close"] for c in coins}, axis=1).sort_index()


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def signals(P: pd.DataFrame, Q: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    f = load_features(P.index, P.columns)
    return {"trade_size": size_signal(f), "taker_fade": taker_signal(f), "us_tug": tug_signal(f), "hour_skew": skew_signal(f),
            "smooth_mom": smooth_signal(f), "us_share": us_share_signal(f), "leverage_share": leverage_signal(Q, spot_volume(P.index, P.columns))}


def run(open_holdout: Optional[str] = None) -> None:
    PB, QB, FB = load_universe()
    sig = signals(PB, QB)
    D = extended_panel(HL_HOLD[1])

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    dates = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
    for i, (name, s) in enumerate(sig.items()):
        if open_holdout and name != open_holdout:
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(s.notna()), PB, QB, top=LIST_TOP))[0]

        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, PB, QB, d, top=LIST_TOP), c), noise, *dates, 365, False, 182 + i)
        ok = sl.judge()
        r = capped_book(hl_weights(to_venue(s, D["P"].index, D["P"].columns), D, top=TOP), D)[0]
        print(f"{'':26s} this venue's coins, capped, development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            print(f"{'':26s} this venue's coins, capped, holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}, by year { {int(y): round(sharpe(g, 365), 2) for y, g in r.groupby(r.index.year)} }", flush=True)
    if open_holdout in (None, "best_hours"):
        H = load_hours()
        start = window_starts(hour_table(np.exp(np.log(H).diff().mean(axis=1).cumsum())))
        F = FB.reindex(columns=list(HOUR_COINS))

        def book(d, c, st=start):
            return window_book(H, F, st, d, c)

        print(f"best_hours: in the market {start[DEV_START:DEV_END].notna().mean():.0%} of development days. Most chosen start hours {start[DEV_START:DEV_END].value_counts().head(5).to_dict()}", flush=True)
        sl = Sleeve("best_hours", book, lambda g: book(0, 1.0, random_starts(start, g))[0], *dates, 365, True, 189)
        ok = sl.judge()
        if open_holdout:
            if not ok:
                raise SystemExit("best_hours did not pass development, so its holdout stays locked")
            _note_opened("best_hours")
            sl.open_holdout()


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    v = a.parse_args()
    run(v.open_holdout)
