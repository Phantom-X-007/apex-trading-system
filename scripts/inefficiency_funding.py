"""Run Study 1 (funding-settlement mechanics; registration docs/pending/inefficiency_funding_mechanics.md).

  python scripts/inefficiency_funding.py --root <data> --reports <reports> dev       M1, M2, M3 development grid, M4 development
  python scripts/inefficiency_funding.py --root <data> --reports <reports> holdout   records the opening, then the holdout (once)

Results: <reports>/inefficiency/funding_<phase>.json. Read-only on markets; HL fundingHistory for M4 event windows is fetched through
the shared rate budget and cached.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe  # noqa: E402
from apex.hl_edge import FIRM_VAR_SR  # noqa: E402
from apex.strategies import funding_mechanics as F  # noqa: E402
from apex.strategies import inefficiency_data as D  # noqa: E402
from apex.trials import REGISTRY_TRIALS  # noqa: E402
from apex.validation.overfit import pbo_cscv  # noqa: E402

DEV = (pd.Timestamp("2025-11-01"), pd.Timestamp("2026-07-01"))
HOLD = (pd.Timestamp("2026-07-01"), pd.Timestamp("2026-11-01"))
TAPE = (pd.Timestamp("2026-11-05"), pd.Timestamp("2026-11-26"))
LEADS = (0, 1, 5, 10, 15, 30, 60)
N_VARIANTS = 27
HOLDOUT_NAME = "ineff-funding-2026-11-26/M3+M4"


def ms(t: pd.Timestamp) -> int:
    return int(t.value // 1_000_000)


def load_coin(root: Path, coin: str) -> dict:
    b = root / "inefficiency" / "binance"
    s = D.binance_symbol(coin)
    fr = pd.read_parquet(b / "fundingRate" / f"{s}.parquet")
    fr.index = (fr.index.to_numpy("int64") // F.MIN) * F.MIN
    fr = fr[~fr.index.duplicated()].sort_index()
    out = {"fr": fr}
    for k, name in (("premiumIndexKlines", "prem"), ("klines", "kl"), ("indexPriceKlines", "idx"), ("markPriceKlines", "mark")):
        out[name] = pd.read_parquet(b / k / f"{s}.parquet")
    j = out["kl"].index.intersection(out["idx"].index)
    out["basis_o"] = j.to_numpy("int64")
    out["basis"] = np.log(out["kl"].loc[j, "c"].to_numpy(float) / out["idx"].loc[j, "c"].to_numpy(float))
    hp = root / "inefficiency" / "hl" / "funding" / f"{coin}.parquet"
    out["hl_raw"] = pd.read_parquet(hp) if hp.exists() else pd.DataFrame(columns=["rate", "premium"])
    out["hl"] = F.hl_hour_index(out["hl_raw"]) if len(out["hl_raw"]) else pd.Series(dtype=float)
    return out


def preds(c: dict, consts: str) -> dict:
    return {L: F.predict_binance(c["prem"], c["fr"], L, consts) for L in LEADS}


def in_window(idx, w) -> np.ndarray:
    i = np.asarray(idx, dtype="int64")
    return (i >= ms(w[0])) & (i < ms(w[1]))


# ------------------------------------------------------------------ M1
def m1(coins: dict, P: dict) -> dict:
    res = {}
    for name, w in (("dev", DEV), ("holdout", HOLD)):
        for L in LEADS:
            pr, rl, bl = [], [], []
            for c, d in coins.items():
                p = P[c][L]
                m = in_window(p.index, w)
                pr.append(p.loc[m, "pred"])
                rl.append(p.loc[m, "rate"])
                bl.append(d["fr"]["rate"].shift(1).loc[p.index[m]])
            res[f"{name}/lead{L}"] = F.predictability(pd.concat(pr, ignore_index=True), pd.concat(rl, ignore_index=True),
                                                      pd.concat(bl, ignore_index=True))
    return res


def choose_consts(coins: dict) -> tuple:
    mae = {}
    for k in F.CONSTS:
        e = []
        for c, d in coins.items():
            p = F.predict_binance(d["prem"], d["fr"], 0, k)
            m = in_window(p.index, DEV)
            e.append(np.abs(p.loc[m, "err"].dropna().to_numpy()))
        mae[k] = float(np.concatenate(e).mean() * 1e4)
    return min(mae, key=mae.get), mae


def hl_m1(root: Path, coins: dict) -> dict:
    """HL ctx predicted funding at S - x vs the fundingHistory rate at S, on the tape window."""
    out = {}
    rows = {x: ([], [], []) for x in (1, 5, 15, 30, 59)}
    for c, d in coins.items():
        ctx = D.load_tape(root / "inefficiency" / "tape", "ctx", c)
        hl = d["hl"]
        if not len(ctx) or not len(hl):
            continue
        ctx = ctx.dropna(subset=["funding"]).sort_values("time")
        s = hl.index[(hl.index >= ms(TAPE[0])) & (hl.index < ms(TAPE[1]))].to_numpy("int64")
        for x in rows:
            p = F.hl_predict_from_ctx(ctx["time"].to_numpy("int64"), ctx["funding"].to_numpy(float), s, x)
            rows[x][0].append(pd.Series(p))
            rows[x][1].append(pd.Series(hl.loc[s].to_numpy(float)))
            rows[x][2].append(pd.Series(hl.shift(1).loc[s].to_numpy(float)))
    for x, (p, r, b) in rows.items():
        if p:
            out[f"lead{x}"] = F.predictability(pd.concat(p, ignore_index=True), pd.concat(r, ignore_index=True),
                                               pd.concat(b, ignore_index=True))
    return out


# ------------------------------------------------------------------ M2
def bucket(v: np.ndarray) -> np.ndarray:
    a = np.abs(v) * 1e4
    return np.where(a <= F.PINNED_BP, "pinned", np.where(a <= 5.0, "1.5-5bp", ">5bp"))


def m2_binance(coins: dict, P: dict) -> dict:
    res = {}
    for series in ("perp", "basis"):
        frames = []
        for c, d in coins.items():
            s = d["fr"].index.to_numpy("int64")
            if series == "perp":
                wr = F.window_returns(d["kl"].index.to_numpy("int64"), d["kl"]["c"].to_numpy(float), s)
            else:
                wr = F.window_returns(d["basis_o"], d["basis"], s, log_price=False)
            for a, b in F.DRIFT_WINDOWS:
                lead = max(-a, 0)
                lead = min(LEADS, key=lambda L: abs(L - lead) if L >= lead else 10 ** 9)
                p = P[c][lead]["pred"].to_numpy(float)
                frames.append(pd.DataFrame({"settle": s, "coin": c, "win": f"{a}:{b}", "v": np.sign(p) * wr[f"{a}:{b}"].to_numpy(),
                                            "bucket": bucket(p)}))
        df = pd.concat(frames, ignore_index=True)
        for name, w in (("dev", DEV), ("holdout", HOLD)):
            sub = df[in_window(df["settle"], w)]
            for bk in ("pinned", "1.5-5bp", ">5bp", "all"):
                ss = sub if bk == "all" else sub[sub["bucket"] == bk]
                if not len(ss):
                    continue
                pv = ss.pivot_table(index=["settle", "coin"], columns="win", values="v")
                t = F.cluster_t(pv)
                res[f"{series}/{name}/{bk}"] = {k: {kk: (None if not np.isfinite(vv) else float(vv)) for kk, vv in v.items()}
                                                for k, v in t.to_dict("index").items()}
    return res


def hl_minute_mid(root: Path, coin: str) -> pd.Series:
    bbo = D.load_tape(root / "inefficiency" / "tape", "bbo", coin)
    if not len(bbo):
        return pd.Series(dtype=float)
    mid = (bbo["bid"] + bbo["ask"]) / 2
    minute = (bbo["time"].to_numpy("int64") // F.MIN) * F.MIN
    return pd.Series(mid.to_numpy(float)).groupby(minute).last()       # last mid in the minute = the minute's close; labelled by open


def m2_hl(root: Path, coins: dict, P: dict) -> dict:
    """HL perp drift around Binance settlements (tape 1m mids; 15m candles) and around HL's own hours (tape, ctx predicted rate)."""
    res = {}
    frames, frames15, own = [], [], []
    for c, d in coins.items():
        mm = hl_minute_mid(root, c)
        s = d["fr"].index.to_numpy("int64")
        # Binance's own archive for November is daily klines only; settlements there come from its 8 h / 4 h clock, predicted at S - 5
        nov = d["prem"].index[d["prem"].index >= ms(TAPE[0])]
        if len(mm):
            iv = float(d["fr"]["interval_h"].iloc[-1])
            sched = np.arange(ms(TAPE[0]), ms(TAPE[1]), int(iv * F.HOUR), dtype="int64")
            st = pd.DataFrame({"rate": np.nan, "interval_h": iv}, index=sched)
            pr = F.predict_binance(d["prem"], st, 5)["pred"].to_numpy(float)
            wr = F.window_returns(mm.index.to_numpy("int64"), mm.to_numpy(float), sched)
            for a, b in F.DRIFT_WINDOWS:
                frames.append(pd.DataFrame({"settle": sched, "coin": c, "win": f"{a}:{b}", "v": np.sign(pr) * wr[f"{a}:{b}"].to_numpy(),
                                            "bucket": bucket(pr)}))
            ctx = D.load_tape(root / "inefficiency" / "tape", "ctx", c).dropna(subset=["funding"])
            hrs = np.arange(ms(TAPE[0]), ms(TAPE[1]), F.HOUR, dtype="int64")
            hp = F.hl_predict_from_ctx(ctx["time"].to_numpy("int64"), ctx["funding"].to_numpy(float), hrs, 5)
            wo = F.window_returns(mm.index.to_numpy("int64"), mm.to_numpy(float), hrs, ((-10, -1), (-1, 0), (0, 1), (1, 10)))
            for col in wo.columns:
                own.append(pd.DataFrame({"settle": hrs, "coin": c, "win": col, "v": np.sign(hp - 1.25e-5) * wo[col].to_numpy(),
                                         "bucket": np.where(np.abs(hp - 1.25e-5) * 1e4 <= 0.05, "pinned", "active")}))
        cp = root / "inefficiency" / "hl" / "candles_15m" / f"{c}.parquet"
        if cp.exists():
            cd = pd.read_parquet(cp)
            if len(cd):
                m = s >= int(cd.index.min()) + F.HOUR
                pr = P[c][15]["pred"].to_numpy(float)[m]
                wr = F.window_returns(cd.index.to_numpy("int64"), cd["c"].to_numpy(float), s[m], ((-15, 0), (0, 15)), bar_ms=15 * F.MIN)
                for col in wr.columns:
                    frames15.append(pd.DataFrame({"settle": s[m], "coin": c, "win": col, "v": np.sign(pr) * wr[col].to_numpy(),
                                                  "bucket": bucket(pr)}))
    for key, fr in (("hl_tape_1m", frames), ("hl_candles_15m", frames15), ("hl_own_hour", own)):
        if not fr:
            continue
        df = pd.concat(fr, ignore_index=True)
        for bk in sorted(df["bucket"].unique()) + ["all"]:
            ss = df if bk == "all" else df[df["bucket"] == bk]
            pv = ss.pivot_table(index=["settle", "coin"], columns="win", values="v")
            t = F.cluster_t(pv)
            res[f"{key}/{bk}"] = {k: {kk: (None if not np.isfinite(vv) else float(vv)) for kk, vv in v.items()}
                                  for k, v in t.to_dict("index").items()}
    return res


# ------------------------------------------------------------------ M3
def run_variant(coins: dict, P: dict, x: int, y: int, th: float, w, tier=F.PRODUCTION, mult=1.0, placebo_preds=None) -> pd.DataFrame:
    out = []
    for c, d in coins.items():
        if not len(d["hl"]):
            continue
        m = in_window(d["fr"].index, w)
        st = d["fr"][m]
        pbl = {x: (placebo_preds[c] if placebo_preds is not None else P[c][x]["pred"].to_numpy(float))[m]}
        out.append(F.capture_trades(c, st, pbl, d["hl"], d["basis_o"], d["basis"], x, y, th, tier, mult,
                                    placebo=placebo_preds is not None))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def days(w) -> pd.DatetimeIndex:
    return pd.date_range(w[0], w[1] - pd.Timedelta(days=1), freq="D")


def stats(tr: pd.DataFrame, w) -> dict:
    r = F.daily_book(tr, days(w))
    o = {"captures": int(len(tr)), "sharpe": F.ann_sharpe(r), "mean_daily_bp": float(r.mean() * 1e4),
         "total_bp_per_slot": float(r.sum() * 1e4)}
    if len(tr):
        for k in ("funding", "basis", "cost", "pnl"):
            o[f"mean_{k}_bp"] = float(tr[k].mean() * 1e4)
        o["win_rate"] = float((tr["pnl"] > 0).mean())
    return o


def m3_dev(coins: dict, P: dict) -> dict:
    grid, series = {}, {}
    for x in F.GRID_X:
        for y in F.GRID_Y:
            for th in F.GRID_THETA:
                tr = run_variant(coins, P, x, y, th, DEV)
                key = f"x{x}_y{y}_th{th}"
                grid[key] = stats(tr, DEV)
                series[key] = F.daily_book(tr, days(DEV))
    perf = pd.DataFrame(series)
    best = max(grid, key=lambda k: (np.nan_to_num(grid[k]["sharpe"], nan=-9), grid[k]["captures"]))
    pbo = pbo_cscv(perf.to_numpy(), 16)
    # break-even: the mean funding + basis per capture over all settlements with no threshold (what any fee level must beat)
    raw = run_variant(coins, P, 30, 30, 0.0, DEV, mult=0.0)
    be = {"mean_gross_bp_all": float(raw["pnl"].mean() * 1e4) if len(raw) else None,
          "p90_abs_funding_bp": float(np.percentile(np.abs(raw["funding"]) * 1e4, 90)) if len(raw) else None,
          "share_gross_above_prod_cost": float((raw["pnl"] > np.array([F.round_trip_cost(c) for c in raw["coin"]])).mean())
          if len(raw) else None}
    return {"grid": grid, "selected": best, "pbo": pbo, "breakeven": be}


def m3_hold(coins: dict, P: dict, key: str, seed: int = 0, dev_tape_haircut_bp: float = 0.0) -> dict:
    x, y, th = int(key.split("_")[0][1:]), int(key.split("_")[1][1:]), float(key.split("_")[2][2:])
    tr = run_variant(coins, P, x, y, th, HOLD)
    # Judged cost stresses keep the SAME trades (the selected rule's entries) and charge more; the re-thresholded runs, where the
    # entry bar moves with the cost, are information only.
    same_base = tr.assign(cost=[F.round_trip_cost(c, F.BASE) for c in tr["coin"]]) if len(tr) else tr
    if len(tr):
        same_base = same_base.assign(pnl=tr["pnl"] + tr["cost"] - same_base["cost"])
    same_2x = tr.assign(pnl=tr["pnl"] - tr["cost"], cost=2 * tr["cost"]) if len(tr) else tr
    o = {"selected": key, "production": stats(tr, HOLD), "base_same_trades": stats(same_base, HOLD),
         "double_cost_same_trades": stats(same_2x, HOLD),
         "base_rethresholded": stats(run_variant(coins, P, x, y, th, HOLD, F.BASE), HOLD),
         "double_cost_rethresholded": stats(run_variant(coins, P, x, y, th, HOLD, F.PRODUCTION, 2.0), HOLD)}
    hc = (dev_tape_haircut_bp or 0.0) * 1e-4
    o["production_tape_haircut"] = stats(tr.assign(pnl=tr["pnl"] + hc), HOLD) if len(tr) else stats(tr, HOLD)
    r = F.daily_book(tr, days(HOLD))
    o["psr"] = probabilistic_sharpe(r)
    o["dsr"] = deflated_sharpe(r, REGISTRY_TRIALS + N_VARIANTS, FIRM_VAR_SR)
    rng = np.random.default_rng(seed)
    sh = []
    if len(tr):
        raw = (tr["funding"] + tr["basis"]) / tr["d"]
        for _ in range(200):
            dd = rng.choice([-1.0, 1.0], len(tr))
            t2 = tr.assign(pnl=dd * raw - tr["cost"])
            sh.append(F.ann_sharpe(F.daily_book(t2, days(HOLD))))
    o["c2_random_dir_p95"] = float(np.nanpercentile(sh, 95)) if sh else None
    plc = {}
    for c, d in coins.items():
        st = d["fr"]
        out = np.full(len(st), np.nan)
        for h in np.unique(st["interval_h"].dropna()):
            m = (st["interval_h"] == h).to_numpy()
            p = F.predict_binance(d["prem"], st[m], h * 30 + x)
            out[m] = p["pred"].to_numpy(float)
        plc[c] = out
    pt = run_variant(coins, P, x, y, th, HOLD, placebo_preds=plc)
    o["c1_placebo"] = stats(pt, HOLD)
    return o


def tape_terms(root: Path, coins: dict, x: int, y: int) -> dict:
    """The two terms the long window cannot see, on the tape window: d-signed change of ln(H/O) and of ln(I_B/O) over each hold,
    with d from the predicted spread (the capture's own direction rule, no threshold)."""
    rows = []
    for c, d in coins.items():
        ctx = D.load_tape(root / "inefficiency" / "tape", "ctx", c).dropna(subset=["mid", "oracle"])
        if not len(ctx) or not len(d["hl"]):
            continue
        minute = (ctx["time"].to_numpy("int64") // F.MIN) * F.MIN
        g = pd.DataFrame({"m": minute, "ho": np.log(ctx["mid"] / ctx["oracle"]).to_numpy(), "o": ctx["oracle"].to_numpy()}).groupby("m").last()
        io_idx = d["idx"].index.intersection(g.index)
        io = np.log(d["idx"].loc[io_idx, "c"].to_numpy(float) / g.loc[io_idx, "o"].to_numpy(float))
        iv = float(d["fr"]["interval_h"].iloc[-1])
        sched = np.arange(ms(TAPE[0]), ms(TAPE[1]), int(iv * F.HOUR), dtype="int64")
        st = pd.DataFrame({"rate": np.nan, "interval_h": iv}, index=sched)
        p = F.predict_binance(d["prem"], st, x)["pred"].to_numpy(float)
        fh = F.last_at_or_before(d["hl"].index.to_numpy("int64"), d["hl"].to_numpy(float), sched - x * F.MIN)
        dsign = np.sign(p - fh * ((x + y) // 60 + 1))
        # ln(H/O) and ln(I/O) are sampled once a minute (ctx every 60 s): the bar "ending" at t is the last reading in the minute before
        e0, e1 = sched - x * F.MIN, sched + y * F.MIN
        dho = F.close_at(g.index.to_numpy("int64"), g["ho"].to_numpy(float), e1, tol_ms=60_000) - \
            F.close_at(g.index.to_numpy("int64"), g["ho"].to_numpy(float), e0, tol_ms=60_000)
        dio = F.close_at(io_idx.to_numpy("int64"), io, e1, tol_ms=60_000) - F.close_at(io_idx.to_numpy("int64"), io, e0, tol_ms=60_000)
        bb = F.close_at(d["basis_o"], d["basis"], e1) - F.close_at(d["basis_o"], d["basis"], e0)
        rows.append(pd.DataFrame({"coin": c, "hl_prem": dsign * dho, "io": -dsign * dio, "basis": -dsign * bb}))
    df = pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()
    return {k: {"mean_bp": float(df[k].mean() * 1e4), "sd_bp": float(df[k].std() * 1e4), "n": int(df[k].notna().sum())}
            for k in ("hl_prem", "io", "basis")} if len(df) else {}


# ------------------------------------------------------------------ M4
def m4(root: Path, w_list, cost_mult=1.0, fetch=True) -> dict:
    b = root / "inefficiency" / "binance"
    coins = json.loads((b / "overlap_coins.json").read_text())
    sym2coin = {D.binance_symbol(c): c for c in coins}
    ev_rows, pinned = [], {}
    for p in sorted((b / "fundingRate").glob("*.parquet")):
        s = p.stem
        if s not in sym2coin:
            continue
        fr = pd.read_parquet(p)
        fr.index = (fr.index.to_numpy("int64") // F.MIN) * F.MIN
        pinned[s] = F.pinned_share(fr["rate"].to_numpy(), fr["interval_h"].to_numpy())
        ev = F.interval_events(fr)
        ev = ev[np.any([in_window(ev.index, w) for _n, w in w_list], axis=0)] if len(ev) else ev   # only the windows asked for
        for t, r in ev.iterrows():
            ev_rows.append({"symbol": s, "coin": sym2coin[s], "t": int(t), "rate": float(r["rate"]), "prev_h": float(r["prev_interval"]),
                            "fr": fr})
    out = {"n_symbols": len(pinned), "pinned_share_median": float(np.nanmedian(list(pinned.values()))) if pinned else None,
           "events_total": len(ev_rows)}
    cache = root / "inefficiency" / "hl" / "funding_events"
    cost = F.PRODUCTION
    rt = cost_mult * (2 * (cost.bn_taker + 5e-4) + 2 * (cost.hl_taker + 10e-4))
    trades = []
    for e in ev_rows:
        cp = cache / f"{e['coin']}_{e['t']}.parquet"
        if cp.exists():
            hl = pd.read_parquet(cp)
        elif fetch:
            hl = D.hl_funding(e["coin"], e["t"] - 24 * F.HOUR, e["t"] + 26 * F.HOUR)
            cp.parent.mkdir(parents=True, exist_ok=True)
            hl.to_parquet(cp)
        else:
            continue
        if not len(hl):
            continue
        hh = F.hl_hour_index(hl)
        prem_h = pd.Series(hl["premium"].to_numpy(float), index=(hl.index.to_numpy("int64") // F.HOUR) * F.HOUR)
        prem_h = prem_h[~prem_h.index.duplicated()]
        fh_ph = F.last_at_or_before(hh.index.to_numpy("int64"), hh.to_numpy(float), np.array([e["t"]]))[0]
        fb_ph = e["rate"] / e["prev_h"]
        if not np.isfinite(fh_ph):
            continue
        d = np.sign(fb_ph - fh_ph)
        fr = e["fr"]
        bp = root / "inefficiency" / "binance" / "premium1h" / f"{e['symbol']}.parquet"
        pb = pd.read_parquet(bp) if bp.exists() else None
        for H in (8, 24):
            t0, t1 = e["t"] + F.MIN, e["t"] + F.MIN + H * F.HOUR
            fb, _ = F.sum_between(fr.index.to_numpy("int64"), fr["rate"].to_numpy(float), np.array([t0]), np.array([t1]))
            fhs, nh = F.sum_between(hh.index.to_numpy("int64"), hh.to_numpy(float), np.array([t0]), np.array([t1]))
            fund = d * (fb[0] - fhs[0])
            dpb = np.nan
            if pb is not None and len(pb):
                v0 = F.close_at(pb.index.to_numpy("int64"), pb["c"].to_numpy(float), np.array([e["t"]]), F.HOUR)
                v1 = F.close_at(pb.index.to_numpy("int64"), pb["c"].to_numpy(float), np.array([e["t"] + H * F.HOUR]), F.HOUR)
                dpb = float(v1[0] - v0[0])
            ph0 = prem_h.get(e["t"], np.nan)
            ph1 = prem_h.get(e["t"] + H * F.HOUR, np.nan)
            price = -d * ((dpb if np.isfinite(dpb) else 0.0) - ((ph1 - ph0) if np.isfinite(ph1) and np.isfinite(ph0) else 0.0))
            trades.append({"coin": e["coin"], "t": e["t"], "H": H, "d": d, "spread_ph_bp": (fb_ph - fh_ph) * 1e4,
                           "funding": fund, "price": price, "pnl": fund + price - rt, "basis_known": bool(np.isfinite(dpb))})
    tr = pd.DataFrame(trades)
    out["events_with_hl"] = int(tr["t"].nunique()) if len(tr) else 0
    for name, w in w_list:
        for H in (8, 24):
            sub = tr[(tr["H"] == H) & in_window(tr["t"], w)] if len(tr) else tr
            if not len(sub):
                out[f"{name}/H{H}"] = {"n": 0}
                continue
            dd = sub.assign(day=pd.to_datetime(sub["t"], unit="ms").dt.floor("D")).groupby("day")["pnl"].mean()
            tt = float(dd.mean() / (dd.std(ddof=1) / np.sqrt(len(dd)))) if len(dd) > 1 and dd.std(ddof=1) > 0 else float("nan")
            out[f"{name}/H{H}"] = {"n": int(len(sub)), "days": int(len(dd)), "mean_pnl_bp": float(sub["pnl"].mean() * 1e4),
                                   "mean_funding_bp": float(sub["funding"].mean() * 1e4), "mean_price_bp": float(sub["price"].mean() * 1e4),
                                   "t_days": tt, "funding_leg_positive_share": float((sub["funding"] > 0).mean()),
                                   "cost_bp": rt * 1e4}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["dev", "holdout"])
    ap.add_argument("--root", default=str(REPO / "data"))
    ap.add_argument("--reports", default=str(REPO / "reports"))
    ap.add_argument("--coins", default="", help="debug only: a comma list instead of U20 (never for the holdout)")
    a = ap.parse_args(argv)
    root, rep = Path(a.root), Path(a.reports)
    (rep / "inefficiency").mkdir(parents=True, exist_ok=True)
    use = [c for c in a.coins.split(",") if c] if a.coins else list(D.U20)
    if a.phase == "holdout" and use != list(D.U20):
        raise SystemExit("the holdout runs on the registered U20 only")
    coins = {c: load_coin(root, c) for c in use}
    consts, mae = choose_consts(coins)
    P = {c: preds(d, consts) for c, d in coins.items()}
    if a.phase == "dev":
        res = {"consts": consts, "consts_dev_mae_bp": mae, "hl_coverage": {c: int(len(d["hl"])) for c, d in coins.items()}}
        res["m1_binance"] = {k: v for k, v in m1(coins, P).items() if k.startswith("dev")}
        res["m1_hl_tape"] = hl_m1(root, coins)
        res["m2_binance_dev"] = {k: v for k, v in m2_binance(coins, P).items() if "/dev/" in k}
        res["m2_hl"] = m2_hl(root, coins, P)
        res["m3_dev"] = m3_dev(coins, P)
        sel = res["m3_dev"]["selected"]
        x, y = int(sel.split("_")[0][1:]), int(sel.split("_")[1][1:])
        res["m3_tape_terms"] = tape_terms(root, coins, x, y)
        res["m4_dev"] = m4(root, [("dev", DEV)])
        (rep / "inefficiency" / "funding_dev.json").write_text(json.dumps(res, indent=1, default=str))
        print(json.dumps({"selected": sel, "dev": res["m3_dev"]["grid"][sel], "pbo": res["m3_dev"]["pbo"]}, indent=1, default=str))
        return 0
    from apex.validation.holdout import open_once
    dev = json.loads((rep / "inefficiency" / "funding_dev.json").read_text())
    open_once(HOLDOUT_NAME, rep / "inefficiency_holdouts_opened.txt", __file__)
    res = {"m1_binance": {k: v for k, v in m1(coins, P).items() if k.startswith("holdout")},
           "m2_binance_holdout": {k: v for k, v in m2_binance(coins, P).items() if "/holdout/" in k},
           "m3_holdout": m3_hold(coins, P, dev["m3_dev"]["selected"], dev_tape_haircut_bp=min(
               0.0, dev["m3_tape_terms"]["hl_prem"]["mean_bp"] + dev["m3_tape_terms"]["io"]["mean_bp"])),
           "m4": m4(root, [("dev", DEV), ("holdout", HOLD)])}
    (rep / "inefficiency" / "funding_holdout.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res["m3_holdout"], indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
