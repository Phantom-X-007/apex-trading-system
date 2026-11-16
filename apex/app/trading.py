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

import json
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import data as D

EPS_USD = 1.0          # a position worth less than this is closed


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


# ------------------------------------------------------------------------------------------------ the live account
def _info(body: dict, testnet: bool = True, timeout: float = 12):
    import urllib.request
    url = "https://api.hyperliquid-testnet.xyz/info" if testnet else "https://api.hyperliquid.xyz/info"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def live_account(address: Optional[str] = None, testnet: bool = True, info=None) -> dict:
    """The live account's real fills, closed positions and win rate, as the exchange reports them. Cached 20 s."""
    addr = address or D.testnet_address()
    if not addr:
        return {"ok": False, "error": "no account address recorded"}
    info = info or (lambda body: _info(body, testnet))

    def build():
        try:
            fills = info({"type": "userFills", "user": addr}) or []
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}", "at": D.iso_now()}
        fills = sorted(fills, key=lambda f: f.get("time") or 0)
        feed, groups = [], {}
        for f in fills:
            px, sz = D.fnum(f.get("px"), 0.0), D.fnum(f.get("sz"), 0.0)
            pnl, fee = D.fnum(f.get("closedPnl"), 0.0), D.fnum(f.get("fee"), 0.0)
            t = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((f.get("time") or 0) / 1000))
            dirn = str(f.get("dir") or "")
            feed.append({"t": t, "coin": f.get("coin"), "dir": dirn, "side": "buy" if f.get("side") == "B" else "sell", "qty": sz, "px": px,
                         "usd": sz * px, "pnl": pnl if ("Close" in dirn or "Long >" in dirn or "Short >" in dirn) else None, "fee": fee})
            if "Close" in dirn or ">" in dirn:                 # closing fills, grouped per coin and hour into one closed position
                k = (f.get("coin"), t[:13])
                g = groups.setdefault(k, {"book": "testnet account", "coin": f.get("coin"), "side": "long" if "Long" in dirn else "short",
                                          "closed": t, "opened": None, "qty": 0.0, "n": 0.0, "pnl": 0.0, "fees": 0.0, "entry": None})
                g["qty"] += sz
                g["n"] += sz * px
                g["pnl"] += pnl
                g["fees"] += fee
                g["closed"] = t
        closed = []
        for g in groups.values():
            g["exit"] = g["n"] / g["qty"] if g["qty"] else None
            g["pnl"] = g["pnl"] - g["fees"]                   # net of the fees on the closing fills
            g["notional"] = g["n"]
            g["ret"] = (g["pnl"] / g["n"]) if g["n"] else None
            closed.append({k: v for k, v in g.items() if k != "n"})
        closed.sort(key=lambda c: c["closed"])
        acct = D.live_testnet_account() if testnet else {}
        opens = [{"book": "testnet account", "coin": p["coin"], "side": "long" if (p["qty"] or 0) > 0 else "short", "qty": abs(p["qty"] or 0),
                  "entry": p["entry"], "mark": (p["value"] / abs(p["qty"])) if p.get("qty") and p.get("value") else None, "value": p["value"],
                  "upnl": p["upnl"], "funding": p.get("funding_since_open")} for p in (acct.get("positions") or [])]
        st = stats(closed)
        st["fees"] = sum(f["fee"] for f in feed)
        st["gross_closed_pnl"] = sum(f["pnl"] or 0 for f in feed)
        return {"ok": True, "at": D.iso_now(), "venue": "Hyperliquid testnet" if testnet else "Hyperliquid mainnet", "address": addr[:6] + "…" + addr[-4:],
                "equity": acct.get("account_value"), "upnl": acct.get("upnl"), "open": opens, "closed": closed, "feed": feed[-150:][::-1], "stats": st,
                "fills": len(fills), "first": feed[0]["t"] if feed else None}
    return D.CACHE.get(f"desk:live:{addr}:{testnet}", 20, build)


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
def desk() -> dict:
    books = []
    for name in D.RUNNER_ORDER:
        if (D.runner_dir(name) / "journal.jsonl").exists():
            try:
                books.append(paper_book(name))
            except Exception as e:
                books.append({"book": name, "error": f"{type(e).__name__}: {e}", "open": [], "closed": [], "trades": [], "stats": stats([])})
    live = live_account()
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
    return {
        "at": D.iso_now(), "testnet_runner": tn, "live": live,
        "paper": {"books": [{k: b[k] for k in ("book", "stats", "upnl", "exposure", "equity")} | {"open_n": len(b["open"])} for b in books],
                  "stats": stats(every), "upnl": sum(b.get("upnl") or 0 for b in books)},
        "closed": sorted(([*every, *(live.get("closed") or [])]), key=lambda c: c.get("closed") or "")[-600:][::-1],
        "open": sorted([p for b in books for p in b["open"]], key=lambda p: -(p["value"] or 0))[:400],
        "trades": sorted([t for b in books for t in b["trades"]], key=lambda t: t["t"] or "")[-120:][::-1],
        "strategies": strategy_days(), "curves": curves,
    }
