"""Protective stops that rest on the exchange: a disaster backstop for the mainnet pilot. Off unless the owner switches it on.

Why it exists
  The pilot's stops (10 % from peak, 3 % in a day) run in the loop on the owner's PC. While that PC is off, asleep or offline nothing
  closes a position (docs/HL_EDGE.md, amendment 2026-11-17 to section 85: "the stops run on this PC, so while it is off nothing closes
  positions; exchange-side protective stop orders would"). An order resting on Hyperliquid works with the machine off.

What it is
  For every open position one reduce-only stop-market order (Hyperliquid's trigger order, tpsl "sl"), for the whole position, at
  exch_stop_pct (default 20 %) against the position from the mid at the time of the pass. Hyperliquid triggers it on its mark price and
  then sells or buys at the market within 10 % (its docs, "Take profit and stop loss orders", read 2026-11-17). Reduce-only: it can only
  shrink a position, never open or add to one, and with no position left it does nothing.
  - One per market. A stop is replaced only when the position's size changed or the mid has moved more than a quarter of the distance
    (5 % at the default) since the stop was set, so an hour's small moves send nothing. The new one is placed and seen resting before
    the old one is cancelled: a fault part way leaves the old stop, or two, never none.
  - A closed position's stop is cancelled in the same pass. A FLATTEN and a disarm by the loop cancel every stop first.
  - What rests is read from the exchange's open orders each pass. The state file is a record for the app and holds one thing the
    exchange cannot tell: when an order was last rejected, so a stop the exchange refuses is tried again hourly, not every five minutes.
  - Hyperliquid takes no new trigger order on an account with more than 1,000 open orders (its docs); the pilot holds about 70 positions.
  - A stop's client order id starts with STOP_PREFIX_V2 and a tag of this machine's name (host_id, as mainnet.host_id names it) and ends
    with a hash of the market, side, size and trigger, so the same stop always has the same id, ours are told from anything else by the id
    alone, and each is cancelled by that id. Until 2026-11-18 the id carried no machine (STOP_PREFIX, now LEGACY): two machines on one
    account each took the other's stops for their own and cancelled them. A sync and cancel_all now act only on this machine's stops and
    on legacy ones (so stops placed before the change are still cleaned up); another machine's stops count as other open orders. The
    mainnet signer (mainnet.make_exchange) lets a trigger order through only when it is reduce-only, "sl", market, ungrouped and carries
    such an id.

Why so wide
  The book is long and short at about 1.86x gross (the 2026-11-17 dry run: 70 legs). Its legs hedge each other, so a 10 % day in one
  market is ordinary and largely offset elsewhere. A tight stop on each leg would close single legs on such a day and leave the rest
  of the book unhedged: more risk, not less, and it would change what the stack holds. At 20 % a stop acts only in a move no hedge is
  expected to cover. While the loop runs, the account-level 10 % and 3 % stops are unchanged and act first, and the stop follows the mid
  both ways, so it is never nearer than about 15 %. With the PC off it stays where it was last set. The trade-off is plain: this bounds
  the loss on one leg in a disaster and does not stand in for the account's own stops.

Not armed anywhere by this file: sync() sends through the venue's own exchange object and its own checks.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import socket
from dataclasses import asdict, dataclass
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, localcontext
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

from ..fsutil import replace_retry

STOP_PCT = 0.20                                  # FOUNDRY spec apex-prelaunch L2, 2026-11-17: 20 % from the mid, wide on purpose (docstring)
PCT_MIN, PCT_MAX = 0.10, 0.50                    # a hand-edited config outside this is refused: nearer than 10 % breaks the hedge on a normal move
REANCHOR_SHARE = 0.25                            # the mid may move this share of the distance before the stop is set again
# The limit price sent with the stop: 10 % past the trigger, the tolerance Hyperliquid's docs state for a market TP/SL. Its API page does
# not say whether the price field is read for a market trigger, so the two are kept the same.
TRIGGER_SLIPPAGE = "0.1"
# Sized by weight (owner decision pending, 2026-11-20): with "exch_stop_by_weight": true each leg's stop is set so that, triggered, the leg
# loses at most LEG_LOSS of the account: distance = LEG_LOSS / the leg's weight, never wider than exch_stop_pct and never nearer than
# PCT_MIN (nearer breaks the hedge on a normal move). A leg too big for LEG_LOSS at PCT_MIN is named in "over_leg_loss". Off by default:
# tighter stops close single legs on volatile days, which changes what the stack holds, so it is the owner's switch.
# The owner, 2026-11-20: 3 % was the whole account's day limit for every strategy together, far too much for one position. 0.5 % is a sixth
# of it; settable from 0.1 % to 1 %, never more.
LEG_LOSS = 0.005
LEG_LOSS_MIN, LEG_LOSS_MAX = 0.001, 0.01
REJECT_RETRY_H = 1.0                             # a stop the exchange rejected is not sent again for an hour, unless the position changed
def switched_on(cfg) -> bool:
    """The switch is on only as the JSON value true. It is set by hand in a config file, and a hand-typed "false" (a string) or 1
    read as true would rest orders on the exchange and open the signer to them: found in review, 2026-11-18."""
    return isinstance(cfg, dict) and cfg.get("exch_stops") is True


STOP_PREFIX = "0x" + hashlib.sha256(b"apex.live.exch_stops").hexdigest()[:16]     # LEGACY (to 2026-11-18): 64 bits, no machine in it
LEGACY_PREFIX = STOP_PREFIX
# Since 2026-11-18: 32 bits that say "this system's stop", then 32 bits of the machine's name, then the 64-bit hash of the stop.
STOP_PREFIX_V2 = "0x" + hashlib.sha256(b"apex.live.exch_stops.v2").hexdigest()[:8]
assert not LEGACY_PREFIX.startswith(STOP_PREFIX_V2)


def host_id(env: Mapping[str, str] = os.environ) -> str:
    """This machine's name: APEX_HOST_ID where it is set, otherwise the hostname (mainnet.host_id is this)."""
    return str(env.get("APEX_HOST_ID") or "").strip() or socket.gethostname()


def host_tag(host: Optional[str] = None) -> str:
    """8 hex characters naming a machine inside an order id."""
    return hashlib.sha256(str(host if host is not None else host_id()).encode()).hexdigest()[:8]


def stop_prefix(host: Optional[str] = None) -> str:
    """The start of every stop id this machine places."""
    return STOP_PREFIX_V2 + host_tag(host)
STATUS = "exch_stops.json"
DEXES = ("", "xyz")                              # Hyperliquid's own perps and the builder dex the stack trades: each has its own open-order list
SELL, BUY = -1, 1


@dataclass(frozen=True)
class Stop:
    coin: str
    side: int                # the stop order's side: -1 sells a long, +1 buys back a short
    qty: float
    trigger: float
    cloid: str = ""


def stop_cloid(coin: str, side: int, qty: float, trigger: float, host: Optional[str] = None) -> str:
    return stop_prefix(host) + hashlib.sha256(f"{coin}|{int(side)}|{float(qty):.12g}|{float(trigger):.12g}".encode()).hexdigest()[:16]


def _hex34(c) -> bool:
    return isinstance(c, str) and len(c) == 34 and c[:2].lower() == "0x" and all(ch in "0123456789abcdef" for ch in c.lower()[2:])


def is_legacy_stop(c) -> bool:
    """A stop placed before ids carried the machine (to 2026-11-18). Still recognised, so it can be cleaned up."""
    return _hex34(c) and c.lower().startswith(LEGACY_PREFIX)


def is_stop_cloid(c) -> bool:
    """One of this system's stops, placed by any machine, or a legacy one."""
    return _hex34(c) and (c.lower().startswith(LEGACY_PREFIX) or c.lower().startswith(STOP_PREFIX_V2))


def is_own_stop(c, host: Optional[str] = None) -> bool:
    """One of THIS machine's stops, or a legacy one: what sync and cancel_all may act on."""
    return is_legacy_stop(c) or (_hex34(c) and c.lower().startswith(stop_prefix(host)))


def plain_order(o) -> bool:
    """An entry of an order action that is the ordinary limit or market order: no trigger of any kind."""
    return isinstance(o, dict) and isinstance(o.get("t"), dict) and set(o["t"]) == {"limit"}


def is_stop_order(o) -> bool:
    """An entry of an order action, as ccxt 4.5.45 builds it, that is one of these stops and nothing else: reduce-only, a stop loss
    (never a take-profit), a market trigger, under a stop id. The mainnet signer asks this of every trigger order."""
    if not isinstance(o, dict) or o.get("r") is not True or not is_stop_cloid(o.get("c")):
        return False
    t = o.get("t")
    if not isinstance(t, dict) or set(t) != {"trigger"} or not isinstance(t["trigger"], dict):
        return False
    return t["trigger"].get("tpsl") == "sl" and t["trigger"].get("isMarket") is True


def pct_of(cfg: Mapping) -> float:
    raw = cfg.get("exch_stop_pct", STOP_PCT)
    try:
        p = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"exch_stop_pct {raw!r} is not a number") from None
    if isinstance(raw, bool) or not (math.isfinite(p) and PCT_MIN <= p <= PCT_MAX):
        raise ValueError(f"exch_stop_pct {raw!r} is outside {PCT_MIN:.0%} to {PCT_MAX:.0%}")
    return p


def by_weight_on(cfg) -> bool:
    """Only the JSON value true, as switched_on."""
    return isinstance(cfg, dict) and cfg.get("exch_stop_by_weight") is True


def leg_loss_of(cfg: Mapping) -> float:
    raw = cfg.get("exch_stop_leg_loss", LEG_LOSS)
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"exch_stop_leg_loss {raw!r} is not a number") from None
    if isinstance(raw, bool) or not (math.isfinite(v) and LEG_LOSS_MIN <= v <= LEG_LOSS_MAX):
        raise ValueError(f"exch_stop_leg_loss {raw!r} is outside {LEG_LOSS_MIN:.1%} to {LEG_LOSS_MAX:.0%}")
    return v


# Stops by volatility (Wave 26-E, opt-in; the owner's switch after holdout verification): with "exch_stop_mode": "atr4x" each leg's distance
# is ATR_MULT x its causal ATR(20) as a share of the close (sync's atr_pcts, given by the caller), inside [PCT_MIN, PCT_MAX]: the study's
# WIDER_ATR_STOP_4X_REGIME_THROTTLE (apex/stop_throttle_study.py, docs/pending/stop_throttle_regime_study.md). A missing, NaN, Inf or
# non-positive ATR never leaves a leg without a stop: it gets the floor, PCT_MIN, the nearest distance allowed. Any other value of the key
# is the flat distance, as before. With stops by weight on as well, each leg takes the nearer of the two (the flat distance when no
# equity was read). In this mode a resting stop farther from the price than today's distance is always replaced (sync).
ATR_MULT = Decimal("4")
STOP_MODES = ("legacy", "atr4x")


def atr_mode_on(cfg) -> bool:
    """Only the exact string "atr4x", as switched_on takes only true."""
    return isinstance(cfg, dict) and cfg.get("exch_stop_mode") == "atr4x"


def compute_atr_stop_pct(atr_pct, mult: Decimal = ATR_MULT, min_pct: Decimal = Decimal(str(PCT_MIN)),
                         max_pct: Decimal = Decimal(str(PCT_MAX))) -> Decimal:
    """mult x atr_pct inside [min_pct, max_pct], exact in Decimal; min_pct (the floor) when atr_pct is not a finite number above zero.
    Bounds outside [PCT_MIN, PCT_MAX] are refused: nearer than 10 % breaks the hedge on a normal move, as for exch_stop_pct."""
    for name, v in (("mult", mult), ("min_pct", min_pct), ("max_pct", max_pct)):
        if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
            raise ValueError(f"{name} {v!r} is not a finite Decimal above zero")
    if not Decimal(str(PCT_MIN)) <= min_pct <= max_pct <= Decimal(str(PCT_MAX)):
        raise ValueError(f"stop bounds {min_pct} to {max_pct} are outside {PCT_MIN:.0%} to {PCT_MAX:.0%}")
    try:
        a = (atr_pct if isinstance(atr_pct, Decimal) else Decimal(str(atr_pct))
             if isinstance(atr_pct, (int, float, str)) and not isinstance(atr_pct, bool) else None)
        if a is None or not a.is_finite() or a <= 0:
            return min_pct
        if a >= max_pct / mult:                      # before multiplying: an ATR of 1e1000000 is the cap, not decimal.Overflow (Codex, PR #306)
            return max_pct
        return max(min_pct, min(max_pct, mult * a))
    except ArithmeticError:                          # never raises, never drops a stop
        return min_pct


# Never tighten a winner (Wave 36-LB1, opt-in: sync does not call it, since it sets stops from the mid and knows no entry price). Wave
# 34-A's pilot found that a pure 4x ATR stop TIGHTENED momentum's swing stops and choked its winners, so the rule became max(4x ATR, the
# rule's own stop) (docs/pending/WAVE34A_RETIRED_RESURRECTION_CANDIDATES.md). apply_never_tighten_atr_stop_floor applies that rule to one
# position, exact in Decimal. It never moves a stop nearer the entry than the caller's own (proposed or resting) stop. It widens a stop only
# as far as entry -/+ min_atr_mult x ATR, and never by more than PCT_MAX of the entry, so the floor is always a price above zero. A stop
# at or past breakeven (a profit lock) is accepted only with allow_profit_trail, and then it can only move nearer the price. A risk
# reduction (is_reduce_only) passes through unchanged, and nothing else is read for it.
LONG_SIDES, SHORT_SIDES = ("long", "buy", "b"), ("short", "sell", "s")
MAX_STOP_SHARE = Decimal(str(PCT_MAX))
_STOP_EXACT = Context(prec=120, Emax=MAX_EMAX, Emin=MIN_EMIN, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact])


def _price(x, name: str) -> Decimal:
    """x as an exact finite Decimal above zero. ValueError for a bool, None, NaN, Inf, zero, a negative, or anything that is not a number."""
    try:
        d = ((x if isinstance(x, Decimal) else Decimal(str(x)))
             if isinstance(x, (Decimal, int, float, str)) and not isinstance(x, bool) else None)
    except ArithmeticError:
        d = None
    if d is None or not d.is_finite() or d <= 0:
        raise ValueError(f"{name} {x!r} is not a finite number above zero")
    return d


def position_side(side) -> int:
    """+1 for a long position, -1 for a short. This is the POSITION's side, never the stop order's (Stop.side is SELL for a long)."""
    s = side.strip().lower() if isinstance(side, str) else None
    if s in LONG_SIDES or s in SHORT_SIDES:
        return 1 if s in LONG_SIDES else -1
    if type(side) is int and side in (1, -1):
        return side
    raise ValueError(f"side {side!r} is not long or short")


def apply_never_tighten_atr_stop_floor(entry_price, proposed_stop_price, current_stop_price, side, atr, *,
                                       min_atr_mult: Decimal = ATR_MULT, is_reduce_only: bool = False,
                                       allow_profit_trail: bool = False) -> dict:
    """The stop for one position that never chokes a winner (see above). current_stop_price is the stop resting now, or None.
    Returns stop_price (the stop to set), atr_floor_stop, side ("long" or "short"), action, changed (whether stop_price differs from
    the proposed stop) and risk_reduction_bypass. Fails closed with ValueError on anything it cannot read exactly: a price, ATR or
    multiple that is not a finite number above zero (a bool, NaN, Inf, 0, -1), a side that is neither long nor short, a flag that is not
    a bool, a stop on the profit side of the entry without allow_profit_trail, or arithmetic that would need rounding."""
    proposed = _price(proposed_stop_price, "proposed_stop_price")
    if isinstance(is_reduce_only, (bool, np.bool_)) and is_reduce_only:       # first: a reduction is never widened or refused
        return {"stop_price": proposed, "atr_floor_stop": None, "side": None, "action": "RISK_REDUCTION_BYPASS", "changed": False,
                "risk_reduction_bypass": True}
    if not isinstance(is_reduce_only, (bool, np.bool_)) or not isinstance(allow_profit_trail, (bool, np.bool_)):
        raise ValueError("is_reduce_only and allow_profit_trail must be bools")
    sgn = position_side(side)
    entry, a, mult = _price(entry_price, "entry_price"), _price(atr, "atr"), _price(min_atr_mult, "min_atr_mult")
    current = None if current_stop_price is None else _price(current_stop_price, "current_stop_price")
    given = [s for s in (proposed, current) if s is not None]
    locked = [s for s in given if (s >= entry if sgn > 0 else s <= entry)]   # at or past breakeven: a long's stop at or above its entry
    if locked and not allow_profit_trail:
        raise ValueError(f"a stop at {locked[0]} is on the profit side of the entry {entry} and allow_profit_trail is off")
    try:
        with localcontext(_STOP_EXACT):              # exact or refused: Inexact is trapped, and the exponent range never overflows
            floor = entry - sgn * min(mult * a, entry * MAX_STOP_SHARE)
    except ArithmeticError:
        raise ValueError(f"the ATR floor for entry {entry} and ATR {a} cannot be computed exactly") from None
    if locked:                                       # allow_profit_trail: a locked profit only ever moves nearer the price
        stop = max(given) if sgn > 0 else min(given)
        action = "PROFIT_TRAIL" if stop == proposed else "KEPT_CURRENT"
    else:                                            # never nearer the entry than the caller's own stop or the ATR floor
        stop = min(given + [floor]) if sgn > 0 else max(given + [floor])
        action = "KEPT_PROPOSED" if stop == proposed else "KEPT_CURRENT" if stop == current else "WIDENED_TO_ATR_FLOOR"
    return {"stop_price": stop, "atr_floor_stop": floor, "side": "long" if sgn > 0 else "short", "action": action,
            "changed": stop != proposed, "risk_reduction_bypass": False}


def weighted_pcts(positions: Mapping[str, float], mids: Mapping[str, float], equity: float, pct: float,
                  leg_loss: float = LEG_LOSS) -> Tuple[Dict[str, float], List[str]]:
    """Each leg's stop distance so a triggered stop costs at most leg_loss of equity, inside [PCT_MIN, pct]; and the legs too big for it."""
    out, over = {}, []
    if not (equity and equity > 0):
        return out, over
    for coin, q in positions.items():
        mid = mids.get(coin)
        if not q or not mid or not math.isfinite(float(mid)) or float(mid) <= 0:
            continue
        w = abs(float(q)) * float(mid) / float(equity)
        d = pct if w <= 0 else min(pct, max(PCT_MIN, leg_loss / w))
        out[coin] = d
        if w * d > leg_loss + 1e-12:
            over.append(f"{coin} {w * d:.1%}")
    return out, sorted(over)


def plan(positions: Mapping[str, float], mids: Mapping[str, float], pct: float, pcts: Optional[Mapping[str, float]] = None) -> List[Stop]:
    """The stop each position would get, before the venue's rounding. Pure: the dry run lists these."""
    out = []
    for coin, q in sorted(positions.items()):
        mid = mids.get(coin)
        if q and mid and math.isfinite(float(mid)) and float(mid) > 0:
            side = SELL if q > 0 else BUY
            out.append(Stop(coin, side, abs(float(q)), float(mid) * (1 + side * (pcts or {}).get(coin, pct))))
    return out


def moved(trigger: float, side: int, mid: float, pct: float) -> float:
    """How far the mid is from where it was when a stop with this trigger was set, as a share of that mid."""
    return abs(float(mid) / (float(trigger) / (1 + side * pct)) - 1)


def _same_qty(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1e-12)


def trail_on(cfg) -> bool:
    """Audit E05 (2026-11-21; risk committee 1.1, guardrail 4): the owner's switch for stops that never move away from the price. Only the
    JSON value true, as switched_on. Off: a stop is set again whenever the mid moves a quarter of its distance either way, as before."""
    return isinstance(cfg, dict) and cfg.get("exch_stop_trail") is True


def tighter(side: int, a: float, b: float) -> float:
    """Of two triggers for a stop on this side, the one nearer the price: a sell stop (a long's) the higher, a buy stop (a short's) the lower."""
    return max(a, b) if side == SELL else min(a, b)


def fresh(rest: dict, want: Stop, mid: float, pct: float, trail: bool = False) -> bool:
    """A resting stop that still serves: the right side, the position's size, and set at a mid within a quarter of the distance of today's.
    trail: the price moving against the position never sets it again; it is set again only when today's stop would be nearer the price
    by more than that quarter (a trailing stop), so a slow move against the leg meets the stop instead of carrying it along."""
    if rest["side"] != want.side or not _same_qty(rest["qty"], want.qty) or not rest["trigger"] > 0:
        return False
    if trail:
        gain = (-want.side) * (float(want.trigger) - float(rest["trigger"])) / float(mid)     # > 0: today's stop is nearer the price
        return gain <= pct * REANCHOR_SHARE + 1e-12
    return moved(rest["trigger"], want.side, mid, pct) <= pct * REANCHOR_SHARE + 1e-12


def _symbol(ex, coin: str) -> str:
    from .stack_testnet import market_symbol
    return market_symbol(ex, coin)


def _row(o) -> Optional[dict]:
    """One open order as ccxt's fetch_open_orders returns it, read from the exchange's own fields where it carries them."""
    if not isinstance(o, dict):
        return None
    info = o.get("info") if isinstance(o.get("info"), dict) else {}
    cloid = info.get("cloid") or o.get("clientOrderId")
    coin = info.get("coin")
    try:
        side = {"A": SELL, "B": BUY}.get(info.get("side")) or {"sell": SELL, "buy": BUY}[o.get("side")]
        qty = float(info["sz"] if info.get("sz") is not None else o.get("remaining"))
        trigger = float(info["triggerPx"] if info.get("triggerPx") is not None else (o.get("triggerPrice") or 0.0))
    except (KeyError, TypeError, ValueError):
        side, qty, trigger = 0, 0.0, 0.0               # ours by its id, unreadable otherwise: it can serve no position and is cancelled
    return {"coin": coin, "cloid": cloid, "side": side, "qty": qty, "trigger": trigger}


def foreign(open_orders: Iterable) -> list:
    """Open orders that are not these stops. The testnet copy refuses to run on an account with open orders it did not expect
    (stack_testnet.check_owned): with stops resting it asks about the rest."""
    return [o for o in open_orders or [] if not is_stop_cloid(((_row(o) or {}).get("cloid")))]


def resting(ex, dexes: Iterable[str] = DEXES, host: Optional[str] = None) -> Tuple[Dict[str, List[dict]], int]:
    """(this machine's stops, and legacy ones, resting on the exchange by market, how many other open orders there are: another
    machine's stops among them). Raises if any list cannot be read: half a picture would place a second stop beside one that was not seen."""
    stops: Dict[str, List[dict]] = {}
    other, seen = 0, set()
    for dex in dexes:
        for o in ex.fetch_open_orders(None, None, None, {"dex": dex} if dex else {}):
            r = _row(o)
            if r is None or not is_own_stop(r["cloid"], host) or not r["coin"]:
                other += 1
                continue
            if r["cloid"].lower() in seen:             # one order in two lists is one order: counted twice it would be cancelled as its own twin
                continue
            seen.add(r["cloid"].lower())
            stops.setdefault(r["coin"], []).append(r)
    return stops, other


def status(state: Optional[Path]) -> dict:
    """The record of the last sync, for the app and the readiness line. Never the ground for placing an order: that is the exchange's list."""
    if state is None:
        return {}
    try:
        d = json.loads((Path(state) / STATUS).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(state: Optional[Path], d: dict) -> dict:
    if state is not None:
        Path(state).mkdir(parents=True, exist_ok=True)
        tmp = Path(state) / f"{STATUS}.{os.getpid()}.{secrets.token_hex(4)}.tmp"     # this write's own: the loop and the app may both write
        tmp.write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
        try:
            replace_retry(tmp, Path(state) / STATUS)                # retried while Windows refuses it (a reader has the file open)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    return d


def remember(state: Optional[Path], **changes) -> dict:
    """Change single fields of the record and keep the rest (the loop's note of what it has told the owner)."""
    return _write(state, {**status(state), **changes})


def _record(state: Optional[Path], out: dict, rejected: Optional[dict] = None) -> dict:
    """The record is this sync and nothing of the one before, but for what the owner was last told."""
    _write(state, {**out, "rejected": rejected or {}, "told": status(state).get("told")})
    return out


def _err(e: Exception) -> str:
    return f"{type(e).__name__}: {str(e)[:200]}"


def _uncertain(e: Exception) -> bool:
    """A failure that does not say whether the order arrived: no answer, a timeout, a dropped connection."""
    from ccxt.base.errors import NetworkError
    return isinstance(e, (NetworkError, OSError, TimeoutError))


def _held_back(rej: Mapping, w: Stop, now: pd.Timestamp) -> Optional[str]:
    r = rej.get(w.coin)
    if not isinstance(r, dict) or r.get("side") != w.side or not _same_qty(float(r.get("qty") or 0.0), w.qty):
        return None
    try:
        age = (now - pd.Timestamp(r["at"])) / pd.Timedelta(hours=1)
    except (KeyError, ValueError, TypeError):
        return None
    return f"rejected {age:.1f} h ago, tried again after {REJECT_RETRY_H:.0f} h: {r.get('error')}" if 0 <= age < REJECT_RETRY_H else None


def _cancel(ex, coin: str, cloids: List[str]) -> None:
    ex.cancel_orders([], _symbol(ex, coin), {"clientOrderId": list(cloids)})         # ccxt: one cancelByCloid action for this market


def _place(ex, w: Stop) -> None:
    # ccxt 4.5.45 create_order_request: type "market" with stopLossPrice gives t = {"trigger": {"isMarket": True, "triggerPx", "tpsl": "sl"}},
    # reduceOnly gives r = True, clientOrderId gives c, and the price field is the trigger moved by the slippage against the order.
    ex.create_order(_symbol(ex, w.coin), "market", "buy" if w.side > 0 else "sell", w.qty, w.trigger,
                    {"stopLossPrice": w.trigger, "reduceOnly": True, "clientOrderId": w.cloid, "slippage": TRIGGER_SLIPPAGE})


def _rounded(ex, coin: str, q: float, mid: float, pct: float) -> Optional[Stop]:
    sym = _symbol(ex, coin)
    side = SELL if q > 0 else BUY
    qty = float(ex.amount_to_precision(sym, abs(q)))
    trigger = float(ex.price_to_precision(sym, mid * (1 + side * pct)))
    if not (qty > 0 and math.isfinite(trigger) and trigger > 0):
        return None
    return Stop(coin, side, qty, trigger, stop_cloid(coin, side, qty, trigger))


def sync(venue, positions: Mapping[str, float], mids: Mapping[str, float], cfg: Mapping, *, guard: Optional[Callable] = None,
         state: Optional[Path] = None, now: Optional[pd.Timestamp] = None, equity: Optional[float] = None,
         atr_pcts: Optional[Mapping[str, object]] = None) -> dict:
    """Bring the stops resting on the exchange into line with the positions held. Call it after a pass, with the account's real positions.

    venue: anything with .ex, a ccxt hyperliquid object (create_order, cancel_orders, fetch_open_orders, the precision helpers).
    atr_pcts: each market's causal ATR(20) / close, read only with "exch_stop_mode": "atr4x" (compute_atr_stop_pct).
    cfg: exch_stops (bool, default off) and exch_stop_pct. guard: the venue's own check, called before every order and cancel
    (the mainnet loop: mainnet URL, armed, no HALT; the testnet copy: testnet URL). state: where the record is kept.
    Off, and nothing recorded as resting: returns at once, nothing read, nothing sent. Off with stops recorded: they are cancelled.
    Returns what it did; a market it could not serve is under "failed" and is tried again next pass from the exchange's own list."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    mem = status(state)
    on = switched_on(cfg)
    if not on and not mem.get("resting"):
        return {"on": False}
    out: dict = {"on": on, "ran": now.isoformat(timespec="seconds"), "placed": [], "kept": [], "cancelled": [], "failed": {}, "notes": [],
                 "resting": mem.get("resting") or {}}          # as last recorded, until the exchange's list has been read and acted on
    rej = dict(mem.get("rejected") or {}) if on else {}

    def done() -> dict:
        return _record(state, out, rej)

    def check() -> None:                               # the venue's own check, before everything that is sent
        if guard is not None:
            guard()

    try:
        pct = pct_of(cfg) if on else STOP_PCT
        out["pct"] = pct
        pcts: Dict[str, float] = {}
        if on and by_weight_on(cfg):
            if equity and equity > 0:
                pcts, out["over_leg_loss"] = weighted_pcts(positions, mids, float(equity), pct, leg_loss_of(cfg))
                out["by_weight"] = {"leg_loss": leg_loss_of(cfg), "pcts": {c: round(v, 4) for c, v in sorted(pcts.items())}}
            else:                                      # no equity read: the flat distance, said so
                out["notes"].append("stops by weight are on but no equity was given: the flat distance is used this pass")
        if on and atr_mode_on(cfg):                    # opt-in: never no stop. With stops by weight on, the nearer of the two, and with
            src = atr_pcts if isinstance(atr_pcts, Mapping) else {}          # no equity never wider than the flat distance it reports (Codex, PR #306)
            atr = {c: compute_atr_stop_pct(src.get(c)) for c, q in positions.items() if q}
            capped = by_weight_on(cfg)
            pcts = {c: min(float(a), pcts.get(c, pct)) if capped else float(a) for c, a in atr.items()}
            out["atr"] = {"mult": str(ATR_MULT), "pcts": {c: str(a) for c, a in sorted(atr.items())}}
            if not src:
                out["notes"].append(f"stops by ATR are on but no ATR was given: every leg gets the floor, {PCT_MIN:.0%}")
        elif on and cfg.get("exch_stop_mode", "legacy") != "legacy":
            out["notes"].append(f"exch_stop_mode {cfg.get('exch_stop_mode')!r} is not one of {STOP_MODES}: the flat distance is used")
    except ValueError as e:                            # a config nobody should trade on: what rests stays, nothing new is placed
        out["error"] = f"{e}: no stop placed or changed"
        return done()
    ex, dexes = venue.ex, tuple(cfg.get("exch_stop_dexes") or DEXES)
    try:
        check()
        rest, out["other_orders"] = resting(ex, dexes)
    except Exception as e:                             # ccxt and the guard raise many types; what rests is unknown, so nothing is sent
        out["error"] = f"open orders not read, nothing sent: {_err(e)}"
        return done()
    after = {c: list(v) for c, v in rest.items()}
    gone = sorted(c for c in (mem.get("resting") or {}) if c not in rest)
    if gone:                                           # recorded as resting last time, not on the exchange now: it fired, or was cancelled there or by hand
        out["gone"] = gone
    held = {c for c, q in positions.items() if q} if on else set()

    def cancel(coin: str, rows: List[dict]) -> None:
        try:
            check()
            _cancel(ex, coin, [r["cloid"] for r in rows])
            ids = {r["cloid"] for r in rows}
            after[coin] = [r for r in after.get(coin, []) if r["cloid"] not in ids]
            out["cancelled"].append(coin)
        except Exception as e:                         # it stays in the exchange's list, where the next pass finds it
            out["failed"][coin] = "cancel: " + _err(e)

    for coin in sorted(c for c in rest if c not in held):          # a position that is gone: its stop goes in the same pass
        cancel(coin, rest[coin])
    sent: List[Tuple[Stop, Optional[Exception]]] = []
    replaced: Dict[str, List[dict]] = {}
    for coin in sorted(held):
        mid = mids.get(coin)
        try:
            cp = pcts.get(coin, pct)
            w = _rounded(ex, coin, float(positions[coin]), float(mid), cp) if mid and math.isfinite(float(mid)) and float(mid) > 0 else None
        except Exception as e:                         # a market ccxt does not list, a size it cannot round: this market only
            out["failed"][coin] = _err(e)
            continue
        if w is None:
            out["notes"].append(f"{coin}: no price or a size that rounds to zero; what rests is left as it is")
            continue
        trail, atr_on = on and trail_on(cfg), on and atr_mode_on(cfg)
        good = [r for r in rest.get(coin, []) if fresh(r, w, float(mid), cp, trail) and not is_legacy_stop(r["cloid"])     # a legacy stop is replaced, then cancelled
                and not (atr_on and tighter(w.side, float(r["trigger"]), w.trigger) != float(r["trigger"]))]
        # ATR mode (Codex, PR #306): a resting stop farther from the price than today's distance is never kept; the reanchor tolerance spares
        # only one that is nearer. The distance itself moves with the ATR and its fallback, so a looser stop may not stand inside the quarter.
        if good:
            out["kept"].append(coin)
            rej.pop(coin, None)
            extra = [r for r in rest[coin] if r["cloid"] != good[0]["cloid"]]
            after[coin] = [good[0]] + extra
            if extra:                                  # a second stop for one position: one is enough
                cancel(coin, extra)
            continue
        same = [float(r["trigger"]) for r in rest.get(coin, []) if trail and r["side"] == w.side and float(r["trigger"] or 0) > 0]
        if same:                                       # a new size, or a stop nearer the price: never further away than what rests
            t = w.trigger
            for x in same:
                t = tighter(w.side, t, x)
            if t != w.trigger:
                w = Stop(w.coin, w.side, w.qty, t, stop_cloid(w.coin, w.side, w.qty, t))
        back = _held_back(rej, w, now)
        if back:
            out["failed"][coin] = back
            continue
        try:
            check()
        except Exception as e:                         # not armed, halted, the wrong venue: this is not the exchange's answer
            out["failed"][coin] = _err(e)
            continue
        replaced[coin] = rest.get(coin, [])
        try:
            _place(ex, w)
            sent.append((w, None))
        except Exception as e:                         # refused, or no answer: the open-order list below says which
            sent.append((w, e))
    if sent:
        try:
            seen: Optional[Dict[str, List[dict]]] = resting(ex, dexes)[0]
        except Exception as e:
            seen = None
            out["notes"].append(f"open orders not read after placing ({_err(e)}): replaced stops are cancelled next pass")
        for w, e in sent:
            landed = seen is not None and any(r["cloid"] == w.cloid for r in seen.get(w.coin, []))
            if landed:
                after[w.coin] = sorted(seen[w.coin], key=lambda r: r["cloid"] != w.cloid)      # the one that serves first
                out["placed"].append(w.coin)
                rej.pop(w.coin, None)
                old = [r for r in replaced[w.coin] if r["cloid"] != w.cloid]
                if old:                                # only once the new one is seen resting
                    cancel(w.coin, old)
            elif e is None:
                if seen is not None:                   # accepted and not in the list: it triggered at once or the list lags; the next pass reads again
                    out["failed"][w.coin] = "accepted but not resting when read back"
                else:
                    out["placed"].append(w.coin)
                    after[w.coin] = [asdict(w)] + after.get(w.coin, [])
            else:
                out["failed"][w.coin] = _err(e)
                if not _uncertain(e):                  # the exchange said no: not again for REJECT_RETRY_H unless the position changes
                    rej[w.coin] = {"at": now.isoformat(timespec="seconds"), "side": w.side, "qty": w.qty, "error": _err(e)}
    for c in [c for c in rej if c not in held]:
        del rej[c]
    out["resting"] = {c: v[0] for c, v in sorted(after.items()) if v}
    return done()


def cancel_all(venue, *, guard: Optional[Callable] = None, state: Optional[Path] = None, now: Optional[pd.Timestamp] = None,
               why: str = "", dexes: Iterable[str] = DEXES) -> dict:
    """Cancel every one of this machine's stops (and any legacy one) that rests on the exchange, as read from it. Another machine's stops
    are left alone. Before a flatten and before the loop disarms."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out: dict = {"ran": now.isoformat(timespec="seconds"), "why": why, "placed": [], "kept": [], "cancelled": [], "failed": {}, "notes": []}
    try:
        if guard is not None:
            guard()
        rest, out["other_orders"] = resting(venue.ex, tuple(dexes))
    except Exception as e:                             # what rests is unknown: said, and the record of what rested is kept
        out.update(error=f"open orders not read, nothing cancelled: {_err(e)}", resting=status(state).get("resting") or {})
        return _record(state, out)
    left = {}
    for coin in sorted(rest):
        try:
            if guard is not None:
                guard()
            _cancel(venue.ex, coin, [r["cloid"] for r in rest[coin]])
            out["cancelled"].append(coin)
        except Exception as e:                         # it stays in the exchange's list, and in the record
            out["failed"][coin] = "cancel: " + _err(e)
            left[coin] = rest[coin][0]
    out["resting"] = left
    return _record(state, out)
