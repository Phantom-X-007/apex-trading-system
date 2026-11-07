"""Trial clusters 89 to 95: across Binance and Hyperliquid, and new data. Rules are in docs/HL_EDGE.md section 14, committed before any of this ran.

python -m apex.data.cross all                   the data
python -m apex.hl_cross run                     development only
python -m apex.hl_cross run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import load_universe
from .data.cross import SPOT_DIR, STABLE_FILE, TRADFI, TRADFI_DIR, TVL_DIR
from .hl_edge import _show, report
from .hl_more import BTC, ETH, Sleeve, flush_weights, passes_long, passes_neutral, random_spells, survives
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net, _sized, by_year
from .hl_search2 import CORE, LIQ_LOSS, margin_charges, rotation_positions
from .hl_search3 import extended_panel

OPENED = Path("reports/hl_cross_holdouts_opened.txt")
XC_DEV_END, XC_HOLD_START, XC_END = "2025-06-30", "2025-07-01", "2026-09-30"
XC_TOP, XC_CAPITAL = 5, 1.5
XC_MIN_SPOT, XC_MIN_PERP = 5e6, 1e6
XC_MAX_RISE = 0.20
XC_DEV_CAGR, XC_HOLD_CAGR, XC_WORST = 0.08, 0.06, -0.01
SAME_TOKEN_GAP = 0.03
HL_TAKER, BN_SPOT_TAKER = 4.5, 10.0
TF_DEV, TF_HOLD = ("2026-01-01", "2026-06-30"), ("2026-07-01", "2026-09-30")
TF_MEDIAN_BARS, TF_ENTER, TF_LEAVE, TF_MAX_BARS = 84, 0.005, 0.001, 6
TF_PAIR, TF_MAX_PAIRS = 0.20, 5
TF_SIDE_BP = 17.0                        # Binance 5 + 2 slippage, xyz standard taker 9 + 1 slippage
TF_MIN_BN, TF_MIN_XYZ = 5e6, 1e6
TFF_ENTER, TFF_LEAVE, TFF_PAIR, TFF_MAX = 0.30, 0.10, 0.10, 10
CONTROLS = 30
TVL_TOP = 150


# ---------------------------------------------------------------------------- clusters 89 and 90: spot on Binance, short on Hyperliquid
def spot_panels(cols, root: Path = SPOT_DIR, suffix: str = "USDT") -> Tuple[pd.DataFrame, pd.DataFrame]:
    c, q = {}, {}
    for s in cols:
        name = s if suffix == "" else f"{s}{suffix}"
        p = Path(root) / f"{name}.parquet"
        if p.exists():
            d = pd.read_parquet(p)
            if len(d):
                c[s], q[s] = d["close"], d["qvol"]
    return (pd.concat(c, axis=1).sort_index(), pd.concat(q, axis=1).sort_index()) if c else (pd.DataFrame(), pd.DataFrame())


def same_token(S: pd.DataFrame, Q: pd.DataFrame, limit: float = SAME_TOKEN_GAP) -> list:
    """Two different tokens can share a ticker. Their prices will not stay together."""
    gap = np.log(S / Q).abs().median()
    return [c for c in S.columns if gap.get(c, np.inf) < limit]


def xc_positions(S, Q, H, U, V, F, calm: bool) -> pd.DataFrame:
    score = F.rolling(7, min_periods=7).mean() * 365
    elig = (U.rolling(30, min_periods=30).median() >= XC_MIN_SPOT) & (V.rolling(30, min_periods=10).mean() >= XC_MIN_PERP) & S.shift(-1).notna() & Q.shift(-1).notna()
    if calm:
        elig &= (H / Q.shift(1) - 1).rolling(90, min_periods=90).max() < XC_MAX_RISE
    return rotation_positions(score, elig.fillna(False))


def xc_book(pos: pd.DataFrame, S, Q, H, L, F, delay: int = 0, cost_mult: float = 1.0, liq_loss: float = LIQ_LOSS) -> Tuple[pd.Series, int, pd.Series]:
    """Long spot on Binance, short the perp on Hyperliquid. Daily return on capital after both venues' costs and the short's margin. The third value is funding earned per coin."""
    w = pos.shift(delay).fillna(0.0) / XC_TOP / XC_CAPITAL
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    leg = pd.Series({c: HL_TAKER + (2.0 if c in CORE else 6.0) + BN_SPOT_TAKER + (2.0 if c in CORE else 5.0) for c in w.columns})
    hedged = (S.pct_change(fill_method=None) - Q.pct_change(fill_method=None)).fillna(0.0)
    net = (held * (hedged + F.fillna(0.0))).sum(axis=1) - (change * leg * 1e-4 * cost_mult).sum(axis=1)
    for c in w.columns:
        if held[c].abs().sum() > 0:
            net = net - margin_charges(held[c], Q[c], H[c], L[c], leg[c] * cost_mult, liq_loss, one_day=True)[0]
    return net, int((change > 0).sum().sum()), (held * F.fillna(0.0)).sum()


def xc_load() -> Dict[str, pd.DataFrame]:
    d = extended_panel(XC_END)
    Q, V, F = d["P"], d["V"], d["F"]
    S, U = spot_panels(list(Q.columns))
    keep = [c for c in same_token(S.reindex_like(Q).reindex(columns=S.columns), Q.reindex(columns=S.columns))]
    highs, lows = {}, {}
    for c in keep:
        k = pd.read_parquet(Path("data/hl/d1") / f"{c}.parquet")
        highs[c], lows[c] = k["h"], k["l"]
    idx = Q.index
    return {"S": S.reindex(index=idx, columns=keep), "U": U.reindex(index=idx, columns=keep), "Q": Q[keep], "V": V[keep], "F": F[keep],
            "H": pd.DataFrame(highs).reindex(idx)[keep], "L": pd.DataFrame(lows).reindex(idx)[keep]}


def passes_xc_dev(cagr: float, worst: float, late: float, double: float, stressed: float) -> bool:
    return cagr > XC_DEV_CAGR and worst > XC_WORST and late > 0 and double > 0 and stressed > 0


def passes_xc_hold(cagr: float, late: float, double: float, stressed: float) -> bool:
    return cagr > XC_HOLD_CAGR and late > 0 and double > 0 and stressed > 0


def _cagr(r: pd.Series) -> float:
    r = r.dropna()
    return float((1 + r).prod() ** (365 / max(len(r), 1)) - 1) if len(r) else 0.0


def judge_xc(name: str, d: Dict[str, pd.DataFrame], calm: bool, hold: bool) -> bool:
    pos = xc_positions(d["S"], d["Q"], d["H"], d["U"], d["V"], d["F"], calm)
    args = (d["S"], d["Q"], d["H"], d["L"], d["F"])
    r, n, by_coin = xc_book(pos, *args)
    live = pos.sum(axis=1) > 0
    first = live.idxmax() if live.any() else r.index[0]

    def cut(x, s, e):
        return x[max(pd.Timestamp(s), first):e]

    def line(s, e) -> Tuple[float, float, float, float, float]:
        x = cut(r, s, e)
        return _cagr(x), float(x.min()) if len(x) else 0.0, _cagr(cut(xc_book(pos, *args, delay=1)[0], s, e)), _cagr(cut(xc_book(pos, *args, cost_mult=2.0)[0], s, e)), _cagr(cut(xc_book(pos, *args, liq_loss=0.15)[0], s, e))

    base, worst, late, double, stressed = line("2020-01-01", XC_DEV_END)
    ok = passes_xc_dev(base, worst, late, double, stressed)
    x = cut(r, "2020-01-01", XC_DEV_END)
    print(f"{name} dev {first.date()} to {XC_DEV_END}: {len(d['S'].columns)} coins on both venues, annual {base:+.1%} late {late:+.1%} double {double:+.1%} liquidation at 15 % {stressed:+.1%}, worst day {worst:.2%}, Sharpe {sharpe(x, 365):.2f}, mean pairs {pos[first:XC_DEV_END].sum(axis=1).mean():.1f}, trades {n}, by year {by_year(x)}. Best funding: {by_coin.sort_values().tail(5).round(3).to_dict()}. {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if hold:
        if not ok:
            raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
        _note_opened(name)
        base, worst, late, double, stressed = line(XC_HOLD_START, XC_END)
        x = cut(r, XC_HOLD_START, XC_END)
        print(f"{name} HOLDOUT: annual {base:+.1%} late {late:+.1%} double {double:+.1%} liquidation at 15 % {stressed:+.1%}, worst day {worst:.2%}, Sharpe {sharpe(x, 365):.2f}, DD {(1 - (1 + x).cumprod() / (1 + x).cumprod().cummax()).max():.2%}, by year {by_year(x)}. {'SURVIVES' if passes_xc_hold(base, late, double, stressed) else 'fails its holdout'}", flush=True)
    return ok


# ---------------------------------------------------------------------------- cluster 91: spot_led
def spot_led_signal(SV: pd.DataFrame, Q: pd.DataFrame) -> pd.DataFrame:
    """Spot's share of a coin's volume, this week against the month before it. Spot buyers are not on leverage, so a rise led by spot may last."""
    share = SV / (SV + Q)
    return share.rolling(7, min_periods=5).mean() - share.rolling(30, min_periods=20).mean().shift(7)


# ---------------------------------------------------------------------------- clusters 92 and 93: the same market on Binance and xyz
def tf_load(bn_root: Path = TRADFI_DIR, xyz_root: Path = Path("data/hl/xyz")) -> Dict[str, pd.DataFrame]:
    """4h closes stamped with the bar's open, as the xyz file is. So a Binance hour's close is taken from the last hour of each block."""
    cb, cx, vb, vx, fx = {}, {}, {}, {}, {}
    for b, x in TRADFI.items():
        pb, px = Path(bn_root) / f"{b}USDT.parquet", Path(xyz_root) / "h4" / f"xyz_{x}.parquet"
        if not pb.exists() or not px.exists():
            continue
        h = pd.read_parquet(pb)
        k = pd.read_parquet(px)
        cb[b], vb[b] = h["close"].resample("4h").last(), h["qvol"].resample("4h").sum()
        cx[b], vx[b] = k["c"], k["c"] * k["v"]
        pf = Path(xyz_root) / "funding" / f"xyz_{x}.parquet"
        if pf.exists():
            r = pd.read_parquet(pf)["rate"]
            fx[b] = r.groupby(r.index.floor("4h")).sum()
    B, X = pd.concat(cb, axis=1).sort_index(), pd.concat(cx, axis=1).sort_index()
    idx = B.index.union(X.index)
    cols = list(B.columns)
    F = pd.concat(fx, axis=1).reindex(idx).reindex(columns=cols).fillna(0.0) if fx else pd.DataFrame(0.0, index=idx, columns=cols)
    return {"B": B.reindex(idx), "X": X.reindex(index=idx, columns=cols), "VB": pd.concat(vb, axis=1).reindex(idx), "VX": pd.concat(vx, axis=1).reindex(index=idx, columns=cols), "FX": F}


def tf_gap(B: pd.DataFrame, X: pd.DataFrame) -> pd.DataFrame:
    """How far the two prices are from their usual relation over the last 14 days, up to the bar before."""
    g = np.log(B / X)
    return g - g.rolling(TF_MEDIAN_BARS, min_periods=TF_MEDIAN_BARS // 2).median().shift(1)


def tf_sides(dev: pd.DataFrame, ok: pd.DataFrame, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """+1 long Binance and short xyz. At the close of the bar that shows the gap. Out when it has closed, on a flip, when not tradable, or after 6 bars. rng picks a random side at entry, which is the control."""
    d, can = dev.to_numpy(), ok.to_numpy()
    out = np.zeros(d.shape)
    side, age = np.zeros(d.shape[1]), np.zeros(d.shape[1])
    for t in range(d.shape[0]):
        x = d[t]
        age[side != 0] += 1
        stop = (side != 0) & (np.isnan(x) | ~can[t] | (np.abs(np.nan_to_num(x)) <= TF_LEAVE) | (age >= TF_MAX_BARS))
        side[stop], age[stop] = 0.0, 0.0
        new = (side == 0) & can[t] & (np.abs(np.nan_to_num(x)) >= TF_ENTER)
        if new.any():
            side[new] = rng.choice([-1.0, 1.0], int(new.sum())) if rng is not None else -np.sign(x[new])
            age[new] = 0.0
        out[t] = side
    return pd.DataFrame(out, index=dev.index, columns=dev.columns)


def tf_liquid(VB: pd.DataFrame, VX: pd.DataFrame) -> pd.DataFrame:
    day = 6
    return (VB.rolling(30 * day, min_periods=7 * day).sum().shift(1) / 30 >= TF_MIN_BN) & (VX.rolling(30 * day, min_periods=7 * day).sum().shift(1) / 30 >= TF_MIN_XYZ)


def tf_book(sides: pd.DataFrame, d: Dict[str, pd.DataFrame], fb_daily: Optional[pd.DataFrame] = None, delay: int = 1, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """The fill is the next bar's close, delay 1. So a gap that lasts one bar is not earned. Daily return on capital."""
    w = sides.shift(delay).fillna(0.0) * TF_PAIR
    gross = w.abs().sum(axis=1)
    w = w.mul((TF_PAIR * TF_MAX_PAIRS / gross.replace(0.0, np.nan)).clip(upper=1.0).fillna(1.0), axis=0)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    rb, rx = d["B"].pct_change(fill_method=None).fillna(0.0), d["X"].pct_change(fill_method=None).fillna(0.0)
    fb = 0.0
    if fb_daily is not None:
        fb = fb_daily.reindex(columns=w.columns).reindex(w.index.floor("D")).set_axis(w.index).fillna(0.0) / 6
    net = (held * (rb - rx - fb + d["FX"])).sum(axis=1) - (change * TF_SIDE_BP * 1e-4 * cost_mult).sum(axis=1)
    return net.groupby(net.index.floor("D")).sum(), int((change > 0).sum().sum())


def tff_positions(gap: pd.DataFrame, ok: pd.DataFrame, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """Cluster 46's rule. +1 short xyz and long Binance when xyz pays more. rng picks a random side at entry, which is the control."""
    g, can = gap.to_numpy(), ok.to_numpy()
    out = np.zeros(g.shape)
    side = np.zeros(g.shape[1])
    for t in range(g.shape[0]):
        x = g[t]
        a = np.abs(np.nan_to_num(x))
        drop = (side != 0) & (np.isnan(x) | ~can[t] | (a < TFF_LEAVE) | (rng is None and np.sign(np.nan_to_num(x)) != side))
        side[drop] = 0.0
        room = TFF_MAX - int((side != 0).sum())
        new = np.flatnonzero((side == 0) & can[t] & (a >= TFF_ENTER))
        if room > 0 and len(new):
            new = new[np.argsort(-a[new], kind="stable")][:room]
            side[new] = rng.choice([-1.0, 1.0], len(new)) if rng is not None else np.sign(x[new])
        out[t] = side
    return pd.DataFrame(out, index=gap.index, columns=gap.columns)


def tff_book(pos: pd.DataFrame, rb, rx, fb, fx, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    w = pos.shift(delay).fillna(0.0) * TFF_PAIR
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    net = (held * (fx - fb + rb - rx)).sum(axis=1) - (change * TF_SIDE_BP * 1e-4 * cost_mult).sum(axis=1)
    return net, int((change > 0).sum().sum())


# ---------------------------------------------------------------------------- cluster 94: tvl_gap
def load_tvl(columns, index, root: Path = TVL_DIR) -> pd.DataFrame:
    out = {}
    for c in columns:
        p = Path(root) / f"{str(c).replace('USDT', '')}.parquet"
        if p.exists():
            out[c] = pd.read_parquet(p)["tvl"]
    return pd.DataFrame({k: v[~v.index.duplicated()] for k, v in out.items()}).reindex(index).ffill(limit=3) if out else pd.DataFrame(index=index)


def tvl_signal(T: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    """Value locked has grown faster than the token's price over 28 days, a day late, as it is reported after the day ends. Long the most."""
    growth = np.log(T.where(T > 0) / T.where(T > 0).shift(28)).shift(1)
    return (growth - (np.log(P) - np.log(P.shift(28))).reindex(columns=growth.columns)).reindex(index=P.index, columns=P.columns)


# ---------------------------------------------------------------------------- cluster 95: stable_flow
def stable_on(supply: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """This week's growth in stablecoin supply is above its 90-day median, a day late. New dollars arriving at the market."""
    g = np.log(supply / supply.shift(7))
    return (g > g.rolling(90, min_periods=60).median()).shift(1, fill_value=False).reindex(index).fillna(False).astype(bool)


def stable_weights(on: pd.Series, P: pd.DataFrame, delay: int = 0, coins=(BTC, ETH)) -> pd.DataFrame:
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for c in coins:
        w[c] = on.astype(float) / len(coins)
    return w.shift(delay).fillna(0.0)


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def sleeves() -> Dict[str, Sleeve]:
    P, Q, F = load_universe()
    dev, hold = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
    S, SV = spot_panels(list(P.columns), suffix="")
    SV = SV.reindex(index=P.index, columns=P.columns)
    sl = spot_led_signal(SV, Q).where(lambda x: x.notna())
    T = load_tvl(P.columns, P.index)
    tv = tvl_signal(T, P)
    sup = pd.read_parquet(STABLE_FILE)["supply"]
    on = stable_on(sup, P.index)
    tf = tf_load()
    dev_tf = tf_gap(tf["B"], tf["X"])
    ok_tf = tf_liquid(tf["VB"], tf["VX"]) & tf["B"].notna() & tf["X"].notna()
    fb = F.rename(columns=lambda c: c[:-4] if c.endswith("USDT") else c)
    s_tf = tf_sides(dev_tf, ok_tf)
    daily_b, daily_x = tf["B"].resample("1D").last(), tf["X"].resample("1D").last()
    rb, rx = daily_b.pct_change(fill_method=None).fillna(0.0), daily_x.pct_change(fill_method=None).fillna(0.0)
    fx_d = tf["FX"].resample("1D").sum()
    fb_d = fb.reindex(columns=rb.columns).reindex(rb.index).fillna(0.0)
    gap_f = (fx_d - fb_d).rolling(3, min_periods=3).mean() * 365
    gap_f = gap_f.where(fb.reindex(columns=rb.columns).reindex(rb.index).notna())
    ok_d = ok_tf.resample("1D").last().reindex(rb.index).fillna(False).astype(bool)
    pos_f = tff_positions(gap_f, ok_d)

    def noise(g, mask):
        return pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(mask)

    return {
        "spot_led": Sleeve("spot_led", lambda d, c: _sized(sl, P, Q, F, delay=d, cost_mult=c), lambda g: _sized(noise(g, sl.notna()), P, Q, F)[0], dev, hold, 365, False, 91),
        "tradfi_gap": Sleeve("tradfi_gap", lambda d, c: tf_book(s_tf, tf, fb, 1 + d, c), lambda g: tf_book(tf_sides(dev_tf, ok_tf, g), tf, fb)[0], TF_DEV, TF_HOLD, 365, False, 92),
        "tradfi_fund": Sleeve("tradfi_fund", lambda d, c: tff_book(pos_f, rb, rx, fb_d, fx_d, d, c), lambda g: tff_book(tff_positions(gap_f, ok_d, g), rb, rx, fb_d, fx_d)[0], TF_DEV, TF_HOLD, 365, False, 93),
        "tvl_gap": Sleeve("tvl_gap", lambda d, c: _sized(tv, P, Q, F, top=TVL_TOP, delay=d, cost_mult=c), lambda g: _sized(noise(g, tv.notna()), P, Q, F, top=TVL_TOP)[0], dev, hold, 365, False, 94),
        "stable_flow": Sleeve("stable_flow", lambda d, c: _net(stable_weights(on, P, d), P, Q, F, c), lambda g: _net(random_spells(stable_weights(on, P), g), P, Q, F)[0], dev, hold, 365, True, 95),
    }


def run(open_holdout: Optional[str] = None) -> None:
    if open_holdout in (None, "x_carry", "x_carry_all"):
        d = xc_load()
        for name, calm in (("x_carry", True), ("x_carry_all", False)):
            if open_holdout in (None, name):
                judge_xc(name, d, calm, open_holdout == name)
    if open_holdout in ("x_carry", "x_carry_all"):
        return
    all_ = sleeves()
    for name, s in all_.items():
        if open_holdout and name != open_holdout:
            continue
        ok = s.judge()
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            s.open_holdout()


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    x = a.parse_args()
    run(x.open_holdout)
