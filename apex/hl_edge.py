"""Trial clusters 37-40: edges only Hyperliquid has. Rules are in docs/HL_EDGE.md, committed before any result was seen.

python -m apex.hl_edge carry      cluster 37, floor carry
python -m apex.hl_edge native     cluster 38, development period only
python -m apex.hl_edge native --open-holdout SIGNAL    opens the locked period, once, for a signal that passed development
python -m apex.hl_edge vaults     cluster 40
python -m apex.hl_edge wallets    cluster 39
"""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .trials import REGISTRY_TRIALS
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .factors import BOOK_VAR_SR, RISK_UNIT
from .hl_data import CARRY, ROOT
from .portfolio import PORTFOLIO_GATES, block_bootstrap_mdd, risk_parity, vol_target

FIRM_TRIALS = REGISTRY_TRIALS            # apex/trials.py (HL_EDGE 95): 256, through cluster 264 (sections 90 and 93). Was 252: through cluster 260 (258 twin_tape, 259 twin_maker, 260 twin_tight: apex/twin_tape.py, docs/HL_EDGE.md section 75; before them, through cluster 257: 254 xa_pairs, 255 xa_pairs_gated, 256 twin_gated, 257 lever_gated: apex/statarb.py, docs/HL_EDGE.md sections 72 and 74; before them, through cluster 249: 211 to 237: the owner's TradingView gold rules, Throne's LSTMs and their rebuilds; 238b bayes_fresh2, 240 meta_alloc, 241 hour_season, 242 oi_div, 243 lead_lag, 244 cascade_fade, 245 pairs_arb, 246 listing_long, 247 alt_btc_trend, 248 idio_trend, 249 vol_band; docs/ESTATE_LEDGER.md). Clusters 56, 60 and 239 (a re-run of 46, stopped) have not run, so they are not counted
PERP_TAKER_BP = 4.5
SPOT_TAKER_BP = 7.0
SPOT_SLIP_BP = 2.0
SLIP_LARGE_BP = 2.0
SLIP_SMALL_BP = 6.0
DELIST_PENALTY_BP = max(SLIP_LARGE_BP, SLIP_SMALL_BP)   # HL_EDGE 95: the slippage model's max, charged on top when a held coin's data stops


def delist_mask(P: pd.DataFrame, delist_exit: bool) -> pd.DataFrame:
    """Where a weight may be held into the next day. Research (delist_exit False, the backtests as they were): not into a day with no price, read
    with hindsight, so a delisted coin is closed at its last close at normal cost the day before its data stops. Forward (delist_exit True,
    HL_EDGE 95): only what is known that day, a price; a held coin whose data stops is closed on the first day without it (delist_penalty)."""
    if delist_exit:
        return P.notna()
    t = P.shift(-1).notna()
    if len(t):
        t.iloc[-1] = P.iloc[-1].notna()                # the newest day has no next price for anyone yet, so use its own
    return t


DELIST_CONFIRM_ROWS = 2        # a coin's data has stopped once it has no price on this many trailing rows (or the venue no longer lists it)


def _stopped(P: pd.DataFrame, listed=None, min_rows: int = DELIST_CONFIRM_ROWS) -> Tuple[pd.DataFrame, pd.Series]:
    """(no price on this day or any later one, per cell; whether that stop is confirmed, per coin). Confirmed: no price on the last min_rows
    rows, or not in `listed` (the venue's current list) when one is given."""
    have = P.notna()
    stop = ~have[::-1].cummax()[::-1]
    trail = (~have)[::-1].cumprod()[::-1].sum() if len(P) else pd.Series(0, index=P.columns)
    confirmed = trail >= min_rows
    if listed is not None:
        confirmed |= ~P.columns.isin(list(listed))
    return stop, confirmed


def delist_gone(held: pd.DataFrame, P: pd.DataFrame, listed=None, min_rows: int = DELIST_CONFIRM_ROWS) -> pd.DataFrame:
    """Held into a day on which the coin has no price and none later, and the stop is confirmed (no price on min_rows trailing rows, or no
    longer listed): its data has stopped. The position is booked closed at the last price."""
    stop, confirmed = _stopped(P.reindex_like(held), listed, min_rows)
    return held.ne(0) & stop & confirmed.reindex(held.columns, fill_value=False)


def delist_pending(held: pd.DataFrame, P: pd.DataFrame, listed=None, min_rows: int = DELIST_CONFIRM_ROWS) -> pd.DataFrame:
    """Held into a trailing day with no price that is not yet a confirmed stop (one missing newest row of a listed coin, as a fetch that failed
    for one coin looks): the day is held back, as before HL_EDGE 95, rather than booked as an exit."""
    stop, confirmed = _stopped(P.reindex_like(held), listed, min_rows)
    return held.ne(0) & stop & ~confirmed.reindex(held.columns, fill_value=False)


def delist_penalty(held: pd.DataFrame, P: pd.DataFrame, bp: float = DELIST_PENALTY_BP, listed=None) -> pd.Series:
    """Per day, the extra cost of closing positions whose data stopped that day: bp on the notional held (HL_EDGE 95)."""
    gone = delist_gone(held, P, listed)
    return (held.abs().where(gone, 0.0) * bp * 1e-4).sum(axis=1)
FLOOR_HOURLY = 0.0000125
HOLDOUT_START = "2025-07-01"
BULK_END = "2026-04-03"
TARGET_VOL = 0.10
MIN_NAMES = 15                           # fewer coins than this cannot form two meaningful thirds
HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
T0 = pd.Timestamp("2026-04-15")


def trial_sharpe_spread(log_text: str) -> Tuple[float, float, int]:
    """The spread of annual Sharpe across this search's recorded results: (plain sd, sd from the interquartile range, how many). The first figure in each
    results-table row that names a book. Rows are not all independent trials and some are combined books, so it is an estimate, not a count."""
    first: Dict[str, float] = {}
    for line in log_text.splitlines():
        m = re.match(r"\|\s*`([a-z][a-z0-9_]+)`\s*\|\s*(?:Sharpe\s*)?\**(-?\d+\.\d+)", line)
        if m and m.group(1) not in first:
            first[m.group(1)] = float(m.group(2))
    v = np.array(list(first.values()))
    if len(v) < 4:
        return float("nan"), float("nan"), len(v)
    q1, q3 = np.percentile(v, [25, 75])
    return float(v.std(ddof=1)), float((q3 - q1) / 1.349), len(v)


# BOOK_VAR_SR came from the early six-cluster ETF book, an annual Sharpe spread of 0.45. This search's own results spread about twice to three times as
# wide: 0.91 from the interquartile range of 113 recorded results on 2026-11-08, 1.38 plain (docs/HL_EDGE.md section 38). The robust figure is used from
# then on. Every DSR recorded before then used the old one and reads high.
FIRM_SR_SD = 0.91
FIRM_VAR_SR = FIRM_SR_SD ** 2 / 365


def report(r: pd.Series, trades: int, periods: int = 365, var_sr: float = FIRM_VAR_SR, trials: int = FIRM_TRIALS) -> dict:
    """The same gates as every earlier book. Profit factor here is on period returns, as these books have no per-trade R."""
    r = r.dropna()
    eq = (1 + r).cumprod()
    years = max((r.index[-1] - r.index[0]).days / 365.25, 1e-9)
    loss = -r[r < 0].sum()
    block = 20 if periods > 100 else 3
    out = {"periods": len(r), "cagr": float(eq.iloc[-1] ** (1 / years) - 1), "vol": float(r.std() * math.sqrt(periods)), "sharpe": sharpe(r, periods),
           "max_dd": float((1 - eq / eq.cummax()).max()), "pf": float(r[r > 0].sum() / loss) if loss > 0 else float("inf"),
           "psr": probabilistic_sharpe(r), "dsr": deflated_sharpe(r, trials, var_sr), "trades": int(trades),
           "mc95_dd": block_bootstrap_mdd(r, block=block).get("mdd_p95", 1.0), "worst_period": float(r.min())}
    out["pass"] = bool(out["pf"] > PORTFOLIO_GATES["profit_factor"] and out["psr"] > PORTFOLIO_GATES["psr"] and out["dsr"] > PORTFOLIO_GATES["dsr"]
                       and out["mc95_dd"] < PORTFOLIO_GATES["mc_mdd_p95"] and out["trades"] >= PORTFOLIO_GATES["min_trades"])
    return out


def _show(label: str, rep: dict) -> None:
    print(f"{label:26s} SR {rep['sharpe']:5.2f} CAGR {rep['cagr']:6.1%} vol {rep['vol']:5.1%} DD {rep['max_dd']:5.1%} MC95 {rep['mc95_dd']:5.1%} "
          f"PF {rep['pf']:4.2f} PSR {rep['psr']:.2f} DSR {rep['dsr']:.2f} trades {rep['trades']} {'PASS' if rep['pass'] else 'fail'}", flush=True)


# ------------------------------------------------------------------------------------------------ cluster 37
def load_carry(min_spot_usd: float = 0.0) -> Dict[str, pd.DataFrame]:
    """min_spot_usd: start at the first day with this much spot volume. Before real trading a pair's "close" can be a placeholder ask (UBTC $6,969,696)."""
    out = {}
    for perp, tok in CARRY.items():
        sp = pd.read_parquet(ROOT / "carry" / f"{tok}_spot.parquet")
        s = sp["c"]
        if min_spot_usd > 0:
            s = s[s.index >= (sp["v"] * sp["c"] >= min_spot_usd).idxmax()]
        p = pd.read_parquet(ROOT / "carry" / f"{perp}_perp.parquet")["c"]
        f = pd.read_parquet(ROOT / "carry" / f"{perp}_funding.parquet")["rate"]
        out[perp] = pd.DataFrame({"spot": s, "perp": p}).dropna()
        out[perp].attrs["funding"] = f
    return out


def carry_positions(hourly: pd.Series, days: pd.DatetimeIndex, enter: float = 0.055, leave: float = 0.0) -> pd.Series:
    """In or out at each UTC close, using funding through the hour before that close."""
    ann = hourly.rolling(24 * 7, min_periods=24 * 7).mean() * 24 * 365
    state, out = 0.0, []
    for d in days:
        cut = d + pd.Timedelta(hours=23)             # the bar labelled d closes at d + 24h; the last settled hour before it
        v = ann[:cut]
        x = float(v.iloc[-1]) if len(v) and not np.isnan(v.iloc[-1]) else np.nan
        if not np.isnan(x):
            state = 1.0 if (state == 0.0 and x >= enter) else (0.0 if (state == 1.0 and x < leave) else state)
        out.append(state)
    return pd.Series(out, index=days)


def carry_book(data: Dict[str, pd.DataFrame], cost_mult: float = 1.0, capital: float = 1.5) -> Tuple[pd.Series, int, Dict[str, dict]]:
    idx = sorted(set().union(*[d.index for d in data.values()]))
    idx = pd.DatetimeIndex(idx)
    leg = (PERP_TAKER_BP + SLIP_LARGE_BP + SPOT_TAKER_BP + SPOT_SLIP_BP) * 1e-4 * cost_mult
    book = pd.Series(0.0, index=idx)
    trades, per = 0, {}
    for c, d in data.items():
        f = d.attrs["funding"]
        daily_f = f.groupby(f.index.floor("D")).sum().reindex(d.index).fillna(0.0)
        pos = carry_positions(f, d.index)
        held = pos.shift(1).fillna(0.0)
        hedged = d["spot"].pct_change(fill_method=None).fillna(0.0) - d["perp"].pct_change(fill_method=None).fillna(0.0)
        cost = pos.diff().abs().fillna(pos) * leg
        r = held * (hedged + daily_f) - cost
        book = book.add(r.reindex(idx).fillna(0.0) / len(data) / capital, fill_value=0.0)
        n = int(pos.diff().abs().fillna(pos).sum())
        trades += n
        per[c] = {"start": str(d.index[0].date()), "days_in": float(held.mean()), "funding_ann": float((held * daily_f).sum() / max(held.sum(), 1) * 365),
                  "basis_ann": float((held * hedged).sum() / max(held.sum(), 1) * 365), "worst_day": float((held * hedged).min()), "changes": n}
    active = (book != 0).idxmax()
    return book[active:], trades, per


def run_carry(min_spot_usd: float = 0.0) -> None:
    data = load_carry(min_spot_usd)
    print("Funding at the floor since each perp's first record (hours at exactly 0.00125 %):")
    for c, d in data.items():
        f = d.attrs["funding"]
        by = f.groupby(f.index.year).agg(["mean", lambda x: (np.isclose(x, FLOOR_HOURLY)).mean()])
        print(" ", c, "; ".join(f"{y}: {m * 24 * 365:6.1%}/yr, floor {a:4.0%}" for y, (m, a) in by.iterrows()))
    r, n, per = carry_book(data)
    _show("floor carry", report(r, n))
    stress, n2, _ = carry_book(data, 2.0)
    _show("floor carry, double cost", report(stress, n2))
    for c, x in per.items():
        print(f"  {c:5s} from {x['start']} in {x['days_in']:4.0%} funding {x['funding_ann']:6.1%}/yr of notional, basis {x['basis_ann']:6.1%}/yr, worst day {x['worst_day']:6.2%}, changes {x['changes']}")
    print("  by year:", {str(y): round(float(v), 4) for y, v in r.groupby(r.index.year).sum().items()})


# ------------------------------------------------------------------------------------------------ cluster 38
def _pivot(name: str, value: str) -> pd.DataFrame:
    d = pd.read_parquet(ROOT / "stats" / f"{name}.parquet")
    d["time"] = pd.to_datetime(d["time"])
    return d.pivot_table(index="time", columns="coin", values=value, aggfunc="last").sort_index()


def load_native() -> Dict[str, pd.DataFrame]:
    V = _pivot("daily_usd_volume_by_coin", "daily_usd_volume")
    F = _pivot("funding_rate", "sum_funding") / 365     # the file holds an annualised rate (BTC's median is the 10.95 % floor); this is per day
    H = _pivot("hlp_positions", "daily_ntl")
    closes = {}
    for p in (ROOT / "d1").glob("*.parquet"):
        if p.stem in V.columns and "@" not in p.stem and "/" not in p.stem:      # perps only: the stats also list spot pairs
            closes[p.stem] = pd.read_parquet(p)["c"]
    P = pd.concat(closes, axis=1).sort_index()
    idx = V.index
    cols = sorted(set(P.columns) & set(V.columns))
    P, V, F, H = P.reindex(index=idx, columns=cols), V.reindex(index=idx, columns=cols), F.reindex(index=idx, columns=cols), H.reindex(index=idx, columns=cols)
    # a candle before the coin traded here is not a tradable price
    traded = (V.fillna(0) > 0).cummax()
    P = P.where(traded)
    return {"P": P, "V": V, "F": F, "H": H}


def universe(V: pd.DataFrame, top: int = 50, floor: float = 1e6) -> Tuple[pd.DataFrame, pd.DataFrame]:
    adv = V.fillna(0.0).rolling(30, min_periods=10).mean()
    rk = adv.rank(axis=1, ascending=False)
    return (rk <= top) & (adv >= floor), rk <= 10


def _mondays(idx: pd.DatetimeIndex) -> pd.Series:
    return pd.Series(idx.dayofweek == 0, index=idx)


def binance_funding(coins: List[str], idx: pd.DatetimeIndex, cache: str = "data/universe") -> pd.DataFrame:
    """Daily funding from the survivorship-free Binance set (delisted coins included). Hyperliquid's kPEPE is Binance's 1000PEPE."""
    out = {}
    for c in coins:
        name = f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"
        p = Path(cache) / f"{name}.parquet"
        if p.exists():
            out[c] = pd.read_parquet(p)["funding"]
    return pd.concat(out, axis=1).reindex(idx) if out else pd.DataFrame(index=idx)


def signals(d: Dict[str, pd.DataFrame]) -> Dict[str, Tuple[pd.DataFrame, str]]:
    P, V, F, H = d["P"], d["V"], d["F"], d["H"]
    adv = V.rolling(30, min_periods=10).mean()
    hlp = H.rolling(3, min_periods=2).mean() / adv
    attention = V.rolling(7, min_periods=5).mean() / adv
    f7 = F.rolling(7, min_periods=5).sum()
    b = binance_funding(list(P.columns), P.index)
    b7 = b.rolling(7, min_periods=5).sum().reindex(columns=P.columns)
    return {"hlp_follow": (hlp, "daily"), "hlp_fade": (-hlp, "daily"), "attention_fade": (-attention, "weekly"),
            "venue_spread": (-(f7 - b7), "weekly"), "native_carry": (-f7, "weekly")}


def balanced(s: pd.DataFrame, min_names: int = MIN_NAMES) -> pd.DataFrame:
    """Top third long, bottom third short, the same number on each side, flat if too few coins to form thirds.
    Percentile cut-offs give 17 longs and 16 shorts at 50 coins and one long and no short at 2, which is a hidden net long."""
    n = s.notna().sum(axis=1)
    k = (n // 3).where(n >= min_names, 0)
    up, down = s.rank(axis=1, ascending=False, method="first"), s.rank(axis=1, ascending=True, method="first")
    return (up.le(k, axis=0).astype(float) - down.le(k, axis=0).astype(float)).where(s.notna(), 0.0)


def placebo(d: Dict[str, pd.DataFrame], freq: str = "weekly", top: int = 50, n: int = 30, seed: int = 37, end=None) -> Tuple[float, float, float]:
    """Sharpe of random signals through the same book: mean, sd, and the best. The mean must sit at or below zero."""
    rng, out = np.random.default_rng(seed), []
    for _ in range(n):
        s = pd.DataFrame(rng.standard_normal(d["P"].shape), index=d["P"].index, columns=d["P"].columns)
        out.append(sharpe(_book(s, freq, d, end=end, top=top)[0], 365))
    return float(np.mean(out)), float(np.std(out)), float(np.max(out))


def xs_book(sig: pd.DataFrame, freq: str, d: Dict[str, pd.DataFrame], delay: int = 0, cost_mult: float = 1.0, top: int = 50,
            delist_exit: bool = False) -> Tuple[pd.Series, int]:
    P, V, F = d["P"], d["V"], d["F"]
    elig, large = universe(V, top)
    R = P.pct_change(fill_method=None)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = balanced(sig.where(elig)) / dvol
    w = w.replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    if freq == "weekly":
        keep = _mondays(w.index)
        w = w.where(keep, np.nan).ffill()
    w = w.fillna(0.0).shift(delay).fillna(0.0)
    tradable = P.shift(-1).notna() if not delist_exit else delist_mask(P, True)   # research: delisting closes at the last close (hindsight)
    w = w.where(tradable, 0.0)
    held = w.shift(1).fillna(0.0)
    change = w.diff().abs().fillna(0.0)
    bp = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns) + PERP_TAKER_BP
    cost = (change * bp * 1e-4 * cost_mult).sum(axis=1)
    if delist_exit:                                     # HL_EDGE 95: the exit on the day the data stops, plus the slippage model's max
        cost = cost + delist_penalty(held, P) * cost_mult
    net = (held * R.fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - cost
    start = (held.abs().sum(axis=1) > 0).idxmax()
    trades = int((change > 0).sum().sum())
    return net[start:], trades


def _book(sig, freq, d, delay=0, cost_mult=1.0, start=None, end=None, top=50) -> Tuple[pd.Series, int]:
    raw, n = xs_book(sig, freq, d, delay, cost_mult, top)
    r = vol_target(raw, TARGET_VOL, 365)
    return r[start:end], n


def followups(d: Dict[str, pd.DataFrame]) -> Dict[str, Tuple[pd.DataFrame, str, int]]:
    """Cluster 41: registered after seeing cluster 38."""
    P, V, F, H = d["P"], d["V"], d["F"], d["H"]
    adv = V.rolling(30, min_periods=10).mean()
    b7 = binance_funding(list(P.columns), P.index).rolling(7, min_periods=5).sum().reindex(columns=P.columns)
    return {"venue_spread_liquid": (-(F.rolling(7, min_periods=5).sum() - b7), "weekly", 20),
            "hlp_slow": (H.rolling(7, min_periods=5).mean() / adv, "weekly", 50)}


def run_followups(open_holdout: bool = False) -> None:
    d = load_native()
    dev_end = pd.Timestamp(HOLDOUT_START) - pd.Timedelta(days=1)
    for name, (s, freq, top) in followups(d).items():
        r, n = _book(s, freq, d, end=dev_end, top=top)
        _show(name + " dev", report(r, n))
        late, _ = _book(s, freq, d, delay=1, end=dev_end, top=top)
        dbl, _ = _book(s, freq, d, cost_mult=2.0, end=dev_end, top=top)
        print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}   by year "
              + ", ".join(f"{y}: {sharpe(g, 365):.2f}" for y, g in r.groupby(r.index.year)), flush=True)
        if open_holdout:
            h, nh = _book(s, freq, d, start=HOLDOUT_START, end=BULK_END, top=top)
            _show(name + " HOLDOUT", report(h, nh))
            late, _ = _book(s, freq, d, delay=1, start=HOLDOUT_START, end=BULK_END, top=top)
            dbl, _ = _book(s, freq, d, cost_mult=2.0, start=HOLDOUT_START, end=BULK_END, top=top)
            print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}", flush=True)


def trend_book(d: Dict[str, pd.DataFrame], delay: int = 0, cost_mult: float = 1.0) -> pd.Series:
    """The crypto book's trend sleeve on this venue's prices and funding."""
    P, V, F = d["P"], d["V"], d["F"]
    elig, large = universe(V)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    z = sum(((np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    w = (np.sign(z) / dvol).where(elig & z.notna(), 0.0).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    w = w.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    bp = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns) + PERP_TAKER_BP
    net = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - (change * bp * 1e-4 * cost_mult).sum(axis=1)
    return net[(held.abs().sum(axis=1) > 0).idxmax():]


def run_crypto_here(open_holdout: bool = False) -> None:
    """Cluster 42."""
    d = load_native()
    P, F = d["P"], d["F"]
    b7 = binance_funding(list(P.columns), P.index).rolling(7, min_periods=5).sum().reindex(columns=P.columns)
    mom = np.log(P.shift(1)) - np.log(P.shift(28))
    signals_ = {"native_carry": -F.rolling(7, min_periods=5).sum(), "binance_carry": -b7, "native_mom": mom}
    dev_end = pd.Timestamp(HOLDOUT_START) - pd.Timedelta(days=1)

    def parts(delay=0, mult=1.0):
        out = {k: xs_book(v, "weekly", d, delay, mult)[0] for k, v in signals_.items()}
        out["native_trend"] = trend_book(d, delay, mult)
        return out

    def combo(p, names):
        R = pd.concat({k: p[k] for k in names}, axis=1).sort_index()
        return vol_target((risk_parity(R) * R.fillna(0.0)).sum(axis=1), TARGET_VOL, 365)

    base, late, dbl = parts(), parts(1), parts(0, 2.0)
    books = {"book_native": ["native_carry", "native_mom", "native_trend"], "book_hybrid": ["binance_carry", "native_mom", "native_trend"]}
    for k, r in base.items():
        x = vol_target(r, TARGET_VOL, 365)[:dev_end]
        _show(k, report(x, 1000))
        print(f"{'':26s} one day late SR {sharpe(vol_target(late[k], TARGET_VOL, 365)[:dev_end], 365):5.2f}   double cost SR {sharpe(vol_target(dbl[k], TARGET_VOL, 365)[:dev_end], 365):5.2f}", flush=True)
    for k, names in books.items():
        x = combo(base, names)
        _show(k + " dev", report(x[:dev_end], 1000))
        print(f"{'':26s} one day late SR {sharpe(combo(late, names)[:dev_end], 365):5.2f}   double cost SR {sharpe(combo(dbl, names)[:dev_end], 365):5.2f}   by year "
              + ", ".join(f"{y}: {sharpe(g, 365):.2f}" for y, g in x[:dev_end].groupby(x[:dev_end].index.year)), flush=True)
        if open_holdout == k:
            h = x[HOLDOUT_START:BULK_END]
            _show(k + " HOLDOUT", report(h, 1000))
            print(f"{'':26s} one day late SR {sharpe(combo(late, names)[HOLDOUT_START:BULK_END], 365):5.2f}   double cost SR {sharpe(combo(dbl, names)[HOLDOUT_START:BULK_END], 365):5.2f}", flush=True)


def run_native(open_holdout: Optional[str] = None) -> None:
    d = load_native()
    sig = signals(d)
    dev_end = pd.Timestamp(HOLDOUT_START) - pd.Timedelta(days=1)
    print("Development to", dev_end.date(), "at", f"{TARGET_VOL:.0%} vol, costs included")
    print("  random signals: mean, sd, best Sharpe, daily", [round(x, 2) for x in placebo(d, "daily", end=dev_end)], "weekly", [round(x, 2) for x in placebo(d, "weekly", end=dev_end)])
    for name, (s, freq) in sig.items():
        r, n = _book(s, freq, d, end=dev_end)
        _show(name, report(r, n))
        late, _ = _book(s, freq, d, delay=1, end=dev_end)
        dbl, _ = _book(s, freq, d, cost_mult=2.0, end=dev_end)
        print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}   by year "
              + ", ".join(f"{y}: {sharpe(g, 365):.2f}" for y, g in r.groupby(r.index.year)), flush=True)
    if open_holdout:
        s, freq = sig[open_holdout]
        r, n = _book(s, freq, d, start=HOLDOUT_START, end=BULK_END)
        print("HOLDOUT, first and only look:", open_holdout, HOLDOUT_START, "to", BULK_END)
        _show(open_holdout, report(r, n))
        late, _ = _book(s, freq, d, delay=1, start=HOLDOUT_START, end=BULK_END)
        dbl, _ = _book(s, freq, d, cost_mult=2.0, start=HOLDOUT_START, end=BULK_END)
        print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}")


# ------------------------------------------------------------------------------------------------ cluster 40
def _lines(path: Path):
    for line in open(path, encoding="utf-8"):
        try:
            yield json.loads(line)
        except ValueError:
            continue


def twr(av: list, pnl: list) -> pd.Series:
    """Time-weighted index: PnL change over the prior account value, so deposits do not read as returns."""
    a = pd.Series({pd.Timestamp(t, unit="ms"): float(x) for t, x in av})
    p = pd.Series({pd.Timestamp(t, unit="ms"): float(x) for t, x in pnl})
    j = pd.concat({"a": a, "p": p}, axis=1).dropna().sort_index()
    base = j["a"].shift(1)
    r = (j["p"].diff() / base.where(base > 0)).clip(-1.0, 5.0).fillna(0.0)
    return (1 + r).cumprod()


def vault_table(path: Path = ROOT / "vaults.jsonl") -> Dict[str, dict]:
    out = {}
    for v in _lines(path):
        if len(v["av"]) < 3:
            continue
        a = pd.Series({pd.Timestamp(t, unit="ms"): float(x) for t, x in v["av"]}).sort_index()
        out[v["address"]] = {"name": v["name"], "created": pd.Timestamp(v["created"], unit="ms"), "av": a, "idx": twr(v["av"], v["pnl"])}
    return out


def _at(s: pd.Series, t: pd.Timestamp) -> Optional[float]:
    v = s[:t]
    return float(v.iloc[-1]) if len(v) else None


def vault_rebalance(table: Dict[str, dict], m: pd.Timestamp, n: pd.Timestamp, top: int = 5, share: float = 0.10) -> Tuple[Optional[float], Optional[float], int]:
    rows = []
    for a, v in table.items():
        if a == HLP or v["created"] > m - pd.Timedelta(days=180):
            continue
        last = v["av"][:m]
        if not len(last) or m - last.index[-1] > pd.Timedelta(days=45) or last.iloc[-1] < 1e5:
            continue
        hist = v["idx"][m - pd.Timedelta(days=180):m]
        if len(hist) < 3:
            continue
        pr = hist.pct_change().dropna()
        if pr.std() == 0 or np.isnan(pr.std()):
            continue
        score = (hist.iloc[-1] / hist.iloc[0] - 1) / pr.std()
        a0, a1 = _at(v["idx"], m), _at(v["idx"], n)
        if not a0:                                  # already wiped before selection, which is known at m
            continue
        g = a1 / a0 - 1
        rows.append((score, g * (1 - share) if g > 0 else g))
    if not rows:
        return None, None, 0
    rows.sort(reverse=True)
    return float(np.mean([g for _, g in rows[:top]])), float(np.mean([g for _, g in rows])), len(rows)


def run_vaults() -> None:
    table = vault_table()
    print("vault histories", len(table))
    months = pd.date_range("2024-01-01", pd.Timestamp.now().floor("D"), freq="MS")
    rows = []
    for m, n in zip(months[:-1], months[1:]):
        t, e, k = vault_rebalance(table, m, n)
        h = table[HLP]["idx"]
        rows.append({"m": n, "top5": t, "all": e, "n": k, "hlp": _at(h, n) / _at(h, m) - 1})
    r = pd.DataFrame(rows).set_index("m")
    print("eligible vaults per month, median", r["n"].median(), "min", r["n"].min())
    var_m = BOOK_VAR_SR * 21
    for c in ("top5", "all", "hlp"):
        x = r[c].dropna()
        _show(c, report(x, 5 * len(x) if c == "top5" else len(x), periods=12, var_sr=var_m))
    x = r[["top5", "all", "hlp"]].dropna()
    print("  correlation of top5 and HLP", round(float(x["top5"].corr(x["hlp"])), 2), "beat all-vaults in", f"{(x['top5'] > x['all']).mean():.0%}", "of months")
    print("  by year top5:", {str(y): round(float((1 + g).prod() - 1), 3) for y, g in x["top5"].groupby(x.index.year)})
    print("  by year HLP :", {str(y): round(float((1 + g).prod() - 1), 3) for y, g in x["hlp"].groupby(x.index.year)})
    print("  note: about 100 points per history, so volatility and Sharpe are flattered.")


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["carry", "native", "followups", "crypto", "vaults", "wallets"])
    a.add_argument("--open-holdout", default=None)
    x = a.parse_args()
    if x.what == "carry":
        run_carry(100_000.0)
    elif x.what == "native":
        run_native(x.open_holdout)
    elif x.what == "followups":
        run_followups(x.open_holdout == "both")
    elif x.what == "crypto":
        run_crypto_here(x.open_holdout)
    elif x.what == "vaults":
        run_vaults()
    else:
        from .hl_wallets import run
        run()
