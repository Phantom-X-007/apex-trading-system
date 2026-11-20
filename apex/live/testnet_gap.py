"""Why the testnet copy and its paper runner earn different amounts: the gap between them split into its causes.

python -m apex.live.testnet_gap                 the runner the copy runs now (live_runner), from its first testnet cycle to the last
python -m apex.live.testnet_gap --runner stack_max_1k   the $1,000 copy against its paper twin stack_max_1k (both in that runner's folder)
python -m apex.live.testnet_gap --runner stack_max      the stack_max copy's own record, up to its handover
python -m apex.live.testnet_gap --address 0x..  the testnet account, for its public funding (else read from state/testnet_check/log.jsonl)

Reads the journals and fill logs, plus public candles and funding from mainnet and testnet and the testnet account's public userFunding.
No keys, no orders, nothing in the runners changes. It writes only its own report, testnet/gap.json.

The testnet account holds the same book as the paper runner in three ways it cannot help: its prices are testnet's own (thin books that wander
from mainnet), it cannot send an order under $10 or to a market with no book, and some legs have no testnet market at all and stay on a paper
shadow. So its return is not a measure of the book. This says how much of the difference each cause explains:

  testnet prices    the real testnet legs at testnet prices (entries at the decision mid), less the same legs at mainnet prices (entries at the fill minute)
  tracking          what the testnet account held (real, shadow and spot legs), less what the paper runner held, both at mainnet prices
  funding, testnet  the account's own funding on its real legs, from its public userFunding; "unavailable" when that cannot be read
  funding, tracking the shadow legs' funding less the paper book's, both at mainnet's hourly rates
  fees, slippage    paid on real testnet fills
  paper costs       the paper venue's 6.5 bp (perps) and 9 bp (spot) on the shadow and spot legs, less the same on the paper book
  rest              what is left: testnet marks against last trades at the window's edges until each cycle records its marks, the shadow
                    venue's own funding accrual, transfers inside the window, prices that had to be filled

The paper side is the paper runner's book over the identical span, modelled from its fills: price, its costs and its funding, so like is
netted against like. The window is the testnet journal's own, from its first cycle after any opening deposit to its last, and every leg is
priced at those two cycle times (1-minute candles, or the marks a cycle recorded) and at each whole hour between. Each fill is valued from
its own price and time. The parts sum to the gap exactly; rest is what closes it. It is an accounting of one short record, not a test, and
adds no trial.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

EXEC = Path("state/hl_core_exec")
MAINNET = "https://api.hyperliquid.xyz/info"
TESTNET = "https://api.hyperliquid-testnet.xyz/info"
TRANSFER = 0.10              # as hl_scoreboard: a cycle's equity change past this is a deposit, not a return
SPOT = "HYPE"                # the hedge's spot leg is HYPE, valued at the perp's mainnet price
OUT = "gap.json"
FUNDING_LOG = "funding.jsonl"  # the account's userFunding rows, if the runner keeps them (testnet/funding.jsonl)
PAPER_BP = 6.5               # PaperVenue (apex/desk/execution.py): taker 4.5 + slippage 2.0 bp, charged on shadow legs and on the paper book
SPOT_BP = 9.0                # PaperSpot (apex/live/hl_core_exec.py)
JOURNAL_LAG = pd.Timedelta(seconds=1)    # a journal's orders go out after its cycle has read the equity it records
MARK_REACH = pd.Timedelta(minutes=15)    # a fill takes its cycle's recorded mainnet mark when the cycle ran this close before it
MATCH = 0.95                 # share of the account's funding rows whose size must agree with the fill logs before the account is trusted


def _lines(path: Path) -> List[dict]:
    if not Path(path).exists():
        return []
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _utc(t) -> pd.Timestamp:
    if isinstance(t, (int, float, np.integer, np.floating)) and not isinstance(t, bool):
        return pd.Timestamp(int(t), unit="ms")
    t = pd.Timestamp(t)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def _ms(t: pd.Timestamp) -> int:
    return int(pd.Timestamp(t).tz_localize("UTC").timestamp() * 1000)


def _num(x) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def equity_series(journal: Iterable[dict]) -> pd.Series:
    rows = [(_utc(j["ran"]), float(j["equity"])) for j in journal if j.get("equity") and j.get("ran")]
    return pd.Series(dict(rows)).sort_index() if rows else pd.Series(dtype=float)


def journal_return(eq: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[float, int]:
    """(return between the cycles inside the span, transfers left out)."""
    eq = eq[(eq.index >= start) & (eq.index <= end)]
    level, moved = 1.0, 0
    for a, b in zip(eq.values, eq.values[1:]):
        if abs(b / a - 1) > TRANSFER:
            moved += 1
            continue
        level *= b / a
    return level - 1, moved


def opening_transfers(eq: pd.Series) -> int:
    """How many cycles at the start of the journal sit before a deposit: the window starts after the last of them."""
    k = 0
    while k + 1 < len(eq) and abs(eq.iloc[k + 1] / eq.iloc[k] - 1) > TRANSFER:
        k += 1
    return k


def journal_fills(journal: Iterable[dict]) -> pd.DataFrame:
    """The paper runner's trades from its journal: one row per filled order, and the hedge's spot orders as SPOT.
    t is the cycle's time plus JOURNAL_LAG, since the orders go out after the equity is read. px is the fill price (none for spot)."""
    rows = []
    for j in journal:
        if not j.get("ran"):
            continue
        t = _utc(j["ran"]) + JOURNAL_LAG
        side = {o["coin"]: o["side"] for o in j.get("orders") or []}
        for f in j.get("fills") or []:
            q = f.get("filled_qty") or 0.0
            if f.get("ok") and q and f["coin"] in side:
                px = float(f["avg_px"]) if _num(f.get("avg_px")) else np.nan
                rows.append((t, f["coin"], side[f["coin"]] * q, "paper", px, np.nan))
        for s in j.get("spot_orders") or []:
            if s.get("ok") and s.get("qty"):
                rows.append((t, "spot:" + SPOT, s["side"] * s["qty"], "paper", np.nan, np.nan))
    return pd.DataFrame(rows, columns=["t", "coin", "qty", "kind", "px", "mid"])


def log_fills(real: Iterable[dict], shadow: Iterable[dict]) -> pd.DataFrame:
    """The testnet copy's trades from its two fill logs. kind is 'real' for a testnet fill and 'shadow' for a leg kept on paper.
    px is the fill price and mid the decision mid it was sent against."""
    rows = []
    for kind, recs in (("real", real), ("shadow", shadow)):
        for r in recs:
            q = r.get("filled") or 0.0
            if r.get("ok") and q:
                coin = "spot:" + SPOT if r.get("kind") == "spot" else r["coin"]
                px = float(r["avg_px"]) if _num(r.get("avg_px")) else np.nan
                mid = float(r["mid"]) if _num(r.get("mid")) else np.nan
                rows.append((_utc(r["t"]), coin, r["side"] * q, kind, px, mid))
    return pd.DataFrame(rows, columns=["t", "coin", "qty", "kind", "px", "mid"])


def journal_marks(journal: Iterable[dict]) -> Dict[str, Dict[pd.Timestamp, Dict[str, float]]]:
    """Marks a cycle recorded, {"testnet": {t: {coin: px}}, "mainnet": {...}}, from a journal field "marks": {"testnet": {...}, "mainnet": {...}}.
    They stand at the cycle's time, where the equity the cycle records was read: the runner takes them from reads made during the cycle,
    a minute or so later at most, and that drift is far smaller than the gap between a testnet mark and its last trade. The field's own
    "t" is used only for a line with no time. Empty while no cycle records them."""
    out: Dict[str, Dict[pd.Timestamp, Dict[str, float]]] = {"testnet": {}, "mainnet": {}}
    for j in journal:
        m = j.get("marks")
        if not isinstance(m, dict) or not (m.get("t") or j.get("ran")):
            continue
        try:
            t = _utc(j.get("ran") or m["t"])
        except (ValueError, TypeError):
            continue
        for side in out:
            v = m.get(side)
            if isinstance(v, dict):
                px = {c: float(p) for c, p in v.items() if _num(p) and float(p) > 0}
                if px:
                    out[side][t] = px
    return out


def costs(real: Iterable[dict]) -> Tuple[float, float, float]:
    """(fees, slippage, notional) in dollars over the real testnet fills. Slippage is against the decision mid, from the fill price when
    both are logged, else from the logged slippage_bp."""
    fee = slip = ntl = 0.0
    for r in real:
        if r.get("ok") and r.get("filled") and r.get("avg_px"):
            n = abs(r["filled"] * r["avg_px"])
            ntl += n
            fee += r.get("fee") or 0.0
            if _num(r.get("mid")) and r.get("side") in (1, -1):
                slip += r["side"] * r["filled"] * (r["avg_px"] - float(r["mid"]))
            else:
                slip += n * (r.get("slippage_bp") or 0.0) / 1e4
    return fee, slip, ntl


def positions(fills: pd.DataFrame, hours: pd.DatetimeIndex) -> pd.DataFrame:
    """Units held at each of the given times: every fill up to then."""
    if not len(fills):
        return pd.DataFrame(0.0, index=hours, columns=[])
    out = {}
    for c, f in fills.groupby("coin"):
        f = f.sort_values("t")
        k = np.searchsorted(f["t"].values, hours.values, side="right")
        cum = np.concatenate([[0.0], np.cumsum(f["qty"].values)])
        out[c] = cum[k]
    return pd.DataFrame(out, index=hours)


def leg_pnl(fills: pd.DataFrame, px: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, entry: str = "px") -> Tuple[pd.Series, int]:
    """(each coin's dollar gain over [start, end], fills valued without their own price).

    A coin's priced points are the times in px with a price for it. Units held at each point (every fill up to it) earn the change to the
    next point; a fill inside the window earns from its own price (column `entry`) to the first point at or after it. So a fill at :20 is
    not moved to the next whole hour, and the two edges are the window's own. A coin with no price reads as NaN. A fill with no entry
    price is valued from its next point, and counted."""
    out, missing = {}, 0
    for c, f in fills.groupby("coin"):
        key = _price_key(c)
        s = px[key].dropna() if key in px.columns else pd.Series(dtype=float)
        s = s[(s.index >= start) & (s.index <= end)]
        if len(s) < 2 or s.index[0] != start or s.index[-1] != end:
            out[c] = np.nan
            continue
        g, p = s.index.values, s.values
        before = float(f.loc[f["t"] < start, "qty"].sum())
        win = f[(f["t"] >= start) & (f["t"] <= end)]
        j = np.searchsorted(g, win["t"].values, side="left")
        add = np.zeros(len(g))
        np.add.at(add, j, win["qty"].values)
        q = before + np.cumsum(add)
        gain = float(np.sum(q[:-1] * np.diff(p)))
        e = win[entry].values.astype(float)
        bad = ~np.isfinite(e)
        missing += int(bad.sum())
        e = np.where(bad, p[j], e)
        gain += float(np.sum(win["qty"].values * (p[j] - e)))
        out[c] = gain
    return pd.Series(out, dtype=float), missing


def modelled_funding(fills: pd.DataFrame, rates: Dict[str, pd.Series], px: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[float, List[str]]:
    """(dollars received over (start, end] at the given hourly rates, coins held with no rates). A long pays a positive rate."""
    total, unrated = 0.0, []
    for c, f in fills.groupby("coin"):
        if c.startswith("spot:"):
            continue
        r = rates.get(c)
        if r is None or not len(r):
            if f["qty"].sum() != 0 or len(f[(f["t"] >= start) & (f["t"] <= end)]):
                unrated.append(c)
            continue
        r = r[(r.index > start) & (r.index <= end)]
        if not len(r):
            continue
        q = positions(f, pd.DatetimeIndex(r.index))[c].values
        s = px[c].dropna() if c in px.columns else pd.Series(dtype=float)
        if not len(s):
            unrated.append(c)
            continue
        p = s.reindex(s.index.union(r.index)).ffill().bfill().reindex(r.index).values
        total -= float(np.sum(q * p * r.values))
    return total, sorted(unrated)


def _price_key(coin: str) -> str:
    return coin.split(":", 1)[1] if coin.startswith("spot:") else coin


def _poster(post: Optional[Callable]) -> Callable:
    if post is None:
        from .. import http_keepalive
        post = http_keepalive.post                             # requests.post on a kept-alive connection: the same reads, without a handshake each
    return post


def _ask(post: Callable, url: str, body: dict, pause: float):
    """One public read. A throttled read (HTTP 429) waits and is asked again, twice; any other failure is the caller's to skip."""
    for k in range(3):
        time.sleep(pause if k == 0 else 5.0 * k)
        r = post(url, json=body, timeout=30)
        if getattr(r, "status_code", 200) == 429 and k < 2:
            continue
        r.raise_for_status()
        return r.json()


def fetch_closes(coins: Iterable[str], start: pd.Timestamp, end: pd.Timestamp, url: str = MAINNET, post: Optional[Callable] = None, pause: float = 0.6) -> pd.DataFrame:
    """Hourly prices at each hour's start, from public candles (the close of the candle before). A coin the venue does not answer for is left out."""
    post = _poster(post)
    out = {}
    for c in sorted(set(coins)):
        body = {"type": "candleSnapshot", "req": {"coin": c, "interval": "1h", "startTime": _ms(start - pd.Timedelta(hours=2)), "endTime": _ms(end + pd.Timedelta(hours=1))}}
        try:
            rows = _ask(post, url, body, pause)
        except Exception:                                      # one coin the venue will not answer for must not stop the others
            continue
        if rows:
            out[c] = pd.Series({pd.Timestamp(x["t"], unit="ms") + pd.Timedelta(hours=1): float(x["c"]) for x in rows})
    return pd.DataFrame(out)


def fetch_minutes(wants: Dict[str, Iterable[pd.Timestamp]], url: str = MAINNET, post: Optional[Callable] = None, pause: float = 0.6) -> Dict[str, Dict[pd.Timestamp, float]]:
    """The price at each wanted time, {coin: {t: px}}, from public 1-minute candles: the open of the minute holding t, or the close of the
    last minute before it in the same hour that traded. One read per coin and hour wanted. A time with no trade in its hour is left out."""
    post = _poster(post)
    out: Dict[str, Dict[pd.Timestamp, float]] = {}
    for c in sorted(wants):
        ts = sorted(set(wants[c]))
        got: Dict[pd.Timestamp, float] = {}
        for h in sorted({t.floor("h") for t in ts}):
            body = {"type": "candleSnapshot", "req": {"coin": c, "interval": "1m", "startTime": _ms(h), "endTime": _ms(h + pd.Timedelta(hours=1))}}
            try:
                rows = _ask(post, url, body, pause)
            except Exception:
                continue
            if not rows:
                continue
            bars = sorted((pd.Timestamp(x["t"], unit="ms"), float(x["o"]), float(x["c"])) for x in rows)
            at = [b[0] for b in bars]
            for t in ts:
                if t.floor("h") != h:
                    continue
                i = int(np.searchsorted(np.array(at, dtype="datetime64[ns]"), np.datetime64(t), side="right")) - 1
                if i >= 0:
                    got[t] = bars[i][1] if bars[i][0] == t.floor("min") else bars[i][2]
        if got:
            out[c] = got
    return out


def fetch_funding(coins: Iterable[str], start: pd.Timestamp, end: pd.Timestamp, url: str = MAINNET, post: Optional[Callable] = None, pause: float = 0.6) -> Dict[str, pd.Series]:
    """Each coin's hourly funding rates over the span, {coin: rate by hour}, from public fundingHistory. A coin with none is left out."""
    post = _poster(post)
    out = {}
    for c in sorted(set(coins)):
        rows, s = [], _ms(start)
        try:
            while True:
                got = _ask(post, url, {"type": "fundingHistory", "coin": c, "startTime": s, "endTime": _ms(end)}, pause) or []
                rows += got
                if len(got) < 500:
                    break
                s = max(int(x["time"]) for x in got) + 1
        except Exception:
            pass
        if rows:
            out[c] = pd.Series({pd.Timestamp(int(x["time"]), unit="ms").round("h"): float(x["fundingRate"]) for x in rows}).sort_index()
    return out


def fetch_user_funding(address: str, start: pd.Timestamp, end: pd.Timestamp, url: str = TESTNET, post: Optional[Callable] = None, pause: float = 0.6) -> List[dict]:
    """The account's own funding rows over the span, from the public userFunding read. Raises when the venue will not answer."""
    post = _poster(post)
    rows, s = [], _ms(start)
    while True:
        got = _ask(post, url, {"type": "userFunding", "user": address, "startTime": s, "endTime": _ms(end)}, pause) or []
        rows += got
        if len(got) < 500:
            break
        s = max(int(x["time"]) for x in got) + 1
    return rows


def funding_rows(raw: Iterable[dict]) -> List[Tuple[pd.Timestamp, str, float, float]]:
    """(time, coin, usdc, size held) from userFunding rows, nested under "delta" as the venue sends them or flat."""
    out = []
    for x in raw:
        d = x.get("delta") if isinstance(x.get("delta"), dict) else x
        try:
            out.append((_utc(x.get("time", x.get("t"))), str(d["coin"]), float(d["usdc"]), float(d.get("szi", "nan"))))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def known_address(exec_dir: Path) -> Tuple[Optional[str], str]:
    """The testnet account's public address, from the testnet check's log beside the runners' state. Never from keys or the environment."""
    p = Path(exec_dir).parent / "testnet_check" / "log.jsonl"
    for r in _lines(p)[:1]:
        a = str(r.get("account") or "")
        if a.startswith("0x") and len(a) == 42:
            return a, str(p).replace("\\", "/")
    return None, ""


def account_funding(state: Path, real_f: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, user_funding: Optional[Callable],
                    address: Optional[str], exec_dir: Path) -> Tuple[Optional[float], str]:
    """(dollars the testnet account received in funding over (start, end], where that came from). None with the reason when it cannot be read.
    The rows are trusted only when the sizes they were paid on agree with the positions rebuilt from the fill logs."""
    rows = [r for r in funding_rows(_lines(state / "testnet" / FUNDING_LOG))]
    src = f"testnet/{FUNDING_LOG}"
    if not rows or min(r[0] for r in rows) > start + pd.Timedelta(hours=1):
        rows, src = [], ""
        where = "given"
        if not address:
            address, where = known_address(exec_dir)
        if not address:
            return None, f"no testnet/{FUNDING_LOG} and no known account address"
        if user_funding is None:
            return None, "no reader for the account's funding"
        try:
            rows = funding_rows(user_funding(address, start, end))
        except Exception as e:
            return None, f"the account's userFunding could not be read ({type(e).__name__})"
        src = "the account's public userFunding" + (f", address from {where}" if where != "given" else "")
    rows = [r for r in rows if start < r[0] <= end]
    held = len(real_f) and (positions(real_f, pd.DatetimeIndex([start, end])).abs().to_numpy().sum() > 0 or len(real_f[(real_f["t"] >= start) & (real_f["t"] <= end)]))
    if not rows:
        return (0.0, src + ", no rows: nothing held") if not held else (None, src + " returned no rows over the window")
    sized = [r for r in rows if math.isfinite(r[3])]
    if sized and len(real_f):
        pos = positions(real_f, pd.DatetimeIndex(sorted({r[0] for r in sized})))
        ok = sum(abs((pos[r[1]].get(r[0], 0.0) if r[1] in pos.columns else 0.0) - r[3]) <= 1e-6 * max(1.0, abs(r[3])) for r in sized)
        if ok < MATCH * len(sized):
            return None, f"{src}: only {ok} of {len(sized)} rows match the positions in the fill logs, so it is not this copy's account"
        src += f", {ok}/{len(sized)} rows match the fill logs"
    return float(sum(r[2] for r in rows)), src


def price_grid(coins: Iterable[str], grid: pd.DatetimeIndex, hourly: pd.DataFrame, minute: Dict[str, Dict[pd.Timestamp, float]],
               marks: Dict[pd.Timestamp, Dict[str, float]]) -> Tuple[pd.DataFrame, int]:
    """(prices on the grid, edge prices that had to be taken from the nearest point). A cycle's recorded marks win, then 1-minute candles,
    then the hourly closes. A coin with no price inside the window stays missing at that point; one missing at an edge takes the nearest."""
    cols = sorted(set(coins))
    px = (hourly.reindex(index=grid, columns=cols).astype(float) if len(hourly) and len(hourly.columns)
          else pd.DataFrame(np.nan, index=grid, columns=cols, dtype=float))
    for c, d in minute.items():
        if c in px.columns:
            for t, p in d.items():
                if t in px.index and not np.isfinite(px.at[t, c]):
                    px.at[t, c] = p
    for t, d in marks.items():
        if t in px.index:
            for c, p in d.items():
                if c in px.columns:
                    px.at[t, c] = p
    filled = 0
    for c in px.columns:
        s = px[c]
        if not s.notna().any():
            continue
        near = s.ffill().bfill()
        for t in (grid[0], grid[-1]):
            if not np.isfinite(s[t]):
                filled += 1
                px.at[t, c] = near[t]
    return px, filled


def gap(runner: str = "stack_max", exec_dir: Path = EXEC, closes: Callable = fetch_closes, minutes: Callable = fetch_minutes,
        rates: Callable = fetch_funding, user_funding: Optional[Callable] = fetch_user_funding, address: Optional[str] = None) -> dict:
    state = Path(exec_dir) / runner
    t_j, p_j = _lines(state / "testnet" / "journal.jsonl"), _lines(state / "journal.jsonl")
    real, shadow = _lines(state / "testnet_fills.jsonl"), _lines(state / "testnet" / "shadow_fills.jsonl")
    t_eq, p_eq = equity_series(t_j), equity_series(p_j)
    if len(t_eq) < 2 or len(p_eq) < 1:
        return {"runner": runner, "status": "not enough cycles yet"}
    k0 = opening_transfers(t_eq)
    start, end = t_eq.index[k0], t_eq.index[-1]
    hours = pd.date_range(start.ceil("h"), end.floor("h"), freq="h")
    if len(hours) < 2:
        return {"runner": runner, "status": "not enough hourly marks yet"}
    hours = hours[(hours > start) & (hours < end)]
    t_f, p_f = log_fills(real, shadow), journal_fills(p_j)
    if not t_f["coin"].str.startswith("spot:").any():          # the hedge's spot leg is kept on paper and logged only in the journal
        spot = journal_fills(t_j)
        spot = spot[spot["coin"].str.startswith("spot:")].assign(kind="shadow")
        if len(spot):
            t_f = pd.concat([t_f, spot], ignore_index=True) if len(t_f) else spot.reset_index(drop=True)
    is_spot_t, is_spot_p = t_f["coin"].str.startswith("spot:"), p_f["coin"].str.startswith("spot:")
    real_f = t_f[t_f["kind"] == "real"]
    shadow_f = t_f[(t_f["kind"] == "shadow") & ~is_spot_t]
    spot_f = t_f[is_spot_t].copy()
    paper_perp, paper_spot = p_f[~is_spot_p], p_f[is_spot_p].copy()
    real_coins = sorted(set(real_f["coin"]))
    coins = sorted(set(t_f["coin"]) | set(p_f["coin"]))
    main_coins = sorted({_price_key(c) for c in coins})

    mk = journal_marks(t_j)
    in_window = lambda d: {t: v for t, v in d.items() if start <= t <= end}
    mk_main, mk_test = in_window(mk["mainnet"]), in_window(mk["testnet"])
    grid = pd.DatetimeIndex(sorted({start, end, *hours, *mk_main, *mk_test}))

    # minute prices wanted: each venue's legs at the two edges unless a cycle there recorded them; mainnet at each real fill's own minute
    # unless its cycle recorded a mainnet mark; HYPE at each spot order
    def edge_wants(cs, marks):
        return {c: [t for t in (start, end) if c not in marks.get(t, {})] for c in cs}
    main_wants, test_wants = edge_wants(main_coins, mk_main), edge_wants(real_coins, mk_test)
    cyc = sorted(mk_main)
    def cycle_mark(t, c):
        i = int(np.searchsorted(np.array(cyc, dtype="datetime64[ns]"), np.datetime64(t), side="right")) - 1 if cyc else -1
        return mk_main[cyc[i]].get(c) if i >= 0 and t - cyc[i] <= MARK_REACH else None
    real_win = real_f[(real_f["t"] >= start) & (real_f["t"] <= end)]
    for t, c in zip(real_win["t"], real_win["coin"]):
        if cycle_mark(t, c) is None:
            main_wants.setdefault(c, []).append(t)
    for df in (spot_f, paper_spot):
        for t in df.loc[(df["t"] >= start) & (df["t"] <= end), "t"]:
            if cycle_mark(t, SPOT) is None:
                main_wants.setdefault(SPOT, []).append(t)
    main_wants = {c: v for c, v in main_wants.items() if v}
    test_wants = {c: v for c, v in test_wants.items() if v}
    main_min = minutes(main_wants, MAINNET) if main_wants else {}
    test_min = minutes(test_wants, TESTNET) if test_wants else {}
    main_h = closes(main_coins, grid[0].floor("h"), grid[-1].ceil("h"), MAINNET)
    test_h = closes(real_coins, grid[0].floor("h"), grid[-1].ceil("h"), TESTNET) if real_coins else pd.DataFrame()
    main_px, holes_main = price_grid(main_coins, grid, main_h, main_min, mk_main)
    test_px, holes_test = price_grid(real_coins, grid, test_h, test_min, mk_test)

    def at_main(t, c):
        v = cycle_mark(t, c)
        return v if v is not None else main_min.get(c, {}).get(t, np.nan)
    real_f = real_f.assign(main=[at_main(t, c) if start <= t <= end else np.nan for t, c in zip(real_f["t"], real_f["coin"])])
    spot_f["px"] = [at_main(t, SPOT) for t in spot_f["t"]]
    paper_spot["px"] = [at_main(t, SPOT) for t in paper_spot["t"]]

    test_real, miss_mid = leg_pnl(real_f, test_px, start, end, "mid")      # testnet prices, entries at the decision mid
    main_real, miss_main = leg_pnl(real_f, main_px, start, end, "main")    # mainnet prices, entries at mainnet's own price that minute
    sh, miss_sh = leg_pnl(shadow_f, main_px, start, end, "px")
    sp, miss_sp = leg_pnl(spot_f, main_px, start, end, "px")
    pp, miss_pp = leg_pnl(paper_perp, main_px, start, end, "px")
    ps, miss_ps = leg_pnl(paper_spot, main_px, start, end, "px")
    priced = [c for c in test_real.index if np.isfinite(test_real[c]) and np.isfinite(main_real.get(c, np.nan))]

    def cost(df, bp, col="px"):
        w = df[(df["t"] >= start) & (df["t"] <= end)]
        return float(np.nansum(np.abs(w["qty"].values) * w[col].values.astype(float)) * bp * 1e-4)
    sh_cost, sp_cost = cost(shadow_f, PAPER_BP), cost(spot_f, SPOT_BP)
    pp_cost, ps_cost = cost(paper_perp, PAPER_BP), cost(paper_spot, SPOT_BP)

    rate = rates(sorted({c for c in coins if not c.startswith("spot:")}), start, end, MAINNET)
    f_sh, unrated_sh = modelled_funding(shadow_f, rate, main_px, start, end)
    f_pp, unrated_pp = modelled_funding(paper_perp, rate, main_px, start, end)
    f_real_main, _ = modelled_funding(real_f, rate, main_px, start, end)
    f_real, f_src = account_funding(state, real_f, start, end, user_funding, address, exec_dir)

    real_window = [r for r in real if r.get("t") and start <= _utc(r["t"]) <= end]
    skipped = [r for r in _lines(state / "testnet_skipped.jsonl") if r.get("t") and start <= _utc(r["t"]) <= end]
    fee, slip, ntl = costs(real_window)
    execution = {
        "filled_orders": sum(bool(r.get("ok") and r.get("filled")) for r in real_window),
        "minimum_rejections": sum(not r.get("ok") and "minimum" in str(r.get("error", "")).lower() for r in real_window),
        "no_book_rejections": sum(not r.get("ok") and "could not immediately match" in str(r.get("error", "")).lower() for r in real_window),
        "minimum_skips": len(skipped),
    }
    eq0 = float(t_eq[start])
    before = p_eq[p_eq.index <= start]
    p0_at = before.index[-1] if len(before) else p_eq.index[0]
    peq0 = float(p_eq[p0_at])
    r_test, moved = journal_return(t_eq, start, end)
    r_paper, _ = journal_return(p_eq, p0_at, end)
    s = lambda x: float(x[np.isfinite(x)].sum()) if len(x) else 0.0
    m_paper = (s(pp) + s(ps)) / peq0
    paper = {"price": m_paper, "costs": -(pp_cost + ps_cost) / peq0, "funding": f_pp / peq0}
    r_paper_model = sum(paper.values())
    tn_main = s(main_real[priced]) + s(sh) + s(sp)
    by_coin = pd.DataFrame({"testnet_prices": (test_real[priced] - main_real[priced]) / eq0,
                            "tracking": pd.concat([main_real[priced], sh, sp]).groupby(level=0).sum().reindex(coins).fillna(0.0) / eq0
                            - pd.concat([pp, ps]).groupby(level=0).sum().reindex(coins).fillna(0.0) / peq0}).fillna(0.0)
    parts = {"testnet_prices": s(test_real[priced] - main_real[priced]) / eq0,
             "tracking": tn_main / eq0 - (s(pp) + s(ps)) / peq0,
             "funding_testnet": (f_real / eq0) if f_real is not None else None,
             "funding_tracking": f_sh / eq0 - f_pp / peq0,
             "fees": -fee / eq0, "slippage": -slip / eq0,
             "paper_costs": -(sh_cost + sp_cost) / eq0 + (pp_cost + ps_cost) / peq0}
    gap_ = r_test - r_paper_model
    parts["rest"] = gap_ - sum(v for v in parts.values() if v is not None)
    unpriced = sorted({c for c in coins if _price_key(c) not in main_px.columns or not main_px[_price_key(c)].notna().any()}
                      | {c for c in real_coins if c not in priced})
    out = {"runner": runner, "status": "ok", "from": str(start), "to": str(end), "hours": round((end - start) / pd.Timedelta(hours=1), 1),"opening_cycles_skipped": k0,
           "testnet_return": r_test, "transfers_left_out": moved, "testnet_equity_from": eq0,
           "paper_return_journal": r_paper, "paper_journal_from": str(p0_at), "paper_journal_to": str(p_eq.index[p_eq.index <= end].max()),
           "paper_equity_from": peq0, "paper_price_gain_modelled": m_paper, "paper_return_modelled": r_paper_model, "paper_parts": paper,
           "gap_to_paper": gap_, "gap_to_paper_prices": r_test - m_paper, "parts": parts,
           "funding_source": f_src, "funding_testnet_at_mainnet_rates": f_real_main / eq0,
           "prices": {"cycles_with_marks": len(set(mk_main) | set(mk_test)), "edge_prices_filled": holes_main + holes_test,
                      "fills_without_entry_price": miss_mid + miss_main + miss_sh + miss_sp + miss_pp + miss_ps,
                      "testnet_edges": "recorded marks" if (start in mk_test and end in mk_test) else "1-minute trade candles (equity uses marks)"},
           "unrated": sorted(set(unrated_sh) | set(unrated_pp)),
           "execution": execution, "real_legs": len(real_coins), "shadow_legs": len(set(t_f.loc[t_f["kind"] == "shadow", "coin"])), "fill_notional": ntl, "unpriced": unpriced,
           "testnet_price_worst": by_coin["testnet_prices"].sort_values().head(6).round(5).to_dict(), "testnet_price_best": by_coin["testnet_prices"].sort_values().tail(4).round(5).to_dict(),
           "tracking_worst": by_coin["tracking"].sort_values().head(6).round(5).to_dict(), "tracking_best": by_coin["tracking"].sort_values().tail(4).round(5).to_dict()}
    (state / "testnet").mkdir(parents=True, exist_ok=True)
    (state / "testnet" / OUT).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


def _pc(v) -> str:
    return "unavailable" if v is None else f"{v:+.2%}"


def lines(g: dict) -> List[str]:
    if g.get("status") != "ok":
        return [f"Testnet gap, {g.get('runner')}: {g.get('status')}"]
    if "gap_to_paper" not in g:                                 # a report saved before the split was made exact
        p = g["parts"]
        return [f"Testnet gap, {g['runner']}: {g['from'][:16]} to {g['to'][:16]} UTC (old format, rerun python -m apex.live.testnet_gap): gap {g['gap_to_paper_prices']:+.2%} = "
                + ", ".join(f"{k} {v:+.2%}" for k, v in p.items())] + ([execution_line(g)] if execution_line(g) else [])
    p, pp = g["parts"], g["paper_parts"]
    fmt = lambda d: ", ".join(f"{k} {v:+.2%}" for k, v in d.items())
    moved = f", {g['opening_cycles_skipped']} opening cycle before the deposit left out" if g.get("opening_cycles_skipped") else ""
    pr = g["prices"]
    above = (p["funding_testnet"] - g["funding_testnet_at_mainnet_rates"]) if p["funding_testnet"] is not None else None
    out = [f"Testnet gap, {g['runner']}: {g['from'][:16]} to {g['to'][:16]} UTC, {g['hours']} hours{moved}",
           f"  testnet copy {g['testnet_return']:+.2%} (journal equity, {g['transfers_left_out']} transfer left out); paper book over the identical span {g['paper_return_modelled']:+.2%} "
           f"modelled (price {pp['price']:+.2%}, costs {pp['costs']:+.2%}, funding {pp['funding']:+.2%}; its journal {g['paper_return_journal']:+.2%}, cycles {g['paper_journal_from'][:16]} to {g['paper_journal_to'][:16]})",
           f"  gap {g['gap_to_paper']:+.2%} =",
           f"    testnet prices    {p['testnet_prices']:+.2%}   testnet's own prices against mainnet, on the {g['real_legs']} legs really held there, each fill from its own price",
           f"    tracking          {p['tracking']:+.2%}   held against the paper book at mainnet prices: orders under $10, markets with no book, schedule, rounding",
           f"    funding, testnet  {_pc(p['funding_testnet'])}   " + (f"the account's own, of which {above:+.2%} above mainnet's rates ({g['funding_source']})" if above is not None else g["funding_source"]),
           f"    funding, tracking {p['funding_tracking']:+.2%}   the shadow legs' funding less the paper book's, at mainnet's rates",
           f"    fees              {p['fees']:+.2%}",
           f"    slippage          {p['slippage']:+.2%}   on ${g['fill_notional']:,.0f} of real fills, against the decision mid",
           f"    paper costs       {p['paper_costs']:+.2%}   the paper venue's {PAPER_BP:g}/{SPOT_BP:g} bp on shadow and spot legs, less the paper book's own",
           f"    rest              {p['rest']:+.2%}   testnet edges priced from {pr['testnet_edges']}, the shadow venue's own funding accrual, transfers inside the window"
           + (", and the testnet's funding, which could not be read" if p["funding_testnet"] is None else ""),
           f"  testnet prices, worst: {fmt(g['testnet_price_worst'])}", f"  testnet prices, best: {fmt(g['testnet_price_best'])}",
           f"  tracking, worst: {fmt(g['tracking_worst'])}", f"  tracking, best: {fmt(g['tracking_best'])}"]
    if pr.get("cycles_with_marks") or pr.get("edge_prices_filled") or pr.get("fills_without_entry_price"):
        out.append(f"  prices: {pr['cycles_with_marks']} cycles with recorded marks; {pr['edge_prices_filled']} edge prices taken from the nearest hour; "
                   f"{pr['fills_without_entry_price']} fills without an entry price")
    if g["unpriced"]:
        out.append(f"  no price found, left out: {', '.join(g['unpriced'])}")
    if g.get("unrated"):
        out.append(f"  no funding rates found, left out: {', '.join(g['unrated'])}")
    out += [execution_line(g)] if execution_line(g) else []
    return out


def execution_line(g: dict) -> str:
    e = g.get("execution")
    if not e:
        return ""
    return (f"  execution: {e['filled_orders']} filled; {e['minimum_rejections']} minimum rejections; "
            f"{e['minimum_skips']} skipped below minimum; {e['no_book_rejections']} no-book rejections")


STACK_RUNNERS = ("stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all", "stack_best", "stack_dyn", "stack_combo", "stack_core")    # as stack_testnet.RUNNERS


def live_runner(exec_dir: Path = EXEC, default: str = "stack_max") -> str:
    """The runner the testnet copy runs now: the one whose testnet status was written last and was not handed over to another
    (stack_testnet.handover). stack_max_1k's copy is compared with its own paper twin, stack_max_1k, which is in the same folder."""
    best, at = default, None
    for n in STACK_RUNNERS:
        p = Path(exec_dir) / n / "testnet" / "testnet_status.json"
        try:
            st = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            t = _utc(st["ran"]) if st.get("ran") and st.get("status") != "handed_over" else None
        except (ValueError, KeyError, TypeError):
            t = None
        if t is not None and (at is None or t > at):
            best, at = n, t
    return best


def saved(runner: str = "stack_max", exec_dir: Path = EXEC) -> dict:
    """The last computed split, or {} until the gap has been run once."""
    p = Path(exec_dir) / runner / "testnet" / OUT
    if not p.exists():
        return {}
    try:
        g = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return g if g.get("status") == "ok" else {}


def same_span_line(g: dict) -> str:
    """The testnet copy against its paper runner over the identical hours, from a saved split."""
    if not g or "gap_to_paper" not in g:
        return ""
    return (f"  same span {g['from'][:16]} to {g['to'][:16]} UTC: testnet copy {g['testnet_return']:+.2%}, {g['runner']} paper {g['paper_return_modelled']:+.2%} "
            f"(modelled over those hours), gap {g['gap_to_paper']:+.2%}")


def status_line(runner: str = "stack_max", exec_dir: Path = EXEC) -> str:
    """The last computed split, for the status board. Empty until the gap has been run once."""
    g = saved(runner, exec_dir)
    if not g:
        return ""
    q = g["parts"]
    if "gap_to_paper" not in g:
        return (f"  testnet against paper, to {g['to'][:13]}h: gap {g['gap_to_paper_prices']:+.2%} = testnet prices {q['testnet_prices']:+.2%}, tracking {q['tracking']:+.2%}, "
                f"fees and slippage {q['fees'] + q['slippage']:+.2%}, rest {q['rest']:+.2%} (old format; python -m apex.live.testnet_gap)")
    return (f"  testnet against paper, same span to {g['to'][:13]}h: testnet {g['testnet_return']:+.2%}, paper {g['paper_return_modelled']:+.2%}, gap {g['gap_to_paper']:+.2%} = "
            f"testnet prices {q['testnet_prices']:+.2%}, tracking {q['tracking']:+.2%}, funding testnet {_pc(q['funding_testnet'])}, funding tracking {q['funding_tracking']:+.2%}, "
            f"fees and slippage {q['fees'] + q['slippage']:+.2%}, paper costs {q['paper_costs']:+.2%}, rest {q['rest']:+.2%} (python -m apex.live.testnet_gap)")


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("--runner", default=None, help="the runner whose copy to measure (default: the one the copy runs now, see live_runner)")
    a.add_argument("--address", default=None, help="the testnet account's public address, for its funding")
    x = a.parse_args()
    print("\n".join(lines(gap(x.runner or live_runner(), address=x.address))))
