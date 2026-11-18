"""The trading desk: live trades, open and closed positions, P&L and win rates (HL_EDGE section 84). Read only.

Three sources, each the most direct one there is:
- the live account (Hyperliquid testnet today, mainnet once armed): its own fills from Hyperliquid's public info endpoint,
  with the exchange's closed P&L and fee on every fill, and its open positions with entry and unrealised P&L;
- each paper book: rebuilt from the fills in its journal at average cost. The rebuilt holdings match each book's paper
  venue exactly (checked 2026-11-16 on stack, stack_max and stack_combo). Funding and fees are not in these per-trade
  figures; they are in the book's equity;
- each strategy scored forward: its daily net returns, so its win rate is the share of days that made money.

A closed position is a position that went back to zero (or flipped). Its P&L is everything realised on it from the
fill that opened it to the fill that closed it.
"""
from __future__ import annotations

import calendar
import json
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import data as D

EPS_USD = 1.0          # a position worth less than this is closed
RAW: Dict[tuple, tuple] = {}   # (address, testnet) -> (fills, funding), for the accounting export
# The owner (2026-11-16): the testnet win rate counts from yesterday, 15 November, midnight in Bali (UTC+8). Earlier fills were
# other runners' and set-up passes. state/app/desk.json {"testnet_since": "..."} moves it; mainnet counts from its first fill.
TESTNET_SINCE = "2026-11-14T16:00:00Z"


def track_since(testnet: bool) -> Optional[str]:
    if not testnet:
        return None
    v = D.jload(D.APP / "desk.json").get("testnet_since")
    return str(v) if v else TESTNET_SINCE


def track_marks(testnet: bool) -> Dict[str, tuple]:
    """The positions the account held when the owner reset the count, each with its mark then: {coin: (signed qty, mark)}. From the
    reset on, a position held across it is counted as if opened at that mark, so P&L, win rate and P&L by market start fresh."""
    if not testnet:
        return {}
    out = {}
    for c, v in (D.jload(D.APP / "desk.json").get("testnet_baseline_positions") or {}).items():
        try:
            q, m = float(v[0]), float(v[1])
            if q and m > 0:
                out[c] = (q, m)
        except (TypeError, ValueError, IndexError):
            continue
    return out


def track_base(testnet: bool) -> Optional[float]:
    """The account's equity at the tracking start, when the owner reset the count at a known balance (state/app/desk.json).
    With it, P&L since the reset is simply equity now less that balance less anything paid in since: the number the exchange shows."""
    if not testnet:
        return None
    return D.fnum(D.jload(D.APP / "desk.json").get("testnet_baseline_equity"))


def is_spot(coin) -> bool:
    """Hyperliquid names spot pairs '@107' or 'HYPE/USDC'; perps are plain tickers ('ETH', 'xyz:SP500')."""
    c = str(coin or "")
    return c.startswith("@") or "/" in c


# The account's equity, read from the exchange about once a minute while the app runs. The exchange's own history is too coarse for a
# period that began an hour ago (about one point an hour, with gaps), so the desk's P&L curve is drawn from these readings as well.
EQ_LOG = "equity_log.jsonl"
_EQ: Dict[str, list] = {}


def equity_log(key: str) -> List[list]:
    if key not in _EQ:
        rows = []
        for ln in D.tail_lines(D.APP / EQ_LOG, 20000):
            try:
                j = json.loads(ln)
                if j.get("k") == key:
                    rows.append([int(j["t"]), float(j["eq"])])
            except Exception:
                continue
        _EQ[key] = sorted(rows)
    return _EQ[key]


def log_equity(key: str, t_ms: int, eq: Optional[float], every_ms: int = 60_000) -> None:
    if not eq:
        return
    rows = equity_log(key)
    if rows and t_ms - rows[-1][0] < every_ms:
        return
    rows.append([t_ms, float(eq)])
    try:
        with open(D.APP / EQ_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"k": key, "t": t_ms, "eq": round(float(eq), 6)}) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------------------------------------ shared arithmetic
def stats(closed: List[dict]) -> dict:
    pnl = [c["pnl"] for c in closed]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    gw, gl = sum(wins), -sum(losses)
    return {"closed": len(pnl), "wins": len(wins), "losses": len(losses),
            "win_rate": (len(wins) / len(pnl)) if pnl else None, "realized": sum(pnl),
            "avg_win": (gw / len(wins)) if wins else None, "avg_loss": (-gl / len(losses)) if losses else None,
            "profit_factor": (gw / gl) if gl > 0 else (None if not wins else float("inf")),
            "best": max(pnl) if pnl else None, "worst": min(pnl) if pnl else None}


class Ledger:
    """Average-cost position keeping, one coin at a time; emits a closed position each time one returns to zero or flips."""

    def __init__(self, book: str):
        self.book, self.pos, self.closed = book, {}, []

    def fill(self, t: str, coin: str, side: int, qty: float, px: float) -> None:
        if qty <= 0 or px <= 0:
            return
        p = self.pos.get(coin)
        signed = side * qty
        if p is None or abs(p["q"]) * px < EPS_USD:
            self.pos[coin] = {"q": signed, "avg": px, "opened": t, "realized": 0.0, "peak": abs(signed), "exit_n": 0.0, "exit_q": 0.0}
            return
        if (p["q"] > 0) == (signed > 0):                      # adding
            nq = p["q"] + signed
            p["avg"] = (abs(p["q"]) * p["avg"] + qty * px) / abs(nq)
            p["q"] = nq
            p["peak"] = max(p["peak"], abs(nq))
            return
        close = min(qty, abs(p["q"]))                         # reducing
        sgn = 1 if p["q"] > 0 else -1
        p["realized"] += close * (px - p["avg"]) * sgn
        p["exit_n"] += close * px
        p["exit_q"] += close
        p["q"] -= sgn * close
        rest = qty - close
        if abs(p["q"]) * px < EPS_USD:
            notional = p["peak"] * p["avg"]
            self.closed.append({"book": self.book, "coin": coin, "side": "long" if sgn > 0 else "short", "opened": p["opened"], "closed": t,
                                "qty": p["peak"], "entry": p["avg"], "exit": p["exit_n"] / p["exit_q"] if p["exit_q"] else px,
                                "pnl": p["realized"], "ret": (p["realized"] / notional) if notional else None, "notional": notional})
            del self.pos[coin]
            if rest > 0:
                self.fill(t, coin, side, rest, px)

    def open_positions(self, marks: Dict[str, float]) -> List[dict]:
        out = []
        for c, p in self.pos.items():
            m = marks.get(c)
            out.append({"book": self.book, "coin": c, "side": "long" if p["q"] > 0 else "short", "qty": abs(p["q"]), "entry": p["avg"], "mark": m,
                        "value": abs(p["q"]) * (m or p["avg"]), "upnl": (p["q"] * (m - p["avg"])) if m else None, "opened": p["opened"]})
        return out


# ------------------------------------------------------------------------------------------------ paper books
def paper_book(name: str) -> dict:
    """One paper book's positions and closed trades, rebuilt from its journal. Cached until the journal changes."""
    d = D.runner_dir(name)
    jp = d / "journal.jsonl"

    def build():
        led, trades = Ledger(name), []
        try:
            with open(jp, encoding="utf-8") as f:
                for line in f:
                    try:
                        j = json.loads(line)
                    except ValueError:
                        continue
                    t = j.get("ran") or j.get("as_of")
                    for o, fl in zip(j.get("orders") or [], j.get("fills") or []):
                        if not fl.get("ok"):
                            continue
                        q, px = D.fnum(fl.get("filled_qty"), 0.0), D.fnum(fl.get("avg_px")) or D.fnum(o.get("mid"))
                        if not q or not px:
                            continue
                        led.fill(t, o["coin"], int(o["side"]), q, px)
                        trades.append({"t": t, "book": name, "coin": o["coin"], "side": "buy" if int(o["side"]) > 0 else "sell", "qty": q, "px": px,
                                       "usd": q * px, "reduce": bool(o.get("reduce_only"))})
        except OSError:
            pass
        venue = D.jload(d / "paper_venue.json")
        marks = {k: D.fnum(v) for k, v in (venue.get("px") or {}).items() if D.fnum(v)}
        opens = led.open_positions(marks)
        spot = D.jload(d / "paper_spot.json")                 # the HYPE hedge's spot leg: it offsets the short perp, so it belongs beside it
        sq, cash = D.fnum(spot.get("qty"), 0.0), D.fnum(spot.get("cash"), 0.0)
        if sq and sq * (marks.get("HYPE") or 0) >= EPS_USD:
            entry = -cash / sq if cash else None
            m = marks.get("HYPE")
            opens.append({"book": name, "coin": "HYPE spot", "side": "long", "qty": sq, "entry": entry, "mark": m, "value": sq * m,
                          "upnl": (sq * (m - entry)) if (m and entry) else None, "opened": None})
        return {"book": name, "open": opens, "closed": led.closed, "trades": trades[-200:], "stats": stats(led.closed),
                "upnl": sum(p["upnl"] or 0 for p in opens), "exposure": sum(p["value"] for p in opens), "equity": D.fnum(venue.get("equity"))}
    return D.CACHE.get(f"desk:{name}", 60, build, watch=[jp])


# ------------------------------------------------------------------------------------------------ the live accounts
def _info(body: dict, testnet: bool = True, timeout: float = 12):
    import urllib.request
    url = "https://api.hyperliquid-testnet.xyz/info" if testnet else "https://api.hyperliquid.xyz/info"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


_KEPT: Dict[tuple, dict] = {}          # (kind, address) -> {"rows": [...], "seen": set of keys}: what was already read
_OVERLAP_MS = 3_600_000               # re-read the last hour each time, so a record that arrived late is still picked up


def _paged(info, kind: str, addr: str, page: int, key, keep: bool = False) -> List[dict]:
    """Every record since the account began, a page at a time (fills come 2,000 to a page, funding 500).
    keep: remember what was read and fetch only from an hour before the newest record next time. The full history took over a
    minute to page through on the testnet account (thousands of hourly funding payments), so every refresh made the desk wait."""
    kept = (_KEPT.get((kind, addr)) or _kept_load(kind, addr, key)) if keep else None
    if kept and kept["rows"]:
        start = max(0, max(int(r.get("time") or 0) for r in kept["rows"]) - _OVERLAP_MS)
        out, seen = list(kept["rows"]), set(kept["seen"])
        for _ in range(40):
            batch = info({"type": kind, "user": addr, "startTime": start}) or []
            fresh = [b for b in batch if key(b) not in seen]
            for b in fresh:
                seen.add(key(b))
            out += fresh
            if len(batch) < page or not batch:
                break
            nxt = max(int(b.get("time") or 0) for b in batch)
            if nxt <= start:
                break
            start = nxt
        if len(out) != len(kept["rows"]) or (kind, addr) not in _KEPT:
            _kept_save(kind, addr, out)
        _KEPT[(kind, addr)] = {"rows": out, "seen": seen}
        return out
    out, seen, start = [], set(), 0
    for _ in range(40):
        batch = info({"type": kind, "user": addr, "startTime": start}) or []
        fresh = [b for b in batch if key(b) not in seen]
        for b in fresh:
            seen.add(key(b))
        out += fresh
        if len(batch) < page or not fresh:
            break
        start = max(int(b.get("time") or 0) for b in batch)
    if keep:
        _KEPT[(kind, addr)] = {"rows": out, "seen": seen}
        _kept_save(kind, addr, out)
    return out


def _kept_path(kind: str, addr: str) -> Path:
    return D.APP / "cache" / f"{kind}_{addr[-8:].lower()}.json"


def _kept_load(kind: str, addr: str, key) -> Optional[dict]:
    """What was read before the app last stopped: the first desk after a restart took 15-20 s to page the whole history again."""
    try:
        rows = json.loads(_kept_path(kind, addr).read_text(encoding="utf-8"))
        return {"rows": rows, "seen": {key(r) for r in rows}} if isinstance(rows, list) and rows else None
    except (OSError, ValueError, TypeError):
        return None


def _kept_save(kind: str, addr: str, rows: List[dict]) -> None:
    try:
        p = _kept_path(kind, addr)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _f(v, d=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def episodes(fills: List[dict], book: str, funding: Optional[List[dict]] = None, rebase: Optional[Dict[str, tuple]] = None,
             rebase_ms: int = 0) -> dict:
    """Positions from the exchange's own fills. Each fill states the position before it (startPosition), so a position is
    followed exactly from the fill that opens it to the fill that brings it back to zero, however many fills that takes.
    Its P&L is the exchange's closed P&L on those fills, less every fee paid on them, opening fees included, plus the funding it
    was paid while it was open: a carry position earns its keep in funding, not in price.
    rebase ({coin: (signed qty, mark)}) with rebase_ms: count from a reset instead. Only what happened from rebase_ms on is read; each
    position held then starts there as if opened at its mark, and every closing P&L is figured on average cost from those entries
    (the exchange's closed P&L is figured from the original entry, so it would carry gains and losses from before the reset)."""
    eps, closed, tiny = {}, [], 1e-9
    fresh = rebase is not None
    if fresh:
        t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rebase_ms / 1000))
        for c, (q, m) in rebase.items():
            eps[c] = {"book": book, "coin": c, "side": "long" if q > 0 else "short", "opened": t0, "in_n": abs(q) * m, "in_q": abs(q),
                      "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": 0.0, "funding": 0.0, "carried": True, "avg": m}
        fills = [x for x in fills if int(x.get("time") or 0) >= rebase_ms]
        funding = [x for x in (funding or []) if int(x.get("time") or 0) >= rebase_ms]
    events = [(int(x.get("time") or 0), 0, "f", x) for x in fills] + [(int(x.get("time") or 0), 1, "u", x) for x in (funding or [])]
    for ts, _, kind, f in sorted(events, key=lambda e: (e[0], e[1], int((e[3].get("tid") or 0)) if e[2] == "f" else 0)):
        if kind == "u":                                     # a funding payment goes to the position open in that coin
            dl = f.get("delta") or {}
            e = eps.get(dl.get("coin"))
            if e is not None:
                e["funding"] += _f(dl.get("usdc"))
            continue
        coin, sz, px, fee = f.get("coin"), _f(f.get("sz")), _f(f.get("px")), _f(f.get("fee"))
        sgn = 1 if f.get("side") == "B" else -1
        sp = _f(f.get("startPosition"))
        end = sp + sgn * sz
        t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(f.get("time") or 0) / 1000))
        e = eps.get(coin)
        if e is None or abs(sp) <= tiny:
            e = eps[coin] = {"book": book, "coin": coin, "side": "long" if (end if abs(end) > tiny else sgn) > 0 else "short", "opened": t,
                             "in_n": 0.0, "in_q": 0.0, "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": 0.0, "funding": 0.0, "carried": abs(sp) > tiny,
                             "avg": px}
        adding = abs(end) > abs(sp) + tiny and (sp == 0 or (sp > 0) == (end > 0))
        if adding:
            e["avg"] = (abs(sp) * e.get("avg", px) + sz * px) / abs(end) if abs(end) > tiny else px
            e["in_n"] += sz * px
            e["in_q"] += sz
            e["fees"] += fee
            continue
        part = min(sz, abs(sp)) if abs(sp) > tiny else sz
        share = part / sz if sz else 1.0
        e["out_n"] += part * px
        e["out_q"] += part
        e["pnl"] += part * (px - e.get("avg", px)) * (1 if sp > 0 else -1) if fresh else _f(f.get("closedPnl"))
        e["fees"] += fee * share
        if abs(end) <= tiny or (end > 0) != (sp > 0):
            net = e["pnl"] - e["fees"] + e["funding"]
            closed.append({"book": book, "coin": coin, "side": e["side"], "opened": e["opened"], "closed": t, "qty": e["in_q"] or e["out_q"],
                           "entry": (e["in_n"] / e["in_q"]) if e["in_q"] else None, "exit": (e["out_n"] / e["out_q"]) if e["out_q"] else None,
                           "gross": e["pnl"], "fees": e["fees"], "funding": e["funding"], "pnl": net, "notional": e["in_n"] or e["out_n"],
                           "ret": (net / e["in_n"]) if e["in_n"] else None, "carried_in": e["carried"]})
            del eps[coin]
            rest = sz - part
            if abs(end) > tiny and rest > tiny:                 # a flip: the rest opens the other side
                eps[coin] = {"book": book, "coin": coin, "side": "long" if end > 0 else "short", "opened": t, "in_n": rest * px, "in_q": rest,
                             "out_n": 0.0, "out_q": 0.0, "pnl": 0.0, "fees": fee * (1 - share), "funding": 0.0, "carried": False, "avg": px}
    return {"closed": closed, "open_episodes": eps}


def account_state(addr: str, testnet: bool, info) -> dict:
    """Perp positions and margin, plus spot balances: on mainnet every spot balance valued at mid (the HYPE hedge holds spot there, and
    spot is not in the perp account value); on testnet only dollar balances, because its spot wallet also holds faucet HYPE and test tokens
    the system never traded. Dollars sitting on the spot side are still the account's money."""
    ch = info({"type": "clearinghouseState", "user": addr}) or {}
    ms = ch.get("marginSummary") or {}
    pos = []
    for ap in ch.get("assetPositions") or []:
        p = ap.get("position") or {}
        q = _f(p.get("szi"))
        if not q:
            continue
        val = _f(p.get("positionValue"))
        pos.append({"coin": p.get("coin"), "side": "long" if q > 0 else "short", "qty": abs(q), "entry": _f(p.get("entryPx"), None),
                    "mark": (val / abs(q)) if q else None, "value": val, "upnl": _f(p.get("unrealizedPnl")),
                    "funding": _f(((p.get("cumFunding") or {}).get("sinceOpen"))), "liq": _f(p.get("liquidationPx"), None),
                    "lev": (p.get("leverage") or {}).get("value"), "margin": _f(p.get("marginUsed"))})
    spot_val, spot, usd_total, usd_hold, sp = 0.0, [], 0.0, 0.0, {}
    try:
        sp = info({"type": "spotClearinghouseState", "user": addr}) or {}
        for b in sp.get("balances") or []:
            if b.get("coin") in ("USDC", "USDT", "USDH"):
                usd_total += _f(b.get("total"))
                usd_hold += _f(b.get("hold"))
        mids = {} if testnet else (info({"type": "allMids"}) or {})
        for b in sp.get("balances") or []:
            tot = _f(b.get("total"))
            if not tot:
                continue
            coin = b.get("coin")
            if testnet and coin not in ("USDC", "USDT", "USDH"):   # testnet spot also holds faucet HYPE and test tokens the system never traded
                continue
            px = 1.0 if coin in ("USDC", "USDT", "USDH") else _f(mids.get(coin), 0.0)
            v = tot * px
            if v < 1.0:                                     # dust and unpriced tokens
                continue
            spot_val += v
            if coin not in ("USDC",):
                entry_n = _f(b.get("entryNtl"), 0.0)
                spot.append({"coin": f"{coin} spot", "side": "long", "qty": tot, "entry": (entry_n / tot) if tot and entry_n else None, "mark": px or None,
                             "value": v, "upnl": (v - entry_n) if entry_n else None, "funding": None})
    except Exception:
        pass
    perp = _f(ms.get("accountValue"))
    try:                                                    # unified account: the perp collateral is inside the spot dollars, so never add the two
        mode = str(info({"type": "userAbstraction", "user": addr})).strip('"')
    except Exception:
        mode = ""
    unified = mode == "unifiedAccount" and spot_val >= perp
    eq = spot_val if unified else perp + spot_val
    used = _f(ms.get("totalMarginUsed"))
    # What can still be put to work. Unified: the exchange holds the margin against the spot dollars, so free = dollars - hold.
    # Plain: the perp wallet's withdrawable. Either way it is the exchange's own figure, not equity minus margin worked out here.
    avail = max(0.0, usd_total - usd_hold) if unified else _f(ch.get("withdrawable"), None)
    return {"perp_value": perp, "spot_value": spot_val, "equity": eq, "mode": mode, "unified": unified,
            "positions": sorted(pos + spot, key=lambda r: -(r["value"] or 0)),
            "upnl": sum(p["upnl"] or 0 for p in pos + spot), "margin_used": used, "available": avail,
            "maintenance": _f(ch.get("crossMaintenanceMarginUsed"), None),
            "raw": {"mode": mode, "marginSummary": ms, "crossMarginSummary": ch.get("crossMarginSummary"), "withdrawable": ch.get("withdrawable"),
                    "crossMaintenanceMarginUsed": ch.get("crossMaintenanceMarginUsed"),
                    "spot_dollars": [b for b in sp.get("balances") or [] if b.get("coin") in ("USDC", "USDT", "USDH")],
                    "spot_keys": sorted(k for k in sp if k != "balances")}}


def pnl_curve(history: dict, prefix: str, since_ms: int, now_ms: int, equity: Optional[float], rebuilt: bool = False,
              readings: Optional[List[list]] = None, readings_from: int = 0) -> dict:
    """P&L since since_ms from the exchange's own history, starting at zero, and the account value along it.

    The exchange keeps a day, a week, a month and an all-time history, finer for the shorter ones. The finest one that reaches back to
    since_ms is used (a period that began an hour ago has no points in the weekly history, which is why today's P&L did not show).
    rebuilt: value = today's equity less the P&L made since each point, for accounts whose own value history cannot be used as it is
    (the testnet's perp-only history, a unified account, a deposit in the period)."""
    names = [prefix + n if not prefix else prefix + n[0].upper() + n[1:] for n in ("day", "week", "month", "allTime")]
    best = None
    for n in names:
        h = history.get(n) or {}
        pts = [p for p in h.get("pnl") or [] if h.get("from") is None or p[0] >= h["from"]]
        if len(pts) < 2:
            continue
        if readings and equity:
            # an equity reading as a point on this history: its last point is now, so P&L then = P&L now - (equity now - equity then).
            # Only readings taken since the last time money was paid in or out (readings_from), when equity moves with P&L alone.
            last = pts[-1][1]
            have = [p[0] for p in pts]
            add = [[t, last - (equity - e)] for t, e in readings
                   if readings_from <= t < pts[-1][0] and all(abs(t - x) > 45_000 for x in have[-40:])]
            pts = sorted(pts + add)
        best = (n, pts, h)
        if pts[0][0] <= since_ms + 900_000:                  # this history reaches back far enough
            break
    if not best:
        return {"pnl": [], "value": [], "total": None, "src": None}
    n, pts, h = best
    before = [p for p in pts if p[0] <= since_ms]
    after = [p for p in pts if p[0] > since_ms]
    if before and after:                                     # the level at since_ms, between the two points around it
        a, b = before[-1], after[0]
        base = a[1] + (b[1] - a[1]) * ((since_ms - a[0]) / (b[0] - a[0])) if b[0] > a[0] else a[1]
        out = [[since_ms, 0.0]] + [[t, v - base] for t, v in after]
    elif after:
        base = after[0][1]
        out = [[t, v - base] for t, v in after]
    else:                                                    # nothing after since_ms yet
        return {"pnl": [], "value": [], "total": None, "src": n}
    total = out[-1][1]
    if rebuilt and equity:
        value = [[t, equity - (total - v)] for t, v in out]
    else:
        vv = dict(h.get("value") or [])
        value = [[t, vv[t]] for t, _ in out if t in vv]
    return {"pnl": out, "value": value, "total": total, "src": n, "last": out[-1][0]}


DEPTH_BAND = 0.009        # the furthest an order that adds exposure may pay from the mid (stack_testnet.OPEN_SLIP_MAX)


def book_depth(coins: List[str], testnet: bool = True, band: float = DEPTH_BAND) -> Dict[str, dict]:
    """For each market: its spread and the dollars resting on each side within band of the mid, from the exchange's order book."""
    from concurrent.futures import ThreadPoolExecutor

    def one(c):
        try:
            bids, asks = _info({"type": "l2Book", "coin": c}, testnet, timeout=8)["levels"]
            if not bids or not asks:
                return c, {"error": "empty book"}
            bb, ba = float(bids[0]["px"]), float(asks[0]["px"])
            mid = (bb + ba) / 2
            usd = lambda side, d: sum(float(x["px"]) * float(x["sz"]) for x in side if (float(x["px"]) / mid - 1) * d <= band)
            return c, {"mid": mid, "spread_bp": (ba / bb - 1) * 1e4, "bid_usd": usd(bids, -1), "ask_usd": usd(asks, 1)}
        except Exception as e:
            return c, {"error": type(e).__name__}
    with ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one, list(coins)))


def size_limits(coins: List[str], testnet: bool = False) -> Dict[str, Optional[float]]:
    """For each market, the position value up to which its top leverage applies (the exchange refuses an order that would take a position
    past it until the leverage is lowered). None when the market has one tier, so no such limit. A market the answer lacks is left out."""
    meta = _info({"type": "meta"}, testnet, timeout=10)
    tables = {int(k): v for k, v in (meta.get("marginTables") or [])}
    out: Dict[str, Optional[float]] = {}
    want = set(coins)
    for u in meta.get("universe") or []:
        if u.get("name") not in want:
            continue
        tiers = sorted(float(t["lowerBound"]) for t in (tables.get(int(u.get("marginTableId", -1))) or {}).get("marginTiers") or [])
        out[u["name"]] = tiers[1] if len(tiers) > 1 else None
    return out


def liquidity() -> dict:
    """Each open position on the active account against what its market's book can take inside the band: how much of it could be
    closed in one order, and how much more could be added. Cached a minute."""
    def build():
        A = live_account()
        if not A.get("ok"):
            return {"ok": False, "error": A.get("error")}
        pos = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin"))]
        books = book_depth([p["coin"] for p in pos], True)
        gear = D.fnum(D.text(D.TESTNET / "gear.txt")) or 1.0
        rows = []
        for p in pos:
            b = books.get(p["coin"]) or {}
            long_ = p["side"] == "long"
            exit_usd, add_usd = (b.get("bid_usd"), b.get("ask_usd")) if long_ else (b.get("ask_usd"), b.get("bid_usd"))
            rows.append({"coin": p["coin"], "side": p["side"], "value": p["value"], "spread_bp": b.get("spread_bp"), "exit_usd": exit_usd, "add_usd": add_usd,
                         "exit_share": (min(1.0, exit_usd / p["value"]) if exit_usd is not None and p["value"] else None), "error": b.get("error")})
        ok = [r for r in rows if r["exit_usd"] is not None]
        tot = sum(r["value"] for r in ok)
        # the largest whole gear at which nine positions in ten (by value) could still be closed in one order inside the band
        fits = {}
        for g in (1, 2, 3, 4, 5):
            k = g / gear
            fits[g] = (sum(r["value"] for r in ok if r["value"] * k <= r["exit_usd"]) / tot) if tot else None
        return {"ok": True, "at": D.iso_now(), "band": DEPTH_BAND, "gear": gear, "rows": sorted(rows, key=lambda r: (r["exit_share"] if r["exit_share"] is not None else -1)),
                "covered": (sum(min(r["value"], r["exit_usd"]) for r in ok) / tot) if tot else None, "fits": fits,
                "median_spread_bp": (sorted(r["spread_bp"] for r in ok)[len(ok) // 2] if ok else None)}
    return D.CACHE.get("desk:liquidity", 60, build)


def testnet_markets() -> dict:
    """Every leg the running stack holds, on the account or simulated beside it, against the testnet market it trades (or would trade)
    on: is the market listed, does it take cross margin, what rests on its book, its price against mainnet's, and at which multiplier
    the leg would fit the book. Public reads. Cached two minutes."""
    def build():
        tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
        base = D.runner_dir(tn) / D.TESTNET_SUB
        gear = D.fnum(D.text(D.TESTNET / "gear.txt")) or 1.0
        A = live_account()
        if not A.get("ok"):
            return {"ok": False, "error": A.get("error")}
        try:
            meta = _info({"type": "meta"}, True, timeout=10)
            tmid = {k: float(v) for k, v in _info({"type": "allMids"}, True, timeout=10).items()}
            mmid = {k: float(v) for k, v in _info({"type": "allMids"}, False, timeout=10).items()}
        except Exception as e:
            return {"ok": False, "error": f"the exchange did not answer: {type(e).__name__}"}
        uni = {u["name"]: u for u in meta.get("universe") or [] if not u.get("isDelisted")}
        iso = {n for n, u in uni.items() if u.get("onlyIsolated") or u.get("marginMode") in ("strictIsolated", "noCross")}
        iso |= {c for c, m in (D.jload(D.EXEC / "margin_modes.json").get("markets") or {}).items()      # isolated-only on mainnet: the copy keeps
                if isinstance(m, dict) and m.get("mode") in ("strictIsolated", "noCross")}                   # those simulated as well
        marked = D.jload(base / "no_book.json")
        try:
            from apex.live.stack_testnet import READMIT_COVER as RC, READMIT_GAP as RG, READMIT_WAIT_H as RW
        except Exception:
            RC, RG, RW = 0.5, 0.05, 2.0
        sh = D.jload(base / "shadow" / "paper_venue.json")
        spx = sh.get("px") or {}
        legs = {}
        for p in A.get("open") or []:
            if "spot" in str(p.get("coin")):
                continue
            sgn = 1 if p["side"] == "long" else -1
            legs[p["coin"]] = {"coin": p["coin"], "where": "account", "side": p["side"], "usd_1x": abs(p["value"]) / gear, "held_usd": abs(p["value"]),
                               "qty": sgn * abs(float(p["qty"])), "mark": p.get("mark"), "upnl": p.get("upnl"), "lev": p.get("lev")}
        for c, q in (sh.get("qty") or {}).items():
            q = float(q)
            if not q or c in legs:
                continue
            legs[c] = {"coin": c, "where": "simulated", "side": "long" if q > 0 else "short", "usd_1x": abs(q) * float(spx.get(c) or mmid.get(c) or 0.0)}
        books = book_depth([c for c in legs if c in uni], True)
        now = time.time()
        for c, r in legs.items():
            b = books.get(c) or {}
            r.update(listed=c in uni, isolated=c in iso, bid_usd=b.get("bid_usd"), ask_usd=b.get("ask_usd"), spread_bp=b.get("spread_bp"),
                     testnet_px=tmid.get(c), mainnet_px=mmid.get(c))
            if r["testnet_px"] and r["mainnet_px"]:
                r["gap_bp"] = (r["testnet_px"] / r["mainnet_px"] - 1) * 1e4
            depth = min(b["bid_usd"], b["ask_usd"]) if b.get("bid_usd") is not None and b.get("ask_usd") is not None else None
            r["depth_usd"] = depth
            r["fits_gear"] = (min(5.0, depth / r["usd_1x"]) if depth is not None and r["usd_1x"] else None)      # the multiplier at which one order fills it
            if r["where"] == "account" and r.get("mark") and r["mainnet_px"]:                                      # what the testnet's own price adds to the open P&L
                r["price_effect"] = r["qty"] * (float(r["mark"]) - r["mainnet_px"])
            if r["where"] == "simulated":
                t = marked.get(c)
                age_h = None
                try:
                    age_h = (now - calendar.timegm(time.strptime(str(t)[:19], "%Y-%m-%dT%H:%M:%S"))) / 3600 if t else None
                except ValueError:
                    pass
                cover = depth / (r["usd_1x"] * gear) if depth is not None and r["usd_1x"] else None
                gap = abs(r.get("gap_bp") or 0.0) / 1e4
                r["why"] = ("the hedge, simulated by design" if c == "HYPE" else "not listed on the testnet" if c not in uni
                            else "isolated margin only: kept simulated" if c in iso
                            else "no orders on its testnet book" if depth is None or depth < 10
                            else "the testnet prices it more than 5% from mainnet" if gap > RG
                            else "an order of its found no one to trade with; read again within two hours" if age_h is not None and age_h < RW
                            else f"its book holds less than half the leg at {gear:g}x" if cover is None or cover < RC
                            else "returns to the account at the next hourly pass")
        # what trading on the testnet's books has cost since the count was reset: fees, and the distance of each fill from the mid it was sent at
        costs = {"notional": 0.0, "fees": 0.0, "slippage": 0.0, "fills": 0}
        since = str(track_since(True) or "")[:19]
        for f in D.tail_jsonl(D.runner_dir(tn) / "testnet_fills.jsonl", 5000):
            try:
                if not f.get("ok") or f.get("kind") != "perp" or str(f.get("t"))[:19] < since:
                    continue
                n = float(f["filled"]) * float(f["avg_px"])
                costs["notional"] += n
                costs["fees"] += float(f.get("fee") or 0.0)
                costs["slippage"] += float(f["filled"]) * (float(f["avg_px"]) - float(f["mid"])) * int(f["side"])
                costs["fills"] += 1
            except (KeyError, TypeError, ValueError):
                continue
        costs["slip_bp"] = costs["slippage"] / costs["notional"] * 1e4 if costs["notional"] else None
        rows = sorted(legs.values(), key=lambda r: -r["usd_1x"])
        real = [r for r in rows if r["where"] == "account"]
        sim = [r for r in rows if r["where"] == "simulated"]
        can = [r for r in rows if r["listed"] and not r["isolated"] and r["coin"] != "HYPE" and r["depth_usd"] is not None]
        by_gear = {}
        for g in (1, 2, 3, 5):
            fit = [r for r in can if r["usd_1x"] * g <= r["depth_usd"]]
            by_gear[g] = {"legs": len(fit), "usd": sum(r["usd_1x"] * g for r in fit)}
        why = {}
        for r in sim:
            why[r["why"]] = why.get(r["why"], 0.0) + r["usd_1x"]
        return {"ok": True, "at": D.iso_now(), "gear": gear, "band": DEPTH_BAND, "rows": rows, "by_gear": by_gear, "costs": costs, "since": since,
                "real": {"legs": len(real), "usd": sum(r["held_usd"] for r in real), "upnl": sum(r.get("upnl") or 0.0 for r in real),
                         "price_effect": sum(r.get("price_effect") or 0.0 for r in real)},
                "simulated": {"legs": len(sim), "usd_1x": sum(r["usd_1x"] for r in sim), "why": why}, "book_usd_1x": sum(r["usd_1x"] for r in rows)}
    return D.CACHE.get("desk:testnet_markets", 120, build)


def latency_probe(n: int = 8) -> dict:
    """How long this machine takes to reach Hyperliquid, split into its parts, so a decision about speed rests on a measurement:
    the TCP connect (one round trip to the nearest edge), a first request on a new connection (connect + TLS + the request, which is what
    every requests.post and urlopen call in this codebase pays), and n requests on one kept-alive connection (what a session would pay).
    Public reads of allMids only. Nothing is cached: it is run on request."""
    import http.client
    import socket
    import ssl
    import statistics
    out = {"ok": True, "at": D.iso_now(), "n": n}
    body = json.dumps({"type": "allMids"}).encode()
    for name, host in (("mainnet", "api.hyperliquid.xyz"), ("testnet", "api.hyperliquid-testnet.xyz")):
        v: dict = {"host": host}
        try:
            v["ip"] = socket.gethostbyname(host)
            tc = []
            for _ in range(4):
                t0 = time.perf_counter()
                sk = socket.create_connection((host, 443), timeout=8)
                tc.append((time.perf_counter() - t0) * 1000)
                sk.close()
            v["tcp_connect_ms"] = round(statistics.median(tc), 1)
            new = []
            for _ in range(3):                                # a new connection each time, as requests.post does
                t0 = time.perf_counter()
                c = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
                c.request("POST", "/info", body, {"Content-Type": "application/json"})
                r = c.getresponse()
                r.read()
                new.append((time.perf_counter() - t0) * 1000)
                c.close()
            v["new_connection_ms"] = round(statistics.median(new), 1)
            c = http.client.HTTPSConnection(host, timeout=10, context=ssl.create_default_context())
            keep, hdr = [], {}
            for i in range(n + 1):
                t0 = time.perf_counter()
                c.request("POST", "/info", body, {"Content-Type": "application/json"})
                r = c.getresponse()
                r.read()
                if i:                                         # the first one pays the handshake
                    keep.append((time.perf_counter() - t0) * 1000)
                hdr = {k.lower(): val for k, val in r.getheaders() if k.lower() in ("via", "x-cache", "x-amz-cf-pop", "server", "cf-ray")}
            c.close()
            keep.sort()
            v.update(kept_alive_ms=round(statistics.median(keep), 1), kept_alive_min_ms=round(keep[0], 1), kept_alive_max_ms=round(keep[-1], 1), edge=hdr)
        except Exception as e:
            v["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        out[name] = v
    return out


def builder_check() -> dict:
    """Can the builder markets the stack holds (commodities, indices, FX: xyz:...) be traded on the mainnet account and rehearsed on the
    testnet? Public reads only: each venue's builder dexes, the xyz universe with margin mode and top leverage, the book for the stack's
    legs at the pilot's size, and whether the installed ccxt lists those markets. Nothing is signed. Cached ten minutes."""
    def build():
        out: dict = {"ok": True, "at": D.iso_now()}
        try:
            from apex.live import mainnet as mn
            cap = float(mn.config()["cap_usd"])
        except Exception:
            cap = 5000.0
        tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
        pv = D.jload(D.runner_dir(tn) / "paper_venue.json")
        eq = D.fnum(D.jload(D.runner_dir(tn) / "last_fast.json").get("equity")) or 0.0
        legs = {c: float(q) * float((pv.get("px") or {}).get(c) or 0.0) / eq * cap for c, q in (pv.get("qty") or {}).items() if ":" in c and float(q) and eq}
        out["legs"] = {c: round(v, 2) for c, v in legs.items()}
        for name, testnet in (("mainnet", False), ("testnet", True)):
            v: dict = {}
            try:
                dexs = _info({"type": "perpDexs"}, testnet, timeout=10)
                v["dexes"] = [d.get("name") for d in dexs if isinstance(d, dict)]
                meta = _info({"type": "meta", "dex": "xyz"}, testnet, timeout=10)
                uni = {u["name"]: u for u in meta.get("universe") or [] if not u.get("isDelisted")}
                v["collateral_token"] = meta.get("collateralToken")
                v["markets"] = len(uni)
                v["listed"] = sorted(c for c in legs if c in uni)
                v["missing"] = sorted(c for c in legs if c not in uni)
                books = book_depth(v["listed"], testnet, 0.005)
                v["rows"] = [{"coin": c, "usd": round(abs(legs[c]), 2), "mode": uni[c].get("marginMode") or ("isolated only" if uni[c].get("onlyIsolated") else "cross"),
                              "max_lev": uni[c].get("maxLeverage"), "spread_bp": (books.get(c) or {}).get("spread_bp"),
                              "depth_usd": ((books.get(c) or {}).get("ask_usd") if legs[c] > 0 else (books.get(c) or {}).get("bid_usd")),
                              "error": (books.get(c) or {}).get("error")} for c in v["listed"]]
            except Exception as e:
                v["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            out[name] = v
        try:                                                  # does the installed ccxt list these markets, and under which symbols
            import ccxt
            c: dict = {"version": getattr(ccxt, "__version__", None)}
            for label, opts in (("default", {}), ("hip3_xyz", {"fetchMarkets": {"hip3": {"dexes": ["xyz"]}}})):
                try:
                    ex = ccxt.hyperliquid({"options": opts})
                    ex.load_markets()
                    syms = [m["symbol"] for m in ex.markets.values() if "XYZ" in str(m.get("symbol", "")).upper() and m.get("swap")]
                    f = getattr(ex, "coin_to_market_id", None)
                    mapped = {}
                    for coin in list(legs)[:12]:
                        try:
                            sym = f(coin) if f else None
                        except Exception as e:
                            sym = f"error {type(e).__name__}"
                        mapped[coin] = [sym, bool(sym in ex.markets)]
                    c[label] = {"markets": len(ex.markets), "xyz_symbols": len(syms), "sample": syms[:4], "mapped": mapped}
                except Exception as e:
                    c[label] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
            out["ccxt"] = c
        except Exception as e:
            out["ccxt"] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        return out
    return D.CACHE.get("desk:builder_check", 600, build)


def mainnet_liquidity() -> dict:
    """The dry run's orders (the first real pass at the cap) against mainnet's own order books: for each, what rests on the side it
    would take within the 0.5 % a mainnet order may pay. Public reads, no key. Cached five minutes."""
    def build():
        try:
            from apex.live import mainnet as mn
            d = D.jload(mn.DRY)
        except Exception as e:
            return {"ok": False, "error": type(e).__name__}
        legs = d.get("legs") or []
        if not legs:
            return {"ok": False, "error": "run the dry run first"}
        band = 0.005
        books = book_depth(sorted({x["coin"] for x in legs}), False, band)
        rows = []
        for x in legs:
            b = books.get(x["coin"]) or {}
            depth = b.get("ask_usd") if x["side"] > 0 else b.get("bid_usd")
            rows.append({"coin": x["coin"], "side": "buy" if x["side"] > 0 else "sell", "usd": abs(x["usd"]), "spread_bp": b.get("spread_bp"),
                         "depth_usd": depth, "cover": (depth / abs(x["usd"])) if depth is not None and x["usd"] else None, "error": b.get("error")})
        ok = [r for r in rows if r["cover"] is not None]
        tiers: dict = {}
        try:                                                  # the exchange's position-size limit at top leverage, against the largest position
            lim = size_limits([x["coin"] for x in legs], False)
            capped = sorted(((v, c) for c, v in lim.items() if v is not None))
            biggest = max((abs(x["usd"]) for x in legs), default=0.0)
            tiers = {"read": len(lim), "limited": len(capped), "lowest_usd": capped[0][0] if capped else None, "lowest_coin": capped[0][1] if capped else None,
                     "largest_position_usd": biggest, "over": sorted(c for c, v in lim.items() if v is not None and biggest > v)}
        except Exception as e:
            tiers = {"error": type(e).__name__}
        return {"ok": True, "at": D.iso_now(), "dry_ran": d.get("ran"), "band": band, "orders": len(rows), "read": len(ok), "tiers": tiers,
                "fillable": sum(1 for r in ok if r["cover"] >= 1), "thinnest": sorted(ok, key=lambda r: r["cover"])[:8],
                "unread": [r["coin"] for r in rows if r["cover"] is None],
                "median_spread_bp": (sorted(r["spread_bp"] for r in ok)[len(ok) // 2] if ok else None),
                "worst_spread_bp": max((r["spread_bp"] for r in ok), default=None),
                "median_cover": (sorted(r["cover"] for r in ok)[len(ok) // 2] if ok else None), "total_usd": sum(r["usd"] for r in rows)}
    return D.CACHE.get("desk:mainnet_liquidity", 300, build)


def engine() -> dict:
    """The trading loop's last pass, for the desk's status line: did it trade on the account, and if not, why."""
    try:
        ln = D.tail_lines(D.TESTNET / "loop.log", 1)[-1]
        ts, _, body = ln.partition(" ")
        j = json.loads(body)
        t = j.get("testnet") or {}
        on = j.get("status") != "fallback_paper" and bool(t)
        sh = {}
        try:                                                  # the legs the account cannot hold, carried beside it in simulation
            tn = (D.text(D.TESTNET / "runner.txt") or "").strip()
            v = D.jload(D.runner_dir(tn) / D.TESTNET_SUB / "shadow" / "paper_venue.json")
            px = v.get("px") or {}
            legs = {c: float(q) * float(px.get(c) or 0) for c, q in (v.get("qty") or {}).items() if float(q)}
            sh = {"shadow_pnl": D.fnum(v.get("equity")), "shadow_gross": sum(abs(x) for x in legs.values()),
                  "shadow_top": [c for c, _ in sorted(legs.items(), key=lambda r: -abs(r[1]))[:6]]}
        except Exception:
            pass
        return {**sh, "at": ts[:19] + "Z", "status": j.get("status"), "reason": j.get("reason"), "failed": j.get("failed"), "trigger": j.get("trigger"),
                "gear": t.get("gear"), "real_legs": len(t.get("real_legs") or []), "shadow_legs": len(t.get("shadow_legs") or []), "on_account": on,
                "age_s": time.time() - calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))}
    except Exception as e:
        return {"error": type(e).__name__}


def live_account(address: Optional[str] = None, testnet: bool = True, info=None, label: Optional[str] = None) -> dict:
    """One live account as the exchange reports it: every fill and funding payment since it began, positions open and closed,
    win rate. Works the same for the testnet account and the mainnet account. Cached 20 s."""
    addr = address or (D.testnet_address() if testnet else None)
    name = label or ("testnet account" if testnet else "mainnet account")
    venue = "Hyperliquid testnet" if testnet else "Hyperliquid mainnet"
    if not addr:
        return {"ok": False, "book": name, "venue": venue, "error": "no account address yet"}
    keep = info is None                                   # the real exchange: remember what was read; a stand-in in tests: read it all
    if info is None:
        def info(body, _testnet=testnet):                 # each request's time, for /api/desk/timings
            import time as _t
            a = _t.time()
            try:
                return _info(body, _testnet)
            finally:
                k = f"req.{'tn' if _testnet else 'mn'}.{body.get('type')}"
                TIMINGS[k] = round(TIMINGS.get(k, 0) + _t.time() - a, 2)

    def build():
        try:
            fills = _paged(info, "userFillsByTime", addr, 2000, lambda f: (f.get("tid"), f.get("hash"), f.get("oid"), f.get("time")), keep=keep)
        except Exception:
            try:
                fills = info({"type": "userFills", "user": addr}) or []
            except Exception as e:
                return {"ok": False, "book": name, "venue": venue, "error": f"{type(e).__name__}: {str(e)[:160]}", "at": D.iso_now()}
        try:
            funding = _paged(info, "userFunding", addr, 500, lambda f: (f.get("hash"), f.get("time"), (f.get("delta") or {}).get("coin")), keep=keep)
        except Exception:
            funding = []
        try:
            st = account_state(addr, testnet, info)
        except Exception as e:
            st = {"equity": None, "positions": [], "upnl": None, "error": f"{type(e).__name__}"}
        RAW[(addr, testnet)] = (fills, funding)                 # the export lists every record, spot included
        # On the testnet the system trades perps only (its spot hedge is simulated), so a spot fill there is the owner converting faucet
        # tokens to dollars, not a trade: counted apart. 2026-11-17: 207 spot fills sold $202,054 of tokens for the top-up, fee $141.44,
        # and were being counted as trading fees.
        conv = [f for f in fills if is_spot(f.get("coin"))] if testnet else []
        if conv:
            fills = [f for f in fills if not is_spot(f.get("coin"))]
        conversions = {"fills": len(conv), "notional": sum(_f(f.get("sz")) * _f(f.get("px")) for f in conv), "fees": sum(_f(f.get("fee")) for f in conv),
                       "last": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(int(f.get("time") or 0) for f in conv) / 1000))} if conv else None
        log_key = ("tn" if testnet else "mn") + addr[-6:]
        if keep:
            log_equity(log_key, int(time.time() * 1000), st.get("equity"))
        ep = episodes(fills, name, funding)
        history, history_note = {}, None
        try:                                                # the exchange's own P&L and account-value history, per period
            raw = info({"type": "portfolio", "user": addr}) or []
            items = raw.items() if isinstance(raw, dict) else raw
            for item in items:
                period, h = item[0], item[1]
                history[period] = {"pnl": [[int(t), _f(v)] for t, v in (h.get("pnlHistory") or [])],
                                   "value": [[int(t), _f(v)] for t, v in (h.get("accountValueHistory") or [])]}
                # the exchange pads a history with zeros from before the account existed
                history[period]["from"] = next((t for t, v in history[period]["value"] if v > 1), None)
            if not history:
                history_note = f"portfolio returned {type(raw).__name__} {str(raw)[:120]}"
            elif st.get("mode") == "unifiedAccount" and st.get("equity"):
                # unified: the perp history's account value is only the perp part of the dollars, and the full history counts faucet
                # tokens. Trading is all on perps, so the perp P&L is right: value then = value now - P&L made since then.
                for period, h in history.items():
                    if period.startswith("perp") and h["pnl"]:
                        last = h["pnl"][-1][1]
                        h["value"] = [[t, st["equity"] - (last - v)] for t, v in h["pnl"] if h["from"] is None or t >= h["from"]]
                history_note = "unified account: value rebuilt from today's balance and the perp P&L"
        except Exception as e:
            history_note = f"{type(e).__name__}: {str(e)[:160]}"
        transfers = []                                      # deposits, withdrawals and moves between the account's perp and spot sides
        try:
            for x in info({"type": "userNonFundingLedgerUpdates", "user": addr, "startTime": 0}) or []:
                dl = x.get("delta") or {}
                kind = str(dl.get("type") or "")
                usd = _f(dl.get("usdc"))
                if kind == "accountClassTransfer":
                    usd = usd if dl.get("toPerp") else -usd
                elif kind in ("withdraw", "subAccountTransfer", "send", "spotTransfer") and str(dl.get("user") or "").lower() == addr.lower():
                    usd = -abs(usd)
                elif kind == "withdraw":
                    usd = -abs(usd)
                transfers.append({"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(x.get("time") or 0) / 1000)), "kind": kind, "usd": usd,
                                  "to_perp": dl.get("toPerp"), "raw": {k: v for k, v in dl.items() if k not in ("user", "destination")}})
        except Exception as e:
            transfers = [{"error": f"{type(e).__name__}: {str(e)[:120]}"}]
        closed = ep["closed"]
        feed = []
        for f in sorted(fills, key=lambda x: (int(x.get("time") or 0), int(x.get("tid") or 0)))[-150:][::-1]:
            px, sz = _f(f.get("px")), _f(f.get("sz"))
            dirn = str(f.get("dir") or "")
            closing = "Close" in dirn or ">" in dirn
            feed.append({"t": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(int(f.get("time") or 0) / 1000)), "coin": f.get("coin"), "dir": dirn,
                         "side": "buy" if f.get("side") == "B" else "sell", "qty": sz, "px": px, "usd": sz * px,
                         "pnl": _f(f.get("closedPnl")) if closing else None, "fee": _f(f.get("fee"))})
        def window(since_ms: int) -> dict:
            """Everything that happened from since_ms on: closed positions by their closing time, fills, fees and funding by theirs."""
            since_ms = max(0, since_ms)                     # Windows cannot format a time before 1970
            iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since_ms / 1000))
            cl = [c for c in closed if (c["closed"] or "") >= iso]
            fl = [f for f in fills if int(f.get("time") or 0) >= since_ms]
            fu = [x for x in funding if int(x.get("time") or 0) >= since_ms]
            gross, fees, fund = sum(_f(f.get("closedPnl")) for f in fl), sum(_f(f.get("fee")) for f in fl), sum(_f((x.get("delta") or {}).get("usdc")) for x in fu)
            w = stats(cl)
            w.update(closed_pnl=gross, fees=fees, funding=fund, net_realized=gross - fees + fund, fills=len(fl), since=iso,
                     notional=sum(_f(f.get("sz")) * _f(f.get("px")) for f in fl))
            return w
        now_ms = int(time.time() * 1000)
        since = track_since(testnet)
        track_ms = calendar.timegm(time.strptime(since, "%Y-%m-%dT%H:%M:%SZ")) * 1000 if since else 0
        marks0 = track_marks(testnet)
        fresh = episodes(fills, name, funding, rebase=marks0, rebase_ms=track_ms) if (marks0 and track_ms) else None
        if fresh is not None:                               # the count was reset with positions held: the track window starts at their marks then
            def window_track(since_ms: int, _w=window) -> dict:
                w = _w(since_ms)
                iso0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(since_ms, track_ms) / 1000))
                cl = [c for c in fresh["closed"] if (c["closed"] or "") >= iso0]
                w.update({k: v for k, v in stats(cl).items()})
                w["closed_pnl"] = sum(c["gross"] for c in cl)
                w["net_realized"] = w["closed_pnl"] - w["fees"] + w["funding"]
                return w
        # No window reaches back past the owner's reset (2026-11-18: "all time starts from today along with 24 hr and 7 days"): after a
        # reset the 24-hour, 7-day and all-time figures are the count since the reset until that much time has passed, and every window
        # counts closed positions the way the reset does (from the marks then), so the pages cannot show two different histories.
        def since_reset(since_ms: int) -> dict:
            start = max(since_ms, track_ms)
            return window_track(start) if fresh is not None else window(start)
        windows = {"track": since_reset(track_ms), "1d": since_reset(now_ms - 86_400_000), "2d": since_reset(now_ms - 2 * 86_400_000), "7d": since_reset(now_ms - 7 * 86_400_000), "all": since_reset(0)}
        curves = {}
        starts = {"track": track_ms, "1d": max(track_ms, now_ms - 86_400_000), "7d": max(track_ms, now_ms - 7 * 86_400_000), "all": track_ms}
        base_eq = track_base(testnet)
        moved = [calendar.timegm(time.strptime(x["t"], "%Y-%m-%dT%H:%M:%SZ")) * 1000 for x in transfers if x.get("t") and x.get("usd")]
        conv_ms = max((int(f.get("time") or 0) for f in conv), default=0)
        readings_from = max([track_ms if base_eq else 0, conv_ms] + moved)   # equity moves with P&L alone only after the last money movement
        readings = equity_log(log_key) if keep else []
        if base_eq and track_ms >= readings_from:
            readings = sorted([[track_ms, base_eq]] + [r for r in readings if r[0] > track_ms])
        for k, since_ms in starts.items():
            cv = pnl_curve(history, "perp" if testnet else "", since_ms, now_ms, st.get("equity"), rebuilt=testnet or bool(st.get("unified")),
                           readings=readings, readings_from=readings_from)
            if since_ms == track_ms and base_eq and st.get("equity") and readings_from <= track_ms:
                cv["total"] = st["equity"] - base_eq                        # exact: equity now less the balance the count was reset at
                cv["src"] = "equity"
            curves[k] = cv
            windows[k]["total_pnl"] = cv.get("total")                     # realized and open together, as the exchange counts it
            windows[k]["open_change"] = (cv["total"] - windows[k]["net_realized"]) if cv.get("total") is not None else None
        s = dict(windows["track"])
        tr_fills = [f for f in fills if int(f.get("time") or 0) >= track_ms]
        # P&L by market since tracking began: what its trades realized (net of fees) plus what its open position shows now
        by = {}
        if fresh is not None:                               # from the reset: closed and open both measured from the marks then
            for c in fresh["closed"]:
                r = by.setdefault(c["coin"], {"coin": c["coin"], "realized": 0.0, "open": 0.0, "volume": 0.0})
                r["realized"] += c["pnl"]
            held = {p["coin"]: p for p in st.get("positions") or [] if not is_spot(p.get("coin"))}
            for c, e in fresh["open_episodes"].items():
                r = by.setdefault(c, {"coin": c, "realized": 0.0, "open": 0.0, "volume": 0.0})
                r["realized"] += e["pnl"] - e["fees"] + e["funding"]
                p = held.get(c)
                if p and p.get("mark"):
                    q = abs(_f(p.get("qty"))) * (1 if p.get("side") == "long" else -1)
                    r["open"] += q * (_f(p.get("mark")) - e.get("avg", _f(p.get("mark"))))
            for f in tr_fills:
                by.setdefault(f.get("coin"), {"coin": f.get("coin"), "realized": 0.0, "open": 0.0, "volume": 0.0})["volume"] += _f(f.get("sz")) * _f(f.get("px"))
        else:
            for f in tr_fills:
                r = by.setdefault(f.get("coin"), {"coin": f.get("coin"), "realized": 0.0, "open": 0.0, "volume": 0.0})
                r["realized"] += _f(f.get("closedPnl")) - _f(f.get("fee"))
                r["volume"] += _f(f.get("sz")) * _f(f.get("px"))
            for x in funding:
                if int(x.get("time") or 0) >= track_ms:
                    c = (x.get("delta") or {}).get("coin")
                    by.setdefault(c, {"coin": c, "realized": 0.0, "open": 0.0, "volume": 0.0})["realized"] += _f((x.get("delta") or {}).get("usdc"))
            for p in st.get("positions") or []:
                by.setdefault(p["coin"], {"coin": p["coin"], "realized": 0.0, "open": 0.0, "volume": 0.0})["open"] += p.get("upnl") or 0.0
        by_coin = sorted(({**r, "total": r["realized"] + r["open"]} for r in by.values()), key=lambda r: -r["total"])
        # fills and traded value per hour, the last 24 hours
        hour0 = (now_ms // 3_600_000 - 23) * 3_600_000
        act = [[hour0 + i * 3_600_000, 0, 0.0] for i in range(24)]
        for f in fills:
            t = int(f.get("time") or 0)
            if t >= hour0:
                b = act[min(23, (t - hour0) // 3_600_000)]
                b[1] += 1
                b[2] += _f(f.get("sz")) * _f(f.get("px"))
        notional = sum(_f(f.get("sz")) * _f(f.get("px")) for f in tr_fills)
        execution = {"fills": len(tr_fills), "notional": notional,
                     "fee_bp": (sum(_f(f.get("fee")) for f in tr_fills) / notional * 1e4) if notional else None,
                     "taker_share": (sum(1 for f in tr_fills if f.get("crossed")) / len(tr_fills)) if tr_fills else None,
                     "avg_fill_usd": (notional / len(tr_fills)) if tr_fills else None}
        positions, upnl_now = list(st.get("positions") or []), st.get("upnl")
        if fresh is not None:                               # the count was reset with positions held: open P&L is shown from the reset too, as by_coin counts
            shown = []                                      # it (2026-11-18: the tile read +$120 from original entries beside "open positions -$468")
            for p in positions:
                e = fresh["open_episodes"].get(p.get("coin"))
                if e and e.get("avg") and p.get("mark") and not is_spot(p.get("coin")):
                    q = abs(_f(p.get("qty"))) * (1 if p.get("side") == "long" else -1)
                    p = {**p, "upnl_entry": p.get("upnl"), "entry_exchange": p.get("entry"), "entry": e["avg"], "upnl": q * (_f(p.get("mark")) - e["avg"])}
                shown.append(p)
            positions, upnl_now = shown, sum(_f(p.get("upnl")) for p in shown)
        opens = [{**p, "book": name} for p in positions]
        return {"ok": True, "book": name, "at": D.iso_now(), "venue": venue, "address": addr[:6] + "…" + addr[-4:], "testnet": testnet,
                "equity": st.get("equity"), "perp_value": st.get("perp_value"), "spot_value": st.get("spot_value"), "upnl": upnl_now, "upnl_exchange": st.get("upnl"),
                "mode": st.get("mode"), "unified": bool(st.get("unified")), "margin_used": st.get("margin_used"), "available": st.get("available"),
                "maintenance": st.get("maintenance"), "raw": st.get("raw"), "curves": curves, "by_coin": by_coin, "activity": act,
                "conversions": conversions, "baseline_equity": base_eq,
                "open": opens, "closed": closed, "feed": feed, "stats": s, "windows": windows, "execution": execution, "track_since": since or (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(int(f.get("time") or 0) for f in fills) / 1000)) if fills else None),
                "history": history, "history_note": history_note, "transfers": transfers[-50:], "fills": len(fills), "funding_payments": len(funding),
                "first": time.strftime("%Y-%m-%d", time.gmtime(min(int(f.get("time") or 0) for f in fills) / 1000)) if fills else None}
    return D.CACHE.get(f"desk:live:{addr}:{testnet}", 20, build)


def risk_view(A: dict, tn: Optional[str], active: str) -> dict:
    """What the account is carrying now and how far it is from its stops."""
    if not A.get("ok"):
        return {}
    eq = A.get("equity") or 0.0
    pos = [p for p in A.get("open") or [] if "spot" not in str(p.get("coin"))]
    longs = sum(p["value"] or 0 for p in pos if p["side"] == "long")
    shorts = sum(p["value"] or 0 for p in pos if p["side"] == "short")
    gross = longs + shorts
    liq = []
    for p in pos:
        if p.get("liq") and p.get("mark"):
            liq.append({"coin": p["coin"], "side": p["side"], "dist": abs(p["mark"] - p["liq"]) / p["mark"], "liq": p["liq"], "mark": p["mark"]})
    liq.sort(key=lambda r: r["dist"])
    try:
        from apex.live import mainnet as mn
        cfg = mn.config()
        max_dd, max_day = float(cfg.get("max_dd") or 0.10), float(cfg.get("max_day") or 0.03)
    except Exception:
        max_dd, max_day = 0.10, 0.03
    dd = day = None
    hist = A.get("history") or {}
    base = "" if active == "mainnet" else "perp"
    since = A.get("track_since")
    vals = [v for v in (hist.get(base + ("AllTime" if base else "allTime")) or {}).get("value", []) if not since or v[0] >= _ms(since)]
    if vals and eq:
        peak = max([v[1] for v in vals] + [eq])
        dd = 1 - eq / peak if peak else None
    dayv = (hist.get(base + ("Day" if base else "day")) or {}).get("value") or []
    if dayv and eq and dayv[0][1]:
        day = eq / dayv[0][1] - 1
    top = sorted(pos, key=lambda p: -(p["value"] or 0))[:10]
    return {"equity": eq, "gross": gross, "net": longs - shorts, "longs": longs, "shorts": shorts, "leverage": (gross / eq) if eq else None,
            "margin_used": A.get("margin_used") if A.get("margin_used") is not None else sum(p.get("margin") or 0 for p in pos),
            "available": A.get("available"), "maintenance": A.get("maintenance"), "positions": len(pos),
            "top": [{"coin": p["coin"], "side": p["side"], "value": p["value"], "share": (p["value"] / gross) if gross else None} for p in top],
            "liquidation": liq[:8], "drawdown": dd, "max_dd": max_dd, "day": day, "max_day": max_day,
            "limits_note": "the real-money limits (Go live); the testnet copy is held to its own runner's limits",
            "gear": (D.fnum(D.text(D.TESTNET / "gear.txt")) if active == "testnet" else None)}


def _ms(iso: str) -> int:
    return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S")) * 1000


HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"


def benchmark(since: Optional[str]) -> dict:
    """BTC and Hyperliquid's own HLP vault over the same period, from Hyperliquid mainnet's public data. Cached 10 minutes."""
    def build():
        out = {"since": since}
        start = _ms(since) if since else int(time.time() * 1000) - 7 * 86_400_000
        try:
            c = _info({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1h", "startTime": start, "endTime": int(time.time() * 1000)}}, testnet=False)
            if c:
                out["btc"] = [[int(k["t"]), _f(k["c"])] for k in c]
                out["btc_return"] = _f(c[-1]["c"]) / _f(c[0]["o"]) - 1
        except Exception as e:
            out["btc_error"] = f"{type(e).__name__}"
        try:
            v = _info({"type": "vaultDetails", "vaultAddress": HLP}, testnet=False) or {}
            out["hlp_name"] = v.get("name")
            out["hlp_apr"] = _f(v.get("apr"), None)
            for period, h in v.get("portfolio") or []:
                if period == "week":
                    pts = [[int(t), _f(x)] for t, x in h.get("pnlHistory") or []]
                    av = [[int(t), _f(x)] for t, x in h.get("accountValueHistory") or []]
                    out["hlp_week"] = {"pnl": pts, "value": av}
        except Exception as e:
            out["hlp_error"] = f"{type(e).__name__}"
        return out
    return D.CACHE.get(f"desk:bench:{since}", 600, build)


def testnet_slippage(since: Optional[str]) -> dict:
    """Slippage the testnet copy recorded against the mid at each order, from its journals, since tracking began."""
    vals = []
    for f in (D.EXEC).glob("*/testnet/journal.jsonl"):
        for ln in D.tail_lines(f, 3000):
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if since and str(j.get("ran") or "") < since[:19]:
                continue
            vals += [float(v) for v in (j.get("slippage_bp") or {}).values() if isinstance(v, (int, float))]
    vals.sort()
    return {"n": len(vals), "mean_bp": (sum(vals) / len(vals)) if vals else None, "median_bp": vals[len(vals) // 2] if vals else None,
            "worst_bp": max(vals, key=abs) if vals else None}


def export_rows(kind: str, account: str = "testnet") -> List[dict]:
    """Rows for the accounting CSV: every fill, every funding payment, or every closed position, for one live account."""
    testnet = account != "mainnet"
    addr = D.testnet_address() if testnet else mainnet_address()
    if not addr:
        return []
    acct = live_account(addr, testnet=testnet)
    fills, funding = RAW.get((addr, testnet), ([], []))
    iso = lambda ms: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(ms or 0) / 1000))
    if kind == "fills":
        return [{"time_utc": iso(f.get("time")), "coin": f.get("coin"), "direction": f.get("dir"), "side": "buy" if f.get("side") == "B" else "sell",
                 "size": f.get("sz"), "price": f.get("px"), "notional_usd": round(_f(f.get("sz")) * _f(f.get("px")), 6), "fee_usd": f.get("fee"),
                 "fee_token": f.get("feeToken"), "closed_pnl_usd": f.get("closedPnl"), "liquidity": "taker" if f.get("crossed") else "maker",
                 "order_id": f.get("oid"), "trade_id": f.get("tid"), "tx_hash": f.get("hash")} for f in sorted(fills, key=lambda x: int(x.get("time") or 0))]
    if kind == "funding":
        return [{"time_utc": iso(x.get("time")), "coin": (x.get("delta") or {}).get("coin"), "funding_usd": (x.get("delta") or {}).get("usdc"),
                 "position_size": (x.get("delta") or {}).get("szi"), "rate": (x.get("delta") or {}).get("fundingRate"), "tx_hash": x.get("hash")}
                for x in sorted(funding, key=lambda x: int(x.get("time") or 0))]
    return [{"opened_utc": c.get("opened"), "closed_utc": c.get("closed"), "coin": c.get("coin"), "side": c.get("side"), "size": c.get("qty"),
             "entry": c.get("entry"), "exit": c.get("exit"), "closed_pnl_usd": c.get("gross"), "fees_usd": c.get("fees"), "funding_usd": c.get("funding"),
             "net_pnl_usd": c.get("pnl")} for c in acct.get("closed") or []]


def mainnet_address() -> Optional[str]:
    try:
        from apex.live import mainnet as mn
        return (mn.config().get("address") or "").strip() or None
    except Exception:
        return None


# ------------------------------------------------------------------------------------------------ strategies by day
def strategy_days() -> List[dict]:
    """Each forward-scored strategy's win rate by day: the share of scored days with a positive net return."""
    def build():
        out = []
        try:
            import pandas as pd
        except ImportError:
            return out
        for folder in (D.STATE / "fund" / "hl_shadow", D.STATE / "fund" / "statarb_shadow"):
            for p in sorted(folder.glob("*_daily.parquet")):
                name = p.name[: -len("_daily.parquet")]
                try:
                    df = pd.read_parquet(p)
                    col = "net" if "net" in df.columns else df.select_dtypes("number").columns[0]
                    r = df[col].astype(float).dropna()
                except Exception:
                    continue
                if not len(r):
                    continue
                eq = (1 + r).cumprod()
                out.append({"name": name, "days": int(len(r)), "up": int((r > 0).sum()), "down": int((r < 0).sum()),
                            "win_rate": float((r > 0).sum() / max(1, ((r > 0) | (r < 0)).sum())), "total": float(eq.iloc[-1] - 1),
                            "best": float(r.max()), "worst": float(r.min()), "max_dd": float((1 - eq / eq.cummax()).max())})
        est = D.jload(D.STATE / "fund" / "estate_shadow" / "summary.json").get("rules") or {}
        for k, v in est.items():
            out.append({"name": k, "days": v.get("stored_days"), "trades": v.get("closed"), "total": v.get("total_net"), "win_rate": None, "estate": True})
        return out
    return D.CACHE.get("desk:strategies", 300, build)


# ------------------------------------------------------------------------------------------------ the page
TIMINGS: Dict[str, float] = {}       # seconds each part of the last desk build took; /api/desk returns them


def desk() -> dict:
    import time as _t
    t0 = _t.time()
    def lap(k):
        nonlocal t0
        TIMINGS[k] = round(_t.time() - t0, 2)
        t0 = _t.time()
    books = []
    for name in D.RUNNER_ORDER:
        if (D.runner_dir(name) / "journal.jsonl").exists():
            try:
                books.append(paper_book(name))
            except Exception as e:
                books.append({"book": name, "error": f"{type(e).__name__}: {e}", "open": [], "closed": [], "trades": [], "stats": stats([])})
    lap("paper_books")
    live = live_account()
    lap("testnet_account")
    mn_addr = mainnet_address()
    main = live_account(mn_addr, testnet=False) if mn_addr else {"ok": False, "book": "mainnet account", "venue": "Hyperliquid mainnet",
                                                                 "error": "not connected yet: enter the account address on Go live"}
    try:
        from apex.live import mainnet as mn
        armed = bool(mn.armed())
    except Exception:
        armed = False
    active = "mainnet" if (armed and main.get("ok")) else "testnet"
    lap("mainnet_account")
    A = main if active == "mainnet" else live
    risk = risk_view(A, None, active)
    every = [c for b in books for c in b["closed"]]
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip() or None
    curves = {}
    for name in [tn] if tn else []:
        try:
            cv, _ = D._journal_curve(D.runner_dir(name) / "journal.jsonl")
            curves[name] = cv
        except Exception:
            pass
    try:
        tsum = D.runner_summary(f"{tn}/{D.TESTNET_SUB}") if tn else {}
        curves["testnet account"] = tsum.get("curve") or []
    except Exception:
        pass
    lap("curves")
    bench = benchmark(A.get("track_since"))
    lap("benchmark")
    slip = testnet_slippage(live.get("track_since")) if active == "testnet" else None
    lap("slippage")
    sdays = strategy_days()
    lap("strategy_days")
    return {
        "at": D.iso_now(), "testnet_runner": tn, "live": live, "mainnet": main, "active": active, "mainnet_armed": armed,
        "risk": risk, "benchmark": bench, "slippage": slip, "timings": dict(TIMINGS), "engine": engine() if active == "testnet" else {},
        "paper": {"books": [{k: b[k] for k in ("book", "stats", "upnl", "exposure", "equity")} | {"open_n": len(b["open"])} for b in books],
                  "stats": stats(every), "upnl": sum(b.get("upnl") or 0 for b in books)},
        "closed": sorted(every, key=lambda c: c.get("closed") or "")[-800:][::-1],          # paper books; each live account carries its own
        "open": sorted([p for b in books for p in b["open"]], key=lambda p: -(p["value"] or 0))[:400],
        "trades": sorted([t for b in books for t in b["trades"]], key=lambda t: t["t"] or "")[-120:][::-1],
        "strategies": sdays, "curves": curves,
    }
