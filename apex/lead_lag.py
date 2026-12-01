"""Cluster 243: BTC -> altcoin lead-lag. Do alts under-react to a large BTC hourly move and catch up over the next 1 to 6 hours?

Prior work, read before registering: MASTER_PLAN's btc_lead (apex/edges.py, 2022-26) traded every BTC move above 1 sigma, held 1 hour, and lost
(net Sharpe -6.26, -1.64 even at a 2 bp maker fee). This cluster asks the narrower question that one left open: only large moves (2 or 3 sigma),
and holding long enough (up to 6 hours) for a slow catch-up to pay for the cost. ESTATE_LEDGER has no other lead/lag/beta trial on these terms.

Registered before any result (2026-11-09):
  trigger  at each 1-hour close t, BTC's last-hour return r_btc(t) (close to close) exceeds k x the sd of BTC's hourly returns over the 720 hours
           before t (t itself excluded), in either direction
  residual for each alt, beta = cov(alt, BTC) / var(BTC) over the 720 hours before t; expected catch-up g = beta x r_btc(t) - r_alt(t)
  position each alt with a beta and a return at t takes sign(g), weight 1/N (N = alts live at t) x vol scale, vol scale = 40 % annual over the
           alt's last 720 hourly returns (through t), capped at 2x, as bayes_v2's vol_weight. BTC itself is not traded
  hold     decided at close t, filled at open t+1, held H hours, closed at open t+1+H. A new trigger inside a hold replaces the book (its weights
           and a fresh H hours); the change is paid as turnover
  cost     4.5 bp per side on turnover (9 bp a round trip, the lab's cost) plus Binance perp funding on what is held at each settlement
           (bayes_v2.funding)
  grid     k in {2, 3} x H in {1, 3, 6} = 6 variants, all run on data/lab/build (2024-25); the one with the best build Sharpe is chosen there only
  held     the chosen variant once on data/lab/test (2020-23) and data/lab/y2026 (2026-01..10, warmed on build's last three months via
           strat_lab.load_scored, scored from 2026-01-01)
  control  200 draws; each places the same number of trigger hours as the real rule (in the scored window) at random hours, and takes the same
           residual trade there (sign of beta x r_btc - r_alt, same sizing, hold and costs)
  pass     Sharpe >= 0.75 on test and >= 0.5 on 2026, above the control's 95th percentile on both, and Sharpe > 0 on both at 9 bp per side
           (the cost-stress check, reported beside it). One trial cluster.
  report   reports/lead_lag_243.json and .md. All six variants' held numbers are written too, for information only; the verdict is the chosen one's.

python -m apex.lead_lag
"""
from __future__ import annotations

import hashlib
import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from . import strat_lab as sl
from .bayes_v2 import funding

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
KS = (2.0, 3.0)
HOLDS = (1, 3, 6)
WIN = 720                       # 30 days of hours
TARGET_VOL, MAX_W = 0.40, 2.0
SIDE_BP = 4.5
STRESS_SIDE_BP = 9.0
CONTROL_DRAWS = 200
SEED = 243_000


def panel(data: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Closes and opens on BTC's hourly index (alts reindexed; missing bars stay NaN)."""
    idx = data["BTC"].index
    close = pd.DataFrame({c: d["close"].reindex(idx) for c, d in data.items()})
    opn = pd.DataFrame({c: d["open"].reindex(idx) for c, d in data.items()})
    return close, opn


def features(close: pd.DataFrame):
    """Everything known at close t: returns through t, BTC sd and betas from the WIN hours before t, alt vol scale through t."""
    r = close.pct_change(fill_method=None)
    b = r["BTC"]
    alts = [c for c in close.columns if c != "BTC"]
    ra = r[alts]
    mp = WIN // 2
    sd_prev = b.rolling(WIN, min_periods=mp).std().shift(1)
    var_prev = b.rolling(WIN, min_periods=mp).var().shift(1)
    cov_prev = ra.rolling(WIN, min_periods=mp).cov(b).shift(1)
    beta = cov_prev.div(var_prev, axis=0)
    vol = ra.rolling(WIN, min_periods=mp).std() * math.sqrt(24 * 365)
    vscale = (TARGET_VOL / vol).clip(upper=MAX_W)
    gap = beta.mul(b, axis=0) - ra                      # expected catch-up: beta x BTC move minus what the alt did
    side = np.sign(gap)
    live = side.notna() & vscale.notna() & (side != 0)
    n = live.sum(axis=1).replace(0, np.nan)
    w = (side * vscale).where(live, 0.0).div(n, axis=0).fillna(0.0)
    return b, sd_prev, w


def trigger_hours(b: pd.Series, sd_prev: pd.Series, k: float) -> np.ndarray:
    return ((b.abs() > k * sd_prev) & sd_prev.notna()).to_numpy()


def book_weights(trig: np.ndarray, w: pd.DataFrame, hold: int) -> pd.DataFrame:
    """Weight decided at close t: the latest trigger's weights while within `hold` hours of it, else 0. Row t is held from open t+1."""
    W = np.zeros(w.shape)
    wv = w.to_numpy()
    last = -10 ** 9
    for t in range(len(trig)):
        if trig[t]:
            last = t
        if t - last < hold:
            W[t] = wv[last]
    return pd.DataFrame(W, index=w.index, columns=w.columns)


def daily_pnl(W: pd.DataFrame, opn: pd.DataFrame, side_bp: float, rates: dict | None) -> pd.Series:
    """Summed over alts, by day: held weight times open-to-open return, less turnover cost, less funding at each settlement."""
    held = W.shift(1).fillna(0.0)                       # in force during bar i: decided at close i-1, filled at open i
    o = opn[W.columns]
    ret = (o.shift(-1) / o - 1).fillna(0.0)             # open i to open i+1
    turn = held.diff().abs()
    turn.iloc[0] = held.iloc[0].abs()
    pnl = (held * ret).sum(axis=1) - turn.sum(axis=1) * side_bp * 1e-4
    out = pnl.groupby(pnl.index.floor("D")).sum()
    if rates:
        for c, rate in rates.items():
            if c not in held.columns or not len(rate):
                continue
            r = rate[(rate.index >= held.index[0]) & (rate.index <= held.index[-1])]
            at = held[c].reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()
            f = pd.Series(-at * r.to_numpy(), index=r.index)
            out = out.add(f.groupby(f.index.floor("D")).sum(), fill_value=0.0)
    return out


_CACHE: dict = {}


def _prep(period: str):
    if period not in _CACHE:
        data, start = sl.load_scored(PERIODS[period])
        close, opn = panel(data)
        b, sd_prev, w = features(close)
        rates = {c: funding(c) for c in w.columns}
        first = start if start is not None else close.index.min()
        _CACHE[period] = (opn, b, sd_prev, w, rates, pd.Timestamp(first))
    return _CACHE[period]


def _score(W, opn, rates, first, side_bp):
    d = daily_pnl(W, opn, side_bp, rates)
    days = pd.date_range(first.floor("D"), opn.index.max().floor("D"), freq="D")
    return d.reindex(days, fill_value=0.0)


def _stats(x: pd.Series) -> dict:
    eq = (1 + x).cumprod()
    return {"sharpe": round(sl.sharpe(x), 3), "annual_pct": round(float(x.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def variant(job) -> dict:
    k, hold, period = job
    opn, b, sd_prev, w, rates, first = _prep(period)
    trig = trigger_hours(b, sd_prev, k)
    W = book_weights(trig, w, hold)
    scored = (b.index >= first)
    out = {"k": k, "hold": hold, "period": period, "triggers": int((trig & scored).sum()),
           **_stats(_score(W, opn, rates, first, SIDE_BP))}
    out["stress_9bp"] = _stats(_score(W, opn, rates, first, STRESS_SIDE_BP))
    out["gross"] = _stats(_score(W, opn, None, first, 0.0))
    return out


def control(job) -> float:
    k, hold, period, seed = job
    opn, b, sd_prev, w, rates, first = _prep(period)
    real = trigger_hours(b, sd_prev, k)
    ok = (b.index >= first) & sd_prev.notna().to_numpy()
    n = int((real & ok).sum())
    pool = np.flatnonzero(ok)
    rng = np.random.default_rng(seed)
    trig = np.zeros(len(b), dtype=bool)
    trig[rng.choice(pool, size=min(n, len(pool)), replace=False)] = True
    return sl.sharpe(_score(book_weights(trig, w, hold), opn, rates, first, SIDE_BP))


def run(workers: int = 16) -> dict:
    with ProcessPoolExecutor(workers) as pool:
        grid = list(pool.map(variant, [(k, h, "build") for k, h in product(KS, HOLDS)]))
        df = pd.DataFrame(grid).sort_values("sharpe", ascending=False)
        best = df.iloc[0]
        k, h = float(best["k"]), int(best["hold"])
        out = {"cluster": 243, "variants": len(df), "build_grid": grid, "chosen": {"k": k, "hold": h, "build_sharpe": float(best["sharpe"])},
               "held": {}}
        for period in ("test", "y2026"):
            t = variant((k, h, period))
            ctrl = list(pool.map(control, [(k, h, period, SEED + (0 if period == "test" else 10_000) + i) for i in range(CONTROL_DRAWS)]))
            t["control_p95"] = round(float(np.percentile(ctrl, 95)), 3)
            t["control_median"] = round(float(np.median(ctrl)), 3)
            out["held"][period] = t
        out["info_all_variants_held"] = list(pool.map(variant, [(kk, hh, p) for kk, hh in product(KS, HOLDS) for p in ("test", "y2026")]))
    ht, hy = out["held"]["test"], out["held"]["y2026"]
    out["checks"] = {
        "test_sharpe_ge_0.75": ht["sharpe"] >= 0.75, "y2026_sharpe_ge_0.5": hy["sharpe"] >= 0.5,
        "test_above_control_p95": ht["sharpe"] > ht["control_p95"], "y2026_above_control_p95": hy["sharpe"] > hy["control_p95"],
        "survives_9bp_both": ht["stress_9bp"]["sharpe"] > 0 and hy["stress_9bp"]["sharpe"] > 0}
    out["pass"] = bool(all(out["checks"].values()))
    return out


def write_md(r: dict, path: Path) -> None:
    L = ["# Cluster 243: BTC -> altcoin lead-lag", "",
         "Registered in `apex/lead_lag.py` before results. One trial cluster, 6 variants (k in {2,3} x H in {1,3,6}), chosen on build 2024-25.", "",
         "## Build grid (4.5 bp/side + funding)", "", "| k | H | triggers | Sharpe | annual % | max DD % | gross Sharpe |", "|---|---|---|---|---|---|---|"]
    for g in sorted(r["build_grid"], key=lambda x: (x["k"], x["hold"])):
        L.append(f"| {g['k']:.0f} | {g['hold']} | {g['triggers']} | {g['sharpe']:+.2f} | {g['annual_pct']:+.2f} | {g['max_dd_pct']:.2f} | {g['gross']['sharpe']:+.2f} |")
    c = r["chosen"]
    L += ["", f"Chosen on build: k = {c['k']:.0f}, H = {c['hold']} (build Sharpe {c['build_sharpe']:+.2f}).", "",
          "## Held periods (chosen variant)", "",
          "| period | triggers | Sharpe | annual % | max DD % | control median | control p95 | Sharpe at 9 bp/side | gross Sharpe |", "|---|---|---|---|---|---|---|---|---|"]
    for p, h in r["held"].items():
        L.append(f"| {p} | {h['triggers']} | {h['sharpe']:+.2f} | {h['annual_pct']:+.2f} | {h['max_dd_pct']:.2f} | {h['control_median']:+.2f} | "
                 f"{h['control_p95']:+.2f} | {h['stress_9bp']['sharpe']:+.2f} | {h['gross']['sharpe']:+.2f} |")
    L += ["", "## Checks", ""] + [f"- {k}: {'yes' if v else 'NO'}" for k, v in r["checks"].items()]
    L += ["", f"**Verdict: {'PASS' if r['pass'] else 'FAIL'}**", "", "## All six variants on held periods (information only, not the verdict)", "",
          "| k | H | period | Sharpe | gross Sharpe | annual % |", "|---|---|---|---|---|---|"]
    for g in r["info_all_variants_held"]:
        L.append(f"| {g['k']:.0f} | {g['hold']} | {g['period']} | {g['sharpe']:+.2f} | {g['gross']['sharpe']:+.2f} | {g['annual_pct']:+.2f} |")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")



# ------------------------------------------------------------------------------------------------ Wave 45-C: maker / VIP-maker entrypoint
# Additive (14C row C `lead_lag` C243: "maker-only alt entries on a BTC move, or trade it on the venue with the lowest fees"). apex.lead_lag_maker_study re-costs the
# chosen variant at maker fees but fills every resting order at the next open, which its own docstring calls an UPPER BOUND. `evaluate_lead_lag_maker_vip` adds the
# missing conservative passive fill model before C243 is retired: a resting order placed at bar i's open fills ONLY when the bar trades through it (a buy needs
# close < open, a sell needs close > open: the move against us that a real resting order must absorb, which is adverse selection), all-or-none; an unfilled order
# changes nothing and is re-sent next bar. Two fee scenarios: the Hyperliquid base-tier maker 1.5 bp a side and the VIP maker 0.0 bp a side. The signal, sizing, hold
# and replacement rule are `features`, `trigger_hours` and `book_weights` above, unchanged. Pure function over frames: no file, no clock, no network. Nothing above
# this line changes. promotion_claim is always NONE.
MAKER_SCHEMA = "apex.lead_lag_maker_vip.v1"
MAKER_SCENARIOS = (("maker_1p5bp", 1.5), ("vip_maker_0bp", 0.0))
MAKER_BAR_SHARPE, MAKER_DRAWS, MAKER_SEED = 0.75, 50, 243_450
MAKER_FILL = "TRADE_THROUGH_CLOSE_VS_OPEN_ALL_OR_NONE"


def passive_held(W: pd.DataFrame, opn: pd.DataFrame, close: pd.DataFrame) -> tuple:
    """(effective held weights, order attempts, order fills). Row i is in force during bar i; the target is W's row i-1, ordered at open i."""
    cols = list(W.columns)
    T = W.shift(1).fillna(0.0).to_numpy(dtype=float)
    o, c = opn[cols].to_numpy(dtype=float), close[cols].to_numpy(dtype=float)
    eff = np.zeros_like(T)
    attempts = fills = 0
    for i in range(len(T)):
        prev = eff[i - 1] if i else np.zeros(T.shape[1])
        delta = T[i] - prev
        buy, sell = delta > 1e-15, delta < -1e-15
        ok = (buy & (c[i] < o[i])) | (sell & (c[i] > o[i]))
        eff[i] = np.where(buy | sell, np.where(ok, T[i], prev), prev)
        attempts += int((buy | sell).sum())
        fills += int(ok.sum())
    return pd.DataFrame(eff, index=W.index, columns=cols), attempts, fills


def _daily_from_held(held: pd.DataFrame, opn: pd.DataFrame, side_bp: float, rates: Optional[dict]) -> pd.Series:
    """daily_pnl's arithmetic on a held-weight frame (already the weights in force): open-to-open return, turnover cost, funding at each settlement."""
    o = opn[held.columns]
    ret = (o.shift(-1) / o - 1).fillna(0.0)
    turn = held.diff().abs()
    turn.iloc[0] = held.iloc[0].abs()
    pnl = (held * ret).sum(axis=1) - turn.sum(axis=1) * side_bp * 1e-4
    out = pnl.groupby(pnl.index.floor("D")).sum()
    if rates:
        for c_, rate in rates.items():
            if c_ not in held.columns or not len(rate):
                continue
            r = rate[(rate.index >= held.index[0]) & (rate.index <= held.index[-1])]
            at = held[c_].reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()
            f = pd.Series(-at * r.to_numpy(), index=r.index)
            out = out.add(f.groupby(f.index.floor("D")).sum(), fill_value=0.0)
    return out


def _maker_sharpe(x: pd.Series) -> Optional[float]:
    x = x.dropna()
    return float(sl.sharpe(x)) if len(x) > 3 and float(x.std()) > 0 else None


def _maker_scores(W: pd.DataFrame, close: pd.DataFrame, opn: pd.DataFrame, rates: Optional[dict], bp: float) -> tuple:
    eff, attempts, fills = passive_held(W, opn, close)
    d = _daily_from_held(eff, opn, bp, rates)
    return d, eff, attempts, fills


def _maker_prefix(W: pd.DataFrame, eff: pd.DataFrame, cut: pd.Timestamp) -> str:
    h = hashlib.sha256()
    for f in (W.loc[:cut], eff.loc[:cut]):
        h.update(np.ascontiguousarray(np.round(f.to_numpy(dtype=float), 12)).tobytes())
        h.update(str(f.shape).encode("ascii"))
    return h.hexdigest()


def evaluate_lead_lag_maker_vip(close: pd.DataFrame, opn: pd.DataFrame, rates: Optional[dict] = None, *, k: float = 3.0, hold: int = 6, draws: int = MAKER_DRAWS,
                                seed: int = MAKER_SEED, cut: Optional[pd.Timestamp] = None) -> dict:
    """C243's chosen BTC -> alt lead-lag (k = 3, H = 6 by default) costed as RESTING orders under a conservative passive fill model, at the 1.5 bp base maker
    and the 0.0 bp VIP maker, beside the taker (4.5 bp, instant fill) and gross (0 bp, instant fill) readings. `close` and `opn` are hourly frames with a "BTC"
    column; `rates` is the optional {coin: funding series}. Returns Sharpe, fill ratios, one-bar-late and double-fee stress, a random-trigger control, a
    prefix_sha256 proof with its leaky negative control, and a retire/keep verdict (KEEP only when a maker scenario clears the bar AND the control)."""
    for name, f in (("close", close), ("opn", opn)):
        if "BTC" not in f.columns:
            raise ValueError(f"REFUSED: {name} needs a BTC column")
        if np.isinf(f.to_numpy(dtype=float)).any() or (f.to_numpy(dtype=float) <= 0).any():
            raise ValueError(f"REFUSED: {name} holds a non-positive or infinite price")
    b, sd_prev, w = features(close)
    trig = trigger_hours(b, sd_prev, k)
    W = book_weights(trig, w, hold)
    first = close.index.min().floor("D")
    days = pd.date_range(first, opn.index.max().floor("D"), freq="D")

    def score(Wx: pd.DataFrame, bp: float) -> tuple:
        d, eff, att, fil = _maker_scores(Wx, close, opn, rates, bp)
        return d.reindex(days, fill_value=0.0), eff, att, fil

    taker = daily_pnl(W, opn, SIDE_BP, rates).reindex(days, fill_value=0.0)
    gross = daily_pnl(W, opn, 0.0, None).reindex(days, fill_value=0.0)
    out_s: dict = {}
    for name, bp in MAKER_SCENARIOS:
        d0, eff, att, fil = score(W, bp)
        d_late, _, _, _ = score(W.shift(1).fillna(0.0), bp)
        d_dbl, _, _, _ = score(W, 2.0 * bp if bp > 0 else 3.0)
        rng = np.random.default_rng(seed)
        ok = (sd_prev.notna()).to_numpy()
        pool = np.flatnonzero(ok)
        ctrl = []
        n_trig = int(trig.sum())
        for _ in range(draws):
            tr = np.zeros(len(b), dtype=bool)
            if len(pool) and n_trig:
                tr[rng.choice(pool, size=min(n_trig, len(pool)), replace=False)] = True
            dc, _, _, _ = score(book_weights(tr, w, hold), bp)
            s = _maker_sharpe(dc)
            if s is not None:
                ctrl.append(s)
        sh = _maker_sharpe(d0)
        q95 = float(np.percentile(ctrl, 95)) if ctrl else None
        tgt = float(W.shift(1).abs().sum().sum())
        out_s[name] = {"side_bp": bp, "sharpe": sh, "late_sharpe": _maker_sharpe(d_late), "double_fee_sharpe": _maker_sharpe(d_dbl), "control_p95": q95,
                       "control_draws": len(ctrl), "fill_ratio": (fil / att) if att else None, "exposure_ratio": float(eff.abs().sum().sum()) / tgt if tgt > 0 else None,
                       "pass": bool(sh is not None and sh >= MAKER_BAR_SHARPE and q95 is not None and sh > q95
                                    and (_maker_sharpe(d_late) or 0.0) > 0 and (_maker_sharpe(d_dbl) or 0.0) > 0)}
    # causality: random data in every price after the cut must not change any weight or effective holding before it
    if cut is None:
        cut = close.index[int(len(close) * 0.6)]
    cut = pd.Timestamp(cut)
    rng = np.random.default_rng(seed + 7)
    c2, o2 = close.copy(), opn.copy()
    m = c2.index > cut
    for f in (c2, o2):
        f.loc[m] = f.loc[m].to_numpy(dtype=float) * rng.uniform(0.5, 2.0, f.loc[m].shape)
    b2, sd2, w2 = features(c2)
    W2 = book_weights(trigger_hours(b2, sd2, k), w2, hold)
    eff1, _, _ = passive_held(W, opn, close)
    eff2, _, _ = passive_held(W2, o2, c2)
    h0, h1 = _maker_prefix(W, eff1, cut), _maker_prefix(W2, eff2, cut)
    leak = lambda cl, ww: ww.abs().mul(np.sign(cl.shift(-72) / cl - 1.0).reindex(columns=ww.columns).fillna(1.0))
    Wl1 = book_weights(trig, leak(close, w), hold)
    Wl2 = book_weights(trigger_hours(b2, sd2, k), leak(c2, w2), hold)
    l0, l1 = _maker_prefix(Wl1, eff1, cut), _maker_prefix(Wl2, eff2, cut)
    n_prefix = int((trig[: int((close.index <= cut).sum())]).sum())
    passes_any = any(s["pass"] for s in out_s.values())
    return {"schema": MAKER_SCHEMA, "name": "lead_lag_maker_vip_c243", "paper_shadow_only": True, "live_order_capable": False, "promotion_claim": "NONE",
            "fill_model": MAKER_FILL, "k": k, "hold": hold, "triggers": int(trig.sum()), "days": int(len(days)),
            "taker_4p5bp_sharpe": _maker_sharpe(taker), "gross_sharpe": _maker_sharpe(gross), "scenarios": out_s,
            "causality": {"cut": str(cut), "prefix_sha256": h0, "prefix_equal": bool(h0 == h1), "negative_control_caught": bool(l0 != l1),
                          "triggers_in_prefix": n_prefix, "vacuous": n_prefix == 0, "proof_passed": bool(h0 == h1 and l0 != l1 and n_prefix > 0)},
            "verdict": "KEEP_FOR_FORWARD_FILL_MEASUREMENT" if passes_any else "RETIRE_C243"}


if __name__ == "__main__":
    res = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/lead_lag_243.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    write_md(res, Path("reports/lead_lag_243.md"))
    print(json.dumps({"chosen": res["chosen"], "held": res["held"], "checks": res["checks"], "pass": res["pass"]}, indent=1, default=str))
