"""Trial clusters 33 and 34: can the cross-asset book run on Hyperliquid perps? Rules are in docs/FUND_PLAN.md s3, committed first.

Cluster 33: the book that passes on futures (trend + xs_mom + risk_prem), cut to the 13 markets with a perp, charged that venue's
costs. ETF prices stand in for the perps before they existed, so it is a test of the proxy, not of the contracts. Cash earns zero.
Cluster 34: that book combined with the crypto book.

Passing earns a forward paper run on the real contracts, not capital.
"""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from .trials import REGISTRY_TRIALS
from .backtest.metrics import deflated_sharpe, sharpe
from .core.types import SymbolSpec
from .factors import BOOK_VAR_SR, RISK_UNIT, risk_prem, xs_mom
from .portfolio import Sleeve, combine, exposure_from_trades, risk_parity, vol_target

HL_INFO = "https://api.hyperliquid.xyz/info"
PROXY = {"SPY": "xyz:SP500", "QQQ": "xyz:XYZ100", "EWJ": "xyz:EWJ", "TLT": "xyz:TLT", "GLD": "xyz:GOLD", "SLV": "xyz:SILVER",
         "CPER": "xyz:COPPER", "USO": "xyz:CL", "UNG": "xyz:NATGAS", "FXE": "xyz:EUR", "FXY": "xyz:JPY",
         "BTCUSDT": "BTC", "ETHUSDT": "ETH"}
INVERTED = {"FXY"}                       # the JPY perp is USD/JPY; a long FXY is a short perp
DIVIDEND = {"SPY": 0.015, "QQQ": 0.007, "EWJ": 0.02, "TLT": 0.035}
STANDARD_FEE_BP = 9.0                    # HIP-3 without growth mode
GROWTH_FEE_BP = 0.9
NATIVE_FEE_BP = 4.5
SLIP_BP = 2.0
DEFAULT_FUNDING = 0.0548                 # the rate many xyz perps sit at: 0.5 x the 0.00125 %/h interest component
FX = {"FXE", "FXY"}
TARGET_VOL = 0.06
FAMILY_TRIALS = 7                        # the book's 6 clusters and this one
FIRM_TRIALS = REGISTRY_TRIALS            # HL_EDGE 95: the registry's count (apex/trials.py); was 33
TREND = {"lb_fast": 21, "lb_mid": 63, "lb_slow": 252}
CACHE = Path("data/xyz")


@dataclass(frozen=True)
class Venue:
    """Per-market costs of a market as its ETF proxy: side_bp per side, carry_ann charged on signed net exposure."""
    side_bp: Dict[str, float]
    carry_ann: Dict[str, float]


def _post(body: dict):
    from . import ratelimit
    from .data.funding import _get
    ratelimit.acquire(ratelimit.info_weight(body), "research")
    ans = json.loads(_get(HL_INFO, json.dumps(body).encode()))
    if isinstance(ans, list):
        extra = ratelimit.items_weight(body, len(ans))
        if extra:
            ratelimit.charge(extra)
    return ans


def fetch_funding(coin: str, now_ms: int, pause: float = 0.25) -> pd.Series:
    rows, t = [], 0
    while t < now_ms:
        batch = _post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": now_ms})
        time.sleep(pause)
        if not batch:
            break
        rows += batch
        if len(batch) < 500:
            break
        t = batch[-1]["time"] + 1
    return pd.Series([float(r["fundingRate"]) for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms"), name="rate")


def market_snapshot(refresh: bool = False) -> dict:
    """Fees, spreads and funding, saved once, so that a rerun of the test uses the same numbers."""
    path = CACHE / "snapshot.json"
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding="utf-8"))
    CACHE.mkdir(parents=True, exist_ok=True)
    now_ms = int(time.time() * 1000)
    out = {"taken": pd.Timestamp.now(tz="UTC").isoformat(), "markets": {}}
    books = {"xyz": _post({"type": "metaAndAssetCtxs", "dex": "xyz"}), "": _post({"type": "metaAndAssetCtxs"})}
    for etf, coin in PROXY.items():
        meta, ctx = books["xyz" if coin.startswith("xyz:") else ""]
        i = next(k for k, m in enumerate(meta["universe"]) if m["name"] == coin)
        m, c = meta["universe"][i], ctx[i]
        lo, hi = [float(x) for x in c["impactPxs"]]
        mid = float(c["midPx"])
        f = fetch_funding(coin, now_ms)
        f.to_frame().to_parquet(CACHE / f"{coin.replace(':', '_')}_funding.parquet")
        d = _post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d", "startTime": 0, "endTime": now_ms}})
        pd.DataFrame({"close": [float(r["c"]) for r in d]}, index=pd.to_datetime([r["t"] for r in d], unit="ms")).to_parquet(CACHE / f"{coin.replace(':', '_')}_1d.parquet")
        out["markets"][etf] = {"coin": coin, "growth": m.get("growthMode") == "enabled", "half_spread_bp": (hi - lo) / mid * 1e4 / 2,
                               "funding_ann": float(f.mean() * 24 * 365), "funding_n": int(len(f)), "volume_usd": float(c["dayNtlVlm"]),
                               "oi_usd": float(c["openInterest"]) * float(c["markPx"])}
    path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


def _side_bp(etf: str, m: dict, standard_fee: bool) -> float:
    coin = m["coin"]
    if not coin.startswith("xyz:"):
        fee = NATIVE_FEE_BP
    elif standard_fee or not m["growth"]:
        fee = STANDARD_FEE_BP
    else:
        fee = GROWTH_FEE_BP
    return fee + m["half_spread_bp"] + SLIP_BP


def venue_from(snapshot: dict, stress: bool = False) -> Venue:
    side, carry = {}, {}
    for etf, m in snapshot["markets"].items():
        side[etf] = _side_bp(etf, m, standard_fee=stress)
        f = m["funding_ann"]
        if stress and m["coin"].startswith("xyz:") and etf not in FX:
            f = DEFAULT_FUNDING
        carry[etf] = (-f if etf in INVERTED else f) + DIVIDEND.get(etf, 0.0)
    return Venue(side, carry)


def run_weights_perp(name: str, W: pd.DataFrame, P: pd.DataFrame, v: Venue) -> Sleeve:
    """As factors.run_weights, with per-market costs and carry on signed exposure. Weights at t's close earn t+1."""
    R = P.pct_change(fill_method=None).fillna(0.0)
    W = W.reindex_like(P).fillna(0.0) * RISK_UNIT
    W = W.where(P.notna(), 0.0)
    held = W.shift(1).fillna(0.0)
    gross = (held * R).sum(axis=1)
    cost = (W.diff().abs() * pd.Series(v.side_bp).reindex(P.columns) * 1e-4).sum(axis=1)
    carry = (held * pd.Series(v.carry_ann).reindex(P.columns) / 252).sum(axis=1)
    active = W.abs().sum(axis=1).shift(1).fillna(0) > 0
    start = active.idxmax() if active.any() else P.index[-1]
    r = (gross - cost - carry)[start:]
    pnl = (held * R).groupby(P.index.to_period("M")).sum().stack()
    pnl = pnl[pnl != 0]
    unit = pnl.abs().mean() or 1.0
    trades = pd.DataFrame({"r_multiple": (pnl / unit).to_numpy(), "pnl": pnl.to_numpy(), "bars_held": 21, "mfe_r": np.nan, "mae_r": np.nan, "sleeve": name})
    return Sleeve(name, r, trades, net=held.loc[r.index].sum(axis=1), gross=held.loc[r.index].abs().sum(axis=1))


def trend_parts(P: pd.DataFrame, cls: pd.Series, v: Venue, cache: dict, risk_pct: float = 0.005, equity: float = 1_000_000.0, etf_dir: str = "data/etf", crypto_dir: str = "data") -> list:
    """trend_vt per market as `breadth_sleeves` runs it, with this venue's cost per side; carry charged on the trades' net exposure.
    Daily bars from load_panel's sources. Keyed on cost so the variants do not repeat identical runs."""
    from . import config as C
    from .data.loaders import load_csv, resample
    from .features.context import build_context
    from .research import backtest_alpha
    from .risk.governor import RiskConfig
    rk = RiskConfig(risk_pct=risk_pct, max_lots=1e12, max_risk_pct=3 * risk_pct)
    parts, names = [], [c for c in P.columns]
    for sym in names:
        key = (sym, round(v.side_bp[sym], 6))
        if key not in cache:
            df = load_csv(f"{crypto_dir}/{sym}_H1.csv") if cls[sym] == "crypto" else load_csv(f"{etf_dir}/{sym}_D1.csv")
            if cls[sym] == "crypto":
                df = resample(df, "1D")
            ref = float(df["close"].median())
            c = v.side_bp[sym] * 1e-4 * ref
            # engine: spread is paid once a round trip, slippage on each fill, so a side costs spread/2 + slippage
            spec = SymbolSpec(sym, contract_size=1, vol_min=1e-4, vol_step=1e-4, vol_max=1e9, tick_size=1e-4, spread=c, commission_per_lot=0.0, slippage=c / 2)
            res = backtest_alpha(C.ALPHAS["trend_vt"](TREND), df, build_context(df), spec, rk, equity)
            from .backtest.metrics import daily_returns
            td = res.trades_df()
            if len(td):
                td["sleeve"] = sym
            r = daily_returns(res.equity)
            net, gross = exposure_from_trades(td, r.index, equity) if len(td) else (r * 0, r * 0)
            cache[key] = Sleeve(sym, r, td, net=net, gross=gross)
        s = cache[key]
        drag = s.net.reindex(s.returns.index).fillna(0.0) * v.carry_ann[sym] / 252
        parts.append(Sleeve(sym, s.returns - drag, s.trades, net=s.net, gross=s.gross))
    return parts


def trend_sleeve(P: pd.DataFrame, cls: pd.Series, v: Venue, cache: dict, etf_dir: str = "data/etf") -> Sleeve:
    parts = trend_parts(P, cls, v, cache, etf_dir=etf_dir)
    rep = combine(parts, 1, None, 252)
    return Sleeve("trend", rep["_returns"], pd.concat([s.trades for s in parts if len(s.trades)]))


def build_book(P: pd.DataFrame, cls: pd.Series, v: Venue, cache: dict, etf_dir: str = "data/etf") -> list:
    vol = np.log(P).diff().rolling(60, min_periods=30).std()
    return [trend_sleeve(P, cls, v, cache, etf_dir), run_weights_perp("xs_mom", xs_mom(P, cls, vol), P, v), run_weights_perp("risk_prem", risk_prem(P, cls, vol), P, v)]


def holdings(P: pd.DataFrame, cls: pd.Series, v: Venue, vol_ann: float = TARGET_VOL, etf_dir: str = "data/etf", crypto_dir: str = "data") -> pd.DataFrame:
    """Book weight per market held into each day, on the rules `evaluate` scores. Index is the day the position earns."""
    cache: dict = {}
    parts = trend_parts(P, cls, v, cache, etf_dir=etf_dir, crypto_dir=crypto_dir)
    Rt = pd.concat({s.name: s.returns for s in parts}, axis=1).sort_index()
    wt = risk_parity(Rt)
    idx = P.index
    trend = pd.DataFrame({s.name: (wt[s.name] * s.net.reindex(wt.index).fillna(0.0)) for s in parts}).reindex(idx).fillna(0.0)
    tr = (wt * Rt.fillna(0.0)).sum(axis=1)[Rt.notna().any(axis=1)]
    vol = np.log(P).diff().rolling(60, min_periods=30).std()
    held = {"trend": trend}
    rets = {"trend": tr}
    for name, fn in (("xs_mom", xs_mom), ("risk_prem", risk_prem)):
        W = fn(P, cls, vol).reindex_like(P).fillna(0.0) * RISK_UNIT
        held[name] = W.where(P.notna(), 0.0).shift(1).fillna(0.0)
        rets[name] = run_weights_perp(name, fn(P, cls, vol), P, v).returns
    R = pd.DataFrame(rets).sort_index()
    sw = risk_parity(R)
    rv = (sw * R.fillna(0.0)).sum(axis=1).rolling(90, min_periods=30).std().shift(1) * np.sqrt(252)
    lev = (vol_ann / rv).clip(upper=25.0).fillna(1.0)
    out = sum(held[k].mul(sw[k].reindex(idx).fillna(0.0), axis=0) for k in held)
    return out.mul(lev.reindex(idx).ffill().fillna(1.0), axis=0)


def load_universe():
    from .factors import load_panel
    P, cls = load_panel()
    keep = [c for c in PROXY if c in P.columns]
    return P[keep], cls[keep]


def evaluate(parts: list, label: str, vol: float = TARGET_VOL) -> dict:
    rep = combine(parts, FAMILY_TRIALS, vol, 252, var_sr=BOOK_VAR_SR)
    rp = rep.pop("_returns")
    rep.pop("corr", None)
    return {"label": label, "pass": rep["go_live"], "cagr": rep["cagr"], "sharpe": rep["sharpe"], "max_dd": rep["max_dd"], "mc95_dd": rep.get("mc_mdd_p95"),
            "psr": rep["psr"], "dsr_family": rep["dsr"], "dsr_firm": deflated_sharpe(rp, FIRM_TRIALS, BOOK_VAR_SR), "pf": rep["pooled_profit_factor"],
            "trades": rep["pooled_trades"], "gates": rep["gates"], "_r": rp, "by_period": {
                "2008-16": sharpe(rp["2008":"2016"], 252), "2017-21": sharpe(rp["2017":"2021"], 252), "2022-26": sharpe(rp["2022":], 252)}}


def tracking(snapshot: dict, P: pd.DataFrame) -> pd.DataFrame:
    """Weekly returns of each perp, net of its own funding, against its ETF since listing. Shortfall is ETF minus perp, per year."""
    rows = []
    for etf, m in snapshot["markets"].items():
        name = m["coin"].replace(":", "_")
        d = pd.read_parquet(CACHE / f"{name}_1d.parquet")["close"]
        f = pd.read_parquet(CACHE / f"{name}_funding.parquet")["rate"]
        fd = f.groupby(f.index.floor("D")).sum()
        px = d.resample("W-FRI").last()
        rp = px.pct_change(fill_method=None)
        if etf in INVERTED:
            rp, fd = (1 / px).pct_change(fill_method=None), -fd
        rp = rp - fd.reindex(d.index).fillna(0.0).resample("W-FRI").sum()
        re = P[etf].dropna().resample("W-FRI").last().pct_change(fill_method=None)
        j = pd.concat({"perp": rp, "etf": re}, axis=1).dropna()
        if len(j) < 4:
            rows.append({"etf": etf, "coin": m["coin"], "weeks": len(j)})
            continue
        diff = j["etf"] - j["perp"]
        rows.append({"etf": etf, "coin": m["coin"], "weeks": len(j), "corr": j.corr().iloc[0, 1], "shortfall_ann": diff.mean() * 52,
                     "shortfall_t": diff.mean() / (diff.std() / np.sqrt(len(diff)) or np.nan), "te_ann": diff.std() * np.sqrt(52)})
    return pd.DataFrame(rows)


def crypto_stream(vol: Optional[float] = None) -> pd.Series:
    """The crypto book's backtest on the fixed 30 coins: inverse-vol sleeves, as the paper book sizes them. Flattered by survivorship."""
    from .edges import hourly_vol, load_perp_panel, run_edge
    from .live.crypto_book import SLEEVES
    P, V, F = load_perp_panel()
    h = hourly_vol(P)
    R = pd.DataFrame({s: run_edge(s, P, V, F, h)["daily"] for s in SLEEVES}).dropna(how="all")
    w = risk_parity(R)
    out = (w * R.fillna(0.0)).sum(axis=1)
    return vol_target(out, vol, 365) if vol else out


def combine_fund(macro: pd.Series, crypto: pd.Series, vol: float = TARGET_VOL) -> dict:
    """Cluster 34. Crypto's calendar days compound onto macro's business days, then causal risk parity and the vol target."""
    idx = macro.index
    c = (1 + crypto).cumprod().reindex(idx.union(crypto.index)).ffill().reindex(idx).pct_change(fill_method=None)
    start = max(macro.first_valid_index(), crypto.index[0]) + pd.Timedelta(days=1)
    R = pd.DataFrame({"macro": macro, "crypto": c})[start:].dropna()
    f = vol_target((risk_parity(R) * R).sum(axis=1), vol, 252)
    eq = (1 + f).cumprod()
    return {"start": str(R.index[0].date()), "days": len(R), "corr": float(R.corr().iloc[0, 1]), "sharpe_macro": sharpe(R["macro"], 252), "sharpe_crypto": sharpe(R["crypto"], 252),
            "sharpe_fund": sharpe(f, 252), "max_dd": float((1 - eq / eq.cummax()).max()), "cagr": float(eq.iloc[-1] ** (252 / len(eq)) - 1), "_r": f}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="retake the market snapshot, which changes the test's cost inputs")
    a = ap.parse_args(argv)
    snap = market_snapshot(a.refresh)
    P, cls = load_universe()
    print(f"snapshot {snap['taken']}; {P.shape[1]} markets, {P.index[0].date()} to {P.index[-1].date()}")
    v, sv = venue_from(snap), venue_from(snap, stress=True)
    print(pd.DataFrame({"side_bp": v.side_bp, "carry_%": {k: x * 100 for k, x in v.carry_ann.items()}, "stress_side_bp": sv.side_bp, "stress_carry_%": {k: x * 100 for k, x in sv.carry_ann.items()}}).round(2).to_string())
    cache: dict = {}
    base = evaluate(build_book(P, cls, v, cache), "base")
    stress = evaluate(build_book(P, cls, sv, cache), "stress: 5.48 % funding and 9 bp fees")
    no_tlt = P.drop(columns="TLT")
    thin = evaluate(build_book(no_tlt, cls[no_tlt.columns], v, cache), "without TLT")
    rows = [base, stress, thin]
    print()
    for x in rows:
        print(f"{x['label']:40s} {'PASS' if x['pass'] else 'fail'} cagr {x['cagr']:6.2%} sharpe {x['sharpe']:.2f} maxdd {x['max_dd']:.1%} mc95 {x['mc95_dd']:.1%} psr {x['psr']:.3f} dsr7 {x['dsr_family']:.3f} dsr33 {x['dsr_firm']:.3f} pf {x['pf']:.2f} trades {x['trades']}")
        print(f"{'':40s} by period {({k: round(s, 2) for k, s in x['by_period'].items()})}; failed {[k for k, ok in x['gates'].items() if not ok]}")
    tr = tracking(snap, P)
    print("\ntracking since listing (weekly, perp net of funding against ETF)\n" + tr.round(3).to_string(index=False))
    fund = combine_fund(base["_r"], crypto_stream())
    print("\ncluster 34 " + json.dumps({k: (round(x, 3) if isinstance(x, float) else x) for k, x in fund.items() if k != "_r"}))
    out = Path("reports/fund")
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"macro": base["_r"], "fund": fund["_r"]}).to_parquet(out / "perp_book_returns.parquet")
    (out / "perp_book.json").write_text(json.dumps({"rows": [{k: x for k, x in r.items() if k != "_r"} for r in rows], "fund": {k: x for k, x in fund.items() if k != "_r"}, "tracking": tr.to_dict("records")}, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
