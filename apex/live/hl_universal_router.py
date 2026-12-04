"""One disarmed-by-default order rail for every Hyperliquid-tradable strategy: native perps (BTC, kPEPE, ...) and HIP-3 builder markets
(xyz:TSLA, xyz:GOLD), plus the dual-gate engine the Binance/Bybit/OKX rail (cex_multi_venue_exec.py) is built on.

Not wired anywhere. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False and that
is literally true: registering a runner that uses it, and flipping the constant, is the owner's Lane B promotion. Until then it sends
nothing unless a caller injects a transport; the default transport answers DRY_RUN and opens no connection.

Strategies are not listed here. Each comes in as a StrategyPolicy row (its family, venues, notional and leverage caps, execution styles
and proof record), so the 67 active strategies and their 22 families share one path and one set of checks. A strategy with no row is
refused for openings.

State transitions of one intent (DualGateRail.execute):
  CHECK      format, always (venue, side, action, market type, symbol syntax, qty and price finite, > 0, of sane size) -> INVALID
             gates, openings only (owner armed, proof gate, journal intact, listed symbol and allowed dex, caps, quote, stop,
             margin) -> BLOCKED
  IDEMPOTENT cloid claimed atomically: already sent by this rail or recorded in its journal -> DUPLICATE_SUPPRESSED
             venue already knows the cloid (lookup first)                                   -> ALREADY_AT_VENUE
             venue lookup failed: openings -> BLOCKED; reductions go on (reduce-only bounds them)
  RESERVE    an opening's margin is reserved under the rail's lock before the send; one that no longer fits -> BLOCKED
  JOURNAL    "submit" line written durably before the send; a failed write blocks openings, never reductions
  SEND       one submit, never repeated -> FILLED | PARTIAL | RESTING | REJECTED | DRY_RUN_DISARMED | UNKNOWN
             (UNKNOWN: an error or an answer that establishes nothing, a fill without its size included, settled by one lookup)
  PROTECT    an opening that may hold exposure gets its exchange-side stop (reduce-only stop-market trigger), sized to the reported
             IOC fill, the whole order otherwise. A stop the venue does not take unwinds the opening (cancel what may rest, reduce-only
             flatten what may have filled) -> STOP_FAILED_UNWOUND, or STOP_FAILED_UNWIND_INCOMPLETE when any cancel or flatten
             could not be confirmed.
Invariants
  I1 an opening goes only when the owner armed this rail AND its strategy passed the proof gate AND every fail-closed check passed;
  I2 a risk reduction (reduce_only, REDUCE, HALT, FLATTEN) is never held by arming, proof, caps, quote age, margin, the dex
     allowlist or a journal fault. Only a malformed order or idempotency stops it, and it always goes out reduce-only;
  I3 a cloid is never sent twice by this rail, nor sent at all once the venue knows it; the opening and reducing ids of one decision,
     and the spot and perp ids of one symbol, never coincide;
  I4 every opening that may hold exposure carries an exchange-side stop, or is unwound, and an unwind says when it is not confirmed;
  I5 the journal is a sha256 hash chain of canonical lines: an edited, deleted, reordered, duplicated-key, torn or emptied journal fails
     verify_journal, and a rail whose journal fails to verify sends reductions only (deduplicated against its verified prefix).
Failure modes
  crash after the journal line, before the answer: the cloid is in the journal, so the restarted rail never sends it again and the
    venue lookup (reconcile) settles it. Disconnect or timeout: UNKNOWN; unwinds treat it as wholly filled (reduce-only bounds it).
  partial fill: stops and unwinds are sized from what the venue reported filled, the planned size when nothing was reported.
  stale or crossed book: openings refused when the quote, stamped on THIS machine's receipt clock, is older than max_quote_age_ms,
    stamped in the future, or bid >= ask. Exchange, receipt and PC clocks are never mixed (GROUND_TRUTH section 0).
  concurrency: one rail may be called from several threads (its registry and margin sit behind one lock), and several processes
    may share one journal (each append holds an OS lock and re-reads the file first).

Venue rules used (GROUND_TRUTH section 1.1): orders are IOC limits; an opening more than PRICE_BAND (1 %) from the mid is not sent
(desk/execution.py PRICE_BAND_BP); maker orders are ALO (post-only) and refused here when they would cross; real margin use stays at
or under MARGIN_MAX 0.80 (mainnet.MARGIN_MAX). Tick, lot and szDecimals are NOT applied here: the transport rounds with the venue's own
precision, as the rest of the order path does.

Money is Decimal end to end, computed exactly (EXACT context). A binary float is refused at the door, as are NaN, Inf, zero and
negative sizes and prices, and numbers outside 1e-18 to 1e18 or longer than MAX_DIGITS digits.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Protocol, Set, Tuple, Union

from ..compact import _try_lock, _unlock
from ..fsutil import write_durable
from . import host_stamp

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

VENUE_HL = "hyperliquid"
HL_ARMED_ENV = "APEX_HL_UNIVERSAL_LIVE_ARMED"     # only the exact value "1" arms; absent, "0", "true" or anything else is disarmed
KNOWN_VENUES = frozenset({VENUE_HL, "binance", "bybit", "okx"})
HIP3_DEXES = frozenset({"xyz"})                  # builder dexes the stack trades (exch_stops.DEXES); openings on another dex are refused

BUY, SELL = "buy", "sell"
OPEN, REDUCE, HALT, FLATTEN = "OPEN", "REDUCE", "HALT", "FLATTEN"
ACTIONS = frozenset({OPEN, REDUCE, HALT, FLATTEN})
MAKER_ALO, TAKER_IOC = "maker_alo", "taker_ioc"
STYLES = frozenset({MAKER_ALO, TAKER_IOC})
PERP, SPOT = "perp", "spot"
MARKET_TYPES = frozenset({PERP, SPOT})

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
MAX_NONCE = 512
MAX_NUM_CHARS, MAX_DIGITS = 64, 40    # a number longer than this is not a price or a size
MIN_ADJ, MAX_ADJ, MIN_EXP = -18, 18, -30
FLATTEN_SIG = 12                      # significant figures a flatten's price is rounded to, toward crossing the book
EXACT = Context(prec=100)             # products and sums of two numbers of MAX_DIGITS digits are exact in it
JOURNAL_LOCK_WAIT_S = 5.0
GENESIS = "0" * 64

INVALID, BLOCKED = "INVALID", "BLOCKED"
DUPLICATE_SUPPRESSED, ALREADY_AT_VENUE = "DUPLICATE_SUPPRESSED", "ALREADY_AT_VENUE"
FILLED, PARTIAL, RESTING, REJECTED, UNKNOWN = "FILLED", "PARTIAL", "RESTING", "REJECTED", "UNKNOWN"
DRY_RUN = "DRY_RUN_DISARMED"
STOP_FAILED_UNWOUND, STOP_FAILED_UNWIND_INCOMPLETE = "STOP_FAILED_UNWOUND", "STOP_FAILED_UNWIND_INCOMPLETE"
_CANCELED = "CANCELED"                # an answer only: a cancel says nothing about fills unless it carries the filled size
_ANSWERS = {"filled": FILLED, "partially_filled": PARTIAL, "partial": PARTIAL, "resting": RESTING, "open": RESTING, "new": RESTING,
            "rejected": REJECTED, "canceled": _CANCELED, "cancelled": _CANCELED, "expired": _CANCELED, "dry_run": DRY_RUN}
_TERMINAL = frozenset({"filled", "rejected", "canceled", "cancelled", "expired"})      # an order in one of these no longer rests
SECRET_WORDS = ("secret", "key", "signature", "passphrase", "password", "token", "private", "mnemonic", "seed")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_DEX = re.compile(r"[a-z][a-z0-9]{0,7}")
_HL_SYMBOL = re.compile(r"(?:[a-z][a-z0-9]{0,7}:)?[A-Za-z0-9]{1,24}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ENVELOPE = frozenset({"seq", "t_ms", "kind", "prev", "body", "hash"})
_SENT_KINDS = frozenset({"submit", "stop_submit"})


# ------------------------------------------------------------------------------------------------ exact numbers
def dec(x: Any, name: str = "value") -> Decimal:
    """x as a finite Decimal of sane size: at most MAX_DIGITS digits, zero or 1e-18 to 1e18 in magnitude, no exponent below 1e-30.
    A float (binary, never a venue price), a bool, NaN, Inf, an oversized number or anything that is not a number raises ValueError."""
    if isinstance(x, (bool, float)) or not isinstance(x, (Decimal, int, str)):
        raise ValueError(f"{name}: a {type(x).__name__} is not accepted (Decimal or str)")
    if (isinstance(x, str) and len(x) > MAX_NUM_CHARS) or (isinstance(x, int) and x.bit_length() > 64):
        raise ValueError(f"{name}: too long to be a price or a size")
    try:
        d = Decimal(x.strip() if isinstance(x, str) else x)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name}: {x!r} is not a number") from None
    if not d.is_finite():
        raise ValueError(f"{name}: {x!r} is not finite")
    _, digits, exp = d.as_tuple()
    if len(digits) > MAX_DIGITS or not isinstance(exp, int) or exp < MIN_EXP or (d and not MIN_ADJ <= d.adjusted() <= MAX_ADJ):
        raise ValueError(f"{name}: {x!r} is outside the sane range")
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
    """One exact spelling per value: 1, 1.0 and 1.00 all give "1". No rounding (Decimal.normalize would cut to the context's digits)."""
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _round_sig(x: Decimal, sig: int, rounding: str) -> Decimal:
    with localcontext(EXACT):
        return x.quantize(Decimal(1).scaleb(x.adjusted() - sig + 1), rounding=rounding)


def _opp(side: str) -> str:
    return SELL if side == BUY else BUY


# ------------------------------------------------------------------------------------------------ deterministic client ids
def price_bucket(price: Any, sig: int = 4) -> str:
    """The price cut down to `sig` significant figures, so a retry priced a hair differently is still the same order."""
    return _norm(_round_sig(pos_dec(price, "price"), sig, ROUND_FLOOR))


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(["apex.rail.v2", *parts], separators=(",", ":")).encode("utf-8")).hexdigest()


def _fmt_cloid(venue: str, h: str) -> str:
    """Hyperliquid takes a 128-bit hex cloid (0x + 32 hex). OKX takes at most 32 letters and digits, Binance and Bybit at most 36
    (their docs as known, not re-read here), so the CEX form is "ax" + 30 hex: 32 characters every one of them takes."""
    return "0x" + h[:32] if venue == VENUE_HL else "ax" + h[:30]


def derive_cloid(venue: str, strategy_id: str, symbol: str, side: str, qty: Any, price_bkt: str, nonce_bucket: str, *,
                 market_type: str, reduce_only: bool) -> str:
    """sha256 over (venue, market type, strategy, symbol, side, opening or reducing, qty, price bucket, nonce bucket): the same decision
    always has the same id, and a spot and a perp order on one symbol, or an opening and a reduction of one decision, never share one."""
    return _fmt_cloid(venue, _digest(venue, str(market_type), strategy_id, symbol, side, "R" if reduce_only else "O",
                                     _norm(pos_dec(qty, "qty")), str(price_bkt), str(nonce_bucket)))


def child_cloid(venue: str, parent: str, tag: str) -> str:
    """The id of an order that belongs to another (its stop): fixed by the parent's id and the tag."""
    return _fmt_cloid(venue, _digest(venue, parent, tag))


def child_nonce(nonce: str, tag: str) -> str:
    """A derived order's nonce bucket, never longer than MAX_NONCE however often it is derived (a long parent is hashed)."""
    n = f"{nonce}|{tag}"
    if len(n) <= MAX_NONCE:
        return n
    return f"h:{hashlib.sha256(str(nonce).encode('utf-8', 'surrogatepass')).hexdigest()[:32]}|{tag}"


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
        return self.status in (FILLED, PARTIAL, RESTING, REJECTED, UNKNOWN, STOP_FAILED_UNWOUND, STOP_FAILED_UNWIND_INCOMPLETE)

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


def _names(row: Mapping[str, Any], key: str, default: Tuple[str, ...]) -> FrozenSet[str]:
    """A list of names from a config row. A bare string (which would split into letters) or anything but a list is malformed."""
    v = row[key] if key in row else default
    if not isinstance(v, (list, tuple, set, frozenset)):
        raise ValueError(f"{key} must be a list of names, not {type(v).__name__}")
    try:
        return frozenset(v)
    except TypeError:
        raise ValueError(f"{key} holds something that is not a name") from None


def load_policies(rows: Iterable[Mapping[str, Any]]) -> Dict[str, StrategyPolicy]:
    """Policies from config rows. Read JSON with parse_float=Decimal: a float is refused. A repeated strategy_id is malformed, and so is
    an empty list of venues or execution styles (a missing exec_styles is taker IOC only)."""
    out: Dict[str, StrategyPolicy] = {}
    for r in rows:
        p = StrategyPolicy(
            strategy_id=r.get("strategy_id"), family=r.get("family"), venues=_names(r, "venues", ()),
            max_notional_usd=dec(r.get("max_notional_usd"), "max_notional_usd"), max_leverage=dec(r.get("max_leverage"), "max_leverage"),
            exec_styles=_names(r, "exec_styles", (TAKER_IOC,)), proof_gate_passed=r.get("proof_gate_passed") is True,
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
    """The journal does not verify, or another writer holds it, so nothing more is written to it now."""


def _unique_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _entry_hash(entry: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canon({k: v for k, v in entry.items() if k != "hash"}).encode("utf-8")).hexdigest()


def _clean(x: Any, depth: int = 0) -> Any:
    """A journal body as plain JSON: Decimal as its exact string. A float, a non-finite Decimal, an unknown type or a field named like
    a secret is refused, so a key, signature or token can never reach the file."""
    if depth > 8:
        raise ValueError("journal body nested too deep")
    if x is None or isinstance(x, (bool, int, str)):
        return x
    if isinstance(x, Decimal):
        if not x.is_finite():
            raise ValueError("journal refuses a non-finite number")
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


def _cloids_of(entry: Mapping[str, Any]) -> Set[str]:
    body = entry.get("body")
    if entry.get("kind") in _SENT_KINDS and isinstance(body, dict) and isinstance(body.get("cloid"), str) and body["cloid"]:
        return {body["cloid"].lower()}
    return set()


def _check_line(part: bytes, i: int, prev: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """(problem, entry) for line i: strict UTF-8 JSON (no duplicate keys, no NaN/Infinity), exactly the envelope's keys, the chain's
    seq and prev, the right hash, and the very bytes the writer would write (canonical form)."""
    try:
        ln = part.decode("utf-8")
        e = json.loads(ln, object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return f"line {i}: not strict UTF-8 JSON", None
    if not isinstance(e, dict) or set(e) != _ENVELOPE:
        return f"line {i}: not a journal entry", None
    if (type(e["seq"]) is not int or e["seq"] != i or type(e["t_ms"]) is not int or not isinstance(e["kind"], str)
            or not isinstance(e["body"], dict) or e["prev"] != prev):
        return f"line {i}: chain broken (seq or prev)", None
    try:
        good = (isinstance(e["hash"], str) and bool(_HEX64.fullmatch(e["hash"])) and e["hash"] == _entry_hash(e)
                and _canon(e) == ln)
    except (ValueError, RecursionError):
        good = False
    return (None, e) if good else (f"line {i}: hash or form does not match its content", None)


def _scan(raw: bytes) -> Tuple[List[str], List[str], Set[str]]:
    """(problems, verified lines, cloids the verified lines record as sent). Stops at the first bad line: what came before it is still
    returned, so a rail can keep deduplicating against it. Never raises."""
    if not raw:
        return ["empty journal file"], [], set()
    torn = not raw.endswith(b"\n")
    parts = raw.split(b"\n")
    if not torn:
        parts = parts[:-1]
    prev, lines, cloids = GENESIS, [], set()
    for i, part in enumerate(parts, 1):
        why, e = _check_line(part, i, prev)
        if why or e is None:
            return [why or f"line {i}: unreadable"], lines, cloids
        lines.append(part.decode("utf-8"))
        cloids |= _cloids_of(e)
        prev = e["hash"]
    return (["missing trailing newline (torn write)"] if torn else []), lines, cloids


def _read_journal(p: Path) -> Tuple[Optional[bytes], Optional[str]]:
    """(bytes or None when there is no file, problem). A symlink, at the file or its folder, is a problem: never followed."""
    try:
        if p.is_symlink() or p.parent.is_symlink():
            return None, "journal path is a symlink"
        return p.read_bytes(), None
    except FileNotFoundError:
        return None, None
    except OSError as e:
        return None, f"unreadable: {type(e).__name__}"


def verify_journal(path: Union[str, Path]) -> List[str]:
    """[] when the journal is intact (or absent); otherwise what broke first. Never raises. A cut-off tail is only seen against a kept
    head hash (HashChainJournal.head)."""
    raw, problem = _read_journal(Path(path))
    if problem:
        return [problem]
    return [] if raw is None else _scan(raw)[0]


@contextmanager
def _os_lock(path: Path, wait_s: float) -> Iterator[None]:
    """An exclusive OS lock on `path` (apex.compact's byte-range lock), released with the handle, so a killed holder leaves none."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    held = False
    try:
        stop = time.monotonic() + wait_s
        while not held:
            try:
                _try_lock(fd)
                held = True
            except OSError:
                if time.monotonic() >= stop:
                    raise JournalError(f"{path.name} is held by another writer") from None
                time.sleep(0.01)
        yield
    finally:
        if held:
            with suppress(OSError):
                _unlock(fd)
        os.close(fd)


class HashChainJournal:
    """Canonical JSON lines, each with the sha256 of the line before it. Every append holds this object's thread lock and an OS lock on
    <journal>.lock, re-reads the file (taking lines another process appended, refusing a file cut or rewritten under it), then rewrites
    it through fsutil.write_durable (written under a name of its own, fsync'd, then replaced, the .bak beside it): a crash leaves the old
    journal or the new one, never half a line. A file that does not verify is never written to; the cloids of its verified prefix are
    kept in `cloids`, so a rail still deduplicates reductions against them. Opening it never raises."""
    LOCK_WAIT_S = JOURNAL_LOCK_WAIT_S

    def __init__(self, path: Union[str, Path], clock: Callable[[], int]):
        self.path, self.clock = Path(path), clock
        self._tlock = threading.Lock()
        self._raw = b""
        self._lines: List[str] = []
        self.head = GENESIS
        self.cloids: Set[str] = set()
        self.problems: List[str] = []
        self._reload()

    def _reload(self) -> None:
        """Takes the file as it now is. A read refused for a moment clears once the file reads back as last verified."""
        raw, problem = _read_journal(self.path)
        if problem:
            self.problems = [problem]
        elif raw is None:
            self.problems = ["journal file disappeared"] if self._raw else []
        elif not raw:
            self.problems = ["empty journal file"]
        elif raw == self._raw:
            self.problems = []
        elif not raw.startswith(self._raw):
            self.problems = ["journal was cut or rewritten since this rail read it"]
        else:
            problems, lines, cloids = _scan(raw)
            self.cloids |= cloids
            self.problems = problems
            if not problems:
                self._raw, self._lines, self.head = raw, lines, json.loads(lines[-1])["hash"]

    def append(self, kind: str, body: Mapping[str, Any]) -> int:
        """Every body carries the machine that wrote it (host_stamp: host, boot_id; none on a shared or empty host id), inside the
        hashed entry, so a journal copied to another machine is not that machine's to cancel (w60_wiring_providers.router_journal_ids).
        Older unstamped entries verify as before: the chain hashes each entry as it was written."""
        clean = _clean(host_stamp.stamped(body) if isinstance(body, Mapping) else body)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._tlock, _os_lock(self.path.with_name(self.path.name + ".lock"), self.LOCK_WAIT_S):
            self._reload()
            if self.problems:
                raise JournalError(f"{self.path.name} does not verify: {self.problems[0]}")
            entry: Dict[str, Any] = {"seq": len(self._lines) + 1, "t_ms": int(self.clock()), "kind": str(kind), "prev": self.head,
                                     "body": clean}
            entry["hash"] = _entry_hash(entry)
            line = _canon(entry)
            raw = self._raw + line.encode("utf-8") + b"\n"
            write_durable(self.path, raw)
            self._raw, self.head = raw, entry["hash"]
            self._lines.append(line)
            self.cloids |= _cloids_of(entry)
            return entry["seq"]


# ------------------------------------------------------------------------------------------------ the engine
def _answer(resp: Any) -> Tuple[str, Optional[Decimal]]:
    """(status, filled) from a transport's answer. Anything it cannot read is UNKNOWN, never taken as filled or as refused: a partial
    fill without a size above zero, or a fill reported as zero, is UNKNOWN too."""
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
    if (status == PARTIAL and not filled) or (status == FILLED and filled is not None and filled <= 0):
        return UNKNOWN, None
    return status, filled


def flatten_intent(it: RailOrderIntent, qty: Decimal, tag: str = "flatten") -> RailOrderIntent:
    """The reduce-only order that takes back `qty` of `it`: the other side, priced EXIT_SLIPPAGE through the touch it trades against
    (its own price when it carried no book) and rounded further through, taker IOC, no stop, a bounded nonce bucket of its own."""
    side = _opp(it.side)
    ref = _opt(it.bid if side == SELL else it.ask) or pos_dec(it.price, "price")
    with localcontext(EXACT):
        px = (_round_sig(ref * (1 - EXIT_SLIPPAGE), FLATTEN_SIG, ROUND_FLOOR) if side == SELL
              else _round_sig(ref * (1 + EXIT_SLIPPAGE), FLATTEN_SIG, ROUND_CEILING))
    return replace(it, side=side, qty=qty, price=px, action=FLATTEN, reduce_only=True, stop_loss_trigger=None, exec_style=TAKER_IOC,
                   nonce_bucket=child_nonce(it.nonce_bucket, tag))


def _flat_done(flat: RailExecResult, qty: Decimal) -> bool:
    return flat.status == FILLED and flat.filled_qty is not None and flat.filled_qty >= qty


class DualGateRail:
    """The shared engine. A subclass names its venues, its arming variable, and its symbol and venue checks.

    policies: {strategy_id: StrategyPolicy}. universe: {venue: listed symbols}; an opening on a symbol not listed is refused.
    armed: True arms, False disarms, None reads ARMED_ENV on every order (only "1" arms). The default transport is dry-run.
    Thread-safe: the registry of sent cloids and the margin reservations sit behind one lock, the journal behind its own."""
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
        self._lock = threading.RLock()
        self.policies = dict(policies)
        self.universe = {v: frozenset(s) for v, s in (universe or {}).items()}
        self.transport: Transport = transport if transport is not None else DryRunDisarmedTransport()
        self._armed, self._env = armed, env
        self.clock: Callable[[], int] = clock or (lambda: time.time_ns() // 1_000_000)
        self.max_quote_age_ms, self.max_margin_age_ms, self.margin_max = max_quote_age_ms, max_margin_age_ms, margin_max
        self.journal = HashChainJournal(journal_path, self.clock)
        self._sent: Set[str] = set()
        self._margin: Dict[str, MarginSnapshot] = {}
        self._reservations: Dict[str, Dict[str, Tuple[int, Decimal]]] = {}

    # ------------------------------------------------------------------ owner controls and account reads
    @property
    def owner_armed(self) -> bool:
        if self._armed is not None:
            return self._armed
        return (os.environ if self._env is None else self._env).get(self.ARMED_ENV, "0") == "1"

    def disarm(self) -> None:
        """Openings stop at once; reductions still go. There is no arm(): arming is the owner's, at construction or by ARMED_ENV."""
        self._armed = False

    def set_margin(self, venue: str, snap: MarginSnapshot) -> bool:
        """A fresh account read for one venue, stamped on this machine's clock. A read older than the one held is ignored (False).
        Margin reserved before the read was received is taken as inside it and released; margin reserved since stays reserved."""
        if not isinstance(snap, MarginSnapshot) or type(snap.recv_ms) is not int:
            raise ValueError("set_margin takes a MarginSnapshot with an integer recv_ms")
        if not isinstance(venue, str) or venue not in self.VENUES:
            raise ValueError(f"set_margin: {venue!r} is not a venue of this rail")
        with self._lock:
            prev = self._margin.get(venue)
            if prev is not None and snap.recv_ms < prev.recv_ms:
                return False
            self._margin[venue] = snap
            held = self._reservations.setdefault(venue, {})
            for c in [c for c, (t, _) in held.items() if t < snap.recv_ms]:
                del held[c]
            return True

    def already_sent(self, cloid: str) -> bool:
        """This cloid was claimed by this rail or recorded as sent in its journal (the verified prefix, when the journal is damaged)."""
        c = str(cloid).lower()
        with self._lock:
            return c in self._sent or c in self.journal.cloids

    def _claim(self, cloid: str) -> bool:
        with self._lock:
            if self.already_sent(cloid):
                return False
            self._sent.add(cloid.lower())
            return True

    def _unclaim(self, cloid: str) -> None:
        with self._lock:
            self._sent.discard(cloid.lower())

    def _reserve(self, venue: str, cloid: str, margin: Decimal) -> Optional[str]:
        """Checks the margin cap and reserves this order's margin in one step, so two threads cannot both take the last room."""
        with self._lock:
            why = self._margin_checks(venue, margin)
            if why:
                return why[0]
            self._reservations.setdefault(venue, {})[cloid] = (int(self.clock()), margin)
            return None

    def _release(self, venue: str, cloid: str) -> None:
        with self._lock:
            self._reservations.get(venue, {}).pop(cloid, None)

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
        if not isinstance(it.market_type, str) or it.market_type not in MARKET_TYPES:
            fmt.append("BAD_MARKET_TYPE")
        if not isinstance(it.strategy_id, str) or not _ID.fullmatch(it.strategy_id):
            fmt.append("BAD_STRATEGY_ID")
        if not isinstance(it.nonce_bucket, str) or not 0 < len(it.nonce_bucket) <= MAX_NONCE:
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
        try:
            cloid = derive_cloid(it.venue, it.strategy_id, it.symbol, it.side, ctx["qty"], price_bucket(ctx["price"]), it.nonce_bucket,
                                 market_type=it.market_type, reduce_only=it.risk_reducing)
        except (ArithmeticError, ValueError):
            return "", ["ARITHMETIC"], [], ctx
        if it.risk_reducing:
            return cloid, [], [], ctx
        try:
            with localcontext(EXACT):
                return cloid, [], self._gates(it, ctx), ctx
        except ArithmeticError:                      # never a guess: an order whose sums cannot be done is refused
            return cloid, ["ARITHMETIC"], [], ctx

    def _gates(self, it: RailOrderIntent, ctx: Dict[str, Any]) -> List[str]:
        why: List[str] = [] if self.owner_armed else ["DISARMED"]
        if self.journal.problems:
            why.append("JOURNAL_CORRUPT")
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
        """A stop must sit beyond both the order's price and the touch it would be marked against: under min(price, bid) for a buy,
        over max(price, ask) for a sell, and no farther than STOP_MAX_DIST."""
        if it.stop_loss_trigger is None:
            return ["MISSING_STOP"]
        sl, bid, ask = _opt(it.stop_loss_trigger), _opt(it.bid), _opt(it.ask)
        if sl is None:
            return ["BAD_STOP"]
        wrong = sl >= min(px, bid or px) if it.side == BUY else sl <= max(px, ask or px)
        if wrong or abs(px - sl) > STOP_MAX_DIST * px:
            return ["BAD_STOP"]
        ctx["stop"] = sl
        return []

    def _margin_checks(self, venue: str, add: Optional[Decimal]) -> List[str]:
        with self._lock, localcontext(EXACT):
            snap = self._margin.get(venue)
            if snap is None or not (_fin_pos(snap.equity_usd) and isinstance(snap.used_margin_usd, Decimal)
                                    and snap.used_margin_usd.is_finite() and snap.used_margin_usd >= 0):
                return ["MARGIN_UNKNOWN"]
            age = self._age_ok(snap.recv_ms, self.max_margin_age_ms)
            if age:
                return [f"{age}_MARGIN"]
            reserved = sum((m for _, m in self._reservations.get(venue, {}).values()), Decimal(0))
            used = snap.used_margin_usd + reserved + (add or Decimal(0))
            return ["OVER_MARGIN_CAP"] if used > self.margin_max * snap.equity_usd else []

    # ------------------------------------------------------------------ sending
    def execute(self, it: RailOrderIntent) -> RailExecResult:
        """Checks, an atomic claim of the cloid, lookup first, the margin reserved, a durable journal line, one send, and the stop for
        an opening (module docstring, state transitions)."""
        cloid, fmt, gate, ctx = self._check(it)
        reducing = it.risk_reducing
        res = RailExecResult(INVALID, str(it.venue), str(it.strategy_id), str(it.symbol), str(it.side), ctx.get("qty"), cloid, reducing)
        if fmt or gate:
            return self._log("reject", replace(res, status=INVALID if fmt else BLOCKED, reasons=tuple(fmt or gate)))
        if not self._claim(cloid):
            return self._log("duplicate", replace(res, status=DUPLICATE_SUPPRESSED, reasons=("CLOID_ALREADY_SENT",)))
        notes: Tuple[str, ...] = ()
        try:
            known = self.transport.lookup_order_by_cloid(it.venue, it.symbol, cloid)
        except Exception as e:                       # the venue could not be asked: openings wait, reductions go (reduce-only bounds them)
            if not reducing:
                self._unclaim(cloid)
                return self._log("reject", replace(res, status=BLOCKED, reasons=(f"LOOKUP_UNAVAILABLE:{type(e).__name__}",)))
            known, notes = None, (f"LOOKUP_UNAVAILABLE:{type(e).__name__}",)
        if known is not None:
            return self._log("at_venue", replace(res, status=ALREADY_AT_VENUE, reasons=("CLOID_KNOWN_AT_VENUE",)))
        if not reducing:
            why = self._reserve(it.venue, cloid, ctx["margin"])
            if why:
                self._unclaim(cloid)
                return self._log("reject", replace(res, status=BLOCKED, reasons=(why,)))
        order = {"kind": "order", "venue": it.venue, "symbol": it.symbol, "market_type": it.market_type, "side": it.side,
                 "qty": ctx["qty"], "price": ctx["price"], "cloid": cloid, "reduce_only": reducing,
                 "tif": "Alo" if it.exec_style == MAKER_ALO and not reducing else "Ioc", "action": it.action,
                 "strategy_id": it.strategy_id, "leverage": _opt(it.leverage)}
        try:
            self.journal.append("submit", order)
        except (OSError, ValueError, JournalError) as e:
            if not reducing:
                self._release(it.venue, cloid)
                self._unclaim(cloid)
                return replace(res, status=BLOCKED, reasons=(f"JOURNAL_UNAVAILABLE:{type(e).__name__}",))
            notes += (f"JOURNAL_UNAVAILABLE:{type(e).__name__}",)
        status, filled = self._send(order)
        res = replace(res, status=status, filled_qty=filled, reasons=notes)
        if not reducing:
            if status == DRY_RUN or (status == REJECTED and res.exposure() == 0):
                self._release(it.venue, cloid)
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

    def _place_stop(self, order: Mapping[str, Any]) -> str:
        """The stop goes once: an id this rail already sent, or one the venue already knows, is read back, never sent again."""
        c, venue, symbol = order["cloid"], order["venue"], order["symbol"]
        if not self._claim(c):
            try:
                return _answer(self.transport.lookup_order_by_cloid(venue, symbol, c))[0]
            except Exception:
                return UNKNOWN
        try:
            known = self.transport.lookup_order_by_cloid(venue, symbol, c)
        except Exception:
            known = None                             # a stop only takes risk off: an unanswered lookup does not hold it
        if known is not None:
            return _answer(known)[0]
        self._note("stop_submit", order)             # nor does a journal fault
        return self._send(order)[0]

    def _protect(self, it: RailOrderIntent, ctx: Dict[str, Any], res: RailExecResult) -> RailExecResult:
        """I4: a reduce-only stop-market trigger, sized to the reported fill of an IOC order, to the whole order while any of it may
        still rest or nothing was reported. On SPOT (no exchange reduceOnly), an UNKNOWN opening is cancelled/queried first and gets
        a stop only when a positive fill is confirmed (no phantom stop). Not taken by the venue: the opening is unwound."""
        spot_sized = False
        if it.market_type == SPOT and res.status == UNKNOWN:
            _, st, filled = self._cancel(it.venue, it.symbol, res.cloid)
            if filled is None or filled <= 0:
                return replace(res, stop_cloid="")
            res = replace(res, status=st if st in (FILLED, PARTIAL) else PARTIAL, filled_qty=filled)
            spot_sized = True
        stop_cloid = child_cloid(it.venue, res.cloid, "sl")
        sized = (it.exec_style != MAKER_ALO or spot_sized) and res.status in (FILLED, PARTIAL) and res.filled_qty is not None
        order = {"kind": "stop_loss", "venue": it.venue, "symbol": it.symbol, "market_type": it.market_type, "side": _opp(it.side),
                 "qty": res.exposure() if sized else ctx["qty"], "trigger": ctx["stop"], "cloid": stop_cloid, "parent": res.cloid,
                 "reduce_only": True, "tpsl": "sl", "is_market": True, "strategy_id": it.strategy_id}
        res = replace(res, stop_cloid=stop_cloid)
        status = self._place_stop(order)
        if status in (RESTING, FILLED, PARTIAL, DRY_RUN):
            return res
        problems = [f"STOP_{status}"]
        if status == UNKNOWN and not self._cancel(it.venue, it.symbol, stop_cloid)[0]:
            problems.append("CANCEL_FAILED:stop")
        flat, more = self.unwind(it, replace(res, stop_cloid=""), "stopfail")
        problems += more
        return replace(res, status=STOP_FAILED_UNWIND_INCOMPLETE if len(problems) > 1 else STOP_FAILED_UNWOUND,
                       reasons=res.reasons + tuple(problems), unwind=flat)

    def _cancel(self, venue: str, symbol: str, cloid: str) -> Tuple[bool, str, Optional[Decimal]]:
        """(gone, status, filled): cancels by cloid, then reads it back. gone only when the venue no longer knows the order or shows it
        done (filled, rejected, cancelled, expired); a cancel error on an order already done is no failure. Never raises."""
        err = ""
        try:
            self.transport.cancel_by_cloid(venue, symbol, cloid)
        except Exception as e:
            err = type(e).__name__
        try:
            raw = self.transport.lookup_order_by_cloid(venue, symbol, cloid)
        except Exception as e:
            self._note("cancel_failed", {"cloid": cloid, "venue": venue, "error": err or type(e).__name__, "after": "unread"})
            return False, UNKNOWN, None
        gone = raw is None or (isinstance(raw, Mapping) and str(raw.get("status", "")).strip().lower() in _TERMINAL)
        status, filled = (UNKNOWN, None) if raw is None else _answer(raw)
        self._note("cancel" if gone else "cancel_failed", {"cloid": cloid, "venue": venue, "error": err, "after": status})
        return gone, status, filled

    def unwind(self, it: RailOrderIntent, res: RailExecResult, tag: str = "unwind") -> Tuple[Tuple[RailExecResult, ...], Tuple[str, ...]]:
        """Takes an opening back: cancels what may still rest and re-reads its fill, then a reduce-only flatten of what may have filled,
        then, once flat, cancels its stop. Nothing gates any of it. Returns (the flatten, problems): CANCEL_FAILED:entry,
        SPOT_FILL_UNCONFIRMED, FLATTEN_INCOMPLETE:<status> or CANCEL_FAILED:stop for each step not confirmed; () when all of it was."""
        problems: List[str] = []
        if res.status in (RESTING, UNKNOWN) or (res.status == PARTIAL and it.exec_style == MAKER_ALO):
            gone, status, filled = self._cancel(it.venue, it.symbol, res.cloid)
            if not gone:
                problems.append("CANCEL_FAILED:entry")
            elif status != UNKNOWN and filled is not None:
                res = replace(res, status=status, filled_qty=filled)
        if it.market_type == SPOT and res.filled_qty is None:
            problems.append("SPOT_FILL_UNCONFIRMED")
            if res.stop_cloid and not self._cancel(it.venue, it.symbol, res.stop_cloid)[0]:
                problems.append("CANCEL_FAILED:stop")
            return (), tuple(problems)
        qty = res.exposure()
        if qty > 0:
            flat, more = self.take_back(it, res, qty, tag)
            return (flat,), tuple(problems) + more
        if res.stop_cloid and not problems and not self._cancel(it.venue, it.symbol, res.stop_cloid)[0]:
            problems.append("CANCEL_FAILED:stop")
        return (), tuple(problems)

    def take_back(self, it: RailOrderIntent, res: RailExecResult, qty: Decimal,
                  tag: str = "takeback") -> Tuple[RailExecResult, Tuple[str, ...]]:
        """A reduce-only flatten of `qty` of a filled opening. When it takes back the whole of it and the venue reports all of it closed,
        the opening's stop is cancelled too, so a stop left on a flat market cannot later cut another book's position. Returns
        (the flatten, problems): FLATTEN_INCOMPLETE:<status> when the venue did not report all of it closed, CANCEL_FAILED:stop."""
        flat = self.execute(flatten_intent(it, qty, tag))
        if not _flat_done(flat, qty):
            return flat, (f"FLATTEN_INCOMPLETE:{flat.status}",)
        if res.stop_cloid and qty >= res.exposure() and not self._cancel(it.venue, it.symbol, res.stop_cloid)[0]:
            return flat, ("CANCEL_FAILED:stop",)
        return flat, ()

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
    """The Hyperliquid rail: native perps and HIP-3 builder perps (dex:COIN). Armed by armed=True or by
    APEX_HL_UNIVERSAL_LIVE_ARMED=1; every opening also needs its strategy's proof gate, its caps, an allowed dex and an exchange-side
    stop. The dex allowlist holds openings only: a market on a dex taken off the list can always be flattened."""
    VENUES = frozenset({VENUE_HL})
    ARMED_ENV = HL_ARMED_ENV

    def __init__(self, policies: Mapping[str, StrategyPolicy], journal_path: Union[str, Path], *,
                 hip3_dexes: Iterable[str] = HIP3_DEXES, **kw: Any):
        if isinstance(hip3_dexes, (str, bytes)):
            raise ValueError("hip3_dexes must be a collection of dex names, not one string")
        dexes = frozenset(hip3_dexes)
        if any(not isinstance(d, str) or not _DEX.fullmatch(d) for d in dexes):
            raise ValueError(f"hip3_dexes holds a name that is not a dex: {sorted(map(repr, dexes))}")
        self.hip3_dexes = dexes
        super().__init__(policies, journal_path, **kw)

    def _symbol_ok(self, symbol: str) -> bool:
        return bool(_HL_SYMBOL.fullmatch(symbol))

    def _venue_checks(self, it: RailOrderIntent) -> List[str]:
        out = [] if it.market_type == PERP else ["HL_RAIL_PERPS_ONLY"]
        dex = it.symbol.partition(":")[0] if ":" in it.symbol else ""
        return out + (["HIP3_DEX_NOT_ALLOWED"] if dex and dex not in self.hip3_dexes else [])
