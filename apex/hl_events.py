"""Trial clusters 114 to 125: earnings, the Fed, implied volatility and credit, and a sharper carry core. Rules are in docs/HL_EDGE.md section 16, committed before any of this ran.

python -m apex.data.events all                   the data
python -m apex.hl_events run [--only NAME ...]   development only
python -m apex.hl_events run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import load_universe
from .data.events import ROOT as EVENTS, load_earnings
from .hl_angles import HL_DEV, HL_HOLD, hl_book, hl_net, hl_weights
from .hl_edge import TARGET_VOL, binance_funding, universe
from .hl_more import BTC, ETF_DEV, ETF_FUNDING, ETF_HOLD, ETF_SIDE_BP, ETH, Sleeve, etf_book, load_etfs, random_spells
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_pool import har_signal
from .hl_search3 import extended_panel
from .portfolio import vol_target

OPENED = Path("reports/hl_events_holdouts_opened.txt")
ST_DEV, ST_HOLD = ("2016-03-01", "2021-12-31"), ("2022-01-01", "2026-09-30")
PRE_DAYS, POST_DAYS = 3, 1
STOCK_WEIGHT, LONG_CAP, PEAD_CAP = 0.05, 1.0, 1.5
PEAD_SURPRISE, PEAD_HOLD = 5.0, 20
MIN_USD = 50e6
BETA_DAYS = 60
RV_DAYS, VRP_MEDIAN, VRP_MIN = 21, 252, 126
CURVE = 0.90
CREDIT_DAYS = 20
SPREAD_MEDIAN, SPREAD_MIN, SCALE_LOW, SCALE_HIGH = 180, 60, 0.5, 1.5
TIGHT_K = 10
WIDE_TOP = 100


# ------------------------------------------------------------------------------- stock panels
def load_stocks(index: pd.DatetimeIndex, root: Path = EVENTS) -> Tuple[pd.DataFrame, pd.DataFrame]:
    c, u = {}, {}
    for p in sorted((Path(root) / "stocks").glob("*.parquet")):
        d = pd.read_parquet(p)
        c[p.stem], u[p.stem] = d["close"], d["usd"]
    return pd.DataFrame(c).reindex(index), pd.DataFrame(u).reindex(index)


def session_of(index: pd.DatetimeIndex, day: pd.Timestamp) -> int:
    """The first session on or after a date. -1 past the end."""
    i = index.searchsorted(day)
    return int(i) if i < len(index) else -1


def stock_beta(C: pd.DataFrame, spy: pd.Series) -> pd.DataFrame:
    r, m = np.log(C).diff(), np.log(spy).diff()
    return r.rolling(BETA_DAYS, min_periods=30).cov(m).div(m.rolling(BETA_DAYS, min_periods=30).var(), axis=0).shift(1).clip(0.0, 3.0).fillna(1.0)


def hedged(w: pd.DataFrame, beta: pd.DataFrame, cap: float) -> pd.DataFrame:
    """Gross of the stocks capped, then SPY for the book's beta. One closing weight per stock and date."""
    w = w.mul((cap / w.abs().sum(axis=1).replace(0.0, np.nan)).clip(upper=1.0).fillna(1.0), axis=0)
    out = w.copy()
    out["SPY"] = -(w * beta.reindex_like(w)).sum(axis=1)
    return out


def stock_book(w: pd.DataFrame, C: pd.DataFrame, spy: pd.Series, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """Cost per side on stocks and SPY. Funding is charged on longs at ETF_FUNDING, and a short receives nothing, which is on the safe side."""
    P = C.copy()
    P["SPY"] = spy
    w = w.shift(delay).fillna(0.0)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    days = pd.Series(P.index, index=P.index).diff().dt.days.fillna(1.0)
    fund = held.clip(lower=0.0).sum(axis=1) * ETF_FUNDING * cost_mult * days / 365
    net = (held * P.pct_change(fill_method=None).reindex(columns=held.columns).fillna(0.0)).sum(axis=1) - fund - (change * ETF_SIDE_BP * 1e-4 * cost_mult).sum(axis=1)
    return net, int((change.drop(columns="SPY") > 0).sum().sum())


# ------------------------------------------------------------------------------- cluster 114: earn_premium
def premium_weights(E: pd.DataFrame, C: pd.DataFrame, U: pd.DataFrame) -> pd.DataFrame:
    """Long from the close 3 sessions before the announcement date to the close of the session after it. Weight at a close earns from the next session."""
    w = pd.DataFrame(0.0, index=C.index, columns=C.columns)
    liquid = U.rolling(30, min_periods=20).median().shift(1).ge(MIN_USD)
    for _, r in E.iterrows():
        s = r["symbol"]
        if s not in C.columns:
            continue
        i = session_of(C.index, r["date"])
        if i < PRE_DAYS or not liquid[s].iloc[i - PRE_DAYS] or np.isnan(C[s].iloc[i - PRE_DAYS]):
            continue
        w.iloc[i - PRE_DAYS:i + POST_DAYS, w.columns.get_loc(s)] = STOCK_WEIGHT
    return w


# ------------------------------------------------------------------------------- cluster 115: pead
def pead_events(E: pd.DataFrame, C: pd.DataFrame, U: pd.DataFrame) -> pd.DataFrame:
    """Entry is the close of the session after the announcement date, for a surprise of 5 % or more that the price agreed with over those two sessions. The time of day is often not given, so this is never earlier than it could be known."""
    liquid = U.rolling(30, min_periods=20).median().shift(1).ge(MIN_USD)
    rows = []
    for _, r in E.iterrows():
        s = r["symbol"]
        if s not in C.columns or np.isnan(r["surprise"]):
            continue
        i = session_of(C.index, r["date"])
        if i < 1 or i + 1 >= len(C.index) or not liquid[s].iloc[i]:
            continue
        a, b = C[s].iloc[i - 1], C[s].iloc[i + 1]
        if np.isnan(a) or np.isnan(b):
            continue
        move = b / a - 1
        if r["surprise"] >= PEAD_SURPRISE and move > 0:
            rows.append((s, i + 1, 1.0))
        elif r["surprise"] <= -PEAD_SURPRISE and move < 0:
            rows.append((s, i + 1, -1.0))
    return pd.DataFrame(rows, columns=["symbol", "at", "side"])


def pead_weights(ev: pd.DataFrame, C: pd.DataFrame, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """Held 20 sessions, and a new event in the same stock replaces it. rng takes a random side, as the control."""
    w = pd.DataFrame(0.0, index=C.index, columns=C.columns)
    for _, r in ev.sort_values("at").iterrows():
        side = float(rng.choice([-1.0, 1.0])) if rng is not None else r["side"]
        w.iloc[int(r["at"]):int(r["at"]) + PEAD_HOLD, w.columns.get_loc(r["symbol"])] = side * STOCK_WEIGHT
    return w


# ------------------------------------------------------------------------------- clusters 116 to 119: index timing
def fomc_weights(dates: pd.DatetimeIndex, C: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    """On at the close before a scheduled decision, off at the close of that day, half each of SPY and QQQ."""
    decision = pd.Series(C.index.isin(dates), index=C.index)
    on = decision.shift(-1, fill_value=False).astype(float)
    return pd.DataFrame({c: on * 0.5 for c in C.columns}, index=C.index).shift(delay).fillna(0.0)


def on_weights(on: pd.Series, C: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    x = on.reindex(C.index).fillna(False).astype(float)
    return pd.DataFrame({c: x * 0.5 for c in C.columns}, index=C.index).shift(delay).fillna(0.0)


def vrp_signal(vix: pd.Series, spy: pd.Series) -> pd.Series:
    """The VIX less 21-day realised on SPY, above its median over a year up to the day before."""
    rv = np.log(spy).diff().rolling(RV_DAYS, min_periods=RV_DAYS).std() * np.sqrt(252) * 100
    v = vix.reindex(spy.index).ffill(limit=3) - rv
    return v > v.rolling(VRP_MEDIAN, min_periods=VRP_MIN).median().shift(1)


def curve_signal(v: pd.DataFrame) -> pd.Series:
    """One-month implied volatility well under three-month: calm, with nobody paying up for this week."""
    return (v["vix"] / v["vix3m"]) < CURVE


def credit_signal(hyg: pd.Series, ief: pd.Series) -> pd.Series:
    """High yield bonds have beaten Treasuries over 20 sessions."""
    ratio = np.log(hyg / ief)
    return (ratio - ratio.shift(CREDIT_DAYS)) > 0


def crypto_weights(on: pd.Series, P: pd.DataFrame, delay: int = 0, coins=(BTC, ETH)) -> pd.DataFrame:
    """A US close comes before the same crypto day's close, so that day's signal is known at it. Weekends carry Friday's."""
    x = on.astype(float).reindex(P.index).ffill(limit=4).fillna(0.0)
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for c in coins:
        w[c] = x / len(coins)
    return w.shift(delay).fillna(0.0)


# ------------------------------------------------------------------------------- clusters 120 to 125: the carry core
def carry_spread(sig: pd.DataFrame, F7: pd.DataFrame, V: pd.DataFrame, top: int = 50) -> pd.Series:
    """What the book's shorts are paying over what its longs are, on trailing funding. The carry on offer."""
    from .hl_edge import balanced
    side = balanced(sig.where(universe(V, top)[0]))
    return F7.where(side < 0).mean(axis=1) - F7.where(side > 0).mean(axis=1)


def spread_scale(spread: pd.Series) -> pd.Series:
    """Against its 180-day median up to the day before, between a half and one and a half, and flat at one until there is a median."""
    return (spread / spread.rolling(SPREAD_MEDIAN, min_periods=SPREAD_MIN).median().shift(1)).clip(SCALE_LOW, SCALE_HIGH).fillna(1.0)


def tight_signal(sig: pd.DataFrame, V: pd.DataFrame, k: int = TIGHT_K, top: int = 50) -> pd.DataFrame:
    """Only the k most extreme on each side count. Everything between is out of the book. hl_weights' thirds of this are those k."""
    s = sig.where(universe(V, top)[0])
    up, down = s.rank(axis=1, ascending=False, method="first"), s.rank(axis=1, ascending=True, method="first")
    return s.where(up.le(k) | down.le(k))


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def sleeves() -> Tuple[Dict[str, Sleeve], Dict[str, pd.Series]]:
    E2 = load_etfs()
    idx = E2.index
    spy = E2["SPY"]
    C, U = load_stocks(idx)
    E = load_earnings()
    beta = stock_beta(C, spy)
    prem = premium_weights(E, C, U)
    ev = pead_events(E, C, U)
    pead = pead_weights(ev, C)
    v = pd.read_parquet(EVENTS / "vix.parquet")
    dates = pd.read_parquet(EVENTS / "fomc.parquet").index
    fo = fomc_weights(dates, E2)
    vrp = vrp_signal(v["vix"], spy)
    cur = curve_signal(v.reindex(idx).ffill(limit=3))
    hyg = pd.read_csv("data/etf/HYG_D1.csv", parse_dates=["time"]).set_index("time")["close"]
    ief = pd.read_csv("data/etf/IEF_D1.csv", parse_dates=["time"]).set_index("time")["close"]
    cred = credit_signal(hyg, ief)
    PB, QB, FB = load_universe()
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fb = binance_funding(cols, P.index).reindex(columns=cols)
    F7 = fb.rolling(7, min_periods=5).sum()
    plain_sig = -F7
    spread = carry_spread(plain_sig, F7, V)
    scale = spread_scale(spread)
    har = har_signal(fb, P, V)
    tight = tight_signal(plain_sig, V)
    blend = -((fb + D["F"].reindex_like(fb)) / 2).rolling(7, min_periods=5).sum()

    def sized(w, c):
        raw, n = hl_net(w, D, c)
        return vol_target(raw, TARGET_VOL, 365), n

    def noise(g):
        return hl_book(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D)[0]

    def wide(dl, c):
        return sized(hl_weights(plain_sig, D, dl, top=WIDE_TOP), c)

    out: Dict[str, Sleeve] = {
        "earn_premium": Sleeve("earn_premium", lambda d, c: stock_book(hedged(prem, beta, LONG_CAP), C, spy, d, c), lambda g: stock_book(hedged(random_spells(prem, g), beta, LONG_CAP), C, spy)[0], ST_DEV, ST_HOLD, 252, True, 114),
        "pead": Sleeve("pead", lambda d, c: stock_book(hedged(pead, beta, PEAD_CAP), C, spy, d, c), lambda g: stock_book(hedged(pead_weights(ev, C, g), beta, PEAD_CAP), C, spy)[0], ST_DEV, ST_HOLD, 252, False, 115),
        "fomc_drift": Sleeve("fomc_drift", lambda d, c: etf_book(fomc_weights(dates, E2, d), E2, c), lambda g: etf_book(random_spells(fo, g), E2)[0], ETF_DEV, ETF_HOLD, 252, True, 116),
        "spy_vrp": Sleeve("spy_vrp", lambda d, c: etf_book(on_weights(vrp, E2, d), E2, c), lambda g: etf_book(random_spells(on_weights(vrp, E2), g), E2)[0], ETF_DEV, ETF_HOLD, 252, True, 117),
        "vix_curve": Sleeve("vix_curve", lambda d, c: etf_book(on_weights(cur, E2, d), E2, c), lambda g: etf_book(random_spells(on_weights(cur, E2), g), E2)[0], ETF_DEV, ETF_HOLD, 252, True, 118),
        "credit_timing": Sleeve("credit_timing", lambda d, c: etf_book(on_weights(cred, E2, d), E2, c), lambda g: etf_book(random_spells(on_weights(cred, E2), g), E2)[0], ETF_DEV, ETF_HOLD, 252, True, 119),
        "risk_on_btc": Sleeve("risk_on_btc", lambda d, c: _net(crypto_weights(cred, PB, d), PB, QB, FB, c), lambda g: _net(random_spells(crypto_weights(cred, PB), g), PB, QB, FB)[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, True, 120),
        "carry_spread": Sleeve("carry_spread", lambda d, c: sized(hl_weights(plain_sig, D, d).mul(scale.shift(d).fillna(1.0), axis=0), c), noise, HL_DEV, HL_HOLD, 365, False, 121),
        "hl_har7": Sleeve("hl_har7", lambda d, c: hl_book(har, D, d, c), noise, HL_DEV, HL_HOLD, 365, False, 122),
        "carry_tight": Sleeve("carry_tight", lambda d, c: hl_book(tight, D, d, c), noise, HL_DEV, HL_HOLD, 365, False, 123),
        "carry_wide": Sleeve("carry_wide", wide, noise, HL_DEV, HL_HOLD, 365, False, 124),
        "venue_blend": Sleeve("venue_blend", lambda d, c: hl_book(blend, D, d, c), noise, HL_DEV, HL_HOLD, 365, False, 125),
    }
    plain = hl_book(plain_sig, D)[0]
    return out, {k: plain for k in ("carry_spread", "hl_har7", "carry_tight", "carry_wide", "venue_blend")}


def run(open_holdout: Optional[str] = None, only=()) -> None:
    all_, bars = sleeves()
    for name, s in all_.items():
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue
        ok = s.judge()
        if name in bars:
            a, b = s.dev
            mine, plain = sharpe(s.book(0, 1.0)[0][a:b], 365), sharpe(bars[name][a:b], 365)
            ok = ok and mine > plain
            print(f"{'':26s} must beat plain seven-weekday carry on the same dates: {mine:.2f} against {plain:.2f}. {'Beats it' if mine > plain else 'FAILS on this, so its holdout stays locked'}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            s.open_holdout()
            if name in bars:
                a, b = s.hold
                print(f"{'':26s} plain seven-weekday carry on the same dates: {sharpe(bars[name][a:b], 365):.2f}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    run(v.open_holdout, v.only)
