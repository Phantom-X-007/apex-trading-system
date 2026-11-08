"""Trial cluster 246, `bn_listing_long`: long what Binance has just announced it will list, from the first full hour after the notice, BTC-hedged, for 24 hours.

Proposed as "238" in reports/next_clusters_238.md item 1 and renumbered 246. Registered here, 2026-11-09, before any announcement or price
was read. Two arms, two trials. Nothing below is changed after a result; if an arm fails, the opposite side, other holds and other
filters are not tried.

Different from clusters 48 (`new_listing_short`, `young_short`), 108 (`spot_debut`) and 197 (`upbit_listing`): those all SHORT after a
listing's first day, fading the jump. This buys at the announcement, before the spot market opens, and is out a day later.

Events. Binance's CMS catalog 48 ("New Cryptocurrency Listing"), every article released 2022-01-01 on, fetched by
`python -m apex.data.notices listings` with the exact `releaseDate` (UTC ms). Tickers are read from the title, except a
"Binance Futures Will Launch Multiple USD(S)-M... Perpetual Contracts" title not naming TradFi, whose article body is read for its
XYZUSDT tickers (amended before any return was read, on seeing that such titles name no ticker). TradFi, bStocks and stock
notices are not crypto listings and are not taken.
  arm `spot`: a title announcing a Binance spot listing: "Binance Will List ...", or the first word of a spot listing through
      Launchpool, Megadrop or HODLer Airdrops ("Introducing ... on Binance Launchpool", "... Megadrop", "... HODLer Airdrops").
      Not a spot listing: titles naming Futures, Alpha, Margin, Pre-Market, Convert, Earn, Options, Copy Trading, Loans, delist.
      (Parser fixed before any return was read: HODLer titles say "Earn X With ... Simple Earn", so for Launchpool, Megadrop and
      HODLer titles only Futures, Alpha, Pre-Market and delist exclude; "Binance Announced ... and Will List" counts as "Will List".)
      Ticker = each "(XYZ)" in the title. Eligible if the coin's Binance USD-M USDT perp (any 1000/1M prefix) has at least 30 daily
      bars by the day before, and the coin had no Binance spot USDT bar before the announcement day.
  arm `perp`: "Binance Futures Will Launch USD(S)-M ... Perpetual Contract(s)". Ticker = each "XYZUSDT" in the title (USDC,
      delivery and Pre-Market contracts are not taken). Eligible if the coin had at least 30 daily Binance spot USDT bars by the day
      before and no Binance USDT perp bar before the announcement day, i.e. its first USD-M perp. The new perp does not trade before
      the notice, and no off-Binance perp history exists here for 2022-24, so this arm's long leg is the coin's Binance spot USDT
      pair (no funding on it). The hedge is still the BTC perp.
  Both arms: 30-day median daily quote volume of the traded instrument at least $2M to the day before (the 204 floor). One event
  per coin per arm, its first eligible announcement. A coin in several tickers of one title is one event.

Trade. Entry at the open of the first full hour after `releaseDate` (floor to the hour, plus one hour). Exit at the open 24 hours
later. Hedge: short BTCUSDT perp at beta = OLS slope of the coin's daily log returns on BTC's over the 60 days ending the UTC day
before the announcement (past only, at least 30 days, clipped to [0, 3], 1.0 if missing). One unit of notional per event.
Costs: 9 bp round trip on the coin leg and 9 bp x beta on the BTC leg. Funding: the long pays the coin's funding at each settlement
in (entry, exit], the BTC short receives BTC's x beta; rates from `bayes_v2.funding`, else data/universe's daily funding sum
pro-rated by the hours held in each day. Spot legs pay none.

Book. Per-event daily book: each event's hedged mark-to-market path is cut at UTC day boundaries and summed across events by
day; costs land on the entry and exit hours' days, funding on the settlement's day. Calendar days of the period with no event are
zeros. Sharpe = mean / std x sqrt(365).

Split. Build = announcements 2022-01-01 to 2024-12-31 (a sanity read only; the hold is the only fixed parameter). Held =
2025-01-01 to the last announcement whose exit (and late exit) is inside the price data.

Controls, 200 draws each, seeds 2461 and 2462.
  (i) random coins, same hours: each event's long goes to a random other instrument of the same kind (perp for `spot`, spot pair
      for `perp`) that passes the same age and $2M floor at that hour and had no catalog-48 announcement within 3 days; same
      entry and exit hours, same hedge rule, same costs.
  (ii) same coins, random hours: the event's own instrument, entry drawn uniformly from the hours in [release - 30 days,
      release - 25 hours], beta recomputed for that day; same hold and costs.
Pass, per arm: held Sharpe >= 0.75, above the 95th percentile of control (i) and of control (ii), at least 30 held events, and
held Sharpe > 0 with entry and exit one hour late. Double cost is reported, not gated.

python -m apex.data.notices listings     fetch and parse the catalog (network)
python -m apex.listing_long fetch        hourly bars for events and control pools, Binance public archive (network)
python -m apex.listing_long run          the test, writes reports/listing_long_246.json and .md
"""
from __future__ import annotations

import argparse
import io
import json
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from .data.cross import _get
from .data.notices import ROOT as NOTICES, to_perp

CLUSTER, NAME = 246, "bn_listing_long"
ARMS = ("spot", "perp")
HOLD_H, LATE_H = 24, 1
COST_RT = 9e-4                                   # a round trip, each leg
BETA_DAYS, BETA_MIN, BETA_CLIP = 60, 30, (0.0, 3.0)
MIN_AGE, FLOOR, FLOOR_DAYS = 30, 2e6, 30
BUILD = (pd.Timestamp("2022-01-01"), pd.Timestamp("2024-12-31 23:59:59"))
HELD_START = pd.Timestamp("2025-01-01")
DRAWS, SEEDS = 200, (2461, 2462)
QUIET_DAYS = 3
RAND_BEFORE_D, RAND_GAP_H = 30, 25
PASS_SHARPE, MIN_HELD = 0.75, 30
BTC = "BTCUSDT"
H1 = Path("data/listing_long/h1")
URLS = {"perp": "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1h/{s}-1h-{m}.zip",
        "spot": "https://data.binance.vision/data/spot/monthly/klines/{s}/1h/{s}-1h-{m}.zip"}
LAST_MONTH = "2026-10"
REPORT = Path("reports/listing_long_246")


# ---------- daily panels: eligibility, beta, fallback funding ----------

def _panel(folder: str, cols: Iterable[str]) -> Dict[str, pd.DataFrame]:
    parts: Dict[str, Dict[str, pd.Series]] = {c: {} for c in cols}
    for p in Path(folder).glob("*.parquet"):
        d = pd.read_parquet(p)
        for c in cols:
            if c in d:
                parts[c][p.stem] = d[c]
    out = {c: pd.concat(v, axis=1).sort_index() for c, v in parts.items()}
    for k in out:
        out[k].index = pd.DatetimeIndex(out[k].index).normalize()
    return out


def load_daily() -> Dict[str, Dict[str, pd.DataFrame]]:
    """`perp`: data/universe (Binance USD-M close, qvol, daily funding sum). `spot`: data/binance_spot (close, qvol)."""
    return {"perp": _panel("data/universe", ("close", "qvol", "funding")), "spot": _panel("data/binance_spot", ("close", "qvol"))}


def first_bars(close: pd.DataFrame) -> Dict[str, pd.Timestamp]:
    return {c: s.first_valid_index() for c, s in close.items()}


def age_ok(close: pd.DataFrame, sym: str, day: pd.Timestamp, n: int = MIN_AGE) -> bool:
    """At least n daily bars strictly before `day`."""
    if sym not in close:
        return False
    s = close[sym]
    return int(s[s.index < day].notna().sum()) >= n


def floor_ok(qvol: pd.DataFrame, sym: str, day: pd.Timestamp, floor: float = FLOOR) -> bool:
    """30-day median daily quote volume, to the day before, at least `floor`, from at least 20 days."""
    if sym not in qvol:
        return False
    q = qvol[sym]
    q = q[(q.index < day) & (q.index >= day - pd.Timedelta(days=FLOOR_DAYS))].dropna()
    return len(q) >= 20 and float(q.median()) >= floor


def beta_at(coin_close: pd.Series, btc_close: pd.Series, day: pd.Timestamp) -> float:
    """OLS slope of daily log returns over the BETA_DAYS days ending the day before `day`. Nothing on or after `day` is read."""
    lo = day - pd.Timedelta(days=BETA_DAYS + 1)
    c = coin_close[(coin_close.index < day) & (coin_close.index >= lo)]
    b = btc_close[(btc_close.index < day) & (btc_close.index >= lo)]
    r = pd.concat([np.log(c).diff(), np.log(b).diff()], axis=1).dropna()
    r = r[r.index >= day - pd.Timedelta(days=BETA_DAYS)]
    if len(r) < BETA_MIN or not r.iloc[:, 1].var() > 0:
        return 1.0
    v = float(np.cov(r.iloc[:, 0], r.iloc[:, 1])[0, 1] / r.iloc[:, 1].var())
    return float(np.clip(v, *BETA_CLIP))


def entry_hour(released: pd.Timestamp) -> pd.Timestamp:
    """The open of the first full hour after the notice. An hour starting at or before the release is not full."""
    return released.floor("h") + pd.Timedelta(hours=1)


# ---------- events ----------

def eligible_events(listings: pd.DataFrame, daily) -> pd.DataFrame:
    """Arm rules from the docstring. Each test reads daily bars strictly before the announcement day."""
    perp, spot = daily["perp"], daily["spot"]
    pfirst, sfirst = first_bars(perp["close"]), first_bars(spot["close"])
    rows, seen = [], set()
    for r in listings.sort_values("released").itertuples():
        day = r.released.normalize()
        psym, ssym = to_perp(r.coin, perp["close"].columns), to_perp(r.coin, spot["close"].columns)
        if r.arm == "spot":
            if psym is None or not age_ok(perp["close"], psym, day):
                continue
            if ssym is not None and sfirst.get(ssym) is not None and sfirst[ssym] < day:
                continue                                   # already on Binance spot
            sym, kind = psym, "perp"
        else:
            if ssym is None or not age_ok(spot["close"], ssym, day):
                continue
            if psym is not None and pfirst.get(psym) is not None and pfirst[psym] < day:
                continue                                   # already had a USD-M perp
            sym, kind = ssym, "spot"
        if (r.arm, sym) in seen or not floor_ok(daily[kind]["qvol"], sym, day):
            continue
        seen.add((r.arm, sym))
        rows.append({"arm": r.arm, "coin": r.coin, "sym": sym, "kind": kind, "released": r.released, "day": day,
                     "entry": entry_hour(r.released), "title": r.title})
    return pd.DataFrame(rows, columns=["arm", "coin", "sym", "kind", "released", "day", "entry", "title"])


# ---------- controls, drawn from daily data only so that fetch and run draw the same ----------

def pool(kind: str, day: pd.Timestamp, daily, exclude: set) -> List[str]:
    close, qvol = daily[kind]["close"], daily[kind]["qvol"]
    age = close[close.index < day].notna().sum()
    q = qvol[(qvol.index < day) & (qvol.index >= day - pd.Timedelta(days=FLOOR_DAYS))]
    med = q.median().where(q.notna().sum() >= 20)
    ok = (age >= MIN_AGE) & (med >= FLOOR)
    return sorted(s for s in ok.index[ok.fillna(False)] if s not in exclude and s != BTC)


def quiet_exclusions(listings: pd.DataFrame, entry: pd.Timestamp, cols) -> set:
    near = listings[(listings["released"] - entry).abs() <= pd.Timedelta(days=QUIET_DAYS)]
    return {s for s in (to_perp(c, cols) for c in near["coin"]) if s}


def draw_random_coins(ev: pd.DataFrame, listings: pd.DataFrame, daily, draws: int = DRAWS, seed: int = SEEDS[0]) -> List[List[Tuple[int, str]]]:
    """Control (i): per draw, per event, a random other instrument of the same kind at the same hour."""
    rng = np.random.default_rng(seed)
    pools = [pool(e.kind, e.day, daily, quiet_exclusions(listings, e.entry, daily[e.kind]["close"].columns) | {e.sym}) for e in ev.itertuples()]
    return [[(i, p[int(rng.integers(len(p)))]) for i, p in enumerate(pools) if p] for _ in range(draws)]


def draw_random_hours(ev: pd.DataFrame, draws: int = DRAWS, seed: int = SEEDS[1]) -> List[List[Tuple[int, pd.Timestamp]]]:
    """Control (ii): the event's own instrument, entry uniform over the hours in [release - 30 d, release - 25 h]."""
    rng = np.random.default_rng(seed)
    spans = []
    for e in ev.itertuples():
        lo = (e.released - pd.Timedelta(days=RAND_BEFORE_D)).ceil("h")
        hi = (e.released - pd.Timedelta(hours=RAND_GAP_H)).floor("h")
        spans.append((lo, int((hi - lo) / pd.Timedelta(hours=1)) + 1))
    return [[(i, lo + pd.Timedelta(hours=int(rng.integers(n)))) for i, (lo, n) in enumerate(spans)] for _ in range(draws)]


# ---------- hourly bars, Binance public archive ----------

def parse_zip(raw: bytes) -> pd.DataFrame:
    """Older files have no header; 2025-on spot files are stamped in microseconds."""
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


def _month_path(kind: str, sym: str, m: str) -> Path:
    return H1 / kind / sym / f"{m}.parquet"


def fetch_month(kind: str, sym: str, m: str, get: Callable = _get) -> str:
    """Cached by month; a 404 (before listing, after delisting) is stored as an empty month so a rerun does not ask again."""
    p = _month_path(kind, sym, m)
    if p.exists():
        return "kept"
    try:
        d = parse_zip(get(URLS[kind].format(s=sym, m=m)))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        d = pd.DataFrame({"open": pd.Series(dtype=float), "close": pd.Series(dtype=float)})
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    d.to_parquet(tmp)
    tmp.replace(p)
    return "done" if len(d) else "none"


def months_for(start: pd.Timestamp, end: pd.Timestamp) -> List[str]:
    return [str(m) for m in pd.period_range(start.to_period("M"), end.to_period("M"), freq="M") if str(m) <= LAST_MONTH]


class Bars:
    """Hourly opens from the month cache, loaded on first use."""

    def __init__(self, root: Path = H1) -> None:
        self.root, self._c = root, {}

    def opens(self, kind: str, sym: str) -> pd.Series:
        k = (kind, sym)
        if k not in self._c:
            folder = self.root / kind / sym
            parts = [pd.read_parquet(f)["open"] for f in sorted(folder.glob("*.parquet"))] if folder.exists() else []
            parts = [x for x in parts if len(x)]
            s = pd.concat(parts).sort_index() if parts else pd.Series(dtype=float)
            self._c[k] = s[~s.index.duplicated(keep="last")]
        return self._c[k]


# ---------- one event's P&L ----------

def _add(out: Dict[pd.Timestamp, float], t: pd.Timestamp, v: float) -> None:
    d = t.floor("D")
    out[d] = out.get(d, 0.0) + v


def event_daily(coin: pd.Series, btc: pd.Series, entry: pd.Timestamp, beta: float, hold: int = HOLD_H, cost_rt: float = COST_RT,
                coin_rates: Optional[pd.Series] = None, coin_daily_rate: Optional[pd.Series] = None,
                btc_rates: Optional[pd.Series] = None) -> Optional[pd.Series]:
    """A hedged long of one unit from the open at `entry` to the open `hold` hours later, cut by UTC day; None if either end lacks a bar.
    Funding: the long pays `coin_rates` settled in (entry, exit], or else the day's `coin_daily_rate` pro-rated by hours held; the BTC
    short receives `btc_rates` x beta. Bars after the exit are never read."""
    hours = pd.date_range(entry, entry + pd.Timedelta(hours=hold), freq="h")
    c, b = coin.reindex(hours), btc.reindex(hours)
    if not all(np.isfinite(x) for x in (c.iloc[0], c.iloc[-1], b.iloc[0], b.iloc[-1])):
        return None
    c, b = c.ffill(), b.ffill()
    mark = (c / c.iloc[0] - 1.0) - beta * (b / b.iloc[0] - 1.0)
    out: Dict[pd.Timestamp, float] = {}
    for t, v in mark.diff().iloc[1:].items():
        _add(out, t - pd.Timedelta(hours=1), float(v))          # earned during the hour that ends at t
    exit_ = hours[-1]
    half = cost_rt / 2.0 * (1.0 + abs(beta))
    _add(out, entry, -half)
    _add(out, exit_, -half)
    if coin_rates is not None and len(coin_rates):
        for t, v in coin_rates[(coin_rates.index > entry) & (coin_rates.index <= exit_)].items():
            _add(out, t, -float(v))
    elif coin_daily_rate is not None and len(coin_daily_rate):
        held = pd.Series(1.0, index=hours[:-1]).groupby(hours[:-1].floor("D")).sum() / 24.0
        for d, frac in held.items():
            v = coin_daily_rate.get(d, np.nan)
            if np.isfinite(v):
                _add(out, d, -float(v) * frac)
    if btc_rates is not None and len(btc_rates) and beta:
        for t, v in btc_rates[(btc_rates.index > entry) & (btc_rates.index <= exit_)].items():
            _add(out, t, beta * float(v))
    return pd.Series(out).sort_index()


def book(parts: List[pd.Series], start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    days = pd.date_range(start.normalize(), end.normalize(), freq="D")
    if not parts:
        return pd.Series(0.0, index=days)
    return pd.concat(parts).groupby(level=0).sum().reindex(days, fill_value=0.0)


def sharpe(s: pd.Series) -> float:
    sd = float(s.std())
    return float(s.mean() / sd * np.sqrt(365)) if sd > 0 else float("nan")


def passes(held: float, late: float, ctrl_i_p95: float, ctrl_ii_p95: float, n_held: int) -> bool:
    vals = (held, late, ctrl_i_p95, ctrl_ii_p95)
    if not all(np.isfinite(v) for v in vals):
        return False
    return held >= PASS_SHARPE and held > ctrl_i_p95 and held > ctrl_ii_p95 and n_held >= MIN_HELD and late > 0


# ---------- wiring ----------

class Engine:
    """Everything one event needs: bars, betas, funding. Betas and funding are cached by (instrument, day)."""

    def __init__(self, daily, bars: Bars) -> None:
        from .bayes_v2 import funding
        self.daily, self.bars, self._funding, self._beta, self._rates = daily, bars, funding, {}, {}
        self.btc_close = daily["perp"]["close"][BTC]
        self.btc_rates = funding("BTC")

    def beta(self, kind: str, sym: str, day: pd.Timestamp) -> float:
        k = (kind, sym, day)
        if k not in self._beta:
            self._beta[k] = beta_at(self.daily[kind]["close"][sym], self.btc_close, day)
        return self._beta[k]

    def rates(self, kind: str, sym: str) -> Tuple[Optional[pd.Series], Optional[pd.Series]]:
        if kind == "spot":
            return None, None
        if sym not in self._rates:
            bare = sym[:-4]
            for p in ("1000000", "1000", "1M"):
                if bare.startswith(p):
                    bare = bare[len(p):]
                    break
            r = self._funding(bare) if (Path("data/funding_early") / f"{bare}.parquet").exists() or list(Path("data/funding").glob(f"binance_{sym}*.parquet")) else pd.Series(dtype=float)
            self._rates[sym] = (r if len(r) else None, self.daily["perp"]["funding"][sym] if sym in self.daily["perp"]["funding"] else None)
        return self._rates[sym]

    def one(self, kind: str, sym: str, entry: pd.Timestamp, shift: int = 0, cost_mult: float = 1.0) -> Optional[pd.Series]:
        beta = self.beta(kind, sym, entry.normalize())
        fr, fd = self.rates(kind, sym)
        return event_daily(self.bars.opens(kind, sym), self.bars.opens("perp", BTC), entry + pd.Timedelta(hours=shift), beta,
                           cost_rt=COST_RT * cost_mult, coin_rates=fr, coin_daily_rate=fd, btc_rates=self.btc_rates)


def needed_months(ev: pd.DataFrame, coins, hours) -> set:
    need = set()
    for e in ev.itertuples():
        for m in months_for(e.entry - pd.Timedelta(days=RAND_BEFORE_D + 1), e.entry + pd.Timedelta(hours=HOLD_H + LATE_H + 1)):
            need.add((e.kind, e.sym, m))
            need.add(("perp", BTC, m))
    for draw in coins:
        for i, sym in draw:
            e = ev.iloc[i]
            for m in months_for(e.entry, e.entry + pd.Timedelta(hours=HOLD_H + 1)):
                need.add((e.kind, sym, m))
    return need


def setup():
    daily = load_daily()
    listings = pd.read_parquet(NOTICES / "listings.parquet")
    ev = eligible_events(listings, daily)
    last_day = daily["perp"]["close"].index.max()
    ev = ev[ev["day"] <= last_day].reset_index(drop=True)                  # eligibility needs the day before inside the daily panel
    draws = {}
    for arm in ARMS:
        a = ev[ev["arm"] == arm].reset_index(drop=True)
        draws[arm] = (a, draw_random_coins(a, listings, daily), draw_random_hours(a))
    return daily, listings, ev, draws


def fetch(threads: int = 8) -> None:
    daily, listings, ev, draws = setup()
    need = set()
    for arm, (a, coins, hours) in draws.items():
        need |= needed_months(a, coins, hours)
    need = sorted(need)
    print(f"{len(ev)} events; {len(need)} instrument-months to have", flush=True)
    tally: Dict[str, int] = {}
    with ThreadPoolExecutor(threads) as ex:
        for i, x in enumerate(ex.map(lambda k: fetch_month(*k), need)):
            tally[x] = tally.get(x, 0) + 1
            if i % 500 == 0:
                print(i, "of", len(need), tally, flush=True)
    print("finished", tally, flush=True)


def _series(eng: Engine, items, start, end):
    parts = [p for p in items if p is not None]
    return book(parts, start, end), len(parts)


def run_arm(eng: Engine, a: pd.DataFrame, coins, hours, end: pd.Timestamp) -> dict:
    held_end = end
    a = a.assign(exit_late=a["entry"] + pd.Timedelta(hours=HOLD_H + LATE_H))
    keep = a["exit_late"] <= held_end
    out = {"events_total": int(len(a)), "events_after_data_end": int((~keep).sum())}
    periods = {"build": (BUILD[0], BUILD[1]), "held": (HELD_START, held_end)}
    for name, (lo, hi) in periods.items():
        idx = [i for i in range(len(a)) if keep[i] and lo <= a["released"][i] <= hi]
        res: dict = {"events": len(idx)}
        hi = hi + pd.Timedelta(days=2) if name == "build" else hi       # build exits that spill into 2025 are kept in its book
        base = {i: eng.one(a["kind"][i], a["sym"][i], a["entry"][i]) for i in idx}
        s, n = _series(eng, base.values(), lo, hi)
        res.update(sharpe=sharpe(s), traded=n, mean_day=float(s.mean()))
        ev_ret = np.array([float(v.sum()) for v in base.values() if v is not None])
        if len(ev_ret):
            res.update(mean_event_bp=float(ev_ret.mean() * 1e4), median_event_bp=float(np.median(ev_ret) * 1e4),
                       t_event=float(ev_ret.mean() / (ev_ret.std(ddof=1) / np.sqrt(len(ev_ret)))) if len(ev_ret) > 2 else float("nan"),
                       hit=float((ev_ret > 0).mean()))
            yrs = {}
            for i, v in base.items():
                if v is not None:
                    yrs.setdefault(str(a["released"][i].year), []).append(float(v.sum()))
            res["by_year_mean_bp"] = {y: [len(x), round(float(np.mean(x)) * 1e4, 1)] for y, x in sorted(yrs.items())}
        late, _ = _series(eng, (eng.one(a["kind"][i], a["sym"][i], a["entry"][i], shift=LATE_H) for i in idx), lo, hi)
        dbl, _ = _series(eng, (eng.one(a["kind"][i], a["sym"][i], a["entry"][i], cost_mult=2.0) for i in idx), lo, hi)
        res.update(late_sharpe=sharpe(late), double_cost_sharpe=sharpe(dbl))
        ids = set(idx)
        c1 = [sharpe(_series(eng, (eng.one(a["kind"][i], sym, a["entry"][i]) for i, sym in d if i in ids), lo, hi)[0]) for d in coins]
        c2 = [sharpe(_series(eng, (eng.one(a["kind"][i], a["sym"][i], t) for i, t in d if i in ids), lo, hi)[0]) for d in hours]
        for key, c in (("control_random_coins", c1), ("control_random_hours", c2)):
            c = np.array([x for x in c if np.isfinite(x)])
            res[key] = {"draws": int(len(c)), "mean": float(c.mean()) if len(c) else float("nan"),
                        "p95": float(np.percentile(c, 95)) if len(c) else float("nan")}
        out[name] = res
    h = out["held"]
    out["pass"] = passes(h["sharpe"], h["late_sharpe"], h["control_random_coins"]["p95"], h["control_random_hours"]["p95"], h["traded"])
    return out


def run() -> dict:
    daily, listings, ev, draws = setup()
    bars = Bars()
    eng = Engine(daily, bars)
    end = bars.opens("perp", BTC).index.max()
    result = {"cluster": CLUSTER, "name": NAME, "trials": 2, "data_end": str(end), "arms": {}}
    for arm, (a, coins, hours) in draws.items():
        print(f"{arm}: {len(a)} events", flush=True)
        result["arms"][arm] = run_arm(eng, a, coins, hours, end)
        result["arms"][arm]["events"] = [{"coin": r.coin, "sym": r.sym, "released": str(r.released), "entry": str(r.entry)} for r in a.itertuples()]
    result["pass"] = any(v["pass"] for v in result["arms"].values())
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.with_suffix(".json").write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    REPORT.with_suffix(".md").write_text(markdown(result), encoding="utf-8")
    return result


def _f(x, d=2) -> str:
    return "n/a" if x is None or (isinstance(x, float) and not np.isfinite(x)) else f"{x:.{d}f}"


def markdown(r: dict) -> str:
    lines = [f"# Cluster {CLUSTER} `{NAME}`: long Binance's listing announcements, BTC-hedged, 24 h",
             "", f"Rules registered in `apex/listing_long.py` before any return was read. Two arms, two trials. Prices to {r['data_end']}.",
             "", "| Arm | Period | Events traded | Sharpe | 1 h late | Double cost | Ctrl (i) random coins mean / p95 | Ctrl (ii) random hours mean / p95 | Mean event bp | t | Hit |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for arm, v in r["arms"].items():
        for p in ("build", "held"):
            x = v[p]
            c1, c2 = x["control_random_coins"], x["control_random_hours"]
            lines.append(f"| {arm} | {p} | {x['traded']} | {_f(x['sharpe'])} | {_f(x['late_sharpe'])} | {_f(x['double_cost_sharpe'])} | "
                         f"{_f(c1['mean'])} / {_f(c1['p95'])} | {_f(c2['mean'])} / {_f(c2['p95'])} | {_f(x.get('mean_event_bp'), 1)} | "
                         f"{_f(x.get('t_event'))} | {_f(x.get('hit'))} |")
    lines += ["", "By year (events, mean net bp per event):", ""]
    for arm, v in r["arms"].items():
        yrs = {**v["build"].get("by_year_mean_bp", {}), **v["held"].get("by_year_mean_bp", {})}
        lines.append(f"- {arm}: " + ", ".join(f"{y} {n} at {m:+.1f}" for y, (n, m) in sorted(yrs.items())))
    lines += ["", "Verdict, per arm (held Sharpe >= 0.75, above both controls' p95, >= 30 held events, 1 h late > 0):", ""]
    for arm, v in r["arms"].items():
        h = v["held"]
        why = [s for s, bad in (("held Sharpe under 0.75", not h["sharpe"] >= PASS_SHARPE),
                                ("not above control (i) p95", not h["sharpe"] > h["control_random_coins"]["p95"]),
                                ("not above control (ii) p95", not h["sharpe"] > h["control_random_hours"]["p95"]),
                                (f"only {h['traded']} held events", h["traded"] < MIN_HELD),
                                ("not positive 1 h late", not h["late_sharpe"] > 0)) if bad]
        lines.append(f"- **{arm}: {'passes' if v['pass'] else 'fails'}**" + (f" ({'; '.join(why)})" if why else ""))
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["fetch", "run", "count"])
    w = ap.parse_args().what
    if w == "fetch":
        fetch()
    elif w == "count":
        _, _, ev, _ = setup()
        print(ev.groupby(["arm", ev["released"].dt.year]).size())
    else:
        r = run()
        for arm, v in r["arms"].items():
            print(arm, {k: v[k] for k in ("build", "held", "pass")})
