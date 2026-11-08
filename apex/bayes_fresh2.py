"""Cluster 238b: bayes_band, exactly as live, on Binance USD-M perps that no earlier cluster used. Extra out-of-sample evidence; one trial.

Registered 2026-11-08, before any price or funding file was downloaded or any result computed.

Design, FIXED (nothing tuned, nothing re-picked): bayes_v2.positions(raw, "band_vt", n, "4h") for n in 30, 60, 120, the three books
equally blended, as apex/fund/estate_shadow.score_bayes_band and clusters 231/232/236: Bayesian trend posterior on 4h bars, long from > 0.6
until < 0.5, short from < 0.4 until > 0.5, 40 % annual vol target from the last 30 days capped at 2x, re-sized only on a side flip or more
than 25 % drift. A decision at a 4h bar's close fills at the next 4h open (open-to-open returns), 4.5 bp a side per unit of turnover
(bayes_v2.SIDE_COST), Binance funding charged on what is held just before each settlement (bayes_v2.continuous_daily).

Coins (rule fixed before the listing was read; nothing about prices is used to choose):
  universe  every symbol in data/perp_universe.txt (the archive's list of Binance USD-M perps ever listed, delisted included) that ends in
            USDT and is not a dated contract ('_' in the name).
  excluded  every coin of data/lab/build, test, y2026, fresh2020 and nonc (and their renames: kPEPE = 1000PEPE, MATIC -> POL, EOS -> A,
            MKR -> SKY), indices and non-crypto (DEFI, BTCDOM, FOOTBALL, BLUEBIRD, XAU, XAG, XPT, XPD, PAXG), stablecoins (USDC, TUSD, BUSD,
            USDP, FDUSD, USDE, USD1).
  history   the months with a 1h kline file in data.binance.vision/data/futures/um/monthly/klines/{SYM}/1h/ between 2020-01 and 2026-10;
            a coin needs >= 24 such months and at least one monthly fundingRate file.
  pick      the 30 earliest by first such month, ties alphabetical. Delisted coins stay in (no survivor filter): a delisted coin is held
            to its last bar and is cash after.
  resolved  (--list, 2026-11-09, before any price file was read; 835 candidates, 300 with 24+ months) BAT IOST IOTA NEO ONT QTUM XMR KNC
            ZIL ZRX BAND KAVA OMG RLC SXP WAVES YFI BAL BLZ EGLD ENJ FLM FTM HNT ICX RUNE SRM STORJ TRB KSM.
Data      data/lab/fresh2/{COIN}.parquet (1h OHLCV, 2020-01 .. 2026-10, each from listing to delisting) and data/lab/fresh2/funding/{COIN}.parquet.
Book      the mean over every (coin, length) slot, 90 fixed slots: a coin not yet listed or already delisted is cash, not leverage on the rest.
          Scored on every day from the first bar of any coin to the last; bars before a coin's posterior has warmed up hold the design's own
          flat start, as clusters 231/232 did.
Addendum  (2026-11-09, after the data-quality check, before any result) the archive keeps serving a delisted symbol as frozen zero-volume
          bars (BAL BLZ FLM FTM HNT ICX OMG SRM STORJ SXP WAVES; one run each, always at the end). As registered, a delisted coin is cash
          after its last bar: each series is cut at its last 1h bar with volume > 0, the position is closed at the last 4h open (exit cost
          paid, as bayes_nonc.books(flatten_at_end)), and funding after the cut is not charged. All 30 still have 24+ months of trading.
Control   100 draws (seed 238_000 + k); in each, every slot's weight series is circularly shifted by a random 180 .. len-180 4h bars
          (30+ days), as estate_shadow.score_bayes_band. Keeps each slot's turnover and holding lengths, breaks timing.
Pass      the 1/N book's daily Sharpe (365) >= 0.5 AND above the controls' 95th percentile. Per-year returns, annual, max DD reported.

python -m apex.bayes_fresh2 --list    list the archive and fix the coins (writes data/lab/fresh2/listing.json)
python -m apex.bayes_fresh2 --fetch   download the chosen coins' 1h klines and funding
python -m apex.bayes_fresh2           run the registered test, write reports/bayes_fresh2_238.json/.md
"""
from __future__ import annotations

import io
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path("data/lab/fresh2")
UNIVERSE = Path("data/perp_universe.txt")
USED_ROOTS = (Path("data/lab/build"), Path("data/lab/test"), Path("data/lab/y2026"), Path("data/lab/fresh2020"))
RENAMES = {"KPEPE": "1000PEPE", "MATIC": "POL", "EOS": "A", "MKR": "SKY"}
NON_CRYPTO = {"DEFI", "BTCDOM", "FOOTBALL", "BLUEBIRD", "XAU", "XAG", "XPT", "XPD", "PAXG",
              "USDC", "TUSD", "BUSD", "USDP", "FDUSD", "USDE", "USD1"}
FIRST_M, LAST_M = "2020-01", "2026-10"
MIN_MONTHS = 24
N_COINS = 30
LENGTHS = (30, 60, 120)
DRAWS = 100
SEED = 238_000
MIN_SHIFT = 180                                    # 4h bars: 30 days
S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision?delimiter=/&prefix=data/futures/um/monthly/{kind}/{s}/{sub}"
KLINES = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1h/{s}-1h-{m}.zip"
FUNDING = "https://data.binance.vision/data/futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m}.zip"
UA = {"User-Agent": "apex-research/1.0"}


def _get(url: str, timeout: int = 60, retries: int = 5) -> bytes:
    import time
    for k in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404 or k == retries - 1:
                raise
            time.sleep(3 * 2 ** k)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if k == retries - 1:
                raise
            time.sleep(3 * 2 ** k)
    raise RuntimeError(url)


# ---------------------------------------------------------------- coin choice (from the archive listing only)

def used_coins() -> set:
    used = {f.stem.upper() for root in USED_ROOTS for f in root.glob("*.parquet")} | {"PAXG"}
    return used | {RENAMES[c] for c in list(used) if c in RENAMES}


def candidates(symbols, used: set) -> list:
    out = []
    for s in symbols:
        s = s.strip()
        if not s.endswith("USDT") or not re.fullmatch(r"[A-Z0-9]+", s):     # dated contracts ('_') and non-ASCII names out
            continue
        coin = s[:-4]
        if not coin or coin in used or coin in NON_CRYPTO:
            continue
        out.append(s)
    return sorted(set(out))


def months_listed(symbol: str, kind: str = "klines", sub: str = "1h/") -> list:
    """YYYY-MM of every monthly file the archive holds for the symbol (S3 listing, paged by marker)."""
    months, marker = [], ""
    while True:
        xml = _get(S3.format(kind=kind, s=symbol, sub=sub) + (f"&marker={marker}" if marker else "")).decode()
        keys = re.findall(r"<Key>([^<]+)</Key>", xml)
        months += [m.group(1) for k in keys if k.endswith(".zip") and (m := re.search(r"-(\d{4}-\d{2})\.zip$", k))]
        if "<IsTruncated>true</IsTruncated>" not in xml or not keys:
            break
        marker = keys[-1]
    return sorted(set(months))


def pick(listing: dict, n: int = N_COINS) -> list:
    """listing: symbol -> {"klines": [months], "funding": [months]}. The n earliest by first in-window kline month, ties alphabetical."""
    ok = []
    for s, v in listing.items():
        m = [x for x in v["klines"] if FIRST_M <= x <= LAST_M]
        if len(m) >= MIN_MONTHS and v["funding"]:
            ok.append((m[0], s))
    return [s for _, s in sorted(ok)[:n]]


def list_archive(threads: int = 8) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    syms = candidates(UNIVERSE.read_text(encoding="utf-8").split(), used_coins())
    with ThreadPoolExecutor(threads) as ex:
        kl = dict(zip(syms, ex.map(months_listed, syms)))
    long_enough = [s for s in syms if len([x for x in kl[s] if FIRST_M <= x <= LAST_M]) >= MIN_MONTHS]
    with ThreadPoolExecutor(threads) as ex:
        fd = dict(zip(long_enough, ex.map(lambda s: months_listed(s, "fundingRate", ""), long_enough)))
    listing = {s: {"klines": kl[s], "funding": fd.get(s, [])} for s in syms}
    chosen = pick({s: listing[s] for s in long_enough})
    out = {"listed_at": str(pd.Timestamp.now("UTC")), "candidates": len(syms), "long_enough": len(long_enough),
           "chosen": chosen, "listing": listing}
    (OUT / "listing.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


# ---------------------------------------------------------------- data

def parse_klines(raw: bytes) -> pd.DataFrame:
    z = zipfile.ZipFile(io.BytesIO(raw))
    text = z.read(z.namelist()[0])
    bare = text[:1].isdigit()
    d = pd.read_csv(io.BytesIO(text), header=None if bare else 0)
    d = d.iloc[:, :6]
    d.columns = ["open_time", "open", "high", "low", "close", "volume"]
    t = pd.to_numeric(d["open_time"])
    t = t.where(t < 1e14, t // 1000)                                  # microseconds from 2025 on
    out = d[["open", "high", "low", "close", "volume"]].astype(float)
    out.index = pd.to_datetime(t, unit="ms")
    out.index.name = None
    return out


def parse_funding(raw: bytes) -> pd.Series:
    z = zipfile.ZipFile(io.BytesIO(raw))
    df = pd.read_csv(z.open(z.namelist()[0]))
    tcol = "calc_time" if "calc_time" in df.columns else df.columns[0]
    rcol = "last_funding_rate" if "last_funding_rate" in df.columns else df.columns[-1]
    t = pd.to_numeric(df[tcol])
    t = t.where(t < 1e14, t // 1000)
    return pd.Series(df[rcol].astype(float).to_numpy(), index=pd.to_datetime(t, unit="ms").to_numpy(), name="rate")


def fetch_symbol(sym: str, listing: dict) -> dict:
    coin = sym[:-4]
    (OUT / "funding").mkdir(parents=True, exist_ok=True)
    kp, fp = OUT / f"{coin}.parquet", OUT / "funding" / f"{coin}.parquet"
    if not kp.exists():
        parts = [parse_klines(_get(KLINES.format(s=sym, m=m))) for m in listing["klines"] if FIRST_M <= m <= LAST_M]
        d = pd.concat(parts).sort_index()
        d = d[~d.index.duplicated(keep="last")]
        d.to_parquet(kp)
    if not fp.exists():
        parts = [parse_funding(_get(FUNDING.format(s=sym, m=m))) for m in listing["funding"] if FIRST_M <= m <= LAST_M]
        s = pd.concat(parts).sort_index()
        s.index = pd.DatetimeIndex(s.index).floor("s")
        s = s[~s.index.duplicated(keep="last")]
        s.to_frame("rate").to_parquet(fp)
    d, s = pd.read_parquet(kp), pd.read_parquet(fp)["rate"]
    return {"coin": coin, "bars": len(d), "first": str(d.index[0]), "last": str(d.index[-1]), "funding": len(s),
            "funding_first": str(s.index[0]), "funding_last": str(s.index[-1])}


def fetch(threads: int = 6) -> list:
    lst = json.loads((OUT / "listing.json").read_text(encoding="utf-8"))
    with ThreadPoolExecutor(threads) as ex:
        log = list(ex.map(lambda s: fetch_symbol(s, lst["listing"][s]), lst["chosen"]))
    (OUT / "fetch_log.json").write_text(json.dumps(log, indent=1), encoding="utf-8")
    return log


# ---------------------------------------------------------------- the test

def coin_books(coin: str):
    """[(4h bars, weight)] for the three lengths, and the coin's funding, exactly as estate_shadow.bayes_band_book on complete archive bars."""
    from . import bayes_v2 as bv
    raw, delisted = trading_bars(pd.read_parquet(OUT / f"{coin}.parquet"))
    raw = raw.assign(volume=raw["volume"].fillna(1.0))
    rate = pd.read_parquet(OUT / "funding" / f"{coin}.parquet")["rate"]
    rate = rate[rate.index <= raw.index[-1] + pd.Timedelta(hours=1)]
    out = []
    for n in LENGTHS:
        d, w = bv.positions(raw, "band_vt", n, "4h")
        w = w.astype(float)
        if delisted and len(w) > 2:
            w = w.copy()
            w.iloc[-2:] = 0.0                       # closed at the last 4h open, exit cost paid
        out.append((d, w))
    return out, rate


def trading_bars(raw: pd.DataFrame):
    """Cut a terminal run of frozen zero-volume bars (how the archive serves a delisted symbol). Returns (bars, was_cut)."""
    nz = np.flatnonzero(raw["volume"].to_numpy() > 0)
    if not len(nz) or nz[-1] == len(raw) - 1:
        return raw, False
    return raw.iloc[: nz[-1] + 1], True


def roll(w: pd.Series, rng: np.random.Generator, min_bars: int = MIN_SHIFT) -> pd.Series:
    if len(w) <= 2 * min_bars:
        return w
    k = int(rng.integers(min_bars, len(w) - min_bars))
    return pd.Series(np.roll(w.to_numpy(), k), index=w.index)


def book(slots: dict, days: pd.DatetimeIndex, n_slots: int, rng=None) -> pd.Series:
    """slots: (coin, n) -> (d, w, rate). Mean over the fixed slot count."""
    from . import bayes_v2 as bv
    tot = pd.Series(0.0, index=days)
    for (d, w, rate) in slots.values():
        if rng is not None:
            w = roll(w, rng)
        tot = tot.add(bv.continuous_daily(d, w, rate).reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / n_slots


def stats(b: pd.Series) -> dict:
    from . import strat_lab as sl
    eq = (1 + b).cumprod()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2), "days": int(len(b))}


def _load_all():
    lst = json.loads((OUT / "listing.json").read_text(encoding="utf-8"))
    coins = [s[:-4] for s in lst["chosen"]]
    slots, lo, hi = {}, [], []
    for c in coins:
        bks, rate = coin_books(c)
        for n, (d, w) in zip(LENGTHS, bks):
            slots[(c, n)] = (d, w, rate)
        lo.append(bks[0][0].index.min())
        hi.append(bks[0][0].index.max())
    days = pd.date_range(min(lo).floor("D"), max(hi).floor("D"), freq="D")
    return coins, slots, days


def _control(seed: int) -> float:
    from . import strat_lab as sl
    coins, slots, days = _load_all()
    return sl.sharpe(book(slots, days, len(coins) * len(LENGTHS), np.random.default_rng(seed)))


def run(workers: int = 12) -> dict:
    from . import strat_lab as sl
    coins, slots, days = _load_all()
    n_slots = len(coins) * len(LENGTHS)
    b = book(slots, days, n_slots)
    with ProcessPoolExecutor(workers) as pool:
        ctrl = list(pool.map(_control, [SEED + k for k in range(DRAWS)]))
    p95 = float(np.percentile(ctrl, 95))
    s = stats(b)
    per_coin = {}
    for c in coins:
        x = book({k: v for k, v in slots.items() if k[0] == c}, days, len(LENGTHS))
        live = x[(x.index >= slots[(c, 30)][0].index.min().floor("D")) & (x.index <= slots[(c, 30)][0].index.max().floor("D"))]
        per_coin[c] = {"sharpe_live": round(sl.sharpe(live), 2), "total_pct": round(float(x.sum()) * 100, 1),
                       "first": str(slots[(c, 30)][0].index.min().date()), "last": str(slots[(c, 30)][0].index.max().date())}
    eq = (1 + b)
    out = {"cluster": "238b", "design": "bayes_band: band_vt 4h, lengths 30/60/120 blended, tv 0.40 cap 2, sticky 0.25, next-open fill, "
                                         "4.5 bp a side, Binance funding",
           "coins": coins, "slots": n_slots, "first_day": str(days[0].date()), "last_day": str(days[-1].date()),
           **s, "control_p95": round(p95, 3), "control_median": round(float(np.median(ctrl)), 3),
           "control_share_at_or_above": round(float(np.mean(np.array(ctrl) >= s["sharpe"])), 3),
           "by_year_pct": {str(y): round(float(eq[eq.index.year == y].prod() - 1) * 100, 1) for y in sorted(set(days.year))},
           "by_year_sharpe": {str(y): round(sl.sharpe(b[b.index.year == y]), 2) for y in sorted(set(days.year))},
           "coins_live_by_year": {str(y): sum(1 for c in coins if slots[(c, 30)][0].index.min().year <= y <= slots[(c, 30)][0].index.max().year)
                                  for y in sorted(set(days.year))},
           "coins_positive": sum(v["total_pct"] > 0 for v in per_coin.values()), "per_coin": per_coin}
    out["pass"] = bool(s["sharpe"] >= 0.5 and s["sharpe"] > p95)
    out["verdict"] = "PASS" if out["pass"] else "FAIL"
    return out


def report_md(r: dict) -> str:
    lines = [f"# Cluster 238b: bayes_band on {len(r['coins'])} unused Binance perps", "",
             f"Design as live ({r['design']}); registered in apex/bayes_fresh2.py before any data. {r['first_day']} .. {r['last_day']}.", "",
             f"Coins: {' '.join(r['coins'])}", "",
             "| Sharpe | control p95 | annual | max DD | verdict |", "|---|---|---|---|---|",
             f"| {r['sharpe']} | {r['control_p95']} | {r['annual_pct']} % | {r['max_dd_pct']} % | **{r['verdict']}** |", "",
             "| year | return | Sharpe | coins live |", "|---|---|---|---|"]
    lines += [f"| {y} | {v} % | {r['by_year_sharpe'][y]} | {r['coins_live_by_year'][y]} |" for y, v in r["by_year_pct"].items()]
    lines += ["", f"Coins with positive total: {r['coins_positive']} of {len(r['coins'])}.", "",
              "| coin | listed | last | Sharpe while listed | total |", "|---|---|---|---|---|"]
    lines += [f"| {c} | {v['first']} | {v['last']} | {v['sharpe_live']} | {v['total_pct']} % |" for c, v in r["per_coin"].items()]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    if "--list" in sys.argv:
        o = list_archive()
        print(o["candidates"], o["long_enough"], o["chosen"])
    elif "--fetch" in sys.argv:
        for row in fetch():
            print(row)
    else:
        r = run()
        Path("reports").mkdir(exist_ok=True)
        Path("reports/bayes_fresh2_238.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
        Path("reports/bayes_fresh2_238.md").write_text(report_md(r), encoding="utf-8")
        print({k: v for k, v in r.items() if k not in ("per_coin",)})
