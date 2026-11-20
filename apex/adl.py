"""Auto-deleveraging (ADL) risk estimate for the held positions. Read only, alert only: it places nothing, closes nothing, changes no limit.

Why: Hyperliquid auto-deleverages PROFITABLE positions when a liquidation cannot be covered by the insurance fund and the HLP vault. A winning
leg of ours can then be closed at the mark price against our will, which takes the hedge off a book that was built to hold it (a carry leg's pair,
the weekend fade). The margin check looks at liquidation prices only, so a position that is safe from liquidation but first in the ADL queue is
invisible to it. This module scores that, per held position, from the account's own state.

Formula (UNVERIFIED: written from memory of Hyperliquid's docs, not checked against the page; docs link: <ADL DOCS URL: paste the page here, and
re-check the formula and the sign convention before anyone relies on a score>):

    priority = (unrealised PnL / margin used) x (notional / account value)          only while unrealised PnL is positive, else 0

The first factor is the position's return on its margin, the second is its size against the whole account (the account's effective leverage
carried by that position). The venue ranks every account's profitable positions in a market on its own version of this, and deleverages from the
top of that queue. We only see our own account, so the score is ABSOLUTE here, not a rank among all traders: the band below says how high it is,
not where we stand. What is not known and is not modelled: the venue's exact leverage term (margin or notional, cross or isolated), how many
traders sit above us, and whether ADL is happening at all. A real ADL event is rare, so a flag is a warning to look, never a forecast.

Bands (UNVERIFIED, placeholders chosen so a 3x carry leg up 30 % of its margin flags): HIGH at or above ADL_HIGH, WATCH at or above ADL_WATCH.
Only HIGH raises an alert. Change them here once the docs are read and a real queue position has been seen.

Use: python -m apex.adl [address]      (address defaults to HL_MAINNET_ADDRESS, the public account address; no key is read)
"""
from __future__ import annotations

import os
import sys
from typing import Callable, Dict, List, Optional, Sequence, Tuple

ADL_DOCS_URL = "<ADL DOCS URL>"          # placeholder: the Hyperliquid docs page on auto-deleveraging, to verify the formula against
ADL_HIGH = 1.0                           # UNVERIFIED placeholder: (upnl / margin) x (notional / account value) at or above this is the top-risk band
ADL_WATCH = 0.4                          # UNVERIFIED placeholder
BUILDER_DEX = "xyz"                      # positions on the builder dex are read whatever the account mode, as live.mainnet.account_read does


def _f(x, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if v == v and abs(v) != float("inf") else default


def adl_priority(upnl: float, margin: float, notional: float, account_value: float) -> float:
    """The estimate above. 0.0 for a position that is not in profit, and for any input that makes the ratio meaningless (no margin, no account value)."""
    if upnl <= 0.0 or margin <= 0.0 or account_value <= 0.0 or notional <= 0.0:
        return 0.0
    return (upnl / margin) * (notional / account_value)


def band_of(score: float, high: float = ADL_HIGH, watch: float = ADL_WATCH) -> str:
    return "HIGH" if score >= high else ("WATCH" if score >= watch else "low")


def estimate(states: Sequence[dict], account_value: Optional[float] = None, high: float = ADL_HIGH, watch: float = ADL_WATCH) -> List[dict]:
    """One row per open position, highest score first. states: clearinghouseState answers (the default dex, and the builder dex if held).
    account_value: the account's equity; given none, the first state's marginSummary.accountValue (under a unified account the caller passes the
    spot USDC equity instead, as live.mainnet.account_read does)."""
    if account_value is None:
        account_value = max((_f((s.get("marginSummary") or {}).get("accountValue")) for s in states if isinstance(s, dict)), default=0.0)
    rows = []
    for s in states:
        for a in (s or {}).get("assetPositions") or []:
            p = a.get("position") or {}
            q = _f(p.get("szi"))
            if not q:
                continue
            upnl, margin, notional = _f(p.get("unrealizedPnl")), _f(p.get("marginUsed")), abs(_f(p.get("positionValue")))
            score = adl_priority(upnl, margin, notional, account_value)
            rows.append({"coin": p.get("coin"), "side": "long" if q > 0 else "short", "upnl": upnl, "margin": margin, "notional": notional,
                         "pnl_on_margin": upnl / margin if margin > 0 else 0.0, "size_vs_account": notional / account_value if account_value > 0 else 0.0,
                         "score": score, "band": band_of(score, high, watch)})
    return sorted(rows, key=lambda r: -r["score"])


def read_states(address: str, post: Optional[Callable] = None) -> List[dict]:
    """The account's clearinghouse states, default dex then the builder dex: two public info reads, no signing, no key."""
    if post is None:
        from .hl_data import post as _post
        post = _post
    out = [post({"type": "clearinghouseState", "user": address})]
    out.append(post({"type": "clearinghouseState", "user": address, "dex": BUILDER_DEX}))
    return [s for s in out if isinstance(s, dict)]


def status_line(rows: Sequence[dict]) -> str:
    """One line for the status page: how many positions are in profit, the highest score, and what is in the top band."""
    if not rows:
        return "ADL estimate: no open positions"
    prof = [r for r in rows if r["score"] > 0]
    if not prof:
        return f"ADL estimate (unverified formula): none of {len(rows)} positions is in profit, so none is a candidate"
    top = rows[0]
    high = [r["coin"] for r in rows if r["band"] == "HIGH"]
    tail = f"; TOP-RISK band: {', '.join(high[:6])}" if high else "; none in the top-risk band"
    return (f"ADL estimate (unverified formula): {len(prof)} of {len(rows)} positions in profit, highest {top['coin']} {top['score']:.2f} "
            f"({top['pnl_on_margin']:+.0%} on margin, {top['size_vs_account']:.1f}x the account){tail}")


def adl_lines(address: Optional[str] = None, post: Optional[Callable] = None, account_value: Optional[float] = None) -> Tuple[List[str], List[str]]:
    """(lines, problems) as hl_status's other readers return them. A problem only for a position in the HIGH band. An unreadable account is a line,
    not a problem: this is an estimate on top of the margin check, and must never add its own failure to the page."""
    address = (address or os.environ.get("HL_MAINNET_ADDRESS", "")).strip()
    if not address:
        return [], []
    try:
        rows = estimate(read_states(address, post), account_value)
    except (OSError, RuntimeError, ValueError, KeyError) as e:
        return [f"ADL estimate: the account could not be read ({type(e).__name__})"], []
    bad = [f"{r['coin']} {r['side']} is in the top ADL-risk band (score {r['score']:.2f}: {r['pnl_on_margin']:+.0%} on its margin, {r['size_vs_account']:.1f}x the account). "
           f"Hyperliquid deleverages winning positions first when its insurance cannot cover a liquidation, which would close this leg and leave its pair open. "
           f"Estimate from an unverified formula: check app.hyperliquid.xyz" for r in rows if r["band"] == "HIGH"]
    return [status_line(rows)], bad


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    address = argv[0] if argv else os.environ.get("HL_MAINNET_ADDRESS", "")
    if not address:
        print("usage: python -m apex.adl <account address>   (or set HL_MAINNET_ADDRESS)", file=sys.stderr)
        return 2
    rows = estimate(read_states(address))
    print(status_line(rows))
    for r in rows:
        print(f"  {r['coin']:<10} {r['side']:<5} score {r['score']:6.2f}  {r['band']:<5} upnl {r['upnl']:+10.2f}  margin {r['margin']:9.2f}  notional {r['notional']:10.2f}")
    print(f"Formula unverified; docs: {ADL_DOCS_URL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
