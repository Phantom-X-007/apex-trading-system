"""Trial clusters 99 to 112. Rules are in docs/HL_EDGE.md section 15, committed before any of this ran. Every weekly book here is split over all seven weekdays.

python -m apex.data.bvol                         the implied volatility index
python -m apex.hl_angles run [--only NAME ...]   development only
python -m apex.hl_angles run --open-holdout NAME opens the locked period, once, for a sleeve that passed development
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_quant as q
from . import hl_xyz as x
from .backtest.metrics import sharpe
from .broad import RISK_UNIT, eligible, load_universe
from .data.bvol import OUT as BVOL_DIR
from .data.cross import SPOT_DIR
from .hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP, TARGET_VOL, balanced, binance_funding, universe
from .hl_more import BTC, ETH, Sleeve, random_sides, random_spells, spike_weights
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net, anomaly_signals
from .hl_pool import rank_signal, stagger_weights
from .hl_search3 import extended_panel
from .portfolio import vol_target

OPENED = Path("reports/hl_angles_holdouts_opened.txt")
HL_DEV, HL_HOLD = ("2023-06-13", "2025-06-30"), ("2025-07-01", "2026-09-30")
VR_DEV, VR_HOLD = ("2023-06-13", "2025-06-30"), ("2025-07-01", "2026-09-30")
XYZ_DEV, XYZ_HOLD = ("2025-10-13", "2026-05-31"), ("2026-06-01", "2026-09-30")
WILD_RISE, WILD_DAYS = 0.30, 90
DEBUT_HOLD, DEBUT_MIN_USD = 14, 5e6
VRP_MEDIAN, VRP_MIN, RV_DAYS = 180, 90, 30
PROXY_NAMES = ("xyz:COIN", "xyz:MSTR", "xyz:HOOD", "xyz:CRCL")
PROXY_BETA, PROXY_MOVE, PROXY_Z, PROXY_HOLD, PROXY_PAIR = 60, 5, 1.5, 5, 0.20
STOCK_SIDE_BP, BTC_SIDE_BP = 10.0, 6.5
REV_DAYS, REV_TOP = 5, 30
FADE_MOVE, BN_MIN_USD = 0.01, 1e6       # weekend_fade's own move and volume filter
BN_SIDE_COST, XYZ_SIDE_COST = 16.0, 17.5    # a round: Binance 5 bp taker each side, 2 bp slippage each side and 2 more on the thin Sunday side. xyz as assumed in cluster 62's cost check
BN_FADE_T, BN_FADE_WEEKENDS = 1.5, 20
NOT_STOCKS = {"XYZ100", "SP500", "GOLD", "SILVER", "PLATINUM", "PALLADIUM", "COPPER", "ALUMINIUM", "URANIUM", "URNM", "CL", "BRENTOIL", "NATGAS", "TTF", "HO", "CORN", "WHEAT", "JPY", "EUR", "GBP", "KRW", "DXY", "VIX", "VOL",
              "KR200", "JP225", "H100", "NIFTY", "IBOV", "EWY", "EWJ", "EWT", "EWZ", "XLE", "SMH", "MAGS", "XBI", "TLT", "KORU", "SOXL", "SNXX", "BOT", "SHAZ", "STRC", "PURRDAT"}


# ------------------------------------------------------------------------------------- this venue's coins, all seven weekdays
def hl_weights(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], delay: int = 0, neutral: bool = False, top: int = 50) -> pd.DataFrame:
    """Top and bottom third of each date's largest on this venue, inverse volatility, a seventh rebalanced each weekday. neutral sizes the sides for no market beta."""
    P, V = D["P"], D["V"]
    elig = universe(V, top)[0]
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(sig.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    if neutral:
        beta = q.market_beta(P, elig).shift(1).clip(lower=0.1)
        up, down = w.clip(lower=0.0), w.clip(upper=0.0)
        bu, bd = (up * beta).sum(axis=1), (-down * beta).sum(axis=1)
        ok = (bu > 0) & (bd > 0)
        w = up.div(bu.where(ok), axis=0).add(down.div(bd.where(ok), axis=0), fill_value=0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    out = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in range(7)) / 7
    return out.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)


def hl_net(w: pd.DataFrame, D: Dict[str, pd.DataFrame], cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """xs_book's costs: this venue's taker and slippage, its funding paid on what is held."""
    P, V, F = D["P"], D["V"], D["F"]
    large = universe(V, 50)[1]
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    bp = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns) + PERP_TAKER_BP
    net = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - (change * bp * 1e-4 * cost_mult).sum(axis=1)
    live = held.abs().sum(axis=1) > 0
    return (net[live.idxmax():] if live.any() else net.iloc[:0]), int((change > 0).sum().sum())


def hl_book(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], delay: int = 0, cost_mult: float = 1.0, neutral: bool = False) -> Tuple[pd.Series, int]:
    raw, n = hl_net(hl_weights(sig, D, delay, neutral), D, cost_mult)
    return vol_target(raw, TARGET_VOL, 365), n


def not_wild(P: pd.DataFrame) -> pd.DataFrame:
    """Largest one-day close-to-close rise in 90 days under 30 %. Known at the close. A coin without 30 days of record is not cleared."""
    return P.pct_change(fill_method=None).rolling(WILD_DAYS, min_periods=30).max() < WILD_RISE


def hl_library(D: Dict[str, pd.DataFrame], funding7: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    P = D["P"]
    a = anomaly_signals(P, btc="BTC")
    lib = {"low_vol": a["low_vol"], "lottery": a["lottery"], "resid_mom": a["resid_mom"], "reversal": -(np.log(P) - np.log(P.shift(7))),
           "statarb": -q.s_scores(P, universe(D["V"], 50)[0].fillna(False))}
    elig = universe(D["V"], 50)[0]
    pool = sum(rank_signal(s, elig) for s in [*lib.values(), funding7]) / (len(lib) + 1)
    return {**lib, "pool": pool.where(elig)}


# ------------------------------------------------------------------------------------- cluster 108: spot_debut
def first_spot_days(index: pd.DatetimeIndex, columns, root: Path = SPOT_DIR, first_file_day: str = "2021-06-02") -> pd.DataFrame:
    """The first day of each coin's Binance spot market with enough volume to trade around. A coin already there when the file starts is not a debut."""
    out = pd.DataFrame(False, index=index, columns=columns)
    for c in columns:
        p = Path(root) / f"{c}.parquet"
        if not p.exists():
            continue
        d = pd.read_parquet(p)
        if not len(d) or d.index[0] <= pd.Timestamp(first_file_day):
            continue
        if d.index[0] in out.index and d["qvol"].iloc[0] >= DEBUT_MIN_USD:
            out.at[d.index[0], c] = True
    return out


def debut_sides(first: pd.DataFrame, P: pd.DataFrame, btc: str = BTC) -> pd.DataFrame:
    """Short the perp at the close of the first spot day. It needs a perp that was already trading the day before."""
    s = (first & P.notna() & P.shift(1).notna()).astype(float) * -1.0
    if btc in s:
        s[btc] = 0.0
    return s


# ------------------------------------------------------------------------------------- cluster 109: vrp_timing
def vrp_value(iv: pd.Series, price: pd.Series) -> pd.Series:
    """Implied volatility less 30-day realised, both in percent a year."""
    rv = np.log(price).diff().rolling(RV_DAYS, min_periods=RV_DAYS).std() * np.sqrt(365) * 100
    return iv.reindex(price.index) - rv


def vrp_on(iv: pd.Series, price: pd.Series) -> pd.Series:
    """The premium above its own 180-day median up to the day before. A high premium is fear being paid for."""
    vrp = vrp_value(iv, price)
    return (vrp > vrp.rolling(VRP_MEDIAN, min_periods=VRP_MIN).median().shift(1)).fillna(False)


def vrp_weights(on: Dict[str, pd.Series], P: pd.DataFrame, delay: int = 0) -> pd.DataFrame:
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for c, s in on.items():
        w[c] = s.reindex(P.index).fillna(False).astype(float) / len(on)
    return w.shift(delay).fillna(0.0)


# ------------------------------------------------------------------------------------- cluster 110: proxy_gap
def proxy_scores(stock: pd.DataFrame, btc: pd.Series) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Each stock's five-day move not explained by BTC, in its own usual size. Beta and spread end the day before the move's last day."""
    r, b = np.log(stock).diff(), np.log(btc).diff().reindex(stock.index)
    beta = r.rolling(PROXY_BETA, min_periods=30).cov(b).div(b.rolling(PROXY_BETA, min_periods=30).var(), axis=0).shift(1).clip(0.0, 3.0)
    resid = r.sub(beta.mul(b, axis=0))
    z = resid.rolling(PROXY_MOVE).sum() / (resid.rolling(PROXY_BETA, min_periods=30).std().shift(1) * np.sqrt(PROXY_MOVE))
    return z, beta


def proxy_sides(z: pd.DataFrame, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """Against the move, for five days. A new signal in the other direction replaces it. rng takes a random side, as the control."""
    new = (-np.sign(z)).where(z.abs() >= PROXY_Z)
    if rng is not None:
        new = new.where(new.isna(), pd.DataFrame(rng.choice([-1.0, 1.0], z.shape), index=z.index, columns=z.columns))
    return new.ffill(limit=PROXY_HOLD - 1).fillna(0.0)


def proxy_book(sides: pd.DataFrame, beta: pd.DataFrame, stock: pd.DataFrame, btc: pd.Series, fs: pd.DataFrame, fb: pd.Series, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    w = sides.shift(delay).fillna(0.0) * PROXY_PAIR
    hedge = -(w * beta.fillna(1.0)).sum(axis=1)
    held, hb = w.shift(1).fillna(0.0), hedge.shift(1).fillna(0.0)
    net = (held * (stock.pct_change(fill_method=None).fillna(0.0) - fs.reindex_like(held).fillna(0.0))).sum(axis=1) + hb * (btc.pct_change(fill_method=None).reindex(w.index).fillna(0.0) - fb.reindex(w.index).fillna(0.0))
    cost = (w.diff().abs().fillna(0.0).sum(axis=1) * STOCK_SIDE_BP + hedge.diff().abs().fillna(0.0) * BTC_SIDE_BP) * 1e-4 * cost_mult
    return net - cost, int((w.diff().abs().fillna(0.0) > 0).sum().sum())


# ------------------------------------------------------------------------------------- cluster 111: xyz_reversal
def stock_columns(cols) -> list:
    return [c for c in cols if str(c).startswith("xyz:") and str(c).split(":")[1] not in NOT_STOCKS]


def rev_weights(P: pd.DataFrame, Q: pd.DataFrame, delay: int = 0, sig: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Long the worst five-day return and short the best among the 30 largest stocks, a seventh rebalanced each weekday."""
    s = -(np.log(P) - np.log(P.shift(REV_DAYS))) if sig is None else sig
    liq = Q.rolling(30, min_periods=10).median().shift(1)
    elig = liq.rank(axis=1, ascending=False) <= REV_TOP
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    dvol = dvol.where(dvol > 0)
    w = (balanced(s.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    out = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in range(7)) / 7
    return out.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)


def rev_book(w: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    raw = (held * (P.pct_change(fill_method=None).fillna(0.0) - F.reindex_like(held).fillna(0.0))).sum(axis=1) - (change * STOCK_SIDE_BP * 1e-4 * cost_mult).sum(axis=1)
    return vol_target(raw, TARGET_VOL, 365), int((change > 0).sum().sum())


# ------------------------------------------------------------------------------------- cluster 112: bn_fade
def cross_fade(signal: pd.DataFrame, pay: pd.DataFrame, liquid: pd.DataFrame, vol: pd.DataFrame, cost_bp: float, rng: Optional[np.random.Generator] = None, late: bool = False, cost_mult: float = 1.0) -> pd.Series:
    """weekend_fade's rule: the move from Saturday 00:00 to Sunday 20:00 on `signal`, at 1 % or more, against it on `pay` from Sunday 20:00 to Monday 04:00, inverse volatility. Stamps are each 4h bar's open. late enters a bar after."""
    h = pd.Timedelta(hours=1)
    rows = {}
    for s in pd.date_range(signal.index[0].floor("D"), signal.index[-1].floor("D"), freq="W-SUN"):
        ref, info, entry, out = s - 28 * h, s + 16 * h, s + (20 if late else 16) * h, s + 24 * h
        fri = s - pd.Timedelta(days=2)
        if not all(t in signal.index and t in pay.index for t in (ref, info, entry, out)) or fri not in liquid.index:
            continue
        move = np.log(signal.loc[info] / signal.loc[ref])
        go = move.abs().ge(FADE_MOVE) & liquid.loc[fri].fillna(False) & vol.loc[fri].gt(0) & pay.loc[entry].notna() & pay.loc[out].notna()
        if not go.any():
            continue
        names = go[go].index
        side = pd.Series(rng.choice([-1.0, 1.0], len(names)), index=names) if rng is not None else -np.sign(move[names])
        w = 1 / vol.loc[fri, names]
        w = w / w.sum()
        rows[s + pd.Timedelta(days=1)] = float((w * (side * (pay.loc[out, names] / pay.loc[entry, names] - 1) - cost_bp * 1e-4 * cost_mult)).sum())
    return pd.Series(rows, dtype=float).sort_index()


def weekend_t(r: pd.Series) -> float:
    return float(r.mean() / (r.std() / np.sqrt(len(r)))) if len(r) > 1 and r.std() > 0 else 0.0


def passes_bn_fade(mean: float, t: float, late: float, double: float, control_mean: float, weekends: int) -> bool:
    return mean > 0 and t >= BN_FADE_T and late > 0 and double > 0 and control_mean <= 0 and weekends >= BN_FADE_WEEKENDS


def run_bn_fade() -> bool:
    from .hl_cross import tf_load, tf_liquid
    tf = tf_load()
    B, X = tf["B"], tf["X"]
    both = B.notna() & X.notna()
    bv = tf["VB"].resample("1D").sum(min_count=1)
    liquid = bv.rolling(30, min_periods=7).median().shift(1).ge(BN_MIN_USD)
    vol = np.log(B.resample("1D").last()).diff().rolling(30, min_periods=10).std()
    r = cross_fade(B, B, liquid, vol, BN_SIDE_COST)
    late, double = cross_fade(B, B, liquid, vol, BN_SIDE_COST, late=True), cross_fade(B, B, liquid, vol, BN_SIDE_COST, cost_mult=2.0)
    g = np.random.default_rng(112)
    control = [cross_fade(B, B, liquid, vol, BN_SIDE_COST, rng=g).mean() for _ in range(200)]
    t = weekend_t(r)
    ok = passes_bn_fade(float(r.mean()), t, float(late.mean()), float(double.mean()), float(np.mean(control)), len(r))
    print(f"bn_fade {r.index[0].date()} to {r.index[-1].date()}: {len(r)} weekends, {int(both.iloc[-200].sum())} markets on both venues at the end, mean {r.mean():+.3%} a weekend, t {t:.2f}, total {(1 + r).prod() - 1:+.2%}, late mean {late.mean():+.3%}, double cost mean {double.mean():+.3%}, random side mean {np.mean(control):+.3%} sd {np.std(control):.3%}, best of 200 {np.max(control):+.3%}, share of weekends up {(r > 0).mean():.0%}. {'REPLICATES' if ok else 'does not replicate'}", flush=True)
    xr = cross_fade(X, X, liquid, vol, XYZ_SIDE_COST)
    j = pd.concat({"binance": r, "xyz": xr}, axis=1).dropna()
    print(f"{'':8s}xyz, same markets, weekends and rule, {XYZ_SIDE_COST:.1f} bp a round: mean {xr.mean():+.3%}, t {weekend_t(xr):.2f}. Correlation by weekend with Binance {j.corr().iloc[0, 1]:+.2f} over {len(j)}", flush=True)
    print(f"{'':8s}Signal read on xyz and earned on Binance: mean {cross_fade(X, B, liquid, vol, BN_SIDE_COST).mean():+.3%}. Signal read on Binance and earned on xyz: mean {cross_fade(B, X, liquid, vol, XYZ_SIDE_COST).mean():+.3%}", flush=True)
    return ok


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def sleeves() -> Tuple[Dict[str, Sleeve], Dict[str, Tuple[float, float]]]:
    D = extended_panel(HL_HOLD[1])
    P, cols = D["P"], list(D["P"].columns)
    fund7 = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    lib = hl_library(D, fund7)
    wild = not_wild(P)
    PB, QB, FB = load_universe()
    fund_b = -FB.rolling(7, min_periods=5).sum()
    wild_b = not_wild(PB)
    sides = debut_sides(first_spot_days(PB.index, PB.columns), PB)
    elig_b = eligible(PB, QB, 100)[0]
    on = {}
    for c, s in ((BTC, "BTC"), (ETH, "ETH")):
        on[c] = vrp_on(pd.read_parquet(Path(BVOL_DIR) / f"{s}.parquet")["iv"], PB[c].dropna())
    d = x.load()
    Px, Qx, Fx = d["P"], d["Q"], d["F"]
    btc_hl = pd.read_parquet("data/hl/d1/BTC.parquet")["c"].reindex(Px.index)
    fb_hl = D["F"]["BTC"].reindex(Px.index).fillna(0.0)
    names = [c for c in PROXY_NAMES if c in Px]
    z, beta = proxy_scores(Px[names], btc_hl)
    stocks = stock_columns(Px.columns)
    Ps, Qs, Fs = Px[stocks], Qx[stocks], Fx[stocks]

    def noise_hl(g, neutral=False):
        return hl_book(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D, neutral=neutral)[0]

    out: Dict[str, Sleeve] = {}
    for i, name in enumerate(("low_vol", "lottery", "resid_mom", "reversal", "statarb", "pool")):
        s = lib[name]
        out[f"hl_{name}"] = Sleeve(f"hl_{name}", lambda dl, c, s=s: hl_book(s, D, dl, c), noise_hl, HL_DEV, HL_HOLD, 365, False, 99 + i)
    out["carry_beta0"] = Sleeve("carry_beta0", lambda dl, c: hl_book(fund7, D, dl, c, neutral=True), lambda g: noise_hl(g, True), HL_DEV, HL_HOLD, 365, False, 105)
    calm = fund7.where(wild)
    out["carry_calm"] = Sleeve("carry_calm", lambda dl, c: hl_book(calm, D, dl, c), noise_hl, HL_DEV, HL_HOLD, 365, False, 106)

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    calm_b = fund_b.where(wild_b)
    out["binance_calm"] = Sleeve("binance_calm", lambda dl, c: bn(stagger_weights(calm_b, PB, QB, dl), c), lambda g: bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(PB.notna()), PB, QB))[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 107)
    debut_w = lambda s, dl=0: spike_weights(s, PB, dl, hold=DEBUT_HOLD)
    out["spot_debut"] = Sleeve("spot_debut", lambda dl, c: _net(debut_w(sides, dl), PB, QB, FB, c), lambda g: _net(debut_w(random_sides(sides, elig_b, g)), PB, QB, FB)[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 108)
    vw = vrp_weights(on, PB)
    out["vrp_timing"] = Sleeve("vrp_timing", lambda dl, c: _net(vrp_weights(on, PB, dl), PB, QB, FB, c), lambda g: _net(random_spells(vw, g), PB, QB, FB)[0], VR_DEV, VR_HOLD, 365, True, 109)
    s0 = proxy_sides(z)
    out["proxy_gap"] = Sleeve("proxy_gap", lambda dl, c: proxy_book(s0, beta, Px[names], btc_hl, Fx[names], fb_hl, dl, c), lambda g: proxy_book(proxy_sides(z, g), beta, Px[names], btc_hl, Fx[names], fb_hl)[0], XYZ_DEV, XYZ_HOLD, 365, False, 110)
    out["xyz_reversal"] = Sleeve("xyz_reversal", lambda dl, c: rev_book(rev_weights(Ps, Qs, dl), Ps, Fs, c), lambda g: rev_book(rev_weights(Ps, Qs, sig=pd.DataFrame(g.standard_normal(Ps.shape), index=Ps.index, columns=Ps.columns).where(Ps.notna())), Ps, Fs)[0], XYZ_DEV, XYZ_HOLD, 365, False, 111)
    plain = hl_book(fund7, D)[0]
    bars = {"carry_beta0": plain, "carry_calm": plain, "binance_calm": bn(stagger_weights(fund_b, PB, QB))[0]}
    return out, bars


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
    a.add_argument("cmd", choices=["run", "bn_fade"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    if v.cmd == "bn_fade":
        run_bn_fade()
    else:
        run(v.open_holdout, v.only)
