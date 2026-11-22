"""Auto-deleveraging (ADL) risk estimate for the held positions. Read only, alert only: it places nothing, closes nothing, changes no limit.

Why: Hyperliquid auto-deleverages PROFITABLE positions when a liquidation cannot be covered by the insurance fund and the HLP vault. A winning
leg of ours can then be closed at the previous mark price against our will, which takes the hedge off a book that was built to hold it (a carry
leg's pair, the weekend fade). The margin check looks at liquidation prices only, so a position that is safe from liquidation but first in the
ADL queue is invisible to it. This module scores that, per held position, from the account's own state.

Formula (verified 2026-11-22 against Hyperliquid's official docs:
https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging):

    sorting_index = price_gain_factor * (notional_position / account_value)          only while unrealised PnL > 0, else 0

where Hyperliquid's docs state `(mark_price / entry_price) * (notional_position / account_value)` for profitable positions (closed at the
previous mark price). For profitable longs (`mark > entry`), `price_gain_factor = mark_price / entry_price > 1.0`. For profitable shorts
(`entry > mark`), we use the symmetric gain ratio `entry_price / mark_price > 1.0` so short winners rank symmetrically by profit rather than
inverting below 1.0. If `entryPx` is absent from a position payload, `price_gain_factor` falls back to `1 + upnl / (notional - upnl)` when
`notional > upnl`, else `1.0`.

Note on queue rank vs absolute index: we only see our own account, not other traders' books, so the score is an ABSOLUTE sorting index rather
than a percentile rank in Hyperliquid's live queue. With legs capped at 5 % of equity (`notional / account_value ~= 0.05`), the pilot carries
a very low sorting index (~0.05-0.10) compared to high-leverage accounts. Bands below (`ADL_WATCH`, `ADL_HIGH`) flag concentrated profitable
leverage on our own book; only HIGH raises an alert.

Use: python -m apex.adl [address]      (address defaults to HL_MAINNET_ADDRESS, the public account address; no key is read)
"""
from __future__ import annotations

import os
import sys
from typing import Callable, Dict, List, Optional, Sequence, Tuple

ADL_DOCS_URL = "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging"
ADL_FORMULA_VERIFIED = "2026-11-22"
ADL_HIGH = 3.0                           # absolute sorting index: e.g., 2.5x notional/equity up +20 % or 3x in profit
ADL_WATCH = 1.5                          # absolute sorting index: watch band before HIGH
BUILDER_DEX = "xyz"                      # positions on the builder dex are read whatever the account mode, as live.mainnet.account_read does


def _f(x, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if v == v and abs(v) != float("inf") else default


def price_gain_factor(mark_price: float, entry_price: float, side: str = "long", upnl: float = 0.0, notional: float = 0.0) -> float:
    """Profit price factor >= 1.0 for winning positions: `mark / entry` for longs, `entry / mark` for shorts (symmetric gain ratio)."""
    if upnl <= 0.0:
        return 0.0
    if mark_price > 0.0 and entry_price > 0.0:
        if side == "short":
            return entry_price / mark_price if entry_price > mark_price else 1.0
        return mark_price / entry_price if mark_price > entry_price else 1.0
    basis = notional - upnl
    if basis > 0.0:
        return 1.0 + upnl / basis
    return 1.0


def adl_priority(mark_price: float, entry_price: float, notional: float, account_value: float, upnl: float = 1.0,
                 side: str = "long") -> float:
    """Hyperliquid ADL sorting index: price_gain_factor * (notional_position / account_value), 0.0 if not in profit or invalid inputs."""
    if upnl <= 0.0 or account_value <= 0.0 or notional <= 0.0:
        return 0.0
    gain = price_gain_factor(mark_price, entry_price, side=side, upnl=upnl, notional=notional)
    if gain <= 0.0:
        return 0.0
    return gain * (notional / account_value)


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
            side = "long" if q > 0 else "short"
            upnl = _f(p.get("unrealizedPnl"))
            margin = _f(p.get("marginUsed"))
            notional = abs(_f(p.get("positionValue")))
            entry_px = _f(p.get("entryPx"))
            mark_px = (notional / abs(q)) if notional > 0.0 else 0.0
            gain = price_gain_factor(mark_px, entry_px, side=side, upnl=upnl, notional=notional)
            score = adl_priority(mark_px, entry_px, notional, account_value, upnl=upnl, side=side)
            rows.append({"coin": p.get("coin"), "side": side, "upnl": upnl, "margin": margin, "notional": notional,
                         "entry_px": entry_px, "mark_px": mark_px, "price_gain": gain,
                         "pnl_on_margin": upnl / margin if margin > 0 else 0.0,
                         "size_vs_account": notional / account_value if account_value > 0 else 0.0,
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
        return f"ADL estimate (HL formula {ADL_FORMULA_VERIFIED}): none of {len(rows)} positions is in profit, so none is a candidate"
    top = rows[0]
    high = [r["coin"] for r in rows if r["band"] == "HIGH"]
    tail = f"; TOP-RISK band: {', '.join(high[:6])}" if high else "; none in the top-risk band"
    return (f"ADL estimate (HL formula {ADL_FORMULA_VERIFIED}, absolute index): {len(prof)} of {len(rows)} positions in profit, "
            f"highest {top['coin']} {top['score']:.2f} "
            f"({top['price_gain']:.2f}x price factor, {top['size_vs_account']:.2f}x account){tail}")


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
    bad = [f"{r['coin']} {r['side']} is in the top ADL-risk band (index {r['score']:.2f}: {r['price_gain']:.2f}x price factor, "
           f"{r['size_vs_account']:.2f}x account, {r['pnl_on_margin']:+.0%} on margin). "
           f"Hyperliquid deleverages winning positions first at the previous mark price when its insurance cannot cover a liquidation, "
           f"which would close this leg and leave its pair open. Absolute index (check queue indicator on app.hyperliquid.xyz)"
           for r in rows if r["band"] == "HIGH"]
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
        print(f"  {r['coin']:<10} {r['side']:<5} index {r['score']:6.2f}  {r['band']:<5} gain {r['price_gain']:5.2f}x  "
              f"upnl {r['upnl']:+10.2f}  notional {r['notional']:10.2f}")
    print(f"Formula verified {ADL_FORMULA_VERIFIED}; docs: {ADL_DOCS_URL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
