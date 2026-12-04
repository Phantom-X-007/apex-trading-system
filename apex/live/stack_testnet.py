"""An opt-in Hyperliquid TESTNET copy of one stack runner, for real execution data. There is no mainnet path here.

APEX_STACK_TESTNET=<runner> (one of RUNNERS, unset by default) runs that one runner a second time each hour on the testnet, in
state/hl_core_exec/<runner>/testnet. Its paper book runs on as before, so its record has no gap, and every other runner stays on paper.
Keys come only from HL_TESTNET_ADDRESS (the testnet account) and HL_TESTNET_KEY (a testnet API wallet). The scheduled task has neither
unless the owner sets them, and without them the copy does not start.

Guards:
  - The exchange is built by testnet_check.make_exchange: ccxt sandbox mode, every API URL the testnet's, and nothing but an order or a
    cancel by client id can be signed and sent. Each order checks the URL and sandbox mode again just before it goes.
  - Start is refused when the account holds a position, spot HYPE or an open order this runner did not make. owned.json keeps its client
    order ids and what the account held after its last cycle; the account's fills under those ids since then explain any change.
  - A refusal on the account or the URL is written to REFUSED and holds the testnet copy until the owner reads it and deletes the file.
    Nothing is retried blindly, and the paper book goes on.
    With the owner's file state/testnet/EXCH_STOPS the copy rehearses the protective stops that rest on the exchange (exch_stops.py,
    built for the mainnet pilot): after each pass one reduce-only stop for every real position, at its real (geared) size. Those orders,
    known by their client ids, are the one kind of open order the start check accepts, and a fill of one counts as this runner's own.
    With no file and none recorded as resting, nothing of this runs and any open order refuses the start, as before.
  - Markets the testnet does not list (its meta, read at start), builder (xyz:) markets among them, stay on a paper venue in
    testnet/shadow at mainnet prices. Their P&L counts in the book's equity, so its limits see the whole book, but they are reported apart.

Real fills (price, size, fee, slippage against the mid at the decision) go to state/hl_core_exec/<runner>/testnet_fills.jsonl.

Two ways to run it. With the three variables set for the scheduled tick, stack_exec.hourly() runs the copy after the paper pass. Or, keeping
the key out of every stored environment, set them in one PowerShell window and leave it open:
    python -m apex.live.stack_testnet --loop      one pass now, then one each hour

The order path (docs/ARCHITECTURE_REVIEW.md section B). The loop keeps one exchange object for its process (B4, shared_exchange). With the
owner's file state/testnet/BATCH a cycle's real perp orders go in one signed action (B5, submit_many); with no file every order goes alone
through submit, as it always has. Each pass's status records where its time went (timing: open_s, run_s, first_order_s, per_order_s).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import secrets
import shutil
import time
from decimal import Decimal
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd
import requests

from ..desk.execution import (tiered_cost_bp, BATCH_MAX, BOOK_SKIP, HL_TESTNET_API, LEG_FILLED, LEG_REFUSED, LEG_UNSENT, MAX_SLIPPAGE, TIER_SKIP, VENUE_SKIP, BatchLeg, Fill,
                              HyperliquidTestnetVenue, Order, Venue, batch_on, price_band_breach, send_batch, sent_price)
from . import exch_stops as xs
from . import hl_core_exec as hx
from . import inflight
from . import testnet_check as tc

ENV = "APEX_STACK_TESTNET"
from ..runner_names import STACK_RUNNERS as RUNNERS  # noqa: E402  (one list, apex/runner_names.py)    # stack_max_1k: stack_max concentrated for a $1,000 account
SUB = "testnet"
FILLS = "testnet_fills.jsonl"
SHADOW_FILLS = "shadow_fills.jsonl"
OWNED = "owned.json"
# Testnet spot HYPE is not a market: on 2026-11-09 its reference price was about $4,000 against a perp at about $83, with almost no bids near it.
# So the HYPE hedge (spot and perp) stays on the paper shadow book, and only the crypto perp legs trade for real. Spot HYPE in the account is left alone.
PAPER_ON_TESTNET = frozenset({hx.HEDGE_COIN})
MIN_ORDER_USD = 10.0          # Hyperliquid's minimum order value; a smaller resize is skipped and logged, not sent to fail every hour
# A reduce-only order whose gap is at least this share of the minimum is sent at the minimum instead, never past closing the position, so a
# leg's stuck residual is at most half the minimum rather than all of it. It can only take exposure off. Opening orders are never rounded up.
ROUND_UP_FROM = 0.5
SKIPPED = "testnet_skipped.jsonl"
# Spot USDC is not in the perp account's value, so the book would be sized without it (2026-11-09: $300 of $1,000 there, a 70 % first build).
# With the HYPE hedge on the paper shadow the copy needs none, and it does not start while more than this share of equity (or $10) sits there.
SPOT_USDC_MAX_SHARE = 0.01
REFUSED = "REFUSED"
# A testnet market with nobody on the other side (TAO, 2026-11-10: the same sell failed every hour). Its leg goes to the paper shadow for
# a day, where it stays until closed, like a market the testnet does not list. A coin held for real is never moved.
NO_BOOK = "no_book.json"
NO_BOOK_HOURS = 24
NO_BOOK_ERROR = "could not immediately match"
# Thin testnet books (owner, 2026-11-17: "they should all fill correctly even on thin books"). A market order here is an immediate-or-cancel
# limit at the mid moved by MAX_SLIPPAGE (0.5 %). On a thin book the nearest resting order is often further than that, so the whole order was
# rejected, counted as a failure, and the market moved to the paper shadow for a day. Now the book is read first: the order is sent with just
# enough slippage to reach the size it needs, up to OPEN_SLIP_MAX for an order that adds exposure (inside the 1 % price band, which still
# applies) and CLOSE_SLIP_MAX for one that only reduces it. If nothing rests inside that, the order is not sent at all (BOOK_SKIP).
OPEN_SLIP_MAX = 0.009
CLOSE_SLIP_MAX = 0.02
# Hyperliquid limits a position's size by the leverage set for its market, and the testnet's limits are small (AVAX and ICP stopped at about
# $10,000 at 10x, 2026-11-17 06:52, at gear 5 on the $203k account). The market's cross leverage is stepped down one notch, which raises the
# limit and the margin the position posts (the 80 % margin ceiling still applies), and the order goes again next cycle (TIER_SKIP).
TIER_ERROR = "exceed maximum position size for current leverage"
LEV_STEPS = (20, 10, 5, 3, 2, 1)
# A leg on the paper shadow used to stay there until the strategy closed it, and a market whose order found nobody stayed off the account
# for a day (NO_BOOK_HOURS), so a market with a working book could sit in simulation for days (BTC since 2026-11-15; owner, 2026-11-17:
# "it shouldn't be shadowed and make our data stale and not trade the signal"). Now each hourly pass reads the book of every simulated leg
# the testnet lists in cross margin: when each side holds at least READMIT_COVER of the leg at this gear inside OPEN_SLIP_MAX, the testnet's
# price is within READMIT_GAP of mainnet's, and READMIT_WAIT_H have passed since an order of its found nobody, the shadow closes its leg on
# paper and the account opens it for real in the same pass. At most READMIT_MAX markets a pass.
READMIT_COVER = 0.5
READMIT_GAP = 0.05
READMIT_WAIT_H = 2.0
READMIT_MAX = 6
# A leg the account did not take whole when it was brought back (its size limit, the order gate, the margin line) is not tried again for
# READMIT_BACKOFF_H, doubling with each refusal up to READMIT_BACKOFF_MAX_H; a leg that moves whole clears its count. Kept in
# READMIT_BACKOFF. Without it a leg the account kept refusing forced about one full-book pass an hour (review of lane A, 2026-11-18).
READMIT_BACKOFF = "readmit_backoff.json"
READMIT_BACKOFF_H = 24.0
READMIT_BACKOFF_MAX_H = 7 * 24.0
RETURNING = "returning.json"   # the legs this pass is bringing back, until settle_returns: a pass that died leaves them for the next to settle
SHADOW_DAY = "shadow_only_day.json"     # the shadow-only passes' own day and day start, so the day-loss limit works across UTC midnight
SHADOW_TRIP = "shadow_only_trip.json"   # a limit tripped in a shadow-only pass: the shadow's legs are flat until an ok pass judges the account
SHADOW_ONLY_MAX_H = 24.0       # a shadow-only pass values the account as last seen; past this since that sight, it stops and says so
GEAR_TRADED = "gear_traded.json"   # when a full cycle last reached its orders, and at which gear (apex.app.data.glide_wait)
# An opening order larger than its book fills in part and the rest waits for the next pass that trades, which without a signal change can
# be hours away. A pass that left such a remainder asks the next hourly pass to trade as well, at most PARTIAL_TRIES hours running for
# one market, so a leg the book can take in two or three slices is whole within two or three hours and one it cannot take is left alone.
# A real leg balance_real closes so the shadow can carry it reaches the shadow when the next pass opens (drop_no_book, or balance_real for
# an isolated-only market), but only if that pass trades; one that only watched left the leg on neither book until the schedule or a
# signal traded again (finding 6, 2026-11-18). HANDOFF names the legs closed for the shadow; the next pass trades if one is not yet there.
HANDOFF = "handoff.json"
PARTIAL = "partial.json"
PARTIAL_TRIES = 3
PARTIAL_SHARE = 0.9
# Whole closes the testnet book cannot take (2026-11-18: MORPHO, AERO, XPL and WLFI, $4-8k each, nothing inside CLOSE_SLIP_MAX for five
# and more hourly passes, while each paid 500-1,300 %/yr of testnet funding: about $12 an hour on MORPHO alone). A book skip is not a
# failure, so the cycle counts as done and nothing retries the close until the book next trades (up to RUN_EVERY_H), and hl_status, which
# alerts on failed orders only, said nothing. Each pass now records, per coin, the clock hours in which a whole close found nothing to
# trade against (STUCK, a record only: no order changes), and hl_status alerts from the STUCK_AFTER_H-th such hour.
# The retry itself is no longer behind a switch: a reduction the book could not take is due the next hour (stack_exec.reduce_skips).
# NEEDS OWNER GO: with the owner's file EXIT_SWITCH (absent by default) such a close, from the STUCK_AFTER_H-th failed hour on, may
# pay STUCK_STEPS (3 %, 4 %, then 5 %) instead of CLOSE_SLIP_MAX. Only an order
# that takes the whole position off is widened; a trim or an opening order keeps OPEN_SLIP_MAX. Splitting the close would not help: the
# immediate-or-cancel order already takes whatever rests inside its band, and these were skipped because nothing rested there at all.
# Why 5 %: against the leg's testnet funding at about 0.15 %/h (MORPHO, 2026-11-18), 5 % once is about 33 hours of what it pays held, and
# the closes had been stuck 7 hours with nothing arriving; past 5 % the price is no longer a testnet market worth recording a fill at.
EXIT_SWITCH = Path("state/testnet/EXIT_ESCALATE")
STUCK = "stuck_exits.json"
STUCK_AFTER_H = 2
STUCK_STEPS = (0.03, 0.04, 0.05)
STUCK_SLIP_MAX = STUCK_STEPS[-1]
# Testnet funding is not mainnet's (2026-11-18 02:11-11:20: the account paid -$479 of testnet funding where mainnet's rates on the same
# positions came to about +$4). The strategy's carry holds the side mainnet pays, and its funding stop (stack_exec.funding_stop_update)
# reads mainnet's rates, as it should, so nothing sees the testnet's. Ten legs paid 0.1 %/h or more against them (MORPHO, CC, WLFI, AERO,
# JUP, TAO, PONS, XPL, LIT, PYTH), most of them legs readmit() had just brought back to the account.
# NEEDS OWNER GO: with the owner's file FUNDING_SWITCH (absent by default) each hourly pass reads the testnet's own funding, and a real leg
# that paid TN_FUNDING_RATE or more against its side for TN_FUNDING_PRINTS hourly prints in a row is moved to the paper shadow, the path a
# market with no book takes: closed on the account this pass (balance_real), carried by the shadow at mainnet prices and funding from the
# next, which trades at once so the leg is held nowhere for at most an hour. readmit() keeps it there for TN_FUNDING_HOLD_H, and after that
# while the testnet still charges its side half the rate. Its target, signal and weight are untouched: only which book holds it changes.
# TN_FUNDING_RATE and the two prints are the registered funding stop's own numbers (0.1 %/h, about 876 %/yr).
FUNDING_SWITCH = Path("state/testnet/FUNDING_SHADOW")
TN_FUNDING = "testnet_funding.json"
TN_FUNDING_RATE = 0.001
TN_FUNDING_PRINTS = 2
TN_FUNDING_HOLD_H = 24.0
SLIP_ROOM = 0.0005            # sent this much past the level the book shows, since the book moves between the read and the order
# A testnet market whose own prices sit away from its oracle (BTC, 2026-11-15: every order "Price too far from oracle"). Its opening
# orders cannot fill either, so it goes to the shadow for a day like a market with no book.
ORACLE_ERROR = "too far from oracle"
STATUS = "testnet_status.json"
MAX_CLOIDS = 20_000
# Gear (owner, 2026-11-15: "use the $1000 properly, max it out"): every real testnet leg is this many times what the runner's rules size it at.
# The runner sees the account's real equity and its real legs divided by the gear, so its targets, limits and order gate work in the same units
# as on paper, while the account holds gear times the exposure. Its drawdown and day-loss halts read the real equity, so they fire on real losses.
# The paper shadow legs (the HYPE hedge, markets the testnet does not list) are not geared. Read from state/testnet/gear.txt each pass; missing
# or unreadable is 1 (no gear). Hyperliquid's own per-coin leverage caps (3-10x here) bound it: past REAL_MARGIN_MAX of equity in margin, no
# order that adds exposure is sent.
GEAR_FILE = Path("state/testnet/gear.txt")
GEAR_MAX = 5.0
REAL_MARGIN_MAX = 0.80
GEAR_SKIP = "skipped: testnet margin over"
FORCE_FILE = Path("state/testnet/FORCE")      # one pass of the loop trades to its targets now (a new gear or balance), then it is deleted
# B5 (docs/ARCHITECTURE_REVIEW.md): with the owner's file state/testnet/BATCH (execution.BATCH_FILE) a cycle's real orders go in one signed
# action instead of one action each (2.1 s an order, measured 2026-11-17). Every check an order gets today it still gets, one order at a
# time, before the action is built. Without the file nothing here runs. When a batch's outcome has to be looked up by client id instead of
# read from its answer, these are Hyperliquid's order status names (info-endpoint docs) for the refusals _submit acts on.
STATUS_ERRORS = {"iocCancelRejected": NO_BOOK_ERROR, "marketOrderNoLiquidityRejected": NO_BOOK_ERROR, "oracleRejected": ORACLE_ERROR,
                 "perpMaxPositionRejected": TIER_ERROR}
# B4: the loop keeps one exchange object for the life of its process instead of building one a pass (ccxt's load_markets reads every
# market of the testnet each time). It is built again after EX_MAX_AGE_H, when the testnet lists a market it has not loaded, and after
# any pass that failed to start; its pooled connections are closed before each pass, so no pass begins on an hour-old socket.
EX_MAX_AGE_H = 6.0
STALE_MARKET_ERRORS = ("divisible by tick size", "invalid size")     # Hyperliquid's refusals when a market's tick or size step is not the one loaded
_EX: Dict[str, object] = {}                   # this process's exchange: ex, address, key (a digest, never the key), built, unloaded


def gear(path: Optional[Path] = None) -> float:
    """The testnet copy's gear, 1 to GEAR_MAX. Anything unreadable or out of range is 1, never more."""
    try:
        g = float(Path(GEAR_FILE if path is None else path).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 1.0
    return g if math.isfinite(g) and 1.0 <= g <= GEAR_MAX else 1.0


P1_CARRY_MULT_WARN_THRESHOLD = Decimal("2.0")
P1_EVIDENCE_BASE_MULT = Decimal("1.5")            # core_turbo_30 holds 3x on half of capital = 1.5x effective carry exposure (P1)


def testnet_carry_leverage_audit(carry_mult=None, *, max_tested_mult: Decimal = P1_CARRY_MULT_WARN_THRESHOLD,
                                 evidence_base_mult: Decimal = P1_EVIDENCE_BASE_MULT) -> dict:
    """Strictly read-only P1 diagnostic flagging untested testnet carry leverage (`carry_mult > 2.0`).

    Defaults to inspecting `stack_exec.CORE_CARRY_MULT` (currently 5.0 = 3.33x of core_turbo_30's 1.5x
    cited evidence) WITHOUT modifying `CORE_CARRY_MULT` or any live/testnet risk limit. Fails closed
    (`INVALID`) on non-finite, non-positive, or malformed inputs.
    """
    if carry_mult is None:
        from . import stack_exec as se
        carry_mult = se.CORE_CARRY_MULT
    mult_d, max_d, base_d = hx._to_finite_decimal(carry_mult), hx._to_finite_decimal(max_tested_mult), hx._to_finite_decimal(evidence_base_mult)
    def _invalid(msg: str) -> dict:
        return {"status": "INVALID", "code": "INVALID", "carry_mult": mult_d, "max_tested_mult": max_d,
                "evidence_base_mult": base_d, "evidence_ratio": None, "p1_warning": True, "warning": msg, "read_only": True}

    if mult_d is None or mult_d <= 0 or max_d is None or max_d <= 0 or base_d is None or base_d <= 0:
        return _invalid("P1 testnet carry leverage audit failed closed on invalid/non-finite multiplier")
    try:
        ratio = mult_d / base_d
        if not ratio.is_finite() or ratio > Decimal("1e18"):
            raise OverflowError("evidence_ratio out of range")
        warn = mult_d > max_d
        msg = (f"P1 advisory: testnet carry_mult={mult_d} exceeds {max_d}x threshold ({ratio:.2f}x of {base_d}x cited "
               "evidence — untested leverage); read-only audit, explicit owner approval required to modify CORE_CARRY_MULT") if warn else None
    except (ArithmeticError, ValueError):
        return _invalid("P1 testnet carry leverage audit failed closed on decimal overflow/arithmetic error")
    return {"status": "WARN" if warn else "OK", "code": "P1_UNTESTED_CARRY_LEVERAGE" if warn else "OK",
            "carry_mult": mult_d, "max_tested_mult": max_d, "evidence_base_mult": base_d,
            "evidence_ratio": ratio, "p1_warning": warn, "warning": msg, "read_only": True}


def exit_on() -> bool:
    """The owner's switch for the escalation of stuck whole closes (EXIT_SWITCH). NEEDS OWNER GO; absent, nothing of it runs."""
    return EXIT_SWITCH.exists()


def update_stuck(state: Path, venue, now: pd.Timestamp, cycle_ran: bool) -> dict:
    """The STUCK record after a pass. A coin whose whole close found nothing on its book counts one more failed hour (once per clock hour,
    so the fast watch's limit passes in the same hour add nothing). A coin the account no longer holds is dropped; so is one for which a
    cycle ran and planned no whole close (the targets want it again). One whose close was sent at its band keeps its count: the next
    attempt starts from the band that reached the book."""
    p = Path(state) / STUCK
    old = hx._load(p).get("coins") or {}
    held = getattr(venue, "_held", None) or {}
    seen = dict(getattr(venue, "stuck_now", None) or {})
    sent = set(getattr(venue, "whole_sent", None) or ())
    hour = now.floor("h").isoformat()
    out = {}
    for c in sorted(set(old) | set(seen)):
        if not held.get(c):
            continue
        r = dict(old.get(c) or {})
        if c in seen:
            if r.get("hour") != hour:
                r["n"], r["hour"] = int(r.get("n", 0)) + 1, hour
            r.setdefault("since", now.isoformat())
            r["usd"] = round(float(seen[c]), 2)
            out[c] = r
        elif r and (c in sent or not cycle_ran):
            out[c] = r
    hx._save(p, {"ran": now.isoformat(), "coins": out})
    return out


def stuck_alerts(state: Path) -> List[str]:
    """hl_status's alert lines for whole closes stuck STUCK_AFTER_H or more hourly passes. Unreadable: none."""
    try:
        coins = hx._load(Path(state) / STUCK).get("coins") or {}
    except (OSError, ValueError):
        return []
    out = []
    for c, r in sorted(coins.items()):
        try:
            n, usd = int(r.get("n", 0)), float(r.get("usd") or 0.0)
        except (TypeError, ValueError, AttributeError):
            continue
        if n >= STUCK_AFTER_H:
            how = (f"retried every hour, escalating (up to {STUCK_SLIP_MAX:.0%})" if exit_on() else
                   f"retried every hour at {CLOSE_SLIP_MAX:.0%}; escalation is off ({EXIT_SWITCH.as_posix()} absent)")
            out.append(f"testnet copy: whole close of {c} (${usd:,.0f}) found nothing to trade against for {n} hourly passes since "
                       f"{str(r.get('since'))[:16]} UTC, and pays testnet funding while held; {how}")
    return out


# Owner's go 2026-11-19 ("try other ways to close the stuck positions"): a market the paper shadow carries can still hold a real position
# on the account, left there when its close found no book (MON, PAXG, FARTCOIN: $11,900 on 2026-11-19, two of them with a book again).
# real_coin() sends every order of such a market to the shadow, so nothing ever closed the account's part. With SWEEP_SWITCH each trading
# pass sends one reduce-only close of that part to the account, at the whole-close band (and its stuck escalation); what it closes is
# opened on the shadow at the next pass (HANDOFF "split"), so the strategy's position is unchanged and is carried by one book.
SWEEP_SWITCH = Path("state/testnet/SWEEP_SPLIT")


def sweep_on() -> bool:
    return SWEEP_SWITCH.exists()


# Owner's go 2026-11-20 ("figure out how to better close"): a whole close that found nothing to take inside its band this pass is left
# resting on the book as a reduce-only, post-only limit for its whole size, at the near side of the far touch (one tick inside the best
# offer for a buy) but never more than the close band from the account's mark (the oracle's price, not the thin book's mid). It stays on
# the exchange between passes and while the PC is off or offline, so any seller (or buyer) who arrives closes it. Each pass cancels this
# runner's resting closes first, before it reads the account, so a fill and a new order never overlap; their fills are this runner's own
# (their ids are owned before they go). With the switch file absent nothing rests, as before.
RESTING_SWITCH = Path("state/testnet/RESTING_CLOSES")
RESTING = "resting_closes.json"
RESTING_PREFIX = "0x" + hashlib.sha256(b"apex.live.stack_testnet.resting_close").hexdigest()[:8]


def resting_on() -> bool:
    return RESTING_SWITCH.exists()


def is_resting_cloid(c) -> bool:
    return isinstance(c, str) and c.lower().startswith(RESTING_PREFIX) and len(c) == 34


def resting_price(side: int, mark: float, best_bid: Optional[float], best_ask: Optional[float], tick: float, cap: float) -> Optional[float]:
    """Where a resting close goes: a buy one tick under the best offer, capped at mark x (1 + cap) and never at or through the offer
    (post-only); a sell the mirror. With nothing on the far side, at the mark. None when no price can rest."""
    if not mark or mark <= 0 or tick <= 0:
        return None
    if side > 0:
        lim = mark * (1 + cap)
        px = lim if best_ask is None else min(best_ask - tick, lim)
        if best_ask is None and best_bid is not None:
            px = max(min(px, mark), best_bid + tick)
        return px if px > 0 and (best_ask is None or px < best_ask) else None
    lim = mark * (1 - cap)
    px = lim if best_bid is None else max(best_bid + tick, lim)
    if best_bid is None and best_ask is not None:
        px = min(max(px, mark), best_ask - tick)
    return px if px > 0 and (best_bid is None or px > best_bid) else None


def funding_on() -> bool:
    """The owner's switch for moving legs that pay testnet funding to the paper shadow (FUNDING_SWITCH). NEEDS OWNER GO."""
    return FUNDING_SWITCH.exists()


def testnet_rates(post: Callable) -> Dict[str, float]:
    """The testnet's own funding rate an hour for each main-venue market, as the account is charged it."""
    meta, ctx = _info(post, {"type": "metaAndAssetCtxs"})
    return {u["name"]: float(c.get("funding") or 0.0) for u, c in zip(meta["universe"], ctx)}


def _geared(o: Order, g: float) -> Order:
    return Order(o.coin, o.side, o.qty * g, o.reduce_only, o.mid, o.cloid)


def _heartbeat() -> None:
    """Refreshes the runners' state lock this pass holds (stack_exec.refresh_lock), at each order or batch sent."""
    from . import stack_exec as se
    se.refresh_lock()
# Switching APEX_STACK_TESTNET to another runner: the account still holds the last runner's book, which its owned.json explains. The new runner's
# testnet folder takes that snapshot over once, with the files that belong to the account rather than to a runner's rules, and then trades the
# book to its own targets. check_owned verifies the account against the snapshot as on any start. The old folder's snapshot is renamed, so
# the account is never claimed by two runners, and its status says where it went.
HANDOVER = "handover.json"
HANDED_OVER = "owned.handed_over.json"
HANDOVER_FILES = ("risk.json", NO_BOOK, "funding_stop.json", "fade_legs.json", "order_gate.json", xs.STATUS, READMIT_BACKOFF, RETURNING)     # the stops rest on the account, whichever runner it follows


class Refused(RuntimeError):
    """The exchange or the account is not what this runner left. Held until the owner deletes REFUSED."""


def runner(env: Mapping[str, str] = os.environ) -> Optional[str]:
    """The one runner switched to the testnet, or None. An unknown name switches nothing on."""
    name = (env.get(ENV) or "").strip()
    return name if name in RUNNERS else None


def market_symbol(ex, coin: str) -> str:
    """ccxt's symbol for a perp, builder markets included (xyz:AAA is XYZ-AAA/USDC:USDC)."""
    f = getattr(ex, "coin_to_market_id", None)
    if f is not None:
        try:
            return f(coin)
        except Exception:                                 # ccxt raises many types; the plain form is then tried
            pass
    return f"{coin}/USDC:USDC"


def _info(post: Callable, body: dict):
    r = post(HL_TESTNET_API + "/info", json=body, timeout=15)
    r.raise_for_status()
    return r.json()


UNIFIED = "unifiedAccount"


def account_mode(post: Callable, address: str) -> str:
    """The account's mode as the testnet reports it: default, disabled, unifiedAccount or portfolio margin."""
    return str(_info(post, {"type": "userAbstraction", "user": address})).strip('"')


def account_value(post: Callable, address: str, dex: str = "", mode: Optional[str] = None) -> Tuple[float, float, dict]:
    """(account value, margin in use, the clearinghouse answer) for the testnet account, in either account mode.

    A plain account keeps its collateral in the perp wallet, so the clearinghouse's accountValue is the account. Under Hyperliquid's unified
    account (the testnet account was moved to it on 2026-11-17) the dollars live in the spot wallet and the perp accountValue is only part of
    them: measured that morning, perp accountValue 811.68 against USDC 1,063.13 in spot, and 1,063.13 is the account (deposit 1,000, realized
    -4, open +67, and the runner's own risk file at 1,066.70 an hour before). So under the unified account the value is the spot wallet's
    dollars, never the sum of the two. Only dollars count: the testnet spot wallet also holds faucet tokens the system never traded."""
    j = _info(post, {"type": "clearinghouseState", "user": address, **({"dex": dex} if dex else {})})
    ms = j.get("marginSummary") or {}
    perp, used = float(ms.get("accountValue") or 0.0), float(ms.get("totalMarginUsed") or 0.0)
    if dex and mode == UNIFIED:                                   # the same dollars back the builder dex's cross positions (HL_EDGE section 78,
        return 0.0, used, j                                       # mainnet.account_read): its accountValue is margin posted from them, counted once
    if dex or mode != UNIFIED:                                    # a plain account, or a builder dex's own collateral, as before
        return perp, used, j
    sp = _info(post, {"type": "spotClearinghouseState", "user": address}) or {}
    usd = sum(float(b.get("total") or 0.0) for b in sp.get("balances") or [] if b.get("coin") in ("USDC", "USDT", "USDH"))
    if usd < perp - 1e-6:                                         # the spot dollars must hold at least the perp side; anything else is unread
        raise RuntimeError(f"unified account: spot dollars {usd:.2f} below the perp value {perp:.2f}, refusing to guess the equity")
    return usd, used, j


def testnet_isolated(post: Callable = requests.post) -> Set[str]:
    """Main-venue markets the testnet takes in isolated margin only. They can differ from mainnet's (ZRO, ZK, ASTER: cross there,
    strictIsolated here, 2026-11-15). Unreadable: empty, and the mainnet modes still apply."""
    try:
        return {u["name"] for u in _info(post, {"type": "meta"})["universe"]
                if u.get("onlyIsolated") or u.get("marginMode") in ("strictIsolated", "noCross")}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return set()


def testnet_markets(post: Callable = requests.post) -> Set[str]:
    """Perp markets the testnet lists now, main venue and builder dex. No main meta, no start; no builder meta, every builder leg on paper."""
    out = {u["name"] for u in _info(post, {"type": "meta"})["universe"] if not u.get("isDelisted")}
    try:
        out |= {u["name"] for u in _info(post, {"type": "meta", "dex": "xyz"})["universe"] if not u.get("isDelisted")}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    return out


def _append(path: Path, rec: dict) -> None:
    inflight.append_lines(path, [rec], sync=False)


def _fill_line(runner_name: str, kind: str, coin: str, side: int, qty: float, mid: float, cloid: str, reduce_only: bool, ok: bool,
               filled: Optional[float], avg: Optional[float], fee: Optional[float], oid=None, error: str = "") -> dict:
    slip = round((float(avg) / float(mid) - 1) * 1e4 * side, 3) if ok and avg and mid else None
    notional = float(filled) * float(avg) if filled and avg else None
    return {"t": pd.Timestamp.now(tz="UTC").isoformat(), "runner": runner_name, "kind": kind, "coin": coin, "side": side, "qty": qty,
            "filled": filled, "avg_px": avg, "mid": mid, "slippage_bp": slip, "fee": fee,
            "fee_bp": round(float(fee) / notional * 1e4, 3) if fee is not None and notional else None,
            "cloid": cloid, "oid": oid, "reduce_only": reduce_only, "ok": ok, "error": error}


class StackTestnetVenue(Venue):
    """Testnet perps for the markets the testnet lists, a paper shadow book for the rest. Decisions on a real leg use the testnet's own mid."""
    name = "hyperliquid-testnet"

    min_order_usd = MIN_ORDER_USD                                  # stack_exec.run reads it for the sleeves trigger; paper venues have none
    gear = 1.0                                                     # see GEAR_FILE; __init__ sets each copy's own
    partial: Set[str] = frozenset()                                # markets whose opening order this pass filled only in part (PARTIAL)
    first_order_at: Optional[float] = None                         # time.monotonic() when this pass's first order reached the venue (_clocked)
    last_order_at: Optional[float] = None                          # and when its last one came back
    orders_seen = 0
    batch_log: Sequence[dict] = ()                                 # one entry for each action a batching pass sent (_send_legs)
    exchange_how = ""                                              # built, reused or rebuilt, when the loop keeps its exchange object (B4)
    iso_only: Set[str] = frozenset()                               # the testnet's isolated-only markets, read at start when geared
    _marks: Dict[str, float] = {}

    def __init__(self, real: HyperliquidTestnetVenue, shadow, listed: Set[str], state: Path, fills: Path, runner_name: str,
                 address: str, post: Callable = requests.post, gear: float = 1.0):
        self.gear = float(gear) if math.isfinite(float(gear)) and float(gear) >= 1.0 else 1.0
        self.min_order_usd = MIN_ORDER_USD / self.gear              # in the runner's units: a geared order clears the minimum at this size
        self.real, self.ex, self.shadow = real, real.ex, shadow
        self._marks = {}
        self.listed = {c for c in listed if c not in PAPER_ON_TESTNET and market_symbol(self.ex, c) in self.ex.markets}
        self.markets = set(self.listed)                            # every market the testnet could hold, before any is moved to the shadow for the day
        self._coin = {market_symbol(self.ex, c): c for c in self.listed}
        self.state, self.fills_path, self.runner, self.address, self._post = Path(state), Path(fills), runner_name, address, post
        self.rates_fn, self.s = shadow.rates_fn, shadow.s          # funding paid is the shadow's; the testnet charges its own
        self._m: Optional[Dict[str, float]] = None

    def no_book(self, now: Optional[pd.Timestamp] = None) -> Set[str]:
        """Coins whose testnet order found no resting orders within the last NO_BOOK_HOURS."""
        now = now if now is not None else (self.__dict__.get("pass_now") or pd.Timestamp.now(tz="UTC").tz_localize(None))
        out = set()
        for c, t in hx._load(self.state / NO_BOOK).items():
            try:
                if now - pd.Timestamp(t) < pd.Timedelta(hours=NO_BOOK_HOURS):
                    out.add(c)
            except (ValueError, TypeError):
                continue
        return out

    def funding_moved(self, now: Optional[pd.Timestamp] = None) -> Set[str]:
        """Coins moved to the shadow for testnet funding (FUNDING_SWITCH) within the last TN_FUNDING_HOLD_H. Without the switch: none."""
        if not funding_on():
            return set()
        now = now if now is not None else (self.__dict__.get("pass_now") or pd.Timestamp.now(tz="UTC").tz_localize(None))
        out = set()
        for c, r in (hx._load(Path(self.state) / TN_FUNDING).get("moved") or {}).items():
            try:
                if now - pd.Timestamp(r["since"]) < pd.Timedelta(hours=TN_FUNDING_HOLD_H):
                    out.add(c)
            except (ValueError, TypeError, KeyError):
                continue
        return out

    def testnet_funding(self, now: pd.Timestamp, rates: Optional[Dict[str, float]] = None) -> List[str]:
        """NEEDS OWNER GO (FUNDING_SWITCH). Records this hour's testnet funding print against each real leg held (its side from the last
        account read) and marks a leg that paid TN_FUNDING_RATE or more against it for TN_FUNDING_PRINTS hourly prints in a row. Returns
        the legs marked now. Keeps the rates for readmit(). The HYPE hedge is never moved by this."""
        rates = testnet_rates(self._post) if rates is None else rates
        self.__dict__["tn_rates"] = rates
        p = Path(self.state) / TN_FUNDING
        s = hx._load(p)
        moved = dict(s.get("moved") or {})
        hour = now.floor("h")
        prints, new = {}, []
        for c, q in sorted((getattr(self, "_held", None) or {}).items()):
            if not q or c == hx.HEDGE_COIN or c not in rates or not self.real_coin(c):
                continue
            side = 1 if q > 0 else -1
            old = (s.get("prints") or {}).get(c) or {}
            hrs = ({h: v for h, v in (old.get("hours") or {}).items() if pd.Timestamp(h) >= hour - pd.Timedelta(hours=TN_FUNDING_PRINTS)}
                   if old.get("side") == side else {})
            hrs[hour.isoformat()] = side * float(rates[c])
            recent = [hrs.get((hour - pd.Timedelta(hours=k)).isoformat()) for k in range(TN_FUNDING_PRINTS)]
            if all(v is not None and v >= TN_FUNDING_RATE for v in recent):
                moved[c] = {"since": now.isoformat(), "side": side, "rate": float(rates[c])}
                new.append(c)
            else:
                prints[c] = {"side": side, "hours": hrs}
        hx._save(p, {"ran": now.isoformat(), "rate": TN_FUNDING_RATE, "prints": prints, "moved": moved})
        return new

    def _testnet_against(self, c: str, q: float) -> float:
        """The testnet funding this pass read against a position of q in c, a share an hour; 0 when not read."""
        r = (self.__dict__.get("tn_rates") or {}).get(c)
        return (1 if q > 0 else -1) * float(r) if r is not None and q else 0.0

    def drop_no_book(self, held: Mapping[str, float], now: Optional[pd.Timestamp] = None) -> Set[str]:
        """Moves the empty-book coins this account does not hold to the shadow for this cycle (and, with FUNDING_SWITCH, the coins moved
        for testnet funding). Returns those moved."""
        moved = {c for c in self.no_book(now) | self.funding_moved(now) if c in self.listed and (not held.get(c) or self.dust(c, held[c]))}
        self.listed -= moved
        self._m = None
        return moved

    def dust(self, coin: str, q: float) -> bool:
        """A real position (account units) worth less than the venue's minimum order at the testnet's price: too small to trade on its
        own. Left in a market with no book (SPX, 2026-11-18: $0.37), it used to count as held, so the market was never handed to the
        shadow, balance_real zeroed the leg, and the strategy's ~$5k SPX short was carried by neither book. Unpriced: not dust."""
        if not q:
            return False
        px = (self.__dict__.get("_marks") or {}).get(coin)
        if not px:
            try:
                px = float(self._testnet_mids().get(coin) or 0.0)
            except Exception:                                      # requests and ccxt raise many types; unpriced is not dust
                px = 0.0
        return bool(px) and abs(float(q)) * px < MIN_ORDER_USD

    def _mark_no_book(self, coin: str) -> None:
        """An opening order found no book. With nothing of it on the account the leg goes on the HANDOFF list, so the next pass is
        forced and the shadow opens it then; it used to wait, held on neither book, for the 20-hour schedule (review, 2026-11-18)."""
        p = self.state / NO_BOOK
        d = hx._load(p)
        d[coin] = pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat()
        hx._save(p, d)
        held = (getattr(self, "_held", None) or {}).get(coin)
        if not held or self.dust(coin, held):
            self.__dict__.setdefault("no_book_open", set()).add(coin)
        # A market brought back from the shadow whose book fails again within READMIT_BACKOFF_MAX_H counts as a refusal: the account
        # closes it, the shadow reopens it, and readmit would bring it back within hours (FARTCOIN, MON, GRASS, XPL: 2026-11-17/18).
        if coin in (self.__dict__.get("returning") or {}):        # being brought back this pass: settle_returns counts it, once
            return
        bp = self.state / READMIT_BACKOFF
        b = hx._load(bp)
        rec = b.get(coin) or {}
        now = pd.Timestamp(self.__dict__.get("pass_now") or pd.Timestamp.now(tz="UTC").tz_localize(None))
        try:
            recent = rec.get("back_at") and now - pd.Timestamp(rec["back_at"]) < pd.Timedelta(hours=READMIT_BACKOFF_MAX_H)
        except (ValueError, TypeError):
            recent = False
        if recent:
            n = int(rec.get("n", 0)) + 1
            b[coin] = {"n": n, "until": (now + pd.Timedelta(hours=min(READMIT_BACKOFF_H * 2 ** (n - 1), READMIT_BACKOFF_MAX_H))).isoformat()}
            hx._save(bp, b)

    def book_cover(self, coin: str, usd: float) -> Tuple[Optional[float], Optional[float]]:
        """(the thinner side of this market's testnet book inside OPEN_SLIP_MAX, over usd; the book's mid). (None, None) when unreadable."""
        try:
            bids, asks = _info(self._post, {"type": "l2Book", "coin": coin})["levels"]
            mid = (float(bids[0]["px"]) + float(asks[0]["px"])) / 2
            side = lambda lv, d: sum(float(x["px"]) * float(x["sz"]) for x in lv if (float(x["px"]) / mid - 1) * d <= OPEN_SLIP_MAX)
            return (min(side(bids, -1), side(asks, 1)) / usd if usd > 0 else None), mid
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, ZeroDivisionError):
            return None, None

    def readmit(self, now: Optional[pd.Timestamp] = None) -> List[str]:
        """Simulated legs whose testnet market can take them again: its no-book mark is lifted and, for this pass, the runner sees only the
        account's side of the market, so the cycle opens the leg on the account. The shadow's leg stays until settle_returns, after the
        cycle, closes on paper what the account then holds. It used to be closed first, so an opening the account refused (its size limit,
        the order gate, the margin line) left the leg on neither book (review, 2026-11-18). Returns the markets tried. See READMIT_COVER."""
        now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
        from . import stack_exec as se
        modes = se.margin_modes()                                  # mainnet's margin modes: balance_real keeps its isolated-only markets on the shadow too
        if not modes:
            return []
        self._mark_shadow()
        marks = hx._load(self.state / NO_BOOK)
        backoff = hx._load(self.state / READMIT_BACKOFF)
        main = self.shadow.mids()
        back: List[str] = []
        kept_out = self.funding_moved(now)                         # FUNDING_SWITCH only: empty without it
        if funding_on() and self.__dict__.get("tn_rates") is None:  # this pass could not read the testnet's funding: nothing moved for it
            kept_out |= set((hx._load(Path(self.state) / TN_FUNDING).get("moved") or {}))      # comes back blind (review, 2026-11-18)
        legs = sorted(((c, float(q)) for c, q in self.shadow.s["qty"].items()
                       if q and c in self.markets and c not in self.iso_only and not se.isolated(c, modes)),
                      key=lambda r: abs(r[1]) * float(main.get(r[0]) or 0.0))          # the smallest first: the ones a thin book takes whole
        for c, q in legs:
            if len(back) >= READMIT_MAX:
                break
            if c in kept_out or (funding_on() and self._testnet_against(c, q) >= TN_FUNDING_RATE / 2):
                continue                                           # the testnet would charge it funding mainnet does not
            try:
                if c in marks and now - pd.Timestamp(marks[c]) < pd.Timedelta(hours=READMIT_WAIT_H):
                    continue
                if now < pd.Timestamp((backoff.get(c) or {}).get("until") or "1970-01-01"):
                    continue                                       # refused when it last came back: waits out its backoff
            except (ValueError, TypeError):
                pass
            px = float(main.get(c) or 0.0)
            if px <= 0:
                continue
            cover, mid = self.book_cover(c, abs(q) * self.gear * px)
            if cover is None or cover < READMIT_COVER or not mid or abs(mid / px - 1.0) > READMIT_GAP or abs(q) * self.gear * px < MIN_ORDER_USD:
                continue
            old = {"no_book": marks.get(c)}
            if c in marks:
                marks.pop(c)
                hx._save(self.state / NO_BOOK, marks)
            tf = hx._load(Path(self.state) / TN_FUNDING)
            if c in (tf.get("moved") or {}):                       # back on the account: its old funding mark no longer applies
                old["funding"] = tf["moved"].pop(c)
                hx._save(Path(self.state) / TN_FUNDING, tf)
            self.__dict__.setdefault("returning", {})[c] = {"qty": q, "at": now.isoformat(), **old}
            self.listed.add(c)
            back.append(c)
        if back:
            self._m = None
            hx._save(self.state / RETURNING, self.__dict__["returning"])
        return back

    def _mark_shadow(self) -> None:
        """The shadow marked to this pass's prices and charged its funding to now (FundedPaperVenue.account) before a leg moves between
        the books, so the move since its last look and the hours since are booked on it (lane H). A record step: never raises."""
        try:
            self.shadow.account()
        except Exception:                                          # requests raise many types; submit books the move itself as well
            pass

    def resume_returns(self) -> Optional[Tuple[List[str], List[str], List[str]]]:
        """A pass that died between readmit() and settle_returns() left RETURNING: settled now, before anything else trades, so a leg the
        account opened is not also held on paper. None when there is nothing to settle."""
        left = hx._load(self.state / RETURNING)
        if not left or self.__dict__.get("returning"):
            return None
        self.__dict__["returning"] = left
        return self.settle_returns()

    def settle_returns(self, flattened: bool = False) -> Tuple[List[str], List[str], List[str]]:
        """After the cycle: each leg readmit() brought back is closed on the shadow by as much as the account now holds of it (all of it
        after a flatten). Returns (markets now wholly on the account, markets left on the shadow in whole or in part, those split between
        the two). One left there gets its no-book mark again and waits out its backoff (READMIT_BACKOFF_H, doubling) before the next try.
        Settling never changes the total held, so it forces nothing; a split leg (HANDOFF "split") asks the next pass to trade once, with
        both books in view. An unreadable account closes nothing: the next pass sees both books."""
        ret = dict(self.__dict__.pop("returning", None) or {})
        if not ret:
            (self.state / RETURNING).unlink(missing_ok=True)
            return [], [], []
        self._m = None
        self._mark_shadow()
        try:
            real = self.real_account()[1]
        except Exception:                                          # requests and ccxt raise many types
            real = None
        main = self.shadow.mids()
        moved, kept, split = [], [], []
        backoff = hx._load(self.state / READMIT_BACKOFF)
        for c, r in sorted(ret.items()):
            sh = float(self.shadow.s["qty"].get(c, 0.0))
            take = 0.0
            if sh and real is not None:
                have = float(real.get(c, 0.0)) / self.gear           # sized at the testnet's price, so a whole leg can be a little apart
                take = abs(sh) if flattened else (0.0 if have * sh <= 0 else abs(sh) if abs(have) >= PARTIAL_SHARE * abs(sh) else abs(have))
                if take > 0:
                    o = Order(c, -1 if sh > 0 else 1, take, True, float(main.get(c) or 0.0), "0x" + secrets.token_hex(16))
                    f = self.shadow.submit(o)
                    _append(self.state / SHADOW_FILLS, {**_fill_line(self.runner, "shadow", o.coin, o.side, o.qty, o.mid, o.cloid, True, f.ok, f.filled_qty,
                                                                     f.avg_px, None, error=f.error), "venue": "paper shadow",
                                                        "cost_bp": self.shadow.fill_cost_bp(o.coin),
                                                        "note": "back to the account: closed on paper as the account opened it"})
            if not self.shadow.s["qty"].get(c):
                if not flattened:
                    moved.append(c)
                    prev = backoff.get(c) or {}
                    try:                                          # the count is kept while the churn is recent, so its wait grows (review, round 4)
                        last = pd.Timestamp(prev.get("until") or prev.get("back_at"))
                        keep = pd.Timestamp(r.get("at")) - last < pd.Timedelta(hours=READMIT_BACKOFF_MAX_H)
                    except (ValueError, TypeError):
                        keep = False
                    backoff[c] = {"n": int(prev.get("n", 0)) if keep else 0, "back_at": r.get("at")}   # a no-book within a week counts (_mark_no_book)
                continue
            marks = hx._load(self.state / NO_BOOK)                 # still (partly) simulated: kept there, and not tried again for a while
            marks[c] = pd.Timestamp.now(tz="UTC").tz_localize(None).isoformat()
            hx._save(self.state / NO_BOOK, marks)
            n = int((backoff.get(c) or {}).get("n", 0)) + 1
            try:
                at = pd.Timestamp(r.get("at"))
            except (ValueError, TypeError):
                at = pd.Timestamp.now(tz="UTC").tz_localize(None)
            wait = min(READMIT_BACKOFF_H * 2 ** (n - 1), READMIT_BACKOFF_MAX_H)
            backoff[c] = {"n": n, "until": (at + pd.Timedelta(hours=wait)).isoformat()}
            if take > 0:
                split.append(c)
            if r.get("funding") is not None:
                tf = hx._load(Path(self.state) / TN_FUNDING)
                tf.setdefault("moved", {})[c] = r["funding"]
                hx._save(Path(self.state) / TN_FUNDING, tf)
            self.listed.discard(c)
            kept.append(c)
        hx._save(self.state / READMIT_BACKOFF, backoff)
        (self.state / RETURNING).unlink(missing_ok=True)
        return moved, kept, split

    def on_execute(self) -> None:
        """hl_core_exec.cycle has reached its orders: a FORCE asked for this pass is now used (one_pass). Set before, it was used up by
        a pass that raised before any order (mainnet prices down, an extras fault), and the owner's step waited for the schedule.
        GEAR_TRADED records it with the gear, for the glide's next step (even if one of the orders then fails)."""
        CYCLE["entered"] = True
        try:
            at = self.__dict__.get("pass_now") or pd.Timestamp.now(tz="UTC").tz_localize(None)
            hx._save(Path(self.state) / GEAR_TRADED, {"at": pd.Timestamp(at).isoformat(), "gear": self.gear})
        except Exception:                                          # a record only
            pass

    def _sent(self, cloid: str, q: float) -> None:
        """stack_exec.reduce_skips: the size a reduce-only order really asked of its book, in the runner's units."""
        self.__dict__.setdefault("sent_qty", {})[cloid] = float(q)

    def guard(self) -> None:
        self.real._require_testnet()
        tc.require_testnet(self.ex)

    def real_coin(self, c: str) -> bool:
        """A leg the shadow already holds stays there until closed, so one market is never split between two books, except for dust
        under the minimum the account could not close (drop_no_book): the runner sees the two as one position (account()). A leg
        readmit() is bringing back is the account's for this pass."""
        if c in (self.__dict__.get("sweeping") or ()):             # sweep_split: this one order is the account's
            return True
        return c in self.listed and (not self.shadow.s["qty"].get(c) or c in (self.__dict__.get("returning") or {}))

    def _testnet_mids(self) -> Dict[str, float]:
        out = self.real.mids()
        if any(c.startswith("xyz:") for c in self.listed):
            try:
                out.update({k: float(v) for k, v in _info(self._post, {"type": "allMids", "dex": "xyz"}).items() if k.startswith("xyz:")})
            except (requests.RequestException, ValueError, AttributeError):
                pass
        return out

    def signal_mids(self) -> Dict[str, float]:
        """Mainnet prices, for signals such as the weekend fade, which the testnet's own prices would not give."""
        return self.shadow.mids()

    def mids(self) -> Dict[str, float]:
        if self._m is None:
            t = self._testnet_mids()
            m = {c: p for c, p in self.shadow.mids().items() if not self.real_coin(c)}
            m.update({c: p for c, p in t.items() if self.real_coin(c)})      # a real leg with no testnet price has no price
            self._m = m
        return self._m

    def tradable(self) -> Set[str]:
        return set(self.mids())

    def refresh(self) -> None:
        self._m = None
        self.shadow.refresh()

    def dexes(self) -> List[str]:
        """The clearinghouses the account is read from: the main venue and, when the testnet lists builder markets, the builder dex.
        save_owned records them, so the fast watch reads the same ones (fast_watch.mark_testnet)."""
        return [""] + (["xyz"] if any(c.startswith("xyz:") for c in self.listed) else [])

    def real_account(self) -> Tuple[float, Dict[str, float]]:
        """Perp equity and positions, read from the testnet's clearinghouse for the main venue and, when it lists any, the builder dex."""
        self.guard()
        eq, pos, marks = 0.0, {}, {}
        for dex in self.dexes():
            v, _, j = account_value(self._post, self.address, dex, getattr(self.real, "mode", None))
            eq += v
            for a in j.get("assetPositions") or []:
                p = a.get("position") or {}
                q = float(p.get("szi") or 0.0)
                if q:
                    pos[p["coin"]] = pos.get(p["coin"], 0.0) + q
                    try:                                           # the testnet's mark, as its account value uses it
                        m = abs(float(p["positionValue"]) / q)
                        if math.isfinite(m) and m > 0:
                            marks[p["coin"]] = m
                    except (KeyError, TypeError, ValueError, ZeroDivisionError):
                        pass
        self._marks = marks
        self._held = dict(pos)
        self.__dict__["real_eq"] = eq                              # testnet_status real_equity: a shadow-only pass values the account from it
        return eq, pos

    def limit_equity(self) -> float:
        """The account's own value, without the paper shadow's P&L: hl_core_exec checks the drawdown and day-loss limits on it too."""
        return self.real_account()[0]

    def account(self):
        eq, pos = self.real_account()
        sh_eq, sh_pos = self.shadow.account()                      # the shadow starts at 0, so its equity is its P&L
        out = {c: q for c, q in sh_pos.items() if c not in (self.__dict__.get("returning") or {})}     # readmit: the account's side only
        for c, q in pos.items():
            out[c] = out.get(c, 0.0) + q / self.gear                # the runner's units; the account holds gear times this
        return eq + sh_eq, out

    def balance_real(self, targets: dict, modes: Optional[Dict[str, dict]] = None) -> dict:
        """Geared copies only (owner, 2026-11-15). First, no real leg in a market that takes isolated margin only: the venue opens it at that
        market's top leverage, so at gear its own margin is thin (ZRO at 10x was liquidated on a 5 % move, 2026-11-15 02:20). Then the side
        of the real legs that is larger is cut to the size of the other, so the account is not left net long or short when the legs that would
        offset it sit on the paper shadow (no testnet market, no testnet book, the HYPE hedge). Shadow legs and the hedge are untouched.
        Ungeared, only the first step applies."""
        from . import stack_exec as se
        listed, held = getattr(self, "listed", None), getattr(self, "_held", None) or {}
        targets_in = dict(targets["binance_sleeve_perps"])
        if listed is not None:                                     # an isolated-only market the account does not hold: the shadow carries the leg from
            for c, w in targets["binance_sleeve_perps"].items():   # this pass on. Before 2026-11-17 its weight was only set to zero, so the leg was
                if (w and c != hx.HEDGE_COIN and c in listed and not held.get(c) and self.real_coin(c)      # held nowhere (ASTER, ZK, ZRO, W, CASHCAT:
                        and (c in self.iso_only or se.isolated(c, modes))):                                  # 9 % of the book, not traded at all)
                    listed.discard(c)
                    self._m = None
        stuck = self.no_book() | self.funding_moved()              # held for real, but its orders cannot fill (or, FUNDING_SWITCH, it pays testnet
                                                                   # funding): closed, then the shadow takes it
        perps = {c: (0.0 if c != hx.HEDGE_COIN and self.real_coin(c) and (c in self.iso_only or c in stuck or se.isolated(c, modes)) else w)
                 for c, w in targets["binance_sleeve_perps"].items()}
        targets = {**targets, "binance_sleeve_perps": perps}
        self.__dict__["handing"] = sorted(c for c, w in targets["binance_sleeve_perps"].items()   # closed here for the shadow to carry (HANDOFF)
                                          if not w and held.get(c) and float(targets_in.get(c) or 0.0))
        if self.gear == 1.0:                                       # ungeared: isolated-only markets still go to the shadow (ZRO, ASTER and ZK
            return targets                                         # shorts sat 5-14 % from liquidation at 1x, 2026-11-17), no side balancing
        real = {c: float(w) for c, w in perps.items() if w and c != hx.HEDGE_COIN and self.real_coin(c)}
        long_, short = sum(w for w in real.values() if w > 0), -sum(w for w in real.values() if w < 0)
        if long_ <= 0 or short <= 0 or abs(long_ - short) <= 1e-12:
            return targets
        k_long, k_short = (short / long_, 1.0) if long_ > short else (1.0, long_ / short)
        out = {c: (w * (k_long if w > 0 else k_short) if c in real else w) for c, w in perps.items()}
        return {**targets, "binance_sleeve_perps": out}

    def real_margin_share(self) -> Optional[float]:
        """The account's margin in use over its value, from the clearinghouse. None when it cannot be read."""
        try:
            v, used, _ = account_value(self._post, self.address, mode=getattr(self.real, "mode", None))
            return used / v if v > 0 else float("inf")
        except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError):
            return None

    def own(self, cloid: str) -> None:
        """Written before the order goes, so a crash after it still explains the position at the next start."""
        p = self.state / OWNED
        o = hx._load(p)
        o["cloids"] = (o.get("cloids") or [])[-MAX_CLOIDS:] + [cloid.lower()]
        hx._save(p, o)

    def _own_or_refuse(self, cloids: Sequence[str], closing: bool) -> None:
        """W62 H-6, as mainnet's record_sent: owned.json cannot be written (disk full, a file held open). An opening order is refused
        (the OSError goes on); a close still goes, journal-less, as a trip's or a FLATTEN's close matters more than the start check
        refusing later over a fill it cannot explain. Never lifts a HALT, never sends what would not have gone."""
        try:
            self.own(cloids[0]) if len(cloids) == 1 else self.own_many(cloids)
        except OSError as e:
            if not closing:
                raise
            self._journal_error("owned.json", e)

    def _journal_error(self, what: str, e: BaseException) -> None:
        self.__dict__["journal_error"] = f"{what}: {type(e).__name__}: {str(e)[:120]}"

    def _fills_line(self, rec: dict) -> None:
        """A fills line after an order went: on a full disk the line is lost and noted; the cycle's other orders (closes) still go."""
        try:
            _append(self.fills_path, rec)
        except OSError as e:
            self._journal_error("fills", e)

    def intent(self, orders: Sequence[Tuple[str, str, int, float]]) -> None:
        """The in-flight records (inflight.py: cloid, coin, side, size in the account's units, this pass) of orders about to go, after
        own() and just before the send, in one fsync'd write. A record that cannot be written is noted in the pass and the order still
        goes: owned.json, written just before, is what the start check needs, and the next reconcile reads the fills by time."""
        try:
            at = self.__dict__.get("pass_now")
            inflight.record_open(Path(self.state) / inflight.INFLIGHT, [{"cloid": c, "coin": coin, "side": side, "qty": q} for c, coin, side, q in orders],
                                 pass_id=None if at is None else pd.Timestamp(at).isoformat())
        except Exception as e:                                     # OSError, and anything odd in a path: a record only
            self.__dict__["inflight_error"] = f"{type(e).__name__}: {str(e)[:120]}"

    def settle(self, cloid: str, outcome: Optional[str], detail: str = "") -> None:
        """Closes an in-flight record on an outcome the answer established; None leaves it open for the next start's reconcile."""
        inflight.record_close(Path(self.state) / inflight.INFLIGHT, cloid, outcome, detail=detail)

    def settle_error(self, cloid: str, e: BaseException) -> None:
        """After an order that went and raised: closed as rejected only when the exchange said no; a timeout stays open."""
        if inflight.refused(e):
            self.settle(cloid, inflight.REJECT, f"{type(e).__name__}: {str(e)[:120]}")

    def user_fills(self, since_ms: int) -> list:
        return _info(self._post, {"type": "userFillsByTime", "user": self.address, "startTime": int(since_ms)}) or []

    def _fee(self, oid, since_ms: int) -> Optional[float]:
        """The fee the testnet charged on one order, from its fills. None when they cannot be read."""
        try:
            got = [f for f in self.user_fills(since_ms) if str(f.get("oid")) == str(oid)]
        except (requests.RequestException, ValueError, AttributeError):
            return None
        return sum(float(f.get("fee") or 0.0) for f in got) if got else None

    def _closes(self, o: Order) -> bool:
        """A reduce-only order that takes the whole position off, which the venue takes below its minimum."""
        try:
            held = self.real_account()[1].get(o.coin, 0.0)
        except Exception:                                          # unknown: send it and let the venue decide
            return True
        return abs(o.qty) >= abs(held) * (1 - 1e-6)

    def journal_marks(self, held: Mapping[str, float]) -> dict:
        """For the cycle's journal line: the testnet's marks (each position's value over its size, from the last clearinghouse read; the
        testnet mid where that has none) and mainnet mids, for the coins held. Only prices this cycle already read; no new call."""
        test, main = {}, {}
        mids = getattr(self, "_m", None) or {}
        try:
            mainnet = self.shadow.mids()                           # kept from the cycle by the paper shadow, so no new read
        except Exception:                                          # requests and ccxt raise many types; the marks are a record only
            mainnet = {}
        for c in sorted(c for c, q in held.items() if q):
            if self.real_coin(c):
                m = self._marks.get(c) or mids.get(c)
                if m:
                    test[c] = float(m)
            if mainnet.get(c):
                main[c] = float(mainnet[c])
        return {"t": pd.Timestamp.now(tz="UTC").isoformat(), "testnet": test, "mainnet": main,
                "kind": {"testnet": "mark (positionValue / size), else mid", "mainnet": "mid"}}

    def _sent_usd(self, sym: str, qty: float, o: Order) -> float:
        return float(self.ex.amount_to_precision(sym, qty)) * sent_price(self.ex, sym, o.mid, o.side)

    def _skip(self, o: Order, usd: float, why: str) -> str:
        """Logs a venue skip to testnet_skipped.jsonl and returns the reason the journal and the Fill carry."""
        _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side, "qty": o.qty,
                                               "usd": round(usd, 2), "reduce_only": o.reduce_only, "why": why})
        return f"{VENUE_SKIP} ${MIN_ORDER_USD:.0f} ({'reduce-only' if o.reduce_only else 'opening'} ${usd:.2f}, {why})"

    def venue_order(self, o: Order, pos: Mapping[str, float]) -> Tuple[Optional[Order], str]:
        """The geared view of _venue_order: the order and the position in the account's units, the answer back in the runner's."""
        if self.gear == 1.0 or not self.real_coin(o.coin):
            return self._venue_order(o, pos)
        r, note = self._venue_order(_geared(o, self.gear), {**pos, o.coin: float(pos.get(o.coin, 0.0)) * self.gear})
        return (None if r is None else _geared(r, 1.0 / self.gear)), note

    def _venue_order(self, o: Order, pos: Mapping[str, float]) -> Tuple[Optional[Order], str]:
        """The Executioner asks this before the order gate: (the order to send, a note) or (None, why it is skipped). A real leg's order
        under the minimum is skipped, except a reduce-only order that closes the whole position, which the venue takes. A reduce-only order
        whose gap is at least ROUND_UP_FROM of the minimum is raised to the minimum, never past the position: it can only take risk off.
        An opening order is never enlarged. Shadow legs have no minimum here."""
        if not self.real_coin(o.coin):
            return o, ""
        sym = market_symbol(self.ex, o.coin)
        gap = abs(o.qty) * o.mid
        sent = self._sent_usd(sym, o.qty, o)
        if gap >= MIN_ORDER_USD and sent >= MIN_ORDER_USD:
            return o, ""
        held = abs(float(pos.get(o.coin, 0.0)))
        if o.reduce_only and held and abs(o.qty) >= held * (1 - 1e-6):
            if o.coin in self.no_book():                           # dust in a market with nobody to take it: left, not failed every hour
                return None, self._skip(o, gap, "dust in a market with no testnet book")
            return o, ""                                           # a whole close, which the venue takes below its minimum
        if o.reduce_only and held and gap >= MIN_ORDER_USD * ROUND_UP_FROM - 1e-9:
            px = sent_price(self.ex, sym, o.mid, o.side)
            q = MIN_ORDER_USD / px if px > 0 else float("inf")
            for _ in range(400):                                   # the smallest size that clears the minimum after the venue's rounding
                if q >= held * (1 - 1e-6):
                    q = held                                       # never past closing the position
                    break
                a = float(self.ex.amount_to_precision(sym, q))
                if a > abs(o.qty) and self._sent_usd(sym, a, o) >= MIN_ORDER_USD and a * o.mid >= MIN_ORDER_USD:
                    q = a
                    break
                q *= 1.002
            else:
                return None, self._skip(o, gap, f"under the ${MIN_ORDER_USD:.0f} minimum, and no size within 2x of it clears the venue's rounding")
            whole = " (the whole position)" if q == held else ""
            return (Order(o.coin, o.side, q, True, o.mid, o.cloid),
                    f"reduce-only raised from ${gap:.2f} to ${q * o.mid:.2f}{whole}, the venue's ${MIN_ORDER_USD:.0f} minimum")
        why = f"under the ${MIN_ORDER_USD:.0f} minimum" + ("" if gap < MIN_ORDER_USD else " after rounding")
        return None, self._skip(o, gap if gap < MIN_ORDER_USD else sent, why)

    def _clocked(self, started: float, n: int) -> None:
        """For the pass's timing line (run_testnet): when its first order reached the venue, when its last came back, how many there were."""
        d = self.__dict__
        d.setdefault("first_order_at", started)
        d["last_order_at"] = time.monotonic()
        d["orders_seen"] = d.get("orders_seen", 0) + n

    def submit(self, o: Order) -> Fill:
        """A real leg's order goes at gear times its size, and its fill comes back in the runner's units. An order that adds exposure is not
        sent while the account's margin is past REAL_MARGIN_MAX of its value, or cannot be read."""
        t = time.monotonic()
        try:
            return self._geared_submit(o)
        finally:
            self._clocked(t, 1)
            _heartbeat()

    def _geared_submit(self, o: Order) -> Fill:
        from . import oms_switches as sw
        if sw.TESTNET_HALT_PER_ORDER and (self.state / "HALT").exists() and not o.reduce_only:
            return Fill(o.coin, False, error="halted: HALT refuses opening orders, reductions only")
        if self.gear == 1.0 or not self.real_coin(o.coin):
            return self._submit(o)
        if not o.reduce_only:
            if sw.MARGIN_INCLUDE_ORDER:
                reading = self._margin_reading()
                g = _geared(o, self.gear)
                sym = market_symbol(self.ex, o.coin)
                try:
                    est_amt = float(self.ex.amount_to_precision(sym, g.qty))
                except Exception:
                    est_amt = abs(g.qty)
                if reading is None:
                    share: Optional[float] = None
                    add_share = float("inf")
                else:
                    lev = reading[2].get(o.coin, 1.0)
                    share = reading[0] / reading[1] if reading[1] > 0 else float("inf")
                    add_share = (est_amt * g.mid / lev) / reading[1] if reading[1] > 0 else float("inf")
                if share is None or not math.isfinite(share) or share < 0 or not math.isfinite(add_share) or share + add_share > REAL_MARGIN_MAX:
                    why = f"{GEAR_SKIP} {REAL_MARGIN_MAX:.0%} of equity" + ("" if share is None else f" ({share:.0%} + {add_share:.0%})")
                    _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side,
                                                           "qty": o.qty * self.gear, "usd": round(abs(o.qty) * o.mid * self.gear, 2),
                                                           "reduce_only": False, "why": why})
                    return Fill(o.coin, False, 0.0, None, why)
            else:
                share = self.real_margin_share()
                if share is None or not math.isfinite(share) or share < 0 or share > REAL_MARGIN_MAX:
                    why = f"{GEAR_SKIP} {REAL_MARGIN_MAX:.0%} of equity" + ("" if share is None else f" ({share:.0%})")
                    _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side,
                                                           "qty": o.qty * self.gear, "usd": round(abs(o.qty) * o.mid * self.gear, 2),
                                                           "reduce_only": False, "why": why})
                    return Fill(o.coin, False, 0.0, None, why)
        f = self._submit(_geared(o, self.gear))
        return Fill(f.coin, f.ok, None if f.filled_qty is None else float(f.filled_qty) / self.gear, f.avg_px, f.error)

    def book_slippage(self, o: Order, amount: float) -> Tuple[Optional[str], float]:
        """(the slippage to send this real order with, how much of it the book can take inside that) from the testnet's own order book.
        None when nothing rests inside the limit the order may pay. An unreadable book gives the usual slippage, as before.
        An order that adds exposure, or trims a position, pays at most OPEN_SLIP_MAX and takes what rests inside it; the rest waits for
        the next cycle. Only an order that closes a whole position (a flatten, a market being left) may reach CLOSE_SLIP_MAX."""
        post = getattr(self, "_post", None)
        if post is None or not o.mid or o.mid <= 0:
            return MAX_SLIPPAGE, amount
        try:
            bids, asks = _info(post, {"type": "l2Book", "coin": o.coin})["levels"]
            side = asks if o.side > 0 else bids
            levels = [(float(x["px"]), float(x["sz"])) for x in side]
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return MAX_SLIPPAGE, amount
        d = 1.0 if o.side > 0 else -1.0

        def reach(cap: float) -> Tuple[Optional[float], float]:
            need, got = None, 0.0
            for px, sz in levels:
                away = (px / o.mid - 1.0) * d
                if away > cap:
                    break
                got += sz
                need = away
                if got >= amount:
                    break
            return need, got
        cap = OPEN_SLIP_MAX
        self.__dict__["last_cap"] = (o.coin, cap)
        need, got = reach(cap)
        if o.reduce_only and (need is None or got < amount) and self._closes(o):
            cap = self.close_cap(o.coin)
            self.__dict__["last_cap"] = (o.coin, cap)
            need, got = reach(cap)
            if need is None:                                       # for the STUCK record (update_stuck); no order depends on it
                self.__dict__.setdefault("stuck_now", {})[o.coin] = abs(amount) * o.mid
            else:
                self.__dict__.setdefault("whole_sent", set()).add(o.coin)
        if need is None:
            return None, 0.0
        if need + SLIP_ROOM <= float(MAX_SLIPPAGE):                # a normal book: the usual slippage, exactly as before
            return MAX_SLIPPAGE, min(got, amount)
        return f"{min(cap, need + SLIP_ROOM):.4f}", min(got, amount)

    def _book_skip_why(self, o: Order) -> str:
        """The book skip's reason, naming the band this order was really tried at: a trim was tried at OPEN_SLIP_MAX only, though the
        line used to say '(2% for a whole close)' for every reduce-only order."""
        coin, cap = self.__dict__.get("last_cap") or (None, OPEN_SLIP_MAX)
        whole = coin == o.coin and cap > OPEN_SLIP_MAX
        return f"{BOOK_SKIP} within {OPEN_SLIP_MAX:.1%} of the price on this book" + (f" ({cap:.0%} for a whole close)" if whole else "")

    def close_cap(self, coin: str) -> float:
        """The most a whole close of this market may pay: CLOSE_SLIP_MAX, or with the owner's EXIT_SWITCH, once its close has found
        nothing for STUCK_AFTER_H hourly passes, the next of STUCK_STEPS for each further failed hour, never past STUCK_SLIP_MAX."""
        if not exit_on():
            return CLOSE_SLIP_MAX
        rec = self.__dict__.get("_stuck_rec")
        if rec is None:
            try:
                rec = hx._load(Path(self.state) / STUCK).get("coins") or {}
            except (OSError, ValueError, AttributeError, TypeError):
                rec = {}
            self.__dict__["_stuck_rec"] = rec
        try:
            n = int((rec.get(coin) or {}).get("n", 0))
        except (TypeError, ValueError, AttributeError):
            n = 0
        return CLOSE_SLIP_MAX if n < STUCK_AFTER_H else STUCK_STEPS[min(n - STUCK_AFTER_H, len(STUCK_STEPS) - 1)]

    def lower_leverage(self, coin: str, sym: str) -> Tuple[Optional[int], str]:
        """Step this market's cross leverage down one notch on the testnet account: (the new leverage, "") or (None, why not) when it is
        isolated, already at 1x, unreadable or refused."""
        try:
            lev = (_info(self._post, {"type": "activeAssetData", "user": self.address, "coin": coin}) or {}).get("leverage") or {}
            if lev.get("type") != "cross":
                return None, f"margin is {lev.get('type') or 'unreadable'}, not cross"
            cur = float(lev["value"])
            nxt = max((x for x in LEV_STEPS if x < cur), default=None)
            if nxt is None:
                return None, f"already at {cur:g}x"
            self.guard()
            self.ex.set_leverage(nxt, sym, {"marginMode": "cross"})
            return nxt, ""
        except Exception as e:                                     # a failed change leaves the order failed; nothing else depends on it
            return None, f"{type(e).__name__}: {str(e)[:160]}"

    def cancel_resting(self) -> List[str]:
        """Cancels every resting close of this runner on the account (by id); returns the coins. Read failures raise: no start without it."""
        mine: Dict[str, List[str]] = {}
        for o in self.ex.fetch_open_orders() or []:
            cid = str((o.get("clientOrderId") or (o.get("info") or {}).get("cloid") or "")).lower()
            if is_resting_cloid(cid):
                coin = str((o.get("info") or {}).get("coin") or str(o.get("symbol") or "").split("/")[0])
                mine.setdefault(coin, []).append(cid)
        for coin, cids in sorted(mine.items()):
            self.guard()
            self.ex.cancel_orders([], tc.symbol(coin), {"clientOrderId": cids})
        hx._save(Path(self.state) / RESTING, {"cancelled": sorted(mine), "resting": {}})
        return sorted(mine)

    def rest_closes(self) -> Dict[str, dict]:
        """RESTING_SWITCH: each whole close of this pass that found nothing inside its band (stuck_now), still held, rests as a reduce-only
        post-only limit for the whole position. {coin: what happened}; the record is RESTING."""
        out: Dict[str, dict] = {}
        try:
            _, held = self.real_account()
        except Exception as e:                                     # unread: nothing rests this pass
            return {"error": {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}}
        rec = {}
        for c in sorted(dict(getattr(self, "stuck_now", None) or {})):
            q = float(held.get(c) or 0.0)
            if not q or self.dust(c, q):
                continue
            side = -1 if q > 0 else 1
            try:
                bids, asks = _info(self._post, {"type": "l2Book", "coin": c})["levels"]
                bb = float(bids[0]["px"]) if bids else None
                ba = float(asks[0]["px"]) if asks else None
                sym = tc.symbol(c)
                m = self.ex.market(sym)
                tick = float((m.get("precision") or {}).get("price") or 0.0)
                mark = float(self._marks.get(c) or self._testnet_mids().get(c) or 0.0)     # the mark; the mid only where none was read
                px = resting_price(side, mark, bb, ba, tick, self.close_cap(c))
                if px is None:
                    out[c] = {"ok": False, "error": "no price can rest"}
                    continue
                raw = px
                px = float(self.ex.price_to_precision(sym, raw))
                for _ in range(5):                                 # rounding to the venue's 5 significant figures must not reach the touch
                    if (side > 0 and ba is not None and px >= ba) or (side < 0 and bb is not None and px <= bb):
                        raw = raw * (1 - side * 1e-4)
                        px = float(self.ex.price_to_precision(sym, raw))
                if (side > 0 and ba is not None and px >= ba) or (side < 0 and bb is not None and px <= bb):
                    out[c] = {"ok": False, "error": "no price inside the spread after rounding"}
                    continue
                qty = float(self.ex.amount_to_precision(sym, abs(q)))
                cid = RESTING_PREFIX + secrets.token_hex(12)
                self._own_or_refuse([cid], closing=True)               # always reduce-only
                self.__dict__.setdefault("pass_owned_coins", set()).add(c)
                self.guard()
                self.intent([(cid, c, side, qty)])
                try:
                    ans = self.ex.create_order(sym, "limit", "buy" if side > 0 else "sell", qty, px,
                                               {"reduceOnly": True, "postOnly": True, "clientOrderId": cid})
                except Exception as e:
                    self.settle_error(cid, e)
                    raise
                self.settle(cid, inflight.outcome_of(ans))
                rec[cid] = {"coin": c, "side": side, "qty": qty, "px": px, "mark": mark, "best_bid": bb, "best_ask": ba}
                out[c] = {"ok": True, "px": px, "qty": qty, "from_mark_bp": round((px / mark - 1) * 1e4, 1) if mark else None}
            except Exception as e:                                 # this coin waits for the next pass's hourly close
                out[c] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
        try:
            hx._save(Path(self.state) / RESTING, {"resting": rec})
        except OSError as e:                                       # they rest already; cancel_resting finds them by their id prefix
            self._journal_error(RESTING, e)
        return out

    def sweep_split(self) -> Dict[str, dict]:
        """SWEEP_SWITCH: one reduce-only close of the account's part of each market the shadow carries (not dust, not the HYPE hedge),
        in account units at the testnet's mid, through _submit's checks and book band. {coin: what happened}."""
        try:
            _, held = self.real_account()
            mids = self._testnet_mids()
        except Exception as e:                                     # unread: nothing is sent, the next pass tries again
            return {"error": {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}}
        out: Dict[str, dict] = {}
        for c, q in sorted(held.items()):
            if not q or c == hx.HEDGE_COIN or c not in self.listed or self.real_coin(c) or self.dust(c, q):
                continue
            mid = float(mids.get(c) or 0.0)
            if mid <= 0:
                out[c] = {"ok": False, "error": "no testnet price"}
                continue
            o = Order(c, -1 if q > 0 else 1, abs(float(q)), True, mid, "0x" + secrets.token_hex(16))
            self.__dict__["sweeping"] = {c}
            try:
                f = self._submit(o)
            finally:
                self.__dict__["sweeping"] = set()
            out[c] = {"ok": bool(f.ok), "filled": f.filled_qty, "px": f.avg_px, "usd": round(abs(float(q)) * mid, 2), "error": f.error or ""}
        return out

    def _submit(self, o: Order) -> Fill:
        if not self.real_coin(o.coin):
            if o.reduce_only:                                      # the paper book takes off at most what it holds
                self._sent(o.cloid, min(abs(o.qty), abs(float(self.shadow.s["qty"].get(o.coin, 0.0)))))
            f = self.shadow.submit(o)
            _append(self.state / SHADOW_FILLS, {**_fill_line(self.runner, "shadow", o.coin, o.side, o.qty, o.mid, o.cloid, o.reduce_only, f.ok,
                                                             f.filled_qty, f.avg_px, None, error=f.error), "venue": "paper shadow",
                                                "cost_bp": self.shadow.fill_cost_bp(o.coin)})
            return f
        if abs(o.qty) * o.mid < MIN_ORDER_USD and not (o.reduce_only and self._closes(o)):   # rejected by the venue unless it closes the whole position
            return Fill(o.coin, False, 0.0, None, self._skip(o, abs(o.qty) * o.mid, f"under the ${MIN_ORDER_USD:.0f} minimum"))     # not sent, not a failure
        self.guard()                                               # outside the try: a failed check stops the cycle, and nothing is sent
        sym, t0 = market_symbol(self.ex, o.coin), int(time.time() * 1000) - 5_000
        oid, fee, went = None, None, False
        try:
            amount = float(self.ex.amount_to_precision(sym, o.qty))
            if o.reduce_only:
                self._sent(o.cloid, self._sent_real(o.coin, amount))
            slip, room = self.book_slippage(o, amount) if amount > 0 else (MAX_SLIPPAGE, 0.0)
            if slip is None:                                       # nobody to trade with inside the limit: not sent, tried again next cycle
                if not o.reduce_only:
                    self._mark_no_book(o.coin)
                why = self._book_skip_why(o)
                _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side, "qty": o.qty,
                                                       "usd": round(abs(o.qty) * o.mid, 2), "reduce_only": o.reduce_only, "why": why})
                return Fill(o.coin, False, 0.0, None, why)
            band = None if o.reduce_only else price_band_breach(o.mid, sent_price(self.ex, sym, o.mid, o.side, slip))    # an opening order's limit too far from its mid
            if amount <= 0:
                f = Fill(o.coin, False, error="quantity rounds to zero")
            elif band:
                f = Fill(o.coin, False, error=band)
            elif amount * sent_price(self.ex, sym, o.mid, o.side) < MIN_ORDER_USD and not (o.reduce_only and self._closes(o)):
                return Fill(o.coin, False, 0.0, None, self._skip(o, amount * sent_price(self.ex, sym, o.mid, o.side),
                                                                 f"under the ${MIN_ORDER_USD:.0f} minimum after rounding"))
            else:
                price = float(self.ex.price_to_precision(sym, o.mid))
                self._own_or_refuse([o.cloid], closing=o.reduce_only)
                self.__dict__.setdefault("pass_owned_coins", set()).add(o.coin)
                self.guard()
                self.intent([(o.cloid, o.coin, o.side, amount)])
                went = True
                r = self.ex.create_order(sym, "market", "buy" if o.side > 0 else "sell", amount, price,
                                         {"reduceOnly": o.reduce_only, "clientOrderId": o.cloid, "slippage": slip})
                self.settle(o.cloid, inflight.outcome_of(r))
                filled, avg = r.get("filled"), r.get("average")
                try:
                    confirmed = all(math.isfinite(float(x)) and float(x) > 0 for x in (filled, avg))
                except (TypeError, ValueError, OverflowError):
                    confirmed = False
                if confirmed and not o.reduce_only and float(filled) < PARTIAL_SHARE * amount:      # the book held only part of it
                    self.__dict__.setdefault("partial", set()).add(o.coin)
                # An accepted order is not proof of a fill. Keep its owned ID for
                # reconciliation; never resend an ambiguous response here.
                f = (Fill(o.coin, True, float(filled), float(avg)) if confirmed else
                     Fill(o.coin, False, error="unconfirmed fill: reconcile owned order before retry"))
                oid = r.get("id")
                fee = (r.get("fee") or {}).get("cost")
                if fee is None and oid:
                    fee = self._fee(oid, t0)
        except Exception as e:                                     # ccxt raises many types; none may stop the other orders
            if went:
                self.settle_error(o.cloid, e)
            f = Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")
            if (NO_BOOK_ERROR in str(e).lower() or ORACLE_ERROR in str(e).lower()) and not o.reduce_only:
                self._mark_no_book(o.coin)
            elif TIER_ERROR in str(e).lower() and not o.reduce_only:
                lev, why_not = self.lower_leverage(o.coin, sym) if tc.LEVERAGE_SWITCH.exists() else (None, "the owner's switch for lowering leverage is off")
                why = TIER_SKIP + (f": leverage set to {lev}x, sent again next cycle" if lev else f": the position stays at the size the testnet allows ({why_not})")
                _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side, "qty": o.qty,
                                                       "usd": round(abs(o.qty) * o.mid, 2), "reduce_only": o.reduce_only, "why": why,
                                                       "skipped": True, "skip_reason": "TIER_SKIP"})
                return Fill(o.coin, False, 0.0, None, why)                    # the venue's limit, not a fault: logged under skipped, never fills.jsonl failures
        self._fills_line(_fill_line(self.runner, "perp", o.coin, o.side, o.qty, o.mid, o.cloid, o.reduce_only, f.ok, f.filled_qty, f.avg_px,
                                    None if fee is None else float(fee), oid, f.error))
        return f

    # ------------------------------------------------------------------ B5: a cycle's real orders in one action, behind state/testnet/BATCH
    def batches(self) -> bool:
        return batch_on()

    def submit_many(self, orders: Sequence[Order]) -> List[Fill]:
        """Without the owner's BATCH file, or for a single order: submit, order by order, exactly as before. With it: every order gets the
        checks submit and _submit make (the margin line, the minimum, the book, the price band), one order at a time; those that pass go
        as one signed action, at most BATCH_MAX orders and one order a market in each; each fill is recorded as _submit records it."""
        orders = list(orders)
        if len(orders) < 2 or not batch_on():
            return [self.submit(o) for o in orders]
        t = time.monotonic()
        try:
            return self._submit_batch(orders)
        finally:
            self._clocked(t, len(orders))
            _heartbeat()

    def _margin_reading(self) -> Optional[Tuple[float, float, Dict[str, float]]]:
        """(margin in use, account value, the leverage of each market held) from one clearinghouse reading. None when it cannot be read."""
        try:
            v, used, j = account_value(self._post, self.address, mode=getattr(self.real, "mode", None))
        except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError):
            return None
        lev: Dict[str, float] = {}
        for a in j.get("assetPositions") or []:
            p = a.get("position") or {}
            try:
                x = float((p.get("leverage") or {}).get("value"))
            except (TypeError, ValueError):
                continue
            if p.get("coin") and math.isfinite(x) and x >= 1.0:
                lev[p["coin"]] = x
        return used, v, lev

    def _submit_batch(self, orders: List[Order]) -> List[Fill]:
        """The margin line in a batch: submit reads the account before each opening order, so it sees what the orders before it took or
        freed. A batch has one reading for all its orders, so each opening order accepted is added to that reading before the next is
        judged: at its market's own leverage when the account holds that market, and in full (as at 1x, which no market is below) when
        it does not. The figure can only run high. When it is past the line while orders are still waiting to go (the batch's own
        openings counted high, or reductions that will free margin), they are sent, the account is read again and the order is judged on
        the new reading. So an order is refused here only on a reading taken with every earlier order gone, as in submit."""
        out: List[Optional[Fill]] = [None] * len(orders)
        legs: List[Tuple[int, BatchLeg]] = []
        reading: Optional[Tuple[float, float, Dict[str, float]]] = None
        read, added = False, 0.0

        def send() -> None:
            nonlocal read, added
            if legs:
                self._send_legs(orders, legs, out)
            legs.clear()
            read, added = False, 0.0
        from . import oms_switches as sw
        for i, o in enumerate(orders):
            if sw.TESTNET_HALT_PER_ORDER and (self.state / "HALT").exists() and not o.reduce_only:
                out[i] = Fill(o.coin, False, error="halted: HALT refuses opening orders, reductions only")
                continue
            if not self.real_coin(o.coin):                         # a paper shadow leg: filled now, as submit does
                out[i] = self._submit(o)
                continue
            geared = self.gear != 1.0
            g = _geared(o, self.gear) if geared else o
            if any(l.order.coin == o.coin for _, l in legs):       # one order a market in an action: a flip's opening order is priced
                send()                                             # from the book its close has left
            if geared and not o.reduce_only:
                share: Optional[float] = None
                est_amt = abs(g.qty)
                if sw.MARGIN_INCLUDE_ORDER:
                    try:
                        est_amt = float(self.ex.amount_to_precision(market_symbol(self.ex, o.coin), g.qty))
                    except Exception:
                        est_amt = abs(g.qty)
                for _ in range(2):
                    if not read or reading is None:                # an unreadable account is read again for the next order, as in submit
                        reading, read = self._margin_reading(), True
                    if reading is None:
                        share = None
                    else:
                        order_margin = (est_amt * g.mid / reading[2].get(o.coin, 1.0)) if sw.MARGIN_INCLUDE_ORDER else 0.0
                        share = (reading[0] + added + order_margin) / reading[1] if reading[1] > 0 else float("inf")
                    over = share is None or not math.isfinite(share) or share < 0 or share > REAL_MARGIN_MAX
                    if not over or not legs:
                        break
                    send()                                         # the orders before it go first, as they would have one by one
                if over:
                    why = f"{GEAR_SKIP} {REAL_MARGIN_MAX:.0%} of equity" + ("" if share is None else f" ({share:.0%})")
                    _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side,
                                                           "qty": o.qty * self.gear, "usd": round(abs(o.qty) * o.mid * self.gear, 2),
                                                           "reduce_only": False, "why": why})
                    out[i] = Fill(o.coin, False, 0.0, None, why)
                    continue
            f, leg = self._prepare(g)
            if leg is None:
                out[i] = self._runner_fill(f, geared)
                continue
            if geared and not o.reduce_only and reading is not None:
                added += leg.amount * g.mid / reading[2].get(o.coin, 1.0)
            legs.append((i, leg))
            if len(legs) >= BATCH_MAX:
                send()
        send()
        return out

    def _sent_real(self, coin: str, amount: float) -> float:
        """A real reduce-only order's size after the market's rounding (account units), capped at the position the account held, in the
        runner's units."""
        held = (getattr(self, "_held", None) or {}).get(coin)
        return (min(amount, abs(float(held))) if held else amount) / self.gear

    def _runner_fill(self, f: Fill, geared: bool) -> Fill:
        """A real leg's fill in the runner's units, as submit returns it."""
        return Fill(f.coin, f.ok, None if f.filled_qty is None else float(f.filled_qty) / self.gear, f.avg_px, f.error) if geared else f

    def _record(self, o: Order, f: Fill, fee: Optional[float], oid) -> None:
        if not f.ok and isinstance(f.error, str) and f.error.startswith(TIER_SKIP):
            return
        self._fills_line(_fill_line(self.runner, "perp", o.coin, o.side, o.qty, o.mid, o.cloid, o.reduce_only, f.ok, f.filled_qty, f.avg_px,
                                    None if fee is None else float(fee), oid, f.error))

    def _refused(self, o: Order, sym: str, shown: str, text: str) -> Fill:
        """What _submit does with an order the venue refused: an opening order nobody could take, or priced too far from the oracle, marks
        its market as having no book; one at the size limit for its leverage steps the leverage down and is a venue skip."""
        f = Fill(o.coin, False, error=shown)
        low = text.lower()
        if (NO_BOOK_ERROR in low or ORACLE_ERROR in low) and not o.reduce_only:
            self._mark_no_book(o.coin)
        elif TIER_ERROR in low and not o.reduce_only:
            lev, why_not = self.lower_leverage(o.coin, sym) if tc.LEVERAGE_SWITCH.exists() else (None, "the owner's switch for lowering leverage is off")
            why = TIER_SKIP + (f": leverage set to {lev}x, sent again next cycle" if lev else f": the position stays at the size the testnet allows ({why_not})")
            _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side, "qty": o.qty,
                                                   "usd": round(abs(o.qty) * o.mid, 2), "reduce_only": o.reduce_only, "why": why,
                                                   "skipped": True, "skip_reason": "TIER_SKIP"})
            f = Fill(o.coin, False, 0.0, None, why)
        return f

    def _prepare(self, o: Order) -> Tuple[Optional[Fill], Optional[BatchLeg]]:
        """_submit's checks on a real order, in its order and with its lines written, up to the point where it would send: (the Fill of an
        order skipped or refused here, None), or (None, the leg to put in the batch). o is in the account's units."""
        if abs(o.qty) * o.mid < MIN_ORDER_USD and not (o.reduce_only and self._closes(o)):
            return Fill(o.coin, False, 0.0, None, self._skip(o, abs(o.qty) * o.mid, f"under the ${MIN_ORDER_USD:.0f} minimum")), None
        self.guard()                                               # outside the try: a failed check stops the cycle, and nothing is sent
        sym = market_symbol(self.ex, o.coin)
        try:
            amount = float(self.ex.amount_to_precision(sym, o.qty))
            if o.reduce_only:
                self._sent(o.cloid, self._sent_real(o.coin, amount))
            slip, _ = self.book_slippage(o, amount) if amount > 0 else (MAX_SLIPPAGE, 0.0)
            if slip is None:                                       # nobody to trade with inside the limit: not sent, tried again next cycle
                if not o.reduce_only:
                    self._mark_no_book(o.coin)
                why = self._book_skip_why(o)
                _append(self.state.parent / SKIPPED, {"t": pd.Timestamp.now(tz="UTC").isoformat(), "coin": o.coin, "side": o.side, "qty": o.qty,
                                                       "usd": round(abs(o.qty) * o.mid, 2), "reduce_only": o.reduce_only, "why": why})
                return Fill(o.coin, False, 0.0, None, why), None
            band = None if o.reduce_only else price_band_breach(o.mid, sent_price(self.ex, sym, o.mid, o.side, slip))
            if amount <= 0:
                f = Fill(o.coin, False, error="quantity rounds to zero")
            elif band:
                f = Fill(o.coin, False, error=band)
            elif amount * sent_price(self.ex, sym, o.mid, o.side) < MIN_ORDER_USD and not (o.reduce_only and self._closes(o)):
                return Fill(o.coin, False, 0.0, None, self._skip(o, amount * sent_price(self.ex, sym, o.mid, o.side),
                                                                 f"under the ${MIN_ORDER_USD:.0f} minimum after rounding")), None
            else:
                return None, BatchLeg(o, sym, amount, float(self.ex.price_to_precision(sym, o.mid)), slip)
        except Exception as e:                                     # ccxt raises many types; none may stop the other orders
            f = self._refused(o, sym, f"{type(e).__name__}: {str(e)[:200]}", str(e))
        self._record(o, f, None, None)
        return f, None

    def own_many(self, cloids: Sequence[str]) -> None:
        """own, for every order of an action in one write, before the action goes."""
        p = self.state / OWNED
        o = hx._load(p)
        o["cloids"] = (o.get("cloids") or [])[-MAX_CLOIDS:] + [c.lower() for c in cloids]
        hx._save(p, o)

    def _fees(self, oids: Sequence[str], since_ms: int) -> Dict[str, float]:
        """_fee for several orders from one read of the account's fills: the fee charged on each order id that has fills."""
        want, out = {str(x) for x in oids}, {}
        if not want:
            return out
        try:
            for f in self.user_fills(since_ms):
                k = str(f.get("oid"))
                if k in want:
                    out[k] = out.get(k, 0.0) + float(f.get("fee") or 0.0)
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            return {}
        return out

    def _send_legs(self, orders: List[Order], legs: List[Tuple[int, BatchLeg]], out: List[Optional[Fill]]) -> None:
        """One action for these legs, then for each what _submit does after its own send: the confirmed-fill rule, the part-fill mark, the
        fee, the refusal handling and the fills line. A leg whose action provably never reached the book goes through submit's own path;
        one whose outcome is not established is a failed order under its owned client id, and is never sent again here."""
        started, t0 = time.monotonic(), int(time.time() * 1000) - 5_000
        try:
            self.own_many([l.order.cloid for _, l in legs])        # before the action goes, as own is before each order
        except OSError as e:                                       # W62 H-6: the openings are refused, the closes go journal-less
            self._journal_error("owned.json", e)
            for i, l in legs:
                if not l.order.reduce_only:
                    out[i] = Fill(l.order.coin, False, error=f"opening refused: owned.json not written ({type(e).__name__})")
                    self._record(l.order, out[i], None, None)
            legs = [(i, l) for i, l in legs if l.order.reduce_only]
            if not legs:
                return
        self.__dict__.setdefault("pass_owned_coins", set()).update(l.order.coin for _, l in legs)
        self.intent([(l.order.cloid, l.order.coin, l.order.side, l.amount) for _, l in legs])
        results = send_batch(self.ex, [l for _, l in legs], self.guard, lambda body: _info(self._post, body), self.address)
        fees = self._fees([r.oid for r in results if r.state == LEG_FILLED and r.fee is None and r.oid], t0)
        geared = self.gear != 1.0
        for (i, leg), r in zip(legs, results):
            o = leg.order
            if r.state == LEG_UNSENT:
                self.settle(o.cloid, inflight.UNSENT, r.error)      # provably never reached the book; submit records its own send
                out[i] = self._geared_submit(orders[i])
                continue
            fee = None
            if r.state == LEG_FILLED:
                confirmed = all(x is not None and math.isfinite(x) and x > 0 for x in (r.filled, r.avg))
                if confirmed:
                    self.settle(o.cloid, inflight.FILL, r.via)
                if confirmed and not o.reduce_only and r.filled < PARTIAL_SHARE * leg.amount:      # the book held only part of it
                    self.__dict__.setdefault("partial", set()).add(o.coin)
                f = (Fill(o.coin, True, float(r.filled), float(r.avg)) if confirmed else
                     Fill(o.coin, False, error="unconfirmed fill: reconcile owned order before retry"))
                fee = r.fee if r.fee is not None else fees.get(str(r.oid))
            elif r.state == LEG_REFUSED:
                self.settle(o.cloid, inflight.REJECT, r.error)
                f = self._refused(o, leg.sym, f"venue refused: {r.error[:200]}", f"{r.error} {STATUS_ERRORS.get(r.status, '')}")
            else:
                f = Fill(o.coin, False, error=f"unconfirmed fill: reconcile owned order before retry ({r.error[:160]})")
            self._record(o, f, fee, r.oid)
            out[i] = self._runner_fill(f, geared)
        states = [r.state for r in results]
        entry = {"orders": len(legs), "s": round(time.monotonic() - started, 2), "one_by_one": states.count(LEG_UNSENT),
                 "unconfirmed": sum(x not in (LEG_FILLED, LEG_REFUSED, LEG_UNSENT) for x in states)}
        notes = sorted({r.error[:160] for r in results if r.via != "answer" and r.error})
        if notes:
            entry["notes"] = notes[:3]
        self.__dict__.setdefault("batch_log", []).append(entry)


class RecordedSpot(hx.TestnetSpot):
    """hl_core's testnet spot leg, with its client ids owned and its fills recorded like the perps'."""

    def __init__(self, venue: StackTestnetVenue):
        super().__init__(venue.real)
        self.stack = venue

    def trade(self, side: int, qty: float, px: float, cloid: str) -> Tuple[bool, str]:
        self.stack.guard()
        oid = fee = r = None
        err, went = "", False
        try:
            amount = float(self.ex.amount_to_precision(hx.SPOT_SYMBOL, qty))
            band = price_band_breach(px, sent_price(self.ex, hx.SPOT_SYMBOL, px, side)) if side > 0 else None   # a spot buy is new risk; a sale is not held
            if amount <= 0:
                err = "quantity rounds to zero"
            elif band:
                err = band
            else:
                self.stack._own_or_refuse([cloid], closing=side < 0)  # a sale takes off spot held; a buy is new risk
                self.stack.__dict__.setdefault("pass_owned_coins", set()).add(hx.HEDGE_COIN)
                self.stack.guard()
                self.stack.intent([(cloid, hx.SPOT_SYMBOL, side, amount)])
                went = True
                r = self.ex.create_order(hx.SPOT_SYMBOL, "market", "buy" if side > 0 else "sell", amount, float(self.ex.price_to_precision(hx.SPOT_SYMBOL, px)),
                                         {"clientOrderId": cloid, "slippage": MAX_SLIPPAGE})
                self.stack.settle(cloid, inflight.outcome_of(r))
                oid, fee = r.get("id"), (r.get("fee") or {}).get("cost")
        except Exception as e:                                     # a failed spot order must not stop the cycle's checks
            if went:
                self.stack.settle_error(cloid, e)
            err = f"{type(e).__name__}: {str(e)[:200]}"
        ok = not err
        self.stack._fills_line(_fill_line(self.stack.runner, "spot", hx.HEDGE_COIN, side, qty, px, cloid, False, ok,
                                          (r or {}).get("filled"), (r or {}).get("average"), None if fee is None else float(fee), oid, err))
        return ok, err


def _spot_coin(coin: str) -> bool:
    return coin.startswith("@") or "/" in coin


def _mismatch(held: Dict[str, float], exp: Dict[str, float], spot: float, exp_spot: float) -> List[str]:
    out = []
    for c in sorted(set(held) | set(exp)):
        h, e = float(held.get(c, 0.0)), float(exp.get(c, 0.0))
        if abs(h - e) > 1e-9 + 1e-6 * max(abs(h), abs(e)):
            out.append(f"{c} held {h:g}, this runner left {e:g}")
    if abs(spot - exp_spot) > 1e-6 + 1e-4 * max(abs(spot), abs(exp_spot)):     # spot fees are taken in the coin bought
        out.append(f"spot {hx.HEDGE_COIN} held {spot:g}, this runner left {exp_spot:g}")
    return out


def check_owned(venue: StackTestnetVenue, spot, state: Path, cancel: bool = True) -> dict:
    """Refuses start unless every position, the spot HYPE and the open orders are this runner's own. See the module's notes.
    cancel: a trading pass's start cancels this runner's resting closes first (RESTING_SWITCH), so none can fill while the account is
    read. The end of a pass and a limits-only pass leave them resting; a fill landing between the account read and the fill read could
    then look foreign, so with closes resting a mismatch is read once more before it refuses."""
    resting = bool(hx._load(Path(state) / RESTING).get("resting"))
    if cancel and (resting_on() or resting):
        venue.cancel_resting()
        resting = False
    try:
        return _check_owned(venue, spot, state, resting)
    except Refused:
        if not resting:
            raise
        time.sleep(2.0)
        return _check_owned(venue, spot, state, resting)


def _bad_coins(held: Dict[str, float], exp: Dict[str, float], spot: float, exp_spot: float) -> Set[str]:
    """Exact set of coins whose held and expected sizes disagree (for DST-1 late-fill retry)."""
    coins: Set[str] = set()
    for c in set(held) | set(exp):
        h, e = float(held.get(c, 0.0)), float(exp.get(c, 0.0))
        if abs(h - e) > 1e-9 + 1e-6 * max(abs(h), abs(e)):
            coins.add(c)
    if abs(spot - exp_spot) > 1e-6 + 1e-4 * max(abs(spot), abs(exp_spot)):
        coins.add(hx.HEDGE_COIN)
    return coins


def _check_owned(venue: StackTestnetVenue, spot, state: Path, resting: bool) -> dict:
    from . import oms_switches as sw
    o = hx._load(Path(state) / OWNED)
    _, held = venue.real_account()
    spot_held = spot.holding() if isinstance(spot, RecordedSpot) else 0.0
    exp = {c: float(q) for c, q in (o.get("perp") or {}).items()}
    exp_spot = float(o.get("spot") or 0.0)
    if any(not math.isfinite(float(q)) for q in list(held.values()) + list(exp.values()) + [spot_held, exp_spot]):
        raise Refused("account or ownership snapshot contains nonfinite positions")
    bad = _mismatch(held, exp, spot_held, exp_spot)
    seen = set(o.get("accounted_fill_ids") or [])
    seen_times: Dict[str, int] = {}
    for k, v in (o.get("accounted_fill_times") or {}).items():
        try:
            seen_times[str(k)] = int(v)
        except (TypeError, ValueError):
            pass
    at_ms = int(o.get("at_ms") or 0)
    if o.get("cloids"):
        ours = {str(c).lower() for c in o["cloids"]}
        fills = venue.user_fills(at_ms)
        if not isinstance(fills, list) or len(fills) >= 2000:
            raise Refused("fill history coverage is incomplete; reconcile before resuming")
        replay = bool(bad) or "accounted_fill_ids" in o
        for f in fills:
            liquidated = (isinstance(f.get("liquidation"), dict) and str(f["liquidation"].get("liquidatedUser") or "").lower()
                          == str(getattr(venue, "address", "")).lower() and f.get("coin") in exp)
            # The venue's liquidation of this runner's own leg counts, and so does one of the copy's protective stops firing (exch_stops):
            # reduce-only, under an id nothing else carries. Unexplained, a fired stop would refuse every start after it.
            if str(f.get("cloid") or "").lower() not in ours and not liquidated and not xs.is_stop_cloid(f.get("cloid")):
                continue
            if f.get("tid") is None or f.get("time") is None:
                raise Refused("owned fill lacks stable identity/time; reconcile before resuming")
            identity = f"{f['coin']}:{f['tid']}"
            t_fill = int(f["time"])
            at_ms = max(at_ms, t_fill)
            seen_times[identity] = t_fill
            if identity in seen:
                continue
            seen.add(identity)
            if not replay:  # Legacy matched baseline: migrate its already-included fills conservatively.
                continue
            if f.get("side") not in ("A", "B") or not math.isfinite(float(f["sz"])) or float(f["sz"]) <= 0:
                raise Refused("invalid owned fill quantity/side")
            sz = float(f["sz"]) * (1 if f.get("side") == "B" else -1)
            if _spot_coin(str(f.get("coin"))):
                fee_in_coin = f.get("side") == "B" and str(f.get("feeToken") or "USDC") != "USDC"
                exp_spot += sz - (float(f.get("fee") or 0.0) if fee_in_coin else 0.0)
            else:
                exp[f["coin"]] = exp.get(f["coin"], 0.0) + sz
        bad = _mismatch(held, exp, spot_held, exp_spot)
    if bad:
        err = Refused("the testnet account holds what this runner did not open: " + "; ".join(bad))
        err.mismatch_coins = _bad_coins(held, exp, spot_held, exp_spot)
        raise err
    left = venue.ex.fetch_open_orders()
    if stops_on() or xs.status(state).get("resting"):               # the copy's own protective stops rest by design; anything else still refuses
        left = xs.foreign(left)
    if resting:                                                    # this runner's own resting closes, left on the book by design
        left = [x for x in left if not is_resting_cloid(str(x.get("clientOrderId") or (x.get("info") or {}).get("cloid") or "").lower())]
    if left:
        raise Refused(f"the testnet account has {len(left)} open order(s), and this runner sends only orders that fill or cancel at once")
    if sw.PRUNE_ACCOUNTED_FILLS and o.get("cloids") and at_ms > 0:
        # OMS M6: drop fill ids strictly older than at_ms; keep >= at_ms because userFillsByTime startTime is inclusive.
        kept = sorted(k for k in seen if seen_times.get(k, -1) >= at_ms)
        return {"perp": dict(held), "spot": spot_held, "at_ms": at_ms,
                "accounted_fill_ids": kept,
                "accounted_fill_times": {k: seen_times[k] for k in kept if k in seen_times}}
    return {"perp": dict(held), "spot": spot_held, "at_ms": at_ms,
            "accounted_fill_ids": sorted(seen)}


def stops_on() -> bool:
    """The owner's switch for the rehearsal of the exchange-side stops: the file the testnet signer reads too (testnet_check.STOPS_SWITCH)."""
    return tc.STOPS_SWITCH.exists()


def exch_stops(venue: StackTestnetVenue, state: Path, now: pd.Timestamp) -> Optional[dict]:
    """The testnet rehearsal of the mainnet pilot's protective stops (exch_stops.sync), after a pass, on what the account really holds:
    its positions at their real, geared size, and the testnet's own mids, which is what its mark follows. With the switch file gone and
    stops still recorded as resting, they are cancelled. With no switch file and none recorded this returns None before anything is read
    or sent. Never raises: the pass has run, and its snapshot must still be saved. What it returns goes in the pass's status; the full
    record is exch_stops.json beside it."""
    on = stops_on()
    if not on and not xs.status(state).get("resting"):
        return None
    try:
        _, pos = venue.real_account()                              # after the pass's orders, and not divided by the gear
        r = xs.sync(venue, pos, venue._testnet_mids(), {"exch_stops": on}, guard=venue.guard, state=state, now=now)
    except Exception as e:                                         # the account read and ccxt raise many types
        return {"on": on, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    out = {"on": on, "ran": r.get("ran"), "resting": len(r.get("resting") or {}), **{k: len(r.get(k) or []) for k in ("placed", "kept", "cancelled")}}
    out.update({k: r[k] for k in ("failed", "gone", "error") if r.get(k)})
    return out


def save_owned(venue: StackTestnetVenue, spot, state: Path, pause: Callable[[float], None] = time.sleep) -> None:
    """What the account holds after this runner's cycle, all of it its own, as checked at the start.
    DST-1 (oms_switches.OWNED_RETRY): when enabled, retry check_owned up to OWNED_RETRY_TRIES times (OWNED_RETRY_WAIT_S apart)
    strictly when every mismatched coin had an owned cloid sent this pass (handles Hyperliquid fill-listing lag without ever
    retrying on foreign coins or open orders)."""
    from . import oms_switches as sw
    p = Path(state) / OWNED
    o = hx._load(p)
    sent_coins = set(getattr(venue, "pass_owned_coins", None) or ())
    tries = (max(0, int(sw.OWNED_RETRY_TRIES)) + 1) if (sw.OWNED_RETRY and sent_coins) else 1
    observed = None
    for attempt in range(tries):
        try:
            observed = check_owned(venue, spot, state, cancel=False)
            break
        except Refused as e:
            coins = getattr(e, "mismatch_coins", None)
            if attempt + 1 >= tries or not coins or not coins.issubset(sent_coins):
                raise
            pause(float(sw.OWNED_RETRY_WAIT_S))
    o.update(observed)  # Persist precisely the reconciled observation; never adopt a later account read.
    o["at"] = pd.Timestamp.now(tz="UTC").isoformat()
    o["dexes"] = venue.dexes()
    hx._save(p, o)


def handover(state: Path, runner_name: str, now: pd.Timestamp) -> Optional[str]:
    """When this runner's testnet folder has no snapshot and exactly one other runner's has, takes that one over (see HANDOVER). Returns the
    runner it came from, or None. Two other snapshots: Refused, as which runner the account's book belongs to is then not known."""
    state = Path(state)
    if (state / OWNED).exists():
        return None
    root = state.parent.parent
    froms = [n for n in RUNNERS if n != runner_name and (root / n / SUB / OWNED).exists()]
    if not froms:
        return None
    if len(froms) > 1:
        raise Refused(f"the testnet snapshots of {', '.join(froms)} both claim the account; keep the one that ran last and rename the others' {OWNED}")
    src = root / froms[0] / SUB
    state.mkdir(parents=True, exist_ok=True)
    copied = []
    for f in HANDOVER_FILES:
        if (src / f).exists():
            shutil.copy2(src / f, state / f)
            copied.append(f)
    if (src / "shadow").is_dir():
        shutil.copytree(src / "shadow", state / "shadow", dirs_exist_ok=True)
        copied.append("shadow/")
    if (src / SHADOW_FILLS).exists():                              # the shadow's fills go with its book (lane H): the desk prices its legs from them
        with open(src / SHADOW_FILLS, "rb") as a, open(state / SHADOW_FILLS, "ab") as b:
            shutil.copyfileobj(a, b)
        copied.append(SHADOW_FILLS)
    shutil.copy2(src / OWNED, state / OWNED)                       # last: until it is here the old folder still owns the account
    (src / OWNED).replace(src / HANDED_OVER)
    copied.append(OWNED)
    t = now.isoformat()
    hx._save(state / HANDOVER, {"t": t, "from": froms[0], "to": runner_name, "files": copied})
    _status(src, {"ran": t, "status": "handed_over", "to": runner_name,
                  "reason": f"the testnet copy now runs {runner_name}; this folder's snapshot is {HANDED_OVER}"})
    return froms[0]


def drop_exchange() -> None:
    """Forget this process's exchange object, so the next pass builds one."""
    ex = _EX.get("ex")
    _EX.clear()
    _fresh_connections(ex)


def _fresh_connections(ex) -> None:
    """Close the connections ccxt's session has pooled. The session opens new ones on its next request."""
    close = getattr(getattr(ex, "session", None), "close", None)
    if callable(close):
        close()


def shared_exchange(addr: str, key: str, factory: Optional[Callable] = None) -> Tuple[object, str]:
    """(this process's exchange object for the account, "built" or "reused"). Built by testnet_check.make_exchange, so it carries the same
    guard as one built for a single pass. Kept only for the same address and key, and for at most EX_MAX_AGE_H."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    ex = _EX.get("ex")
    if ex is not None and _EX.get("address") == addr and _EX.get("key") == digest and abs(time.time() - float(_EX["built"])) < EX_MAX_AGE_H * 3600:
        _fresh_connections(ex)                                     # no pass starts on a socket that sat idle since the last one
        return ex, "reused"
    drop_exchange()
    ex = (factory or tc.make_exchange)(addr, key)
    _EX.update(ex=ex, address=addr, key=digest, built=time.time(), unloaded=None)
    return ex, "built"


def _unloaded(ex, listed: Set[str]) -> Set[str]:
    """Markets the testnet lists that this exchange object has not loaded (builder markets ccxt does not carry, or a new listing)."""
    return {c for c in listed if c not in PAPER_ON_TESTNET and market_symbol(ex, c) not in ex.markets}


def open_venue(runner_name: str, state: Path, now: pd.Timestamp, env: Mapping[str, str] = os.environ, post: Callable = requests.post,
               exchange=None, mids_fn: Optional[Callable] = None, rates_fn: Optional[Callable] = None, reuse_exchange: bool = False,
               cancel_resting: bool = True):
    """(venue, spot). Raises Refused on the URL or the account, which holds the copy; RuntimeError on anything else, which does not.
    reuse_exchange: the loop's passes share one exchange object (shared_exchange) instead of building one each."""
    from . import stack_exec as se
    state = Path(state)
    try:                                                           # REPORT ONLY (reconcile.py, 2026-11-20): the account against owned.json and the
        from . import reconcile                                    # in-flight records, first thing in every pass, refused or not. reconcile.json
        reconcile.testnet_pass(state, env.get("HL_TESTNET_ADDRESS", "").strip(), post, now, runner_name)    # is read by hl_status, by nothing here
    except Exception:                                              # a report: it must never stop or change the pass
        pass
    if (state / REFUSED).exists():
        raise Refused("held since an earlier refusal: " + (state / REFUSED).read_text(encoding="utf-8").strip()[:300])
    addr, key = env.get("HL_TESTNET_ADDRESS", "").strip(), env.get("HL_TESTNET_KEY", "").strip()
    if not addr or not key:
        raise RuntimeError("HL_TESTNET_ADDRESS and HL_TESTNET_KEY are not set in this process")
    how = ""
    if exchange is not None:
        ex = exchange
    elif reuse_exchange:
        ex, how = shared_exchange(addr, key)
    else:
        ex = tc.make_exchange(addr, key)
    try:
        tc.require_testnet(ex)
    except RuntimeError as e:
        raise Refused(str(e)) from e
    handover(state, runner_name, now)                              # only after a runner switch; check_owned below verifies what it took over
    real = HyperliquidTestnetVenue(exchange=ex, post=post)            # checks the URL again, reads the account mode (plain or unified), loads markets
    listed = testnet_markets(post)
    if how:                                                        # a kept object must be what a new one would be: every market the testnet
        unloaded, known, mode = _unloaded(ex, listed), _EX.get("unloaded"), getattr(real, "mode", None)      # lists now, and the account's mode
        why = ""
        if how == "reused" and known is not None and unloaded - known:
            why = ",".join(sorted(unloaded - known))[:80] + " newly listed"
        elif how == "reused" and "mode" in _EX and _EX["mode"] != mode:
            why = f"the account's mode is now {mode}"                # ccxt keeps what it read of the mode in the object's options
        if why:
            drop_exchange()
            ex, _ = shared_exchange(addr, key)
            how = f"rebuilt: {why}"
            try:
                tc.require_testnet(ex)
            except RuntimeError as e:
                raise Refused(str(e)) from e
            real = HyperliquidTestnetVenue(exchange=ex, post=post)
            unloaded = _unloaded(ex, listed)
        _EX.update(unloaded=unloaded, mode=mode)
    del key
    shadow = se.FundedPaperVenue(state / "shadow", mids_fn or se.all_mids, rates_fn or se.hourly_rates, now, equity=0.0, cost_fn=tiered_cost_bp)
    venue = StackTestnetVenue(real, shadow, listed, state, state.parent / FILLS, runner_name, addr, post, gear=gear())
    venue.iso_only = testnet_isolated(post)                        # at every gear: the venue opens these at their top leverage
    venue.exchange_how = how
    spot = RecordedSpot(venue) if hx.SPOT_SYMBOL in ex.markets and hx.HEDGE_COIN not in PAPER_ON_TESTNET else hx.PaperSpot(state / "shadow")
    check_owned(venue, spot, state, cancel=cancel_resting)        # a limits-only pass leaves resting closes on the book
    perp_eq, held = venue.real_account()
    if not isinstance(spot, RecordedSpot) and getattr(real, "mode", None) != UNIFIED:   # unified: the spot dollars are the account, counted above
        usdc = spot_usdc(post, addr)
        limit = max(MIN_ORDER_USD, SPOT_USDC_MAX_SHARE * max(perp_eq, 0.0))
        if usdc > limit:
            raise RuntimeError(f"${usdc:,.2f} USDC sits in the testnet spot wallet, outside the perp account's ${perp_eq:,.2f} the book is sized on. "
                               f"Move it to the perp wallet (or out) and the copy starts at the next pass; it does not start with more than ${limit:,.2f} there")
    venue.pass_now = now                                           # the pass's hour, for funding_moved() where no time is passed
    venue.dropped = venue.drop_no_book(held, now)
    return venue, spot


def spot_usdc(post: Callable, address: str) -> float:
    """USDC in the account's spot wallet, from the testnet's public spotClearinghouseState."""
    j = _info(post, {"type": "spotClearinghouseState", "user": address})
    return sum(float(b.get("total") or 0.0) for b in (j or {}).get("balances") or [] if b.get("coin") == "USDC")


def amend_journal(path: Path, rec: dict, key: str, value) -> bool:
    """Adds one field to the journal line this cycle just wrote, in place: the line's bytes are kept and the field goes before its last
    brace. Only the last line, and only when its cycle and its time are this record's. False when nothing was changed."""
    path = Path(path)
    if not rec.get("cycle") or not rec.get("ran") or not path.exists():
        return False
    with open(path, "r+b") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - (1 << 20)))
        tail = f.read()
        body = tail.rstrip(b"\r\n")
        nl = tail[len(body):] or b"\n"
        cut = body.rfind(b"\n")
        if cut < 0 and size > len(tail):
            return False
        line = body[cut + 1:]
        try:
            last = json.loads(line.decode("utf-8"))
        except ValueError:
            return False
        if (not isinstance(last, dict) or last.get("cycle") != rec["cycle"] or last.get("ran") != rec["ran"] or key in last
                or not line.endswith(b"}")):
            return False
        new = line[:-1] + (b", " if last else b"") + json.dumps(key).encode() + b": " + json.dumps(value, default=str).encode("utf-8") + b"}"
        f.seek(size - len(tail) + cut + 1)
        f.write(new + nl)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())
    return True


class ShadowOnlyVenue(Venue):
    """The testnet copy's book while the account cannot be reached (lane H M4): its paper shadow trades on its own at mainnet prices, and
    the account's legs are held as last seen, valued from the last ok pass's account value plus their mainnet moves since its journal
    marks. Only the shadow's own markets are tradable (legs it holds, the hedge, no-book, funding-moved and isolated-only markets); the
    account's are never sent anywhere, as nothing here can reach the account."""
    name = "paper shadow only"

    def __init__(self, shadow, real_eq: float, real_pos: Mapping[str, float], marks_then: Mapping[str, float], gear: float, own: Set[str],
                 runner_name: str = ""):
        self.shadow, self.real_eq, self.gear, self.runner = shadow, float(real_eq), float(gear), runner_name
        self.real_pos = {c: float(q) for c, q in real_pos.items() if float(q)}
        self.marks_then, self.own = dict(marks_then), set(own)
        self.rates_fn, self.s = shadow.rates_fn, shadow.s

    def mids(self) -> Dict[str, float]:
        return self.shadow.mids()

    def signal_mids(self) -> Dict[str, float]:
        return self.shadow.mids()

    def tradable(self) -> Set[str]:
        return {c for c in self.mids() if c not in self.real_pos and (c in self.own or self.shadow.s["qty"].get(c))}

    def refresh(self) -> None:
        self.shadow.refresh()

    def account(self):
        sh_eq, sh_pos = self.shadow.account()
        m = self.mids()
        moved = sum(q * (m[c] - self.marks_then[c]) for c, q in self.real_pos.items() if m.get(c) and self.marks_then.get(c))
        out = dict(sh_pos)
        for c, q in self.real_pos.items():
            out[c] = out.get(c, 0.0) + q / self.gear
        return self.real_eq + moved + sh_eq, out

    def submit(self, o: Order) -> Fill:
        if o.coin not in self.tradable():                         # the planner skips these already: never sent anywhere
            return Fill(o.coin, False, 0.0, None, f"{VENUE_SKIP}: the account cannot be reached, its legs wait")
        f = self.shadow.submit(o)
        _append(Path(self.shadow.path).parent.parent / SHADOW_FILLS,
                {**_fill_line(self.runner, "shadow", o.coin, o.side, o.qty, o.mid, o.cloid, o.reduce_only, f.ok, f.filled_qty, f.avg_px, None,
                              error=f.error), "venue": "paper shadow", "cost_bp": self.shadow.fill_cost_bp(o.coin), "note": "shadow-only pass"})
        return f


def shadow_only_pass(runner_name: str, kw: dict, run_fn: Callable, state: Path, now: pd.Timestamp, limits_only: bool = False,
                     mids_fn: Optional[Callable] = None, rates_fn: Optional[Callable] = None) -> dict:
    """The testnet copy could not start: its shadow's own pass, at mainnet prices, so its legs still trade, its hedge is resized, its
    funding stop and the whole book's limits are still looked at (the account valued as last seen). Journalled in the copy's journal
    under the venue "paper shadow only". The schedule's records are kept as they were, so the account's part trades once it is back.
    Needs the account's value from an ok pass (testnet_status real_equity); without it nothing runs, as the limits would read wrong."""
    from . import stack_exec as se
    state = Path(state)
    st = hx._load(state / STATUS)
    acct = st.get("account") or {}
    if not acct.get("equity") or not acct.get("at"):
        return {"status": "skipped", "reason": "no account value on record from an ok pass, so the whole book's limits cannot be read"}
    try:
        age_h = (now - pd.Timestamp(acct["at"])) / pd.Timedelta(hours=1)
    except (ValueError, TypeError):
        age_h = float("inf")
    if age_h > SHADOW_ONLY_MAX_H:
        return {"status": "expired", "reason": f"the account was last seen {age_h:.0f} h ago (the limit is {SHADOW_ONLY_MAX_H:.0f} h): the shadow's "
                                                "own pass has stopped, its legs are neither traded nor watched until the testnet copy runs again"}
    if (state / "HALT").exists():
        return {"status": "skipped", "reason": "HALT"}
    if (state / SHADOW_TRIP).exists():
        return {"status": "tripped", "reason": f"a limit tripped in a shadow-only pass ({hx._load(state / SHADOW_TRIP).get('tripped')}): the "
                                                 "shadow stays flat until an ok pass judges the account's own limits"}
    shadow = se.FundedPaperVenue(state / "shadow", mids_fn or se.all_mids, rates_fn or se.hourly_rates, now, equity=0.0, cost_fn=tiered_cost_bp)
    own = set(PAPER_ON_TESTNET)
    for c, t in hx._load(state / NO_BOOK).items():
        try:
            if now - pd.Timestamp(t) < pd.Timedelta(hours=NO_BOOK_HOURS):
                own.add(c)
        except (ValueError, TypeError):
            continue
    own |= set((hx._load(state / TN_FUNDING).get("moved") or {}))
    modes = se.margin_modes()
    listed = st.get("testnet_markets")
    own |= {c for c in shadow.mids() if (modes.get(c) and se.isolated(c, modes)) or (listed is not None and c not in listed)}
    venue = ShadowOnlyVenue(shadow, acct["equity"], acct.get("pos") or {}, acct.get("marks") or {}, float(acct.get("gear") or gear()), own, runner_name)
    last = hx._load(state / "last_run.json")
    risk_p = state / "risk.json"
    risk_before = risk_p.read_bytes() if risk_p.exists() else None
    try:
        seed = json.loads(risk_before) if risk_before else {}
    except ValueError:
        seed = {}
    try:
        sday = hx._load(state / SHADOW_DAY)
    except Exception:                                              # a record only: a torn file means the day starts from this pass
        sday = {}
    if sday.get("day") and str(sday["day"]) > str(seed.get("day") or ""):   # a day the account never saw: the shadow-only passes' own start
        seed = {**seed, "day": sday["day"], "day_start": sday["day_start"]}
    _write_bytes(risk_p, json.dumps(seed).encode())
    try:
        rec = run_fn(**{**kw, "state": state}, now=now, limits_only=limits_only, built=(venue, hx.PaperSpot(state / "shadow")))
    finally:                                                       # the limits were judged on a copy: the estimate never sets the account's peak or day
        try:
            risk_after = hx._load(risk_p)
        except Exception:
            risk_after = {}
        if risk_after.get("day") and risk_after.get("day_start") is not None:
            hx._save(state / SHADOW_DAY, {"day": risk_after["day"], "day_start": risk_after["day_start"], "at": now.isoformat()})
        if risk_before is None:
            risk_p.unlink(missing_ok=True)
        else:
            _write_bytes(risk_p, risk_before)
    before = json.loads(risk_before) if risk_before else {}
    out = {k: rec.get(k) for k in ("status", "trigger", "failed", "equity", "reason") if rec.get(k) is not None} | {"orders": len(rec.get("orders") or [])}
    if risk_after.get("tripped") and not before.get("tripped"):   # the shadow only: the account's limits are judged when it is back
        hx._save(state / SHADOW_TRIP, {"tripped": risk_after["tripped"], "at": now.isoformat()})
        out.update(status="tripped", reason=f"a limit tripped in a shadow-only pass: {risk_after['tripped']}; the shadow's legs were flattened")
    after = hx._load(state / "last_run.json")
    if after:                                                      # the account's part has not traded: its schedule and records stand
        kept = {**after, "last_traded": last.get("last_traded"), "extra_applied": last.get("extra_applied", {}),
                "exits_due": last.get("exits_due", {}), "shadow_only": now.isoformat()}
        if "as_of_traded" in after:                                # audit S02 (switch on): the account has not traded this as_of
            kept["as_of_traded"] = last.get("as_of_traded")
        hx._save(state / "last_run.json", kept)
    return out


def _write_bytes(path: Path, data: bytes) -> None:
    """A whole file or the old one, never half of one: risk.json holds the trip, the peak and the day start."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        hx.replace_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _status(state: Path, d: dict) -> dict:
    """last_ok: when a pass last ended ok, carried over by every pass that did not. Each fallback pass rewrites `ran`, so without it a
    copy that was alive but sent nothing for 12 hours (no network, 2026-11-17/18) looked as fresh as one that traded; hl_status reads it."""
    path = Path(state) / STATUS
    if d.get("status") == "ok":
        d = {**d, "last_ok": d.get("ran")}
    carry = [k for k in STATUS_CARRY if k not in d]
    if carry:                                                      # the account as last seen and the testnet's markets too: a shadow-only pass reads them
        try:
            before = hx._load(path)
        except Exception:                                          # a record only: an unreadable old file must not stop this one being written
            before = {}
        d = {**d, **{k: before[k] for k in carry if before.get(k) is not None}}
    hx._save(path, d)
    return d


STATUS_CARRY = ("last_ok", "account", "testnet_markets")


def run_testnet(runner_name: str, kw: dict, run_fn: Callable, limits_only: bool = False, now: Optional[pd.Timestamp] = None,
                env: Mapping[str, str] = os.environ, post: Callable = requests.post, exchange=None,
                mids_fn: Optional[Callable] = None, rates_fn: Optional[Callable] = None, reuse_exchange: bool = False) -> dict:
    """The runner's testnet copy for this hour. On any refusal or failure to start it sends nothing, says so loudly, and the paper book stands.
    reuse_exchange: only the loop sets it (B4). A pass that does not start drops the kept object, so the next pass builds a new one."""
    state = Path(kw.get("state") or "state/hl_core_exec/stack") / SUB
    state.mkdir(parents=True, exist_ok=True)
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if kw.get("concentrate_equity") is not None:                  # stack_max_1k: concentrated at the testnet book's own equity each cycle
        from . import stack_exec as se
        kw = {**kw, "concentrate_equity": se.ACCOUNT}
    t0 = time.monotonic()
    try:
        venue, spot = open_venue(runner_name, state, now, env, post, exchange, mids_fn, rates_fn, reuse_exchange, cancel_resting=not limits_only)
    except Refused as e:
        if reuse_exchange:
            drop_exchange()
        if not (state / REFUSED).exists():
            (state / REFUSED).write_text(f"{now.isoformat()} {e}\n", encoding="utf-8")
        return _status(state, {"ran": now.isoformat(), "status": "refused", "reason": f"TESTNET REFUSED, paper only: {e}. Delete {state / REFUSED} once understood"})
    except Exception as e:                                         # ccxt, requests and a missing key raise many types
        if reuse_exchange:
            drop_exchange()
        d = {"ran": now.isoformat(), "status": "fallback_paper", "reason": f"TESTNET NOT STARTED, paper only: {type(e).__name__}: {str(e)[:300]}"}
        try:                                                       # the shadow's own legs still trade and are still watched (lane H M4)
            d["shadow_pass"] = shadow_only_pass(runner_name, kw, run_fn, state, now, limits_only, mids_fn, rates_fn)
        except Exception as e2:                                    # the paper result and this status stand
            d["shadow_pass"] = {"status": "error", "reason": f"{type(e2).__name__}: {str(e2)[:200]}"}
        return _status(state, d)
    back: List[str] = []
    resettled = None
    try:
        resettled = venue.resume_returns()                         # a pass that died part way through bringing legs back
    except Exception:                                              # its record stays, and the next pass tries again
        resettled = None
    funding_moves: List[str] = []
    if funding_on() and not limits_only:                           # NEEDS OWNER GO: legs paying the testnet's own funding go to the shadow
        try:
            funding_moves = venue.testnet_funding(now)
        except Exception as e:                                     # no testnet rates this hour: nothing is moved, and the next pass reads again
            funding_moves = []
            venue.__dict__["tn_rates_error"] = f"{type(e).__name__}: {str(e)[:120]}"
        if funding_moves and not (state / "HALT").exists():
            kw = {**kw, "force": True}                             # closed on the account now; HANDOFF opens it on the shadow next pass
    if not limits_only and not (state / "FLATTEN").exists() and not (state / "HALT").exists():
        try:
            back = venue.readmit(now)
        except Exception:                                          # a record-keeping step: the cycle runs as it would have
            back = []
        if back:
            kw = {**kw, "force": True}                             # trade this pass, so the legs are opened on the account in the hour they left the shadow
    handed: List[str] = []
    if not limits_only and not (state / "HALT").exists():
        try:
            held_now = getattr(venue, "_held", None) or {}
            ho = hx._load(state / HANDOFF)
            handed = sorted(c for c in (ho.get("coins") or [])
                            if (not held_now.get(c) or venue.dust(c, held_now[c])) and not venue.shadow.s["qty"].get(c))
            handed += sorted(c for c in (ho.get("split") or []) if c not in handed)     # a returning leg split between the books: traded once
        except (OSError, ValueError, TypeError, AttributeError):
            handed = []
        if handed:
            kw = {**kw, "force": True}                             # the account closed it last pass for the shadow: open it there now
    tries = hx._load(state / PARTIAL) if not limits_only else {}
    if not limits_only and not (state / "FLATTEN").exists() and not (state / "HALT").exists() and any(int(n) < PARTIAL_TRIES for n in tries.values()):
        kw = {**kw, "force": True}                                 # the last pass left a leg part-filled: take the next slice this hour
    t1 = time.monotonic()
    rec: Optional[dict] = None                                     # a FORCE is used once hl_core_exec.cycle reaches its orders (on_execute)
    kept_back: List[str] = []
    split: List[str] = list((resettled or ([], [], []))[2])
    try:
        rec = run_fn(**{**kw, "state": state}, now=now, limits_only=limits_only, built=(venue, spot))
    finally:
        if back:                                                   # after the cycle, whatever it did: the shadow lets go only what the account took
            try:
                back, kept_back, sp = venue.settle_returns(flattened=bool(rec and str(rec.get("status")).startswith("flatten")))
                split += sp
            except Exception:                                      # both books stand as they are; RETURNING is settled by the next pass
                back, kept_back = [], list(back)
    st = {"ran": now.isoformat(), "status": "ok", "cycle": rec.get("status"), "spot": "testnet" if isinstance(spot, RecordedSpot) else "paper shadow", "gear": venue.gear,
          "timing": {"open_s": round(t1 - t0, 1), "run_s": round(time.monotonic() - t1, 1), "orders": len(rec.get("orders") or [])}}     # where a pass's time goes
    first, last, seen = getattr(venue, "first_order_at", None), getattr(venue, "last_order_at", None), int(getattr(venue, "orders_seen", 0) or 0)
    # first_order_s: from the start of the pass to its first order reaching the venue (about 55 s on 2026-11-17, whatever the order count).
    # per_order_s: from there to the last order's answer, over the orders the venue was given (2.1 s between orders on 2026-11-17).
    st["timing"].update(first_order_s=None if first is None else round(first - t0, 1),
                        per_order_s=round((last - first) / seen, 2) if first is not None and last is not None and seen else None)
    if getattr(venue, "exchange_how", ""):
        st["timing"]["exchange"] = venue.exchange_how
        if any(x in str(f.get("error") or "").lower() for f in rec.get("fills") or [] if isinstance(f, dict) for x in STALE_MARKET_ERRORS):
            drop_exchange()                                        # a market changed under the kept object: the next pass loads them all again
            st["timing"]["exchange"] += ", dropped: an order was refused on its tick or size step"
    log = list(getattr(venue, "batch_log", None) or [])
    if log:                                                        # B5: what the pass's batches did, and whether any order fell back or is unknown
        st["batch"] = {"actions": len(log), "orders": sum(b["orders"] for b in log), "s": round(sum(b["s"] for b in log), 2),
                       "one_by_one": sum(b["one_by_one"] for b in log), "unconfirmed": sum(b["unconfirmed"] for b in log),
                       **({"notes": sorted({n for b in log for n in b.get("notes", [])})[:3]} if any(b.get("notes") for b in log) else {})}
    if venue.__dict__.get("inflight_error"):                      # an in-flight record could not be written (inflight.py); the orders went
        st["inflight_error"] = venue.__dict__["inflight_error"]
    if venue.__dict__.get("journal_error"):                       # W62 H-6: a record a close went without (owned.json, fills, resting)
        st["journal_error"] = venue.__dict__["journal_error"]
    if back:
        st["returned"] = back
    if kept_back:
        st["readmit_kept"] = kept_back                             # the account did not take the whole leg: left on the shadow, tried again later
    if resettled:
        st["resettled"] = {"returned": resettled[0], "kept": resettled[1]}
    if handed:
        st["handed_to_shadow"] = handed
    if funding_on() and not limits_only:
        st["testnet_funding"] = {"moved_now": funding_moves, "held_out": sorted(venue.funding_moved(now)),
                                 **({"error": venue.__dict__["tn_rates_error"]} if venue.__dict__.get("tn_rates_error") else {})}
    if not limits_only:                                            # markets part-filled again count one more hour; the rest are done
        left = {c: int(tries.get(c, 0)) + 1 for c in sorted(venue.partial)}
        hx._save(state / PARTIAL, left)
        if left:
            st["part_filled"] = left
    if sweep_on() and not limits_only and not (state / "FLATTEN").exists() and not (state / "HALT").exists():
        try:
            swept = venue.sweep_split()
        except Exception as e:                                     # a record only: both books stand as they are
            swept = {"error": {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}}
        if swept:
            st["swept"] = swept
            split += [c for c, r in swept.items() if c != "error" and r.get("ok")]     # opened on the shadow at the next pass
    if resting_on() and not limits_only and not (state / "FLATTEN").exists() and not (state / "HALT").exists():
        try:
            rested = venue.rest_closes()
        except Exception as e:                                     # a record only
            rested = {"error": {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}}
        if rested:
            st["resting_closes"] = rested
    t2 = time.monotonic()
    stops = exch_stops(venue, state, now)                          # None, and nothing read or sent, without the owner's EXCH_STOPS file
    if stops is not None:
        st["exch_stops"] = stops
        st["timing"]["stops_s"] = round(time.monotonic() - t2, 1)
    try:
        save_owned(venue, spot, state)
        _, pos = venue.account()
        try:                                                       # the account as seen now, its legs' mainnet prices with it, for a shadow-only pass
            venue.shadow.refresh()
            main = venue.shadow.mids()
            held = dict(venue._held or {})
            st["account"] = {"equity": venue.__dict__.get("real_eq"), "at": now.isoformat(), "gear": venue.gear, "pos": held,
                             "marks": {c: float(main[c]) for c in held if main.get(c)}}
            st["testnet_markets"] = sorted(venue.markets)
        except Exception:                                          # a record only
            pass
        (state / SHADOW_TRIP).unlink(missing_ok=True)              # the account is back and judged: a shadow-only trip has done its work
        st.update(real_legs=sorted(c for c in pos if venue.real_coin(c)), shadow_legs=sorted(c for c in pos if not venue.real_coin(c)))
        try:                                                       # HANDOFF: legs closed this pass for the shadow, now off the account
            gone = [c for c in (venue.__dict__.get("handing") or []) if not (venue._held or {}).get(c) or venue.dust(c, venue._held[c])]
            fresh = [c for c in sorted(venue.__dict__.get("no_book_open") or ()) if c not in gone and not venue.shadow.s["qty"].get(c)
                     and (not (venue._held or {}).get(c) or venue.dust(c, venue._held[c]))]     # an opening that found no book: the shadow opens it
            if not limits_only:
                hx._save(state / HANDOFF, {"ran": now.isoformat(), "coins": gone + fresh, **({"split": sorted(set(split))} if split else {})})
            elif gone or fresh or split:                           # a limits pass adds to what the last trading pass left for the next one
                ho = hx._load(state / HANDOFF)
                hx._save(state / HANDOFF, {**ho, "ran": now.isoformat(), "coins": sorted(set(ho.get("coins") or []) | set(gone) | set(fresh)),
                                           **({"split": sorted(set(ho.get("split") or []) | set(split))} if split or ho.get("split") else {})})
        except Exception:                                          # timing only: the next trading pass still moves the leg
            pass
        try:                                                       # a record only (STUCK): what is held was just read, by venue.account()
            stuck = update_stuck(state, venue, now, cycle_ran="orders" in rec)
            if stuck:
                st["stuck_exits"] = {c: r["n"] for c, r in stuck.items()}
        except Exception as e:                                     # the cycle and its snapshot stand
            st["stuck_exits"] = f"not recorded: {type(e).__name__}: {str(e)[:120]}"
        try:                                                       # testnet and mainnet prices of what is held, for the gap measurement
            if amend_journal(state / "journal.jsonl", rec, "marks", venue.journal_marks(pos)):
                st["marks"] = "journal"
        except Exception as e:                                     # a record only: the cycle and its snapshot stand
            st["marks"] = f"not written: {type(e).__name__}: {str(e)[:120]}"
    except Exception as e:                                         # the next start reconciles from the fills under its own ids
        st.update(status="unsnapshotted", reason=f"could not save what the account holds: {type(e).__name__}: {str(e)[:200]}")
    _status(state, st)
    return {**rec, "testnet": st}


def _force_stamp() -> Optional[int]:
    """The FORCE flag's modification time, or None when there is none."""
    try:
        return FORCE_FILE.stat().st_mtime_ns
    except OSError:
        return None


def one_pass(env: Mapping[str, str] = os.environ, post: Callable = requests.post, reuse_exchange: bool = False) -> dict:
    """The testnet copy of the runner APEX_STACK_TESTNET names, for this hour: its schedule, its fade and its limits, as in hourly().
    post: how the venue's public reads are sent. The loop passes http_keepalive.post (one kept-alive connection: 126 ms a read from this
    PC against 222 ms on a new connection each time, measured 2026-11-17). Orders go through ccxt either way.
    reuse_exchange: the loop's passes share one exchange object (shared_exchange), built once instead of each hour."""
    from . import stack_exec as se
    name = runner(env)
    if name is None:
        return {"status": "off", "reason": f"{ENV} names no runner; one of {', '.join(RUNNERS)}"}
    with se.state_lock():                                          # shared with the paper tick and the fast watch
        kw = {"state": se.STATE, **se.runner_args(name)}
        forced = _force_stamp()                                    # the owner's one-off: trade this pass to the targets, then the flag is gone
        if forced is not None:
            kw["force"] = True
        CYCLE["entered"] = False
        result: Optional[dict] = None
        try:
            result = run_testnet(name, kw, se.run, env=env, post=post, reuse_exchange=reuse_exchange)
            return result
        finally:
            # Used up by a pass whose cycle reached its orders and traded to the end (FORCE_DONE, no failed order, the copy ok). A pass that
            # fell back to paper or never reached its orders keeps it (2026-11-17/18), and so does one that lost its connection or died part
            # way, for at most FORCE_TRIES such passes: never every following hour (review, 2026-11-18), and never lost to a one-off fault
            # (lane G, 2026-11-18: the flipped targets then waited up to 20 hours). Not removed if it was written again during the pass:
            # that request has not been traded yet.
            settle_force(forced, result)


def settle_force(forced: Optional[int], result: Optional[dict]) -> None:
    """After a pass: FORCE (read with stamp forced) used up, kept, or given up after FORCE_TRIES (one_pass's rule)."""
    if forced is not None and CYCLE["entered"] and _force_stamp() == forced:
        done = (result is not None and result.get("status") in FORCE_DONE and not result.get("failed")
                and (result.get("testnet") or {}).get("status") == "ok")
        tries_p = FORCE_FILE.with_name(FORCE_FILE.name + ".tries")
        try:
            rec = hx._load(tries_p) if tries_p.exists() else {}
        except Exception:                                          # a torn record must not keep FORCE forever nor hide the pass's result
            rec = {}
        n = (int(rec.get("n", 0)) if rec.get("stamp") == forced else 0) + 1
        if done or n >= FORCE_TRIES:
            with contextlib.suppress(OSError):
                FORCE_FILE.unlink(missing_ok=True)
            with contextlib.suppress(OSError, ValueError):
                if done:
                    tries_p.unlink(missing_ok=True)
                else:                                              # given up: said in the record the app and the owner read
                    hx._save(tries_p, {"stamp": forced, "n": n, "dropped": pd.Timestamp.now(tz="UTC").isoformat(),
                                       "why": f"{n} forced passes did not trade to the end"})
        else:
            with contextlib.suppress(OSError, ValueError):
                hx._save(tries_p, {"stamp": forced, "n": n})


CYCLE = {"entered": False}  # set by run_testnet as the cycle starts; read by one_pass for FORCE
FORCE_DONE = ("traded", "resized", "flattened")
FORCE_TRIES = 3              # forced passes that reach their orders but do not trade to the end before FORCE is given up
LOOP_MINUTE = 20             # after fund_tick's paper pass has begun, so the hour's targets are fresh


NET_RETRY_S = 300            # a pass that could not reach the venue is tried again this soon, not at the next hour (2026-11-19: 60 % of passes
NET_RETRIES = 8              # since 11-17 fell back to paper on a dropped connection, so the account went unmanaged for whole hours)
NET_WORDS = ("ConnectionError", "RequestTimeout", "NameResolution", "getaddrinfo", "Timeout", "NetworkError", "ExchangeNotAvailable")


def network_fallback(r: dict) -> bool:
    """A pass that fell back to paper because the venue could not be reached (not a refusal, not a limit)."""
    return r.get("status") == "fallback_paper" and any(w in str(r.get("reason") or "") for w in NET_WORDS)


def main(argv=None) -> int:
    """For a window the owner keeps open: the key lives only in that process, and the scheduled task never sees it."""
    import argparse
    a = argparse.ArgumentParser(description="The testnet copy of one stack runner (APEX_STACK_TESTNET). Testnet only; there is no mainnet option.")
    a.add_argument("--loop", action="store_true", help=f"one pass now, then one each hour at HH:{LOOP_MINUTE:02d}")
    loop = a.parse_args(argv).loop
    from .. import http_keepalive, runtime_release, singleton
    from ..desk import execution, risk
    from . import order_gate, stack_exec
    import sys
    if loop:
        lock = singleton.hold_or_exit("stack_testnet")              # one copy, whichever session started it  # noqa: F841
    runtime_release.record("testnet",[sys.modules[__name__], hx, stack_exec, execution, risk, order_gate, tc])
    retries = 0
    last_kind: Optional[str] = None
    r: dict = {}
    while True:
        if loop:                                                   # audit Y06, owner's switch only: the day's rebuild still running, wait for it
            from ..fund import close_timing                        # (to HH:50 at most) rather than trade yesterday's file; still one pass
            close_timing.wait_for_targets()
        try:
            r = one_pass(post=http_keepalive.post, reuse_exchange=loop)
            print(pd.Timestamp.now(tz="UTC").isoformat(), json.dumps({k: r.get(k) for k in ("status", "trigger", "failed", "equity", "reason", "testnet")}, default=str), flush=True)
        except Exception as e:                                     # one bad hour must not end the loop; hl_status reports a stale copy
            print(pd.Timestamp.now(tz="UTC").isoformat(), f"pass failed: {type(e).__name__}: {str(e)[:300]}", flush=True)
            drop_exchange()                                        # whatever broke the pass, the next one starts from a new exchange object
            if not loop:
                return 1
            # 2026-11-20 03:30: fund_tick held the shared lock 40 min while the PC had no internet; this pass gave up and waited a whole hour.
            r = {"status": "locked", "reason": f"{type(e).__name__}: {str(e)[:200]}"} if type(e).__name__ == "Locked" else {}
        if not loop:
            return 0 if r.get("status") not in ("off", "refused", "fallback_paper") else 1
        from ..alert_config import beat
        print("beat", beat("testnet"), flush=True)                # the quiet_alert loop's sign of this loop, and the outside heartbeat (lane E1)
        now = pd.Timestamp.now(tz="UTC")
        at = now.floor("h") + pd.Timedelta(minutes=LOOP_MINUTE)
        nxt = at if at > now else at + pd.Timedelta(hours=1)
        kind = "locked" if r.get("status") == "locked" else ("net" if network_fallback(r) else None)
        retries = retries + 1 if kind and kind == last_kind else (1 if kind else 0)   # counted per kind (2026-11-20 review): a lock streak
        last_kind = kind                                                              # must not make one network failure look like an hour
        if retries:
            http_keepalive.reset()                                 # a socket or session left broken by the drop is not used again
        if retries > NET_RETRIES and r.get("status") != "locked":   # an hour and more of it: this process may be what is broken (2026-11-19:
            print(pd.Timestamp.now(tz="UTC").isoformat(), "venue unreachable for an hour: exiting so the keepalive starts a fresh process", flush=True)
            return 3                                               # 12 h of ConnectionError here while the app read the venue; a restart traded at once)
        if 0 < retries <= NET_RETRIES and (nxt - now).total_seconds() > NET_RETRY_S + 60:
            why = "the runner lock is held" if r.get("status") == "locked" else "venue unreachable"
            print(pd.Timestamp.now(tz="UTC").isoformat(), f"{why}: trying again in {NET_RETRY_S // 60} min ({retries}/{NET_RETRIES})", flush=True)
            time.sleep(NET_RETRY_S)
            continue
        time.sleep(max((nxt - now).total_seconds(), 1.0))


if __name__ == "__main__":
    raise SystemExit(main())
