"""Trial cluster 39: does a wallet's public record predict anything you could trade? Rules are in docs/HL_EDGE.md.

Everything used to pick a wallet is from before T0. Fills after T0 rebuild what the cohort held, and the book trades that an hour later.
Seven months cannot pass the deflated Sharpe test, so the best possible outcome is a forward test.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy import stats

from .backtest.metrics import sharpe
from .edges import COINS
from .factors import RISK_UNIT
from .hl_data import ROOT, fills
from .hl_edge import balanced, PERP_TAKER_BP, SLIP_LARGE_BP, T0, TARGET_VOL, _lines, _show, report
from .portfolio import vol_target

COHORT = 100
MIN_AV = 25_000.0
MIN_DAYS = 180
MIN_POINTS = 20
SEED = 37
CLIP = 3.0
FILLS = ROOT / "wallet_fills"


def _series(points: list) -> pd.Series:
    return pd.Series({pd.Timestamp(t, unit="ms"): float(x) for t, x in points}).sort_index()


def wallet_scores(path: Path = ROOT / "wallets.jsonl", t0: pd.Timestamp = T0) -> pd.DataFrame:
    rows = []
    for w in _lines(path):
        av, pnl = _series(w["av"]), _series(w["pnl"])
        before = pnl[:t0]
        if len(before) < MIN_POINTS or before.index[-1] - before.index[0] < pd.Timedelta(days=MIN_DAYS):
            continue
        a0 = av[:t0]
        if not len(a0) or a0.iloc[-1] < MIN_AV:
            continue
        d = before.diff().dropna()
        if d.std() == 0:
            continue
        after = pnl[t0:]
        rows.append({"address": w["address"], "skill": float(d.mean() / d.std() * math.sqrt(len(d))), "pre_pnl": float(before.iloc[-1]), "av0": float(a0.iloc[-1]),
                     "post": float((pnl.iloc[-1] - before.iloc[-1]) / a0.iloc[-1]) if len(after) else 0.0})
    return pd.DataFrame(rows).set_index("address").sort_values("skill", ascending=False)


def positions(fl: List[dict], coins: List[str], idx: pd.DatetimeIndex) -> pd.DataFrame:
    """Size in coin units at each hour's end. Fills carry the position before them, so the record needs no starting state."""
    out = {}
    d = pd.DataFrame(fl)
    if d.empty:
        return pd.DataFrame(0.0, index=idx, columns=coins)
    d = d[d["coin"].isin(coins)]
    for c, g in d.groupby("coin"):
        g = g.sort_values("time")
        sz = g["sz"].astype(float) * np.where(g["side"] == "B", 1.0, -1.0)
        after = g["startPosition"].astype(float) + sz
        s = pd.Series(after.values, index=pd.to_datetime(g["time"], unit="ms").dt.floor("h"))
        first = float(g["startPosition"].iloc[0])
        s = s[~s.index.duplicated(keep="last")]
        out[c] = s.reindex(idx, method="ffill").fillna(first)
    return pd.DataFrame(out, index=idx).reindex(columns=coins).fillna(0.0)


def cohort_fills(addresses: List[str], want: int, t0: pd.Timestamp = T0) -> List[str]:
    """Next in rank replaces any wallet whose kept fills do not reach back to T0."""
    FILLS.mkdir(parents=True, exist_ok=True)
    got: List[str] = []
    start = int(t0.timestamp() * 1000)
    for a in addresses:
        if len(got) >= want:
            break
        p = FILLS / f"{a}.json"
        if not p.exists():
            fl = fills(a, start)
            json.dump(fl, open(p, "w", encoding="utf-8"))
        if json.load(open(p, encoding="utf-8")) is not None:
            got.append(a)
    return got


def load_hourly(cache: str = "data/live_hl") -> Tuple[pd.DataFrame, pd.DataFrame]:
    P, F = {}, {}
    for c in COINS:
        p = Path(cache) / f"{c}_1h.parquet"
        f = Path(cache) / f"{c}_funding.parquet"
        if p.exists():
            P[c] = pd.read_parquet(p)["close"]
        if f.exists():
            s = pd.read_parquet(f)["rate"]
            F[c] = s.groupby((s.index - pd.Timedelta(hours=1)).floor("h")).sum()     # charged on the bar that ends at settlement
    px = pd.concat(P, axis=1).sort_index()
    fu = pd.concat(F, axis=1).reindex(px.index).reindex(columns=px.columns).fillna(0.0)
    return px[px.index >= T0], fu[fu.index >= T0]


def exposure(addresses: List[str], scores: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    total = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for a in addresses:
        fl = json.load(open(FILLS / f"{a}.json", encoding="utf-8"))
        total += (positions(fl, list(P.columns), P.index) * P / scores.loc[a, "av0"]).clip(-CLIP, CLIP).fillna(0.0)
    return total / max(len(addresses), 1)


def daily_book(signal: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, delay: int = 0, sign: float = 1.0) -> Tuple[pd.Series, int]:
    """Set at 00:00 UTC from the position at 23:00, held for the day."""
    hv = np.log(P).diff().rolling(24 * 30, min_periods=24 * 5).std()
    dv = hv * math.sqrt(24)
    at = signal.shift(1)                                # the hour before, as registered
    w = balanced((sign * at).where(at.abs() > 0)) / dv
    w = w.replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dv).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    w = w.where(pd.Series(P.index.hour == 0, index=P.index), np.nan).ffill().fillna(0.0).shift(24 * delay).fillna(0.0)
    held = w.shift(1).fillna(0.0)
    change = w.diff().abs().fillna(0.0)
    cost = change.sum(axis=1) * (PERP_TAKER_BP + SLIP_LARGE_BP) * 1e-4
    hourly = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F).sum(axis=1) - cost
    start = (held.abs().sum(axis=1) > 0).idxmax()
    return hourly[start:].resample("1D").sum(), int((change > 0).sum().sum())


def run() -> None:
    s = wallet_scores()
    print("eligible wallets", len(s), "of", sum(1 for _ in _lines(ROOT / "wallets.jsonl")), "fetched")
    rho, p = stats.spearmanr(s["skill"], s["post"])
    print(f"persistence: rank correlation of pre-T0 skill with post-T0 return {rho:.3f} (p={p:.3f})")
    q = pd.qcut(s["skill"], 5, labels=False, duplicates="drop")
    print("post-T0 return by skill quintile, median:", {int(k): round(float(v), 3) for k, v in s["post"].groupby(q).median().items()},
          "share profitable:", {int(k): round(float((v > 0).mean()), 2) for k, v in s["post"].groupby(q)})
    rng = np.random.default_rng(SEED)
    ranked = list(s.index)
    groups = {"smart": ranked, "dumb": ranked[::-1], "control": list(rng.permutation(ranked))}
    P, F = load_hourly()
    print("hourly panel", P.index[0], "to", P.index[-1], P.shape)
    sign = {"smart": ("follow_smart", 1.0), "dumb": ("fade_dumb", -1.0), "control": ("follow_control", 1.0)}
    results = {}
    for g, order in groups.items():
        chosen = cohort_fills(order, COHORT)
        print(g, "wallets", len(chosen), "median skill", round(float(s.loc[chosen, "skill"].median()), 2), flush=True)
        ex = exposure(chosen, s, P)
        label, sg = sign[g]
        raw, n = daily_book(ex, P, F, sign=sg)
        r = vol_target(raw, TARGET_VOL, 365)
        late, _ = daily_book(ex, P, F, delay=1, sign=sg)
        results[label] = r
        _show(label, report(r, n))
        print(f"{'':26s} one day late SR {sharpe(vol_target(late, TARGET_VOL, 365), 365):5.2f}  t-stat {r.mean() / r.std() * math.sqrt(len(r)):5.2f}", flush=True)
    for k in ("follow_smart", "fade_dumb"):
        diff = (results[k] - results["follow_control"]).dropna()
        print(f"{k} minus control: annual {diff.mean() * 365:.1%}, t {diff.mean() / diff.std() * math.sqrt(len(diff)):.2f}")


if __name__ == "__main__":
    run()
