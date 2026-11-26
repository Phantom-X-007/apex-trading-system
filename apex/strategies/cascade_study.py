"""Liquidation cascades and forced flow: pure study maths (Study 2, docs/pending/inefficiency_liquidation_cascades.md).

Why. Liquidations are forced market orders. If forced flow overshoots, a resting limit order k ATRs beyond the price is paid for the
liquidity it supplies; if cascades continue (C244's finding on hourly bars), the same order is run over. This module detects cascades
causally on a 1-second grid, measures what follows, and replays resting limits with a conservative queue: a limit fills only from
prints strictly through it, after it is live, at its own price, never at the triggering print's millisecond.

Conventions
  time      exchange epoch ms; the 1 s grid is labelled by the second's END: value at second s = last print with time < (s + 1) * 1000.
  r60       ln P(s) - ln P(s - 60); sigma60 = sd of non-overlapping 60 s returns over the trailing 24 h ending at s - 60 (>= 12 h).
  volume    notional (px x size) in the quote currency; V60 = notional in (s - 60, s]; Vmed = median 60 s notional, trailing 24 h.
  event     |r60| >= z sigma60 and V60 >= m Vmed, direction D = sign(r60); coin blocked 30 min after an event.
  forward   fr_h = D ln(P(t_d + h) / P(t_d)), t_d = event second's end + latency. Negative = reversion.
  LP        a buy at P_ref e^(-k A), a sell at P_ref e^(+k A); A = mean 1-minute ln(high / low) over the trailing 60 minutes.
No I/O here.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

S = 1000
BLOCK_S = 1800
HORIZONS_S = (10, 60, 300, 1800)
Z_GRID = (5.0, 8.0)
M_GRID = (5.0, 10.0)
K_GRID = (3.0, 6.0, 10.0)
H_GRID_S = (60, 300, 1800)
MODES = ("always", "armed")
REPEG_S = 10
ARM_S = 300
ORDER_USD = 10_000.0


@dataclass(frozen=True)
class LPFees:
    name: str
    maker: float
    taker: float


HL_BASE = LPFees("BASE", 1.5e-4, 4.5e-4)
HL_PROD = LPFees("PRODUCTION", 0.34e-4, 2.55e-4)
BN_BASE = LPFees("BASE", 2.0e-4, 5.0e-4)
BN_PROD = LPFees("PRODUCTION", 1.0e-4, 3.0e-4)


def extra_slip(coin: str) -> float:
    return 1e-4 if coin in ("BTC", "ETH") else 3e-4


# ------------------------------------------------------------------ 1 s grid
def second_grid(trade_ms: np.ndarray, px: np.ndarray, ntl: np.ndarray, recorded_hours: Iterable[pd.Timestamp]) -> pd.DataFrame:
    """Per-second frame over the recorded hours only (gaps stay gaps): close (last print, forward-filled inside a segment), ntl, lo, hi.
    Index: second number (epoch s), labelled by the second's end: second s holds prints with time in [(s-1)*1000, s*1000)."""
    hrs = pd.DatetimeIndex(sorted(set(recorded_hours)))
    if not len(hrs):
        return pd.DataFrame(columns=["close", "ntl", "lo", "hi", "seg"])
    h0 = (hrs.asi8 // 10 ** 9).astype("int64")
    secs = (h0[:, None] + np.arange(1, 3601)[None, :]).ravel()            # second s covers [s-1, s)
    seg_id = np.cumsum(np.concatenate([[1], np.diff(h0) != 3600]))
    seg = np.repeat(seg_id, 3600)
    t = np.asarray(trade_ms, dtype="int64")
    lab = t // S + 1
    keep = np.isin(lab, secs)
    lab, p, n = lab[keep], np.asarray(px, float)[keep], np.asarray(ntl, float)[keep]
    df = pd.DataFrame({"lab": lab, "px": p, "ntl": n})
    g = df.groupby("lab", sort=True)
    agg = pd.DataFrame({"last": g["px"].last(), "ntl": g["ntl"].sum(), "lo": g["px"].min(), "hi": g["px"].max()})
    out = agg.reindex(secs)
    out["seg"] = seg
    out["close"] = out.groupby("seg")["last"].ffill()
    out["ntl"] = out["ntl"].fillna(0.0)
    return out.drop(columns=["last"])


def minute_stats(grid: pd.DataFrame, window: str = "24h", min_minutes: int = 720) -> pd.DataFrame:
    """Per-minute: 60 s log return and notional at each minute boundary, and their trailing-24h sd / median (known at that boundary)."""
    g = grid[(grid.index % 60) == 0]
    lc = np.log(g["close"])
    same = g["seg"].eq(g["seg"].shift(1)) & (g.index.to_series().diff() == 60).to_numpy()
    r = (lc - lc.shift(1)).where(same)
    v = grid["ntl"].groupby(np.ceil(grid.index / 60).astype("int64") * 60).sum().reindex(g.index)
    v = v.where(g["close"].notna())
    ti = pd.to_datetime(g.index, unit="s")
    sd = pd.Series(r.to_numpy(), index=ti).rolling(window, min_periods=min_minutes).std().to_numpy()
    md = pd.Series(v.to_numpy(), index=ti).rolling(window, min_periods=min_minutes).median().to_numpy()
    return pd.DataFrame({"r60": r.to_numpy(), "v60": v.to_numpy(), "sd": sd, "vmed": md}, index=g.index)


def signal_frame(grid: pd.DataFrame) -> pd.DataFrame:
    """r60, V60 per second, and sigma60 / Vmed known at s - 60 (the last minute boundary at or before s - 60)."""
    c = grid["close"].to_numpy(float)
    seg = grid["seg"].to_numpy()
    n = len(grid)
    r60 = np.full(n, np.nan)
    ok = np.zeros(n, bool)
    ok[60:] = seg[60:] == seg[:-60]
    r60[60:] = np.where(ok[60:], np.log(c[60:]) - np.log(c[:-60]), np.nan)
    v = grid["ntl"].to_numpy(float)
    cs = np.concatenate([[0.0], np.cumsum(v)])
    v60 = np.full(n, np.nan)
    v60[60:] = np.where(ok[60:], cs[61:] - cs[1:n - 59], np.nan)
    ms = minute_stats(grid)
    idx = grid.index.to_numpy("int64")
    ref = ((idx - 60) // 60) * 60
    j = np.searchsorted(ms.index.to_numpy("int64"), ref, "right") - 1
    sd = np.where(j >= 0, ms["sd"].to_numpy()[np.maximum(j, 0)], np.nan)
    md = np.where(j >= 0, ms["vmed"].to_numpy()[np.maximum(j, 0)], np.nan)
    stale = (j < 0) | (ms.index.to_numpy("int64")[np.maximum(j, 0)] != ref)
    sd[stale] = np.nan
    md[stale] = np.nan
    return pd.DataFrame({"close": c, "r60": r60, "v60": v60, "sd": sd, "vmed": md, "seg": seg}, index=grid.index)


def dedupe(times: np.ndarray, block_s: int = BLOCK_S) -> np.ndarray:
    out, last = [], -10 ** 18
    for t in np.asarray(times, dtype="int64"):
        if t >= last + block_s:
            out.append(t)
            last = t
    return np.asarray(out, dtype="int64")


def detect_events(sig: pd.DataFrame, z: float, m: float, block_s: int = BLOCK_S) -> pd.DataFrame:
    hit = (np.abs(sig["r60"]) >= z * sig["sd"]) & (sig["v60"] >= m * sig["vmed"]) & (sig["sd"] > 0)
    t = dedupe(sig.index[hit.fillna(False).to_numpy()].to_numpy("int64"), block_s)
    e = sig.loc[t, ["r60", "v60", "sd", "vmed", "close"]].copy()
    e["D"] = np.sign(e["r60"])
    e["zscore"] = e["r60"].abs() / e["sd"]
    e["vratio"] = e["v60"] / e["vmed"]
    return e


def move_no_volume(sig: pd.DataFrame, z: float, block_s: int = BLOCK_S) -> pd.DataFrame:
    """Control C2: the same size move on ordinary volume (V60 < 2 Vmed)."""
    hit = (np.abs(sig["r60"]) >= z * sig["sd"]) & (sig["v60"] < 2.0 * sig["vmed"]) & (sig["sd"] > 0)
    t = dedupe(sig.index[hit.fillna(False).to_numpy()].to_numpy("int64"), block_s)
    e = sig.loc[t, ["r60", "close"]].copy()
    e["D"] = np.sign(e["r60"])
    return e


def realised_vol_30m(sig: pd.DataFrame) -> pd.Series:
    """Sum of squared 10 s log returns over the 30 minutes ending at s - 60 (the pre-event volatility used to match controls)."""
    c = np.log(sig["close"].to_numpy(float))
    seg = sig["seg"].to_numpy()
    n = len(c)
    r2 = np.zeros(n)
    ok = np.zeros(n, bool)
    ok[10:] = (seg[10:] == seg[:-10]) & np.isfinite(c[10:]) & np.isfinite(c[:-10])
    r2[10:] = np.where(ok[10:], (c[10:] - c[:-10]) ** 2, 0.0)
    on10 = (sig.index.to_numpy("int64") % 10) == 0
    x = np.where(on10, r2, 0.0)
    cnt = np.where(on10 & ok, 1.0, 0.0)
    cs, cc = np.concatenate([[0.0], np.cumsum(x)]), np.concatenate([[0.0], np.cumsum(cnt)])
    rv = np.full(n, np.nan)
    lo, hi = np.arange(n) - 60 - 1800, np.arange(n) - 60
    good = lo >= 0
    rv[good] = cs[hi[good] + 1] - cs[lo[good] + 1]
    full = np.zeros(n, bool)
    full[good] = (cc[hi[good] + 1] - cc[lo[good] + 1]) >= 150           # >= 150 of the 180 10 s returns observed
    rv[~full] = np.nan
    return pd.Series(rv, index=sig.index)


def matched_controls(sig: pd.DataFrame, events: pd.DataFrame, rv: pd.Series, per_event: int = 20, window_s: int = 12 * 3600,
                     gap_s: int = 1800, seed: int = 0) -> pd.DataFrame:
    """C1: per event, random seconds on the same coin within +/- window_s, at least gap_s from any event, whose rv is in the event's
    quintile (quintiles over the coin's whole sample: a control, never a signal), signed by their own r60."""
    rng = np.random.default_rng(seed)
    valid = rv.notna() & sig["r60"].notna() & (sig["r60"] != 0)
    q = pd.qcut(rv[valid], 5, labels=False, duplicates="drop")
    qq = pd.Series(np.nan, index=sig.index)
    qq[q.index] = q.to_numpy()
    et = events.index.to_numpy("int64")
    idx = sig.index.to_numpy("int64")
    far = np.ones(len(idx), bool)
    for t in et:
        a, b = np.searchsorted(idx, t - gap_s), np.searchsorted(idx, t + gap_s)
        far[a:b] = False
    rows = []
    for t in et:
        if t not in qq.index or not np.isfinite(qq.get(t, np.nan)):
            # the event's own pre-window may be incomplete; match on the nearest valid rv just before it
            k = np.searchsorted(idx, t) - 1
            while k >= 0 and not np.isfinite(qq.iloc[k]) and idx[k] > t - 600:
                k -= 1
            if k < 0 or not np.isfinite(qq.iloc[k]):
                continue
            qe = qq.iloc[k]
        else:
            qe = qq[t]
        a, b = np.searchsorted(idx, t - window_s), np.searchsorted(idx, t + window_s)
        pool = np.flatnonzero(far[a:b] & (qq.to_numpy()[a:b] == qe)) + a
        if not len(pool):
            continue
        pick = rng.choice(pool, size=min(per_event, len(pool)), replace=False)
        for i in pick:
            rows.append((idx[i], t, float(np.sign(sig["r60"].iloc[i]))))
    return pd.DataFrame(rows, columns=["t", "event", "D"]).set_index("t") if rows else pd.DataFrame(columns=["event", "D"])


# ------------------------------------------------------------------ forward returns
def price_at(times_ms: np.ndarray, px: np.ndarray, q_ms: np.ndarray, max_age_ms: int = 30_000) -> np.ndarray:
    """Last price with time <= q (never later); NaN if older than max_age_ms."""
    t = np.asarray(times_ms, dtype="int64")
    q = np.asarray(q_ms, dtype="int64")
    i = np.searchsorted(t, q, "right") - 1
    out = np.full(len(q), np.nan)
    ok = i >= 0
    ok[ok] &= (q[ok] - t[i[ok]]) <= max_age_ms
    out[ok] = np.asarray(px, float)[i[ok]]
    return out


def forward_returns(ev_sec: np.ndarray, D: np.ndarray, ref_ms: np.ndarray, ref_px: np.ndarray, latency_ms: int = 250,
                    horizons_s: Sequence[int] = HORIZONS_S, max_age_ms: int = 30_000) -> pd.DataFrame:
    td = np.asarray(ev_sec, dtype="int64") * S + latency_ms
    p0 = price_at(ref_ms, ref_px, td, max_age_ms)
    out = {}
    for h in horizons_s:
        p1 = price_at(ref_ms, ref_px, td + h * S, max_age_ms)
        out[f"fr_{h}s"] = np.asarray(D, float) * (np.log(p1) - np.log(p0))
    return pd.DataFrame(out, index=np.asarray(ev_sec, dtype="int64"))


def day_t(values: pd.Series, times_s: np.ndarray) -> Dict[str, float]:
    """Mean (bp) and t across UTC days of the per-day mean (days are the clustering unit)."""
    v = pd.Series(np.asarray(values, float), index=pd.to_datetime(np.asarray(times_s, dtype="int64"), unit="s").floor("D"))
    v = v.dropna()
    if not len(v):
        return {"n": 0, "days": 0, "mean_bp": float("nan"), "t_days": float("nan")}
    g = v.groupby(level=0).mean()
    sd = g.std(ddof=1)
    t = float(g.mean() / (sd / math.sqrt(len(g)))) if len(g) > 1 and sd > 0 else float("nan")
    return {"n": int(len(v)), "days": int(len(g)), "mean_bp": float(v.mean() * 1e4), "median_bp": float(v.median() * 1e4),
            "t_days": t}


# ------------------------------------------------------------------ depth
def depth_series(book: pd.DataFrame, bands_bp: Sequence[float] = (10, 25, 50)) -> pd.DataFrame:
    """Per book snapshot: mid and notional within each band on the bid and ask side. book: time, side (B/A), level, px, sz."""
    b = book[book["side"] == "B"]
    a = book[book["side"] == "A"]
    bb = b[b["level"] == 0].groupby("time")["px"].first()
    ba = a[a["level"] == 0].groupby("time")["px"].first()
    mid = ((bb + ba) / 2).dropna()
    out = pd.DataFrame({"mid": mid})
    bk = book[book["time"].isin(mid.index)].copy()
    bk["mid"] = bk["time"].map(mid)
    bk["ntl"] = bk["px"] * bk["sz"]
    bk["dist_bp"] = (bk["px"] / bk["mid"] - 1).abs() * 1e4
    for band in bands_bp:
        w = bk[bk["dist_bp"] <= band]
        out[f"bid_{int(band)}"] = w[w["side"] == "B"].groupby("time")["ntl"].sum().reindex(out.index, fill_value=0.0)
        out[f"ask_{int(band)}"] = w[w["side"] == "A"].groupby("time")["ntl"].sum().reindex(out.index, fill_value=0.0)
    return out


def depth_recovery(depth: pd.DataFrame, ev_sec: np.ndarray, D: np.ndarray, band: int = 25,
                   offsets_s: Sequence[int] = (0, 10, 30, 60, 300, 1800)) -> pd.DataFrame:
    """Hit-side depth (bids for a down move, asks for an up move) at each offset over its median in [t-10 min, t-1 min], and the
    seconds until it is back to 80 % of that baseline (NaN if not within 30 min)."""
    t = depth.index.to_numpy("int64")
    rows = []
    for e, d in zip(np.asarray(ev_sec, dtype="int64") * S, np.asarray(D, float)):
        col = f"bid_{band}" if d < 0 else f"ask_{band}"
        v = depth[col].to_numpy(float)
        a, b = np.searchsorted(t, e - 600_000), np.searchsorted(t, e - 60_000)
        if b - a < 10:
            continue
        base = float(np.median(v[a:b]))
        if base <= 0:
            continue
        r = {"t": e // S, "base": base}
        for o in offsets_s:
            i = np.searchsorted(t, e + o * S, "right") - 1
            r[f"r_{o}s"] = v[i] / base if i >= 0 and (e + o * S - t[i]) <= 45_000 else np.nan   # book snapshots ~30 s apart
        j0 = np.searchsorted(t, e, "left")
        j1 = np.searchsorted(t, e + 1_800_000, "right")
        low = np.flatnonzero(v[j0:j1] < 0.8 * base)
        if not len(low):
            r["rec80_s"] = 0.0
        else:
            k = low[0] + j0
            after = np.flatnonzero(v[k:j1] >= 0.8 * base)
            r["rec80_s"] = (t[k + after[0]] - e) / S if len(after) else np.nan
        rows.append(r)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ resting limits (H3)
def atr_series(grid: pd.DataFrame, lookback_min: int = 60, min_bars: int = 30) -> pd.Series:
    """A known at each minute boundary: mean 1-minute ln(hi/lo) over the trailing lookback (minutes with prints only)."""
    minute = np.ceil(grid.index.to_numpy("int64") / 60).astype("int64") * 60
    hi = pd.Series(grid["hi"].to_numpy(float)).groupby(minute).max()
    lo = pd.Series(grid["lo"].to_numpy(float)).groupby(minute).min()
    rng = np.log(hi / lo)
    ti = pd.to_datetime(rng.index, unit="s")
    a = pd.Series(rng.to_numpy(), index=ti).rolling(f"{lookback_min}min", min_periods=min_bars).mean()
    return pd.Series(a.to_numpy(), index=rng.index)


@dataclass
class LPConfig:
    k: float
    hold_s: int
    mode: str
    latency_ms: int = 250
    repeg_s: int = REPEG_S
    order_usd: float = ORDER_USD
    arm_s: int = ARM_S


def lp_orders(mid_ms: np.ndarray, mid_px: np.ndarray, atr: pd.Series, repeg_sec: np.ndarray, cfg: LPConfig,
              arm: Optional[Tuple[np.ndarray, np.ndarray]] = None) -> pd.DataFrame:
    """Order intervals: one per re-peg second and side. live = [tau + L, tau + repeg + L). P_ref = last mid at or before tau (<= 30 s
    old), A = ATR at the last minute boundary at or before tau. Armed: only within arm_s after an event, only against its direction."""
    tau = np.asarray(repeg_sec, dtype="int64")
    pref = price_at(mid_ms, mid_px, tau * S, 30_000)
    ai = np.searchsorted(atr.index.to_numpy("int64"), tau, "right") - 1
    A = np.where(ai >= 0, atr.to_numpy(float)[np.maximum(ai, 0)], np.nan)
    buy_on = np.ones(len(tau), bool)
    sell_on = np.ones(len(tau), bool)
    if cfg.mode == "armed":
        buy_on[:] = False
        sell_on[:] = False
        if arm is not None and len(arm[0]):
            et, ed = np.asarray(arm[0], dtype="int64"), np.asarray(arm[1], float)
            j = np.searchsorted(et, tau, "right") - 1
            inwin = (j >= 0) & ((tau - et[np.maximum(j, 0)]) <= cfg.arm_s) & ((tau - et[np.maximum(j, 0)]) >= 0)
            dj = np.where(j >= 0, ed[np.maximum(j, 0)], 0.0)
            buy_on = inwin & (dj < 0)
            sell_on = inwin & (dj > 0)
    ok = np.isfinite(pref) & np.isfinite(A) & (A > 0)
    live0 = tau * S + cfg.latency_ms
    live1 = live0 + cfg.repeg_s * S
    rows = []
    for side, on, sgn in (("buy", buy_on, -1.0), ("sell", sell_on, 1.0)):
        m = ok & on
        rows.append(pd.DataFrame({"side": side, "tau": tau[m], "live0": live0[m], "live1": live1[m],
                                  "limit": pref[m] * np.exp(sgn * cfg.k * A[m])}))
    return pd.concat(rows, ignore_index=True)


def queue_fills(orders: pd.DataFrame, trade_ms: np.ndarray, trade_px: np.ndarray, trade_ntl: np.ndarray, order_usd: float) -> pd.DataFrame:
    """Conservative queue: an order fills only from prints strictly through its limit with time in [live0, live1). Fraction =
    min(1, through notional / order size); fill time = the print at which the order is complete (or the last through print).
    Orders of one side never overlap in time (live windows tile), so each print is matched to at most one order per side."""
    t = np.asarray(trade_ms, dtype="int64")
    p = np.asarray(trade_px, float)
    v = np.asarray(trade_ntl, float)
    out = []
    for side in ("buy", "sell"):
        o = orders[orders["side"] == side].sort_values("live0", kind="mergesort")
        if not len(o):
            continue
        l0 = o["live0"].to_numpy("int64")
        l1 = o["live1"].to_numpy("int64")
        j = np.searchsorted(l0, t, "right") - 1
        inn = (j >= 0) & (t < l1[np.maximum(j, 0)])
        lim = o["limit"].to_numpy(float)
        thr = np.zeros(len(t), bool)
        thr[inn] = (p[inn] < lim[j[inn]]) if side == "buy" else (p[inn] > lim[j[inn]])
        if not thr.any():
            continue
        tj, tt, tv = j[thr], t[thr], v[thr]
        df = pd.DataFrame({"o": tj, "t": tt, "v": tv})
        df["cum"] = df.groupby("o")["v"].cumsum()
        full = df[df["cum"] >= order_usd].groupby("o")["t"].first()
        last = df.groupby("o").agg(t_last=("t", "last"), cum=("cum", "last"))
        res = last.join(full.rename("t_full"))
        res["frac"] = np.minimum(1.0, res["cum"] / order_usd)
        res["t_fill"] = res["t_full"].fillna(res["t_last"]).astype("int64")
        oo = o.iloc[res.index.to_numpy()]
        out.append(pd.DataFrame({"side": side, "tau": oo["tau"].to_numpy(), "limit": oo["limit"].to_numpy(),
                                 "t_fill": res["t_fill"].to_numpy(), "frac": res["frac"].to_numpy()}))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame(columns=["side", "tau", "limit", "t_fill", "frac"])


def lp_trades(fills: pd.DataFrame, cfg: LPConfig, exit_fn, fees: LPFees, slip: float, funding_fn=None,
              cost_mult: float = 1.0) -> pd.DataFrame:
    """Enforce one position per coin side (a side is busy from fill to exit), exit with a taker hold_s after the fill (+ latency).
    exit_fn(side, t_ms) -> executable exit price (the opposite quote) or NaN. funding_fn(t0, t1) -> sum of hourly rates paid by a long.
    P&L as a fraction of the order: frac x (side_sign x (exit / limit - 1) - slip - maker - taker [- funding])."""
    rows = []
    for side in ("buy", "sell"):
        f = fills[fills["side"] == side].sort_values("t_fill", kind="mergesort")
        busy = -1
        for r in f.itertuples(index=False):
            if r.t_fill < busy:
                continue
            t_exit = int(r.t_fill + cfg.hold_s * S + cfg.latency_ms)
            px = exit_fn(side, t_exit)
            if not np.isfinite(px):
                continue
            sgn = 1.0 if side == "buy" else -1.0
            gross = sgn * (px / r.limit - 1.0)
            fund = funding_fn(int(r.t_fill), t_exit) * sgn if funding_fn is not None else 0.0
            cost = cost_mult * (slip + fees.maker + fees.taker)
            rows.append({"side": side, "t_fill": int(r.t_fill), "t_exit": t_exit, "limit": r.limit, "exit_px": px, "frac": r.frac,
                         "gross": r.frac * gross, "funding": -r.frac * fund, "cost": r.frac * cost,
                         "pnl": r.frac * (gross - cost) - r.frac * fund})
            busy = t_exit
    return pd.DataFrame(rows)


def daily_pnl_usd(trades: pd.DataFrame, days: pd.DatetimeIndex, order_usd: float = ORDER_USD) -> pd.Series:
    if not len(trades):
        return pd.Series(0.0, index=days)
    d = pd.to_datetime(trades["t_exit"], unit="ms").dt.floor("D")
    return (trades["pnl"] * order_usd).groupby(d.to_numpy()).sum().reindex(days, fill_value=0.0)


# ------------------------------------------------------------------ long window, 1-minute bars (lower fidelity)
def bar_events(bars: pd.DataFrame, z: float, m: float, lookback: int = 1440, block_bars: int = 30) -> pd.DataFrame:
    """bars: index open ms, columns o, h, l, c, qv. Event at bar i (known at its close) when |ln c_i/c_{i-1}| >= z sd and qv_i >= m med,
    sd and med over bars i-lookback..i-1 (>= lookback/2)."""
    c = bars["c"].astype(float)
    r = np.log(c).diff()
    sd = r.shift(1).rolling(lookback, min_periods=lookback // 2).std()
    md = bars["qv"].astype(float).shift(1).rolling(lookback, min_periods=lookback // 2).median()
    hit = (r.abs() >= z * sd) & (bars["qv"] >= m * md) & (sd > 0)
    pos = np.flatnonzero(hit.fillna(False).to_numpy())
    keep, last = [], -10 ** 9
    for i in pos:
        if i >= last + block_bars:
            keep.append(i)
            last = i
    e = pd.DataFrame({"i": keep, "r": r.to_numpy()[keep]}, index=bars.index[keep])
    e["D"] = np.sign(e["r"])
    return e


def bar_forward(bars: pd.DataFrame, ev: pd.DataFrame, horizons=(1, 5, 30)) -> pd.DataFrame:
    c = bars["c"].to_numpy(float)
    out = {}
    for h in horizons:
        j = ev["i"].to_numpy() + h
        ok = j < len(c)
        v = np.full(len(ev), np.nan)
        v[ok] = ev["D"].to_numpy()[ok] * (np.log(c[j[ok]]) - np.log(c[ev["i"].to_numpy()[ok]]))
        out[f"fr_{h}m"] = v
    return pd.DataFrame(out, index=ev.index)


def bar_armed_lp(bars: pd.DataFrame, ev: pd.DataFrame, k: float, hold_bars: int, fees: LPFees, slip: float,
                 atr_bars: int = 60, arm_bars: int = 5) -> pd.DataFrame:
    """Armed LP on 1m bars: after the event bar i, an order against the move at c_i e^(-D k A_i) ... live from bar i+1 to i+arm_bars;
    fills at the limit if a bar's low (buy) is strictly below it; exits at the close of the bar hold_bars after the fill bar."""
    h, l, c = (bars[x].to_numpy(float) for x in ("h", "l", "c"))
    A = pd.Series(np.log(h / l)).rolling(atr_bars, min_periods=atr_bars // 2).mean().to_numpy()
    rows = []
    for i, d in zip(ev["i"].to_numpy(), ev["D"].to_numpy()):
        if not np.isfinite(A[i]) or A[i] <= 0:
            continue
        sgn = 1.0 if d < 0 else -1.0                      # buy after a down move, sell after an up move
        lim = c[i] * math.exp(-sgn * k * A[i])
        for j in range(i + 1, min(i + 1 + arm_bars, len(c))):
            through = (l[j] < lim) if sgn > 0 else (h[j] > lim)
            if through:
                x = j + hold_bars
                if x >= len(c):
                    break
                gross = sgn * (c[x] / lim - 1.0)
                rows.append({"t": int(bars.index[j]), "side": "buy" if sgn > 0 else "sell", "gross": gross,
                             "pnl": gross - slip - fees.maker - fees.taker})
                break
    return pd.DataFrame(rows)
