"""Account P&L reconciliation: what a runner's own record says it made over a window, against what Hyperliquid says (read-only, alert-only).

Why a new file and not apex/fund/ledger_verify.py: that file is the stand-alone hash-chain checker for the paper ledger. Its promise is "standard
library only, nothing else from APEX", and apex/fund/ledger.py lists it in CODE, so editing it changes the code hash written into every ledger line
(2026-11-20). This one reads a real account, so it needs requests-style posting and the repo's constants, and lives beside it.

For one account address and a window it compares three things, each as ledger against Hyperliquid, each with its own difference:
  closed_pnl      the runner's realised P&L              against  sum of closedPnl in userFillsByTime
  fees            the fees the runner charged itself     against  sum of fee in userFillsByTime
  funding         the funding the runner booked          against  sum of delta.usdc in userFunding
  equity_change   the runner's equity change, transfers  against  the change in the exchange's accountValue (plain account), net of deposits and
                  left out                                         withdrawals read from userNonFundingLedgerUpdates
  equity_level    the runner's last equity               against  the account's equity now (unified account only, see below)
A part whose ledger side is not written down by the runner (the journal carries equity, not always fees or funding) is UNKNOWN, never OK. A part
over its tolerance is FLAG. Nothing here sends an order, signs, or writes anywhere but state/fund/ledger_verify.json; a FLAG is only a line for the
owner to read.

Unified account (as live.mainnet.account_read, measured on the testnet 2026-11-17): the dollars live in the spot wallet and the perp accountValue
is only the margin posted from them, so the account's equity is the spot USDC, never the two added; if the spot dollars do not cover the perp
value this is not that picture and the equity is not read. The exchange keeps no history of the spot USDC total, so for a unified account the
accountValue CHANGE cannot be taken from the exchange: equity_change is UNKNOWN and equity_level (spot USDC now against the runner's last
equity) stands in for it, counted only when the runner's last equity is recent.

Every network call goes through the injectable `post(url, json=body, timeout=)` (requests.post's shape), so tests run offline.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from ..desk.execution import HL_TESTNET_API
from ..live.hl_core_exec import HL_MAINNET_INFO
from ..fsutil import write_durable
from . import nav as _nav

OUT = Path("state/fund/ledger_verify.json")
TESTNET_INFO = HL_TESTNET_API + "/info"
UNIFIED = "unifiedAccount"                       # live.mainnet.UNIFIED
USDC = ("USDC",)

# The tolerance, named so a reader can see what "close" means: a part is FLAG when its difference is larger than BOTH
TOL_ABS_USD = 1.0                                # a dollar: rounding in fees and marks across thousands of fills stays far under this
TOL_REL = 0.002                                  # 0.2 % of the window's starting equity (or of the part's own size where that is larger)
RECENT_S = 2 * 3600                              # equity_level only counts where the runner's last equity is no older than this
PAGE_CAP = 60                                    # pages of a history read; 2000 fills a page, so this is far past any real window
RESET_EVENTS = ("reset", "transfer", "deposit", "withdrawal", "refund")      # hl_scoreboard.RESET_EVENTS, the journal's own markers

OK, FLAG, UNKNOWN = "OK", "FLAG", "UNKNOWN"


@dataclass
class Part:
    name: str
    ledger: Optional[float]
    hl: Optional[float]
    diff: Optional[float]
    tol: float
    status: str
    note: str = ""


def tolerance(scale: float) -> float:
    """The most a part may differ and still be OK: the larger of TOL_ABS_USD and TOL_REL of the scale."""
    return max(TOL_ABS_USD, TOL_REL * abs(scale))


def compare(name: str, ledger: Optional[float], hl: Optional[float], scale: float, note: str = "") -> Part:
    tol = tolerance(scale)
    if ledger is None or hl is None:
        return Part(name, ledger, hl, None, tol, UNKNOWN, note or ("the runner does not record this" if ledger is None else "Hyperliquid's side could not be read"))
    d = float(ledger) - float(hl)
    return Part(name, float(ledger), float(hl), d, tol, FLAG if abs(d) > tol else OK, note)


# ------------------------------------------------------------------------------------------------ Hyperliquid's side
def _info(post: Callable, url: str, body: dict) -> Any:
    r = post(url, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def fills_between(address: str, t0_ms: int, t1_ms: int, post: Callable, url: str) -> Tuple[float, float, int]:
    """(sum of closedPnl, sum of fees, number of fills) in [t0, t1]. Pages by time (the venue returns the oldest 2000 first) and drops repeats."""
    seen, closed, fees, start = set(), 0.0, 0.0, int(t0_ms)
    for _ in range(PAGE_CAP):
        rows = _info(post, url, {"type": "userFillsByTime", "user": address, "startTime": start, "endTime": int(t1_ms), "aggregateByTime": False}) or []
        new = 0
        for f in rows:
            key = (f.get("tid"), f.get("hash"), f.get("time"), f.get("oid"), f.get("coin"), f.get("sz"), f.get("px"))
            if key in seen:
                continue
            seen.add(key)
            new += 1
            closed += float(f.get("closedPnl") or 0.0)
            fees += float(f.get("fee") or 0.0)           # a rebate is a negative fee, so it nets off as the exchange nets it
        if len(rows) < 2000 or not new:
            break
        start = max(int(f["time"]) for f in rows)        # same-millisecond rows are caught by the repeat check
    return closed, fees, len(seen)


def funding_between(address: str, t0_ms: int, t1_ms: int, post: Callable, url: str) -> Tuple[float, int]:
    """(sum of funding payments in USDC, count). Positive is received. Paged by time, repeats dropped."""
    seen, total, start = set(), 0.0, int(t0_ms)
    for _ in range(PAGE_CAP):
        rows = _info(post, url, {"type": "userFunding", "user": address, "startTime": start, "endTime": int(t1_ms)}) or []
        new = 0
        for r in rows:
            d = r.get("delta") or {}
            key = (r.get("time"), d.get("coin"), d.get("usdc"))
            if key in seen:
                continue
            seen.add(key)
            new += 1
            total += float(d.get("usdc") or 0.0)
        if len(rows) < 500 or not new:
            break
        start = max(int(r["time"]) for r in rows)
    return total, len(seen)


def transfers_between(address: str, t0_ms: int, t1_ms: int, post: Callable, url: str) -> Tuple[float, List[str]]:
    """(net deposits less withdrawals in USDC, the other ledger-update types seen). Other types (internal and sub-account transfers, spot moves)
    are named, not guessed at: they could move the account value, and the caller says so."""
    rows = _info(post, url, {"type": "userNonFundingLedgerUpdates", "user": address, "startTime": int(t0_ms), "endTime": int(t1_ms)}) or []
    net, other = 0.0, set()
    for r in rows:
        d = r.get("delta") or {}
        kind = str(d.get("type") or "")
        if kind == "deposit":
            net += float(d.get("usdc") or 0.0)
        elif kind == "withdraw":
            net -= float(d.get("usdc") or 0.0) + float(d.get("fee") or 0.0)
        elif kind in ("accountClassTransfer", "spotTransfer", "internalTransfer", "subAccountTransfer", "send", "vaultDeposit", "vaultWithdraw"):
            other.add(kind)
    return net, sorted(other)


def account_value_change(address: str, t0_ms: int, t1_ms: int, post: Callable, url: str) -> Optional[float]:
    """The change in the perp accountValue between the history points at or before t0 and at or before t1, from the exchange's portfolio history.
    None where the history does not reach back to t0 or has no point (a younger account): then there is nothing to compare, not a zero."""
    ports = _info(post, url, {"type": "portfolio", "user": address}) or []
    best: Optional[List[List[float]]] = None
    for name, body in ports:
        if name == "perpAllTime" or (name == "allTime" and best is None):
            best = (body or {}).get("accountValueHistory") or []
    if not best:
        return None
    pts = sorted((int(t), float(v)) for t, v in best)
    before0 = [p for p in pts if p[0] <= t0_ms]
    before1 = [p for p in pts if p[0] <= t1_ms]
    if not before0 or not before1:
        return None
    return before1[-1][1] - before0[-1][1]


def account_mode(address: str, post: Callable, url: str) -> str:
    return str(_info(post, url, {"type": "userAbstraction", "user": address})).strip('"')


def equity_now(
    address: str,
    post: Callable,
    url: str,
    mode: str,
    *,
    hedge_path: Optional[Path] = None,
) -> float:
    """The account's equity as live.mainnet.MainnetVenue.account reads it: the perp accountValue, or under a unified
    account the spot USDC plus any active spot-hedge sleeve HYPE valued strictly at mid (never perp + spot USDC).
    Raises where spot dollars do not cover the perp value, the answer carries no accountValue, or sleeve HYPE has no mid."""
    st = _info(post, url, {"type": "clearinghouseState", "user": address})
    ms = st.get("marginSummary") if isinstance(st, dict) else None
    if not isinstance(ms, dict) or ms.get("accountValue") in (None, ""):
        raise RuntimeError("the account's answer carried no accountValue: not reading an equity from it")
    perp = _nav.to_decimal(ms["accountValue"], "accountValue")
    if mode != UNIFIED:
        return float(perp)
    spot = _info(post, url, {"type": "spotClearinghouseState", "user": address}) or {}
    balances = spot.get("balances") or []
    outside = _nav.load_hedge_outside(hedge_path)
    mids = None
    if outside is not None and _nav.sleeve_spot_qty(balances, hedge_outside=outside) > _nav.ZERO:
        mids = _info(post, url, {"type": "allMids"}) or {}
    total, _, _ = _nav.unified_nav(
        perp,
        balances,
        mids=mids,
        hedge_outside=outside,
        dollar_coins=USDC,
    )
    return float(total)


# ------------------------------------------------------------------------------------------------ the runner's side
def _naive_ms(t) -> int:
    import pandas as pd
    ts = pd.Timestamp(t)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")                       # the runners write naive UTC
    return int(ts.timestamp() * 1000)


def ledger_window(journal: Path, t0_ms: int, t1_ms: int) -> dict:
    """What a runner's journal.jsonl says for the window: its equity at the last cycle at or before each end, the cycles between, the realised
    P&L, fees and funding where its lines carry them ("closed_pnl", "fees", "funding" summed over cycles inside the window), and the equity moves
    that a journal event marks as a reset or transfer (left out of the P&L, as hl_scoreboard.runner_row leaves them out). Missing figures are None."""
    eq: List[Tuple[int, float]] = []
    marked: List[int] = []
    sums: Dict[str, Optional[float]] = {"closed_pnl": None, "fees": None, "funding": None}
    p = Path(journal)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                j = json.loads(line)
                if not j.get("ran"):
                    continue
                t = _naive_ms(j["ran"])
                if str(j.get("event") or "").lower() in RESET_EVENTS or j.get("reset") or j.get("transfer"):
                    marked.append(t)
                if j.get("equity"):
                    eq.append((t, float(j["equity"])))
                if t0_ms < t <= t1_ms:
                    for k in sums:
                        if j.get(k) is not None:
                            sums[k] = (sums[k] or 0.0) + float(j[k])
            except (ValueError, TypeError):
                continue
    eq.sort()
    start = [e for e in eq if e[0] <= t0_ms][-1:]
    inside = [e for e in eq if t0_ms < e[0] <= t1_ms]
    path = start + inside
    out: dict = {"cycles": len(inside), "start_equity": None, "end_equity": None, "end_at": None, "equity_change": None, **sums}
    if len(path) >= 2:
        change = 0.0
        for (ta, a), (tb, b) in zip(path, path[1:]):
            if any(ta < m <= tb for m in marked):
                continue                                 # an explicit reset or transfer: its move is not P&L
            change += b - a
        out.update(start_equity=path[0][1], end_equity=path[-1][1], end_at=path[-1][0], equity_change=change)
    return out


# ------------------------------------------------------------------------------------------------ the check
def reconcile(address: str, journal: Path, t0_ms: int, t1_ms: int, post: Callable = requests.post, testnet: bool = True,
              now_ms: Optional[int] = None) -> dict:
    """The five parts for one account and window. Reads only. A network failure in one part makes that part UNKNOWN with the error, not the whole run."""
    url = TESTNET_INFO if testnet else HL_MAINNET_INFO
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    led = ledger_window(journal, t0_ms, t1_ms)
    scale = led["start_equity"] or led["end_equity"] or 0.0
    parts: List[Part] = []
    errors: List[str] = []

    def safe(label: str, fn: Callable):
        try:
            return fn()
        except Exception as e:                           # a part that cannot be read is UNKNOWN, and says why
            errors.append(f"{label}: {type(e).__name__}: {str(e)[:160]}")
            return None

    fills = safe("userFillsByTime", lambda: fills_between(address, t0_ms, t1_ms, post, url))
    fund = safe("userFunding", lambda: funding_between(address, t0_ms, t1_ms, post, url))
    mode = safe("userAbstraction", lambda: account_mode(address, post, url))
    parts.append(compare("closed_pnl", led["closed_pnl"], fills[0] if fills else None, scale, f"{fills[2]} fills" if fills else ""))
    parts.append(compare("fees", led["fees"], fills[1] if fills else None, scale,
                         "fees as the exchange charged them (a rebate is negative)" if fills else ""))
    parts.append(compare("funding", led["funding"], fund[0] if fund else None, scale, f"{fund[1]} payments" if fund else ""))
    if mode == UNIFIED:
        parts.append(Part("equity_change", led["equity_change"], None, None, tolerance(scale), UNKNOWN,
                          "unified account: the exchange keeps no history of the spot USDC total, so its change cannot be read; see equity_level"))
        hedge_path = Path(journal).parent / _nav.HEDGE_FILE if journal else None
        has_hedge = _nav.load_hedge_outside(hedge_path) is not None
        now_eq = safe("equity_now", lambda: equity_now(address, post, url, mode, hedge_path=hedge_path))
        recent = led["end_at"] is not None and 0 <= now_ms - led["end_at"] <= RECENT_S * 1000 and t1_ms >= led["end_at"]
        if now_eq is not None and not recent:
            parts.append(Part("equity_level", led["end_equity"], now_eq, None, tolerance(scale), UNKNOWN,
                              "the runner's last equity is not recent, so it is not comparable to the account now"))
        else:
            lvl_note = (
                "spot USDC + sleeve HYPE now against the runner's last equity"
                if has_hedge
                else "spot USDC now against the runner's last equity"
            )
            parts.append(compare("equity_level", led["end_equity"], now_eq, scale, lvl_note))
    else:
        change = safe("portfolio", lambda: account_value_change(address, t0_ms, t1_ms, post, url)) if mode is not None else None
        net, other = (0.0, [])
        got = safe("userNonFundingLedgerUpdates", lambda: transfers_between(address, t0_ms, t1_ms, post, url)) if change is not None else None
        if got:
            net, other = got
        hl = None if change is None or got is None else change - net
        note = f"accountValue change {change:+.2f} less net deposits {net:+.2f}" if hl is not None else ""
        if other:
            note += "; other ledger updates in the window (" + ", ".join(other) + ") may move the value"
        parts.append(compare("equity_change", led["equity_change"], hl, scale, note))
        parts.append(Part("equity_level", None, None, None, tolerance(scale), UNKNOWN, "only for a unified account"))
    flagged = [p.name for p in parts if p.status == FLAG]
    unknown = [p.name for p in parts if p.status == UNKNOWN]
    # the address is shortened: this file goes to the evidence backup (security review, 2026-11-20)
    return {"address": (address[:6] + "…" + address[-4:]) if len(address) > 12 else address, "testnet": testnet, "mode": mode, "from_ms": int(t0_ms), "to_ms": int(t1_ms), "checked_at_ms": now_ms,
            "ledger": led, "parts": [asdict(p) for p in parts], "flagged": flagged, "unknown": unknown, "errors": errors,
            "status": FLAG if flagged else (UNKNOWN if len(unknown) == len(parts) else OK),
            "tolerance": {"abs_usd": TOL_ABS_USD, "rel_of_equity": TOL_REL}}


def status_line(rep: Optional[dict]) -> str:
    """One line for the daily report: the verdict, and the parts behind it."""
    if not rep:
        return "ledger reconciliation: not run"
    n = len(rep.get("parts") or [])
    known = n - len(rep.get("unknown") or [])
    if rep["status"] == FLAG:
        worst = max((p for p in rep["parts"] if p["status"] == FLAG), key=lambda p: abs(p["diff"]))
        return (f"ledger reconciliation: FLAG {', '.join(rep['flagged'])}; worst {worst['name']} off by {worst['diff']:+.2f} USD "
                f"(tolerance {worst['tol']:.2f}); {known} of {n} parts checkable")
    if rep["status"] == UNKNOWN:
        return f"ledger reconciliation: UNKNOWN, none of {n} parts could be checked" + (f" ({rep['errors'][0]})" if rep.get("errors") else "")
    return f"ledger reconciliation: OK, {known} of {n} parts within tolerance" + (f"; unchecked: {', '.join(rep['unknown'])}" if rep.get("unknown") else "")


def run(address: str, journal: Path, hours: float = 24.0, testnet: bool = True, post: Callable = requests.post,
        out: Path = OUT, now_ms: Optional[int] = None) -> dict:
    """The last `hours` for one account, written to state/fund/ledger_verify.json. The only file this writes."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    rep = reconcile(address, journal, now_ms - int(hours * 3600_000), now_ms, post=post, testnet=testnet, now_ms=now_ms)
    rep["line"] = status_line(rep)
    write_durable(out, rep)
    return rep


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    a = argparse.ArgumentParser(description="Read-only: the runner's P&L against Hyperliquid's own record for one account.")
    a.add_argument("address")
    a.add_argument("journal", help="the runner's journal.jsonl, e.g. state/hl_core_exec/stack/testnet/journal.jsonl")
    a.add_argument("--hours", type=float, default=24.0)
    a.add_argument("--mainnet", action="store_true", help="read the mainnet info endpoint instead of the testnet's")
    r = a.parse_args(argv)
    print(run(r.address, Path(r.journal), r.hours, testnet=not r.mainnet)["line"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
