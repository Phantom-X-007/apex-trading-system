"""Timing model: the next 5 and 15 minutes of each coin from the last 15 minutes of its tape, and what waiting would have saved on real orders.

python -m apex.tape_timing          build new minutes, fit the days not fitted, predict, score, then the table
python -m apex.tape_timing show

Why this exists. Nothing with an hourly clock has paid 7 bp a side here, and the tape lab expects TIMING signals at most. A signal too small to
trade can still decide WHEN an order the stack sends anyway goes out, at no extra cost: stack_max trades about 178 times its equity a year
(apex/exec_meter.py), so 2 bp a trade is 3.5 % a year. Minutes are where order flow is known to predict (Cont, Kukanov and Stoikov 2014), and
the tape gives a new day of them every day. Earlier 1-minute work here (clusters 22 to 28, 210, 212, 213) tried to trade the prediction and paid
the spread for it; this never trades it.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 44, written before any minute was built)
Minute bars per coin from the tape: last mid, mean touch imbalance, mean size-weighted-mid gap, mean spread, touch order-flow events, taker notional
net and gross. A minute counts for a coin with a positive 60-minute volatility of 1-minute returns and $20,000 of taking in the last 60 minutes.
Inputs at the end of minute t, each clipped at 5 either way:
  ret_1, ret_5, ret_15     log mid change over the window, in units of the coin's 60-minute volatility scaled to the window
  flow_1, flow_5, flow_15  net taking over gross taking
  ofi_1, ofi_5, ofi_15     net touch order-flow over gross
  timb, mdev, spread       last minute's touch imbalance, size-weighted-mid gap in bp, log spread in bp
  mkt_1, mkt_5             the universe's median ret_1 and ret_5
  gap_5                    mkt_5 less ret_5: how far the coin lags its market
Targets: log mid change over the next 5 and the next 15 minutes, in the same volatility units, clipped at 5.
Models, pooled over coins, one per universe (crypto, builder markets) and target: ridge (alpha 1,000) and sklearn histogram gradient boosting
(100 trees, depth 3, rate 0.05, 200 rows a leaf, seed 0). Fitted at each 00:00 UTC on the minutes of the last 14 days whose target was complete
before then; no fit under 2 days of minutes; saved and never refitted. A minute's prediction is written once, by the model of its day.
Reading 1 (TIMING-M): for each UTC day, the correlation of prediction with outcome over that day's coin-minutes. At 28, 56, 112 and 182 scored
days, |t| >= 3.9 on the daily values with one sign in both halves. 8 cells at four looks: 1,128 reads with the lab and the desk; the bar stays.
Reading 2 (the use), read once, when apex/exec_meter.py's own reading falls due at 60 stack_max rebalance cycles on tape: for every runner order,
the crypto ridge's 15-minute prediction at the last finished minute before it. Rule: wait 15 minutes when the prediction is against the order's
side (a buy with a fall predicted, a sell with a rise), otherwise send now. Saving = the 15-minute move in the order's favour on the orders that
waited, in bp of all dollars traded, one value per cycle. At 3 standard errors above zero a runner that waits by this rule is registered as one
cluster and run on paper beside the live one. No order waits before that.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List, Optional

import joblib
import numpy as np
import pandas as pd

from . import exec_meter, tape_lab as tl

STATE = Path("state/tape_timing")
WINDOWS = (1, 5, 15)
TARGETS = (5, 15)
MODELS = ("ridge", "gbm")
INPUTS = ("ret_1", "ret_5", "ret_15", "flow_1", "flow_5", "flow_15", "ofi_1", "ofi_5", "ofi_15", "timb", "mdev", "spread", "mkt_1", "mkt_5", "gap_5")
RIDGE_ALPHA = 1_000.0
GBM = dict(max_iter=100, max_depth=3, learning_rate=0.05, min_samples_leaf=200, random_state=0)
VOL_MIN = 60
FIT_DAYS = 14
MIN_FIT_MINUTES = 2 * 24 * 60
CLIP = 5.0
WAIT_S = 900
MIN_SCORE_ROWS = 1_000       # a day with fewer scored coin-minutes in a cell is not a day
BAR_COLS = ["coin", "minute", "mid", "timb", "mdev", "spread", "e", "eabs", "net", "ntl"]


# ------------------------------------------------------------------------------------------------ minute bars
def hour_bars(hour: pd.Timestamp, tape: Path = tl.TAPE) -> pd.DataFrame:
    b, t = tl._read("bbo", hour, tape), tl._read("trades", hour, tape)
    if b is None or t is None or not len(b):
        return pd.DataFrame(columns=BAR_COLS)
    ms = int(hour.timestamp() * 1000)
    b = b.dropna(subset=["bid", "ask"])
    b = b[(b["bid"] > 0) & (b["ask"] >= b["bid"])].sort_values(["coin", "time"])
    mid, size = (b["bid"] + b["ask"]) / 2, b["bid_sz"] + b["ask_sz"]
    g = b.groupby("coin", sort=False)
    pb, pa, qb, qa = g["bid"].shift(), g["ask"].shift(), g["bid_sz"].shift(), g["ask_sz"].shift()
    e = (np.where(b["bid"] >= pb, b["bid_sz"], 0.0) - np.where(b["bid"] <= pb, qb, 0.0) - np.where(b["ask"] <= pa, b["ask_sz"], 0.0) + np.where(b["ask"] >= pa, qa, 0.0))
    e = np.where(pb.notna(), e, 0.0)
    micro = (b["bid"] * b["ask_sz"] + b["ask"] * b["bid_sz"]) / size.where(size > 0)
    b = b.assign(mid=mid, timb=((b["bid_sz"] - b["ask_sz"]) / size.where(size > 0)), mdev=(micro - mid) / mid * 1e4, spread=(b["ask"] - b["bid"]) / mid * 1e4,
                 e=e, eabs=np.abs(e), minute=((b["time"] - ms) // 60_000).clip(0, 59))
    q = b.groupby(["coin", "minute"]).agg(mid=("mid", "last"), timb=("timb", "mean"), mdev=("mdev", "mean"), spread=("spread", "mean"), e=("e", "sum"), eabs=("eabs", "sum"))
    t = t.drop_duplicates(subset=["coin", "tid"], keep="first")
    ntl = t["px"].astype(float) * t["sz"].astype(float)
    t = pd.DataFrame({"coin": t["coin"].to_numpy(), "minute": ((t["time"].to_numpy() - ms) // 60_000).clip(0, 59), "ntl": ntl.to_numpy(), "net": np.where(t["side"] == "B", ntl, -ntl)})
    q = q.join(t.groupby(["coin", "minute"])[["net", "ntl"]].sum(), how="left").fillna({"net": 0.0, "ntl": 0.0})
    return q.reset_index()[BAR_COLS]


def _bar_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "minutes" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def update(tape: Path = tl.TAPE, state: Path = STATE, now: Optional[pd.Timestamp] = None) -> int:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    built = 0
    for h in tl.tape_hours(tape):
        p = _bar_path(state, h)
        if p.exists() or h + pd.Timedelta(hours=1, seconds=tl.SETTLE_S) > now:
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        hour_bars(h, tape).to_parquet(p, index=False)
        built += 1
    return built


def load(state: Path, start: pd.Timestamp, end: pd.Timestamp) -> Dict[str, pd.DataFrame]:
    """Minute x coin frames for hours in [start, end), on an unbroken minute grid so a gap is a gap and not a jump."""
    frames = []
    for p in sorted((Path(state) / "minutes").glob("*/*.parquet")):
        h = pd.Timestamp(f"{p.parent.name} {p.stem}:00")
        if start <= h < end:
            d = pd.read_parquet(p)
            if len(d):
                d["t"] = h + pd.to_timedelta(d["minute"], unit="m")
                frames.append(d)
    if not frames:
        return {}
    long = pd.concat(frames, ignore_index=True)
    grid = pd.date_range(long["t"].min(), long["t"].max(), freq="min")
    return {c: long.pivot(index="t", columns="coin", values=c).reindex(grid) for c in BAR_COLS[2:]}


# ------------------------------------------------------------------------------------------------ inputs and targets
def features(m: Dict[str, pd.DataFrame], cols: List[str]) -> Dict[str, pd.DataFrame]:
    """Every input and target for one universe as minute x coin. Row t uses bars up to and including minute t; targets look ahead."""
    mid = m["mid"].reindex(columns=cols)
    net, ntl = m["net"].reindex(columns=cols).fillna(0.0), m["ntl"].reindex(columns=cols).fillna(0.0)
    e, eabs = m["e"].reindex(columns=cols).fillna(0.0), m["eabs"].reindex(columns=cols).fillna(0.0)
    lm = np.log(mid)
    vol = lm.diff().rolling(VOL_MIN, min_periods=VOL_MIN // 2).std()
    ok = (vol > 0) & (ntl.rolling(VOL_MIN, min_periods=1).sum() >= tl.MIN_NTL) & mid.notna()
    vol = vol.where(ok)
    f = {}
    for w in WINDOWS:
        f[f"ret_{w}"] = (lm - lm.shift(w)) / (vol * np.sqrt(w))
        gross = ntl.rolling(w).sum()
        f[f"flow_{w}"] = net.rolling(w).sum() / gross.where(gross > 0)
        ge = eabs.rolling(w).sum()
        f[f"ofi_{w}"] = e.rolling(w).sum() / ge.where(ge > 0)
    f["timb"], f["mdev"] = m["timb"].reindex(columns=cols), m["mdev"].reindex(columns=cols)
    sp = m["spread"].reindex(columns=cols)
    f["spread"] = np.log(sp.where(sp > 0))
    for w in (1, 5):
        med = f[f"ret_{w}"].median(axis=1)
        f[f"mkt_{w}"] = pd.DataFrame(np.repeat(med.to_numpy()[:, None], len(cols), axis=1), index=mid.index, columns=cols)
    f["gap_5"] = f["mkt_5"] - f["ret_5"]
    out = {k: f[k].clip(-CLIP, CLIP).where(ok) for k in INPUTS}
    for h in TARGETS:
        out[f"y_{h}"] = ((lm.shift(-h) - lm) / (vol * np.sqrt(h))).clip(-CLIP, CLIP)
    return out


def long_frame(f: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    d = pd.DataFrame({k: v.stack(future_stack=True) for k, v in f.items()})
    return d[d["ret_1"].notna()]


def fit_day(day: pd.Timestamp, d: pd.DataFrame, h: int) -> Optional[dict]:
    from sklearn.ensemble import HistGradientBoostingRegressor
    from sklearn.linear_model import Ridge
    t = d.index.get_level_values(0)
    part = d[(t + pd.Timedelta(minutes=h + 1) <= day) & (t >= day - pd.Timedelta(days=FIT_DAYS))].dropna(subset=[f"y_{h}"])
    if part.index.get_level_values(0).nunique() < MIN_FIT_MINUTES:
        return None
    X, y = part[list(INPUTS)], part[f"y_{h}"]
    return {"ridge": Ridge(alpha=RIDGE_ALPHA).fit(X.fillna(0.0), y), "gbm": HistGradientBoostingRegressor(**GBM).fit(X, y), "rows": int(len(part))}


def _model_path(state: Path, day: pd.Timestamp, u: str, h: int) -> Path:
    return Path(state) / "models" / f"{day:%Y-%m-%d}" / f"{u}_{h}.joblib"


def _pred_path(state: Path, day: pd.Timestamp, u: str) -> Path:
    return Path(state) / "preds" / f"{day:%Y-%m-%d}" / f"{u}.parquet"


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> dict:
    """Fits each day's models once, then writes the predictions of every finished hour of that day not written yet."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    hours = sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(state) / "minutes").glob("*/*.parquet"))
    if not hours:
        return {"fitted": 0, "minutes": 0}
    fitted = written = 0
    for day in sorted({h.floor("D") for h in hours}):
        done = {u: (pd.read_parquet(_pred_path(state, day, u)) if _pred_path(state, day, u).exists() else None) for u in tl.UNIVERSES}
        last_bar = max(h for h in hours if h.floor("D") == day) + pd.Timedelta(minutes=59)
        if all(v is not None and len(v) and v["t"].max() >= last_bar for v in done.values()):
            continue
        need_fit = [(u, h) for u in tl.UNIVERSES for h in TARGETS if not _model_path(state, day, u, h).exists()]
        m = load(state, day - pd.Timedelta(days=FIT_DAYS if need_fit else 0, hours=2), day + pd.Timedelta(days=1))
        if not m:
            continue
        for u in tl.UNIVERSES:
            cols = [c for c in m["mid"].columns if tl.universe_of(c) == u]
            if not cols:
                continue
            d = long_frame(features(m, cols))
            models = {}
            for h in TARGETS:
                mp = _model_path(state, day, u, h)
                if not mp.exists():
                    mp.parent.mkdir(parents=True, exist_ok=True)
                    joblib.dump(fit_day(day, d, h), mp)
                    fitted += 1
                models[h] = joblib.load(mp)
            t = d.index.get_level_values(0)
            seen = done[u]["t"].max() if done[u] is not None and len(done[u]) else day - pd.Timedelta(minutes=1)
            new = d[(t > seen) & (t >= day) & (t < day + pd.Timedelta(days=1)) & (t + pd.Timedelta(minutes=1) <= now)]
            if not len(new) or all(v is None for v in models.values()):
                continue
            out = pd.DataFrame({"t": new.index.get_level_values(0), "coin": new.index.get_level_values(1)})
            X = new[list(INPUTS)]
            for h, mm in models.items():
                if mm is not None:
                    out[f"ridge_{h}"], out[f"gbm_{h}"] = mm["ridge"].predict(X.fillna(0.0)), mm["gbm"].predict(X)
            pp = _pred_path(state, day, u)
            pp.parent.mkdir(parents=True, exist_ok=True)
            (pd.concat([done[u], out], ignore_index=True) if done[u] is not None else out).to_parquet(pp, index=False)   # earlier rows are carried over unchanged
            written += len(out)
    return {"fitted": fitted, "minutes": written}


# ------------------------------------------------------------------------------------------------ reading 1
def score(state: Path = STATE) -> dict:
    """Daily correlation of prediction with outcome, per universe, model and target."""
    rows = []
    for dp in sorted((Path(state) / "preds").glob("*")):
        day = pd.Timestamp(dp.name)
        m = load(state, day - pd.Timedelta(hours=2), day + pd.Timedelta(days=1, hours=1))
        if not m:
            continue
        for u in tl.UNIVERSES:
            pp = _pred_path(state, day, u)
            if not pp.exists():
                continue
            pr = pd.read_parquet(pp).set_index(["t", "coin"])
            f = features(m, [c for c in m["mid"].columns if tl.universe_of(c) == u])
            for h in TARGETS:
                y = f[f"y_{h}"].stack(future_stack=True).reindex(pr.index)
                for name in MODELS:
                    col = f"{name}_{h}"
                    if col in pr:
                        both = pd.concat([pr[col], y], axis=1).dropna()
                        if len(both) >= MIN_SCORE_ROWS:
                            rows.append({"day": str(day.date()), "universe": u, "model": name, "h": h, "ic": float(both.iloc[:, 0].corr(both.iloc[:, 1])), "n": int(len(both))})
    d = pd.DataFrame(rows, columns=["day", "universe", "model", "h", "ic", "n"])
    cells = []
    for (u, name, h), g in d.groupby(["universe", "model", "h"]):
        x = g.sort_values("day")["ic"].reset_index(drop=True)
        k = tl.look(len(x))
        c = {"universe": u, "signal": f"{name}_{h}m", "hold_h": 0, "days": int(len(x)), "ic_days": int(len(x)), "ic": float(x.mean()), "t_ic": tl._t(x), "look_days": k, "book": False, "timing": False}
        if k:
            t = tl._t(x.iloc[:k])
            c["look_t_ic"], c["timing"] = t, bool(abs(t) >= tl.T_BAR and tl._halves_agree(x.iloc[:k] * np.sign(t)))
        cells.append(c)
    days = max((c["days"] for c in cells), default=0)
    out = {"scored": str(pd.Timestamp.now(tz="UTC")), "days": days, "look_days": tl.look(days), "cells": cells}
    out["candidates"] = tl.record_verdicts(state, out)
    Path(state).mkdir(parents=True, exist_ok=True)
    (Path(state) / "summary.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


# ------------------------------------------------------------------------------------------------ reading 2
def order_shadow(runner: str = "stack_max", state: Path = STATE, exec_dir: Path = exec_meter.EXEC, tape: Path = tl.TAPE) -> dict:
    """What the waiting rule would have saved on the runner's real orders. Running figures until the registered reading falls due."""
    o = exec_meter.orders(Path(exec_dir) / runner / "journal.jsonl")
    if not len(o):
        return {"runner": runner, "cycles": 0}
    o["t"] = pd.to_datetime(o["t"], utc=True).dt.tz_localize(None)
    preds = {}
    for day in sorted({t.floor("D") for t in o["t"]}):
        pp = _pred_path(state, day, "crypto")
        if pp.exists():
            d = pd.read_parquet(pp)
            if "ridge_15" in d:
                preds[day] = d.set_index(["t", "coin"])["ridge_15"]
    mids = exec_meter.Mids(tape)
    rows = []
    for t, coin, side, usd in zip(o["t"], o["coin"], o["side"], o["usd"]):
        p = preds.get(t.floor("D"))
        pred = p.get((t.floor("min") - pd.Timedelta(minutes=1), coin), np.nan) if p is not None else np.nan
        a, b = mids.at(coin, t), mids.at(coin, t + pd.Timedelta(seconds=WAIT_S))
        move = side * (b / a - 1) * 1e4 if np.isfinite(a) and np.isfinite(b) else np.nan       # against the order when positive: waiting would have cost this
        if np.isfinite(pred) and np.isfinite(move):
            wait = side * pred < 0
            rows.append({"cycle": t, "usd": usd, "wait": wait, "saving": -move * usd if wait else 0.0})
    d = pd.DataFrame(rows, columns=["cycle", "usd", "wait", "saving"])
    if not len(d):
        return {"runner": runner, "cycles": 0}
    g = d.groupby("cycle")
    per = g["saving"].sum() / g["usd"].sum()
    mean, se = exec_meter._mean_se(per)
    return {"runner": runner, "cycles": int(len(per)), "orders": int(len(d)), "waited_share": float(d["wait"].mean()), "saving_bp": mean, "se_bp": se}


def tick(state: Path = STATE) -> dict:
    out = {"bars": update(state=state)}
    out.update(run(state))
    p = Path(state) / "summary.json"
    if not p.exists() or (pd.Timestamp.now(tz="UTC") - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["scored"])).total_seconds() >= tl.SCORE_EVERY_H * 3600:
        s = score(state)
        s["order_shadow"] = order_shadow(state=state)
        p.write_text(json.dumps(s, indent=1, default=str), encoding="utf-8")
        out["scored_days"] = s["days"]
    return out


def status_line(state: Path = STATE) -> str:
    p = Path(state) / "summary.json"
    if not p.exists():
        return ""
    s = json.loads(p.read_text(encoding="utf-8"))
    cand = "; ".join(f"{v['signal']} {v['universe']}" for v in s.get("candidates", []))
    sh = s.get("order_shadow") or {}
    use = f" Waiting rule on {sh['runner']}: {sh['cycles']} cycles so far, read once at 60." if sh.get("cycles") else ""
    return f"Timing model: {s.get('days', 0)} scored days of minutes, first look at {tl.CHECKPOINT_DAYS[0]}. " + (f"Candidates: {cand}." if cand else "No verdict yet.") + use


def table(s: dict) -> str:
    rows = ["Running figures below decide nothing before a look.", f"{'univ':6} {'model':10} {'days':>4} {'IC':>7} {'t':>6}"]
    rows += [f"{c['universe']:6} {c['signal']:10} {c['days']:>4} {c['ic']:>+7.4f} {c['t_ic']:>+6.2f}" for c in s.get("cells", [])]
    sh = s.get("order_shadow") or {}
    if sh.get("cycles"):
        rows.append(f"waiting rule, {sh['runner']}: {sh['cycles']} cycles, {sh['orders']} orders, waited on {sh['waited_share']:.0%}, saving {sh['saving_bp']:+.1f} bp of traded dollars (se {sh['se_bp']:.1f})")
    return "\n".join(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="all", choices=["all", "show"])
    a = ap.parse_args()
    if a.cmd == "all":
        print(json.dumps(tick(), default=str))
    p = STATE / "summary.json"
    if p.exists():
        print(table(json.loads(p.read_text(encoding="utf-8"))))
    print(status_line())


if __name__ == "__main__":
    main()
