"""Runs hl_core's daily targets through the Risk Officer and the Executioner. Paper by default; --testnet uses the Hyperliquid testnet.

There is no mainnet path here. HyperliquidTestnetVenue refuses anything but the testnet, and going live would be a new class,
added only after the owner decides on the forward verdict.

The HYPE hedge is the part a perp-only venue cannot do. A short without its spot is a naked bet, so:
  1. buy any spot that is missing, 2. size the short to the spot actually held, 3. sell spot only once the short allows it.
A failed spot order therefore leaves the book unhedged on the safe side: no short is opened against spot that is not there.

Halts: a HALT file holds the cycle. A FLATTEN file, a drawdown of 10 % from peak, or a day worse than -3 % flattens everything and
stays flat until the state is cleared by hand. Those two limits are hl_core's forward failure limits in docs/HL_EDGE.md.

Called hourly. Targets are traded about once a day, but the limits and the hedge are watched every hour, as the margin model in
docs/HL_EDGE.md assumes: a 25 % move in HYPE from its reference runs a cycle at once, which resizes both legs to their weights.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import time
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple

import pandas as pd
import requests

from ..desk.execution import (MARGIN_SKIP, MAX_SLICES, MAX_SLIPPAGE, STALE_SKIP, Executioner, HyperliquidTestnetVenue, PaperVenue, Venue, _cloid, price_band_breach,
                              read_book, sent_price, write_book)
from .. import http_keepalive
from ..desk.risk import RiskDecision, RiskLimits, flatten_decision, review
from ..fsutil import is_corrupt, read_json_safe, replace_retry, write_durable
from .order_gate import OrderGate

# W62 G-2: the default for this module's public info reads (POST /info, never an order). requests.post opened a new TCP + TLS connection
# per read; http_keepalive.post sends the same request on one kept-alive requests.Session per thread, with the caller's timeout unchanged,
# no cookies kept, a socket idle over IDLE_MAX_S closed first, and only a stale-socket ConnectionError (never a timeout) re-sent once on a
# new connection, exactly as requests.post would have sent it. The armed loops already pass it (mainnet.main, stack_testnet.main).
INFO_POST: Callable = http_keepalive.post

TARGETS = Path("state/fund/hl_shadow/hl_core_targets.json")
STATE = Path("state/hl_core_exec")
HL_MAINNET_INFO = "https://api.hyperliquid.xyz/info"     # public prices for paper mode. This module holds no way to sign for it
HEDGE_COIN = "HYPE"
SPOT_SYMBOL = "HYPE/USDC"
LIMITS = RiskLimits(max_gross=1.5, max_coin=0.40, max_turnover=2.0, max_data_age_h=48.0)
BAND = 0.003                 # no order for a gap under this share of equity
MIN_NOTIONAL = 10.0


def planner_min(venue) -> float:
    """The smallest order the planner sends, in the runner's units. A geared testnet copy states its own (the venue minimum over its gear, since
    each leg is sent at gear times the runner's size) and its venue_order check then judges each order at the size really sent. Without this a
    $1,000 copy at gear 5 dropped every leg under 1 % of equity although it would have cleared the $10 minimum geared (2026-11-16, stack_best:
    the added rules' legs were all skipped). Paper venues state none and keep MIN_NOTIONAL."""
    own = getattr(venue, "min_order_usd", None)
    try:
        own = float(own) if own is not None else None
    except (TypeError, ValueError):
        own = None
    return min(MIN_NOTIONAL, own) if own is not None and own > 0 and own == own else MIN_NOTIONAL


MAX_DD = 0.10
MAX_DAY_LOSS = 0.03
RUN_EVERY_H = 20
PAPER_EQUITY = 10_000.0
RESIZE_MOVE = 0.25
HEDGE_GAP_ALERT = 0.01       # a share of equity left unhedged that gets written down as a fault
CONFIRM_S = 20               # a limit that stays tripped until cleared by hand must not rest on one bad price
MOVE_PREFIX = "HYPE moved"
SLICE_USD = 50_000.0         # a real order above this goes out in slices; one sweep stays inside the cost assumption to about $250k (hl_capacity)
MIDS_WAITS_S = (5.0, 15.0, 40.0)   # seconds between reads of the prices: about a minute in all, well inside the hour


class PaperSpot:
    """Spot leg in paper: cash goes negative as HYPE is bought, so net value is only the gain, on top of the perp venue's equity."""

    def __init__(self, state_dir: Path, cost_bp: float = 9.0):
        self.path = Path(state_dir) / "paper_spot.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cost_bp = cost_bp
        self.s = read_book(self.path, {"qty": 0.0, "cash": 0.0})     # a damaged file is read from its .bak (OMS review H2, execution.read_book)

    def holding(self) -> float:
        return float(self.s["qty"])

    def free_cash(self) -> float:
        return float("inf")

    def net_value(self, px: float) -> float:
        return float(self.s["qty"]) * px + float(self.s["cash"])

    def trade(self, side: int, qty: float, px: float, cloid: str) -> Tuple[bool, str]:
        self.s["qty"] += side * qty
        self.s["cash"] -= side * qty * px + qty * px * self.cost_bp * 1e-4
        write_book(self.path, json.dumps(self.s))             # durable, with a .bak; retried while the Control Center reads it
        return True, ""


class TestnetSpot:
    """Spot leg on the same exchange object as the testnet venue, so it passes the same URL check before every order."""

    def __init__(self, venue: HyperliquidTestnetVenue):
        self.venue, self.ex = venue, venue.ex

    def _balance(self) -> dict:
        return self.ex.fetch_balance({"type": "spot"})

    def holding(self) -> float:
        return float(self._balance().get(HEDGE_COIN, {}).get("total") or 0.0)

    def free_cash(self) -> float:
        return float(self._balance().get("USDC", {}).get("free") or 0.0)

    def net_value(self, px: float) -> float:
        b = self._balance()
        return float(b.get("USDC", {}).get("total") or 0.0) + float(b.get(HEDGE_COIN, {}).get("total") or 0.0) * px

    def trade(self, side: int, qty: float, px: float, cloid: str) -> Tuple[bool, str]:
        self.venue._require_testnet()
        try:
            amount = float(self.ex.amount_to_precision(SPOT_SYMBOL, qty))
            if amount <= 0:
                return False, "quantity rounds to zero"
            band = price_band_breach(px, sent_price(self.ex, SPOT_SYMBOL, px, side)) if side > 0 else None     # a spot buy is new risk; a sale is not held
            if band:
                return False, band
            self.ex.create_order(SPOT_SYMBOL, "market", "buy" if side > 0 else "sell", amount, float(self.ex.price_to_precision(SPOT_SYMBOL, px)), {"clientOrderId": cloid, "slippage": MAX_SLIPPAGE})
        except Exception as e:                            # ccxt raises many types; a failed spot order must not stop the cycle's checks
            return False, f"{type(e).__name__}: {str(e)[:200]}"
        return True, ""


# 2026-11-20 03:07-03:48: with the PC offline every runner's step spent about two minutes in these retries, one after another, and the
# hourly tick held the runners' shared lock for 40 minutes, so the testnet pass that wanted it skipped its hour. Once a read has failed
# through all its retries on a dropped connection, later reads in the same process fail at once for NET_DOWN_S, so the tick ends quickly.
NET_DOWN_S = 600.0
_net_down_until = 0.0


def mainnet_mids(post: Callable = INFO_POST, pause: Callable = time.sleep, clock: Callable = time.monotonic) -> Dict[str, float]:
    """Read again through about a minute of 5xx, 429 or a dropped connection. The limits are looked at once an hour, so one failed read
    skips them for an hour: on 2026-11-07 a 502 that lasted under a minute failed all four books' limit steps. A client error is not retried.
    After a read that failed on the connection through every retry, reads fail at once for NET_DOWN_S (see above)."""
    global _net_down_until
    if clock() < _net_down_until:
        raise requests.ConnectionError("Hyperliquid unreachable a moment ago; not retried until the network is back (hl_core_exec.NET_DOWN_S)")
    for wait in MIDS_WAITS_S + (None,):
        try:
            r = post(HL_MAINNET_INFO, json={"type": "allMids"}, timeout=15)
            r.raise_for_status()
            return {k: float(v) for k, v in r.json().items() if not k.startswith("@")}
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", None)
            if wait is None or (code is not None and code != 429 and code < 500):
                raise
        except (requests.ConnectionError, requests.Timeout):
            if wait is None:
                _net_down_until = clock() + NET_DOWN_S
                raise
        pause(wait)


def read_targets(path: Path = TARGETS) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def targets_seal(doc: Mapping) -> str:
    """sha256 over a targets document's canonical compact JSON without its content_sha256, the seal apex/fund/hl_sameday_writer.py writes
    (rebuilt here, as the live graph must not import that writer). NaN or Inf anywhere raises ValueError."""
    body = {k: v for k, v in doc.items() if k != "content_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def check_targets_seal(doc: Mapping) -> bool:
    """True when the document carries a content_sha256 that matches its content, False when it carries none (an unsealed file: the caller's
    other checks decide). Raises ValueError on a seal that is present and not a 64-hex digest or does not match, so a torn or edited file
    never reads as sealed."""
    digest = doc.get("content_sha256")
    if digest is None and "content_sha256" not in doc:
        return False
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("content_sha256 is not a sha256 hex digest")
    if digest != targets_seal(doc):
        raise ValueError("content_sha256 does not match the targets")
    return True


def data_age_hours(as_of: str, now: pd.Timestamp) -> float:
    """as_of labels a daily bar, which closes 24 hours after its label."""
    return (now - (pd.Timestamp(as_of) + pd.Timedelta(days=1))) / pd.Timedelta(hours=1)


def perp_targets(t: dict, spot_held_frac: float) -> Dict[str, float]:
    """The hedge short is never larger than the spot actually held, whatever the target says."""
    out = {c: float(w) for c, w in t["binance_sleeve_perps"].items()}
    wanted = abs(float(t["hype_sleeve"]["perp_HYPE"]))
    out[HEDGE_COIN] = out.get(HEDGE_COIN, 0.0) - min(wanted, max(spot_held_frac, 0.0))
    return out


def _pos_baseline(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def check_halt(equity: float, st: dict, day: str, max_dd: Optional[float] = None, max_day: Optional[float] = None,
               at: Optional[pd.Timestamp] = None) -> Optional[str]:
    """Updates peak and day start in st. The reason to flatten, if any. Once tripped it stays tripped until cleared by hand. Another book may set its own limits.
    at: when this reading was taken (the runner's clock), for oms_switches.DAY_STOP_ACROSS_GAP; None leaves the rule as it was."""
    from . import oms_switches as sw
    max_dd, max_day = MAX_DD if max_dd is None else max_dd, MAX_DAY_LOSS if max_day is None else max_day
    if st.get("tripped"):
        return st["tripped"]
    try:
        eq_num = None if isinstance(equity, bool) else float(equity)
    except (TypeError, ValueError, OverflowError):
        eq_num = None
    if eq_num is not None and not math.isfinite(eq_num):
        eq_num = None
    eq_pos = eq_num if (eq_num is not None and eq_num > 0) else None
    gap = _gap_loss(eq_num, st, day, at) if sw.DAY_STOP_ACROSS_GAP and at is not None and eq_num is not None else None
    if sw.DAY_STOP_ACROSS_GAP and at is not None and eq_pos is not None:
        st["last"], st["last_at"] = eq_pos, pd.Timestamp(at).isoformat()
    peak = _pos_baseline(st.get("peak"))
    if peak is None:
        if eq_pos is not None:
            peak = st["peak"] = eq_pos
    elif eq_pos is not None:
        peak = st["peak"] = max(peak, eq_pos)
    ds = _pos_baseline(st.get("day_start")) if st.get("day") == day else None
    if ds is None and eq_pos is not None:
        st["day"], st["day_start"] = day, eq_pos
        ds = eq_pos
    dd = (1 - eq_num / peak) if (eq_num is not None and peak is not None) else 0.0
    day_loss = (1 - eq_num / ds) if (eq_num is not None and ds is not None) else 0.0
    why = f"drawdown {dd:.1%}" if dd >= max_dd else (f"day loss {day_loss:.1%}" if day_loss >= max_day else None)
    if not why and gap is not None and gap[0] >= max_day:
        why = f"day loss {gap[0]:.1%} across a {gap[1]:.1f} h gap"
    if why:
        st["tripped"] = why
    return why


def _gap_loss(equity: float, st: dict, day: str, at) -> Optional[Tuple[float, float]]:
    """oms_switches.DAY_STOP_ACROSS_GAP: on the first reading of a new UTC day, the loss since the last reading and the hours since it, when
    that reading is less than DAY_GAP_MAX_H old. None otherwise: the same day, no reading kept, an unreadable one, or a clock that went back."""
    from . import oms_switches as sw
    if not sw.TRANSFER_ADJUST:                       # without it a withdrawal during the gap reads as a loss (review, 2026-11-23)
        return None
    if st.get("day") in (None, day):
        return None
    try:
        last = float(st["last"])
        hours = (pd.Timestamp(at) - pd.Timestamp(st["last_at"])) / pd.Timedelta(hours=1)
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(last) and last > 0 and 0 <= hours < sw.DAY_GAP_MAX_H):
        return None
    return 1 - equity / last, hours


def _equity(venue: Venue, spot, px: float) -> float:
    return venue.account()[0] + spot.net_value(px)


def confirmed_halt(venue: Venue, spot, px: float, st: dict, day: str, pause: Callable = time.sleep, max_dd: Optional[float] = None, max_day: Optional[float] = None,
                   at: Optional[pd.Timestamp] = None) -> Optional[str]:
    """check_halt, with a fresh read before a new trip. A real loss is still there 20 seconds later, a bad print usually is not."""
    from . import oms_switches as sw
    trial = dict(st)
    why = check_halt(_equity(venue, spot, px), trial, day, max_dd, max_day, at)
    if why and not st.get("tripped"):
        pause(CONFIRM_S)
        getattr(venue, "refresh", lambda: None)()           # a paper venue keeps its prices for the cycle: the second look must be a new read
        again = venue.mids().get(HEDGE_COIN)
        if not again:                                       # no second price: the first reading stands, as flat is the safe side
            if sw.FLATTEN_WITHOUT_HYPE and px == 0.0 and spot.holding() == 0:
                again = 0.0
            else:
                st.update(trial)
                return why
        why = check_halt(_equity(venue, spot, again), st, day, max_dd, max_day, at)
        return _mark_trip(venue, st, why or _account_halt(venue, st, day, pause, max_dd, max_day, at))
    st.update(trial)
    return _mark_trip(venue, st, why or _account_halt(venue, st, day, pause, max_dd, max_day, at))


def _mark_trip(venue: Venue, st: dict, why: Optional[str]) -> Optional[str]:
    """While a limit is tripped the account's own record (st["real"]) is marked, so that clearing the trip by hand (removing "tripped")
    starts that record afresh too, as the book's peak is reset with it. Without this its old peak tripped again at once."""
    if why and callable(getattr(venue, "limit_equity", None)):
        st.setdefault("real", {})["after_trip"] = True
    return why


def _account_halt(venue: Venue, st: dict, day: str, pause: Callable, max_dd: Optional[float], max_day: Optional[float],
                  at: Optional[pd.Timestamp] = None) -> Optional[str]:
    """The same limits on the account's own value, for a venue that states one apart from its book (the testnet copy, limit_equity):
    its book adds the paper shadow's P&L since that book began (+$781 at the 2026-11-18 reset), so a loss on the account itself could sit
    inside the whole book's figure. Its own peak and day start are kept in st["real"]; a trip, confirmed on a second read like the book's,
    sets st["tripped"] and holds like any other. An unreadable account leaves the whole book's check as the answer."""
    fn = getattr(venue, "limit_equity", None)
    if not callable(fn) or st.get("tripped"):
        return st.get("tripped") if callable(fn) else None

    def read() -> Optional[float]:
        try:
            v = float(fn())
        except Exception:                                   # requests and ccxt raise many types
            return None
        return v if math.isfinite(v) and v > 0 else None
    eq = read()
    if eq is None:
        return None
    sub = {k: v for k, v in (st.get("real") or {}).items() if k != "tripped"}
    if sub.get("after_trip"):                               # the owner cleared a trip: the account's peak and day start begin again here
        sub = {}
    trial = dict(sub)
    why = check_halt(eq, trial, day, max_dd, max_day, at)
    if why:
        pause(CONFIRM_S)
        getattr(venue, "refresh", lambda: None)()
        again = read()
        if again is None:                                   # no second reading: the first stands, as flat is the safe side
            sub = trial
        else:
            why = check_halt(again, sub, day, max_dd, max_day, at)
    else:
        sub = trial
    sub.pop("tripped", None)
    st["real"] = sub
    if why:
        st["tripped"] = f"real account {why}"
        return st["tripped"]
    return None


def _load(path: Path) -> dict:
    """The runner file's JSON, {} when there is none. A damaged one (zeros or half a document after a power cut) falls back to its .bak
    and the owner hears once; only with neither readable does it raise, as before (fsutil.read_json_safe, lane E1 2026-11-18: a torn
    risk.json failed every hourly pass of its runner)."""
    from . import oms_switches as sw
    p, st = Path(path), {}
    if p.name != RISK_NAME:
        return read_json_safe(p, {}, strict=True)
    d = read_json_safe(p, {}, status=st)
    if st.get("source") in ("bak", "unreadable"):         # a risk state read from anything but its own file is sticky-tripped (review of
        d = dict(d) if isinstance(d, dict) else {}         # lane E1): a trip must never be erased by a damaged file, whatever the .bak holds
        d["tripped"] = d.get("tripped") or (RISK_UNREADABLE_TRIP + (" (its backup was read)" if st["source"] == "bak" else " (no readable backup)"))
        d["risk_unreadable"] = True
    elif sw.BAK_TRIP_STICKY and st.get("source") in ("main", "default") and isinstance(d, dict) and not d.get("tripped"):
        # OMS L7: write_durable writes .bak before the main file; a crash or locked replace leaves a new trip in .bak only.
        try:
            bak = json.loads(p.with_name(p.name + ".bak").read_text(encoding="utf-8"))
            if isinstance(bak, dict) and bak.get("tripped"):
                d = dict(d)
                d["tripped"] = bak["tripped"]
        except (OSError, ValueError):
            pass
    t = _TRIP_UNSAVED.get(_risk_key(p))
    if t and isinstance(d, dict) and not d.get("tripped"):  # a trip this process acted on but could not save stays tripped (review of #633)
        d = dict(d)
        d["tripped"] = t
    return d


# Review of #633 (R-016): a trip that cannot be written to risk.json (a full disk) was acted on from memory, then forgotten: after a UTC
# day roll the day-loss check starts again from the equity then, and the book could open again while the disk stayed full. {risk.json
# path: why} for this process: _load reads the trip back into the state and _save drops it only once a tripped state has been written.
_TRIP_UNSAVED: Dict[str, str] = {}


def _risk_key(p) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(p)))


def unsaved_trip(path) -> str:
    """The trip this process holds for that risk.json and could not save, "" when none."""
    return _TRIP_UNSAVED.get(_risk_key(path), "")


def _save(path: Path, d: dict) -> None:
    """A temporary file of this write's own: the mainnet loop and the testnet runners both write margin_modes.json and usdc_rates.json
    (review, 2026-11-18), and through one shared .tmp name one could move the other's half-written file into place. Durable: flushed to
    disk before the rename, the last good version kept as .bak (fsutil.write_durable)."""
    p = Path(path)
    if p.name != RISK_NAME:
        write_durable(p, json.dumps(d, indent=1))
        return
    set_aside_if_damaged(p)                                 # never written over: the damaged bytes are kept for the owner to look at
    d = {k: v for k, v in d.items() if k != "risk_unreadable"}
    try:
        write_durable(p, json.dumps(d, indent=1))
    except OSError:
        if d.get("tripped"):                                # remembered until a tripped state is written (_TRIP_UNSAVED)
            _TRIP_UNSAVED[_risk_key(p)] = str(d["tripped"])
        raise
    if d.get("tripped"):
        _TRIP_UNSAVED.pop(_risk_key(p), None)


RISK_NAME = "risk.json"
RISK_UNREADABLE_TRIP = ("risk.json could not be read (damaged, perhaps by a power cut), so it counts as tripped. Look at the copy kept beside it "
                        "(risk.json.damaged-*), then reset risk.json by hand")


def set_aside_if_damaged(p: Path) -> Optional[Path]:
    """A risk.json that does not read is renamed risk.json.damaged-<UTC time> before anything is written in its place. Never raises."""
    try:
        if not is_corrupt(p, tries=1):
            return None
        dst = p.with_name(f"{p.name}.damaged-{pd.Timestamp.now(tz='UTC'):%Y%m%dT%H%M%S}")
        os.replace(p, dst)
        return dst
    except OSError:
        return None


def hedge_state(spot_qty: float, short_qty: float, target_qty: float, px: float, floor_usd: float) -> str:
    """The spot leg's state from what is held (docs/design/mainnet_spot_leg.md section 3): flat, building, held, unwinding, or naked
    (a short past the spot, which the rules never make). Quantities in HYPE; floor_usd is the band. Pure."""
    band = floor_usd / px if px > 0 else 0.0
    if short_qty - spot_qty > band:
        return "naked"
    if spot_qty <= band and short_qty <= band:
        return "flat"
    if spot_qty - target_qty > band:
        return "unwinding"
    return "building" if target_qty - spot_qty > band or spot_qty - short_qty > band else "held"


def hedge_gap(targets: dict, spot_qty: float, perp_qty: float, px: float, equity: float) -> float:
    """Share of equity unhedged: spot, plus the short, less any HYPE the Binance sleeve means to hold. Zero is a true hedge."""
    if equity <= 0:
        return 0.0
    sleeve = float(targets["binance_sleeve_perps"].get(HEDGE_COIN, 0.0)) * equity / px
    return (spot_qty + perp_qty - sleeve) * px / equity


def has_hedge_sleeve(targets: dict, spot_qty: float, px: float, floor_usd: float) -> bool:
    """Whether a pass has a hedge for hedge_gap to measure: its targets want spot HYPE or the short against it, or spot HYPE over the
    band (floor_usd, hedge_state's) is still held. A book run without the hedge (stack_exec.run hedge=False: stack_core, mainnet with no
    spot leg) has none: its HYPE perp is a sleeve leg like any other, and its distance from the uncapped target is the coin cap (mainnet's
    5 %), not an unhedged short (Track 2 audit, 2026-11-27: that false gap kept stack_core from ever counting as done, so it traded every
    hour). Anything unreadable counts as a hedge, so the check stays. Pure."""
    try:
        h = targets["hype_sleeve"]
        vals = (abs(float(h.get("spot_HYPE") or 0.0)) + abs(float(h.get("perp_HYPE") or 0.0)), float(spot_qty) * float(px), float(floor_usd))
    except (KeyError, TypeError, ValueError, AttributeError):
        return True
    return not all(math.isfinite(v) for v in vals) or vals[0] > 0 or vals[1] > vals[2]


def slippage_bp(fills: list, orders: list) -> Dict[str, float]:
    """Paid over the mid at submission, in bp. This is what the backtest's cost assumption gets compared with."""
    out = {}
    for f, o in zip(fills, orders):
        if f.get("ok") and f.get("avg_px") and o.get("mid"):
            out[o["coin"]] = round((float(f["avg_px"]) / float(o["mid"]) - 1) * 1e4 * int(o["side"]), 2)
    return out


_ALO_MAX_VALUE = Decimal("1e15")
_ALO_MAX_TICKS = 10 ** 18
_ALO_MIN_EXP = -64
_ALO_MAX_EXP = 16
ALO_MAX_BOOK_AGE_S = Decimal("5")
CARRY_SAMEDAY_MIN_COVERAGE = Decimal("0.90")
CARRY_SAMEDAY_MIN_OVERLAP = 10
CARRY_SAMEDAY_REQUIRED_SLOTS = ("00:00", "16:00")
_UTC_SLOT_MAP: Dict[str, str] = {
    k: f"{h:02d}:00" for h in range(24)
    for k in (f"{h}", f"{h:02d}", f"{h:02d}:00", f"{h:02d}:00Z", f"{h:02d}:00 UTC")
}


def _to_finite_decimal(val) -> Optional[Decimal]:
    """Parse a finite numeric value into exact Decimal; reject bool, None, NaN, Inf, and malformed strings."""
    if isinstance(val, bool) or val is None:
        return None
    try:
        if isinstance(val, Decimal):
            d = val
        elif isinstance(val, int):
            d = Decimal(val)
        elif isinstance(val, float):
            d = Decimal(str(val)) if math.isfinite(val) else None
        elif isinstance(val, str) and val.strip():
            d = Decimal(val.strip())
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    return d if d is not None and d.is_finite() else None


def _dec_mag_exp(d: Decimal) -> Optional[Tuple[int, int]]:
    """Exact (magnitude_int, exponent_int) of a positive finite Decimal without context rounding."""
    _, digits, exp = d.as_tuple()
    if not isinstance(exp, int) or exp < _ALO_MIN_EXP or exp > _ALO_MAX_EXP or len(digits) > 80:
        return None
    return int("".join(str(dg) for dg in digits)), exp


def select_alo_maker_limit(bid, ask, is_buy: bool, tick, reduce_only: bool = False, *,
                           halt: bool = False, flatten: bool = False, book_age_s=None, max_book_age_s=None) -> Optional[Decimal]:
    """Opt-in exact-Decimal passive post-only (ALO) BBO limit selector.

    Snaps `bid` down (buy) or `ask` up (sell) to an exact integer multiple of `tick` without ever crossing the
    opposing touch; fails closed (returns None) on crossed/locked/stale/non-finite/invalid book or overflow.
    CRITICAL INVARIANT: when `reduce_only`, `halt`, or `flatten` is truthy, ALWAYS returns None immediately
    so risk reductions cross without waiting.
    """
    if reduce_only or halt or flatten or not isinstance(is_buy, bool):
        return None
    if book_age_s is not None or max_book_age_s is not None:
        age_d = _to_finite_decimal(book_age_s)
        cap_d = _to_finite_decimal(ALO_MAX_BOOK_AGE_S if max_book_age_s is None else max_book_age_s)
        if age_d is None or cap_d is None or age_d < 0 or cap_d <= 0 or age_d > cap_d:
            return None
    bid_d, ask_d, tick_d = _to_finite_decimal(bid), _to_finite_decimal(ask), _to_finite_decimal(tick)
    if bid_d is None or ask_d is None or tick_d is None or bid_d <= 0 or ask_d <= 0 or tick_d <= 0 or bid_d >= ask_d:
        return None
    if bid_d > _ALO_MAX_VALUE or ask_d > _ALO_MAX_VALUE or tick_d > _ALO_MAX_VALUE:
        return None
    try:
        b_me, a_me, t_me = _dec_mag_exp(bid_d), _dec_mag_exp(ask_d), _dec_mag_exp(tick_d)
        if b_me is None or a_me is None or t_me is None:
            return None
        (bm, be), (am, ae), (tm, te) = b_me, a_me, t_me
        base_e = min(be, ae, te)
        bid_i, ask_i, tick_i = bm * (10 ** (be - base_e)), am * (10 ** (ae - base_e)), tm * (10 ** (te - base_e))
        if tick_i <= 0 or ask_i > tick_i * _ALO_MAX_TICKS:
            return None
        q = (bid_i // tick_i) if is_buy else ((ask_i + tick_i - 1) // tick_i)
        px_i = q * tick_i
        if not (q > 0 and px_i % tick_i == 0 and ((0 < px_i <= bid_i and px_i < ask_i) if is_buy else (px_i >= ask_i and px_i > bid_i))):
            return None
        px = Decimal((0, tuple(int(c) for c in str(q * tm)), te))
        return px if px.is_finite() and ((0 < px <= bid_d and px < ask_d) if is_buy else (px > 0 and px >= ask_d and px > bid_d)) else None
    except (ArithmeticError, ValueError):
        return None


def _normalize_utc_slot(key) -> Optional[str]:
    """Strictly normalize canonical ASCII UTC funding slot labels ('00', '00:00', '00:00Z', '00:00 UTC') to 'HH:00'."""
    if isinstance(key, bool) or key is None:
        return None
    if isinstance(key, int):
        return f"{key:02d}:00" if 0 <= key <= 23 else None
    if not isinstance(key, str) or not key.isascii():
        return None
    return _UTC_SLOT_MAP.get(key.strip().upper())


def carry_sameday_gate_status(utc_slot_coverage, coin_overlap, min_coverage: Decimal = CARRY_SAMEDAY_MIN_COVERAGE,
                              min_overlap: int = CARRY_SAMEDAY_MIN_OVERLAP) -> dict:
    """Fail-closed Phase-A readiness guard for live `carry_sameday` signal switching.

    Refuses READY while overall or required UTC settlement slot (`00:00`/`16:00` UTC) coverage < `min_coverage`
    (default 0.90), `coin_overlap` < `min_overlap` (default 10), or telemetry is missing/non-finite/malformed.
    Strictly read-only: default live carry signal stays unchanged until explicit owner go.
    """
    reasons: List[str] = []
    min_cov_d = _to_finite_decimal(min_coverage)
    if min_cov_d is None or min_cov_d <= 0 or min_cov_d > 1:
        reasons.append("invalid min_coverage threshold")
        min_cov_d = None
    min_ov_i = None if isinstance(min_overlap, bool) or not isinstance(min_overlap, int) or min_overlap < 1 else int(min_overlap)
    if min_ov_i is None:
        reasons.append("invalid min_overlap threshold")
    ov_i: Optional[int] = None
    if not isinstance(coin_overlap, bool) and isinstance(coin_overlap, int) and coin_overlap >= 0:
        ov_i = int(coin_overlap)
    elif (isinstance(coin_overlap, Decimal) and coin_overlap.is_finite() and 0 <= coin_overlap <= _ALO_MAX_VALUE
          and coin_overlap == coin_overlap.to_integral_value()):
        ov_i = int(coin_overlap)
    else:
        reasons.append("invalid coin_overlap")
    slots: Dict[str, Decimal] = {}
    eff_cov: Optional[Decimal] = None
    if isinstance(utc_slot_coverage, Mapping):
        bad_slot = False
        if not utc_slot_coverage:
            reasons.append("missing UTC slot coverage")
        for raw_k, raw_v in utc_slot_coverage.items():
            norm_k, val_d = _normalize_utc_slot(raw_k), _to_finite_decimal(raw_v)
            if norm_k is None or val_d is None or val_d < 0 or val_d > 1:
                reasons.append(f"invalid UTC slot coverage entry: {raw_k!r}")
                bad_slot = True
            elif norm_k in slots:
                reasons.append(f"duplicate UTC slot coverage entry: {norm_k}")
                bad_slot = True
            else:
                slots[norm_k] = val_d
        missing = [s for s in CARRY_SAMEDAY_REQUIRED_SLOTS if s not in slots]
        if missing:
            reasons.append("missing required UTC slot(s): " + ", ".join(missing))
        if not bad_slot and slots:
            eff_cov = min(slots.values())
            low = [f"{k}={v}" for k, v in sorted(slots.items()) if min_cov_d is not None and v < min_cov_d]
            if low:
                reasons.append(f"UTC slot coverage below {min_cov_d}: {', '.join(low)}")
    else:
        cov_d = _to_finite_decimal(utc_slot_coverage)
        if cov_d is None or cov_d < 0 or cov_d > 1:
            reasons.append("invalid utc_slot_coverage")
        else:
            eff_cov = cov_d
            if min_cov_d is not None and cov_d < min_cov_d:
                reasons.append(f"utc_slot_coverage {cov_d} below {min_cov_d}")
    if ov_i is not None and min_ov_i is not None and ov_i < min_ov_i:
        reasons.append(f"coin_overlap {ov_i} below {min_ov_i}")
    ready = not reasons
    return {"status": "READY" if ready else "BLOCKED", "ready": ready, "owner_go_required": True,
            "effective_coverage": eff_cov, "min_coverage": min_cov_d, "coin_overlap": ov_i,
            "min_overlap": min_ov_i, "slot_coverage": slots, "reasons": reasons}


_CLOSED_OUTCOMES = frozenset({"fill", "rest", "reject", "cancel"})
_CLOID_LEGS = ("close", "open", "reduce", "add", "spot-buy", "spot-sell")


def _slice_ids(parent: str) -> Tuple[str, ...]:
    """The ids execution.slices gives the children of a sliced order: "0x" + sha256("<parent id>|<k>")[:32], k below MAX_SLICES."""
    return tuple("0x" + hashlib.sha256(f"{parent}|{k}".encode()).hexdigest()[:32] for k in range(MAX_SLICES))


def _next_cycle_id(base_id: str, coins: Iterable[str], state: Path, venue: Venue, flatten: bool = False) -> str:
    """DST-4 (oms_switches.CYCLE_ID_SUFFIX): keep base_id for crash-restart dedupe when prior cloids have no outcome yet,
    but suffix (-2, -3, ...) when any planned cloid is already closed (fill/rest/reject/cancel) in inflight/SENT.
    An id is passed over only when one of its planned cloids (a sliced order's children too) is closed and none is still open, with
    no outcome yet: an open one keeps its id, so the venue still drops a repeat of it (Track 2 audit, 2026-11-27: BTC's filled order
    gave ETH's unresolved one a new id). A flatten is exempt: its orders are reduce-only closes sized from a fresh read, so a new id
    cannot add exposure, and the venue's repeat check must never hold a reduction back."""
    from . import inflight
    from . import oms_switches as sw
    if not sw.CYCLE_ID_SUFFIX:
        return base_id
    paths = [Path(state) / inflight.INFLIGHT]
    is_mn = str(getattr(venue, "name", "")).startswith("hyperliquid-mainnet")
    if is_mn:
        paths.append(Path(state).parent / "sent_cloids.jsonl")
    recs: Dict[str, dict] = {}
    for p in paths:
        if p.exists():
            recs.update(inflight.read(p))
    closed = {c for c, r in recs.items() if r.get("outcome") in _CLOSED_OUTCOMES}
    if not closed:
        return base_id
    unresolved = set() if flatten else {c for c, r in recs.items() if not r.get("outcome")}
    check_coins = {str(c) for c in coins if c} | {str(r.get("coin")) for r in recs.values() if r.get("coin")}
    if not check_coins:
        return base_id
    wrap = None
    if is_mn:
        from . import mainnet as _mn
        wrap = lambda cid: _mn.order_cloid(cid).lower()

    def ids(cid_base: str) -> set:
        out = set()
        for coin in check_coins:
            for leg in _CLOID_LEGS:
                raw_cid = _cloid(cid_base, coin, leg).lower()
                for cid in (raw_cid,) + _slice_ids(raw_cid):
                    out.add(cid)
                    if wrap is not None:
                        out.add(wrap(cid))
        return out

    for cand in [base_id] + [f"{base_id}-{seq}" for seq in range(2, 100)]:
        planned = ids(cand)
        if planned & unresolved or not planned & closed:
            return cand
    return f"{base_id}-{secrets.token_hex(2)}"


def cycle(venue: Venue, spot, targets: dict, state: Path, now: pd.Timestamp, resize: bool = False, tag: str = "", limits: Optional[RiskLimits] = None, max_dd: Optional[float] = None, max_day: Optional[float] = None, max_order_frac: float = 0.5, exits: Iterable[str] = (), only_reduce: Optional[Iterable[str]] = None, fault: Optional[str] = None) -> dict:
    """resize: HYPE has moved far enough to matter for the short's margin. Stale targets must not block taking that risk down.
    exits: positions that must close this cycle whatever the targets' age, such as a weekend leg at its exit hour. Closing cuts risk.
    tag keeps a limit pass's order ids apart from the scheduled pass later in the same hour, which the venue would refuse as repeats.
    The hourly pass's ids stay one per hour, so a crash and restart inside the same pass sends the same ids and the venue drops the
    repeats. A limit pass and a flatten also carry the minute (UTC): they run every five minutes, and their retry within the hour (a
    flatten that filled in part, a limit cut tried again) went out under the ids of the first try, which the venue refuses as repeats
    (review of 2026-11-18). A repeat inside the same minute still dedupes; a later one is worked out again from the positions held.
    only_reduce: a pass run only to retry reductions that did not fill (stack_exec's exits_due): these coins may move towards their
    targets if that reduces them, every other leg is held where it is, and the HYPE spot is not traded. A halt still flattens.
    The hedge coin's short moves only when the caller lists it (stack_exec: a margin cut or a HYPE resize in a held pass).
    fault: why the caller could not build its targets (stack_exec.run, with only_reduce): journalled first among the notes, and the cycle's
    status is "error" unless it flattened, so the owner is told and the next hour tries again.
    A venue with an on_execute hook is told as a full cycle (only_reduce None) reaches its orders (stack_testnet: the owner's FORCE is used)."""
    from . import oms_switches as sw
    only = None if only_reduce is None else set(only_reduce)
    limits = limits or LIMITS
    state.mkdir(parents=True, exist_ok=True)
    hour_id = f"hlcore-{targets['as_of']}-{now.strftime('%Y%m%d%H')}"
    cycle_id = hour_id + tag
    mids = venue.mids()
    px = mids.get(HEDGE_COIN)
    flat_flag = (state / "FLATTEN").exists()
    if not px:
        if not sw.FLATTEN_WITHOUT_HYPE:
            return {"cycle": cycle_id, "status": "held", "reason": "no HYPE price"}
        if not flat_flag:
            st_peek = _load(state / "risk.json")
            if not st_peek.get("tripped"):
                if spot.holding() > 0:
                    return {"cycle": cycle_id, "status": "held", "reason": "no HYPE price"}
                perp_eq_peek, _ = venue.account()
                trial_st = dict(st_peek)
                if not check_halt(perp_eq_peek + spot.net_value(0.0), trial_st, str(now.date()), max_dd=max_dd, max_day=max_day, at=now):
                    return {"cycle": cycle_id, "status": "held", "reason": "no HYPE price"}
        px_val = 0.0
    else:
        px_val = float(px)
    perp_equity, pos = venue.account()
    equity = perp_equity + (spot.net_value(px_val) if px_val > 0 or spot.holding() == 0 else 0.0)
    flat_flag = flat_flag or (state / "FLATTEN").exists()
    try:
        st = _load(state / "risk.json")
        was_tripped = bool(st.get("tripped"))
        why = confirmed_halt(venue, spot, px_val, st, str(now.date()), max_dd=max_dd, max_day=max_day, at=now)
    except Exception:
        if not flat_flag:
            raise
        st, was_tripped, why = {}, False, None
    else:
        try:
            _save(state / "risk.json", st)
        except OSError:                                     # R-016 (a full disk): a trip or a FLATTEN closes from memory, and the next pass
            if not (why or flat_flag):                      # finds the trip again from the same peak; any other cycle fails as before
                raise
    if why and not was_tripped:
        # OMS review 2026-11-20 (H1): a new trip is confirmed on a second read CONFIRM_S later, after venue.refresh(), but the flatten was
        # priced from `mids`, the read before that pause. In a fast fall a reduce-only IOC sell at that mid less MAX_SLIPPAGE sits above
        # the market and does not fill, so the flatten waited for the next limit pass (five minutes on mainnet). The confirming prices go.
        try:
            mids = {**mids, **venue.mids()}
        except Exception:                                   # requests and ccxt raise many types: the flatten still goes, at the first read
            pass
    if flat_flag:
        why = "operator flatten"
    if why or tag.startswith("-limit"):                     # retried every few minutes: one set of ids a minute, not one an hour
        cycle_id = f"{hour_id}{tag or '-flatten'}-{now.strftime('%M')}"
    cycle_id = _next_cycle_id(cycle_id, set(targets.get("binance_sleeve_perps") or {}) | set(pos) | {HEDGE_COIN}, state, venue, flatten=bool(why))
    today = str(now.date())
    gate = OrderGate(state, now, limits.max_coin, _pos_baseline(st.get("day_start")) if st.get("day") == today else None,
                     MAX_DAY_LOSS if max_day is None else max_day, HEDGE_COIN, label=str(state), venue=venue.name)     # can only take orders away
    ex = Executioner(venue, band=BAND, min_notional=planner_min(venue), max_order_frac=max_order_frac,
                     slice_usd=SLICE_USD if venue.name != "paper" else None, gate=gate)          # paper fills at the mid, so slicing would only add time
    rec = {"cycle": cycle_id, "as_of": targets["as_of"], "ran": now.isoformat(), "venue": venue.name, "equity": round(equity, 2), "spot_orders": [], "notes": []}
    if fault:
        rec.update(fault=fault, notes=[fault])

    hedge_only = exited = False
    net = bool(getattr(spot, "nets_hedge", False))          # mainnet.MainnetSpot: the coin cap and gross see HYPE net of the spot held
    spot_w = 0.0
    held_after = None                                       # the positions read after the closes; None until that read succeeds
    try:                                                    # orders may already be out: whatever happens next, the journal must say so
        if why:
            d = flatten_decision(why, cycle_id)
            wanted_frac = 0.0
        else:
            wanted_frac = float(targets["hype_sleeve"]["spot_HYPE"])
            have = spot.holding()
            missing = wanted_frac * equity / px_val - have
            age = data_age_hours(targets["as_of"], now)
            paused = (state / "HALT").exists()
            if only is None and not paused and 0 <= age <= limits.max_data_age_h and missing * px_val > max(BAND * equity, MIN_NOTIONAL):
                affordable = spot.free_cash() / (px_val * 1.01)         # room for the fee and a move while it fills
                if affordable < missing:
                    rec["notes"].append(f"spot wallet short of cash: wanted {missing:.4f} HYPE, can afford {affordable:.4f}. Move USDC from the perp wallet")
                    missing = affordable
                if missing * px_val > MIN_NOTIONAL:
                    ok, err = spot.trade(1, missing, px_val, _cloid(cycle_id, HEDGE_COIN, "spot-buy"))
                    rec["spot_orders"].append({"side": 1, "qty": missing, "ok": ok, "error": err})
                    if not ok:
                        rec["notes"].append("spot buy failed: the short stays at the spot actually held")
            current = {c: q * mids.get(c, 0.0) / equity for c, q in pos.items()} if equity > 0 else {}
            tgt = perp_targets(targets, spot.holding() * px_val / equity if equity > 0 else 0.0)
            if only is not None:                            # reductions only: a due coin towards its target if that takes risk off, the rest held
                tgt = {c: (float(tgt.get(c, 0.0)) if c in only and _reduces(float(tgt.get(c, 0.0)), current.get(c, 0.0))
                           else current.get(c, 0.0)) for c in sorted(set(tgt) | set(current))}
            held_w = spot.holding() * px_val / equity if net and equity > 0 else 0.0
            spot_w = min(held_w, max(wanted_frac, 0.0))     # the spot this cycle leaves: any above the target is sold once the short allows
            if held_w:                                      # reviewed as the pair's net HYPE; turned back into the perp's weight below
                tgt = {**tgt, HEDGE_COIN: tgt.get(HEDGE_COIN, 0.0) + spot_w}
                current = {**current, HEDGE_COIN: current.get(HEDGE_COIN, 0.0) + held_w}
            d = review(tgt, current, equity, age, cycle_id=cycle_id, limits=limits, paused=paused)
            if not d.approved and not paused and (age > limits.max_data_age_h or sw.TURNOVER_ALLOW_EXITS):      # stale targets (or M5 turnover hold) never block a due risk cut
                orig_reason = d.reason
                cut = {HEDGE_COIN: tgt[HEDGE_COIN]} if resize and abs(tgt[HEDGE_COIN]) < abs(current.get(HEDGE_COIN, 0.0)) else {}
                closing = sorted(c for c in exits if current.get(c))
                cut.update({c: 0.0 for c in closing})
                if cut:
                    d2 = review({**current, **cut}, current, equity, 0.0, cycle_id=cycle_id, limits=limits)    # the hedge's weights do not age; everything else stays where it is
                    if d2.approved:
                        d = d2 if age > limits.max_data_age_h else RiskDecision(True, d2.targets, reason=orig_reason, notes=list(d2.notes), cycle_id=d2.cycle_id)
                        prefix = "targets are stale" if age > limits.max_data_age_h else f"held ({orig_reason})"
                        if HEDGE_COIN in cut:
                            hedge_only = True
                            rec["notes"].append(f"{prefix}: cut the hedge after the move and left the sleeve alone")
                        if closing:
                            exited = True
                            rec["notes"].append(f"{prefix}: closed {','.join(closing)}, which were due out, and left the rest alone")

        if net and spot_w and d.approved and not why:
            d = RiskDecision(True, {**d.targets, HEDGE_COIN: d.targets.get(HEDGE_COIN, 0.0) - spot_w}, d.reason, list(d.notes), d.cycle_id)
        rec.update({"approved": d.approved, "reason": d.reason, "risk_notes": list(d.notes), "flatten": bool(why)})
        if d.approved:
            gate.net_spot = net
            try:
                gate.spot_qty = spot.holding()              # the spot the hedge's short is set against, as the orders go
            except Exception:                               # unknown: the hedge's sells are then not counted as reductions
                gate.spot_qty = None
            entered = getattr(venue, "on_execute", None)
            if only is None and callable(entered):
                entered()
            res = ex.execute(d, equity, pos, mids)
            rec.update({"orders": res["orders"], "fills": res["fills"], "skipped": res["skipped"], "failed": res["failed"], "slippage_bp": slippage_bp(res["fills"], res["orders"])})
            g = res.get("gate") or {}
            rec["gate"] = g
            if g.get("blocked"):
                rec["notes"].append(f"order gate blocked {len(g['blocked'])}: " + "; ".join(f"{c} ({r.split(': ', 1)[-1][:80]})" for c, r in sorted(g["blocked"].items()))[:400])
            if px_val > 0:
                sleeve_now = 0.0 if why else float(targets["binance_sleeve_perps"].get(HEDGE_COIN, 0.0)) * equity / px_val
                short_now = max(sleeve_now - venue.account()[1].get(HEDGE_COIN, 0.0), 0.0)     # the hedge's part of the short. The carry sleeve's own HYPE short backs no spot
                excess = spot.holding() - max(wanted_frac * equity / px_val, short_now)      # the sale can only follow the short
                if (only is None or why) and excess * px_val > max(BAND * equity, MIN_NOTIONAL if not why else 0.0):
                    ok, err = spot.trade(-1, excess, px_val, _cloid(cycle_id, HEDGE_COIN, "spot-sell"))
                    rec["spot_orders"].append({"side": -1, "qty": excess, "ok": ok, "error": err})
        held_after = venue.account()[1]
        spot_after = spot.holding() if px_val > 0 else 0.0
        gap = hedge_gap(targets, spot_after, held_after.get(HEDGE_COIN, 0.0), px_val, equity) if px_val > 0 else 0.0
        rec["hedge_gap"] = round(gap, 5)
        rec["hedge_sleeve"] = px_val <= 0 or has_hedge_sleeve(targets, spot_after, px_val, max(BAND * equity, planner_min(venue)))
        if net and px_val > 0 and equity > 0:               # the spot leg's state, as the exchange now holds it
            sleeve_q = 0.0 if why else float(targets["binance_sleeve_perps"].get(HEDGE_COIN, 0.0)) * equity / px_val
            s_q, h_q = spot.holding(), max(sleeve_q - held_after.get(HEDGE_COIN, 0.0), 0.0)
            state_ = hedge_state(s_q, h_q, wanted_frac * equity / px_val, px_val, max(BAND * equity, planner_min(venue)))
            rec["hedge"] = {"state": state_, "spot": round(s_q, 6), "short": round(h_q, 6), "target": round(wanted_frac * equity / px_val, 6)}
            if state_ == "naked":
                rec["notes"].append(f"NAKED HEDGE SHORT: {h_q:.4f} HYPE short against {s_q:.4f} spot; the next pass cuts it to the spot")
        floor = planner_min(venue)                          # dust under the venue's minimum (SPX, $0.37) cannot be closed and is not a failed flatten
        left = sorted(c for c, q in held_after.items() if q and (not mids.get(c) or abs(q) * float(mids[c]) >= floor)) if why and d.approved else []
        if left:                                            # a venue skip is not a failed order, so "flattened" alone would read as flat
            rec["flatten_left"] = left
            rec["notes"].append(f"FLATTEN INCOMPLETE: {','.join(left)} still held after the flatten (" +
                                "; ".join(f"{c}: {str((rec.get('skipped') or {}).get(c) or 'no fill')[:80]}" for c in left[:6]) + ")")
        if abs(gap) >= HEDGE_GAP_ALERT and not why and rec["hedge_sleeve"]:
            rec["notes"].append(f"HEDGE GAP: {gap:+.2%} of equity unhedged")
        rec["status"] = "flattened" if why else ("resized" if hedge_only else ("exited" if exited or (only is not None and d.approved) else ("traded" if d.approved else "held")))
        if left:                                            # any venue: a flatten that left positions open is not "flattened"
            rec["status"], rec["unclosed"] = "flatten_incomplete", len(left)
        if fault and not why:
            rec["status"] = "error"
    except Exception as e:                                  # ccxt and requests raise many types
        rec["status"] = "error"
        rec["notes"].append(f"cycle stopped part way: {type(e).__name__}: {str(e)[:200]}. Retried next hour")
        if why:                                             # a flatten that stopped part way (DST seed 18: a 429 after some closes) names what
            try:                                            # may still be open: the read after the closes if it came back, else the pass's start
                floor = planner_min(venue)                  # (overstating is safe). The FLATTEN file / the trip stays, so the next pass closes again
            except Exception:
                floor = 0.0
            held = pos if held_after is None else held_after
            left = sorted(c for c, q in held.items() if q and (not mids.get(c) or abs(q) * float(mids[c]) >= floor))
            if left:
                rec.update(status="flatten_incomplete", flatten_left=left, unclosed=len(left))
                rec["notes"].append(f"FLATTEN INCOMPLETE: {','.join(left)} may still be held (the pass stopped part way)")
    try:
        _append_journal(state / "journal.jsonl", rec)
    except OSError as e:                                    # R-016: a flatten's closes have gone and its result is returned; any other cycle
        if not why:                                         # fails as before
            raise
        rec["notes"].append(f"journal not written ({type(e).__name__})")
    return rec


def _append_journal(path: Path, rec: dict) -> None:
    """DST-5: newline-guarded JSONL append preserving native line endings (so amend_journal and existing readers keep
    consistent EOLs while a torn trailing line from a mid-write crash never joins with the next record)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    from . import inflight
    eol = os.linesep.encode("ascii")
    with open(path, "ab") as f:
        pre = inflight.look(os.fstat(f.fileno()))
        data = (eol if pre[2] > 0 and inflight.torn_tail(path, pre) else b"") + json.dumps(dict(rec), default=str).encode("utf-8") + eol
        f.write(data)
        f.flush()
    inflight.whole_tail(path, pre, data)                    # the next line's torn-tail check then reads nothing back


def _reduces(target: float, current: float) -> bool:
    """A move from current to target that only takes exposure off: smaller, and never past zero to the other side."""
    return abs(target) < abs(current) and target * current >= 0


def build(testnet: bool, state: Path) -> Tuple[Venue, object]:
    if testnet:
        v = HyperliquidTestnetVenue()
        return v, TestnetSpot(v)
    return PaperVenue(state, mainnet_mids, equity=PAPER_EQUITY), PaperSpot(state)


def watch(venue: Venue, spot, state: Path, now: pd.Timestamp, max_dd: Optional[float] = None, max_day: Optional[float] = None) -> Tuple[Optional[str], float]:
    """The hourly look. A reason to run a cycle now, if any, and HYPE's price. Limits are checked here too, or a fall between daily cycles goes unseen."""
    from . import oms_switches as sw
    px = venue.mids().get(HEDGE_COIN)
    if not px and not sw.FLATTEN_WITHOUT_HYPE:
        return None, 0.0
    px_val = float(px) if px else 0.0
    perp_equity, pos = venue.account()
    flat_flag = (state / "FLATTEN").exists()
    has_pos = bool(pos or spot.holding() > 0)
    try:
        st = _load(state / "risk.json")
        if not st and not has_pos:
            return None, px_val                             # nothing held and never run: the schedule decides
        if not px and spot.holding() > 0:
            why = st.get("tripped")
        else:
            why = confirmed_halt(venue, spot, px_val, st, str(now.date()), max_dd=max_dd, max_day=max_day, at=now)
            try:
                _save(state / "risk.json", st)
            except OSError:                                 # R-016 (a full disk): a trip is acted on from memory; _save keeps it in this
                if not why:                                 # process (_TRIP_UNSAVED) so a flat book stays flat; anything else raises as before
                    raise
    except Exception:                                       # FLATTEN can never be blocked by a risk-math or risk-file exception
        if flat_flag and has_pos:
            return "operator flatten", px_val
        raise
    if (why or flat_flag) and has_pos:
        return why or "operator flatten", px_val
    ref_val = _pos_baseline(st.get("hedge_ref"))
    if px and ref_val is not None and spot.holding() > 0 and abs(px_val / ref_val - 1) >= RESIZE_MOVE:
        return f"{MOVE_PREFIX} {px_val / ref_val - 1:+.0%} from its reference", px_val
    return None, px_val


def due(state: Path, now: pd.Timestamp) -> bool:
    """Counts from the last cycle that did its job, so a held or failed one is tried again next hour rather than a day later."""
    last = _load(state / "last_run.json").get("last_traded")
    return not last or now - pd.Timestamp(last) >= pd.Timedelta(hours=RUN_EVERY_H)


def did_its_job(rec: dict) -> bool:
    """Traded in full. A gate that failed (rec["gate"]["error"]: its record could not be written) let only reductions go, and an
    opening held back at the margin ceiling (MARGIN_SKIP) or for want of a fresh price (STALE_SKIP) leaves the book short: neither is the day's trade, so the next hour tries again.
    The hedge gap counts unless the pass had no hedge sleeve (rec["hedge_sleeve"] False, has_hedge_sleeve); a record without the key keeps it."""
    held_back = any(isinstance(f, dict) and str(f.get("error") or "").startswith((MARGIN_SKIP, STALE_SKIP)) for f in rec.get("fills") or [])
    gap_ok = rec.get("hedge_sleeve") is False or abs(rec.get("hedge_gap") or 0.0) < HEDGE_GAP_ALERT
    return rec["status"] == "traded" and not rec.get("failed") and not held_back and gap_ok and not (rec.get("gate") or {}).get("error")


def flat_targets(now: pd.Timestamp) -> dict:
    """All a flatten needs. Getting out must not depend on a file that may be missing or damaged."""
    return {"as_of": str(now.date()), "binance_sleeve_perps": {}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}


def run(testnet: bool = False, state: Optional[Path] = None, now: Optional[pd.Timestamp] = None, force: bool = False, limits_only: bool = False) -> dict:
    """limits_only: act on a limit or a big move but leave the daily trade alone. Run before scoring, so a slow or hung score cannot delay
    the limits, and so the day's trade still goes out afterwards on the fresh targets."""
    state = Path(state or (STATE / ("testnet" if testnet else "paper")))
    state.mkdir(parents=True, exist_ok=True)
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    venue, spot = build(testnet, state)
    trigger, px = watch(venue, spot, state, now)
    _save(state / "last_watch.json", {"ran": now.isoformat()})
    from ..fund import close_timing
    at_close = close_timing.on()                            # audit S02, owner's switch: the day's trade is a new as_of, not 20 h since the last
    if at_close:
        last = _load(state / "last_run.json")
        try:
            fresh = read_targets()
        except (OSError, ValueError):                       # no file: as before, only a trigger or force can act
            fresh = None
        scheduled = not limits_only and fresh is not None and str(fresh.get("as_of")) != str(close_timing.traded_as_of(last, fresh.get("as_of")))
    else:
        scheduled = not limits_only and due(state, now)
    if not (force or trigger or scheduled):
        return {"status": "watched"}
    moved = bool(trigger and trigger.startswith(MOVE_PREFIX))
    flat = False
    try:
        targets = read_targets()
    except (OSError, ValueError) as e:                      # JSONDecodeError is a ValueError
        if moved or not trigger:
            return {"status": "no_targets", "reason": f"{type(e).__name__}: {str(e)[:200]}"}
        targets, flat = flat_targets(now), True
    rec = cycle(venue, spot, targets, state, now, resize=moved, tag="-limit" if limits_only else "")
    rec["trigger"] = trigger or ("forced" if force else ("new targets" if scheduled and at_close else "schedule"))
    st = _load(state / "risk.json")
    if px and not rec.get("failed") and (rec["status"] in ("traded", "resized", "flattened")):      # a resize that did not happen must keep firing
        st["hedge_ref"] = px
    _save(state / "risk.json", st)
    last = _load(state / "last_run.json")
    _save(state / "last_run.json", {"ran": now.isoformat(), "status": rec["status"], "trigger": rec["trigger"], "hedge_gap": rec.get("hedge_gap"), "failed": rec.get("failed", 0),
                                    "last_traded": now.isoformat() if did_its_job(rec) and not limits_only else last.get("last_traded"),
                                    **({"as_of_traded": targets.get("as_of") if did_its_job(rec) and not limits_only and not flat else close_timing.traded_as_of(last, targets.get("as_of"))}
                                       if at_close else {})})
    return rec


def hourly(limits_only: bool = False) -> dict:
    """The hour's call for the scheduler. Paper, plus the testnet if switched on. A fault on one venue must not stop the other's limits."""
    out, faults = {}, []
    for name, testnet in [("paper", False)] + ([("testnet", True)] if os.environ.get("APEX_HL_CORE_TESTNET") == "1" else []):
        try:
            r = run(testnet, limits_only=limits_only)
            out[name] = {x: r.get(x) for x in ("status", "trigger", "failed", "equity", "hedge_gap")}
        except Exception as e:                              # ccxt and requests raise many types
            faults.append(f"{name}: {type(e).__name__}: {str(e)[:200]}")
    if faults:
        raise RuntimeError(f"{'; '.join(faults)}. Finished: {json.dumps(out, default=str)}")
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description="hl_core executor. Paper unless --testnet. There is no mainnet option.")
    a.add_argument("--testnet", action="store_true")
    a.add_argument("--force", action="store_true", help="trade now, even if it traded within the last 20 hours")
    x = a.parse_args()
    r = run(x.testnet, force=x.force)
    print(json.dumps({k: v for k, v in r.items() if k not in ("orders", "fills")}, indent=1, default=str))
    print("orders", len(r.get("orders", [])), "failed", r.get("failed", 0))
