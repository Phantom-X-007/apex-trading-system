"""Estate shadow: rules brought over from the owner's other projects, run forward on the venue where they would trade, with no capital.

docs/ESTATE_LEDGER.md lists every project and why each rule is here. A rule joins when it has been rebuilt in APEX and tested, and has shown
something worth a forward record without yet passing. Each run re-simulates from the stored bars with the same code as the backtest, so a
missed hour loses nothing. A rule's record only counts trades entered from its START and already closed. Each rule's daily net is then appended
to state/fund/estate/<rule>_daily.parquet once that day is final (its bars complete on every live coin, its funding in, no trade entered on it
still open), and a stored day is never rewritten: the verdict is scored from those rows, so a revised bar cannot change a past day.
A trade rule that has held a position since its start therefore stores nothing (2026-11-17: superatr_breadth, six open trades, no stored day
after eight). For those rules each run also writes a provisional mark to state/fund/estate_marks/<rule>.json (`provisional`): the same daily
net with the open trades closed at the last bar. It is never appended to a record and no verdict reads it; its one use is the allocator's
drawdown cut for a sleeve with no stored day (apex/live/dynamic.py).

Rules, each registered with its verdict before its first forward bar:
  superatr_stop_1h  cluster 214. The owner's SuperATR 7-Step on 1-hour bars with a 2 ATR stop and no stacking, on Hyperliquid's PAXG perp.
                    Beat every random control on development, missed the 0.75 bar at 0.67, holdout never read.
                    Verdict at 26 weeks: CANDIDATE if the daily Sharpe net of 10 bp is >= 0.75 and above the 95th percentile of 200 random-entry
                    controls run on the same forward bars, otherwise FAILED.
  superatr_breadth  cluster 219. The same rule on 10 coins at once (ADA AVAX BNB BTC DOGE ETH LINK SOL SUI XRP), equal weight, each position 1/10
                    of capital, 9 bp, on Hyperliquid's own 1-hour candles. Passed development (0.92 against a control 95th percentile of 0.31) and its
                    one holdout look (1.06, +12.0 % in six months); correlation -0.07 with a trend book on the same coins. DSR at 216 trials 0.007.
                    Verdict at 26 weeks: CANDIDATE if the basket's daily Sharpe net of 9 bp is >= 0.75 and above the 95th percentile of 200 random-entry
                    baskets on the same forward bars, otherwise FAILED.
  lab_*             cluster 225, the strategy lab. Five of the owner's rules rebuilt with slower clocks, real exits and filters, chosen on 31 coins in
                    2024-25 and passing on 14 coins in 2020-23 that none had seen: bayesian_trend 1.45 (control 0.68), scalp_slayer 1.30 (0.95),
                    super_volume 1.12 (1.03), scalper_dd 0.88 (0.58), robot_momentum 0.81 (0.78). Run on 20 Hyperliquid perps from their own 1-hour
                    candles, each its own record, and lab_blend at equal weight (its weights were set after the test, so it is forward only).
                    Verdict per rule at 26 weeks: CANDIDATE if Sharpe net of 9 bp >= 0.75 and above the 95th percentile of 100 random-entry baskets
                    through the same exit and filter, otherwise FAILED.
  bayes_band        cluster 231. The owner's Bayesian Trend rebuilt as a trend book (apex/bayes_v2.py, band_vt): on 4-hour bars it holds the
                    posterior's view (long above 0.6 until under 0.5, short below 0.4 until over 0.5), each coin sized to 40 % annual volatility
                    (capped 2x, re-sized on a 25 % drift), equal blend of posterior lengths 30, 60 and 120, on the 20 lab coins. Net of 9 bp a round
                    trip and perp funding it made Sharpe 1.07 on 2020-23 against a random-timing 95th percentile of 0.91, every year up (2022 +11.6 %),
                    1.02 in 2026 and 0.47 on 2024-25; unchanged on 20 fresh perps 2020-23, 1.20 against a control of 0.30 (cluster 232). Positive in every
                    period tested; 2026 was seen when the mode was picked; DSR at the firm's 231 trials 0.01.
                    Verdict at 26 weeks: CANDIDATE if the daily Sharpe net of costs and Hyperliquid funding is >= 0.75 and above the 95th percentile of
                    100 baskets with each coin's positions shifted round in time by 30+ days, otherwise FAILED.
  chassis_*         cluster 235. Two of 21 entry rules put on bayes_band's chassis (hold the last signal's side, size to 40 % vol, trend filter),
                    robot_breakout and refined_gold, passed 2020-23 and 2026 (reports/chassis_lab_235.json). Margin over the random-timing
                    control's 95th percentile: 2020-23 robot_breakout +0.39 (0.99 against 0.60), refined_gold +0.12 (0.88 against 0.76); 2026
                    only +0.05 (1.10 against 1.05) and +0.03 (0.79 against 0.77).
                    Records only, in no stack. Same verdict rule as bayes_band, its own 100 shifted controls.
  ma50_trend        cluster 264, forward only (apex/fund/ma_trend.py). Long or cash on each of the 20 lab coins, 1/20 a coin, while its UTC daily
                    close is above its 50-day simple average; 9 bp a switch, Hyperliquid funding while long. N=50 was picked after seeing six
                    lengths and two modes on Hyperliquid's crypto perps 2020-26, and it repeats cluster 59's failed idea: no development or holdout
                    claim. Verdict at 26 weeks from 2026-11-19: CANDIDATE if Sharpe net of costs and funding >= 0.75, above always holding the same
                    coins (control A) and above the 95th percentile of 100 timings shifted round by 30+ days (control B), otherwise FAILED.
CANDIDATE changes nothing by itself: funding a part is the owner's call, recorded in apex/registry.py.

Funding on the trade rules (HL_EDGE 95, FOUNDRY audit 2026-11-18). Until then superatr_stop_1h, superatr_breadth and the five lab rules were
charged costs only, while bayes_band and ma50_trend paid Hyperliquid funding. From the next scored day each trade also carries the settled
hourly funding on what it held (tv_gold.bar_funding / strat_lab.simulate's fund column, from _hl_funding's feeds, PAXG's included), booked with
the trade on its entry day as its cost is, and its controls pay the same. A trade whose held span runs past its coin's last settled funding,
or whose coin has none, holds its entry day back (funding_cut) instead of scoring it with zero funding. Days stored before stay as they were.

python -m apex.fund.estate_shadow
"""
from __future__ import annotations

import json
import math
import os
import secrets
import time
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from .. import tv_gold as g
from ..fsutil import read_parquet_or_aside, read_parquet_safe, replace_retry, write_parquet

STATE = Path("state/fund/estate_shadow")
BARS = Path("data/live_paxg/PAXG_5m.parquet")
COIN = "PAXG"
FIVE = pd.Timedelta(minutes=5)
RUN_EVERY_H = 1.0
COST_BP = 10.0                     # Hyperliquid's PAXG perp: 4.5 bp taker a side and about 1 bp of spread
CONTROLS = 200

BREADTH = ("ADA", "AVAX", "BNB", "BTC", "DOGE", "ETH", "LINK", "SOL", "SUI", "XRP")
HOURS_DIR = Path("data/live_estate")
HOUR = pd.Timedelta(hours=1)


def refresh_hours(coin: str, now: pd.Timestamp, post: Callable, root: Path = HOURS_DIR) -> pd.DataFrame:
    """Closed 1-hour bars for one perp, topped up. The venue serves 5,000 candles, about 208 days, which covers the rule's warm-up."""
    path = root / f"{coin}_1h.parquet"
    old = read_parquet_or_aside(path)                         # a torn file is moved aside and fetched again (lane F, F-3)
    since = old.index[-1] if old is not None and len(old) else now - pd.Timedelta(days=200)
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}})
    new = pd.DataFrame({k: [float(r[s]) for r in rows] for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))},
                       index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    if old is not None and "volume" not in old:
        old = old.assign(volume=np.nan)                       # files from before the lab books stored no volume
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if len(new) or old is not None else new
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + HOUR <= now]
    write_parquet(df, path)                                   # whole or not at all: other processes read it every minute (F-3)
    return df


DAILY = Path("state/fund/estate")      # each rule's daily net, appended once a day is final and never rewritten
STALE_H = 6.0                          # a coin whose data ends this long before the newest coin's (delisted, as TON was) no longer holds the record back


def final_from(now: pd.Timestamp, ends, opens=()) -> pd.Timestamp:
    """The first day whose net can still change: days before it are final. ends: where each coin's data stops (the last bar's close for trade
    books, the last bar's open for continuous ones, which need the next day's first open; or a funding feed's last settlement). A coin more than
    STALE_H behind the newest is cash from its last bar on and does not hold the others back. opens: entry times of trades still open, since a
    trade is booked on its entry day."""
    ends = [pd.Timestamp(e) for e in ends if e is not None and not pd.isna(e)]
    cut = now.floor("D")
    if ends:
        newest = max(ends)
        for e in ends:
            if newest - e <= pd.Timedelta(hours=STALE_H):
                cut = min(cut, e.floor("D"))
    for o in opens:
        if o is not None and not pd.isna(o):
            cut = min(cut, pd.Timestamp(o).floor("D"))
    return cut


def funding_cut(trades: Dict[str, pd.DataFrame], fund: Dict[str, pd.Series], start: pd.Timestamp) -> list:
    """HL_EDGE 95 (FOUNDRY audit 2026-11-18): a closed trade is booked on its entry day with the funding it paid while held, so that day is final
    only once its coin's settled funding reaches the trade's exit. Returns the entry times of closed trades from `start` whose held span runs past
    their coin's last settlement, or whose coin has no funding at all; final_from holds those days back (as `opens`) rather than scoring them with
    zero funding."""
    out = []
    for c, t in trades.items():
        if t is None or not len(t) or "exit" not in t:
            continue
        t = t[t["time"] >= start]
        if "open" in t:
            t = t[~t["open"].astype(bool)]
        if not len(t):
            continue
        f = fund.get(c)
        last = f.index[-1] if f is not None and len(f) else None
        late = t if last is None else t[pd.to_datetime(t["exit"]).dt.floor("h") > last]
        if len(late):
            out.append(pd.Timestamp(late["time"].min()))
    return out


def _write_atomic(path: Path, text: str) -> None:
    """Write text to a unique temp file beside path, flush/fsync, then replace_retry (avoids Windows WinError 5/32 crashes)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        replace_retry(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _append_days(path: Path, new: pd.Series) -> pd.Series:
    """Append newly final days without rewriting stored days, using atomic write_parquet (fsync + replace_retry)."""
    path = Path(path)
    if path.exists():
        old = pd.read_parquet(path)["net"]
        if len(old):
            add = new[new.index > old.index.max()]
            if not len(add):
                return old
            combined = pd.concat([old, add])
        elif not len(new):
            return old
        else:
            combined = new
    else:
        combined = new
    write_parquet(combined.to_frame("net"), path)
    return combined


def keep(name: str, fresh: pd.Series, final: pd.Timestamp, store: Optional[Path], r: dict, hold: Optional[str] = None) -> pd.Series:
    """The rule's record as stored: the newly final days appended to <store>/<name>_daily.parquet, the days already there left as they were.
    With store None (a direct call) the fresh series is returned unstored. hold says why nothing may be appended this run (a coin not read)."""
    if store is None:
        return fresh
    Path(store).mkdir(parents=True, exist_ok=True)
    new = fresh.iloc[:0] if hold else fresh[fresh.index < final]
    kept = _append_days(Path(store) / f"{name}_daily.parquet", new.astype(float))
    r["stored_days"] = int(len(kept))
    r["stored_through"] = str(kept.index[-1].date()) if len(kept) else None
    if hold:
        r["held_back"] = hold
    return kept


MARKS = Path("state/fund/estate_marks")   # its own folder: everything that lists estate/*_daily.parquet (the app, the allocator) cannot pick one up


def provisional(name: str, fresh: Callable[[], pd.Series], marks: Optional[Path], now: pd.Timestamp, open_trades: int, r: dict) -> None:
    """The rule's provisional mark: its daily net as it would stand if every open trade closed at the last bar's close, costs charged, each
    trade booked on its entry day as the record books it. Written whole on every run to <marks>/<name>.json and nowhere else. `keep` has
    already run and never sees it, so it cannot reach a stored day, a total or a verdict. Its one reader is the allocator's drawdown cut for
    a sleeve with no stored day (dynamic.mark). With marks None (a direct call) nothing is written. A fault here is noted on the rule's row
    and costs only the mark: the reader then finds an old one and ignores it."""
    if marks is None:
        return
    try:
        s = fresh().astype(float)
        payload = json.dumps({"ran": now.isoformat(timespec="seconds"), "rule": name, "open": int(open_trades), "total": round(float(s.sum()), 6),
                              "days": {str(d.date()): round(float(v), 8) for d, v in s.items()}})
        _write_atomic(Path(marks) / f"{name}.json", payload)
    except Exception as e:                                    # the mark is extra: the stored record and the summary must not depend on it
        r["mark_error"] = f"{type(e).__name__}: {str(e)[:120]}"


def score_breadth(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp, weeks_needed: int = 26, cost_bp: float = 9.0,
                  rng: Optional[np.random.Generator] = None, store: Optional[Path] = None, hold: Optional[str] = None, marks: Optional[Path] = None,
                  funding_root: Optional[Path] = None, funding_own: Optional[Path] = None) -> dict:
    n = len(hrs)
    fund = {c: _hl_funding(c, HL_FUNDING if funding_root is None else funding_root, HOURS_DIR if funding_own is None else funding_own) for c in hrs}
    real = {c: g.simulate_superatr(b, prm=g.SUPERATR_STOP, rate=fund[c]) for c, b in hrs.items()}
    closed = sum(int(((t["time"] >= start) & ~t["open"]).sum()) for t in real.values())
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    out = {"cluster": 219, "start": str(start.date()), "weeks": round(weeks, 1), "coins": n, "closed": closed,
           "open": sum(int(((t["time"] >= start) & t["open"]).sum()) for t in real.values()), "verdict": "COLLECTING"}
    if now <= start or not n:
        return out
    book = sum(g.daily(t[~t["open"]], cost_bp, start, now) for t in real.values()) / n
    final = final_from(now, [b.index[-1] + HOUR for b in hrs.values() if len(b)],
                       [t.loc[t["open"], "time"].min() for t in real.values()] + funding_cut(real, fund, start))
    book = keep("superatr_breadth", book, final, store, out, hold)
    if not hold:                                              # with a coin not read the basket is short a member: no mark from it either
        provisional("superatr_breadth", lambda: sum(g.daily(t, cost_bp, start, now) for t in real.values()) / n, marks, now, out["open"], out)
    out.update(total_net=round(float(book.sum()), 5), sharpe=round(g.sharpe(book), 2))
    if weeks >= weeks_needed:
        rng = rng or np.random.default_rng(219)
        ctrl = []
        for _ in range(CONTROLS):
            fake = 0.0
            for c, b in hrs.items():
                sig = g.superatr_signals(b)
                rate = float((sig != 0).mean())
                fs = pd.Series(np.where(rng.random(len(b)) < rate, rng.choice([-1, 1], size=len(b)), 0), index=b.index)
                t = g.simulate_superatr(b, fs, g.SUPERATR_STOP, rate=fund[c])
                fake = fake + g.daily(t[~t["open"]], cost_bp, start, now)
            ctrl.append(g.sharpe(fake / n))
        out["control_p95"] = round(float(np.percentile(ctrl, 95)), 2)
        out["verdict"] = "CANDIDATE" if out["sharpe"] >= 0.75 and out["sharpe"] > out["control_p95"] else "FAILED"
    return out


RULES: Dict[str, dict] = {
    "superatr_stop_1h": {"start": pd.Timestamp("2026-11-09"), "weeks": 26, "sharpe": 0.75, "cluster": 214, "market": "gold", "venue_coin": COIN,
                          "run": lambda b5, rate=None: g.simulate_superatr(g.resample(b5, "1h"), prm=g.SUPERATR_STOP, rate=rate),
                          "signals": lambda b5: g.superatr_signals(g.resample(b5, "1h")),
                          "control": lambda b5, sig, rate=None: g.simulate_superatr(g.resample(b5, "1h"), sig, g.SUPERATR_STOP, rate=rate)},
}


POST_TIMEOUT_S = 10            # one read; a refresh that fails keeps the stored bars, so it never waits through retries


def _post(body: dict):
    """One read, no retries (funding._get retry=False): the estate step runs before the stack passes, and stored bars stand in for a miss."""
    from ..data.funding import _get
    from ..live.crypto_book import HL_INFO
    return json.loads(_get(HL_INFO, json.dumps(body).encode(), timeout=POST_TIMEOUT_S, retry=False))


def _unreachable(e: Exception) -> bool:
    """No answer at all (refused, reset, timed out): every later read this run would fail the same way. A venue's error answer is not this."""
    import socket
    import urllib.error
    if isinstance(e, urllib.error.HTTPError):
        return False
    try:
        import requests
        if isinstance(e, (requests.ConnectionError, requests.Timeout)):
            return True
    except ImportError:
        pass
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout))


VENUE_DAYS = 17                        # the venue serves about this many days of 5-minute bars
GAP_H = 2.0


def gold_gaps(b5: Optional[pd.DataFrame], after: pd.Timestamp) -> list:
    """(last bar before, first bar after) of each gap longer than GAP_H in the 5-minute bars after `after`."""
    if b5 is None or len(b5) < 2:
        return []
    t = b5.index[b5.index >= after]
    if len(t) < 2:
        return []
    d = t[1:] - t[:-1]
    return [(t[i], t[i + 1]) for i in np.flatnonzero(d > pd.Timedelta(hours=GAP_H))]


def refresh(now: pd.Timestamp, path: Path = BARS, post: Callable = _post) -> pd.DataFrame:
    """Closed 5-minute PAXG perp bars, topped up from the last stored one. The venue serves about 17 days, so an outage longer than that leaves a gap."""
    old = read_parquet_or_aside(path)
    since = old.index[-1] if old is not None and len(old) else now - pd.Timedelta(days=17)
    hole = gold_gaps(old, now - pd.Timedelta(days=VENUE_DAYS)) if old is not None else []
    if hole:                                                  # lane F: a gap the venue can still serve is fetched again, not left
        since = min(since, hole[0][0])
    rows = post({"type": "candleSnapshot", "req": {"coin": COIN, "interval": "5m", "startTime": int(since.timestamp() * 1000), "endTime": int(now.timestamp() * 1000)}})
    new = pd.DataFrame({k: [float(r[s]) for r in rows] for k, s in (("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "v"))},
                       index=pd.to_datetime([r["t"] for r in rows], unit="ms"))
    df = pd.concat([x for x in (old, new) if x is not None and len(x)]) if len(new) or old is not None else new
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df.index + FIVE <= now]
    write_parquet(df, path)
    return df


MARKET_OF = {"PAXG": "gold"}           # what each stored bar series is; a rule is scored only on the market it was designed for


def score(name: str, b5: pd.DataFrame, now: pd.Timestamp, rng: Optional[np.random.Generator] = None, market: str = "gold",
          store: Optional[Path] = None, hold: Optional[str] = None, marks: Optional[Path] = None,
          funding_root: Optional[Path] = None, funding_own: Optional[Path] = None) -> dict:
    rule = RULES[name]
    if rule.get("market") and rule["market"] != market:
        raise ValueError(f"{name} is designed for {rule['market']}, not {market}: the estate scores a rule only on its own market")
    start = rule["start"]
    coin = rule.get("venue_coin", COIN)
    frate = _hl_funding(coin, HL_FUNDING if funding_root is None else funding_root, HOURS_DIR if funding_own is None else funding_own)
    tr = rule["run"](b5, frate)
    done = tr[(tr["time"] >= start) & ~tr["open"]]
    net = done["gross"] + done.get("fund", 0.0) - done["units"] * COST_BP / 2 * 1e-4
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    out = {"cluster": rule["cluster"], "start": str(start.date()), "weeks": round(weeks, 1), "closed": int(len(done)),
           "open": int(((tr["time"] >= start) & tr["open"]).sum()), "mean_net_bp": round(float(net.mean()) * 1e4, 2) if len(net) else None,
           "total_net": round(float(net.sum()), 5), "verdict": "COLLECTING"}
    if now <= start:
        return out
    daily = g.daily(tr[~tr["open"]], COST_BP, start, now)
    if store is not None:
        daily = keep(name, daily, final_from(now, [b5.index[-1] + FIVE] if len(b5) else [],
                                             [tr.loc[tr["open"], "time"].min(), *funding_cut({coin: tr}, {coin: frate}, start)]), store, out, hold)
        out["total_net"] = round(float(daily.sum()), 5)
    if not hold:
        provisional(name, lambda: g.daily(tr, COST_BP, start, now), marks, now, out["open"], out)
    out["sharpe"] = round(g.sharpe(daily), 2)
    if weeks >= rule["weeks"]:
        rng = rng or np.random.default_rng(rule["cluster"])
        sig = rule["signals"](b5)
        rate = float((sig != 0).mean())
        ctrl = []
        for _ in range(CONTROLS):
            fake = pd.Series(np.where(rng.random(len(sig)) < rate, rng.choice([-1, 1], size=len(sig)), 0), index=sig.index)
            c = rule["control"](b5, fake, frate)
            ctrl.append(g.sharpe(g.daily(c[~c["open"]], COST_BP, start, now)))
        out["control_p95"] = round(float(np.percentile(ctrl, 95)), 2)
        out["verdict"] = "CANDIDATE" if out["sharpe"] >= rule["sharpe"] and out["sharpe"] > out["control_p95"] else "FAILED"
    return out


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = state / "summary.json"
    if not p.exists():
        return True
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    return now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["ran"]) >= pd.Timedelta(hours=RUN_EVERY_H) - pd.Timedelta(minutes=5)


BREADTH_START = pd.Timestamp("2026-11-09")
LAB_COINS = BREADTH + ("LTC", "TRX", "XLM", "BCH", "DOT", "UNI", "AAVE", "NEAR", "ARB", "INJ")
LAB = {"bayesian_trend": ("4h", "bracket", "trend"), "scalp_slayer": ("4h", "trail", "calm"), "super_volume": ("4h", "hold", "trend"),
       "scalper_dd": ("1h", "hold", "none"), "robot_momentum": ("4h", "trail", "calm")}


def _with_open(t: pd.DataFrame, d: pd.DataFrame, start: pd.Timestamp) -> pd.DataFrame:
    """A lab coin's trades from the rule's start, with the position still open added as a trade closed at the last bar's close. Only for
    the provisional mark: strat_lab.simulate lists closed trades and names the open one by its side and entry bar (attrs pos, since)."""
    done = t[t["time"] >= start]
    pos, since = int(t.attrs.get("pos") or 0), t.attrs.get("since")
    if not pos or since is None or since < start:
        return done
    row = pd.DataFrame([(since, pos, pos * (float(d["close"].iloc[-1]) / float(d["open"].loc[since]) - 1), float(t.attrs.get("open_fund") or 0.0))],
                       columns=["time", "side", "gross", "fund"])
    return pd.concat([done, row], ignore_index=True) if len(done) else row


def score_lab(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp = BREADTH_START, weeks_needed: int = 26,
              rng: Optional[np.random.Generator] = None, store: Optional[Path] = None, hold: Optional[str] = None, marks: Optional[Path] = None,
              funding_root: Optional[Path] = None, funding_own: Optional[Path] = None) -> Dict[str, dict]:
    from .. import strat_lab as L
    out, series, finals = {}, {}, []
    funding_root = HL_FUNDING if funding_root is None else funding_root
    funding_own = HOURS_DIR if funding_own is None else funding_own
    fund = {c: _hl_funding(c, funding_root, funding_own) for c in hrs}
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    for fam, (tf, ex, flt) in LAB.items():
        trades, ends, frames = {}, [], {}
        for coin, raw in hrs.items():
            raw = complete_4h(raw) if tf == "4h" else raw          # a hold exit at a half-built bar's close would book a price that never closed
            if not len(raw):
                continue
            ends.append(raw.index[-1] + HOUR)
            d = L.clock(raw.assign(volume=raw.get("volume", 1.0)), tf)
            side = L.filtered(L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
            trades[coin] = L.simulate(d, side, ex, L.HOLD[tf], fund[coin])
            frames[coin] = d
        closed = sum(int((t["time"] >= start).sum()) for t in trades.values())
        r = {"cluster": 225, "start": str(start.date()), "weeks": round(weeks, 1), "coins": len(hrs), "closed": closed, "verdict": "COLLECTING",
             "design": f"{tf} {ex} {flt}"}
        if now > start:
            b = L.basket({c: t[t["time"] >= start] for c, t in trades.items()}, start, now)
            final = final_from(now, ends, [t.attrs.get("since") for t in trades.values()] + funding_cut(trades, fund, start))
            finals.append(final)
            series[fam] = b
            b = keep(f"lab_{fam}", b, final, store, r, hold)
            if not hold:
                held = sum(1 for t in trades.values() if t.attrs.get("pos") and t.attrs.get("since") is not None and t.attrs["since"] >= start)
                provisional(f"lab_{fam}", lambda: L.basket({c: _with_open(t, frames[c], start) for c, t in trades.items()}, start, now), marks, now, held, r)
            r.update(total_net=round(float(b.sum()), 5), sharpe=round(L.sharpe(b), 2))
            if weeks >= weeks_needed:
                ctrl = [L._control((fam, tf, ex, flt, str(HOURS_DIR), 225000 + k, str(start), (str(funding_root), str(funding_own)))) for k in range(100)]
                r["control_p95"] = round(float(np.percentile(ctrl, 95)), 2)
                r["verdict"] = "CANDIDATE" if r["sharpe"] >= 0.75 and r["sharpe"] > r["control_p95"] else "FAILED"
        out[f"lab_{fam}"] = r
    blend = {"cluster": 225, "start": str(start.date()), "weeks": round(weeks, 1), "verdict": "COLLECTING", "closed": sum(v["closed"] for v in out.values()),
             "design": "equal weight of the five, forward only"}
    if series:
        b = pd.concat(series, axis=1).fillna(0.0).mean(axis=1)
        b = keep("lab_blend", b, min(finals), store, blend, hold)
        blend.update(total_net=round(float(b.sum()), 5), sharpe=round(L.sharpe(b), 2))
        if weeks >= weeks_needed:
            blend["verdict"] = "CANDIDATE" if blend["sharpe"] >= 0.75 and all(v["verdict"] != "FAILED" for v in out.values()) else "FAILED"
    out["lab_blend"] = blend
    return out


def run(state: Path = STATE, now: Optional[pd.Timestamp] = None, post: Callable = _post, bars_path: Path = BARS, hours_root: Path = HOURS_DIR,
        daily: Optional[Path] = None, marks: Optional[Path] = None, budget_s: Optional[float] = None, clock: Callable = time.monotonic) -> dict:
    """budget_s: reads stop once this many seconds have passed (fund_tick runs this before the stack passes). Reads also stop at the first
    one that got no answer at all. The coins not read are named as missing and the records that need them hold, as for any coin not read."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    t0 = clock()
    stop: list = []                                           # why reads stopped, once they have

    def halt() -> Optional[str]:
        if not stop and budget_s is not None and clock() - t0 > budget_s:
            stop.append("time budget")
        return stop[0] if stop else None
    daily = Path(daily) if daily is not None else Path(state).parent / "estate"      # DAILY, beside state/fund/estate_shadow
    marks = Path(marks) if marks is not None else Path(state).parent / "estate_marks"      # MARKS, beside it and never inside it
    empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([]))
    paxg_skip, bars_note = None, None
    try:
        b5, paxg_error = refresh(now, bars_path, post), None
    except Exception as e:                                    # a failed PAXG read leaves its rules on the stored bars; the lab coins still refresh
        paxg_error = f"{type(e).__name__}: {str(e)[:200]}"
        if _unreachable(e):
            stop.append(f"no answer ({type(e).__name__})")
        try:
            b5 = pd.read_parquet(bars_path) if Path(bars_path).exists() else empty
        except OSError as e2:                                 # held by another process this pass: use none, hold the gold record, move nothing
            b5, bars_note = empty, f"PAXG bars not read: {type(e2).__name__}"
        except Exception as e2:                               # a torn file: set aside, so the next run reads the venue's 17 days afresh
            aside = Path(bars_path).with_name(f"{Path(bars_path).name}.torn-{now:%Y%m%d%H%M}")
            try:
                replace_retry(bars_path, aside)
            except OSError:
                aside = None
            b5, paxg_skip = empty, f"stored PAXG bars unreadable ({type(e2).__name__}){f', moved to {aside.name}' if aside else ''}; PAXG rules skipped this run"
        if not len(b5) and not paxg_skip and not bars_note:   # the refresh itself set an unreadable store aside (fsutil), or there was none
            paxg_skip = "no stored PAXG bars could be read; PAXG rules skipped this run"
    out = {"ran": now.isoformat(timespec="seconds"), "bars": int(len(b5)), "last_bar": str(b5.index[-1]) if len(b5) else None, "rules": {},
           **({"paxg_refresh_error": paxg_error} if paxg_error else {}), **({"paxg_skipped": paxg_skip} if paxg_skip else {}),
           **({"bars_error": bars_note} if bars_note else {})}
    gap = b5.index.to_series().diff().max() if len(b5) > 1 else pd.Timedelta(0)
    if gap > pd.Timedelta(hours=2):
        out["gap"] = f"largest gap in the stored bars: {gap}"
    # Lane F (low): a gap after the gold rule's start that the venue could still serve holds its record; only one older than the venue's
    # window, which no fetch can fill, is scored through (and noted above).
    open_gaps = [g_ for g_ in gold_gaps(b5, max(RULES["superatr_stop_1h"]["start"], now - pd.Timedelta(days=VENUE_DAYS)))]
    gold_hold = (f"PAXG bars missing from {open_gaps[0][0]} to {open_gaps[0][1]}, still fetchable: held until filled") if open_gaps else bars_note
    for coin in sorted({r.get("venue_coin", COIN) for r in RULES.values()}):    # the gold rule pays funding too (HL_EDGE 95)
        if feed_stale(coin, now):
            if halt():
                out.setdefault("gold_funding_errors", []).append(f"{coin}: not read ({halt()})")
                continue
            try:
                refresh_funding(coin, now, post, hours_root)
            except Exception as e:
                out.setdefault("gold_funding_errors", []).append(f"{coin}: {type(e).__name__}")
    for name in RULES:
        if paxg_skip:
            out["rules"][name] = {"skipped": paxg_skip}
            continue
        try:
            coin = RULES[name].get("venue_coin", COIN)
            market_check(name, [coin])
            out["rules"][name] = score(name, b5, now, market=MARKET_OF[coin], store=daily, marks=marks, funding_own=hours_root, hold=gold_hold)
        except Exception as e:                                # one rule's fault must not stop the others' records
            out["rules"][name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        hrs, missing = {}, []
        for c in LAB_COINS:
            if halt():
                missing.append(f"{c}: not read ({halt()})")
                continue
            try:
                hrs[c] = refresh_hours(c, now, post, hours_root)
            except Exception as e:                            # a coin the venue does not answer for is left out this hour and named
                missing.append(f"{c}: {type(e).__name__}")
                if _unreachable(e):
                    stop.append(f"no answer ({type(e).__name__})")
        for c in LAB_COINS:                                   # funding for coins the crypto book's feed does not cover, before any rule is scored
            if c in hrs and feed_stale(c, now):
                if halt():
                    out.setdefault("funding_errors", []).append(f"{c}: not read ({halt()})")
                    continue
                try:
                    refresh_funding(c, now, post, hours_root)
                except Exception as e:
                    out.setdefault("funding_errors", []).append(f"{c}: {type(e).__name__}")
                    if _unreachable(e):
                        stop.append(f"no answer ({type(e).__name__})")
        gone = [m for m in missing if m.split(":")[0] in BREADTH]
        market_check("superatr_breadth", [c for c in BREADTH if c in hrs])
        out["rules"]["superatr_breadth"] = {**score_breadth({c: hrs[c] for c in BREADTH if c in hrs}, now, BREADTH_START, store=daily, marks=marks,
                                                            hold=f"coins not read this hour: {','.join(gone)}" if gone else None, funding_own=hours_root),
                                            **({"missing": missing} if missing else {})}
    except Exception as e:
        out["rules"]["superatr_breadth"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        hrs, missing = {}, ["all: not read"]
    hold = f"coins not read this hour: {','.join(missing)}" if missing else None
    hold_f = "; ".join(x for x in (hold, f"funding not read: {','.join(out['funding_errors'])}" if out.get("funding_errors") else None) if x) or None
    try:
        market_check("bayes_band", hrs)
        out["rules"]["bayes_band"] = score_bayes_band(hrs, now, store=daily, hold=hold_f)
    except Exception as e:                                    # its own fault must not cost the others' records
        out["rules"]["bayes_band"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        from . import ma_trend
        market_check(ma_trend.NAME, hrs)
        out["rules"][ma_trend.NAME] = ma_trend.score(hrs, now, funding_own=hours_root, store=daily, hold=hold_f)
    except Exception as e:                                    # its own fault must not cost the others' records
        out["rules"]["ma50_trend"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        for fam in CHASSIS:
            market_check(f"chassis_{fam}", hrs)
        out["rules"].update(score_chassis(hrs, now, store=daily, hold=hold_f))
    except Exception as e:                                    # its own fault must not cost the others' records
        out["rules"]["chassis_robot_breakout"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    try:
        for name in [f"lab_{f}" for f in LAB] + ["lab_blend"]:
            market_check(name, hrs)
        out["rules"].update(score_lab(hrs, now, store=daily, hold=hold, marks=marks, funding_own=hours_root))
    except Exception as e:                                    # the lab books must not cost the others' records
        out["rules"]["lab_blend"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    if stop:
        out["reads_stopped"] = stop[0]
    _write_atomic(state / "summary.json", json.dumps(out, indent=1, default=str))
    return out


LAB_WEIGHT = 1.0               # lab_extras' default weight, each family a fifth of it, each coin an equal part of that. stack_lab trades none of it
                               # (stack_exec.LAB_FIVE_IN_STACK is False since cluster 227)
LAB_STALE_H = 3.0


def lab_positions(now: pd.Timestamp, root: Path = HOURS_DIR, notes: Optional[list] = None) -> Dict[str, Dict[str, int]]:
    """The side each lab family holds on each coin right now, from the stored venue bars. A coin whose bars are stale, unreadable or whose
    rules raise is left out and named in notes; if every coin read raised, the first fault is raised again (the sleeve's fault, not a flat book)."""
    from .. import strat_lab as L
    out: Dict[str, Dict[str, int]] = {f: {} for f in LAB}
    errors, done = [], 0
    for coin in LAB_COINS:
        p = Path(root) / f"{coin}_1h.parquet"
        raw = read_parquet_safe(p, notes)                     # one unreadable coin is left out, not the family (F-3)
        if raw is None:
            continue
        if not len(raw) or (now - (raw.index[-1] + HOUR)) > pd.Timedelta(hours=LAB_STALE_H):
            continue
        raw = raw.assign(volume=raw["volume"] if "volume" in raw else 1.0)
        try:                                                  # one coin's fault leaves that coin out of every family, not the families
            got = {}
            for fam, (tf, ex, flt) in LAB.items():
                d = L.clock(raw, tf)
                side = L.filtered(L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), d, flt)
                got[fam] = int(L.simulate(d, side, ex, L.HOLD[tf]).attrs.get("pos", 0))
        except Exception as e:
            errors.append((coin, e))
            continue
        done += 1
        for fam, v in got.items():
            out[fam][coin] = v
    _all_failed(errors, done, "lab", notes)
    return out


def _all_failed(errors: list, done: int, what: str, notes: Optional[list]) -> None:
    """Notes each coin whose computation raised; raises the first fault again when no coin succeeded (lane F review, item 6)."""
    if notes is not None and errors:
        notes.append(f"{what}: {len(errors)} coins raised ({', '.join(f'{c} {type(e).__name__}' for c, e in errors[:4])}), left out")
    if errors and not done:
        raise errors[0][1]


def lab_extras(now: pd.Timestamp, root: Path = HOURS_DIR, weight: float = LAB_WEIGHT):
    """Weights for stack_exec's extras hook: what the five lab families hold now, at equal shares of `weight`. Notes say what was left out."""
    for fam in LAB:
        market_check(f"lab_{fam}", LAB_COINS)
    pos = lab_positions(now, root)
    coins = sorted({c for f in pos.values() for c in f})
    notes = [] if coins else ["lab: no fresh venue bars, adds nothing"]
    if 0 < len(coins) < len(LAB_COINS):
        notes.append(f"lab: {len(LAB_COINS) - len(coins)} coins without fresh bars this hour")
    out: Dict[str, float] = {}
    if coins:
        per = weight / len(LAB) / len(LAB_COINS)              # a fixed slot per coin, so a missing coin does not lever up the others
        for fam, sides in pos.items():
            for c, s in sides.items():
                if s:
                    out[c] = out.get(c, 0.0) + per * s
    return out, notes


BAYES_BAND_LENGTHS = (30, 60, 120)
# The market each scored rule may be run on. bayes_band failed gold, stocks, indices and commodities (cluster 233): crypto perps only. The lab five
# and their blend were chosen and tested on crypto perps (cluster 225). chassis_refined_gold: the refined_gold ENTRY was written for gold
# (estate_screen.DESIGN_MARKET), but the chassis rule recorded here was built, selected and passed on the lab's crypto perps (cluster 235,
# data/lab) and was never tested on gold, so its forward record is a crypto record and it gets crypto coins only.
MARKET_OF_RULE = {"bayes_band": "crypto", "chassis_robot_breakout": "crypto", "chassis_refined_gold": "crypto", "superatr_breadth": "crypto",
                  "superatr_stop_1h": "gold", "lab_blend": "crypto", "ma50_trend": "crypto", **{f"lab_{f}": "crypto" for f in LAB}}
MARKET_COINS = {"crypto": frozenset(LAB_COINS), "gold": frozenset({COIN})}


def market_check(rule: str, coins) -> None:
    """Raises unless every coin given to the rule is of the market it was designed and tested for."""
    m = MARKET_OF_RULE.get(rule) or RULES.get(rule, {}).get("market")
    if m not in MARKET_COINS:
        raise ValueError(f"{rule} has no market recorded in MARKET_OF_RULE, so it cannot be scored")
    bad = sorted(set(coins) - MARKET_COINS[m])
    if bad:
        raise ValueError(f"{rule} is a {m} rule and was given {','.join(bad)}: the estate scores a rule only on its own market")
BAYES_BAND_WEIGHT = 1.0        # the trend book at full size, as its record is scored: each length a third, each coin a twentieth of that. stack_lab
                               # trades it at 0.12 (stack_exec.STACK_BAND_WEIGHT, cluster 234), not at this weight
HL_FUNDING = Path("data/live_hl")


FEED_STALE_H = 2.0             # HL_EDGE 95: the crypto book's feed older than this: the estate keeps its own copy current too


def _read_rate(p: Path) -> pd.Series:
    df = read_parquet_safe(p)                                 # unreadable: no funding from this copy (its days wait), not a fault (F-3)
    if df is None or "rate" not in df:
        return pd.Series(dtype=float)
    r = df["rate"].sort_index()
    r.index = r.index.floor("s")
    return r[~r.index.duplicated(keep="last")]


def feed_stale(coin: str, now: pd.Timestamp, root: Path = HL_FUNDING) -> bool:
    """True when the crypto book's funding feed for the coin is missing or its last settlement is more than FEED_STALE_H before now."""
    r = _read_rate(Path(root) / f"{coin}_funding.parquet")
    return not len(r) or now - r.index[-1] > pd.Timedelta(hours=FEED_STALE_H)


def _hl_funding(coin: str, root: Path = HL_FUNDING, own: Path = HOURS_DIR) -> pd.Series:
    """Hyperliquid hourly funding: the crypto book's feed or this module's own copy (refresh_funding), whichever reaches later (HL_EDGE 95;
    before, the feed was read whenever its file existed, however old)."""
    a, b = _read_rate(Path(root) / f"{coin}_funding.parquet"), _read_rate(Path(own) / f"{coin}_funding.parquet")
    if not len(a):
        return b
    if not len(b):
        return a
    return b if b.index[-1] > a.index[-1] else a


def complete_4h(raw: pd.DataFrame) -> pd.DataFrame:
    """Only hours inside 4-hour bins that have closed: the backtest decides at complete 4-hour closes, so live must too (cluster 236)."""
    if not len(raw):
        return raw
    return raw[raw.index < (raw.index[-1] + HOUR).floor("4h")]


def refresh_funding(coin: str, now: pd.Timestamp, post: Callable, root: Path = HOURS_DIR) -> pd.Series:
    """Hourly funding for a lab coin the crypto book's feed does not cover (XLM), so its record is charged like the others."""
    path = Path(root) / f"{coin}_funding.parquet"
    old = read_parquet_or_aside(path)
    old = old["rate"] if old is not None else pd.Series(dtype=float)
    since = old.index[-1] if len(old) else now - pd.Timedelta(days=200)
    rows, t = [], int(since.timestamp() * 1000)
    for _ in range(20):                                       # the venue answers 500 hours at a time
        page = post({"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": int(now.timestamp() * 1000)})
        page = [r for r in page if int(r["time"]) >= t]
        if not page:
            break
        rows += page
        t = max(int(r["time"]) for r in page) + 1
        if len(page) < 500:
            break
    new = pd.Series([float(r["fundingRate"]) for r in rows], index=pd.to_datetime([r["time"] for r in rows], unit="ms"), dtype=float)
    s = pd.concat([x for x in (old, new) if len(x)]) if (len(old) or len(new)) else new
    s = s[~s.index.duplicated(keep="last")].sort_index()
    Path(root).mkdir(parents=True, exist_ok=True)
    write_parquet(s.rename("rate").to_frame(), path)
    return s


def bayes_band_book(raw: pd.DataFrame, length: int):
    """(4-hour bars, the weight wanted at each bar's close) for one coin and posterior length, from complete 4-hour bins only."""
    from .. import bayes_v2 as bv
    raw = complete_4h(raw)
    return bv.positions(raw.assign(volume=raw["volume"].fillna(1.0) if "volume" in raw else 1.0), "band_vt", length, "4h")


def score_bayes_band(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp = BREADTH_START, weeks_needed: int = 26,
                     funding_root: Path = HL_FUNDING, draws: int = 100, store: Optional[Path] = None, hold: Optional[str] = None) -> dict:
    from .. import bayes_v2 as bv
    from .. import strat_lab as L
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    r = {"cluster": 231, "start": str(start.date()), "weeks": round(weeks, 1), "coins": len(hrs), "verdict": "COLLECTING",
         "design": "band_vt 4h, lengths 30/60/120 blended, 9 bp + Hyperliquid funding"}
    if now <= start or not hrs:
        return r
    days = pd.date_range(start.floor("D"), (now - pd.Timedelta(days=1)).floor("D"), freq="D")
    books = {(c, n): bayes_band_book(raw, n) for c, raw in hrs.items() for n in BAYES_BAND_LENGTHS}
    fund = {c: _hl_funding(c, funding_root) for c in hrs}

    def basket(shift_rng=None):
        tot = pd.Series(0.0, index=days)
        for (c, n), (d, w) in books.items():
            if shift_rng is not None and len(w) > 2 * 180:
                k = int(shift_rng.integers(180, len(w) - 180))          # 30+ days of 4-hour bars
                w = pd.Series(np.roll(w.to_numpy(), k), index=w.index)
            x = bv.continuous_daily(d, w, fund[c]).reindex(days, fill_value=0.0)
            tot = tot.add(x, fill_value=0.0)
        return tot / (len(LAB_COINS) * len(BAYES_BAND_LENGTHS))       # fixed slots: a missing coin is cash, not leverage on the rest
    b = basket()
    final = min(final_from(now, [d.index[-1] for (d, w) in books.values() if len(d)]),
                final_from(now, [f.index[-1] for f in fund.values() if len(f)]))
    b = keep("bayes_band", b, final, store, r, hold)
    r.update(total_net=round(float(b.sum()), 5), sharpe=round(L.sharpe(b), 2),
             funding_through=str(min((f.index[-1] for f in fund.values() if len(f)), default=None)),     # the stalest coin, so a gap shows
             no_funding=sorted(c for c, f in fund.items() if not len(f)))
    if weeks >= weeks_needed:
        rng = np.random.default_rng(231_000)
        r["control_p95"] = round(float(np.percentile([L.sharpe(basket(rng)) for _ in range(draws)], 95)), 2)
        r["verdict"] = "CANDIDATE" if r["sharpe"] >= 0.75 and r["sharpe"] > r["control_p95"] else "FAILED"
    return r


def closed_hours(raw: pd.DataFrame, now: pd.Timestamp) -> pd.DataFrame:
    """The stored hourly bars as refresh_hours writes them (one row an hour, the last write kept, in time order), and only those closed by now.
    Causality audit, 2026-11-20 (docs/CAUSALITY_PARITY_2026-11-20.md): bayes_band_extras read the file as it lay, so a bar that closed after the
    pass's `now` (a refresh landing mid-pass, or any replay) changed the weight, and an unsorted file made its newest bar look stale (cash)."""
    raw = raw[~raw.index.duplicated(keep="last")].sort_index()
    return raw[raw.index + HOUR <= now]


def bayes_band_extras(now: pd.Timestamp, root: Path = HOURS_DIR, weight: float = BAYES_BAND_WEIGHT, coins=LAB_COINS):
    """Weights for stack_exec's extras hook: what the trend book holds now. A coin with stale bars is left out (cash) and named.
    Only bars closed by now are read (closed_hours), so the weight at now never depends on a later bar."""
    market_check("bayes_band", coins)                         # crypto perps only (cluster 233)
    out: Dict[str, float] = {}
    stale = []
    per = weight / len(BAYES_BAND_LENGTHS) / len(LAB_COINS)
    errors, done, notes = [], 0, []
    for coin in coins:
        p = Path(root) / f"{coin}_1h.parquet"
        raw = read_parquet_safe(p)                            # an unreadable coin is cash and named, as a stale one (F-3)
        raw = closed_hours(raw, now) if raw is not None else None
        if raw is None or not len(raw) or (now - (raw.index[-1] + HOUR)) > pd.Timedelta(hours=LAB_STALE_H):
            stale.append(coin)
            continue
        try:                                                  # one coin's fault leaves that coin out, not the sleeve (F-3)
            got = 0.0
            for n in BAYES_BAND_LENGTHS:
                _, w = bayes_band_book(raw, n)
                if len(w) and w.iloc[-1]:
                    got += per * float(w.iloc[-1])
            if got:
                out[coin] = got
            done += 1
        except Exception as e:
            errors.append((coin, e))
    _all_failed(errors, done, "bayes_band", notes)
    notes = ([f"bayes_band: {len(stale)} coins without fresh bars this hour"] if stale else []) + notes
    return out, notes


CHASSIS = {"robot_breakout": "trend", "refined_gold": "trend"}      # cluster 235's two passes, 4h, filter as chosen on build


def score_chassis(hrs: Dict[str, pd.DataFrame], now: pd.Timestamp, start: pd.Timestamp = BREADTH_START, weeks_needed: int = 26,
                  funding_root: Path = HL_FUNDING, draws: int = 100, store: Optional[Path] = None, hold: Optional[str] = None) -> Dict[str, dict]:
    from .. import bayes_v2 as bv
    from .. import chassis_lab as ch
    from .. import strat_lab as L
    weeks = max(0.0, (now - start) / pd.Timedelta(weeks=1))
    out = {}
    fund = {c: _hl_funding(c, funding_root) for c in hrs}
    for fam, flt in CHASSIS.items():
        r = {"cluster": 235, "start": str(start.date()), "weeks": round(weeks, 1), "coins": len(hrs), "verdict": "COLLECTING",
             "design": f"{fam} on the trend chassis, 4h, filter {flt}, 9 bp + Hyperliquid funding"}
        if now > start and hrs:
            days = pd.date_range(start.floor("D"), (now - pd.Timedelta(days=1)).floor("D"), freq="D")
            books = {}
            for c, raw in hrs.items():
                raw = complete_4h(raw)
                d = L.clock(raw.assign(volume=raw["volume"].fillna(1.0) if "volume" in raw else 1.0), "4h")
                books[c] = (d, ch.weights(d, L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), flt, "4h"))

            def basket(rng=None):
                tot = pd.Series(0.0, index=days)
                for c, (d, w) in books.items():
                    if rng is not None and len(w) > 2 * 180:
                        w = pd.Series(np.roll(w.to_numpy(), int(rng.integers(180, len(w) - 180))), index=w.index)
                    tot = tot.add(bv.continuous_daily(d, w, fund[c]).reindex(days, fill_value=0.0), fill_value=0.0)
                return tot / len(LAB_COINS)
            b = basket()
            final = min(final_from(now, [d.index[-1] for d, w in books.values() if len(d)]), final_from(now, [f.index[-1] for f in fund.values() if len(f)]))
            b = keep(f"chassis_{fam}", b, final, store, r, hold)
            r.update(total_net=round(float(b.sum()), 5), sharpe=round(L.sharpe(b), 2))
            if weeks >= weeks_needed:
                rng = np.random.default_rng(235_500)
                r["control_p95"] = round(float(np.percentile([L.sharpe(basket(rng)) for _ in range(draws)], 95)), 2)
                r["verdict"] = "CANDIDATE" if r["sharpe"] >= 0.75 and r["sharpe"] > r["control_p95"] else "FAILED"
        out[f"chassis_{fam}"] = r
    return out


CHASSIS_STACK_WEIGHT = 0.12    # each chassis rule in stack_all, the same share bayes_band has in the stacks (cluster 234)


def chassis_extras(now: pd.Timestamp, root: Path = HOURS_DIR, weight: float = CHASSIS_STACK_WEIGHT, coins=LAB_COINS, families=None):
    """Weights for stack_exec's extras hook: what each cluster-235 chassis rule holds now, each at `weight` across the lab coins, as its record
    is scored (a coin a twentieth). A coin with stale bars is left out (cash) and named. stack_all trades these (HL_EDGE section 73)."""
    from .. import chassis_lab as ch
    from .. import strat_lab as L
    fams = {f: CHASSIS[f] for f in (families or CHASSIS)}     # one family alone for stack_dyn, both by default
    for fam in fams:
        market_check(f"chassis_{fam}", coins)               # crypto perps only, as tested
    out: Dict[str, float] = {}
    stale = []
    per = weight / len(LAB_COINS)
    errors, done, notes = [], 0, []
    for coin in coins:
        p = Path(root) / f"{coin}_1h.parquet"
        raw = read_parquet_safe(p)                            # an unreadable coin is cash and named, as a stale one (F-3)
        if raw is None or not len(raw) or (now - (raw.index[-1] + HOUR)) > pd.Timedelta(hours=LAB_STALE_H):
            stale.append(coin)
            continue
        try:                                                  # one coin's fault leaves that coin out, not the sleeve (F-3)
            raw = complete_4h(raw)
            d = L.clock(raw.assign(volume=raw["volume"].fillna(1.0) if "volume" in raw else 1.0), "4h")
            got = 0.0
            for fam, flt in fams.items():
                w = ch.weights(d, L.FAMILIES[fam](d).reindex(d.index).fillna(0).astype(int), flt, "4h")
                if len(w) and np.isfinite(w.iloc[-1]) and w.iloc[-1]:
                    got += per * float(w.iloc[-1])
            if got:
                out[coin] = got
            done += 1
        except Exception as e:
            errors.append((coin, e))
    _all_failed(errors, done, "chassis", notes)
    notes = ([f"chassis: {len(stale)} coins without fresh bars this hour"] if stale else []) + notes
    return out, notes


OWNER_PICK_WEIGHT = 0.12       # each owner-picked rule in stack_best, the share each chassis rule has in stack_all (HL_EDGE section 76)


def _closed_1h(path: Path, now: pd.Timestamp) -> Optional[pd.DataFrame]:
    raw = read_parquet_safe(path)
    if raw is None or not len(raw):
        return None
    raw = raw[raw.index + HOUR <= now]
    if not len(raw) or (now - (raw.index[-1] + HOUR)) > pd.Timedelta(hours=LAB_STALE_H):
        return None
    return raw


class _Skip(Exception):
    """superatr_extras asked for the breadth rule alone."""


def superatr_extras(now: pd.Timestamp, root: Path = HOURS_DIR, bars_path: Path = BARS, weight: float = OWNER_PICK_WEIGHT, stop: bool = True, breadth: bool = True):
    """Weights for stack_exec's extras hook: what superatr_stop_1h (PAXG, cluster 214) and superatr_breadth (10 perps, cluster 219) hold now,
    each at `weight` of equity as its record is scored (breadth: a coin a tenth). The size is the open lots' unsold share, so a take-profit
    level already sold shows as a smaller leg. A market with stale bars adds nothing and is named."""
    out: Dict[str, float] = {}
    notes = []
    try:
        if not stop:
            raise _Skip
        market_check("superatr_stop_1h", [COIN])
        b5 = read_parquet_safe(bars_path)
        b5 = b5 if b5 is not None else pd.DataFrame()
        h1 = g.resample(b5, "1h") if len(b5) else b5
        h1 = h1[h1.index + HOUR <= now] if len(h1) else h1
        if len(h1) and (now - (h1.index[-1] + HOUR)) <= pd.Timedelta(hours=LAB_STALE_H):
            size = float(g.simulate_superatr(h1, prm=g.SUPERATR_STOP).attrs.get("open_size", 0.0))
            if size:
                out[COIN] = weight * size
        else:
            notes.append("superatr_stop_1h: PAXG bars stale, adds nothing")
    except _Skip:
        pass
    except Exception as e:
        notes.append(f"superatr_stop_1h: {type(e).__name__}, adds nothing")
    if not breadth:
        return out, notes
    market_check("superatr_breadth", BREADTH)
    per, stale = weight / len(BREADTH), []
    for coin in BREADTH:
        raw = _closed_1h(Path(root) / f"{coin}_1h.parquet", now)
        if raw is None:
            stale.append(coin)
            continue
        size = float(g.simulate_superatr(raw, prm=g.SUPERATR_STOP).attrs.get("open_size", 0.0))
        if size:
            out[coin] = out.get(coin, 0.0) + per * size
    if stale:
        notes.append(f"superatr_breadth: {len(stale)} coins without fresh bars this hour")
    return out, notes


def lab_family_extras(now: pd.Timestamp, family: str = "bayesian_trend", root: Path = HOURS_DIR, weight: float = OWNER_PICK_WEIGHT):
    """One lab family (cluster 225) as stack weights: its side on each lab coin now, a coin a twentieth of `weight`, as lab_extras sizes it."""
    market_check(f"lab_{family}", LAB_COINS)
    pos = lab_positions(now, root).get(family, {})
    per = weight / len(LAB_COINS)
    out = {c: per * s for c, s in pos.items() if s}
    notes = [] if pos else [f"lab_{family}: no fresh venue bars, adds nothing"]
    return out, notes


if __name__ == "__main__":      # last, so every function run() calls is defined
    print(json.dumps(run(), indent=1, default=str))
