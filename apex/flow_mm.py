"""Flow-gated market making: Avellaneda-Stoikov quotes that step aside when the incoming flow looks informed (HL_EDGE section 97).

The owner's video (2026-11-19, "How to build a HFT trading bot with Jev"): summarise the live feed into a small snapshot (buyer share,
trend, depth within 1 %, spread), ask a model whether the incoming flow is informed, then quote with Avellaneda-Stoikov, check limits
and cancel or post. The model in the video is a hosted LLM; here it is a ridge regression on the same snapshot, refitted each day on
the days before only, so the test asks whether such a gate can turn resting quotes from a loss into a gain on this venue at all. An LLM
answering the same question would have to beat this to matter.

python -m apex.flow_mm [--coins BTC,ETH,...]   reads data/hl/tape, writes reports/flow_mm.json and prints the verdict

Reads only. Sends nothing. Rules and bar are in docs/HL_EDGE.md section 97, fixed before any result.

What is simulated, per coin, every STEP_S seconds:
- The snapshot at the decision, from the tape up to then: buyer share and imbalance of taker dollars over 60 s, trade dollars over
  60 s against the day's median, mid return over 60 s and 300 s, depth within 1 % from the last book (10-second snapshots), spread,
  and volatility of 1-second mid changes over 300 s.
- Quotes: Avellaneda-Stoikov (apex/micro/mm.py's formula, the same parameters for every coin), clipped so a bid never crosses the ask
  and rounded to the venue's five significant figures. Inventory outside MAX_UNITS orders quotes only the side that reduces it.
- Fills, held for STEP_S: a quote better than the touch fills on any taker trade on its side at or through its price (it would have been
  first); a quote at the touch fills when trades at its price exceed the size shown there at the decision (last in line) or a trade
  prints through it; a quote behind the touch fills only when a trade prints through it. One fill per side per step, at the quote.
- Costs: maker fee MAKER_BP on every fill (the venue's base tier; no rebate), inventory marked to the mid, flattened at the day's end
  across the spread with the taker fee.
Variants, all on the same decisions:
  as       plain Avellaneda-Stoikov, both sides
  gate     as, but the side the predicted move would run over is pulled: predicted rise above the threshold pulls the ask, a fall the bid
  random   the control: as, with sides pulled at random at the gate's own rate on that coin and day
  skew     as, with the reservation price moved by the predicted move
The threshold: the 80th percentile of |prediction| on the training days. A coin's first TRAIN_DAYS days train only and are not scored.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .tape_io import hour_paths, read_path

ROOT = Path("data/hl/tape")
REPORT = Path("reports/flow_mm.json")
COINS = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "BNB", "AVAX", "LINK")   # the most traded perps, declared before running
STEP_S = 5
HORIZON_S = 30            # what the model predicts: the mid's move over the next 30 s, in bp
MAKER_BP, TAKER_BP = 1.5, 4.5
ORDER_USD = 1_000.0
MAX_UNITS = 5
GAMMA, KAPPA, TAU_S = 0.1, 1.5, 60.0
GATE_Q = 0.80
TRAIN_DAYS = 3
RIDGE = 1.0
FEATURES = ("buy_share", "imbalance", "intensity", "trend_60", "trend_300", "depth_imb", "spread_bp", "sigma")
VARIANTS = ("as", "gate", "random", "skew")
SEED = 97


# ------------------------------------------------------------------------------------------------ the snapshot
def tick_of(px: float) -> float:
    """Hyperliquid prices carry at most five significant figures."""
    return 10.0 ** (math.floor(math.log10(px)) - 4) if px > 0 else 0.0


def snapshots(bbo: pd.DataFrame, trades: pd.DataFrame, book: pd.DataFrame, step_s: int = STEP_S) -> pd.DataFrame:
    """One row per decision time for one coin and day: the market as it stood then, from data at or before it only, plus the forward
    mid move over HORIZON_S (the target, used for fitting on later days and for markouts)."""
    q = bbo.dropna(subset=["bid", "ask"]).sort_values("time")
    q = q[(q["bid"] > 0) & (q["ask"] > q["bid"])]
    if len(q) < 600:
        return pd.DataFrame()
    t_q = q["time"].to_numpy(np.int64)
    mid = ((q["bid"] + q["ask"]) / 2).to_numpy(float)
    t0 = int(math.ceil(t_q[0] / 1000 / step_s) * step_s * 1000) + 300_000      # 300 s of history before the first decision
    t1 = int(t_q[-1]) - HORIZON_S * 1000
    if t1 <= t0:
        return pd.DataFrame()
    ts = np.arange(t0, t1, step_s * 1000, dtype=np.int64)
    at = lambda t: np.clip(np.searchsorted(t_q, t, side="right") - 1, 0, len(t_q) - 1)
    i = at(ts)
    fresh = (ts - t_q[i]) <= 10_000
    # 1-second mids for volatility
    sec = pd.Series(mid, index=pd.to_datetime(t_q, unit="ms")).resample("1s").last().ffill()
    lr = np.log(sec).diff() * 1e4
    sig = lr.rolling(300, min_periods=120).std()
    sig_t = sig.reindex(pd.to_datetime(ts, unit="ms"), method="ffill").to_numpy(float)
    m_now = mid[i]
    m_60, m_300 = mid[at(ts - 60_000)], mid[at(ts - 300_000)]
    m_fwd = mid[at(ts + HORIZON_S * 1000)]
    tr = trades.sort_values("time")
    t_t = tr["time"].to_numpy(np.int64)
    usd = (tr["px"] * tr["sz"]).to_numpy(float)
    buy = np.where(tr["side"].to_numpy() == "B", usd, 0.0)
    cu, cb = np.concatenate([[0.0], np.cumsum(usd)]), np.concatenate([[0.0], np.cumsum(buy)])
    lo, hi = np.searchsorted(t_t, ts - 60_000, side="right"), np.searchsorted(t_t, ts, side="right")
    tot, b = cu[hi] - cu[lo], cb[hi] - cb[lo]
    med = np.median(tot[tot > 0]) if (tot > 0).any() else 1.0
    out = pd.DataFrame({"time": ts, "mid": m_now, "bid": q["bid"].to_numpy(float)[i], "ask": q["ask"].to_numpy(float)[i],
                        "bid_sz": q["bid_sz"].to_numpy(float)[i], "ask_sz": q["ask_sz"].to_numpy(float)[i],
                        "buy_share": np.where(tot > 0, b / np.maximum(tot, 1e-9), 0.5),
                        "imbalance": np.where(tot > 0, (2 * b - tot) / np.maximum(tot, 1e-9), 0.0),
                        "intensity": np.log1p(tot / max(med, 1e-9)),
                        "trend_60": (m_now / m_60 - 1) * 1e4, "trend_300": (m_now / m_300 - 1) * 1e4,
                        "spread_bp": (q["ask"].to_numpy(float)[i] - q["bid"].to_numpy(float)[i]) / m_now * 1e4,
                        "sigma": sig_t, "fwd": (m_fwd / m_now - 1) * 1e4})
    out["depth_imb"] = _depth_imbalance(book, ts)
    out = out[fresh & np.isfinite(out["sigma"])]
    return out.reset_index(drop=True)


def _depth_imbalance(book: pd.DataFrame, ts: np.ndarray) -> np.ndarray:
    """(bid dollars - ask dollars) / both, within 1 % of the mid, from the last book snapshot at or before each time; 0 without one."""
    if book is None or not len(book):
        return np.zeros(len(ts))
    rows = []
    for t, g in book.groupby("time"):
        bb, aa = g[g["side"] == "B"], g[g["side"] == "A"]
        if not len(bb) or not len(aa):
            continue
        m = (bb["px"].max() + aa["px"].min()) / 2
        bu = float((bb["px"] * bb["sz"])[bb["px"] >= m * 0.99].sum())
        au = float((aa["px"] * aa["sz"])[aa["px"] <= m * 1.01].sum())
        rows.append((int(t), (bu - au) / (bu + au) if bu + au > 0 else 0.0))
    if not rows:
        return np.zeros(len(ts))
    bt = np.array([r[0] for r in rows], dtype=np.int64)
    bv = np.array([r[1] for r in rows], dtype=float)
    j = np.searchsorted(bt, ts, side="right") - 1
    return np.where((j >= 0) & (ts - bt[np.clip(j, 0, None)] <= 60_000), bv[np.clip(j, 0, None)], 0.0)


# ------------------------------------------------------------------------------------------------ the model
@dataclass
class Model:
    mu: np.ndarray
    sd: np.ndarray
    beta: np.ndarray
    threshold: float

    def predict(self, X: np.ndarray) -> np.ndarray:
        Z = (X - self.mu) / self.sd
        return np.column_stack([np.ones(len(Z)), Z]) @ self.beta


def fit(train: pd.DataFrame, ridge: float = RIDGE, gate_q: float = GATE_Q) -> Optional[Model]:
    """Ridge on the standardised snapshot, predicting the 30-second move in bp. The intercept is not shrunk."""
    d = train.dropna(subset=list(FEATURES) + ["fwd"])
    if len(d) < 1000:
        return None
    X, y = d[list(FEATURES)].to_numpy(float), d["fwd"].to_numpy(float)
    y = np.clip(y, *np.percentile(y, [0.5, 99.5]))                        # one wick must not set the slope
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = np.column_stack([np.ones(len(X)), (X - mu) / sd])
    pen = np.eye(Z.shape[1]) * ridge * len(Z) / 1000
    pen[0, 0] = 0.0
    beta = np.linalg.solve(Z.T @ Z + pen, Z.T @ y)
    m = Model(mu, sd, beta, 0.0)
    m.threshold = float(np.quantile(np.abs(m.predict(X)), gate_q))
    return m


# ------------------------------------------------------------------------------------------------ quoting and fills
def as_quote(mid: float, q_units: float, sigma_bp: float, shift_bp: float = 0.0) -> tuple:
    """Avellaneda-Stoikov in bp of the mid (apex/micro/mm.py's form): reservation and half-spread."""
    res = -q_units * GAMMA * sigma_bp ** 2 * TAU_S + shift_bp
    half = 0.5 * GAMMA * sigma_bp ** 2 * TAU_S + (1.0 / GAMMA) * math.log(1 + GAMMA / KAPPA)
    r = mid * (1 + res * 1e-4)
    return r * (1 - half * 1e-4), r * (1 + half * 1e-4)


def place(bid: float, ask: float, best_bid: float, best_ask: float) -> tuple:
    tk = tick_of((best_bid + best_ask) / 2)
    bid = min(math.floor(bid / tk) * tk, best_ask - tk)
    ask = max(math.ceil(ask / tk) * tk, best_bid + tk)
    return bid, ask


def filled(side: int, px: float, best: float, shown: float, tr_px: np.ndarray, tr_sz: np.ndarray, tr_side: np.ndarray) -> bool:
    """side +1 a resting bid, -1 a resting ask; the trades are those of the step after the decision."""
    if not len(tr_px):
        return False
    taker = "A" if side > 0 else "B"                      # sellers reach a bid, buyers an ask
    mine = tr_side == taker
    eps = tick_of(px) / 2                                 # prices are compared on the venue's grid: a computed quote carries float noise
    at = mine & (np.abs(tr_px - px) < eps)
    through = mine & ((tr_px < px - eps) if side > 0 else (tr_px > px + eps))
    if through.any():
        return True
    better = (px > best + eps) if side > 0 else (px < best - eps)
    if better:
        return bool(at.any())
    if abs(px - best) < eps:
        return float(tr_sz[at].sum()) > shown
    return False


def simulate(snap: pd.DataFrame, trades: pd.DataFrame, pred: Optional[np.ndarray], threshold: float, rng: np.random.Generator,
             maker_bp: float = None, taker_bp: float = None,
             variants: Sequence[str] = VARIANTS) -> Dict[str, dict]:
    """One coin, one day, from flat to flat. pred: the model's predicted move at each decision (None: no gate, no skew)."""
    tr = trades.sort_values("time")
    t_t = tr["time"].to_numpy(np.int64)
    px_all, sz_all, sd_all = tr["px"].to_numpy(float), tr["sz"].to_numpy(float), tr["side"].to_numpy()
    T, M = snap["time"].to_numpy(np.int64), snap["mid"].to_numpy(float)
    BB, BA = snap["bid"].to_numpy(float), snap["ask"].to_numpy(float)
    SB, SA, SG = snap["bid_sz"].to_numpy(float), snap["ask_sz"].to_numpy(float), snap["sigma"].to_numpy(float)
    FWD = snap["fwd"].to_numpy(float)
    lo = np.searchsorted(t_t, T, side="right")
    hi = np.searchsorted(t_t, T + STEP_S * 1000, side="right")
    p = np.zeros(len(T)) if pred is None else np.asarray(pred, float)
    pull_bid, pull_ask = (p < -threshold), (p > threshold)
    rate = (pull_bid.mean() + pull_ask.mean()) / 2 if pred is not None else 0.0
    rnd_bid, rnd_ask = rng.random(len(T)) < rate, rng.random(len(T)) < rate
    out = {}
    for v in variants:
        if v in ("gate", "random", "skew") and pred is None:
            continue
        inv = cash = fees = notional = 0.0
        n_fill, marks = 0, []
        units = ORDER_USD / M[0]
        for k in range(len(T)):
            m, q_units = M[k], inv / units
            bid, ask = as_quote(m, q_units, SG[k], p[k] if v == "skew" else 0.0)
            bid, ask = place(bid, ask, BB[k], BA[k])
            want_bid, want_ask = q_units < MAX_UNITS, q_units > -MAX_UNITS
            if v == "gate":
                want_bid &= not pull_bid[k]
                want_ask &= not pull_ask[k]
            elif v == "random":
                want_bid &= not rnd_bid[k]
                want_ask &= not rnd_ask[k]
            a, b_ = lo[k], hi[k]
            seg = (px_all[a:b_], sz_all[a:b_], sd_all[a:b_])
            for side, px, best, shown, want in ((1, bid, BB[k], SB[k], want_bid), (-1, ask, BA[k], SA[k], want_ask)):
                if want and filled(side, px, best, shown, *seg):
                    inv += side * units
                    cash -= side * units * px
                    fee = units * px * (MAKER_BP if maker_bp is None else maker_bp) * 1e-4
                    fees += fee
                    cash -= fee
                    notional += units * px
                    n_fill += 1
                    marks.append(side * (m * (1 + FWD[k] * 1e-4) / px - 1) * 1e4)   # the fill against the mid 30 s after the decision
        last = len(T) - 1
        exit_px = BA[last] if inv < 0 else BB[last]
        exit_fee = abs(inv) * exit_px * (TAKER_BP if taker_bp is None else taker_bp) * 1e-4
        cash += inv * exit_px - exit_fee
        out[v] = {"pnl": cash, "fees": fees + exit_fee, "notional": notional, "fills": n_fill,
                  "markout_30s_bp": float(np.mean(marks)) if marks else float("nan"),
                  "pnl_bp": cash / notional * 1e4 if notional else float("nan"), "end_units": inv / units}
    return out


# ------------------------------------------------------------------------------------------------ the run
def days_of(root: Path = ROOT) -> List[str]:
    return sorted({p.parent.name for p in hour_paths(root, "bbo")})


def load_day(root: Path, day: str, coins: Sequence[str]) -> Dict[str, pd.DataFrame]:
    out = {}
    for kind in ("bbo", "trades", "book"):
        parts = []
        for p in hour_paths(root, kind, day):
            try:
                d = read_path(p)
            except Exception:
                continue
            parts.append(d[d["coin"].isin(coins)])
        d = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
        if kind == "trades" and len(d):
            d = d.drop_duplicates(subset=["coin", "tid"], keep="first")
        out[kind] = d
    return out


def run(root: Path = ROOT, coins: Sequence[str] = COINS, days: Optional[Sequence[str]] = None, fees: Optional[Dict[str, tuple]] = None) -> pd.DataFrame:
    """fees: {coin: (maker bp, taker bp)} where a coin's venue charges other than the base tier (the builder markets, cluster 274)."""
    """One row per coin, day and variant. A coin's model for a day is fitted on its earlier days only."""
    days = list(days or days_of(root))
    rng = np.random.default_rng(SEED)
    hist: Dict[str, List[pd.DataFrame]] = {c: [] for c in coins}
    rows = []
    for n_day, day in enumerate(days, 1):
        print(f"{day}: day {n_day} of {len(days)}", flush=True)       # progress for a run of an hour or more
        tape = load_day(root, day, coins)
        for c in coins:
            pick = lambda d: d[d["coin"] == c] if len(d) else d
            bbo, tr, bk = pick(tape["bbo"]), pick(tape["trades"]), pick(tape["book"])
            if not len(bbo) or not len(tr):
                continue
            snap = snapshots(bbo, tr, bk)
            if not len(snap):
                continue
            model = fit(pd.concat(hist[c], ignore_index=True)) if len(hist[c]) >= TRAIN_DAYS else None
            pred = model.predict(snap[list(FEATURES)].to_numpy(float)) if model else None
            mk, tk = (fees or {}).get(c, (None, None))
            res = simulate(snap, tr, pred, model.threshold if model else 0.0, rng, mk, tk)
            for v, r in res.items():
                rows.append({"day": day, "coin": c, "variant": v, "scored": model is not None, **r})
            if model is not None:
                ok = np.isfinite(snap["fwd"].to_numpy())
                rows.append({"day": day, "coin": c, "variant": "model", "scored": True,
                             "ic": float(np.corrcoef(pred[ok], snap["fwd"].to_numpy()[ok])[0, 1]) if ok.sum() > 10 else float("nan")})
            hist[c].append(snap)
    return pd.DataFrame(rows)


def _t(x: np.ndarray) -> float:
    x = x[np.isfinite(x)]
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))) if len(x) > 2 and x.std(ddof=1) > 0 else float("nan")


def verdict(res: pd.DataFrame) -> dict:
    """The bar of HL_EDGE section 97. Development: scored coin-days of every day but the last third; the last third stays locked until
    development passes."""
    s = res[res["scored"] & res["variant"].isin(VARIANTS)]
    if s.empty:
        return {"verdict": "NO SCORED DAYS", "days": 0}
    days = sorted(s["day"].unique())
    cut = days[: max(1, int(len(days) * 2 / 3))]
    dev, hold = s[s["day"].isin(cut)], s[~s["day"].isin(cut)]
    wide = dev.pivot_table(index=["day", "coin"], columns="variant", values="pnl")
    mo = dev.pivot_table(index=["day", "coin"], columns="variant", values="markout_30s_bp")
    summ = {v: {"pnl_usd": float(dev.loc[dev["variant"] == v, "pnl"].sum()), "fills": int(dev.loc[dev["variant"] == v, "fills"].sum()),
                "pnl_bp_per_dollar": float(dev.loc[dev["variant"] == v, "pnl"].sum() / max(dev.loc[dev["variant"] == v, "notional"].sum(), 1e-9) * 1e4),
                "markout_30s_bp": float(mo[v].mean()) if v in mo else float("nan"), "t": _t(wide[v].to_numpy()) if v in wide else float("nan")}
            for v in VARIANTS}
    ic = res[(res["variant"] == "model") & res["day"].isin(cut)]["ic"]
    paired = _t((wide["gate"] - wide["random"]).to_numpy()) if {"gate", "random"} <= set(wide) else float("nan")
    g = summ["gate"]
    passed = (g["pnl_usd"] > 0 and g["t"] >= 2 and paired >= 2 and g["markout_30s_bp"] - summ["as"]["markout_30s_bp"] >= 0.5)
    out = {"days": len(days), "development_days": len(cut), "coin_days": int(len(wide)), "variants": summ,
           "gate_minus_random_t": paired, "model_ic_mean": float(ic.mean()) if len(ic) else float("nan"),
           "verdict": "DEVELOPMENT PASSES: open the locked third" if passed else "FAILS THE BAR: no paper book, nothing runs"}
    if passed and len(hold):
        h = hold[hold["variant"] == "gate"]
        out["holdout_gate_pnl_usd"] = float(h["pnl"].sum())
        out["verdict"] = "PASSES: register a paper book" if h["pnl"].sum() > 0 else "FAILS ON THE LOCKED THIRD"
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--coins", default=",".join(COINS))
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args(argv)
    res = run(Path(a.root), [c.strip() for c in a.coins.split(",") if c.strip()])
    v = verdict(res)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({"verdict": v, "rows": res.to_dict("records")}, indent=1, default=str), encoding="utf-8")
    print(json.dumps(v, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
