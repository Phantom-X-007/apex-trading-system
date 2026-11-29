"""`buy_the_breakers`: the exact inverse of `shock_cross_section` (HL_EDGE 141). After an hour in which BTC falls 2.5 % or more, long the alts
that fell most (the breakers) and short the alts that fell least (the holders) for 12 hours. Research only: no order, no live file, no key,
no network (the build check reads Binance archive files already on disk and never fetches).

Registration: docs/pending/buy_the_breakers_inv141.md, written and committed 2026-11-29 before any holdout return was read. HL_EDGE 141 said
"the opposite (buy the breakers) is not tried"; the owner's directive of 2026-11-28 (APEX master strategy file v3, owner decisions and 14C
item 1) lifts that lock and fixes how the inverse is judged: development was seen through 141, so ONLY 141's unopened holdout
(2024-01-01 .. the end of data/lab/y2026) plus forward events count.

python -m apex.buy_the_breakers count [--root DIR]                  both periods' event counts (BTC bars and coin presence only, no return)
python -m apex.buy_the_breakers run [--root DIR]                    build and units checks, the inverse on 141's development (SEEN: printed as
                                                                    an in-sample reference only, never judged); reports/buy_the_breakers.json
python -m apex.buy_the_breakers run --open-holdout [--root DIR]     also the holdout, once: recorded through validation.holdout.open_once in
                                                                    reports/buy_the_breakers_holdout_opened.txt before it is read; judged

The rule is 141's, read from apex/shock_cross.py (imported, not copied: shock, 24 h cooldown, universe, thirds, inverse 30-day vol weights at
0.5 a leg, entry at the close of h+1, exit 12 bars later, Hyperliquid taker costs 4.5 bp + 2/6 bp slippage a side, funding as paid). The only
change is the sign: w_inverse = -w_141, so gross and funding flip and the cost is the same. Maker-only (1.5 bp a side, no slippage) is a
reported sensitivity, never the verdict. The bar is 141's holdout bar (its conditions 2 to 6), unchanged.

Why it might pay (a hypothesis, the reverse of 141's story): the coins that broke in the shock hour were sold beyond their beta by forced and
panic sellers, and the overshoot is paid back in the next hours to whoever absorbed the flow. 141's development says the breakers did beat the
holders (t -5.51 for long-holders/short-breakers); whether that survives costs on unseen data is the question.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

NAME = "buy_the_breakers"
REGISTRATION = "docs/pending/buy_the_breakers_inv141.md"
INVERSE_OF = "shock_cross"                     # HL_EDGE 141, cluster 311
SEED = 20261129
RANDOM_DRAWS = 200
MAKER_BP = 1.5                                 # a side, every leg, no slippage: sensitivity only
REPORTS = Path("reports")
OPENED = REPORTS / "buy_the_breakers_holdout_opened.txt"
ARCHIVE_PARQUET = Path("data/shock_cross/archive")
ARCHIVE_ZIP = Path("data/archive/futures_um")
H = pd.Timedelta(hours=1)
# What 141's development run measured (HL_EDGE 141 results, 2026-11-21 06:21 UTC), for the record only: never a bar here.
SEEN_141_DEV = {"events": 142, "mean_net": -0.0047, "t": -5.51, "late_mean_net": -0.0051, "double_cost_mean_net": -0.0067,
                "control_random_legs": -0.0020, "control_no_shock": -0.0018}


def _sc():
    """shock_cross, imported when used so that importing this module pulls in nothing beyond numpy and pandas."""
    from . import shock_cross
    return shock_cross


# ------------------------------------------------------------------------------------------------ the inverse (pure)
def invert(w: np.ndarray) -> np.ndarray:
    """The inverse book's weights: long what 141 shorted, short what it held long, same sizes."""
    return -np.asarray(w, float)


def inverse_legs(r_h: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Positions (into r_h) of the inverse's long leg (141's short third: the lowest returns, the breakers) and its short leg (141's long
    third: the holders); ties by column order, as 141."""
    long_141, short_141 = _sc().legs(np.asarray(r_h, float))
    return short_141, long_141


def inverse_book(p, h: pd.Timestamp, rng: Optional[np.random.Generator] = None) -> Optional[dict]:
    """141's event book at shock hour h (data through h's close only; presence through h+14 is the universe rule) with the sign flipped.
    With rng, 141's control 1 (coins assigned to the legs at random), flipped the same way."""
    ev = _sc().event_book(p, h, rng)
    if ev is None:
        return None
    out = dict(ev)
    out["w"] = invert(ev["w"])
    return out


def maker_cost(w: np.ndarray, cost_mult: float = 1.0) -> float:
    return float(2.0 * np.abs(np.asarray(w, float)).sum() * MAKER_BP * 1e-4 * cost_mult)


def event_result(p, ev: dict, delay: int = 0, cost_mult: float = 1.0, maker: bool = False) -> dict:
    """141's event_result on the inverse's weights. maker=True replaces the taker cost (4.5 bp + slippage a side) by MAKER_BP a side, booked
    on the same two days (half on the first held bar's day, half on the exit bar's), funding unchanged."""
    sc = _sc()
    r = sc.event_result(p, ev, delay=delay, cost_mult=cost_mult)
    if not maker:
        return r
    mc = maker_cost(ev["w"], cost_mult)
    e = ev["i"] + sc.ENTRY_AFTER + delay
    x = e + sc.HOLD_H
    path = r["path"].copy()
    back = (r["cost"] - mc) / 2.0
    for t in (p.idx[e + 1].floor("D"), p.idx[x].floor("D")):
        path[t] = path.get(t, 0.0) + back
    out = dict(r)
    out.update(cost=mc, net=r["gross"] - mc + r["funding"], path=path.sort_index())
    return out


# ------------------------------------------------------------------------------------------------ events and measuring
def events_in(p, rb: pd.Series, a: str, b: str) -> Tuple[List[dict], int]:
    sc = _sc()
    lo, hi = pd.Timestamp(a), pd.Timestamp(b) + pd.Timedelta(days=1) - H
    out, skipped = [], 0
    for h in sc.shock_hours(rb):
        if h < lo or h > hi:
            continue
        ev = inverse_book(p, h)
        if ev is None:
            skipped += 1
        else:
            out.append(ev)
    return out, skipped


def _key(h: pd.Timestamp) -> int:
    return int(h.value // 3_600_000_000_000)


def _mean(rs: List[dict]) -> Optional[float]:
    return round(float(np.mean([r["net"] for r in rs])), 6) if rs else None


def measure(p, rb: pd.Series, a: str, b: str, scale: Optional[float] = None, draws: int = RANDOM_DRAWS, trials: Optional[int] = None) -> dict:
    """141's measure, on the inverse: the same keys, so shock_cross.passes reads it unchanged, plus the maker sensitivity."""
    sc = _sc()
    from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
    from .portfolio import block_bootstrap_mdd
    trials = trials if trials is not None else _trials()
    evs, skipped = events_in(p, rb, a, b)
    base = [event_result(p, e) for e in evs]
    late = [event_result(p, e, delay=sc.LATE_H) for e in evs]
    double = [event_result(p, e, cost_mult=2.0) for e in evs]
    maker = [event_result(p, e, maker=True) for e in evs]
    maker_late = [event_result(p, e, delay=sc.LATE_H, maker=True) for e in evs]
    nets = np.array([r["net"] for r in base])
    daily = sc.daily_record(base, a, b)
    scale = sc.vol_scale(daily) if scale is None else scale
    s = daily * scale
    eq_d = (1 + s).cumprod()
    eq_e = np.cumprod(1 + nets) if len(nets) else np.ones(1)
    book_mdd = float((1 - eq_e / np.maximum.accumulate(eq_e)).max()) if len(nets) else 0.0
    rb_v = rb.reindex(p.idx)
    btc_moves = np.array([float(rb_v.iloc[e["i"] + sc.ENTRY_AFTER + 1:e["i"] + sc.ENTRY_AFTER + sc.HOLD_H + 1].sum()) for e in evs])
    gross = np.array([r["gross"] for r in base])
    beta = float(np.cov(gross, btc_moves)[0, 1] / btc_moves.var(ddof=1)) if len(evs) > 2 and btc_moves.var(ddof=1) > 0 else None
    c1, c2 = [], []
    pool = sc.calm_pool(p, rb, a, b) if evs else {}
    cache: Dict[pd.Timestamp, Optional[dict]] = {}
    for d in range(draws):
        x1 = [event_result(p, inverse_book(p, e["h"], np.random.default_rng([SEED, 1, d, _key(e["h"])])))["net"] for e in evs]
        c1.append(float(np.mean(x1)) if x1 else float("nan"))
        x2 = []
        for e in evs:
            hours = pool.get(e["h"].to_period("M"), [])
            if not hours:
                continue
            h2 = hours[int(np.random.default_rng([SEED, 2, d, _key(e["h"])]).integers(len(hours)))]
            if h2 not in cache:
                cache[h2] = inverse_book(p, h2)
            if cache[h2] is not None:
                x2.append(event_result(p, cache[h2])["net"])
        c2.append(float(np.mean(x2)) if x2 else float("nan"))
    c1a, c2a = np.array([x for x in c1 if np.isfinite(x)]), np.array([x for x in c2 if np.isfinite(x)])
    mdaily = sc.daily_record(maker, a, b)
    legs_n = sum(r["legs"] for r in base)
    return {"period": [a, b], "events": len(evs), "skipped_too_few_coins": skipped,
            "median_universe": float(np.median([r["legs"] for r in base])) if base else None,
            "mean_net": _mean(base), "t": round(sc._t(nets), 3), "hit": round(float((nets > 0).mean()), 3) if len(nets) else None,
            "mean_gross": round(float(gross.mean()), 6) if len(gross) else None,
            "mean_cost": round(float(np.mean([r["cost"] for r in base])), 6) if base else None,
            "mean_funding": round(float(np.mean([r["funding"] for r in base])), 6) if base else None,
            "late_mean_net": _mean(late), "double_cost_mean_net": _mean(double), "beta_to_btc": None if beta is None else round(beta, 3),
            "event_book_max_dd": round(book_mdd, 4), "scale_to_10pct_vol": round(scale, 6),
            "daily": {"days": int(len(daily)), "sharpe": round(sharpe(daily, 365), 3),
                      "max_dd_at_10pct_vol": round(float((1 - eq_d / eq_d.cummax()).max()), 4) if len(eq_d) else 0.0,
                      "mc95_dd_at_10pct_vol": round(float(block_bootstrap_mdd(s, block=20).get("mdd_p95", 1.0)), 4),
                      "psr": round(probabilistic_sharpe(daily), 3), "dsr": round(deflated_sharpe(daily, trials, sc.FIRM_VAR_SR), 3),
                      "trials": int(trials)},
            "maker_only": {"fee_bp_a_side": MAKER_BP, "mean_net": _mean(maker), "t": round(sc._t(np.array([r["net"] for r in maker])), 3),
                           "late_mean_net": _mean(maker_late), "daily_sharpe": round(sharpe(mdaily, 365), 3), "judged": False},
            "control_random_legs": {"draws": int(len(c1a)), "seed": SEED, "mean": round(float(c1a.mean()), 6) if len(c1a) else None,
                                    "sd": round(float(c1a.std(ddof=1)), 6) if len(c1a) > 1 else None},
            "control_no_shock": {"draws": int(len(c2a)), "seed": SEED, "mean": round(float(c2a.mean()), 6) if len(c2a) else None,
                                 "sd": round(float(c2a.std(ddof=1)), 6) if len(c2a) > 1 else None},
            "funding": {"legs": legs_n, "legs_without_funding": sum(r["missing_funding_legs"] for r in base)},
            "events_list": [{"h": str(r["h"]), "legs": r["legs"], "gross": round(r["gross"], 6), "net": round(r["net"], 6)} for r in base]}


def passes(m: dict) -> dict:
    """141's holdout bar (its conditions 2 to 6), unchanged: shock_cross.passes with development=False."""
    return _sc().passes(m, development=False)


# ------------------------------------------------------------------------------------------------ causality (prefix_sha256)
def events_sha256(events: Sequence[dict], coins: Sequence[str], upto: pd.Timestamp) -> str:
    """SHA-256 over every event at or before `upto`: its hour, its coins by name and its weights (float64 bytes)."""
    hsh = hashlib.sha256()
    for e in events:
        if e["h"] > upto:
            continue
        hsh.update(str(e["h"]).encode())
        hsh.update(",".join(coins[c] for c in e["cols"]).encode())
        hsh.update(np.ascontiguousarray(np.asarray(e["w"], np.float64)).tobytes())
    return hsh.hexdigest()


def nets_sha256(results: Sequence[dict], upto: pd.Timestamp) -> str:
    hsh = hashlib.sha256()
    for r in results:
        if r["h"] <= upto:
            hsh.update(str(r["h"]).encode())
            hsh.update(np.float64(r["net"]).tobytes())
    return hsh.hexdigest()


def shuffle_closes_after(lab: Dict[str, pd.DataFrame], btc: pd.Series, cut: pd.Timestamp, seed: int = SEED):
    """Every coin's and BTC's closes after `cut` permuted among that series' own bars after `cut`: which hours have bars (the registered
    universe's presence test) is kept, every later price is changed."""
    rng = np.random.default_rng([seed, 9])

    def sh(s: pd.Series) -> pd.Series:
        s = s.copy()
        k = np.flatnonzero((s.index > cut) & np.isfinite(s.to_numpy(float)))
        if len(k) > 1:
            v = s.to_numpy(float).copy()
            v[k] = v[k[rng.permutation(len(k))]]
            s[:] = v
        return s
    lab2 = {c: d.assign(close=sh(d["close"])) for c, d in lab.items()}
    return lab2, sh(btc)


def causality_proof(data: dict, a: str, b: str, cut: pd.Timestamp) -> dict:
    """Events and their nets up to `cut` must hash the same after every price after `cut` is permuted. An event's net is fixed once its late
    exit bar (h+14) has closed, so nets are compared for events whose h+14 is at or before `cut`."""
    sc = _sc()
    p, rb = sc.panel_of(data)
    ev, _ = events_in(p, rb, a, b)
    done = cut - sc.NEED_AFTER * H
    res = [event_result(p, e) for e in ev if e["h"] <= done]
    lab2, btc2 = shuffle_closes_after(data["lab"], data["btc"], cut)
    d2 = dict(data, lab=lab2, btc=btc2)
    p2, rb2 = sc.panel_of(d2)
    ev2, _ = events_in(p2, rb2, a, b)
    res2 = [event_result(p2, e) for e in ev2 if e["h"] <= done]
    ha, hb = events_sha256(ev, p.coins, cut), events_sha256(ev2, p2.coins, cut)
    na, nb = nets_sha256(res, done), nets_sha256(res2, done)
    later_a = [(str(e["h"]), np.round(e["w"], 12).tolist()) for e in ev if e["h"] > cut]
    later_b = [(str(e["h"]), np.round(e["w"], 12).tolist()) for e in ev2 if e["h"] > cut]
    return {"cut": str(cut), "events_through_cut": int(sum(1 for e in ev if e["h"] <= cut)), "events_sha256": ha, "after_future_shuffle": hb,
            "nets_sha256": na, "nets_after_future_shuffle": nb, "prefix_equal": bool(ha == hb and na == nb),
            "future_changed_something": bool(later_a != later_b)}


# ------------------------------------------------------------------------------------------------ the build check's archive, offline
def parse_kline_zip(raw: bytes) -> pd.DataFrame:
    """Binance's archive kline zip (listing_long.parse_zip's reading): open time, open, close; open-labelled; ms or us stamps."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    text = z.read(z.namelist()[0])
    bare = text[:1].isdigit()
    d = pd.read_csv(io.BytesIO(text), header=None if bare else 0)
    d = d.iloc[:, [0, 1, 4]]
    d.columns = ["open_time", "open", "close"]
    t = pd.to_numeric(d["open_time"])
    t = t.where(t < 1e14, t // 1000)
    d.index = pd.to_datetime(t, unit="ms")
    d.index.name = None
    return d[["open", "close"]].astype(float)


def archive_offline(sym: str, month: str, parquet_root: Path = ARCHIVE_PARQUET, zip_root: Path = ARCHIVE_ZIP) -> pd.Series:
    """The month's archive 1-hour closes from files already on disk; a missing file refuses (this module never fetches)."""
    pq = parquet_root / f"{sym}-{month}.parquet"
    if pq.exists():
        return pd.read_parquet(pq)["close"]
    zp = zip_root / sym / "1h" / f"{sym}-1h-{month}.zip"
    if zp.exists():
        return parse_kline_zip(zp.read_bytes())["close"]
    raise FileNotFoundError(f"no archive klines on disk for {sym} {month} ({pq} or {zp}); this module never fetches")


# ------------------------------------------------------------------------------------------------ data and the run (I/O)
def _trials() -> int:
    from . import trials
    return int(trials.REGISTRY_TRIALS)


def load(which: str) -> dict:
    """141's period loader with the build check's archive replaced by the offline reader."""
    sc = _sc()
    d = sc.load_period(which)
    d["archive"] = lambda s, m: archive_offline(s, m)
    return d


def holdout_end(data: dict) -> pd.Timestamp:
    """The holdout's last day: the end of data/lab/y2026 (141's rule)."""
    return _sc().period_end(data)


def run_count(loader: Callable[[str], dict] = load) -> dict:
    sc = _sc()
    out = {}
    dev = sc.cut(loader("development"), sc.dev_cut_hour())
    p, rb = sc.panel_of(dev)
    out["development"] = sc.count(p, rb, sc.DEV_START, sc.DEV_END)
    h = loader("holdout")
    hp, hrb = sc.panel_of(h)
    out["holdout"] = sc.count(hp, hrb, sc.HOLD_START, str(holdout_end(h).date()))
    out["holdout"]["btc_last_hour"] = str(h["btc"].index.max())
    print(json.dumps(out, indent=1, default=str), flush=True)
    return out


def run(open_holdout: bool = False, loader: Callable[[str], dict] = load, reports: Path = REPORTS, opened: Optional[Path] = None,
        draws: int = RANDOM_DRAWS, now: Optional[pd.Timestamp] = None) -> dict:
    sc = _sc()
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    opened = opened if opened is not None else OPENED
    trials = _trials()
    res: dict = {"study": NAME, "inverse_of": INVERSE_OF, "registration": REGISTRATION, "ran": now.isoformat(timespec="seconds"),
                 "paper_shadow_only": PAPER_SHADOW_ONLY, "seen_141_development": SEEN_141_DEV, "trials_now": trials, "draws": draws,
                 "holdout_status": "locked"}
    dev = sc.cut(loader("development"), sc.dev_cut_hour())
    chk = sc.build_check(dev)
    res["build_check"] = {"development": chk}
    uc = sc.units_check_of(dev)
    res["funding_units_check"] = {"development": {k: v for k, v in uc.items()}}
    if not chk["ok"] or not uc["ok"]:
        res["status"] = "refused: the development build check or funding units check failed; nothing was read"
        return _write(res, reports)
    p, rb = sc.panel_of(dev)
    ref = measure(p, rb, sc.DEV_START, sc.DEV_END, draws=draws, trials=trials)
    res["development_in_sample_reference"] = {"SEEN_NOT_EVIDENCE": True, **ref}
    print(f"{NAME} development {sc.DEV_START}..{sc.DEV_END} (SEEN through 141, reference only): {ref['events']} events, mean net "
          f"{ref['mean_net']} t {ref['t']}, late {ref['late_mean_net']}, double {ref['double_cost_mean_net']}, maker {ref['maker_only']['mean_net']}",
          flush=True)
    dcut = (pd.Timestamp(sc.DEV_START) + (pd.Timestamp(sc.DEV_END) - pd.Timestamp(sc.DEV_START)) / 2).floor("h")
    dproof = causality_proof(dev, sc.DEV_START, sc.DEV_END, dcut)
    res["causality_proof"] = {"development": dproof}
    print(f"{NAME} causality proof on development (cut {dproof['cut']}): prefix equal {dproof['prefix_equal']}, future changed "
          f"{dproof['future_changed_something']}", flush=True)
    if not dproof["prefix_equal"]:
        res["status"] = "refused: the prefix_sha256 causality proof failed on development; the holdout is not opened"
        return _write(res, reports)
    if not open_holdout:
        res["status"] = "development reference run; the holdout stays locked"
        return _write(res, reports)
    try:
        hdata = loader("holdout")
    except FileNotFoundError as e:
        res["holdout_status"] = f"refused: {e}; not recorded as opened"
        return _write(res, reports)
    hchk = sc.build_check(hdata)
    res["build_check"]["holdout"] = hchk
    huc = sc.units_check_of(hdata)
    res["funding_units_check"]["holdout"] = huc
    hp, hrb = sc.panel_of(hdata)
    end = holdout_end(hdata)
    hcount = sc.count(hp, hrb, sc.HOLD_START, str(end.date()))
    res["count"] = {"holdout": hcount}
    if not hchk["ok"]:
        res["holdout_status"] = "refused: the holdout folders fail the label check; not recorded as opened"
        return _write(res, reports)
    if hcount["legs_using_bayes_v2_funding"] and not huc["ok"]:
        res["holdout_status"] = "refused: holdout legs would use bayes_v2.funding and its units check fails; not recorded as opened"
        return _write(res, reports)
    if hcount["funding_gap_share"] > sc.FUNDING_GAP_MAX:
        res["holdout_status"] = f"refused: {hcount['legs_without_funding']} of {hcount['legs']} holdout legs have no funding; not recorded as opened"
        return _write(res, reports)
    from .validation.holdout import open_once
    open_once(NAME, opened, __file__, now=now)
    res["holdout_status"] = "opened"
    cut = pd.Timestamp(sc.HOLD_START) + (end - pd.Timestamp(sc.HOLD_START)) / 2
    proof = causality_proof(hdata, sc.HOLD_START, str(end.date()), cut.floor("h"))
    res["causality_proof"]["holdout"] = proof
    if not proof["prefix_equal"]:
        res["status"] = "refused after opening: the prefix_sha256 causality proof failed on the holdout panel; no verdict"
        return _write(res, reports)
    hold = measure(hp, hrb, sc.HOLD_START, str(end.date()), scale=ref["scale_to_10pct_vol"], draws=draws, trials=trials)
    hv = passes(hold)
    res["holdout"], res["holdout_bar"] = hold, hv
    res["holdout_period"] = [sc.HOLD_START, str(end.date())]
    res["status"] = "holdout read"
    res["verdict"] = "PASS" if hv["pass"] else "FAIL"
    print(f"{NAME} HOLDOUT {sc.HOLD_START}..{end.date()} (opened once): {hold['events']} events, mean net {hold['mean_net']} t {hold['t']}, "
          f"late {hold['late_mean_net']}, double {hold['double_cost_mean_net']}, daily Sharpe {hold['daily']['sharpe']}, event-book maxDD "
          f"{hold['event_book_max_dd']} -> {'SURVIVES' if hv['pass'] else 'FAILS'} {json.dumps(hv['conditions'])}", flush=True)
    return _write(res, reports)


def _write(res: dict, reports: Path) -> dict:
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / f"{NAME}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    if "holdout" in res:
        (reports / f"{NAME}_holdout.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"{NAME}: {res.get('status', res.get('holdout_status'))}; written {p}", flush=True)
    return res


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["count", "run"])
    ap.add_argument("--open-holdout", action="store_true")
    ap.add_argument("--root", default=None, help="the APEX checkout whose data/ and reports/ to use (the PC's main checkout)")
    ap.add_argument("--draws", type=int, default=RANDOM_DRAWS)
    a = ap.parse_args(argv)
    if a.root:
        os.chdir(a.root)
    if a.cmd == "count":
        run_count()
    else:
        run(open_holdout=a.open_holdout, draws=a.draws)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
