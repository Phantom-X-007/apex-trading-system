"""Cluster 233: bayes_band beyond crypto. Does the cluster 231 trend book work on gold, stocks, indices and commodities?

Registered 2026-11-08, after the data pull (only listing dates, bar counts and fee/growth flags were read) and before any result was computed.

Design, FIXED, nothing tuned: bayes_v2.positions(raw, "band_vt", n, "4h") for n in 30, 60, 120, the three books equally blended (as
apex/fund/estate_shadow.score_bayes_band): Bayesian trend posterior on 4h bars, long from > 0.6 until < 0.5, short from < 0.4 until > 0.5,
40 % annual vol target from the last 30 days capped at 2x, re-sized only on a side flip or > 25 % drift; a decision at a bar's close fills at
the next open, open-to-open returns, cost per unit of turnover per side, funding charged on what is held just before each settlement.

Data (data/lab/nonc, pulled 2026-11-08, read-only public endpoints):
  * Hyperliquid candleSnapshot keeps only the latest ~5,000 candles per interval: 1h bars reach back only to 2026-04-14, so every HL market
    uses the venue's own 4h candles (5,000 4h bars reach back past every listing). The design resamples to 4h on UTC 00/04/08.. anyway, which
    is exactly the venue's 4h grid, so 4h input gives the same bars as hourly input would.
  * Binance public archive: PAXGUSDT spot 1h 2020-08-28 .. 2023-12-31 (the PAXGUSDT perp only exists from 2025-03; it has no 2020-23 data).
  * Hyperliquid fundingHistory: PAXG pulled whole (from 2025-04-06); xyz markets from the earlier pulls of the same endpoint in
    data/hl/xyz/funding (read only), topped up to 2026-11-08.
  * Delisted xyz markets (URANIUM, ALUMINIUM, CORN, WHEAT, TTF, IBOV, VIX, DXY, ...) return no candles any more, so the basket holds only
    survivors. Stated as a caveat; nothing can be done about it from this source.

Groups, each judged on its own:
  a1 gold 2020-23  PAXG spot (Binance archive), scored 2020-09-27 (first bar + 30 days warm-up) .. 2023-12-31. Cost 6 bp a side (Binance
                   USD-M taker 5 bp + 1 bp slippage, as if traded on a perp). Funding NOT charged: no PAXG perp existed. Sensitivity only
                   (not the pass): a 10 %-a-year carry charged on long notional, shorts receive nothing.
  a2 gold HL       Hyperliquid native PAXG perp, listed 2025-03-27, scored from listing + 30 days .. 2026-11-07. Cost 5.5 bp a side
                   (HL base taker 4.5 bp + 1). HL hourly funding charged.
  a3 gold xyz      xyz:GOLD, listed 2025-12-22, scored from listing + 30 days .. 2026-11-07. Cost 10 bp a side (trade.xyz standard taker
                   9 bp + 1; GOLD has no growth mode). HL funding charged.
  b  xyz basket    every xyz stock, stock-index/ETF and commodity market listed on or before 2026-04-30 (so each has 6+ months) and still
                   served: BASKET below, 45 markets. Left out by class: xyz:GOLD (group a3), FX (JPY, EUR). Scored 2026-01-01 .. 2026-11-07;
                   each day the basket is the equal-weight mean of the markets live that day (listed + 30 days of warm-up). Cost 10 bp a side
                   for every market (standard taker 9 bp + 1: growth mode's 0.9 bp is the deployer's choice and can end). Sensitivity only:
                   growth-mode markets at 0.9 + 1 bp. HL funding charged.
Bar gaps: HL xyz markets quote 24/7 on oracle prices, so a full 4h grid is expected; bars are used as served, a missing bar is not filled
  (the position is held through it and the gap's move lands on the bar before). Missing-bar counts, longest gap, weekend bar share, weekend vs
  weekday move size and the share of zero-move bars are reported per market (weekend oracle prices for stocks may be near-frozen, which
  understates the 30-day vol and so raises size: reported, not corrected).
Control: 100 draws (seed 233_000 + group); in each, every instrument's position series (each of its three lengths) is circularly shifted by a
  random 30+ days of bars (min 180 4h bars from each end), as bayes_v2._book and score_bayes_band do. Keeps turnover and holding lengths,
  breaks timing.
Pass, per group: Sharpe (daily, 365, net of cost and funding) >= 0.75 AND above the controls' 95th percentile. A group with fewer than 182
  scored days is reported as CANNOT JUDGE, not passed or failed. Reference only: equal-weight long 1x hold, no cost, no funding.
One trial cluster, four groups, no selection among them.

python -m apex.bayes_nonc --fetch     pull the data into data/lab/nonc
python -m apex.bayes_nonc             run the registered test, write reports/bayes_nonc_233.json
"""
from __future__ import annotations

import io
import json
import sys
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path("data/lab/nonc")
HL_INFO = "https://api.hyperliquid.xyz/info"            # the same public endpoint as apex.live.hl_core_exec.HL_MAINNET_INFO
BINANCE_SPOT = "https://data.binance.vision/data/spot/monthly/klines/PAXGUSDT/1h/PAXGUSDT-1h-{ym}.zip"
END = pd.Timestamp("2026-11-08")                         # data pulled up to here (exclusive); last full day scored is 2026-11-07
XYZ_FUNDING_ON_DISK = Path("data/hl/xyz/funding")       # earlier pulls of the same fundingHistory endpoint, read only and topped up


def _post(body, tries: int = 4):
    import requests
    for k in range(tries):
        r = requests.post(HL_INFO, json=body, timeout=30)
        if r.status_code == 429:
            time.sleep(5 * (k + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"rate limited: {body}")


def _ms(t: pd.Timestamp) -> int:
    return int(pd.Timestamp(t).timestamp() * 1000)


def candles_frame(rows) -> pd.DataFrame:
    return pd.DataFrame({k: [float(r[s]) for r in rows] for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))},
                        index=pd.to_datetime([r["t"] for r in rows], unit="ms")).sort_index()


def hl_candles(coin: str, interval: str = "4h", start: str = "2024-01-01") -> pd.DataFrame:
    """Every candle the venue still serves (the latest ~5,000 per interval): paged forward from start."""
    parts, since = [], pd.Timestamp(start)
    while since < END:
        rows = _post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval, "startTime": _ms(since), "endTime": _ms(END)}})
        if not rows:
            break
        df = candles_frame(rows)
        parts.append(df)
        nxt = df.index[-1] + pd.Timedelta(interval)
        if nxt <= since or len(rows) < 4000:
            break
        since = nxt
    if not parts:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    d = pd.concat(parts)
    d = d[~d.index.duplicated(keep="last")].sort_index()
    return d[d.index + pd.Timedelta(interval) <= END]


def hl_funding(coin: str, start: pd.Timestamp) -> pd.Series:
    """Hourly funding per settlement (positive: longs pay), paged 500 at a time."""
    out, since = [], pd.Timestamp(start)
    while since < END:
        rows = _post({"type": "fundingHistory", "coin": coin, "startTime": _ms(since), "endTime": _ms(END)})
        if not rows:
            break
        out += rows
        last = pd.to_datetime(rows[-1]["time"], unit="ms")
        if len(rows) < 500 or last <= since:
            break
        since = last + pd.Timedelta(milliseconds=1)
        time.sleep(1.0)
    if not out:
        return pd.Series(dtype=float, name="rate")
    s = pd.Series([float(r["fundingRate"]) for r in out], index=pd.to_datetime([r["time"] for r in out], unit="ms"), name="rate")
    return s[~s.index.duplicated(keep="last")].sort_index()


def binance_spot_paxg(first: str = "2020-08", last: str = "2023-12") -> pd.DataFrame:
    import requests
    parts = []
    for ym in pd.period_range(first, last, freq="M").astype(str):
        r = requests.get(BINANCE_SPOT.format(ym=ym), timeout=60)
        if r.status_code == 404:
            continue
        r.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            raw = pd.read_csv(z.open(z.namelist()[0]), header=None)
        if not str(raw.iloc[0, 0]).isdigit():                  # some months carry a header row
            raw = raw.iloc[1:].astype(float)
        t = raw[0].astype("int64")
        t = np.where(t > 10**14, t // 1000, t)                # microseconds from 2025 on
        parts.append(pd.DataFrame({"open": raw[1].astype(float).values, "high": raw[2].astype(float).values, "low": raw[3].astype(float).values,
                                   "close": raw[4].astype(float).values, "volume": raw[5].astype(float).values},
                                  index=pd.to_datetime(t, unit="ms")))
    d = pd.concat(parts).sort_index()
    return d[~d.index.duplicated(keep="last")]


def fetch() -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "h4").mkdir(exist_ok=True)
    (OUT / "funding").mkdir(exist_ok=True)
    log = {"pulled_at": str(pd.Timestamp.now("UTC")), "end": str(END), "markets": {}}
    meta = _post({"type": "meta", "dex": "xyz"})
    uni = meta["universe"]
    (OUT / "xyz_universe.json").write_text(json.dumps(uni, indent=1), encoding="utf-8")
    coins = [u["name"] for u in uni] + ["PAXG"]
    for coin in coins:
        f = OUT / "h4" / f"{coin.replace(':', '_')}.parquet"
        d = hl_candles(coin, "4h")
        if len(d):
            d.to_parquet(f)
        h1 = _post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": _ms("2024-01-01"), "endTime": _ms(END)}})
        log["markets"][coin] = {"h4_bars": len(d), "h4_first": str(d.index[0]) if len(d) else None, "h4_last": str(d.index[-1]) if len(d) else None,
                                "h1_first": str(pd.to_datetime(h1[0]["t"], unit="ms")) if h1 else None}
        time.sleep(0.3)
    # funding: PAXG (native) pulled whole; xyz markets topped up from the earlier pulls of the same endpoint
    s = hl_funding("PAXG", pd.Timestamp("2025-03-01"))
    s.to_frame().to_parquet(OUT / "funding" / "PAXG.parquet")
    log["funding"] = {"PAXG": [str(s.index[0]), str(s.index[-1]), len(s)] if len(s) else None}
    for coin in coins[:-1]:
        name = coin.replace(":", "_")
        if not log["markets"][coin]["h4_bars"]:
            continue
        p = XYZ_FUNDING_ON_DISK / f"{name}.parquet"
        old = pd.read_parquet(p)["rate"] if p.exists() else pd.Series(dtype=float, name="rate")
        since = old.index[-1] + pd.Timedelta(milliseconds=1) if len(old) else pd.Timestamp(log["markets"][coin]["h4_first"])
        if since < END - pd.Timedelta(hours=2):
            new = hl_funding(coin, since)
            old = pd.concat([old, new]) if len(old) else new
        old = old[~old.index.duplicated(keep="last")].sort_index()
        old.to_frame("rate").to_parquet(OUT / "funding" / f"{name}.parquet")
        log["funding"][coin] = [str(old.index[0]), str(old.index[-1]), len(old)] if len(old) else None
    paxg = binance_spot_paxg()
    paxg.to_parquet(OUT / "paxg_spot_1h_2020_2023.parquet")
    log["paxg_spot"] = [str(paxg.index[0]), str(paxg.index[-1]), len(paxg)]
    (OUT / "fetch_log.json").write_text(json.dumps(log, indent=1), encoding="utf-8")
    return log


# ---------------------------------------------------------------- the test (fixed design: bayes_v2 band_vt, 4h, lengths 30/60/120 blended)

LENGTHS = (30, 60, 120)
WARM_DAYS = 30
MIN_DAYS = 182                       # under ~6 months of scored days the test is reported as not judgeable
DRAWS = 100
SEED = 233_000
BAR = pd.Timedelta("4h")
A1_START, A1_END = pd.Timestamp("2020-01-01"), pd.Timestamp("2023-12-31")      # effective start is first bar + 30 days
HL_START = pd.Timestamp("2025-01-01")                                           # effective start is listing + 30 days
BASKET_START = pd.Timestamp("2026-01-01")
END_SCORED = pd.Timestamp("2026-11-07")
BASKET = tuple("xyz:" + c for c in (
    "XYZ100 NVDA TSLA PLTR AMZN GOOGL MSFT META AAPL COIN HOOD MSTR INTC AMD ORCL NFLX CRCL MU SILVER CL SNDK RIVN COPPER BABA NATGAS "
    "USAR CRWV PLATINUM URNM TSM SKHX HYUNDAI SMSN EWJ EWY BRENTOIL PALLADIUM SP500 DKNG COST HIMS LLY JP225 KR200 BIRD").split())


def side_cost_bp(fee_bp: float, slip_bp: float = 1.0) -> float:
    return (fee_bp + slip_bp) * 1e-4


def _sharpe(x: pd.Series) -> float:
    from . import strat_lab as sl
    return sl.sharpe(x)


def continuous_daily(d: pd.DataFrame, w: pd.Series, rate: pd.Series | None, side_cost: float) -> pd.Series:
    """bayes_v2.continuous_daily with the per-side cost as an argument (identical when side_cost == bayes_v2.SIDE_COST)."""
    o = d["open"]
    held = w.shift(1).fillna(0.0)
    ret = (o.shift(-1) / o - 1).fillna(0.0)
    pnl = held * ret - held.diff().abs().fillna(held.abs()) * side_cost
    out = pnl.groupby(pnl.index.floor("D")).sum()
    if rate is not None and len(rate):
        r = rate[(rate.index >= d.index[0]) & (rate.index <= d.index[-1])]
        at = held.reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()
        f = pd.Series(-at * r.to_numpy(), index=r.index)
        out = out.add(f.groupby(f.index.floor("D")).sum(), fill_value=0.0)
    return out


def books(raw: pd.DataFrame, flatten_at_end: bool = False):
    """[(4h bars, weight)] for the three posterior lengths. A delisted market is flattened at the open of its last bar."""
    from . import bayes_v2 as bv
    raw = raw.assign(volume=raw["volume"].fillna(1.0))
    out = []
    for n in LENGTHS:
        d, w = bv.positions(raw, "band_vt", n, "4h")
        w = w.astype(float)
        if flatten_at_end and len(w) > 2:
            w = w.copy()
            w.iloc[-2:] = 0.0
        out.append((d, w))
    return out


def roll(w: pd.Series, rng: np.random.Generator, min_bars: int) -> pd.Series:
    """Circular shift by a random min_bars .. len - min_bars bars (30+ days of 4h bars): keeps turnover and holding lengths, breaks timing."""
    if len(w) <= 2 * min_bars:
        return w
    k = int(rng.integers(min_bars, len(w) - min_bars))
    return pd.Series(np.roll(w.to_numpy(), k), index=w.index)


def instrument_daily(bk, rate, side_cost: float, days: pd.DatetimeIndex, rng=None) -> pd.Series:
    tot = pd.Series(0.0, index=days)
    for d, w in bk:
        if rng is not None:
            w = roll(w, rng, int(WARM_DAYS * pd.Timedelta("1D") / BAR))
        tot = tot.add(continuous_daily(d, w, rate, side_cost).reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / len(bk)


def live_days(d: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    a = max(d.index[0].floor("D") + pd.Timedelta(days=WARM_DAYS), start)
    b = min(d.index[-1].floor("D"), end)
    return pd.date_range(a, b, freq="D") if b >= a else pd.DatetimeIndex([])


def group_daily(inst: dict, start: pd.Timestamp, end: pd.Timestamp, rng=None, cost_key: str = "cost") -> pd.Series:
    """Equal weight across the instruments live that day (listed + 30 days of warm-up, not yet delisted)."""
    cols = {}
    for name, it in inst.items():
        days = live_days(it["bars"], start, end)
        if len(days):
            cols[name] = instrument_daily(it["books"], it["rate"], it[cost_key], days, rng)
    if not cols:
        return pd.Series(dtype=float)
    return pd.DataFrame(cols).mean(axis=1).dropna()


def stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    return {"sharpe": round(_sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2) if len(b) else None, "days": int(len(b)),
            "first": str(b.index[0].date()) if len(b) else None, "last": str(b.index[-1].date()) if len(b) else None}


def gaps(d: pd.DataFrame) -> dict:
    """Missing 4h bars against a full 24/7 grid, the longest gap, and how weekend bars move against weekday ones."""
    h4 = d.resample("4h").agg({"open": "first", "close": "last"}).dropna()
    grid = pd.date_range(h4.index[0], h4.index[-1], freq="4h")
    miss = grid.difference(h4.index)
    step = h4.index.to_series().diff().dropna()
    r = (h4["close"] / h4["open"] - 1).abs()
    wk = np.asarray(r.index.dayofweek >= 5)
    return {"bars": int(len(h4)), "missing_4h": int(len(miss)), "longest_gap_h": float(step.max() / pd.Timedelta("1h")) if len(step) else 0.0,
            "weekend_bar_share": round(float(wk.mean()), 3),
            "weekend_vs_weekday_abs_move": round(float(r[wk].mean() / r[~wk].mean()), 3) if wk.any() and (~wk).any() else None,
            "zero_move_bar_share": round(float((r == 0).mean()), 3)}


def hold_daily(inst: dict, start, end) -> pd.Series:
    """Reference only: each instrument held long 1x, no cost, no funding, equal weight across live instruments."""
    cols = {}
    for name, it in inst.items():
        days = live_days(it["bars"], start, end)
        if len(days):
            o = it["bars"]["open"]
            r = (o.shift(-1) / o - 1).fillna(0.0)
            cols[name] = r.groupby(r.index.floor("D")).sum().reindex(days, fill_value=0.0)
    return pd.DataFrame(cols).mean(axis=1).dropna() if cols else pd.Series(dtype=float)


def _load_hl(coin: str, fee_bp: float, growth_fee_bp: float | None, delisted: bool) -> dict:
    name = coin.replace(":", "_")
    bars = pd.read_parquet(OUT / "h4" / f"{name}.parquet")
    fp = OUT / "funding" / f"{name}.parquet"
    rate = pd.read_parquet(fp)["rate"] if fp.exists() else pd.Series(dtype=float)
    rate.index = pd.DatetimeIndex(rate.index).floor("s")
    rate = rate[~rate.index.duplicated(keep="last")].sort_index()
    return {"bars": bars, "rate": rate, "books": books(bars, flatten_at_end=delisted), "cost": side_cost_bp(fee_bp),
            "cost_growth": side_cost_bp(growth_fee_bp if growth_fee_bp is not None else fee_bp), "gaps": gaps(bars),
            "funding_first": str(rate.index[0]) if len(rate) else None, "funding_last": str(rate.index[-1]) if len(rate) else None}


def evaluate(inst: dict, start, end, seed: int) -> dict:
    b = group_daily(inst, start, end)
    out = {"instruments": len(inst), **stats(b)}
    rng = np.random.default_rng(seed)
    ctrl = [_sharpe(group_daily(inst, start, end, rng)) for _ in range(DRAWS)]
    out["control_p95"] = round(float(np.percentile(ctrl, 95)), 3)
    out["control_median"] = round(float(np.median(ctrl)), 3)
    out["judgeable"] = bool(out["days"] >= MIN_DAYS)
    out["pass"] = bool(out["sharpe"] >= 0.75 and out["sharpe"] > out["control_p95"]) if out["judgeable"] else None
    out["verdict"] = "CANNOT JUDGE (under 6 months)" if not out["judgeable"] else ("PASS" if out["pass"] else "FAIL")
    out["hold_long_1x_reference"] = stats(hold_daily(inst, start, end))
    return out


def run() -> dict:
    uni = {u["name"]: u for u in json.loads((OUT / "xyz_universe.json").read_text(encoding="utf-8"))}
    res = {"cluster": 233, "design": "bayes_band: bayes_v2 band_vt on 4h, posterior lengths 30/60/120 equally blended, untuned",
           "groups": {}, "gaps": {}}
    # (a1) PAXG 2020-23, Binance spot archive, 5 bp + 1 a side, no funding (no PAXG perp existed)
    spot = pd.read_parquet(OUT / "paxg_spot_1h_2020_2023.parquet")
    spot = spot[spot.index < pd.Timestamp("2024-01-01")]
    a1 = {"PAXG_spot": {"bars": spot, "rate": None, "books": books(spot), "cost": side_cost_bp(5.0), "gaps": gaps(spot)}}
    g = evaluate(a1, A1_START, A1_END, SEED + 1)
    carry = pd.Series(0.10 / 365 / 24, index=pd.date_range(spot.index[0], spot.index[-1], freq="1h"))   # longs pay, shorts get nothing
    held = {"PAXG_spot": {**a1["PAXG_spot"], "rate": None}}
    g["sens_long_carry_10pct"] = stats(_long_carry(held["PAXG_spot"], carry, A1_START, A1_END))
    res["groups"]["a1_paxg_2020_23"] = g
    # (a2) Hyperliquid PAXG perp, 4.5 bp + 1, HL funding
    a2 = {"PAXG": _load_hl("PAXG", 4.5, None, False)}
    res["groups"]["a2_paxg_hl"] = evaluate(a2, HL_START, END_SCORED, SEED + 2)
    # (a3) xyz:GOLD, standard fee 9 bp + 1 (no growth mode), HL funding
    a3 = {"xyz:GOLD": _load_hl("xyz:GOLD", 9.0, None, False)}
    res["groups"]["a3_gold_xyz"] = evaluate(a3, HL_START, END_SCORED, SEED + 3)
    # (b) the registered basket
    b = {}
    for coin in BASKET:
        u = uni.get(coin, {})
        if not (OUT / "h4" / f"{coin.replace(':', '_')}.parquet").exists():
            continue
        b[coin] = _load_hl(coin, 9.0, 0.9 if u.get("growthMode") == "enabled" else None, bool(u.get("isDelisted")))
    gb = evaluate(b, BASKET_START, END_SCORED, SEED + 4)
    gb["missing_from_basket"] = [c for c in BASKET if c not in b]
    gb["sens_growth_fee"] = stats(group_daily(b, BASKET_START, END_SCORED, cost_key="cost_growth"))
    gb["per_market_descriptive"] = {c: {"sharpe": round(_sharpe(x := group_daily({c: b[c]}, BASKET_START, END_SCORED)), 2),
                                        "annual_pct": round(float(x.mean()) * 365 * 100, 1), "days": len(x)} for c in b}
    res["groups"]["b_xyz_basket"] = gb
    for grp in (a1, a2, a3, b):
        for k, it in grp.items():
            res["gaps"][k] = it["gaps"]
    res["funding_range"] = {k: [it.get("funding_first"), it.get("funding_last")] for grp in (a2, a3, b) for k, it in grp.items()}
    return res


def _long_carry(it: dict, carry: pd.Series, start, end) -> pd.Series:
    """Sensitivity for 2020-23 gold: charge carry only while long (the rate series is applied to long notional only)."""
    days = live_days(it["bars"], start, end)
    tot = pd.Series(0.0, index=days)
    for d, w in it["books"]:
        x = continuous_daily(d, w, None, it["cost"])
        held = w.shift(1).fillna(0.0).clip(lower=0.0)
        c = (held.reindex(carry.index, method="ffill").fillna(0.0) * carry)
        x = x.add(-c.groupby(c.index.floor("D")).sum(), fill_value=0.0)
        tot = tot.add(x.reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / len(it["books"])


if __name__ == "__main__":
    if "--fetch" in sys.argv:
        lg = fetch()
        print(json.dumps({k: v for k, v in lg.items() if k != "markets"}, indent=1)[:3000])
    else:
        r = run()
        Path("reports").mkdir(exist_ok=True)
        Path("reports/bayes_nonc_233.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
        for g, v in r["groups"].items():
            print(g, {k: v[k] for k in ("instruments", "sharpe", "annual_pct", "max_dd_pct", "days", "first", "last", "control_p95", "verdict")})
