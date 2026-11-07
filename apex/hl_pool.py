"""Trial clusters 85 to 88, 96 and 97: one book from many weak signals, traded slowly, and weekly books without the luck of one weekday. Rules are in docs/HL_EDGE.md section 13, committed before any of this ran.

python -m apex.hl_pool run                     development only
python -m apex.hl_pool run --open-holdout NAME opens the locked period, once, for a book that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_quant as q
from .backtest.metrics import sharpe
from .broad import RISK_UNIT, _vol, eligible, load_universe
from .hl_edge import TARGET_VOL, _show, balanced, report
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, TOP, _net, _sized, anomaly_signals, by_year
from .hl_more import passes_neutral, survives
from .portfolio import vol_target

LAMBDA = 0.25                   # the share of the way to the target traded each day. Half the distance in about 2.4 days
ETA = 1.0                       # how hard the online mix leans on recent Sharpe
ONLINE_DAYS, ONLINE_MIN = 180, 90
HAR_MIN_DAYS, HAR_HORIZON, HAR_TOP = 365, 7, 100
CONTROL_RUNS = 20
CACHE = Path("data/hl/quant")
OPENED = Path("reports/hl_pool_holdouts_opened.txt")


def rank_signal(s: pd.DataFrame, mask: pd.DataFrame) -> pd.DataFrame:
    """From -0.5 to 0.5 across the markets that may be traded that day. No view is zero, and a market outside the mask has no entry."""
    return (s.where(mask).rank(axis=1, pct=True) - 0.5).where(mask).fillna(0.0)


def pool_targets(score: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame) -> pd.DataFrame:
    """Positions follow the score, not just its top and bottom third, at inverse volatility. Each side carries one unit of beta, and the book is 1 % daily risk."""
    mask = eligible(P, Q, TOP)[0]
    dvol = _vol(P)
    beta = q.market_beta(P, mask).shift(1).clip(lower=0.1)
    w = (score.where(mask) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    up, down = w.clip(lower=0.0), w.clip(upper=0.0)
    bu, bd = (up * beta).sum(axis=1), (-down * beta).sum(axis=1)
    ok = (bu > 0) & (bd > 0)
    w = up.div(bu.where(ok), axis=0).add(down.div(bd.where(ok), axis=0), fill_value=0.0).fillna(0.0)
    return w.div((w.abs() * dvol).sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0) * 0.01


def trade_slowly(target: pd.DataFrame, P: pd.DataFrame, lam: float = LAMBDA, delay: int = 0) -> pd.DataFrame:
    """Each close moves lam of the way to the target. A market with no price next day is closed in full, whatever lam is."""
    t, can = target.to_numpy(), P.shift(-1).notna().to_numpy()
    w = np.zeros(t.shape)
    now = np.zeros(t.shape[1])
    for i in range(t.shape[0]):
        now = (1 - lam) * now + lam * t[i]
        now[~can[i]] = 0.0
        w[i] = now
    out = pd.DataFrame(w, index=target.index, columns=target.columns).shift(delay).fillna(0.0)
    return out.where(P.shift(-1).notna(), 0.0)


def _cached(name: str, make: Callable[[], pd.DataFrame], root: Path = CACHE) -> pd.DataFrame:
    p = Path(root) / f"{name}.parquet"
    if p.exists():
        return pd.read_parquet(p)
    d = make()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    d.to_parquet(tmp)
    tmp.replace(p)
    return d


def library(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, root: Path = CACHE) -> Dict[str, pd.DataFrame]:
    """Each is higher for long, from data through its own day. Fixed before any pool was run."""
    mask = eligible(P, Q, TOP)[0]
    a = anomaly_signals(P)
    out = {"carry": -F.rolling(7, min_periods=5).sum(), "low_vol": a["low_vol"], "lottery": a["lottery"], "resid_mom": a["resid_mom"], "reversal": -(np.log(P) - np.log(P.shift(7)))}
    out["statarb"] = -_cached("s_scores", lambda: q.s_scores(P, mask), root)
    out["ml_net"] = _cached("ml_net_sig", lambda: q.walk_forward(P, Q, F, net=True), root)
    return {k: v.reindex(index=P.index, columns=P.columns) for k, v in out.items()}


def equal_score(ranks: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """The plain mean over the library, so a signal with no view that day counts as no view rather than dropping out."""
    return sum(ranks.values()) / len(ranks)


def online_weights(records: pd.DataFrame, eta: float = ETA, days: int = ONLINE_DAYS, min_days: int = ONLINE_MIN) -> pd.DataFrame:
    """Set on each month's first day from the trailing Sharpe through the day before. A signal with too short a record, or none yet, gets no weight."""
    live = records.where(records != 0)
    mean, sd = live.rolling(days, min_periods=min_days).mean(), live.rolling(days, min_periods=min_days).std()
    sr = (mean / sd.where(sd > 0) * np.sqrt(365)).clip(-3.0, 3.0).shift(1)
    w = np.exp(eta * sr)
    w = w.div(w.sum(axis=1).replace(0.0, np.nan), axis=0)
    first = pd.Series(records.index.to_period("M"), index=records.index).pipe(lambda m: m != m.shift(1))
    return w.where(first, np.nan).ffill().fillna(0.0)


def online_score(ranks: Dict[str, pd.DataFrame], weights: pd.DataFrame) -> pd.DataFrame:
    out = None
    for k, r in ranks.items():
        x = r.mul(weights[k], axis=0)
        out = x if out is None else out + x
    return out


def statarb_slow(s: pd.DataFrame, P: pd.DataFrame, delay: int = 0, rng=None) -> pd.DataFrame:
    """Cluster 76's book as its target, traded slowly."""
    return trade_slowly(q.statarb_weights(q.statarb_sides(s, rng=rng), P), P, delay=delay)


def har_label(F: pd.DataFrame) -> pd.DataFrame:
    """The mean of the next HAR_HORIZON days' funding, starting tomorrow."""
    return F.rolling(HAR_HORIZON, min_periods=HAR_HORIZON).mean().shift(-HAR_HORIZON)


def har_signal(F: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, min_days: int = HAR_MIN_DAYS) -> pd.DataFrame:
    """Minus a forecast of the next 7 days' funding, from the last 1, 7 and 30 days. Pooled least squares, refitted monthly on labels already finished."""
    x = {"f1": F, "f7": F.rolling(7, min_periods=5).mean(), "f30": F.rolling(30, min_periods=20).mean()}
    y = har_label(F)
    mask = eligible(P, Q, HAR_TOP)[0]
    a = np.stack([v.to_numpy() for v in x.values()], axis=2)
    yy, m = y.to_numpy(), mask.to_numpy()
    idx = P.index
    out = np.full(F.shape, np.nan)
    months = [i for i in range(1, len(idx)) if idx[i].to_period("M") != idx[i - 1].to_period("M")]
    for n, i in enumerate(months):
        end = i - HAR_HORIZON - 1                                       # the last row whose label has finished by this refit
        if i < min_days:
            continue
        xs, ys = a[:end + 1][m[:end + 1]], yy[:end + 1][m[:end + 1]]
        keep = ~np.isnan(xs).any(axis=1) & ~np.isnan(ys)
        if keep.sum() < 1000:
            continue
        X = np.c_[np.ones(keep.sum()), xs[keep]]
        coef = np.linalg.lstsq(X, ys[keep], rcond=None)[0]
        stop = months[n + 1] if n + 1 < len(months) else len(idx)
        out[i:stop] = -(coef[0] + (a[i:stop] * coef[1:]).sum(axis=2))
    return pd.DataFrame(out, index=F.index, columns=F.columns)


def stagger_weights(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, delay: int = 0, top: int = TOP) -> pd.DataFrame:
    """Cluster 57's book seven times, each rebalanced on a different weekday, with a seventh of the capital each. The same signal, without the luck of one weekday."""
    elig = eligible(P, Q, top)[0]
    dvol = np.log(P).diff().rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    w = (balanced(sig.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    out = None
    for day in range(7):
        x = w.where(pd.Series(P.index.dayofweek == day, index=P.index), np.nan).ffill().fillna(0.0)
        out = x if out is None else out + x
    out = (out / 7).shift(delay).fillna(0.0)
    return out.where(P.shift(-1).notna(), 0.0)


def _sized_w(w: pd.DataFrame, P, Q, F, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    raw, n = _net(w, P, Q, F, cost_mult)
    return vol_target(raw, TARGET_VOL, 365), n


def _judge(name: str, book: Callable[[int, float], Tuple[pd.Series, int]], control: Callable, extra: Optional[Callable[[pd.Series], Tuple[bool, str]]] = None) -> bool:
    r, n = book(0, 1.0)
    d = r[DEV_START:DEV_END]
    base, late, double, free = sharpe(d, 365), sharpe(book(1, 1.0)[0][DEV_START:DEV_END], 365), sharpe(book(0, 2.0)[0][DEV_START:DEV_END], 365), sharpe(book(0, 0.0)[0][DEV_START:DEV_END], 365)
    rng = np.random.default_rng(85)
    sims = [sharpe(control(rng)[DEV_START:DEV_END], 365) for _ in range(CONTROL_RUNS)]
    ok = passes_neutral(base, late, double, float(np.mean(sims)))
    note = ""
    if extra:
        more, note = extra(d)
        ok = ok and more
    _show(f"{name} dev", report(d, n))
    print(f"{'':26s} before costs SR {free:.2f}, late SR {late:.2f}, double cost SR {double:.2f}, control mean {np.mean(sims):.2f} best {np.max(sims):.2f}, by year {by_year(d)}. {note} {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    return ok


def _hold(name: str, book: Callable) -> bool:
    r, n = book(0, 1.0)
    h = r[HOLD_START:HOLD_END]
    late, double = sharpe(book(1, 1.0)[0][HOLD_START:HOLD_END], 365), sharpe(book(0, 2.0)[0][HOLD_START:HOLD_END], 365)
    ok = survives(sharpe(h, 365), late, double)
    _show(f"{name} HOLDOUT", report(h, n))
    print(f"{'':26s} late SR {late:.2f}, double cost SR {double:.2f}, by year {by_year(h)}, total {(1 + h).prod() - 1:+.2%}. {'SURVIVES' if ok else 'fails its holdout'}", flush=True)
    return ok


def books(P, Q, F) -> Dict[str, Tuple[Callable, Callable, Optional[Callable]]]:
    mask = eligible(P, Q, TOP)[0]
    lib = library(P, Q, F)
    ranks = {k: rank_signal(v, mask) for k, v in lib.items()}
    s = -lib["statarb"]
    t_equal = pool_targets(equal_score(ranks), P, Q)
    alone = pd.concat({k: _net(trade_slowly(pool_targets(v, P, Q), P), P, Q, F)[0] for k, v in ranks.items()}, axis=1).reindex(P.index).fillna(0.0)
    mix = online_weights(alone)
    t_online = pool_targets(online_score(ranks, mix), P, Q)
    har = har_signal(F, P, Q)
    base_carry = -F.rolling(7, min_periods=5).sum().where(har.notna())

    def noise_book(g):
        return _sized_w(trade_slowly(pool_targets(rank_signal(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns), mask), P, Q), P), P, Q, F)[0]

    def beats_carry(d: pd.Series) -> Tuple[bool, str]:
        c = sharpe(_sized(base_carry, P, Q, F)[0][d.index[0]:d.index[-1]], 365)
        return sharpe(d, 365) > c, f"Same book on trailing funding SR {c:.2f}."

    trailing = -F.rolling(7, min_periods=5).sum()

    def noise_week(g):
        return _sized_w(stagger_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), P, Q), P, Q, F)[0]

    def beats_monday(d: pd.Series) -> Tuple[bool, str]:
        c = sharpe(_sized(trailing, P, Q, F)[0][d.index[0]:d.index[-1]], 365)
        return sharpe(d, 365) > c, f"Monday book on trailing funding SR {c:.2f}."

    return {
        "carry_stagger": (lambda d, c: _sized_w(stagger_weights(trailing, P, Q, d), P, Q, F, c), noise_week, beats_monday),
        "har_stagger": (lambda d, c: _sized_w(stagger_weights(har, P, Q, d), P, Q, F, c), noise_week, beats_monday),
        "alpha_pool": (lambda d, c: _sized_w(trade_slowly(t_equal, P, delay=d), P, Q, F, c), noise_book, None),
        "alpha_online": (lambda d, c: _sized_w(trade_slowly(t_online, P, delay=d), P, Q, F, c), noise_book, None),
        "statarb_slow": (lambda d, c: _sized_w(statarb_slow(s, P, d), P, Q, F, c), lambda g: _sized_w(statarb_slow(s, P, rng=g), P, Q, F)[0], None),
        "carry_har": (lambda d, c: _sized(har, P, Q, F, delay=d, cost_mult=c), lambda g: _sized(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), P, Q, F)[0], beats_carry),
    }


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None, only=()) -> Dict[str, bool]:
    P, Q, F = load_universe()
    all_ = books(P, Q, F)
    out = {}
    for name, (book, control, extra) in all_.items():
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue
        out[name] = _judge(name, book, control, extra)
    if open_holdout:
        if not out.get(open_holdout):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        _note_opened(open_holdout)
        _hold(open_holdout, all_[open_holdout][0])
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    x = a.parse_args()
    run(x.open_holdout, x.only)
