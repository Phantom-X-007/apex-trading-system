"""The Executioner and its venues.

The Executioner turns an approved RiskDecision into orders from the venue's ACTUAL positions, so a crash or partial
fill is corrected by the next cycle rather than compounded. Reductions go first so they free margin. Client order
ids are deterministic per cycle, so a retry cannot double-send on a venue that enforces them.

Venues: PaperVenue, and HyperliquidTestnetVenue, which refuses to run on anything but the testnet. There is no
mainnet venue in this codebase. Going live would be a new class, added only after a book passes the gates.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

import requests

from .risk import RiskDecision

HL_TESTNET_API = "https://api.hyperliquid-testnet.xyz"
TESTNET_MARK = "hyperliquid-testnet"


def is_testnet_url(url) -> bool:
    """Accept only the testnet HTTPS API origin, never a substring or lookalike host."""
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return False
    try:
        u = urlsplit(url)
        return (u.scheme == "https" and u.hostname == "api.hyperliquid-testnet.xyz"
                and u.port in (None, 443) and u.username is None and u.password is None
                and u.path in ("", "/") and not u.query and not u.fragment)
    except ValueError:
        return False


TAKER_BP, SLIP_BP = 4.5, 2.0
# ccxt sends a Hyperliquid "market" order as an IOC limit 5 % from the price unless told otherwise. One sweep of a thin book there
# could cost more than a year's edge. Measured costs run 5 to 8 bp, so 0.5 % is wide enough to fill and narrow enough to bound a bad one.
# What does not fill is left to the next cycle, which works from actual positions.
MAX_SLIPPAGE = "0.005"
# ccxt's hyperliquid signs and sends actions of its own on first use: a "setReferrer" when markets load and a builder-fee approval before the
# first order (which then adds a fee to every order). Neither is ours to sign. These options stop both.
CCXT_QUIET = {"builderFee": False, "refSet": True}
# The IOC limit price ccxt sends for a "market" order is the mid moved MAX_SLIPPAGE against us, rounded to the tick. An opening order whose
# price would sit further than this from the decision mid is not sent: 50 bp of slippage, plus tick rounding (about 3 bp at PUMP's 0.0035).
PRICE_BAND_BP = 100.0


def sent_price(ex, sym: str, mid: float, side: int, slippage: str = MAX_SLIPPAGE) -> float:
    """The limit price ccxt's hyperliquid computes for a market order sent at mid: the mid to the tick, moved by the slippage, to the tick again."""
    px = float(ex.price_to_precision(sym, mid))
    return float(ex.price_to_precision(sym, px * (1 + (1 if side > 0 else -1) * float(slippage))))


def price_band_breach(mid, price, band_bp: float = PRICE_BAND_BP) -> Optional[str]:
    """Why an order at this limit price must not go, or None. A price or mid that is not a finite positive number is a breach."""
    try:
        m, p = float(mid), float(price)
    except (TypeError, ValueError):
        return f"price band: price {price!r} or mid {mid!r} is not a number"
    if not (math.isfinite(m) and math.isfinite(p) and m > 0 and p > 0):
        return f"price band: price {price!r} or mid {mid!r} is not a finite positive number"
    bp = abs(p / m - 1) * 1e4
    return f"price band: limit {p:g} is {bp:.0f} bp from the mid {m:g}, over {band_bp:.0f} bp" if bp > band_bp + 1e-9 else None
PLAIN_MODES = frozenset({"default", "disabled"})    # Hyperliquid's userAbstraction answers with separate perp and spot wallets
TESTNET_MODES = PLAIN_MODES | {"unifiedAccount"}  # unified measured on the testnet account 2026-11-17 (stack_testnet.account_value); mainnet stays plain only


@dataclass(frozen=True)
class Order:
    coin: str
    side: int                # +1 buy, -1 sell
    qty: float
    reduce_only: bool
    mid: float
    cloid: str


@dataclass
class Fill:
    coin: str
    ok: bool
    filled_qty: Optional[float] = None    # None: the venue did not say; the next cycle reconciles from positions
    avg_px: Optional[float] = None
    error: str = ""


# An order the venue cannot take because it is under the venue's minimum order value. It is not sent and not a failure: the Executioner
# reports it under "skipped" and counts it apart (venue_skipped), and the order gate does not count it as sent. A Fill with this error is not ok.
VENUE_SKIP = "skipped: under venue minimum"
# An order not sent because nothing rests on the venue's book inside the price it may pay (a thin testnet book). Sending it could only be
# rejected, so it is skipped and tried again next cycle: not a failure of the system, and counted with the venue skips.
BOOK_SKIP = "skipped: nothing to trade against"
# An opening order the venue refuses because the position would pass its size limit at the leverage set for that market (the testnet's
# tiers are small: about $10,000 at 10x, met at gear 5 on 2026-11-17). The testnet copy steps that market's leverage down and the order goes
# again next cycle. Counted with the venue skips.
TIER_SKIP = "skipped: at the venue's size limit for this leverage"


def is_venue_skip(f) -> bool:
    err = f.get("error") if isinstance(f, dict) else getattr(f, "error", "")
    return isinstance(err, str) and err.startswith((VENUE_SKIP, BOOK_SKIP, TIER_SKIP))


class Venue(ABC):
    name = "venue"

    @abstractmethod
    def account(self) -> Tuple[float, Dict[str, float]]:
        """(equity, signed quantity per coin)"""

    @abstractmethod
    def mids(self) -> Dict[str, float]: ...

    @abstractmethod
    def tradable(self) -> Set[str]: ...

    @abstractmethod
    def submit(self, order: Order) -> Fill: ...

    def refresh(self) -> None:
        """Forget any prices kept for this cycle, so the next read is a new one. A venue that reads every time has nothing to forget."""


class PaperVenue(Venue):
    """Simulated fills at the mid plus taker and slippage, in its own state file. Funding is not charged: the paper
    book in state/crypto_book remains the evidence; this venue exercises the desk's plumbing."""
    name = "paper"

    def __init__(self, state_dir: Path, mids_fn: Callable[[], Dict[str, float]], equity: float = 100_000.0,
                 cost_bp: float = TAKER_BP + SLIP_BP):
        self.path = Path(state_dir) / "paper_venue.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._mids_fn, self.cost_bp = mids_fn, cost_bp
        self._m: Optional[Dict[str, float]] = None
        self.s = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"equity": equity, "qty": {}, "px": {}}

    def mids(self):
        if self._m is None:
            self._m = dict(self._mids_fn())
        return self._m

    def tradable(self):
        return set(self.mids())

    def refresh(self):
        self._m = None

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def account(self):
        m = self.mids()
        for c, q in self.s["qty"].items():
            if c in m and c in self.s["px"]:
                self.s["equity"] += q * (m[c] - self.s["px"][c])
        self.s["px"].update(m)
        self._save()
        return self.s["equity"], {c: q for c, q in self.s["qty"].items() if q}

    def submit(self, o: Order) -> Fill:
        px = self.mids().get(o.coin)
        if not px:
            return Fill(o.coin, False, error="no price")
        cur = self.s["qty"].get(o.coin, 0.0)
        qty = min(o.qty, abs(cur)) if o.reduce_only else o.qty
        self.s["qty"][o.coin] = cur + o.side * qty
        if abs(self.s["qty"][o.coin]) < 1e-12:
            del self.s["qty"][o.coin]
        self.s["equity"] -= qty * px * self.cost_bp * 1e-4
        self.s["px"][o.coin] = px
        self._save()
        return Fill(o.coin, True, qty, px)


def _symbol(coin: str) -> str:
    return f"{coin}/USDC:USDC"


class HyperliquidTestnetVenue(Venue):
    """Hyperliquid testnet through ccxt. Needs HL_TESTNET_ADDRESS and HL_TESTNET_KEY: use a testnet-only API wallet,
    never a key that controls real funds."""
    name = "hyperliquid-testnet"

    def __init__(self, exchange=None, env: Mapping[str, str] = os.environ, post: Callable = requests.post):
        self._post = post
        if exchange is None:
            addr, key = env.get("HL_TESTNET_ADDRESS", "").strip(), env.get("HL_TESTNET_KEY", "").strip()
            if not addr or not key:
                raise RuntimeError("set HL_TESTNET_ADDRESS and HL_TESTNET_KEY to use the Hyperliquid testnet venue")
            import ccxt
            exchange = ccxt.hyperliquid({"walletAddress": addr, "privateKey": key, "options": dict(CCXT_QUIET)})
            exchange.set_sandbox_mode(True)
        self.ex = exchange
        self._require_testnet()
        self.mode = self._require_plain_account()
        self.ex.load_markets()

    def _require_plain_account(self) -> Optional[str]:
        """The account's margin mode, read from the venue, and only a plain one is accepted. Under a unified account ccxt's fetch_balance
        quietly returns the spot wallet, and the hedge's spot leg is then counted twice, so equity and every order would be about double.
        How portfolio margin reports equity has not been seen on an account. Any mode but a plain one, or no answer, refuses to start."""
        addr = str(getattr(self.ex, "walletAddress", "") or "").strip()
        if not addr:
            if hasattr(self.ex, "walletAddress"):
                raise RuntimeError("refusing to start: no wallet address to read the account's margin mode")
            return None                                       # a stand-in exchange with no account, as in tests
        try:
            r = self._post(HL_TESTNET_API + "/info", json={"type": "userAbstraction", "user": addr}, timeout=15)
            r.raise_for_status()
            mode = str(r.json()).strip('"')
        except Exception as e:                                # requests and JSON raise many types; no answer is no start
            raise RuntimeError(f"refusing to start: could not read the account's margin mode ({type(e).__name__})") from e
        if mode not in TESTNET_MODES:
            raise RuntimeError(f"refusing to start: account mode {mode!r}. Equity is only read correctly in {sorted(TESTNET_MODES)}; "
                               "measure how this mode reports equity on a testnet account before allowing it")
        if mode not in PLAIN_MODES:
            self.unified = True                                # account() below must not be used: ccxt would read one wallet only
            return mode
        if isinstance(getattr(self.ex, "options", None), dict):
            self.ex.options["enableUnifiedMargin"] = False     # read the perp account, as checked above, and never guess again
        return mode

    def _require_testnet(self):
        urls = self.ex.urls.get("api", {})
        vals = urls.values() if isinstance(urls, dict) else [urls]
        if not vals or not all(is_testnet_url(u) for u in vals):
            raise RuntimeError("refusing to start: exchange is not pointed at the Hyperliquid testnet")

    def tradable(self):
        return {m["base"] for m in self.ex.markets.values() if m.get("swap") and m.get("quote") == "USDC" and m.get("active", True)}

    def mids(self):
        r = self._post(HL_TESTNET_API + "/info", json={"type": "allMids"}, timeout=15)
        r.raise_for_status()
        return {k: float(v) for k, v in r.json().items() if not k.startswith("@")}

    def account(self):
        self._require_testnet()
        if getattr(self, "unified", False):
            raise RuntimeError("unified account: read equity with apex.live.stack_testnet.account_value, not ccxt's balance")
        bal = self.ex.fetch_balance()
        equity = float(bal.get("USDC", {}).get("total") or bal.get("total", {}).get("USDC") or 0.0)
        pos = {}
        for p in self.ex.fetch_positions():
            n = float(p.get("contracts") or 0.0)
            if n:
                pos[p["symbol"].split("/")[0]] = n if p.get("side") == "long" else -n
        return equity, pos

    def submit(self, o: Order) -> Fill:
        self._require_testnet()
        sym = _symbol(o.coin)
        try:
            amount = float(self.ex.amount_to_precision(sym, o.qty))
            if amount <= 0:
                return Fill(o.coin, False, error="quantity rounds to zero")
            price = float(self.ex.price_to_precision(sym, o.mid))
            band = None if o.reduce_only else price_band_breach(o.mid, sent_price(self.ex, sym, o.mid, o.side))
            if band:
                return Fill(o.coin, False, error=band)
            r = self.ex.create_order(sym, "market", "buy" if o.side > 0 else "sell", amount, price,
                                     {"reduceOnly": o.reduce_only, "clientOrderId": o.cloid, "slippage": MAX_SLIPPAGE})
        except Exception as e:                                # ccxt raises many types; none may stop the other orders
            return Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")
        return Fill(o.coin, True, r.get("filled"), r.get("average"))


def _cloid(cycle_id: str, coin: str, leg: str) -> str:
    return "0x" + hashlib.sha256(f"{cycle_id}|{coin}|{leg}".encode()).hexdigest()[:32]


@dataclass
class Plan:
    orders: List[Order] = field(default_factory=list)
    skipped: Dict[str, str] = field(default_factory=dict)


MAX_SLICES = 5
SLICE_PAUSE_S = 12.0


def slices(o: Order, slice_usd: Optional[float], max_slices: int = MAX_SLICES) -> List[Order]:
    """Split one order into equal children no larger than slice_usd, as PLUG X INTA's TWAP engine does (services/svc-trade/src/algo/twap-engine.ts),
    at most max_slices of them. Each child has its own order id, fixed by the parent's, so a retry of the cycle cannot double-send a slice."""
    usd = o.qty * o.mid
    if not slice_usd or slice_usd <= 0 or usd <= slice_usd:
        return [o]
    n = min(max_slices, int(math.ceil(usd / slice_usd)))
    return [Order(o.coin, o.side, o.qty / n, o.reduce_only, o.mid, "0x" + hashlib.sha256(f"{o.cloid}|{k}".encode()).hexdigest()[:32]) for k in range(n)]


class Executioner:
    """slice_usd: orders larger than this go out as up to MAX_SLICES children, SLICE_PAUSE_S apart, each priced from a fresh mid. Off when None.
    One sweep of the book is what bounds capacity today (apex/hl_capacity.py); slicing lets the book refill between children."""

    def __init__(self, venue: Venue, band: float = 0.002, min_notional: float = 10.0, max_order_frac: float = 0.5,
                 slice_usd: Optional[float] = None, pause: Optional[Callable[[float], None]] = None, gate=None):
        """gate: an apex.live.order_gate.OrderGate, which may only remove planned orders. Should it fail, only reductions go."""
        self.venue, self.band, self.min_notional, self.max_order_frac = venue, band, min_notional, max_order_frac
        self.slice_usd, self.gate = slice_usd, gate
        if pause is None:
            import time
            pause = time.sleep
        self.pause = pause

    def plan(self, d: RiskDecision, equity: float, pos: Dict[str, float], mids: Dict[str, float], tradable: Set[str]) -> Plan:
        if not isinstance(d, RiskDecision) or not d.approved:
            raise PermissionError("the Executioner only acts on an approved RiskDecision")
        plan = Plan()
        for c in sorted(set(d.targets) | set(pos)):
            px, cur, w = mids.get(c), pos.get(c, 0.0), d.targets.get(c, 0.0)
            if c not in tradable:
                plan.skipped[c] = "not listed on this venue"
                continue
            if not px or not math.isfinite(px) or px <= 0:
                plan.skipped[c] = "no price"
                continue
            tgt = w * equity / px
            closing = tgt == 0.0 and cur != 0.0
            if abs(tgt - cur) * px <= self.band * equity and not closing:   # <= so that "at target" is never an order
                continue
            if cur * tgt < 0:                                 # flip: close first, then open the other side
                plan.orders.append(Order(c, 1 if cur < 0 else -1, abs(cur), True, px, _cloid(d.cycle_id, c, "close")))
                self._open(plan, d, c, tgt, px, equity, "open")
            elif abs(tgt) < abs(cur):
                plan.orders.append(Order(c, 1 if cur < 0 else -1, abs(cur) - abs(tgt), True, px, _cloid(d.cycle_id, c, "reduce")))
            else:
                self._open(plan, d, c, tgt - cur, px, equity, "add")
        plan.orders.sort(key=lambda o: not o.reduce_only)     # reductions first
        return plan

    def _open(self, plan: Plan, d: RiskDecision, c: str, dq: float, px: float, equity: float, leg: str):
        q = abs(dq)
        if q * px > self.max_order_frac * equity:
            q = self.max_order_frac * equity / px
            plan.skipped[f"{c}:clip"] = f"order clipped to {self.max_order_frac:.0%} of equity"
        if q * px < self.min_notional:
            plan.skipped[c] = f"below venue minimum {self.min_notional:g}"
            return
        plan.orders.append(Order(c, 1 if dq > 0 else -1, q, False, px, _cloid(d.cycle_id, c, leg)))

    def _venue_checked(self, plan: Plan, pos: Dict[str, float]) -> Tuple[Optional[Dict[str, str]], Dict[str, str]]:
        """Asks a venue with a minimum order value (one with venue_order, the testnet copy) about each planned order before the gate sees it.
        The venue may drop an order it cannot take, or raise a reduce-only order's size up to its minimum, never past closing the position.
        Anything else it returns is ignored and the planned order kept. (None, {}) for a venue without the hook: the plan is untouched."""
        check = getattr(self.venue, "venue_order", None)
        if not callable(check):
            return None, {}
        skipped, adjusted, kept = {}, {}, []
        for o in plan.orders:
            try:
                new, why = check(o, pos)
            except Exception:                                   # a fault in the check sends the order as planned; submit checks again
                new, why = o, ""
            if new is None:
                skipped[o.coin] = why if isinstance(why, str) and why.startswith(VENUE_SKIP) else VENUE_SKIP
                continue
            held = abs(float(pos.get(o.coin, 0.0)))
            if new != o:
                same = (new.coin, new.side, new.reduce_only, new.mid, new.cloid) == (o.coin, o.side, o.reduce_only, o.mid, o.cloid)
                if (same and o.reduce_only and math.isfinite(new.qty) and o.qty < new.qty <= held * (1 + 1e-9)):
                    adjusted[o.coin] = why
                else:                                           # an opening order never grows; a reduction never passes the position
                    new = o
            kept.append(new)
        plan.orders = kept
        plan.skipped.update(skipped)
        return skipped, adjusted

    def execute(self, d: RiskDecision, equity: float, pos: Dict[str, float], mids: Dict[str, float]) -> dict:
        plan = self.plan(d, equity, pos, mids, self.venue.tradable())
        venue_skipped, adjusted = self._venue_checked(plan, pos)
        gate = None
        if self.gate is not None:
            original = tuple(plan.orders)
            try:
                counts = ({o.cloid: len(slices(o, self.slice_usd)) for o in original}
                          if self.slice_usd else None)
                options = {"submission_counts": counts} if counts is not None else {}
                if venue_skipped and hasattr(self.gate, "venue_skipped"):
                    self.gate.venue_skipped = dict(venue_skipped)  # ticketed as SKIP lines, never counted as sent
                allowed, blocked, gate = self.gate.check(list(original), d, equity, pos, **options)
                # Select from the immutable original plan: no duplicates, injected orders or reordering.
                allowed = [o for o in original if o in allowed]
            except Exception as e:                                          # any fault in the gate: reductions only
                allowed = [o for o in original if o.reduce_only]
                blocked = {o.coin: f"order gate failed ({type(e).__name__}: {str(e)[:120]}), so reductions only" for o in original if not o.reduce_only}
                gate = {"error": f"{type(e).__name__}: {str(e)[:200]}", "blocked": blocked}
            plan.skipped.update(blocked)
            plan.orders = allowed
        sent, fills = [], []
        for parent in plan.orders:
            kids = slices(parent, self.slice_usd)
            for k, o in enumerate(kids):
                if k:
                    self.pause(SLICE_PAUSE_S)
                    self.venue.refresh()
                    fresh = self.venue.mids().get(o.coin)
                    if fresh and math.isfinite(fresh) and fresh > 0:
                        o = Order(o.coin, o.side, o.qty, o.reduce_only, fresh, o.cloid)
                sent.append(o)
                fills.append(self.venue.submit(o))
        late = [(o, f) for o, f in zip(sent, fills) if not f.ok and is_venue_skip(f)]     # skipped by the venue at submit, after the gate
        for o, f in late:
            plan.skipped[o.coin] = f.error
        out = {"orders": [asdict(o) for o in sent], "fills": [asdict(f) for f in fills], "skipped": plan.skipped,
               "failed": sum(not f.ok and not is_venue_skip(f) for f in fills), "sliced": len(sent) - len(plan.orders)}
        if venue_skipped is not None or late:
            out["venue_skipped"] = len(venue_skipped or {}) + len(late)
            out["venue_adjusted"] = adjusted
        if late and self.gate is not None and callable(getattr(self.gate, "release", None)):
            try:
                self.gate.release(len(late))                    # not sent, so not in the day's count
            except Exception:                                   # an overcount is the safe side
                pass
        if gate is not None:
            if "venue_skipped" in out:
                gate = {**gate, "venue_skipped": out["venue_skipped"], "venue_adjusted": adjusted}
            out["gate"] = gate
        return out
