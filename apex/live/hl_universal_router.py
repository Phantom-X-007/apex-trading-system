"""One disarmed-by-default order rail for every Hyperliquid-tradable strategy: native perps (BTC, kPEPE, ...) and HIP-3 builder markets
(xyz:TSLA, xyz:GOLD), plus the dual-gate engine the Binance/Bybit/OKX rail (cex_multi_venue_exec.py) is built on.

Not wired anywhere. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False and that
is literally true: registering a runner that uses it, and flipping the constant, is the owner's Lane B promotion. Until then it sends
nothing unless a caller injects a transport; the default transport answers DRY_RUN and opens no connection.

Strategies are not listed here. Each comes in as a StrategyPolicy row (its family, venues, notional and leverage caps, execution styles
and proof record), so the 67 active strategies and their 22 families share one path and one set of checks. A strategy with no row is
refused for openings.

State transitions of one intent (DualGateRail.execute):
  CHECK      format, always (venue, side, action, symbol, qty and price finite and > 0) -> INVALID
             gates, openings only (owner armed, proof gate, caps, quote, stop, margin)  -> BLOCKED
  IDEMPOTENT cloid already sent by this rail (registry rebuilt from the journal at start) -> DUPLICATE_SUPPRESSED
             venue already knows the cloid (lookup first)                                 -> ALREADY_AT_VENUE
             venue lookup failed: openings -> BLOCKED; reductions go on (reduce-only bounds them)
  JOURNAL    "submit" line written durably before the send; a failed write blocks openings, never reductions
  SEND       one submit, never repeated -> FILLED | PARTIAL | RESTING | REJECTED | DRY_RUN_DISARMED | UNKNOWN
             (UNKNOWN: an error or an answer that establishes nothing, settled by one lookup of the cloid, never by a resend)
  PROTECT    an opening that may hold exposure gets its exchange-side stop (reduce-only stop-market trigger); a stop the venue does
             not take unwinds the opening (cancel what rests, reduce-only flatten what filled) -> STOP_FAILED_UNWOUND
Invariants
  I1 an opening goes only when the owner armed this rail AND its strategy passed the proof gate AND every fail-closed check passed;
  I2 a risk reduction (reduce_only, REDUCE, HALT, FLATTEN) is never held by arming, proof, caps, quote age, margin or a journal fault.
     Only a malformed order or idempotency stops it, and it always goes out reduce-only, so it can never add exposure;
  I3 a cloid is never sent twice by this rail, nor sent at all once the venue knows it;
  I4 every opening that may hold exposure carries an exchange-side stop, or is unwound;
  I5 the journal is a sha256 hash chain: an edited, deleted or reordered line fails verify_journal, and a rail whose journal fails
     to verify sends reductions only.
Failure modes
  crash after the journal line, before the answer: the cloid is in the journal, so the restarted rail never sends it again and the
    venue lookup (reconcile) settles it. Disconnect or timeout: UNKNOWN; unwinds treat it as wholly filled (reduce-only bounds it).
  partial fill: stops and unwinds are sized from what the venue reported filled, the planned size when nothing was reported.
  stale or crossed book: openings refused when the quote, stamped on THIS machine's receipt clock, is older than max_quote_age_ms,
    stamped in the future, or bid >= ask. Exchange, receipt and PC clocks are never mixed (GROUND_TRUTH section 0).

Venue rules used (GROUND_TRUTH section 1.1): orders are IOC limits; an opening more than PRICE_BAND (1 %) from the mid is not sent
(desk/execution.py PRICE_BAND_BP); maker orders are ALO (post-only) and refused here when they would cross; real margin use stays at
or under MARGIN_MAX 0.80 (mainnet.MARGIN_MAX). Tick, lot and szDecimals are NOT applied here: the transport rounds with the venue's own
precision, as the rest of the order path does.

Money is Decimal end to end. A binary float is refused at the door, as are NaN, Inf, zero and negative sizes and prices.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, replace
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Protocol, Set, Tuple, Union

from ..fsutil import write_durable

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

VENUE_HL = "hyperliquid"
HL_ARMED_ENV = "APEX_HL_UNIVERSAL_LIVE_ARMED"     # only the exact value "1" arms; absent, "0", "true" or anything else is disarmed
KNOWN_VENUES = frozenset({VENUE_HL, "binance", "bybit", "okx"})
HIP3_DEXES = frozenset({"xyz"})                  # builder dexes the stack trades (exch_stops.DEXES); another dex is refused

BUY, SELL = "buy", "sell"
OPEN, REDUCE, HALT, FLATTEN = "OPEN", "REDUCE", "HALT", "FLATTEN"
ACTIONS = frozenset({OPEN, REDUCE, HALT, FLATTEN})
MAKER_ALO, TAKER_IOC = "maker_alo", "taker_ioc"
STYLES = frozenset({MAKER_ALO, TAKER_IOC})
PERP, SPOT = "perp", "spot"

DSR_MIN = Decimal("0.90")             # strictly above: portfolio.PORTFOLIO_GATES["dsr"], the live promotion bar
PBO_MAX = Decimal("0.50")             # at or below: benchmark_certifier pbo_max_bar
MARGIN_MAX = Decimal("0.80")          # mainnet.MARGIN_MAX; a rail may be set tighter, never looser
PRICE_BAND = Decimal("0.01")          # desk/execution.py PRICE_BAND_BP = 100
STOP_MAX_DIST = Decimal("0.50")       # exch_stops.PCT_MAX: a stop farther than this from the price is not a stop
EXIT_SLIPPAGE = Decimal("0.005")      # risk_guardrails.DEFAULT_EXIT_SLIPPAGE, the band a flatten is priced through
LEVERAGE_CEILING = Decimal("10")      # APEX's own ceiling for any policy row; not a venue figure
MAX_QUOTE_AGE_MS = 5_000
MAX_MARGIN_AGE_MS = 60_000
MAX_CLOCK_SKEW_MS = 1_000             # a quote or margin read stamped further than this in the future is refused
GENESIS = "0" * 64

INVALID, BLOCKED = "INVALID", "BLOCKED"
DUPLICATE_SUPPRESSED, ALREADY_AT_VENUE = "DUPLICATE_SUPPRESSED", "ALREADY_AT_VENUE"
FILLED, PARTIAL, RESTING, REJECTED, UNKNOWN = "FILLED", "PARTIAL", "RESTING", "REJECTED", "UNKNOWN"
DRY_RUN = "DRY_RUN_DISARMED"
STOP_FAILED_UNWOUND = "STOP_FAILED_UNWOUND"
_CANCELED = "CANCELED"                # an answer only: a cancel says nothing about fills unless it carries the filled size
_ANSWERS = {"filled": FILLED, "partially_filled": PARTIAL, "partial": PARTIAL, "resting": RESTING, "open": RESTING, "new": RESTING,
            "rejected": REJECTED, "canceled": _CANCELED, "cancelled": _CANCELED, "expired": _CANCELED, "dry_run": DRY_RUN}
SECRET_WORDS = ("secret", "key", "signature", "passphrase", "password", "token", "private", "mnemonic", "seed")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_HL_SYMBOL = re.compile(r"(?:([a-z][a-z0-9]{0,7}):)?[A-Za-z0-9]{1,24}")


# ------------------------------------------------------------------------------------------------ exact numbers
def dec(x: Any, name: str = "value") -> Decimal:
    """x as a finite Decimal. A float (binary, never a venue price), a bool, NaN, Inf or anything that is not a number raises ValueError."""
    if isinstance(x, (bool, float)) or not isinstance(x, (Decimal, int, str)):
        raise ValueError(f"{name}: a {type(x).__name__} is not accepted (Decimal or str)")
    try:
        d = Decimal(x.strip() if isinstance(x, str) else x)
    except InvalidOperation:
        raise ValueError(f"{name}: {x!r} is not a number") from None
    if not d.is_finite():
        raise ValueError(f"{name}: {x!r} is not finite")
    return d


def pos_dec(x: Any, name: str = "value") -> Decimal:
    d = dec(x, name)
    if d <= 0:
        raise ValueError(f"{name}: {x!r} is not above zero")
    return d


def _opt(x: Any) -> Optional[Decimal]:
    try:
        return pos_dec(x)
    except ValueError:
        return None


def _norm(d: Decimal) -> str:
    """One spelling per value: 1, 1.0 and 1.00 all give "1"."""
    return format(d.normalize(), "f")


def _opp(side: str) -> str:
    return SELL if side == BUY else BUY


# ------------------------------------------------------------------------------------------------ deterministic client ids
def price_bucket(price: Any, sig: int = 4) -> str:
    """The price cut down to `sig` significant figures, so a retry priced a hair differently is still the same order."""
    p = pos_dec(price, "price")
    return _norm(p.quantize(Decimal(1).scaleb(p.adjusted() - sig + 1), rounding=ROUND_FLOOR))


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(["apex.rail.v1", *parts], separators=(",", ":")).encode("utf-8")).hexdigest()


def _fmt_cloid(venue: str, h: str) -> str:
    """Hyperliquid takes a 128-bit hex cloid (0x + 32 hex). OKX takes at most 32 letters and digits, Binance and Bybit at most 36
    (their docs as known, not re-read here), so the CEX form is "ax" + 30 hex: 32 characters every one of them takes."""
    return "0x" + h[:32] if venue == VENUE_HL else "ax" + h[:30]


def derive_cloid(venue: str, strategy_id: str, symbol: str, side: str, qty: Any, price_bkt: str, nonce_bucket: str) -> str:
    """sha256 over (venue, strategy, symbol, side, qty, price bucket, nonce bucket): the same decision always has the same id."""
    return _fmt_cloid(venue, _digest(venue, strategy_id, symbol, side, _norm(pos_dec(qty, "qty")), str(price_bkt), str(nonce_bucket)))


def child_cloid(venue: str, parent: str, tag: str) -> str:
    """The id of an order that belongs to another (its stop): fixed by the parent's id and the tag."""
    return _fmt_cloid(venue, _digest(venue, parent, tag))


# ------------------------------------------------------------------------------------------------ contracts
class Transport(Protocol):
    """What a venue client must offer. submit answers {"status": filled | partially_filled | resting | rejected | canceled | dry_run,
    "filled_qty": Decimal or str}. lookup answers the same shape for an order the venue knows, None when it does not know the cloid,
    and raises when the venue cannot be asked. Money arrives as Decimal; the client rounds to the venue's own precision and units."""

    def lookup_order_by_cloid(self, venue: str, symbol: str, cloid: str) -> Optional[Mapping[str, Any]]: ...

    def submit(self, order: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def cancel_by_cloid(self, venue: str, symbol: str, cloid: str) -> Mapping[str, Any]: ...


class DryRunDisarmedTransport:
    """The default. Knows no order, answers every one dry_run, cancels nothing. No network, no keys, nothing kept."""

    def lookup_order_by_cloid(self, venue: str, symbol: str, cloid: str) -> Optional[Mapping[str, Any]]:
        return None

    def submit(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"status": "dry_run", "filled_qty": "0"}

    def cancel_by_cloid(self, venue: str, symbol: str, cloid: str) -> Mapping[str, Any]:
        return {"status": "dry_run"}


@dataclass(frozen=True)
class RailOrderIntent:
    """One order a strategy wants. qty is in base units (the transport turns it into the venue's unit and precision) and price is the
    order's limit. bid/ask are the book it was priced on, quote_recv_ms the time they reached THIS machine (not the exchange's stamp).
    nonce_bucket names the decision (cycle id, UTC hour, attempt): the same decision always gives the same cloid, so a retry is caught;
    a deliberate new order, a retry of a refused reduction included, takes a new bucket."""
    strategy_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    nonce_bucket: str
    action: str = OPEN
    reduce_only: bool = False
    leverage: Decimal = Decimal("1")
    stop_loss_trigger: Optional[Decimal] = None
    exec_style: str = TAKER_IOC
    market_type: str = PERP
    bid: Optional[Decimal] = None
    ask: Optional[Decimal] = None
    quote_recv_ms: Optional[int] = None
    venue: str = ""

    @property
    def risk_reducing(self) -> bool:
        return self.reduce_only is True or self.action in (REDUCE, HALT, FLATTEN)


@dataclass(frozen=True)
class HLUniversalOrderIntent(RailOrderIntent):
    venue: str = VENUE_HL


@dataclass(frozen=True)
class RailExecResult:
    status: str
    venue: str
    strategy_id: str
    symbol: str
    side: str
    qty: Optional[Decimal] = None
    cloid: str = ""
    risk_reducing: bool = False
    filled_qty: Optional[Decimal] = None
    reasons: Tuple[str, ...] = ()
    stop_cloid: str = ""
    unwind: Tuple["RailExecResult", ...] = ()
    journal_seq: Optional[int] = None

    @property
    def sent(self) -> bool:
        return self.status in (FILLED, PARTIAL, RESTING, REJECTED, UNKNOWN, STOP_FAILED_UNWOUND)

    @property
    def ok(self) -> bool:
        return self.status in (FILLED, PARTIAL, RESTING, DRY_RUN)

    def exposure(self) -> Decimal:
        """What this order may have put on the book: the reported fill; nothing when it never went or was refused with nothing filled;
        the whole order when the venue established nothing (an unwind of it is reduce-only, which bounds it)."""
        if self.status not in (FILLED, PARTIAL, RESTING, REJECTED, UNKNOWN) or self.qty is None:
            return Decimal(0)
        if self.filled_qty is not None:
            return self.filled_qty
        return Decimal(0) if self.status == REJECTED else self.qty


HLUniversalExecResult = RailExecResult


@dataclass(frozen=True)
class StrategyPolicy:
    """One strategy's row: where it may trade, its caps, and its proof. Malformed rows raise ValueError when built (fail closed)."""
    strategy_id: str
    family: str
    venues: FrozenSet[str]
    max_notional_usd: Decimal
    max_leverage: Decimal
    exec_styles: FrozenSet[str] = frozenset({TAKER_IOC})
    proof_gate_passed: bool = False
    dsr: Optional[Decimal] = None
    pbo: Optional[Decimal] = None
    forward_record_verified: bool = False

    def __post_init__(self) -> None:
        bad = [k for k, ok in (
            ("strategy_id", isinstance(self.strategy_id, str) and bool(_ID.fullmatch(self.strategy_id))),
            ("family", isinstance(self.family, str) and bool(self.family.strip())),
            ("venues", isinstance(self.venues, frozenset) and bool(self.venues) and self.venues <= KNOWN_VENUES),
            ("exec_styles", isinstance(self.exec_styles, frozenset) and bool(self.exec_styles) and self.exec_styles <= STYLES),
            ("max_notional_usd", _fin_pos(self.max_notional_usd)),
            ("max_leverage", _fin_pos(self.max_leverage) and self.max_leverage <= LEVERAGE_CEILING),
            ("dsr", self.dsr is None or (isinstance(self.dsr, Decimal) and self.dsr.is_finite())),
            ("pbo", self.pbo is None or (isinstance(self.pbo, Decimal) and self.pbo.is_finite())),
        ) if not ok]
        if bad:
            raise ValueError(f"strategy policy {self.strategy_id!r}: malformed {', '.join(bad)}")

    @property
    def proven(self) -> bool:
        """The proof gate: the owner's flag AND a verified forward record AND DSR above DSR_MIN AND PBO at or under PBO_MAX."""
        return (self.proof_gate_passed is True and self.forward_record_verified is True and self.dsr is not None and self.dsr > DSR_MIN
                and self.pbo is not None and Decimal(0) <= self.pbo <= PBO_MAX)


def _fin_pos(v: Any) -> bool:
    return isinstance(v, Decimal) and v.is_finite() and v > 0


def load_policies(rows: Iterable[Mapping[str, Any]]) -> Dict[str, StrategyPolicy]:
    """Policies from config rows. Read JSON with parse_float=Decimal: a float is refused. A repeated strategy_id is malformed."""
    out: Dict[str, StrategyPolicy] = {}
    for r in rows:
        p = StrategyPolicy(
            strategy_id=r.get("strategy_id"), family=r.get("family"), venues=frozenset(r.get("venues") or ()),
            max_notional_usd=dec(r.get("max_notional_usd"), "max_notional_usd"), max_leverage=dec(r.get("max_leverage"), "max_leverage"),
            exec_styles=frozenset(r.get("exec_styles") or (TAKER_IOC,)), proof_gate_passed=r.get("proof_gate_passed") is True,
            dsr=None if r.get("dsr") is None else dec(r["dsr"], "dsr"), pbo=None if r.get("pbo") is None else dec(r["pbo"], "pbo"),
            forward_record_verified=r.get("forward_record_verified") is True)
        if p.strategy_id in out:
            raise ValueError(f"strategy policy {p.strategy_id!r} appears twice")
        out[p.strategy_id] = p
    return out


@dataclass(frozen=True)
class MarginSnapshot:
    """A venue account read: equity and margin in use, in USD, stamped recv_ms on this machine's clock when it arrived."""
    equity_usd: Decimal
    used_margin_usd: Decimal
    recv_ms: int


# ------------------------------------------------------------------------------------------------ hash-chained journal
class JournalError(RuntimeError):
    """The journal does not verify, so nothing more is written to it."""


def _entry_hash(entry: Mapping[str, Any]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _clean(x: Any, depth: int = 0) -> Any:
    """A journal body as plain JSON: Decimal as its exact string. A float, an unknown type or a field named like a secret is refused,
    so a key, signature or token can never reach the file."""
    if depth > 8:
        raise ValueError("journal body nested too deep")
    if x is None or isinstance(x, (bool, int, str)):
        return x
    if isinstance(x, Decimal):
        return str(x)
    if isinstance(x, Mapping):
        out = {}
        for k, v in x.items():
            if not isinstance(k, str) or any(w in k.lower() for w in SECRET_WORDS):
                raise ValueError(f"journal refuses the field {k!r}")
            out[k] = _clean(v, depth + 1)
        return out
    if isinstance(x, (list, tuple)):
        return [_clean(v, depth + 1) for v in x]
    raise ValueError(f"journal refuses a {type(x).__name__}")


def _verify_lines(lines: List[str]) -> List[str]:
    prev = GENESIS
    for i, ln in enumerate(lines, 1):
        try:
            e = json.loads(ln)
        except ValueError:
            return [f"line {i}: not JSON"]
        if not isinstance(e, dict) or type(e.get("seq")) is not int or e["seq"] != i or e.get("prev") != prev:
            return [f"line {i}: chain broken (seq or prev)"]
        if e.get("hash") != _entry_hash(e):
            return [f"line {i}: hash does not match its content"]
        prev = e["hash"]
    return []


def verify_journal(path: Union[str, Path]) -> List[str]:
    """[] when the journal is intact (or absent); otherwise what broke first. A cut-off tail is only seen against a kept head hash."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as e:
        return [f"unreadable: {type(e).__name__}"]
    return _verify_lines(text.splitlines())


class HashChainJournal:
    """JSON lines, each with the sha256 of the line before it. Every append rewrites the file through fsutil.write_durable (written
    under a name of its own, fsync'd, then replaced, the .bak beside it), so a crash leaves the old journal or the new one, never half a
    line. A file that does not verify when opened is never written to: the rail then sends reductions only."""

    def __init__(self, path: Union[str, Path], clock: Callable[[], int]):
        self.path, self.clock = Path(path), clock
        self.problems = verify_journal(self.path)
        self._lines: List[str] = []
        self.head = GENESIS
        if not self.problems and self.path.exists():
            self._lines = self.path.read_text(encoding="utf-8").splitlines()
            if self._lines:
                self.head = json.loads(self._lines[-1])["hash"]

    def append(self, kind: str, body: Mapping[str, Any]) -> int:
        if self.problems:
            raise JournalError(f"{self.path.name} does not verify: {self.problems[0]}")
        entry: Dict[str, Any] = {"seq": len(self._lines) + 1, "t_ms": int(self.clock()), "kind": str(kind), "prev": self.head,
                                 "body": _clean(body)}
        entry["hash"] = _entry_hash(entry)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        write_durable(self.path, "\n".join(self._lines + [line]) + "\n")
        self._lines.append(line)
        self.head = entry["hash"]
        return entry["seq"]

    def sent_cloids(self) -> Set[str]:
        """Every cloid this journal recorded as about to go: what a restarted rail must never send again."""
        out: Set[str] = set()
        for ln in self._lines:
            e = json.loads(ln)
            if e.get("kind") in ("submit", "stop_submit") and isinstance(e.get("body"), dict) and e["body"].get("cloid"):
                out.add(str(e["body"]["cloid"]))
        return out


# ------------------------------------------------------------------------------------------------ the engine
def _answer(resp: Any) -> Tuple[str, Optional[Decimal]]:
    """(status, filled) from a transport's answer. Anything it cannot read is UNKNOWN, never taken as filled or as refused."""
    if not isinstance(resp, Mapping):
        return UNKNOWN, None
    status = _ANSWERS.get(str(resp.get("status", "")).strip().lower(), UNKNOWN)
    try:
        filled: Optional[Decimal] = dec(resp.get("filled_qty"), "filled_qty")
        filled = filled if filled >= 0 else None
    except ValueError:
        filled = None
    if status == DRY_RUN:
        return DRY_RUN, Decimal(0)
    if status in (REJECTED, _CANCELED) and filled:
        return PARTIAL, filled                       # an IOC whose remainder was cancelled after a partial fill
    if status == _CANCELED:
        return (REJECTED, filled) if filled is not None else (UNKNOWN, None)
    return status, filled


def flatten_intent(it: RailOrderIntent, qty: Decimal, tag: str = "flatten") -> RailOrderIntent:
    """The reduce-only order that takes back `qty` of `it`: the other side, priced EXIT_SLIPPAGE through the touch it trades against
    (its own price when it carried no book), taker IOC, no stop, a nonce bucket of its own."""
    side = _opp(it.side)
    ref = _opt(it.bid if side == SELL else it.ask) or pos_dec(it.price, "price")
    px = ref * (1 - EXIT_SLIPPAGE) if side == SELL else ref * (1 + EXIT_SLIPPAGE)
    return replace(it, side=side, qty=qty, price=px, action=FLATTEN, reduce_only=True, stop_loss_trigger=None, exec_style=TAKER_IOC,
                   nonce_bucket=f"{it.nonce_bucket}|{tag}")


class DualGateRail:
    """The shared engine. A subclass names its venues, its arming variable, and its symbol and venue checks.

    policies: {strategy_id: StrategyPolicy}. universe: {venue: listed symbols}; an opening on a symbol not listed is refused.
    armed: True arms, False disarms, None reads ARMED_ENV on every order (only "1" arms). The default transport is dry-run."""
    VENUES: FrozenSet[str] = frozenset()
    ARMED_ENV = ""

    def __init__(self, policies: Mapping[str, StrategyPolicy], journal_path: Union[str, Path], *,
                 universe: Optional[Mapping[str, Iterable[str]]] = None, transport: Optional[Transport] = None,
                 armed: Optional[bool] = None, env: Optional[Mapping[str, str]] = None, clock: Optional[Callable[[], int]] = None,
                 max_quote_age_ms: int = MAX_QUOTE_AGE_MS, max_margin_age_ms: int = MAX_MARGIN_AGE_MS,
                 margin_max: Decimal = MARGIN_MAX):
        if armed is not None and not isinstance(armed, bool):
            raise ValueError("armed must be True, False or None")
        if not (_fin_pos(margin_max) and margin_max <= MARGIN_MAX):
            raise ValueError(f"margin_max {margin_max!r} must be a Decimal above 0 and at most {MARGIN_MAX}")
        if any(type(a) is not int or a <= 0 for a in (max_quote_age_ms, max_margin_age_ms)):
            raise ValueError("quote and margin ages must be positive integers (ms)")
        if any(not isinstance(p, StrategyPolicy) or p.strategy_id != k for k, p in policies.items()):
            raise ValueError("policies must map each strategy_id to its StrategyPolicy")
        self.policies = dict(policies)
        self.universe = {v: frozenset(s) for v, s in (universe or {}).items()}
        self.transport: Transport = transport if transport is not None else DryRunDisarmedTransport()
        self._armed, self._env = armed, env
        self.clock: Callable[[], int] = clock or (lambda: time.time_ns() // 1_000_000)
        self.max_quote_age_ms, self.max_margin_age_ms, self.margin_max = max_quote_age_ms, max_margin_age_ms, margin_max
        self.journal = HashChainJournal(journal_path, self.clock)
        self._sent: Set[str] = self.journal.sent_cloids()
        self._margin: Dict[str, MarginSnapshot] = {}
        self._reserved: Dict[str, Decimal] = {}

    # ------------------------------------------------------------------ owner controls and account reads
    @property
    def owner_armed(self) -> bool:
        if self._armed is not None:
            return self._armed
        return (os.environ if self._env is None else self._env).get(self.ARMED_ENV, "0") == "1"

    def disarm(self) -> None:
        """Openings stop at once; reductions still go. There is no arm(): arming is the owner's, at construction or by ARMED_ENV."""
        self._armed = False

    def set_margin(self, venue: str, snap: MarginSnapshot) -> None:
        """A fresh account read for one venue. Margin this rail reserved for orders since the last read is folded into it."""
        self._margin[venue] = snap
        self._reserved[venue] = Decimal(0)

    # ------------------------------------------------------------------ checks
    def _symbol_ok(self, symbol: str) -> bool:
        return False

    def _venue_checks(self, it: RailOrderIntent) -> List[str]:
        return []

    def precheck(self, it: RailOrderIntent) -> Tuple[str, ...]:
        """Every reason this intent would be refused now, before any idempotency step; () when it would go."""
        _, fmt, gate, _ = self._check(it)
        return tuple(fmt + gate)

    def _check(self, it: RailOrderIntent) -> Tuple[str, List[str], List[str], Dict[str, Any]]:
        fmt: List[str] = []
        ctx: Dict[str, Any] = {}
        if not isinstance(it.venue, str) or it.venue not in self.VENUES:
            fmt.append(f"UNKNOWN_VENUE:{it.venue!r}")
        if not isinstance(it.action, str) or it.action not in ACTIONS or not isinstance(it.reduce_only, bool):
            fmt.append("BAD_ACTION")
        if it.side not in (BUY, SELL):
            fmt.append("BAD_SIDE")
        if not isinstance(it.strategy_id, str) or not _ID.fullmatch(it.strategy_id):
            fmt.append("BAD_STRATEGY_ID")
        if not isinstance(it.nonce_bucket, str) or not 0 < len(it.nonce_bucket) <= 512:
            fmt.append("BAD_NONCE_BUCKET")
        if not isinstance(it.symbol, str) or not self._symbol_ok(it.symbol):
            fmt.append("BAD_SYMBOL")
        for k in ("qty", "price"):
            try:
                ctx[k] = pos_dec(getattr(it, k), k)
            except ValueError:
                fmt.append(f"NOT_FINITE_POSITIVE:{k}")
        if fmt:
            return "", fmt, [], ctx
        cloid = derive_cloid(it.venue, it.strategy_id, it.symbol, it.side, ctx["qty"], price_bucket(ctx["price"]), it.nonce_bucket)
        if it.risk_reducing:
            return cloid, [], [], ctx
        try:
            return cloid, [], self._gates(it, ctx), ctx
        except ArithmeticError:                      # an overflow on absurd sizes: refused, never guessed
            return cloid, [], ["ARITHMETIC"], ctx

    def _gates(self, it: RailOrderIntent, ctx: Dict[str, Any]) -> List[str]:
        why: List[str] = [] if self.owner_armed else ["DISARMED"]
        style_ok = isinstance(it.exec_style, str) and it.exec_style in STYLES
        pol = self.policies.get(it.strategy_id)
        if pol is None:
            why.append("UNKNOWN_STRATEGY")
        else:
            why += [r for r, bad in (("PROOF_GATE", not pol.proven), ("VENUE_NOT_ALLOWED", it.venue not in pol.venues),
                                     ("STYLE_NOT_ALLOWED", not style_ok or it.exec_style not in pol.exec_styles)) if bad]
        if not style_ok:
            why.append("BAD_EXEC_STYLE")
        if it.symbol not in self.universe.get(it.venue, ()):
            why.append("UNKNOWN_SYMBOL")
        why += self._venue_checks(it)
        qty, px = ctx["qty"], ctx["price"]
        notional, lev = qty * px, _opt(it.leverage)
        if lev is None:
            why.append("BAD_LEVERAGE")
        elif pol is not None and lev > pol.max_leverage:
            why.append("OVER_LEVERAGE_CAP")
        if pol is not None and notional > pol.max_notional_usd:
            why.append("OVER_NOTIONAL_CAP")
        why += self._quote_checks(it, px)
        why += self._stop_checks(it, px, ctx)
        ctx["margin"] = notional / lev if lev is not None else None
        why += self._margin_checks(it.venue, ctx["margin"])
        return why

    def _age_ok(self, t: Any, max_age: int) -> Optional[str]:
        if type(t) is not int:
            return "MISSING_TIME"
        age = self.clock() - t
        return "STALE" if age > max_age else "FUTURE" if age < -MAX_CLOCK_SKEW_MS else None

    def _quote_checks(self, it: RailOrderIntent, px: Decimal) -> List[str]:
        bid, ask = _opt(it.bid), _opt(it.ask)
        if bid is None or ask is None or bid >= ask:
            return ["BAD_QUOTE"]
        age = self._age_ok(it.quote_recv_ms, self.max_quote_age_ms)
        if age:
            return [f"{age}_QUOTE"]
        mid = (bid + ask) / 2
        out = ["PRICE_BAND"] if abs(px - mid) > PRICE_BAND * mid else []
        if it.exec_style == MAKER_ALO and (px >= ask if it.side == BUY else px <= bid):
            out.append("ALO_WOULD_CROSS")
        return out

    def _stop_checks(self, it: RailOrderIntent, px: Decimal, ctx: Dict[str, Any]) -> List[str]:
        if it.stop_loss_trigger is None:
            return ["MISSING_STOP"]
        sl = _opt(it.stop_loss_trigger)
        if sl is None or (sl >= px if it.side == BUY else sl <= px) or abs(px - sl) > STOP_MAX_DIST * px:
            return ["BAD_STOP"]
        ctx["stop"] = sl
        return []

    def _margin_checks(self, venue: str, add: Optional[Decimal]) -> List[str]:
        snap = self._margin.get(venue)
        if snap is None or not (_fin_pos(snap.equity_usd) and isinstance(snap.used_margin_usd, Decimal)
                                and snap.used_margin_usd.is_finite() and snap.used_margin_usd >= 0):
            return ["MARGIN_UNKNOWN"]
        age = self._age_ok(snap.recv_ms, self.max_margin_age_ms)
        if age:
            return [f"{age}_MARGIN"]
        used = snap.used_margin_usd + self._reserved.get(venue, Decimal(0)) + (add or Decimal(0))
        return ["OVER_MARGIN_CAP"] if used > self.margin_max * snap.equity_usd else []

    # ------------------------------------------------------------------ sending
    def execute(self, it: RailOrderIntent) -> RailExecResult:
        """Checks, idempotency, a durable journal line, one send, and the stop for an opening (module docstring, state transitions)."""
        cloid, fmt, gate, ctx = self._check(it)
        reducing = it.risk_reducing
        res = RailExecResult(INVALID, str(it.venue), str(it.strategy_id), str(it.symbol), str(it.side), ctx.get("qty"), cloid, reducing)
        if fmt or gate:
            return self._log("reject", replace(res, status=INVALID if fmt else BLOCKED, reasons=tuple(fmt or gate)))
        if cloid in self._sent:
            return self._log("duplicate", replace(res, status=DUPLICATE_SUPPRESSED, reasons=("CLOID_ALREADY_SENT",)))
        notes: Tuple[str, ...] = ()
        try:
            known = self.transport.lookup_order_by_cloid(it.venue, it.symbol, cloid)
        except Exception as e:                       # the venue could not be asked: openings wait, reductions go (reduce-only bounds them)
            if not reducing:
                return self._log("reject", replace(res, status=BLOCKED, reasons=(f"LOOKUP_UNAVAILABLE:{type(e).__name__}",)))
            known, notes = None, (f"LOOKUP_UNAVAILABLE:{type(e).__name__}",)
        if known is not None:
            self._sent.add(cloid)
            return self._log("at_venue", replace(res, status=ALREADY_AT_VENUE, reasons=("CLOID_KNOWN_AT_VENUE",)))
        order = {"kind": "order", "venue": it.venue, "symbol": it.symbol, "market_type": it.market_type, "side": it.side,
                 "qty": ctx["qty"], "price": ctx["price"], "cloid": cloid, "reduce_only": reducing,
                 "tif": "Alo" if it.exec_style == MAKER_ALO and not reducing else "Ioc", "action": it.action,
                 "strategy_id": it.strategy_id, "leverage": _opt(it.leverage)}
        try:
            self.journal.append("submit", order)
        except (OSError, ValueError, JournalError) as e:
            if not reducing:
                return replace(res, status=BLOCKED, reasons=(f"JOURNAL_UNAVAILABLE:{type(e).__name__}",))
            notes += (f"JOURNAL_UNAVAILABLE:{type(e).__name__}",)
        self._sent.add(cloid)
        status, filled = self._send(order)
        res = replace(res, status=status, filled_qty=filled, reasons=notes)
        if not reducing and status != DRY_RUN:
            if status != REJECTED or res.exposure() > 0:
                self._reserved[it.venue] = self._reserved.get(it.venue, Decimal(0)) + ctx["margin"]
            if status in (FILLED, PARTIAL, RESTING, UNKNOWN):
                res = self._protect(it, ctx, res)
        return self._log("result", res)

    def _send(self, order: Mapping[str, Any]) -> Tuple[str, Optional[Decimal]]:
        """One submit, never repeated. An error or an answer that establishes nothing is settled by one lookup of the cloid."""
        try:
            status, filled = _answer(self.transport.submit(dict(order)))
        except Exception:
            status, filled = UNKNOWN, None
        if status == UNKNOWN:
            try:
                status, filled = _answer(self.transport.lookup_order_by_cloid(order["venue"], order["symbol"], order["cloid"]))
            except Exception:
                pass
        return status, filled

    def _protect(self, it: RailOrderIntent, ctx: Dict[str, Any], res: RailExecResult) -> RailExecResult:
        """I4: a reduce-only stop-market trigger for the whole order. Not taken by the venue: the opening is unwound."""
        stop_cloid = child_cloid(it.venue, res.cloid, "sl")
        order = {"kind": "stop_loss", "venue": it.venue, "symbol": it.symbol, "market_type": it.market_type, "side": _opp(it.side),
                 "qty": ctx["qty"], "trigger": ctx["stop"], "cloid": stop_cloid, "parent": res.cloid, "reduce_only": True,
                 "tpsl": "sl", "is_market": True, "strategy_id": it.strategy_id}
        self._note("stop_submit", order)             # a stop only takes risk off: a journal fault never holds it
        self._sent.add(stop_cloid)
        status, _ = self._send(order)
        if status in (RESTING, FILLED, PARTIAL, DRY_RUN):
            return replace(res, stop_cloid=stop_cloid)
        return replace(res, status=STOP_FAILED_UNWOUND, stop_cloid=stop_cloid, reasons=res.reasons + (f"STOP_{status}",),
                       unwind=self.unwind(it, res, "stopfail"))

    def unwind(self, it: RailOrderIntent, res: RailExecResult, tag: str = "unwind") -> Tuple[RailExecResult, ...]:
        """Takes an opening back: cancels what may still rest, re-reads the fill, then a reduce-only flatten of what may have filled.
        Both only take risk off, so no gate holds them."""
        if res.status in (RESTING, PARTIAL, UNKNOWN):
            try:
                self.transport.cancel_by_cloid(it.venue, it.symbol, res.cloid)
                self._note("cancel", {"cloid": res.cloid, "venue": it.venue, "symbol": it.symbol})
            except Exception as e:
                self._note("cancel_failed", {"cloid": res.cloid, "error": type(e).__name__})
            try:
                status, filled = _answer(self.transport.lookup_order_by_cloid(it.venue, it.symbol, res.cloid))
                if status != UNKNOWN and filled is not None:
                    res = replace(res, status=status, filled_qty=filled)
            except Exception:
                pass                                 # nothing re-read: the worst case stands
        qty = res.exposure()
        return (self.execute(flatten_intent(it, qty, tag)),) if qty > 0 else ()

    def take_back(self, it: RailOrderIntent, res: RailExecResult, qty: Decimal, tag: str = "takeback") -> RailExecResult:
        """A reduce-only flatten of `qty` of a filled opening. Once the venue reports all of it closed, the opening's own stop is
        cancelled too, so a stop left resting on a flat market cannot later cut another book's position on the same account."""
        out = self.execute(flatten_intent(it, qty, tag))
        if res.stop_cloid and out.status == FILLED and out.filled_qty is not None and out.filled_qty >= qty:
            try:
                self.transport.cancel_by_cloid(it.venue, it.symbol, res.stop_cloid)
                self._note("cancel", {"cloid": res.stop_cloid, "venue": it.venue, "symbol": it.symbol})
            except Exception as e:
                self._note("cancel_failed", {"cloid": res.stop_cloid, "error": type(e).__name__})
        return out

    # ------------------------------------------------------------------ journal
    def _note(self, kind: str, body: Mapping[str, Any]) -> Optional[int]:
        try:
            return self.journal.append(kind, body)
        except (OSError, ValueError, JournalError):
            return None

    def _log(self, kind: str, res: RailExecResult) -> RailExecResult:
        body = {"status": res.status, "venue": res.venue, "strategy_id": res.strategy_id, "symbol": res.symbol, "side": res.side,
                "qty": res.qty, "cloid": res.cloid, "risk_reducing": res.risk_reducing, "filled_qty": res.filled_qty,
                "reasons": list(res.reasons), "stop_cloid": res.stop_cloid,
                "unwind": [{"cloid": u.cloid, "status": u.status} for u in res.unwind]}
        seq = self._note(kind, body)
        return res if seq is None else replace(res, journal_seq=seq)


class HLUniversalRouter(DualGateRail):
    """The Hyperliquid rail: native perps and HIP-3 builder perps (dex:COIN, dex in hip3_dexes). Armed by armed=True or by
    APEX_HL_UNIVERSAL_LIVE_ARMED=1; every opening also needs its strategy's proof gate, its caps and an exchange-side stop."""
    VENUES = frozenset({VENUE_HL})
    ARMED_ENV = HL_ARMED_ENV

    def __init__(self, policies: Mapping[str, StrategyPolicy], journal_path: Union[str, Path], *,
                 hip3_dexes: Iterable[str] = HIP3_DEXES, **kw: Any):
        self.hip3_dexes = frozenset(hip3_dexes)
        super().__init__(policies, journal_path, **kw)

    def _symbol_ok(self, symbol: str) -> bool:
        m = _HL_SYMBOL.fullmatch(symbol)
        return bool(m) and (m.group(1) is None or m.group(1) in self.hip3_dexes)

    def _venue_checks(self, it: RailOrderIntent) -> List[str]:
        return [] if it.market_type == PERP else ["HL_RAIL_PERPS_ONLY"]
