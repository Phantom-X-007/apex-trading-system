"""The morning summary (HL_EDGE section 85): once a day, after 00:00 UTC (08:00 in Bali), a short message to the owner's phone
with the live account's day, its record since tracking began, open risk, the best paper book and anything waiting. Sent only when
phone alerts are set up and the daily summary is on; nothing is sent to the PC screen for it."""
from __future__ import annotations

import time
from typing import Callable, Optional

from apex import alert_config as AC


def _m(v) -> str:
    return "–" if v is None else f"{'+' if v > 0 else '−' if v < 0 else ''}${abs(v):,.2f}"


def _plus(v) -> str:
    """A term added to a sum: "+ $3.00" or "− $3.00", the sign written once (not "+ −$3.00")."""
    return "+ –" if v is None else f"{'−' if v < 0 else '+'} ${abs(v):,.2f}"


def _stamp(iso, clock: bool = True) -> str:
    """A UTC stamp as the desk shows it: day, month and (for a reset) the time, on this PC's clock, which is the owner's (the page
    uses the browser's). The UTC date read a day early every morning in Bali."""
    try:
        from .trading import parse_ms
        ms = parse_ms(iso)
        if ms is None:
            return str(iso or "")[:10]
        lt = time.localtime(ms / 1000)
        return f"{lt.tm_mday} {time.strftime('%b', lt)}" + (time.strftime(" %H:%M", lt) if clock else "")
    except Exception:
        return str(iso or "")[:10]


def _total(w: dict):
    """The period's P&L as the desk's headline has it: realized and open together. Realized alone only when no total could be worked out."""
    return w.get("total_pnl") if w.get("total_pnl") is not None else w.get("net_realized")


def _split(problems) -> tuple:
    """(real-money problems, the others): hl_status.money_first (audit R-063). If that cannot be had, none counts as money and the
    summary reads as before."""
    ps = [str(p) for p in (problems or [])]
    try:
        from apex.hl_status import money_first
        return money_first(ps)
    except Exception:
        return [], ps


def _problem_lines(problems) -> tuple:
    """(real-money lines, other lines). Real-money problems every one and in their own words (as stored, up to 300 characters); the
    others as before: the first 3, 140 characters each, then "..."."""
    money, other = _split(problems)
    head = ([f"REAL MONEY still open ({len(money)}):"] + ["! " + p for p in money]) if money else []
    tail = []
    if other:                                        # the hourly alert tells a problem once: this is its daily reminder while it lasts (lane E1)
        tail.append(f"{'Also still open' if money else 'Still open'} ({len(other)}): " + " | ".join(p[:140] for p in other[:3])
                    + (" | ..." if len(other) > 3 else ""))
    return head, tail


def text(desk: dict, notices: Optional[list] = None, problems: Optional[list] = None) -> str:
    A = desk["mainnet"] if desk.get("active") == "mainnet" else desk["live"]
    tag = "REAL MONEY" if desk.get("active") == "mainnet" else "testnet"
    if not A.get("ok"):                               # the open problems still go out: an unreadable account must not hide them
        return "\n".join([f"APEX daily ({tag}): the account could not be read: {A.get('error')}. Check the Control Center."]
                         + [x for part in _problem_lines(problems) for x in part])
    d1, tr = (A.get("windows") or {}).get("1d") or {}, (A.get("windows") or {}).get("track") or {}
    wr = lambda w: f"{round(100 * w['win_rate'])}% of {w['closed']}" if w.get("win_rate") is not None else f"0 of {w.get('closed', 0)}"
    part = lambda w: f"P&L {_m(_total(w))}" + (f" (realized {_m(w.get('net_realized'))})" if w.get("total_pnl") is not None else " realized")
    risk = desk.get("risk") or {}
    books = sorted((desk.get("paper") or {}).get("books") or [], key=lambda b: -(((b.get("stats") or {}).get("realized") or 0) + (b.get("upnl") or 0)))
    best = books[0] if books else None
    reset = bool(A.get("reset"))
    since = f"Since the reset, {_stamp(A.get('track_since'))}" if reset else f"Since {_stamp(A.get('track_since'), clock=False)}"
    eq = A.get("equity")
    lines = [f"APEX daily · {tag} · equity " + (f"${eq:,.2f}" if isinstance(eq, (int, float)) and eq else "– (the balance could not be read)")]
    money_lines, other_lines = _problem_lines(problems)
    lines += money_lines                                 # real money right under the heading (audit R-063)
    if not d1.get("from_reset"):                         # the 24 hours began after the count did: a period of its own
        lines.append(f"Last 24 h: {part(d1)}, {wr(d1)} won")
    F = desk.get("full") or {}
    full = desk.get("active") != "mainnet" and bool(F.get("ok"))             # the desk's default view is the full stack: so is this summary's
    dd = (f", drawdown {100 * risk['drawdown']:.1f}% of the {100 * risk['max_dd']:.0f}% stop" if risk.get("drawdown") is not None and risk.get("max_dd") else "")
    if full:
        # the parts are counted the same way, so they sum: perp positions on the account (its dollar balances are not positions) and carried legs.
        # The account's positions could not be read: its count, the total and the open P&L are "–", never 0.
        X = F.get("exposure") or {}
        na, nc = X.get("account_positions"), F.get("legs", 0) or 0
        n = (na + nc) if isinstance(na, int) else None
        open_line = (f"Open: {'–' if n is None else n} positions ({'–' if na is None else na} on the account, {nc} carried in simulation), "
                     f"P&L {_m(F.get('upnl'))}" + (f", leverage {X['leverage']:.2f}x full stack" if X.get("leverage") is not None else "") + dd)
    else:
        op = A.get("open")
        open_line = (f"Open: {'–' if op is None else len(op)} positions, P&L {_m(A.get('upnl'))}"
                     + (f", leverage {risk['leverage']:.2f}x" if risk.get("leverage") is not None else "") + dd)
    lines += [f"{since}{' (under 24 h ago)' if d1.get('from_reset') else ''}: {part(tr)}, {wr(tr)} won, funding {_m(tr.get('funding'))}", open_line]
    if full and F.get("total") is not None:                                    # the desk's default headline: the account plus the carried legs
        lines.insert(len(lines) - 1, f"Full stack {since[0].lower() + since[1:]}: P&L {_m(F['total'])} = account {_m(F.get('account'))} real fills "
                     f"{_plus(F.get('carried'))} carried legs, simulated at mainnet prices" + (" (approximate)" if F.get("approximate") else ""))
    elif desk.get("active") != "mainnet" and F and not F.get("ok") and F.get("error"):
        lines.insert(len(lines) - 1, f"Full stack: not available ({F['error']})")
    if A.get("total_error"):
        lines.append("! P&L since the reset: " + A["total_error"])
    if A.get("reset_warning"):
        lines.append("! " + A["reset_warning"])
    if best:
        s = best.get("stats") or {}
        lines.append(f"Best paper book: {best['book']} {_m((s.get('realized') or 0) + (best.get('upnl') or 0))}")
    for n in (notices or [])[:3]:
        lines.append("• " + n.get("text", ""))
    lines += other_lines                                 # the others where they always were
    return "\n".join(lines)


def _open_problems() -> list:
    try:
        from apex.hl_status import open_problems
        return open_problems()
    except Exception:
        return []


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
    notify(text(desk, notices, _open_problems()))    # raises if nothing was delivered: nothing saved, the next hour tries again
    AC.save({**AC.load(), "last_daily": day})
    return "sent"
