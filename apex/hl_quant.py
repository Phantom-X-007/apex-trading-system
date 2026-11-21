"""Clusters 75 to 77: quant methods on the long crypto perp record. Rules are in docs/HL_EDGE.md section 12, committed before any of this ran.

python -m apex.hl_quant ml [--open-holdout]        cluster 75, xs_ml: a walk-forward model of next week's cross section
python -m apex.hl_quant pca [--open-holdout]       cluster 76, pca_statarb: residual reversion after market factors
python -m apex.hl_quant regime                     cluster 77, regime_mix: which sleeve next month
python -m apex.hl_quant net [--open-holdout]       cluster 78, xs_ml_net: the same model, taught what a book keeps, with no market exposure
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import LogisticRegression

from .backtest.metrics import sharpe
from .broad import _vol, eligible, load_universe, run as broad_run, sleeves as broad_sleeves
from .hl_edge import TARGET_VOL, _show, report
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, TOP, _net, _sized, by_year, passes_dev, survives
from .portfolio import vol_target

BTC = "BTCUSDT"
OPENED = Path("reports/hl_quant_holdouts_opened.txt")
HORIZON = 7
EMBARGO_DAYS = HORIZON + 1          # a label ending after the refit date cannot be in its training set
MIN_TRAIN_DAYS = 365
TRAIN_TOP = 100
MODEL = dict(max_depth=3, learning_rate=0.05, max_iter=200, min_samples_leaf=200, l2_regularization=1.0, early_stopping=False, random_state=75)    # fixed before any result. Never tuned
CONTROL_RUNS = 5
PCA_FACTORS, PCA_WINDOW = 5, 60
S_ENTER, S_EXIT, MAX_TAU_DAYS = 1.25, 0.5, 10.0
MIN_SIDE = 3
REGIME_MIN_MONTHS = 24


def features(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, btc: str = BTC) -> Dict[str, pd.DataFrame]:
    """Each uses data through the day it is stamped, and nothing later. Together they cover price, risk, tails, the market, crowding, activity, liquidity and age."""
    lp, r = np.log(P), np.log(P).diff()
    v30, v7 = r.rolling(30, min_periods=20).std(), r.rolling(7, min_periods=5).std()
    q30 = Q.rolling(30, min_periods=20).mean()
    b = r[btc] if btc in r else r.mean(axis=1)
    beta = r.rolling(90, min_periods=60).cov(b).div(b.rolling(90, min_periods=60).var(), axis=0)
    out = {f"ret_{n}": lp - lp.shift(n) for n in (1, 3, 7, 14, 28, 60)}
    mom = lp - lp.shift(28)
    out.update({
        "vol_30": v30, "vol_ratio": v7 / v30, "best_30": r.rolling(30, min_periods=20).max(), "worst_30": r.rolling(30, min_periods=20).min(), "skew_30": r.rolling(30, min_periods=20).skew(),
        "from_high": lp - lp.rolling(60, min_periods=30).max(), "from_low": lp - lp.rolling(60, min_periods=30).min(), "beta": beta,
        "resid_mom": mom.sub(beta.mul(mom[btc] if btc in mom else mom.mean(axis=1), axis=0)),
        "fund_1": F, "fund_7": F.rolling(7, min_periods=5).mean(), "fund_28": F.rolling(28, min_periods=20).mean(), "fund_change": F.rolling(7, min_periods=5).mean() - F.rolling(28, min_periods=20).mean(),
        "volume_surge": np.log(Q.rolling(7, min_periods=5).mean() / q30), "size": np.log(q30), "illiquid": (r.abs() / Q.where(Q > 0)).rolling(30, min_periods=20).mean(), "age": np.log(P.notna().cumsum().where(P.notna())),
    })
    return out


def ranked(frames: Dict[str, pd.DataFrame], mask: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """Each feature as a rank within its day among the eligible. A model of ranks cannot lean on a level that only one market period ever reached."""
    return {k: v.where(mask).rank(axis=1, pct=True).sub(0.5).fillna(0.0) for k, v in frames.items()}


def label(P: pd.DataFrame, mask: pd.DataFrame, horizon: int = HORIZON) -> pd.DataFrame:
    """The next week's return, as a rank within its day."""
    return (P.shift(-horizon) / P - 1).where(mask).rank(axis=1, pct=True).sub(0.5)


def market_return(P: pd.DataFrame, mask: pd.DataFrame) -> pd.Series:
    """Each day's mean log return among the eligible."""
    return np.log(P).diff().where(mask).mean(axis=1)


def market_beta(P: pd.DataFrame, mask: pd.DataFrame) -> pd.DataFrame:
    """90-day beta to that market, through each day."""
    r, m = np.log(P).diff(), market_return(P, mask)
    return r.rolling(90, min_periods=60).cov(m).div(m.rolling(90, min_periods=60).var(), axis=0)


def net_label(P: pd.DataFrame, F: pd.DataFrame, mask: pd.DataFrame, horizon: int = HORIZON) -> pd.DataFrame:
    """Cluster 78. What a position keeps over the next week: its return, less the funding it pays, less what the market alone would have given it at its known beta. As a rank within its day."""
    lp = np.log(P)
    fwd = lp.shift(-horizon) - lp
    paid = F.fillna(0.0).rolling(horizon).sum().shift(-horizon)
    m = market_return(P, mask)
    mkt = m.fillna(0.0).rolling(horizon).sum().shift(-horizon)
    kept = fwd - paid - market_beta(P, mask).mul(mkt, axis=0)
    return kept.where(mask).rank(axis=1, pct=True).sub(0.5)


def refit_dates(index: pd.DatetimeIndex) -> List[pd.Timestamp]:
    """The first Monday of each month."""
    mondays = index[index.dayofweek == 0]
    return list(pd.Series(mondays, index=mondays).groupby([mondays.year, mondays.month]).first())


def _stack(X: Dict[str, pd.DataFrame], y: Optional[pd.DataFrame], days: pd.DatetimeIndex, mask: pd.DataFrame) -> Tuple[np.ndarray, Optional[np.ndarray], np.ndarray]:
    """Rows for these days and the markets in the mask, in a fixed order. Returns features, labels and the row positions in the panel."""
    at = mask.index.get_indexer(days)
    m = mask.to_numpy()[at]
    rows = np.nonzero(m)
    xs = np.column_stack([X[k].to_numpy()[at][rows] for k in sorted(X)])
    ys = y.to_numpy()[at][rows] if y is not None else None
    return xs, ys, np.column_stack([at[rows[0]], rows[1]])


def walk_forward(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, permute_seed: Optional[int] = None, model=None, net: bool = False) -> pd.DataFrame:
    """Refit monthly on everything before the embargo. Each month's predictions come from a model that has seen no label reaching into it. permute_seed shuffles the labels within each day, which is the control: only the labels change."""
    train_mask = eligible(P, Q, TRAIN_TOP)[0]
    trade_mask = eligible(P, Q, TOP)[0]
    frames = features(P, Q, F)
    X = ranked(frames, train_mask)
    y = net_label(P, F, train_mask) if net else label(P, train_mask)
    if permute_seed is not None:
        rng = np.random.default_rng(permute_seed)
        arr = y.to_numpy().copy()
        for i in range(arr.shape[0]):
            have = np.nonzero(~np.isnan(arr[i]))[0]
            arr[i, have] = rng.permutation(arr[i, have])
        y = pd.DataFrame(arr, index=y.index, columns=y.columns)
    out = np.full(P.shape, np.nan)
    dates = refit_dates(P.index)
    for r, nxt in zip(dates, dates[1:] + [P.index[-1] + pd.Timedelta(days=1)]):
        train = P.index[P.index <= r - pd.Timedelta(days=EMBARGO_DAYS)]
        if len(train) < MIN_TRAIN_DAYS:
            continue
        xs, ys, _ = _stack(X, y, train, train_mask)
        keep = ~np.isnan(ys)
        m = model() if model else HistGradientBoostingRegressor(**MODEL)
        m.fit(xs[keep], ys[keep])
        days = P.index[(P.index >= r) & (P.index < nxt)]
        px, _, where = _stack(X, None, days, trade_mask)
        if len(px):
            out[where[:, 0], where[:, 1]] = m.predict(px)
    return pd.DataFrame(out, index=P.index, columns=P.columns)


def weekly_ic(sig: pd.DataFrame, P: pd.DataFrame) -> pd.Series:
    """Spearman correlation of each Monday's prediction with the next week's return."""
    fwd = P.shift(-HORIZON) / P - 1
    mondays = sig.index[(sig.index.dayofweek == 0) & sig.notna().any(axis=1)]
    return pd.Series({t: sig.loc[t].corr(fwd.loc[t], method="spearman") for t in mondays}).dropna()


def run_ml(open_holdout: bool = False) -> bool:
    P, Q, F = load_universe()
    print(f"{P.shape[1]} perps, {P.index[0].date()} to {P.index[-1].date()}", flush=True)
    sig = walk_forward(P, Q, F)
    first = sig.dropna(how="all").index[0]
    print(f"first prediction {first.date()}", flush=True)
    ic = weekly_ic(sig, P)
    for lab, g in (("development", ic[:DEV_END]), ("holdout", ic[HOLD_START:] if open_holdout else ic.iloc[:0])):
        if len(g):
            print(f"{lab}: weekly rank correlation mean {g.mean():+.4f}, t {g.mean() / g.std() * np.sqrt(len(g)):.2f}, weeks {len(g)}, positive {(g > 0).mean():.0%}", flush=True)
    r, n = _sized(sig, P, Q, F, DEV_START, DEV_END)
    late = sharpe(_sized(sig, P, Q, F, DEV_START, DEV_END, delay=1)[0], 365)
    double = sharpe(_sized(sig, P, Q, F, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
    sims = []
    for seed in range(CONTROL_RUNS):
        s = walk_forward(P, Q, F, permute_seed=seed)
        sims.append(sharpe(_sized(s, P, Q, F, DEV_START, DEV_END)[0], 365))
        print(f"  shuffled labels run {seed}: Sharpe {sims[-1]:.2f}", flush=True)
    _show("xs_ml dev", report(r, n))
    ok = passes_dev(sharpe(r, 365), late, double, float(np.mean(sims)))
    print(f"{'':26s} late SR {late:5.2f}, double cost SR {double:5.2f}, by year {by_year(r)}. Shuffled labels mean {np.mean(sims):.2f}, best {np.max(sims):.2f}. {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if open_holdout:
        if not ok:
            raise SystemExit("xs_ml did not pass development, so its holdout stays locked")
        _note_opened("xs_ml")
        h, nh = _sized(sig, P, Q, F, HOLD_START, HOLD_END)
        late = sharpe(_sized(sig, P, Q, F, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(_sized(sig, P, Q, F, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        _show("xs_ml HOLDOUT", report(h, nh))
        print(f"{'':26s} late SR {late:5.2f}, double cost SR {double:5.2f}, by year {by_year(h)}. {'SURVIVES' if survives(sharpe(h, 365), late, double) else 'fails its holdout'}", flush=True)
    return ok


def neutral_weights(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, delay: int = 0, live: bool = False) -> pd.DataFrame:
    """Top third long and bottom third short at inverse volatility, with the sides sized so the book's beta is zero. Mondays, and held to the next. Flat if the sides cannot be balanced."""
    from .hl_edge import balanced
    mask = eligible(P, Q, TOP)[0]
    dvol = _vol(P)
    beta = market_beta(P, mask).shift(1).clip(lower=0.1)                                 # a beta near zero would ask for a huge position
    side = balanced(sig.where(mask))
    w = (side / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    up, down = w.clip(lower=0.0), w.clip(upper=0.0)
    bu, bd = (up * beta).sum(axis=1), (-down * beta).sum(axis=1)
    ok = (bu > 0) & (bd > 0)
    w = up.div(bu.where(ok), axis=0).add(down.div(bd.where(ok), axis=0), fill_value=0.0).fillna(0.0)    # each side then carries one unit of beta
    risk = (w.abs() * dvol).sum(axis=1).replace(0.0, np.nan)
    w = w.div(risk, axis=0).fillna(0.0) * 0.01
    monday = pd.Series(P.index.dayofweek == 0, index=P.index)
    w = w.where(monday, np.nan).ffill().fillna(0.0).shift(delay).fillna(0.0)
    if live:                                               # forward (xs_ml_net): only what is known that day. Sweep 2026-11-20: the hindsight
        return w.where(P.notna(), 0.0)                     # mask below zeroed the day before a coin's data stopped, a day the record had frozen,
    return w.where(P.shift(-1).notna(), 0.0)               # so its exit was never charged; hl_shadow.carry_score now books it (HL_EDGE 95)


def train_final(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, model=None):
    """Cluster 78's forward model: everything on the long record, then frozen."""
    mask = eligible(P, Q, TRAIN_TOP)[0]
    X = ranked(features(P, Q, F), mask)
    y = net_label(P, F, mask)
    days = P.index[P.index <= P.index[-1] - pd.Timedelta(days=EMBARGO_DAYS)]
    xs, ys, _ = _stack(X, y, days, mask)
    keep = ~np.isnan(ys)
    m = model() if model else HistGradientBoostingRegressor(**MODEL)
    m.fit(xs[keep], ys[keep])
    return m


def frozen_model(path: Path, train=None):
    """Trained once and kept, so no forward day can reach the model."""
    import joblib
    path = Path(path)
    if path.exists():
        return joblib.load(path)
    if train is None:
        P, Q, F = load_universe()
        m = train_final(P, Q, F)
    else:
        m = train()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    joblib.dump(m, tmp)
    tmp.replace(path)
    return m


def live_signal(model, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, btc: str = "BTC") -> pd.DataFrame:
    """The frozen model on this venue's data, built as in training, for the markets it may trade."""
    X = ranked(features(P, V, F, btc=btc), eligible(P, V, TRAIN_TOP)[0])
    trade = eligible(P, V, TOP)[0]
    out = np.full(P.shape, np.nan)
    px, _, where = _stack(X, None, P.index, trade)
    if len(px):
        out[where[:, 0], where[:, 1]] = model.predict(px)
    return pd.DataFrame(out, index=P.index, columns=P.columns)


def neutral_book(sig: pd.DataFrame, P, Q, F, start=None, end=None, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    raw, n = _net(neutral_weights(sig, P, Q, delay), P, Q, F, cost_mult)
    return vol_target(raw, TARGET_VOL, 365)[start:end], n


def run_net(open_holdout: bool = False) -> bool:
    P, Q, F = load_universe()
    sig = walk_forward(P, Q, F, net=True)
    mkt = market_return(P, eligible(P, Q, TOP)[0])
    vol = _vol(P)
    print(f"first prediction {sig.dropna(how='all').index[0].date()}. Prediction against volatility: {sig.corrwith(vol.where(sig.notna()), axis=1, method='spearman').mean():+.2f}", flush=True)
    r, n = neutral_book(sig, P, Q, F, DEV_START, DEV_END)
    late = sharpe(neutral_book(sig, P, Q, F, DEV_START, DEV_END, delay=1)[0], 365)
    double = sharpe(neutral_book(sig, P, Q, F, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
    free = sharpe(neutral_book(sig, P, Q, F, DEV_START, DEV_END, cost_mult=0.0)[0], 365)
    sims = []
    for seed in range(CONTROL_RUNS):
        s = walk_forward(P, Q, F, permute_seed=seed, net=True)
        sims.append(sharpe(neutral_book(s, P, Q, F, DEV_START, DEV_END)[0], 365))
        print(f"  shuffled labels run {seed}: Sharpe {sims[-1]:.2f}", flush=True)
    _show("xs_ml_net dev", report(r, n))
    ok = passes_dev(sharpe(r, 365), late, double, float(np.mean(sims)))
    both = pd.concat([r, mkt], axis=1).dropna()
    print(f"{'':26s} before costs SR {free:5.2f}, late SR {late:5.2f}, double cost SR {double:5.2f}, correlation with the market {both.corr().iloc[0, 1]:+.2f}, by year {by_year(r)}. Shuffled labels mean {np.mean(sims):.2f}, best {np.max(sims):.2f}. {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if open_holdout:
        if not ok:
            raise SystemExit("xs_ml_net did not pass development, so its holdout stays locked")
        _note_opened("xs_ml_net")
        h, nh = neutral_book(sig, P, Q, F, HOLD_START, HOLD_END)
        late = sharpe(neutral_book(sig, P, Q, F, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(neutral_book(sig, P, Q, F, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        both = pd.concat([h, mkt], axis=1).dropna()
        _show("xs_ml_net HOLDOUT", report(h, nh))
        print(f"{'':26s} late SR {late:5.2f}, double cost SR {double:5.2f}, correlation with the market {both.corr().iloc[0, 1]:+.2f}, by year {by_year(h)}, total {(1 + h).prod() - 1:+.2%}. {'SURVIVES' if survives(sharpe(h, 365), late, double) else 'fails its holdout'}", flush=True)
    return ok


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence", flush=True)
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def s_scores(P: pd.DataFrame, mask: pd.DataFrame, k: int = PCA_FACTORS, window: int = PCA_WINDOW, max_tau: float = MAX_TAU_DAYS) -> pd.DataFrame:
    """Avellaneda and Lee's score, each day. Take out the top k principal components of the last window of returns, treat each market's cumulated residual as mean reverting, and measure how far from its mean it stands. A market that reverts too slowly to be traded gets no score."""
    r = np.log(P).diff().to_numpy()
    m = mask.to_numpy()
    out = np.full(P.shape, np.nan)
    for t in range(window, len(P)):
        block = r[t - window + 1:t + 1]
        names = np.nonzero(m[t] & ~np.isnan(block).any(axis=0))[0]
        if len(names) < k + 5:
            continue
        x = block[:, names]
        sd = x.std(axis=0)
        ok = sd > 0
        names, x, sd = names[ok], x[:, ok], sd[ok]
        z = (x - x.mean(axis=0)) / sd
        u, sing, vt = np.linalg.svd(z, full_matrices=False)
        common = (u[:, :k] * sing[:k]) @ vt[:k]
        resid = (z - common) * sd
        cum = resid.cumsum(axis=0)
        a, b = cum[:-1], cum[1:]
        am, bm = a.mean(axis=0), b.mean(axis=0)
        var_a = ((a - am) ** 2).sum(axis=0)
        slope = np.where(var_a > 0, ((a - am) * (b - bm)).sum(axis=0) / np.where(var_a > 0, var_a, 1.0), np.nan)
        usable = (slope > 0) & (slope < 1)
        with np.errstate(invalid="ignore", divide="ignore"):
            tau = -1.0 / np.log(slope)
            intercept = bm - slope * am
            noise = (b - (intercept + slope * a)).var(axis=0)
            mean = intercept / (1 - slope)
            eq_sd = np.sqrt(noise / (1 - slope ** 2))
            s = (cum[-1] - mean) / eq_sd
        s = np.where(usable & (tau <= max_tau) & (eq_sd > 0), s, np.nan)
        out[t, names] = s
    return pd.DataFrame(out, index=P.index, columns=P.columns)


def statarb_sides(s: pd.DataFrame, enter: float = S_ENTER, leave: float = S_EXIT, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """Short a market far above its mean and long one far below, until the score has come back. A market that loses its score is closed. rng picks a random side at entry, which is the control."""
    arr = s.to_numpy()
    pos = np.zeros(arr.shape)
    held = np.zeros(arr.shape[1])
    for t in range(arr.shape[0]):
        x = arr[t]
        gone = np.isnan(x)
        held[gone] = 0.0
        back = ~gone & (held != 0) & (np.abs(x) < leave)
        held[back] = 0.0
        new = np.nan_to_num(np.abs(x), nan=0.0) >= enter
        new &= held == 0
        if new.any():
            held[new] = rng.choice([-1.0, 1.0], int(new.sum())) if rng is not None else -np.sign(x[new])
        pos[t] = held
    return pd.DataFrame(pos, index=s.index, columns=s.columns)


def statarb_weights(sides: pd.DataFrame, P: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    """Equal risk on each side, in dollars balanced by risk. With too few on either side the book stands flat, since a one-sided book is a market bet."""
    dvol = _vol(P)
    w = sides / dvol
    w = w.replace([np.inf, -np.inf], 0.0).fillna(0.0)
    up, down = w.clip(lower=0.0), w.clip(upper=0.0)
    enough = (up.gt(0).sum(axis=1) >= MIN_SIDE) & (down.lt(0).sum(axis=1) >= MIN_SIDE)
    risk_up = (up * dvol).sum(axis=1).replace(0.0, np.nan)
    risk_dn = (-down * dvol).sum(axis=1).replace(0.0, np.nan)
    out = up.div(risk_up, axis=0).add(down.div(risk_dn, axis=0), fill_value=0.0).fillna(0.0) * 0.005
    out = out.where(enough, 0.0).shift(delay).fillna(0.0)
    return out.where(P.shift(-1).notna(), 0.0)


def statarb_book(s: pd.DataFrame, P, Q, F, start=None, end=None, delay: int = 0, cost_mult: float = 1.0, rng=None) -> Tuple[pd.Series, int]:
    raw, n = _net(statarb_weights(statarb_sides(s, rng=rng), P, delay), P, Q, F, cost_mult)
    return vol_target(raw, TARGET_VOL, 365)[start:end], n


def run_pca(open_holdout: bool = False) -> bool:
    P, Q, F = load_universe()
    s = s_scores(P, eligible(P, Q, TOP)[0])
    print(f"markets with a score on a median day: {int(s.notna().sum(axis=1).median())}", flush=True)
    r, n = statarb_book(s, P, Q, F, DEV_START, DEV_END)
    late = sharpe(statarb_book(s, P, Q, F, DEV_START, DEV_END, delay=1)[0], 365)
    double = sharpe(statarb_book(s, P, Q, F, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
    free = sharpe(statarb_book(s, P, Q, F, DEV_START, DEV_END, cost_mult=0.0)[0], 365)
    sims = [sharpe(statarb_book(s, P, Q, F, DEV_START, DEV_END, rng=np.random.default_rng(i))[0], 365) for i in range(30)]
    _show("pca_statarb dev", report(r, n))
    ok = passes_dev(sharpe(r, 365), late, double, float(np.mean(sims)))
    print(f"{'':26s} before costs SR {free:5.2f}, late SR {late:5.2f}, double cost SR {double:5.2f}, by year {by_year(r)}. Random side mean {np.mean(sims):.2f}, best {np.max(sims):.2f}. {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if open_holdout:
        if not ok:
            raise SystemExit("pca_statarb did not pass development, so its holdout stays locked")
        _note_opened("pca_statarb")
        h, nh = statarb_book(s, P, Q, F, HOLD_START, HOLD_END)
        late = sharpe(statarb_book(s, P, Q, F, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(statarb_book(s, P, Q, F, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        _show("pca_statarb HOLDOUT", report(h, nh))
        print(f"{'':26s} late SR {late:5.2f}, double cost SR {double:5.2f}, by year {by_year(h)}. {'SURVIVES' if survives(sharpe(h, 365), late, double) else 'fails its holdout'}", flush=True)
    return ok


def regime_table(P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, a: pd.Series, b: pd.Series, btc: str = BTC) -> pd.DataFrame:
    """One row per month end, from what is known at that close: the market's trend and risk, how crowded and how spread out it is, and how each sleeve has lately done."""
    top = eligible(P, Q, TOP)[0]
    r = np.log(P).diff()
    ends = pd.Series(P.index, index=P.index).groupby([P.index.year, P.index.month]).last().to_numpy()
    tab = pd.DataFrame({"btc_ret": r[btc].rolling(30, min_periods=20).sum(), "btc_vol": r[btc].rolling(30, min_periods=20).std(), "funding": F.where(top).mean(axis=1).rolling(30, min_periods=20).mean(),
                        "spread": r.rolling(30, min_periods=20).sum().where(top).std(axis=1), "a_3m": a.reindex(P.index).rolling(90, min_periods=60).sum(), "b_3m": b.reindex(P.index).rolling(90, min_periods=60).sum()})
    return tab.loc[ends]


def regime_weights(table: pd.DataFrame, a: pd.Series, b: pd.Series, min_months: int = REGIME_MIN_MONTHS) -> pd.Series:
    """The share in sleeve a for the month after each row, from a logistic model of whether a will beat b, fitted only on months that have finished. Until it has enough months the share is one half, so it starts as the control."""
    ends = table.index
    gain = {}
    for t, nxt in zip(ends, list(ends[1:]) + [None]):
        window = (a.index > t) & (a.index <= nxt) if nxt is not None else np.zeros(len(a), dtype=bool)
        gain[t] = float(a[window].sum() - b.reindex(a.index)[window].sum()) if window.any() else np.nan
    gain = pd.Series(gain)
    out = {}
    for i, t in enumerate(ends):
        past = table.iloc[:i][gain.iloc[:i].notna().to_numpy()]      # the month ending at t has finished, and the one after it has not
        ys = gain.iloc[:i].dropna()
        full = past.notna().all(axis=1)
        if full.sum() < min_months or ys[full].nunique() < 1 or (ys[full] > 0).nunique() < 2 or table.iloc[i].isna().any():
            out[t] = 0.5
            continue
        mu, sd = past[full].mean(), past[full].std().replace(0.0, 1.0)
        m = LogisticRegression(C=1.0, max_iter=500)
        m.fit(((past[full] - mu) / sd).to_numpy(), (ys[full] > 0).astype(int).to_numpy())
        out[t] = float(m.predict_proba(((table.iloc[[i]] - mu) / sd).to_numpy())[0, 1])
    return pd.Series(out)


def regime_book(w: pd.Series, a: pd.Series, b: pd.Series) -> pd.Series:
    """Each month's share applies from the day after the row's date."""
    both = pd.concat({"a": a, "b": b}, axis=1).dropna()
    daily = w.reindex(both.index.union(w.index)).ffill().shift(1).reindex(both.index)
    live = daily.notna()
    return (daily * both["a"] + (1 - daily) * both["b"])[live]


def run_regime() -> None:
    from .hl_search3 import binance_carry_record
    P, Q, F = load_universe()
    trend = vol_target(broad_run(broad_sleeves(P, Q, F, TOP)["ts_trend"], P, Q, F, TOP)["net"], TARGET_VOL, 365)
    carry, nb = binance_carry_record()
    w = regime_weights(regime_table(P, Q, F, carry, trend), carry, trend)
    r = regime_book(w, carry, trend)
    equal = regime_book(pd.Series(0.5, index=w.index), carry, trend)
    live = w[w != 0.5]
    start = live.index[0] if len(live) else r.index[-1]
    r, equal = r[start:HOLD_END], equal[start:HOLD_END]
    print(f"model live from {start.date()}, share in carry: mean {live.mean():.2f}, lowest {live.min():.2f}, highest {live.max():.2f}", flush=True)
    _show("regime_mix", report(r, nb))
    _show("equal shares, control", report(equal, nb))
    print(f"{'':26s} {'beats the control' if sharpe(r, 365) > sharpe(equal, 365) else 'does not beat the control'}. by year {by_year(r)}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("what", choices=["ml", "pca", "regime", "net"])
    a.add_argument("--open-holdout", action="store_true")
    x = a.parse_args()
    if x.what == "net":
        run_net(x.open_holdout)
    elif x.what == "ml":
        run_ml(x.open_holdout)
    elif x.what == "pca":
        run_pca(x.open_holdout)
    else:
        run_regime()
