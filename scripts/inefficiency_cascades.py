"""Run Study 2 (liquidation cascades; registration docs/pending/inefficiency_liquidation_cascades.md).

  python scripts/inefficiency_cascades.py dev --root <data> --tape <data>/hl/tape --reports <reports>
  python scripts/inefficiency_cascades.py holdout ...          records the opening first, then runs the selected variants once
  python scripts/inefficiency_cascades.py long --m1 <data>/m1  the lower-fidelity 1-minute-bar replication (its own dev/holdout)

Results: <reports>/inefficiency/cascades_<phase>.json. Public data only.
"""
from __future__ import annotations

import argparse
import json
import sys
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe  # noqa: E402
from apex.hl_edge import FIRM_VAR_SR  # noqa: E402
from apex.strategies import cascade_study as C  # noqa: E402
from apex.strategies import inefficiency_data as D  # noqa: E402
from apex.trials import REGISTRY_TRIALS  # noqa: E402
from apex.validation.overfit import pbo_cscv  # noqa: E402

DEV_DAYS = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-11-05", "2026-11-16")]
HOLD_DAYS = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-11-17", "2026-11-26")]
WARM = "2026-11-16"
N_VARIANTS = 36
HOLDOUT_NAME = "ineff-cascades-2026-11-26/H3"
VARIANTS = [(k, h, m) for k in C.K_GRID for h in C.H_GRID_S for m in C.MODES]


def vkey(v) -> str:
    return f"k{v[0]:g}_H{v[1]}_{v[2]}"


# ------------------------------------------------------------------ per-coin load
def load(venue: str, coin: str, root: str, tape: str, days) -> dict:
    root_p = Path(root) / "inefficiency"
    if venue == "hl":
        tr = D.load_tape(root_p / "tape", "trades", coin, days)
        trade = (tr["time"].to_numpy("int64"), tr["px"].to_numpy(float), (tr["px"] * tr["sz"]).to_numpy(float))
        hrs = [h for h in D.tape_hours(Path(tape), "trades") if h.strftime("%Y-%m-%d") in set(days)]
        bbo = D.load_tape(root_p / "tape", "bbo", coin, days).dropna(subset=["bid", "ask"])
        bbo = bbo[(bbo["bid"] > 0) & (bbo["ask"] >= bbo["bid"])]
        quote = (bbo["time"].to_numpy("int64"), bbo["bid"].to_numpy(float), bbo["ask"].to_numpy(float))
        mid = (quote[0], (quote[1] + quote[2]) / 2)
        ctx = D.load_tape(root_p / "tape", "ctx", coin, days).dropna(subset=["funding"])
        fund = (ctx["time"].to_numpy("int64"), ctx["funding"].to_numpy(float), ctx["oi"].to_numpy(float))
    else:
        sym = D.binance_symbol(coin)
        parts = [pd.read_parquet(p) for d in days if (p := root_p / "binance_tape" / "aggtrades" / sym / f"{d}.parquet").exists()]
        tr = pd.concat(parts, ignore_index=True).sort_values("time", kind="mergesort") if parts else pd.DataFrame(columns=["time", "px", "qty"])
        trade = (tr["time"].to_numpy("int64"), tr["px"].to_numpy(float), (tr["px"] * tr["qty"]).to_numpy(float))
        have = sorted({d for d in days if (root_p / "binance_tape" / "aggtrades" / sym / f"{d}.parquet").exists()})
        hrs = [h for d in have for h in pd.date_range(d, periods=24, freq="h")]
        quote = None
        mid = (trade[0], trade[1])
        mparts = [pd.read_parquet(p) for d in days if (p := root_p / "binance_tape" / "metrics" / sym / f"{d}.parquet").exists()]
        m = pd.concat(mparts).sort_index() if mparts else pd.DataFrame(columns=["oi"])
        fund = (m.index.to_numpy("int64"), np.zeros(len(m)), m["oi"].to_numpy(float))
    return {"trade": trade, "hours": hrs, "quote": quote, "mid": mid, "fund": fund}


def exit_fn_for(venue: str, coin: str, data: dict):
    if venue == "hl":
        qt, qb, qa = data["quote"]

        def f(side, t):
            i = np.searchsorted(qt, t, "right") - 1
            if i < 0 or t - qt[i] > 30_000:
                i = np.searchsorted(qt, t, "left")       # stale or none: the next quote (never an older one)
                if i >= len(qt) or qt[i] - t > 60_000:
                    return np.nan
            return qb[i] if side == "buy" else qa[i]
        return f
    tt, tp = data["mid"]
    hs = 1e-4 if coin in ("BTC", "ETH") else 3e-4

    def g(side, t):
        i = np.searchsorted(tt, t, "right") - 1
        if i < 0 or t - tt[i] > 30_000:
            return np.nan
        return tp[i] * (1 - hs) if side == "buy" else tp[i] * (1 + hs)
    return g


def funding_fn_for(venue: str, data: dict):
    ft, fr, _oi = data["fund"]
    if venue == "hl" and len(ft):
        def f(t0, t1):
            hrs = np.arange((t0 // 3_600_000 + 1) * 3_600_000, t1 + 1, 3_600_000)
            if not len(hrs):
                return 0.0
            i = np.searchsorted(ft, hrs - 60_000, "right") - 1     # the predicted rate a minute before the hour (M1: ~exact)
            return float(np.where(i >= 0, fr[np.maximum(i, 0)], 1.25e-5).sum())
        return f

    def g(t0, t1):                                                # Binance: 1 bp at each 00/08/16 crossing, charged as a cost
        n = np.floor(t1 / 28_800_000) - np.floor(t0 / 28_800_000)
        return float(1e-4 * n)
    return g


def oi_confirm(fund, ev_sec: np.ndarray, drop: float = 0.003) -> np.ndarray:
    ft, _fr, oi = fund
    out = np.zeros(len(ev_sec), bool)
    if not len(ft):
        return out
    for j, s in enumerate(np.asarray(ev_sec, dtype="int64") * 1000):
        a = np.searchsorted(ft, s - 60_000, "right") - 1
        b = np.searchsorted(ft, s + 60_000, "right")
        if a >= 0 and b < len(ft) and oi[a] > 0:
            out[j] = oi[b] <= oi[a] * (1 - drop)
    return out


# ------------------------------------------------------------------ per-coin study
def coin_study(args) -> dict:
    venue, coin, root, tape, days, score_days, variants, controls_lp = args
    data = load(venue, coin, root, tape, days)
    t, px, ntl = data["trade"]
    if not len(t):
        return {"venue": venue, "coin": coin, "empty": True}
    grid = C.second_grid(t, px, ntl, data["hours"])
    sig = C.signal_frame(grid)
    score_lo = int(pd.Timestamp(min(score_days)).value // 10 ** 9)
    score_hi = int((pd.Timestamp(max(score_days)) + pd.Timedelta(days=1)).value // 10 ** 9)
    in_score = lambda s: (np.asarray(s) >= score_lo) & (np.asarray(s) < score_hi)  # noqa: E731
    out = {"venue": venue, "coin": coin, "n_trades": int(len(t)), "hours": len(data["hours"]), "events": {}, "fr": {}}
    mt, mp = data["mid"]
    for z in C.Z_GRID:
        for m in C.M_GRID:
            ev = C.detect_events(sig, z, m)
            ev = ev[in_score(ev.index)]
            fr = C.forward_returns(ev.index.to_numpy("int64"), ev["D"].to_numpy(), mt, mp)
            fr["D"] = ev["D"].to_numpy()
            fr["oi_conf"] = oi_confirm(data["fund"], ev.index.to_numpy("int64"))
            fr["zscore"] = ev["zscore"].to_numpy()
            out["fr"][f"z{z:g}_m{m:g}"] = fr.reset_index().rename(columns={"index": "t"}).to_dict("list")
    ev5 = C.detect_events(sig, 5.0, 5.0)
    rv = C.realised_vol_30m(sig)
    c1 = C.matched_controls(sig, ev5, rv, seed=zlib.crc32(f"{venue}|{coin}".encode()))
    c1 = c1[in_score(c1.index)]
    c1fr = C.forward_returns(c1.index.to_numpy("int64"), c1["D"].to_numpy(float), mt, mp)
    out["c1"] = c1fr.reset_index().rename(columns={"index": "t"}).to_dict("list")
    c2 = C.move_no_volume(sig, 5.0)
    c2 = c2[in_score(c2.index)]
    out["c2"] = C.forward_returns(c2.index.to_numpy("int64"), c2["D"].to_numpy(float), mt, mp).reset_index().rename(
        columns={"index": "t"}).to_dict("list")
    if venue == "hl":
        book = D.load_tape(Path(root) / "inefficiency" / "tape", "book", coin, days)
        if len(book):
            dep = C.depth_series(book)
            e5 = ev5[in_score(ev5.index)]
            out["depth_ev"] = depth_rec(dep, e5.index.to_numpy("int64"), e5["D"].to_numpy())
            cc = c1.sample(min(len(c1), 10 * max(len(e5), 1)), random_state=0) if len(c1) else c1
            out["depth_c1"] = depth_rec(dep, cc.index.to_numpy("int64"), cc["D"].to_numpy(float))
    atr = C.atr_series(grid)
    tau = grid.index.to_numpy("int64")
    tau = tau[(tau % C.REPEG_S == 0) & in_score(tau)]
    fees = (C.HL_BASE, C.HL_PROD) if venue == "hl" else (C.BN_BASE, C.BN_PROD)
    xf, ff = exit_fn_for(venue, coin, data), funding_fn_for(venue, data)
    slip = C.extra_slip(coin)
    arms = {"events": (ev5.index.to_numpy("int64"), ev5["D"].to_numpy(float))}
    if controls_lp:
        arms["c1"] = (np.sort(c1.index.to_numpy("int64")), c1.sort_index()["D"].to_numpy(float))
    lp = {}
    for v in variants:
        cfg = C.LPConfig(k=v[0], hold_s=v[1], mode=v[2])
        for arm_name, arm in (arms.items() if v[2] == "armed" else [("events", None)]):
            orders = C.lp_orders(mt, mp, atr, tau, cfg, arm)
            fills = C.queue_fills(orders, t, px, ntl, cfg.order_usd)
            for fee in fees:
                for mult in ((1.0, 2.0) if (fee.name == "PRODUCTION" and controls_lp) else (1.0,)):
                    tr = C.lp_trades(fills, cfg, xf, fee, slip, ff, cost_mult=mult)
                    lp[f"{vkey(v)}|{arm_name}|{fee.name}|x{mult:g}"] = tr[["t_fill", "t_exit", "side", "frac", "gross", "cost", "pnl"]].to_dict("list") if len(tr) else {}
        if controls_lp:
            cfg2 = C.LPConfig(k=v[0], hold_s=v[1], mode=v[2], latency_ms=1000)
            orders = C.lp_orders(mt, mp, atr, tau, cfg2, arms["events"] if v[2] == "armed" else None)
            tr = C.lp_trades(C.queue_fills(orders, t, px, ntl, cfg2.order_usd), cfg2, xf, fees[1], slip, ff)
            lp[f"{vkey(v)}|events|PRODUCTION|lat1s"] = tr[["t_fill", "t_exit", "side", "frac", "gross", "cost", "pnl"]].to_dict("list") if len(tr) else {}
    out["lp"] = lp
    return out


def depth_rec(dep, ev_sec, D_):
    r = []
    for band in (10, 25, 50):
        x = C.depth_recovery(dep, ev_sec, D_, band)
        if len(x):
            x["band"] = band
            r.append(x)
    return pd.concat(r).to_dict("list") if r else {}


# ------------------------------------------------------------------ aggregation
def frames(results, key) -> pd.DataFrame:
    rows = []
    for r in results:
        if r.get("empty"):
            continue
        x = r
        for k in key.split("/"):
            x = x.get(k, {}) if isinstance(x, dict) else {}
        if x:
            df = pd.DataFrame(x)
            df["coin"] = r["coin"]
            rows.append(df)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def fr_table(df: pd.DataFrame) -> dict:
    out = {}
    for h in C.HORIZONS_S:
        col = f"fr_{h}s"
        if col in df:
            out[col] = C.day_t(df[col], df["t"].to_numpy("int64"))
    return out


def lp_table(results, key: str, days) -> dict:
    tr = frames(results, f"lp/{key}")
    di = pd.DatetimeIndex(pd.to_datetime(days))
    daily = C.daily_pnl_usd(tr, di) if len(tr) else pd.Series(0.0, index=di)
    ret = daily / (C.ORDER_USD * 10)
    o = {"fills": int(len(tr)), "pnl_usd": float(daily.sum()), "sharpe": float(ret.mean() / ret.std(ddof=1) * np.sqrt(365))
         if ret.std(ddof=1) > 0 else float("nan")}
    if len(tr):
        o.update(mean_fill_pnl_bp=float((tr["pnl"] / tr["frac"]).mean() * 1e4), mean_gross_bp=float((tr["gross"] / tr["frac"]).mean() * 1e4),
                 full_fill_share=float((tr["frac"] >= 0.999).mean()))
        dd = (tr["pnl"] * C.ORDER_USD).groupby(pd.to_datetime(tr["t_exit"], unit="ms").dt.floor("D")).sum()
        o["t_days"] = float(dd.mean() / (dd.std(ddof=1) / np.sqrt(len(dd)))) if len(dd) > 1 and dd.std(ddof=1) > 0 else float("nan")
    return o, ret, tr


def hourly(tr: pd.DataFrame, hours: pd.DatetimeIndex) -> pd.Series:
    if not len(tr):
        return pd.Series(0.0, index=hours)
    return (tr["pnl"] * C.ORDER_USD).groupby(pd.to_datetime(tr["t_exit"], unit="ms").dt.floor("h")).sum().reindex(hours, fill_value=0.0)


def summarise(results, days, phase: str, selected=None) -> dict:
    res = {"coins": {r["coin"]: {"trades": r.get("n_trades"), "hours": r.get("hours")} for r in results}}
    for zm in [f"z{z:g}_m{m:g}" for z in C.Z_GRID for m in C.M_GRID]:
        df = frames(results, f"fr/{zm}")
        if not len(df):
            continue
        res[f"fr/{zm}"] = {"n_events": int(len(df)), "down_share": float((df["D"] < 0).mean()),
                           "oi_confirmed_share": float(df["oi_conf"].mean()), **fr_table(df)}
        if zm == "z5_m5":
            res["fr/z5_m5/oi_confirmed"] = fr_table(df[df["oi_conf"]])
            res["fr/z5_m5/down"] = fr_table(df[df["D"] < 0])
            res["fr/z5_m5/up"] = fr_table(df[df["D"] > 0])
    res["fr/c1"] = fr_table(frames(results, "c1"))
    res["fr/c2"] = fr_table(frames(results, "c2"))
    ev = frames(results, "fr/z5_m5")
    c1 = frames(results, "c1")
    if len(ev) and len(c1):
        diff = {}
        for h in C.HORIZONS_S:
            col = f"fr_{h}s"
            a = ev.assign(day=pd.to_datetime(ev["t"], unit="s").dt.floor("D")).groupby("day")[col].mean()
            b = c1.assign(day=pd.to_datetime(c1["t"], unit="s").dt.floor("D")).groupby("day")[col].mean()
            d = (a - b).dropna()
            diff[col] = {"mean_bp": float(d.mean() * 1e4), "t_days": float(d.mean() / (d.std(ddof=1) / np.sqrt(len(d)))) if len(d) > 1 else None,
                         "days": int(len(d))}
        res["fr/event_minus_c1"] = diff
    for key in ("depth_ev", "depth_c1"):
        df = frames(results, key)
        if len(df):
            res[key] = {int(b): {c: float(g[c].median()) for c in g.columns if c.startswith("r_") or c == "rec80_s"} | {"n": int(len(g))}
                        for b, g in df.groupby("band")}
    if selected is None:
        grid, hourly_cols = {}, {}
        hrs = pd.date_range(pd.Timestamp(days[0]), pd.Timestamp(days[-1]) + pd.Timedelta(hours=23), freq="h")
        for v in VARIANTS:
            for fee in ("BASE", "PRODUCTION"):
                o, ret, tr = lp_table(results, f"{vkey(v)}|events|{fee}|x1", days)
                grid[f"{vkey(v)}|{fee}"] = o
                if fee == "PRODUCTION":
                    hourly_cols[vkey(v)] = hourly(tr, hrs)
        prod = {k.split("|")[0]: g for k, g in grid.items() if k.endswith("PRODUCTION")}
        best = max(prod, key=lambda k: (np.nan_to_num(prod[k]["sharpe"], nan=-99), prod[k]["fills"]))
        perf = pd.DataFrame(hourly_cols)
        perf = perf[(perf != 0).any(axis=1)] if (perf != 0).any().any() else perf
        res["lp_grid"] = grid
        res["lp_selected"] = best
        res["lp_pbo_hourly"] = pbo_cscv(perf.to_numpy(), 16) if len(perf) >= 32 else None
    else:
        out = {}
        for tag in ("events|BASE|x1", "events|PRODUCTION|x1", "events|PRODUCTION|x2", "c1|PRODUCTION|x1", "events|PRODUCTION|lat1s"):
            o, ret, _tr = lp_table(results, f"{selected}|{tag}", days)
            if tag == "events|PRODUCTION|x1":
                o["psr"] = probabilistic_sharpe(ret)
                o["dsr"] = deflated_sharpe(ret, REGISTRY_TRIALS + N_VARIANTS, FIRM_VAR_SR)
            out[tag] = o
        res["lp_holdout"] = out
    return res


def run(phase: str, root: str, tape: str, reports: Path, workers: int, coins=D.CASCADE10) -> dict:
    res = {}
    if phase == "dev":
        days, score, variants, ctrl = DEV_DAYS, DEV_DAYS, VARIANTS, False
    else:
        dev = json.loads((reports / "inefficiency" / "cascades_dev.json").read_text())
        days, score, ctrl = [WARM] + HOLD_DAYS, HOLD_DAYS, True
    for venue in ("hl", "binance"):
        if phase != "dev":
            sel = dev[venue]["lp_selected"]
            k, h, m = sel.split("_")
            variants = [(float(k[1:]), int(h[1:]), m)]
        jobs = [(venue, c, root, tape, days, score, variants, ctrl) for c in coins]
        with ProcessPoolExecutor(workers) as ex:
            results = list(ex.map(coin_study, jobs))
        res[venue] = summarise(results, score, phase, None if phase == "dev" else sel)
        if phase != "dev":
            res[venue]["selected"] = sel
        print(venue, "done", flush=True)
    return res


def long_window(m1: Path) -> dict:
    """Lower-fidelity replication on Binance 1-minute bars (data/m1): events, forward returns, armed LP at the dev-selected k/H."""
    out = {}
    dev_end = pd.Timestamp("2025-07-01")
    for coin in D.M1_LONG:
        p = m1 / f"{coin}.parquet"
        if not p.exists():
            continue
        b = pd.read_parquet(p).rename(columns={"open": "o", "high": "h", "low": "l", "close": "c", "qvol": "qv"})
        b.index = b.index.astype("int64") // 1_000_000 if np.issubdtype(b.index.dtype, np.datetime64) else b.index
        for z in C.Z_GRID:
            for m in C.M_GRID:
                ev = C.bar_events(b, z, m)
                fr = C.bar_forward(b, ev)
                fr["D"] = ev["D"].to_numpy()
                fr["coin"] = coin
                fr["t"] = ev.index.to_numpy("int64")
                out.setdefault(f"z{z:g}_m{m:g}", []).append(fr)
                if z == 5.0 and m == 5.0:
                    for k in C.K_GRID:
                        for hb in (1, 5, 30):
                            tr = C.bar_armed_lp(b, ev, k, hb, C.BN_PROD, C.extra_slip(coin))
                            if len(tr):
                                tr["coin"] = coin
                                out.setdefault(f"lp_k{k:g}_H{hb}", []).append(tr)
    res = {}
    for key, parts in out.items():
        df = pd.concat(parts, ignore_index=True)
        tcol = pd.to_datetime(df["t"], unit="ms")
        for name, m in (("dev", tcol < dev_end), ("holdout", tcol >= dev_end)):
            sub = df[m.to_numpy()]
            if key.startswith("lp_"):
                g = sub.groupby(pd.to_datetime(sub["t"], unit="ms").dt.floor("D"))["pnl"].sum()
                res[f"{key}/{name}"] = {"fills": int(len(sub)), "mean_pnl_bp": float(sub["pnl"].mean() * 1e4),
                                        "mean_gross_bp": float(sub["gross"].mean() * 1e4),
                                        "t_days": float(g.mean() / (g.std(ddof=1) / np.sqrt(len(g)))) if len(g) > 1 else None}
            else:
                res[f"{key}/{name}"] = {"n": int(len(sub)), **{c: C.day_t(sub[c], (sub["t"] // 1000).to_numpy("int64"))
                                                                for c in ("fr_1m", "fr_5m", "fr_30m")}}
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=["dev", "holdout", "long"])
    ap.add_argument("--root", default=str(REPO / "data"))
    ap.add_argument("--tape", default=str(REPO / "data" / "hl" / "tape"))
    ap.add_argument("--reports", default=str(REPO / "reports"))
    ap.add_argument("--m1", default=str(REPO / "data" / "m1"))
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--coins", default="", help="debug only: a comma list instead of the registered ten (never for the holdout)")
    a = ap.parse_args(argv)
    coins = [c for c in a.coins.split(",") if c] or list(D.CASCADE10)
    if a.phase == "holdout" and coins != list(D.CASCADE10):
        raise SystemExit("the holdout runs on the registered ten coins only")
    rep = Path(a.reports)
    (rep / "inefficiency").mkdir(parents=True, exist_ok=True)
    if a.phase == "long":
        res = long_window(Path(a.m1))
    else:
        if a.phase == "holdout":
            from apex.validation.holdout import open_once
            open_once(HOLDOUT_NAME, rep / "inefficiency_holdouts_opened.txt", __file__)
        res = run(a.phase, a.root, a.tape, rep, a.workers, coins)
    (rep / "inefficiency" / f"cascades_{a.phase}.json").write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps({k: (v.get("lp_selected") if isinstance(v, dict) else None) for k, v in res.items()}, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
