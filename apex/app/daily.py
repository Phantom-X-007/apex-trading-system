"""The morning summary (HL_EDGE section 85): once a day, after 00:00 UTC (08:00 in Bali), a short message to the owner's phone
with the live account's day, its record since tracking began, open risk, the best paper book and anything waiting. Sent only when
phone alerts are set up and the daily summary is on; nothing is sent to the PC screen for it."""
from __future__ import annotations

import time
from typing import Callable, Optional

from apex import alert_config as AC


def _m(v) -> str:
    return "–" if v is None else f"{'+' if v > 0 else '−' if v < 0 else ''}${abs(v):,.2f}"


def text(desk: dict, notices: Optional[list] = None) -> str:
    A = desk["mainnet"] if desk.get("active") == "mainnet" else desk["live"]
    tag = "REAL MONEY" if desk.get("active") == "mainnet" else "testnet"
    if not A.get("ok"):
        return f"APEX daily ({tag}): the account could not be read: {A.get('error')}. Check the Control Center."
    d1, tr = (A.get("windows") or {}).get("1d") or {}, (A.get("windows") or {}).get("track") or {}
    wr = lambda w: f"{round(100 * w['win_rate'])}% of {w['closed']}" if w.get("win_rate") is not None else f"0 of {w.get('closed', 0)}"
    risk = desk.get("risk") or {}
    books = sorted((desk.get("paper") or {}).get("books") or [], key=lambda b: -(((b.get("stats") or {}).get("realized") or 0) + (b.get("upnl") or 0)))
    best = books[0] if books else None
    lines = [f"APEX daily · {tag} · equity ${A.get('equity') or 0:,.2f}",
             f"Last 24 h: net {_m(d1.get('net_realized'))}, {wr(d1)} won",
             f"Since {str(A.get('track_since') or '')[:10]}: net {_m(tr.get('net_realized'))}, {wr(tr)} won, funding {_m(tr.get('funding'))}",
             f"Open: {len(A.get('open') or [])} positions, P&L {_m(A.get('upnl'))}" + (f", leverage {risk['leverage']:.2f}x" if risk.get("leverage") is not None else "")
             + (f", drawdown {100 * risk['drawdown']:.1f}% of the {100 * risk['max_dd']:.0f}% stop" if risk.get("drawdown") is not None and risk.get("max_dd") else "")]
    if best:
        s = best.get("stats") or {}
        lines.append(f"Best paper book: {best['book']} {_m((s.get('realized') or 0) + (best.get('upnl') or 0))}")
    for n in (notices or [])[:3]:
        lines.append("• " + n.get("text", ""))
    return "\n".join(lines)


def send_if_due(now: Optional[float] = None, notify: Optional[Callable] = None, build: Optional[Callable] = None) -> str:
    cfg = AC.load()
    if not AC.alert_url() or not cfg.get("daily", True):
        return "off"
    day = time.strftime("%Y-%m-%d", time.gmtime(now if now is not None else time.time()))
    if cfg.get("last_daily") == day:
        return "sent already"
    if build is None:
        from . import data as D, trading as T
        build = lambda: (T.desk(), [n for n in D.strategies().get("notices") or [] if n.get("kind") != "change" or n.get("major")])
    desk, notices = build()
    if notify is None:
        from apex.hl_status import popup as notify
    notify(text(desk, notices))                      # raises if nothing was delivered: nothing saved, the next hour tries again
    AC.save({**AC.load(), "last_daily": day})
    return "sent"
