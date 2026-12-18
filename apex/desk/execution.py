"""The Executioner and its venues.

The Executioner turns an approved RiskDecision into orders from the venue's ACTUAL positions, so a crash or partial
fill is corrected by the next cycle rather than compounded. Reductions go first so they free margin. Client order
ids are deterministic per cycle, so a retry cannot double-send on a venue that enforces them.

Venues here: PaperVenue, and HyperliquidTestnetVenue (which refuses to run on anything but the testnet). The live
Hyperliquid mainnet venue lives separately in `apex/live/mainnet.py` (`MainnetVenue`) and stays gated behind owner
arming, readiness checks, and `HARD_CAP_USD` (Audit V13).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

import requests

from ..fsutil import BAK, CorruptFile, read_json_safe, replace_retry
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
# The research cost model's tiers (docs/HL_EDGE.md section 2, apex.hl_edge, apex.hl_xyz), per side: perp taker 4.5 bp plus 2 bp of slippage
# on the largest coins and 6 bp on the rest; a builder market's standard taker 9 bp plus 1 bp. The backtests rank the 10 largest by
# trailing volume; with no ranking at hand a venue counts only LARGE_COINS as large, which can only charge more. tiered_cost_bp is what
# the testnet copy's paper shadow charges (lane H, 2026-11-18: the flat 6.5 bp understated its costs). The paper runners keep the flat
# TAKER_BP + SLIP_BP: their forward record is the owner's yardstick, so changing it is the owner's decision.
SLIP_SMALL_BP, BUILDER_TAKER_BP, BUILDER_SLIP_BP = 6.0, 9.0, 1.0
LARGE_COINS = frozenset({"BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE"})


def tiered_cost_bp(coin: str) -> float:
    """One fill's cost on a coin, in bp of its value, as the research cost model charges it."""
    if str(coin).startswith("xyz:"):
        return BUILDER_TAKER_BP + BUILDER_SLIP_BP
    return TAKER_BP + (SLIP_BP if coin in LARGE_COINS else SLIP_SMALL_BP)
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
# An opening order in a market the venue lists but will not open in (the mainnet pilot: an isolated-only, delisted or inactive market).
# A reduction or close in it still goes: what is held can always be taken off. Not sent, so not a failure.
NOT_OPENABLE = "skipped: not open to new positions on this venue"
# An opening order the mainnet venue holds back because the account's real margin use would pass its ceiling (mainnet.MARGIN_MAX). Not
# sent, so not a failure: until 2026-11-18 it read as a failed order, alerted and was re-traded every hour (lane G).
MARGIN_SKIP = "skipped: real margin use at its ceiling"
# An opening order the mainnet venue holds back because its mid was older than oms_switches.MID_MAX_AGE_S and no new one could be read (OMS
# M1, behind oms_switches.FRESH_MID). Not sent, so not a failure; the next pass prices it again.
STALE_SKIP = "skipped: no fresh price"


def is_venue_skip(f) -> bool:
    err = f.get("error") if isinstance(f, dict) else getattr(f, "error", "")
    return isinstance(err, str) and err.startswith((VENUE_SKIP, BOOK_SKIP, TIER_SKIP, NOT_OPENABLE, MARGIN_SKIP, STALE_SKIP))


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

    def submit_many(self, orders: Sequence[Order]) -> List[Fill]:
        """Send several orders as ONE signed action so they land in the same block. Returns one Fill per order, in order.
        A venue that cannot batch falls back to submit() one by one. Per-order checks (gate, margin, price band, book
        slippage) still apply to each order; an order that fails a check is returned as a refused Fill and the rest go."""
        return [self.submit(o) for o in orders]

    def batches(self) -> bool:
        """True when submit_many would send its orders as one action now. The Executioner asks once a cycle before it groups orders;
        a venue that says no (every venue but the testnet ones behind BATCH_FILE) gets each order through submit, as before."""
        return False

    def refresh(self) -> None:
        """Forget any prices kept for this cycle, so the next read is a new one. A venue that reads every time has nothing to forget."""


# OMS review 2026-11-20 (H2): the paper books (paper_venue.json, paper_spot.json) were written as one fixed <name>.tmp with no flush to
# disk and read with json.loads. After a power cut NTFS can keep the rename and lose the data (lane E, 2026-11-18, risk.json), and a
# zeroed book then raised at the start of every pass of its runner. For the testnet copy that is its paper shadow: open_venue and the
# shadow-only fallback both failed and the fast watch could not mark it, so nothing checked the testnet account's limits. Now each write
# is flushed to disk under a name of its own, the new bytes kept as <name>.bak first (as fsutil.write_durable), and a damaged book is
# read from its .bak. replace_retry is this module's name for it, so a test can still make one replace fail.
def write_book(path: Path, text: str) -> None:
    """A paper book's JSON text to path, durably: <name>.bak first, then path, each through its own temporary name, fsync'd, replaced."""
    path = Path(path)
    raw = text.encode("utf-8")
    for p in (path.with_name(path.name + BAK), path):
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            replace_retry(tmp, p)                             # the Control Center may be reading it (Windows refuses a replace then)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass


def read_book(path: Path, default: dict) -> dict:
    """The paper book in path, default when there is no file. A damaged file is read from its .bak (fsutil.read_json_safe, which tells the
    owner once); with neither readable, or a document that is not an object, CorruptFile (a ValueError, as json's own error was)."""
    path = Path(path)
    if not path.exists():
        return default
    d = read_json_safe(path, None, strict=True)
    if not isinstance(d, dict):
        raise CorruptFile(f"{path} holds no JSON object")
    return d


class PaperVenue(Venue):
    """Simulated fills at the mid plus taker and slippage, in its own state file. Funding is not charged: the paper
    book in state/crypto_book remains the evidence; this venue exercises the desk's plumbing."""
    name = "paper"

    def __init__(self, state_dir: Path, mids_fn: Callable[[], Dict[str, float]], equity: float = 100_000.0,
                 cost_bp: float = TAKER_BP + SLIP_BP, cost_fn: Optional[Callable[[str], float]] = None):
        """cost_fn: each fill's cost in bp by coin (tiered_cost_bp), in place of the flat cost_bp."""
        self.path = Path(state_dir) / "paper_venue.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._mids_fn, self.cost_bp, self.cost_fn = mids_fn, cost_bp, cost_fn
        self._m: Optional[Dict[str, float]] = None
        self.s = read_book(self.path, {"equity": equity, "qty": {}, "px": {}})

    def mids(self):
        if self._m is None:
            self._m = dict(self._mids_fn())
        return self._m

    def tradable(self):
        return set(self.mids())

    def refresh(self):
        self._m = None

    def _save(self, s: Optional[dict] = None):
        write_book(self.path, json.dumps(self.s if s is None else s, indent=2))     # durable, with a .bak (H2 above)

    def fill_cost_bp(self, coin: str) -> float:
        return float(self.cost_fn(coin)) if self.cost_fn is not None else float(self.cost_bp)

    def account(self):
        m = self.mids()
        for c, q in self.s["qty"].items():
            if c in m and c in self.s["px"]:
                self.s["equity"] += q * (m[c] - self.s["px"][c])
        self.s["px"].update(m)
        self._save()
        return self.s["equity"], {c: q for c, q in self.s["qty"].items() if q}

    def submit(self, o: Order) -> Fill:
        """The move since the coin's last mark is booked on what was held before the price is replaced (it used to be dropped: $503 on a
        $9k GRASS short closed before the pass's first look, lane H). The new state is saved before it is kept: a save that fails leaves
        nothing here for a later save to write without its fill."""
        px = self.mids().get(o.coin)
        if not px:
            return Fill(o.coin, False, error="no price")
        s = {**self.s, "qty": dict(self.s["qty"]), "px": dict(self.s["px"])}
        cur = s["qty"].get(o.coin, 0.0)
        old = s["px"].get(o.coin)
        if cur and old:
            s["equity"] += cur * (px - old)
        qty = min(o.qty, abs(cur)) if o.reduce_only else o.qty
        s["qty"][o.coin] = cur + o.side * qty
        if abs(s["qty"][o.coin]) < 1e-12:
            del s["qty"][o.coin]
        s["equity"] -= qty * px * self.fill_cost_bp(o.coin) * 1e-4
        s["px"][o.coin] = px
        self._save(s)
        self.s.clear()                                        # in place: other objects keep a reference to it (the testnet venue's s)
        self.s.update(s)
        return Fill(o.coin, True, qty, px)


def _symbol(coin: str) -> str:
    return f"{coin}/USDC:USDC"


# ------------------------------------------------------------------ several orders in one signed action (ARCHITECTURE_REVIEW B5)
# Hyperliquid takes many orders in one signed "order" action and answers with one status per order, in order; they land in one block.
# Measured 2026-11-17: 2.1 s between consecutive testnet orders, most of it the round trip each order pays on its own.
# Off unless the owner creates BATCH_FILE. Testnet venues only: no mainnet class reads it.
BATCH_FILE = Path("state/testnet/BATCH")
BATCH_MAX = 40                # orders in one action: Hyperliquid weighs an action 1 + floor(orders / 40), and a lost answer leaves at most this many to look up
# What ccxt 4.5.45 does (ccxt/hyperliquid.py, read 2026-11-17), which is why create_orders itself is not called:
#   - create_order is create_orders with a list of one; each order's own params carry clientOrderId, reduceOnly and slippage, and when
#     one order has a client id all must. create_orders_request builds and signs that action and sends nothing.
#   - on the answer, handle_errors raises on the FIRST order the exchange refused and drops the other statuses, although the other
#     orders of that action went. The error's text is "hyperliquid " + the exchange's whole answer, so the statuses are read from it.
#   - create_orders_request cannot set Hyperliquid's expiresAfter ("a timestamp in milliseconds after which the action will be
#     rejected", exchange-endpoint docs); sign_l1_action can. The action is signed with one, so that an action whose answer never came
#     can be PROVEN dead: once the exchange's own clock is past it and the exchange knows none of its client ids, none can still land.
BATCH_EXPIRES_S = 15.0        # ccxt gives up on the answer after 10 s (its timeout); the action dies 5 s after that
BATCH_SETTLE_S = 3.0          # the exchange's clock must be this far past the expiry before an unknown client id is taken as never sent
BATCH_CLOCK_TRIES = 10        # looks at the exchange's clock, BATCH_CLOCK_WAIT_S apart, before giving up on the proof (nothing is then resent)
BATCH_CLOCK_WAIT_S = 2.0
LEG_FILLED, LEG_REFUSED, LEG_UNCONFIRMED, LEG_UNSENT = "filled", "refused", "unconfirmed", "unsent"


def batch_on(path: Optional[Path] = None) -> bool:
    """The owner's switch for sending a cycle's orders in one action. No file, no batching: every order goes through submit, as before."""
    return Path(BATCH_FILE if path is None else path).exists()


@dataclass(frozen=True)
class BatchLeg:
    """One order as it goes into a batch, already through its venue's checks: ccxt's symbol, the size to the venue's step, the mid to its
    tick, and the slippage ccxt moves that price by (what create_order is given for one order)."""
    order: Order
    sym: str
    amount: float
    price: float
    slippage: str = MAX_SLIPPAGE


@dataclass
class BatchResult:
    """What became of one order of a batch. LEG_FILLED: the exchange gave a size and a price. LEG_REFUSED: the exchange refused this order.
    LEG_UNCONFIRMED: it went, or may have, and what happened is not established: never resent, the owned client id reconciles it.
    LEG_UNSENT: established that it never reached the book and cannot any more, so the caller may send it on its own."""
    state: str
    filled: Optional[float] = None
    avg: Optional[float] = None
    oid: Optional[str] = None
    error: str = ""
    fee: Optional[float] = None      # set only when the fills were read to establish the order
    status: str = ""                 # Hyperliquid's order status name, when it was looked up by client id
    via: str = "answer"              # answer: the action's own answer. lookup: orderStatus and the fills, after no usable answer.
                                     # expired: unknown to the exchange after the action's expiry. unbuilt: the action was never signed


def _num(x) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


MAX_CLOCK_OFFSET_MS = 60_000         # cap clock-offset bump on batch expiresAfter (DST-6)
_CLOCK_OFFSET_TTL_S = 900.0          # remember a measured slow-PC clock offset for 15 min per address
_CLOCK_OFFSET_CACHE: Dict[str, Tuple[int, float]] = {}  # addr_lower -> (offset_ms, recorded_monotonic)


def _clamp_clock_offset(offset_ms: Optional[int]) -> int:
    try:
        v = int(offset_ms or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(v, MAX_CLOCK_OFFSET_MS))


def _cached_clock_offset(address: str) -> int:
    if not address:
        return 0
    entry = _CLOCK_OFFSET_CACHE.get(address.lower())
    if not entry:
        return 0
    offset_ms, at = entry
    if time.monotonic() - at > _CLOCK_OFFSET_TTL_S:
        _CLOCK_OFFSET_CACHE.pop(address.lower(), None)
        return 0
    return offset_ms


def _remember_clock_offset(address: str, offset_ms: int) -> None:
    if address and offset_ms > 0:
        _CLOCK_OFFSET_CACHE[address.lower()] = (_clamp_clock_offset(offset_ms), time.monotonic())


# ------------------------------------------------------------------ one fast signature per batch (W62 G-1)
# ccxt's sign_l1_action costs ~5 ms (pure-Python EIP-712 + ecdsa) and batch_request used to pay it twice: once inside
# create_orders_request, once again with expiresAfter. apex.live.live_signers.HyperliquidL1Signer signs the same digest in ~50 us.
# States, per exchange object (cached in ex.__dict__[_FAST_SIGNER_ATTR] as ONE tuple: the signer and the identity it was built under):
#   UNBUILT -> READY (a signer that passed the self-check) | FALLBACK (False: ccxt signs exactly as before, said once on stderr).
#   READY | FALLBACK -> UNBUILT whenever the exchange's signing identity changes (F6), then built again from the current settings.
# Invariants
#   F1 The wire action, nonce and expiresAfter are built by ccxt's own create_orders_request code, unchanged; only its throwaway first
#      signature is skipped (_NoSignProxy), and the action is then signed ONCE over the same (action, nonce, vault None, expiresAfter).
#   F2 Mainnet only: the fast signer's phantom-agent source is always "a"; a sandbox (testnet, source "b") exchange keeps ccxt.
#   F3 Before first use the fast signer and ccxt sign one probe action; both must recover to the key's own address, else FALLBACK.
#   F4 r and s go on the wire in ccxt's own format ("0x" + 64 hex digits), so the request bytes are what ccxt would have sent.
#   F5 Any error building the signer is FALLBACK, never a crash and never a key in a message; an error while signing a batch is raised
#      before anything is sent (send_batch reads it as "never signed").
#   F6 The cached state is used only while the exchange's identity is the one it was built under: the sandbox flags, a one-way
#      fingerprint of privateKey (never the key), walletAddress, and whether sign_l1_action is replaced on the instance. A later
#      set_sandbox_mode, a new key or wallet, or a replaced signer rebuilds (or falls back), so a stale signer never signs. The cache
#      is ONE attribute holding ONE tuple (signer or False, identity), written by a single assignment, so threads can never leave
#      signer X stored under identity Y; the identity is read again after a build and a build whose identity moved meanwhile is
#      neither cached nor used. A bare False (pinned by hand) stays FALLBACK: ccxt reads the live settings itself. An identity that
#      cannot be read is a FALLBACK for that batch only, cached as (False, None), which never matches: the next batch retries.
# Failure modes: a ccxt upgrade that changes its hash/encoding fails F3 (FALLBACK, loud); an exchange whose sign_l1_action was replaced
# on the instance (simulators, tests) keeps that replacement; no key or a non-ccxt exchange keeps ex.sign_l1_action.
_FAST_SIGNER_ATTR = "_apex_hl_fast_signer"     # False (pinned by hand) or the tuple (signer or False, identity or None)
_PROBE_NONCE = 1_700_000_000_000
_PROBE_ACTION = {"type": "order", "grouping": "na",
                 "orders": [{"a": 0, "b": True, "p": "1", "s": "1", "r": False, "t": {"limit": {"tif": "Ioc"}}, "c": "0x" + "0" * 32}]}
FAST_SIGNER_FALLBACKS: List[str] = []   # why each exchange object fell back to ccxt's signer (read by tests and the operator)


class _NoSignProxy:
    """ex as create_orders_request sees it, except that its sign_l1_action signs nothing (the action is signed once, afterwards).
    Every other attribute is ex's own, so the action, nonce and vault are exactly ccxt's; ex itself is never modified."""

    def __init__(self, ex) -> None:
        self._ex = ex

    def __getattr__(self, name):
        return getattr(self._ex, name)

    def sign_l1_action(self, action, nonce, vault=None, expires=None):
        return None


def _wire_sig(sig: Mapping) -> dict:
    return {"r": "0x%064x" % int(str(sig["r"]), 16), "s": "0x%064x" % int(str(sig["s"]), 16), "v": int(sig["v"])}


def _hl_sandbox(ex) -> bool:
    try:
        return bool((ex.options or {}).get("sandboxMode")) or bool(getattr(ex, "isSandboxModeEnabled", False))
    except Exception:
        return True                            # unreadable: treated as sandbox, so the mainnet-only fast signer is not used


def _signer_identity(ex) -> tuple:
    """What the fast signer was built from (F6). The key enters only as a one-way, domain-separated sha256 prefix: never the key."""
    key = getattr(ex, "privateKey", None)
    fp = (hashlib.sha256(b"apex.desk.execution.hl_fast_signer.key:" + key.encode("utf-8")).hexdigest()[:32]
          if isinstance(key, str) else type(key).__name__)
    wallet = getattr(ex, "walletAddress", None)
    return (_hl_sandbox(ex), fp, wallet.lower() if isinstance(wallet, str) else type(wallet).__name__,
            "sign_l1_action" in getattr(ex, "__dict__", {}))


def _read_identity(ex):
    try:
        return _signer_identity(ex)
    except Exception:                          # an identity that cannot be read is never "the same": FALLBACK, retried next batch
        return None


def _fast_hl_signer(ex):
    """The fast signer for this exchange object (built and checked once per signing identity, F6), or None: ccxt then signs exactly
    as before."""
    d = getattr(ex, "__dict__", {})
    state = d.get(_FAST_SIGNER_ATTR)           # read ONCE: (signer or False, identity) always travel together
    if state is False:
        return None                            # FALLBACK pinned by hand: ccxt signs from its live settings
    ident = _read_identity(ex)
    cached, cached_ident = state if isinstance(state, tuple) and len(state) == 2 else (None, None)
    if ident is not None and cached_ident is not None and cached_ident == ident:
        return cached or None
    signer, why = None, ""
    try:
        from ccxt.hyperliquid import hyperliquid as _CcxtHyperliquid
        key = getattr(ex, "privateKey", None)
        if not isinstance(ex, _CcxtHyperliquid):
            why = "not a ccxt hyperliquid exchange"
        elif ident is None:
            why = "the exchange's signing settings could not be read"
        elif "sign_l1_action" in ex.__dict__:
            why = "sign_l1_action is replaced on this exchange"
        elif _hl_sandbox(ex):
            why = "sandbox (testnet) exchange: the fast signer signs mainnet only"
        elif not isinstance(key, str) or not key.strip():
            why = "no private key"
        else:
            from ..live.live_signers import HyperliquidL1Signer, recover_hl_l1_signer
            fast = HyperliquidL1Signer(key)
            expires = _PROBE_NONCE + int(BATCH_EXPIRES_S * 1000)
            got = {recover_hl_l1_signer(_PROBE_ACTION, _PROBE_NONCE, _wire_sig(s), None, expires) for s in
                   (fast.sign_l1_action(_PROBE_ACTION, _PROBE_NONCE, None, expires),
                    ex.sign_l1_action(_PROBE_ACTION, _PROBE_NONCE, None, expires))}
            if got != {fast.address}:
                why = "self-check: the fast signature and ccxt's do not recover to the key's address"
            else:
                signer = fast
    except Exception as e:                     # eth/ccxt raise many types; the key is never echoed (type name only)
        why = f"could not build the fast signer ({type(e).__name__})"
    if ident is not None and _read_identity(ex) != ident:
        return None                            # the settings moved while building: the outcome may be the old settings'. ccxt
                                               # signs this batch from the live ones; nothing cached or said, next batch rebuilds
    again = isinstance(state, tuple) and len(state) == 2 and state[0] is False and state[1] is None
    if signer is None and not (ident is None and again):                   # an unreadable identity again: said once
        FAST_SIGNER_FALLBACKS.append(why)
        print(f"APEX WARNING: Hyperliquid batches signed by ccxt (~5 ms, slow path): {why}", file=sys.stderr, flush=True)
    try:
        ex.__dict__[_FAST_SIGNER_ATTR] = (signer or False, ident)        # ONE assignment: never signer X under identity Y
    except (AttributeError, TypeError):
        pass
    return signer


def batch_request(ex, legs: Sequence[BatchLeg], clock_offset_ms: int = 0) -> dict:
    """The one signed action for these legs: built by ccxt's create_orders_request, checked against the legs field by field, then signed
    with an expiry. Raises when the action is not exactly these orders. Nothing is sent here.
    With the fast signer (mainnet, F1-F5 above) ccxt builds the action without signing it and the action is signed once; otherwise ccxt
    builds and signs it, and it is signed again with the expiry, as before.
    clock_offset_ms: positive (exchange_ms - local_ms) added to expiresAfter so a slow local clock does not produce already-expired batches (DST-6)."""
    raw = [{"symbol": l.sym, "type": "market", "side": "buy" if l.order.side > 0 else "sell", "amount": l.amount, "price": l.price,
            "params": {"reduceOnly": l.order.reduce_only, "clientOrderId": l.order.cloid, "slippage": l.slippage}} for l in legs]
    fast = _fast_hl_signer(ex)
    req = ex.create_orders_request(raw) if fast is None else type(ex).create_orders_request(_NoSignProxy(ex), raw)
    action = req["action"]
    wire = action.get("orders")
    if (action.get("type") != "order" or action.get("grouping") != "na" or "builder" in action or req.get("vaultAddress")
            or not isinstance(wire, list) or len(wire) != len(legs) or len({l.order.cloid for l in legs}) != len(legs)):
        raise RuntimeError("the action built is not one plain order per leg")
    for l, w in zip(legs, wire):
        o = l.order
        bad = []
        if w.get("c") != o.cloid:
            bad.append("client id")
        if w.get("b") is not (o.side > 0):
            bad.append("side")
        if w.get("r") is not bool(o.reduce_only):
            bad.append("reduce-only")
        if w.get("t") != {"limit": {"tif": "Ioc"}}:
            bad.append("not immediate-or-cancel")
        size = _num(w.get("s"))
        if size is None or abs(size - l.amount) > 1e-9 * max(1.0, abs(l.amount)):
            bad.append("size")
        band = None if o.reduce_only else price_band_breach(o.mid, w.get("p"))      # the limit actually signed, not the one expected
        if band:
            bad.append(band)
        if bad:
            raise RuntimeError(f"the action built differs from the {o.coin} order: " + ", ".join(bad))
    expires = int(req["nonce"]) + int(BATCH_EXPIRES_S * 1000) + _clamp_clock_offset(clock_offset_ms)
    if fast is None:
        req["signature"] = ex.sign_l1_action(action, req["nonce"], None, expires)
    else:
        req["signature"] = _wire_sig(fast.sign_l1_action(action, req["nonce"], None, expires))
    req["expiresAfter"] = expires
    return req


def _answer_in(e: BaseException) -> Optional[dict]:
    """The exchange's own answer inside a ccxt error, or None. ccxt's text for an answered request is its id, a space and the body."""
    text = str(e)
    i = text.find("{")
    if i < 0:
        return None
    try:
        j = json.loads(text[i:])
    except ValueError:
        return None
    return j if isinstance(j, dict) else None


def _order_statuses(answer, n: int) -> Optional[list]:
    """The per-order statuses of an order action's answer, only when there is exactly one for each order sent."""
    try:
        if answer.get("status") != "ok" or answer["response"].get("type") != "order":
            return None
        statuses = answer["response"]["data"]["statuses"]
    except (AttributeError, KeyError, TypeError):
        return None
    return statuses if isinstance(statuses, list) and len(statuses) == n else None


def _from_status(s) -> BatchResult:
    if isinstance(s, dict) and isinstance(s.get("filled"), dict):
        f = s["filled"]
        return BatchResult(LEG_FILLED, _num(f.get("totalSz")), _num(f.get("avgPx")), None if f.get("oid") is None else str(f["oid"]))
    if isinstance(s, dict) and s.get("error") is not None:
        return BatchResult(LEG_REFUSED, error=str(s["error"]))
    oid = (s.get("resting") or {}).get("oid") if isinstance(s, dict) and isinstance(s.get("resting"), dict) else None
    return BatchResult(LEG_UNCONFIRMED, oid=None if oid is None else str(oid), error=f"accepted without a fill: {str(s)[:120]}")


def _looked_up(lookup: Callable[[dict], object], address: str, legs: Sequence[BatchLeg], since_ms: int) -> List[Optional[BatchResult]]:
    """What the exchange knows of each leg's client id: orderStatus by client id, and the account's fills since the action was built.
    None for a leg the exchange has no order for and no fill under. A leg whose look-up fails is LEG_UNCONFIRMED, never None."""
    try:
        fills = lookup({"type": "userFillsByTime", "user": address, "startTime": int(since_ms)})
        if not isinstance(fills, list) or len(fills) >= 2000:          # 2000 is the most one answer holds: more may exist, so nothing is concluded
            fills = None
    except Exception:                                        # requests and JSON raise many types; without the fills less is established
        fills = None
    out: List[Optional[BatchResult]] = []
    for l in legs:
        cloid = str(l.order.cloid).lower()
        try:
            r = lookup({"type": "orderStatus", "user": address, "oid": l.order.cloid})
            kind = r.get("status")
            inner = r.get("order") if kind == "order" else None
            if kind == "order" and not isinstance(inner, dict):
                raise ValueError("orderStatus without an order")
            if kind not in ("order", "unknownOid"):
                raise ValueError(f"orderStatus answered {str(kind)[:40]!r}")
        except Exception as e:                               # this leg stays unknown: not resent
            out.append(BatchResult(LEG_UNCONFIRMED, error=f"could not look the order up ({type(e).__name__})", via="lookup"))
            continue
        status = str(inner.get("status") or "") if inner else ""
        oid = (inner.get("order") or {}).get("oid") if inner else None
        got = [f for f in fills or [] if isinstance(f, dict) and (str(f.get("cloid") or "").lower() == cloid
                                                                  or (oid is not None and str(f.get("oid")) == str(oid)))]
        size = sum(_num(f.get("sz")) or 0.0 for f in got)
        if got and size > 0:
            oid = oid if oid is not None else got[0].get("oid")
            out.append(BatchResult(LEG_FILLED, size, sum((_num(f.get("sz")) or 0.0) * (_num(f.get("px")) or 0.0) for f in got) / size,
                                   None if oid is None else str(oid), fee=sum(_num(f.get("fee")) or 0.0 for f in got), status=status, via="lookup"))
        elif got:
            out.append(BatchResult(LEG_UNCONFIRMED, status=status, via="lookup", error="a fill under this client id has no size"))
        elif fills is None:
            out.append(BatchResult(LEG_UNCONFIRMED, oid=None if oid is None else str(oid), status=status, via="lookup",
                                   error=f"order status {status or 'unknown'}, and the fills could not be read"))
        elif not inner:
            out.append(None)
        elif status == "rejected" or status.endswith(("Rejected", "Canceled")) or status == "canceled":
            asked, rest = _num((inner.get("order") or {}).get("origSz")), _num((inner.get("order") or {}).get("sz"))
            if asked is not None and rest is not None and rest < asked:      # part of it traded before the rest was cancelled, and its fills are not in yet
                out.append(BatchResult(LEG_UNCONFIRMED, oid=None if oid is None else str(oid), status=status, via="lookup",
                                       error=f"order status {status} with {asked - rest:g} filled and no fill seen"))
            else:
                out.append(BatchResult(LEG_REFUSED, oid=None if oid is None else str(oid), error=f"order status {status}", status=status, via="lookup"))
        else:
            out.append(BatchResult(LEG_UNCONFIRMED, oid=None if oid is None else str(oid), status=status, via="lookup",
                                   error=f"order status {status or 'unknown'} with no fill seen"))
    return out


def _exchange_clock_ms(lookup: Callable[[dict], object], address: str) -> Optional[float]:
    try:
        return _num(lookup({"type": "clearinghouseState", "user": address}).get("time"))
    except Exception:
        return None


def _exchange_past(lookup: Callable[[dict], object], address: str, when_ms: int, sleep: Callable[[float], None]) -> bool:
    """True once the exchange's own clock (the time on its clearinghouse answer) is past when_ms. Our clock alone is not proof."""
    for k in range(BATCH_CLOCK_TRIES):
        if k:
            sleep(BATCH_CLOCK_WAIT_S)
        t = _exchange_clock_ms(lookup, address)
        if t is not None and t >= when_ms:
            return True
    return False


def send_batch(ex, legs: Sequence[BatchLeg], guard: Callable[[], None], lookup: Optional[Callable[[dict], object]] = None, address: str = "",
               sleep: Optional[Callable[[float], None]] = None, clock_ms: Optional[Callable[[], int]] = None,
               clock_offset_ms: Optional[int] = None) -> List[BatchResult]:
    """Sends the legs as one action and says what became of each, in order. It never sends an order twice and never sends one alone:
    a leg that provably did not go comes back LEG_UNSENT for the caller's one-by-one path.
    guard: the venue's testnet check, run just before the action goes; when it raises nothing is sent and the cycle stops, as in submit.
    lookup: the venue's info read (a body in, the parsed answer out), used only when the action's answer is missing or unusable."""
    legs = list(legs)
    sleep = sleep or time.sleep
    clock_ms = clock_ms or (lambda: int(time.time() * 1000))
    offset = _cached_clock_offset(address) if clock_offset_ms is None else _clamp_clock_offset(clock_offset_ms)
    try:
        req = batch_request(ex, legs, clock_offset_ms=offset)
    except Exception as e:                                   # nothing was signed or sent, so each order can still go on its own
        return [BatchResult(LEG_UNSENT, error=f"batch not built ({type(e).__name__}: {str(e)[:160]})", via="unbuilt") for _ in legs]
    guard()                                                  # outside the try: a failed check stops the cycle, and nothing is sent
    try:
        answer, fault = ex.privatePostExchange(req), ""
    except Exception as e:                                   # ccxt raises on one refused order as on a lost connection; the answer decides
        answer, fault = _answer_in(e), f"{type(e).__name__}: {str(e)[:160]}"
    statuses = _order_statuses(answer, len(legs))
    if statuses is not None:
        return [_from_status(s) for s in statuses]
    # No status for each order: the action may have gone, in whole, or not at all. Nothing is sent again until that is established.
    fault = fault or f"unexpected answer {str(answer)[:120]}"
    if lookup is None or not address:
        return [BatchResult(LEG_UNCONFIRMED, error=f"no answer for the batch ({fault}) and no way to look it up", via="lookup") for _ in legs]
    since = int(req["nonce"]) - 60_000                       # fills are matched by client id, so a wide window only guards against a clock that is off
    found = _looked_up(lookup, address, legs, since)
    unknown = [i for i, r in enumerate(found) if r is None]
    if unknown:
        dead_at = int(req["expiresAfter"]) + int(BATCH_SETTLE_S * 1000)
        # DST-6: when the venue explicitly rejected "Action expired", our local clock may already lag the exchange's clock.
        # Check the exchange clock first to measure the offset (so subsequent batches succeed) and avoid a useless 18 s local sleep.
        expired_err = "action expired" in fault.lower() or (isinstance(answer, dict) and "expired" in str(answer.get("response", "")).lower())
        proven = False
        if expired_err:
            exch_t = _exchange_clock_ms(lookup, address)
            if exch_t is not None:
                measured = int(exch_t - clock_ms())
                if measured > 0:
                    _remember_clock_offset(address, measured)
                if exch_t >= dead_at:
                    proven = True
        if not proven:
            sleep(max(0.0, (dead_at - clock_ms()) / 1000.0))
            proven = _exchange_past(lookup, address, dead_at, sleep)
        again = _looked_up(lookup, address, [legs[i] for i in unknown], since)      # after the expiry: what it knows now is final
        for i, r in zip(unknown, again):
            if r is not None:
                found[i] = r
            elif proven:
                found[i] = BatchResult(LEG_UNSENT, error=f"the batch never reached the book ({fault}); its action has expired", via="expired")
            else:
                found[i] = BatchResult(LEG_UNCONFIRMED, error=f"no answer for the batch ({fault}), and its expiry could not be confirmed on the exchange's clock", via="lookup")
    return found


def batch_groups(legs: Sequence[Tuple[int, BatchLeg]]) -> List[List[Tuple[int, BatchLeg]]]:
    """Splits (index, leg) pairs into actions: at most BATCH_MAX orders each, and never two orders in one market, so a close and the
    opening order that follows it (a flip) keep their order and the second is priced after the first has gone."""
    groups: List[List[Tuple[int, BatchLeg]]] = []
    for pair in legs:
        if not groups or len(groups[-1]) >= BATCH_MAX or any(l.order.coin == pair[1].order.coin for _, l in groups[-1]):
            groups.append([])
        groups[-1].append(pair)
    return groups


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

    def batches(self) -> bool:
        return batch_on()

    def _lookup(self, body: dict):
        r = self._post(HL_TESTNET_API + "/info", json=body, timeout=15)
        r.raise_for_status()
        return r.json()

    def submit_many(self, orders: Sequence[Order]) -> List[Fill]:
        """With BATCH_FILE: submit's own checks on each order, then those that pass go as one action (see send_batch). Without it, or for
        a single order, each goes through submit as before."""
        orders = list(orders)
        if len(orders) < 2 or not batch_on():
            return [self.submit(o) for o in orders]
        self._require_testnet()
        out: List[Optional[Fill]] = [None] * len(orders)
        legs: List[Tuple[int, BatchLeg]] = []
        for i, o in enumerate(orders):
            sym = _symbol(o.coin)
            try:
                amount = float(self.ex.amount_to_precision(sym, o.qty))
                price = float(self.ex.price_to_precision(sym, o.mid)) if amount > 0 else 0.0
                band = None if o.reduce_only or amount <= 0 else price_band_breach(o.mid, sent_price(self.ex, sym, o.mid, o.side))
            except Exception as e:                            # ccxt raises many types; none may stop the other orders
                out[i] = Fill(o.coin, False, error=f"{type(e).__name__}: {str(e)[:200]}")
                continue
            if amount <= 0:
                out[i] = Fill(o.coin, False, error="quantity rounds to zero")
            elif band:
                out[i] = Fill(o.coin, False, error=band)
            else:
                legs.append((i, BatchLeg(o, sym, amount, price)))
        address = str(getattr(self.ex, "walletAddress", "") or "").strip()
        for group in batch_groups(legs):
            for (i, l), r in zip(group, send_batch(self.ex, [l for _, l in group], self._require_testnet, self._lookup, address)):
                if r.state == LEG_UNSENT:                         # it provably did not go: this order's own send, as before
                    out[i] = self.submit(l.order)
                elif r.state == LEG_FILLED:
                    out[i] = Fill(l.order.coin, True, r.filled, r.avg)
                else:
                    out[i] = Fill(l.order.coin, False, error=("venue refused: " if r.state == LEG_REFUSED else "unconfirmed fill: reconcile before retry: ") + r.error[:200])
        return out


def _cloid(cycle_id: str, coin: str, leg: str) -> str:
    return "0x" + hashlib.sha256(f"{cycle_id}|{coin}|{leg}".encode()).hexdigest()[:32]


@dataclass
class Plan:
    orders: List[Order] = field(default_factory=list)
    skipped: Dict[str, str] = field(default_factory=dict)


MAX_SLICES = 5
SLICE_PAUSE_S = 12.0
MID_MAX_AGE_S = 10.0                 # OMS M1: default stale-mid cutoff when enabled (via max_mid_age_s= or APEX_MID_MAX_AGE_S)


def _env_mid_max_age() -> Optional[float]:
    raw = os.environ.get("APEX_MID_MAX_AGE_S", "").strip()
    if not raw:
        return None
    try:
        v = float(raw)
        return v if math.isfinite(v) and v > 0 else None
    except ValueError:
        return None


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
    One sweep of the book is what bounds capacity today (apex/hl_capacity.py); slicing lets the book refill between children.
    max_mid_age_s (OMS M1): when set (or via APEX_MID_MAX_AGE_S), refresh mids before any order whose quote is older than this many seconds.
    An opening order with no fresh quote is skipped as VENUE_SKIP; a reduce-only order still goes at the old mid."""

    def __init__(self, venue: Venue, band: float = 0.002, min_notional: float = 10.0, max_order_frac: float = 0.5,
                 slice_usd: Optional[float] = None, pause: Optional[Callable[[float], None]] = None, gate=None,
                 max_mid_age_s: Optional[float] = None, clock: Optional[Callable[[], float]] = None):
        """gate: an apex.live.order_gate.OrderGate, which may only remove planned orders. Should it fail, only reductions go."""
        self.venue, self.band, self.min_notional, self.max_order_frac = venue, band, min_notional, max_order_frac
        self.slice_usd, self.gate = slice_usd, gate
        self.pause = time.sleep if pause is None else pause
        self.clock = time.monotonic if clock is None else clock
        age = _env_mid_max_age() if max_mid_age_s is None else max_mid_age_s
        self.max_mid_age_s = float(age) if (age is not None and math.isfinite(float(age)) and float(age) > 0) else None

    def plan(self, d: RiskDecision, equity: float, pos: Dict[str, float], mids: Dict[str, float], tradable: Set[str],
             openable: Optional[Set[str]] = None) -> Plan:
        """openable: the markets the venue will open or add to (a venue with an openable() method; None: every tradable one). In a
        tradable market outside it only a reduction or a close is planned."""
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
            if _num(cur) is None or not math.isfinite(float(cur)):
                plan.skipped[c] = f"position {cur!r} is not a finite number"
                continue
            # A zero target is a close whatever equity reads: 0 * NaN or 0 * inf is NaN, which made a FLATTEN on a bad equity read
            # plan a NaN-sized opening order (blocked by the gate) instead of the reduce-only close.
            tgt = 0.0 if w == 0 else w * equity / px
            if not math.isfinite(tgt):
                plan.skipped[c] = f"target size not finite (weight {w!r}, equity {equity!r}): no order"
                continue
            closing = tgt == 0.0 and cur != 0.0
            if abs(tgt - cur) * px <= self.band * equity and not closing:   # <= so that "at target" is never an order
                continue
            may_open = openable is None or c in openable
            if cur * tgt < 0:                                 # flip: close first, then open the other side
                plan.orders.append(Order(c, 1 if cur < 0 else -1, abs(cur), True, px, _cloid(d.cycle_id, c, "close")))
                if may_open:
                    self._open(plan, d, c, tgt, px, equity, "open")
                else:
                    plan.skipped[c] = NOT_OPENABLE + ": closed, not opened on the other side"
            elif abs(tgt) < abs(cur):
                plan.orders.append(Order(c, 1 if cur < 0 else -1, abs(cur) - abs(tgt), True, px, _cloid(d.cycle_id, c, "reduce")))
            elif not may_open:
                plan.skipped[c] = NOT_OPENABLE
            else:
                self._open(plan, d, c, tgt - cur, px, equity, "add")
        first = getattr(self.venue, "first_open", None)      # mainnet's spot leg: the hedge short opens before the rest can take its margin
        plan.orders.sort(key=lambda o: (not o.reduce_only, o.coin != first))     # reductions first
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
        opener, openable = getattr(self.venue, "openable", None), None
        if callable(opener):
            try:
                openable = set(opener())
            except Exception:                                   # not known which markets may open: reductions only
                openable = set()
        plan = self.plan(d, equity, pos, mids, self.venue.tradable(), openable=openable)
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
                # Select from the immutable original plan: no duplicates, injected orders or reordering. Each order the gate passed
                # lets ONE planned order through: matched by equality alone, two equal planned orders both went when the gate had
                # passed one and blocked the other as a repeated client id (2026-12-09, docs/OMS_STATE_MACHINE.md CX-1).
                left = list(allowed)
                allowed = [o for o in original if o in left and not left.remove(o)]
            except Exception as e:                                          # any fault in the gate: reductions only
                allowed = [o for o in original if o.reduce_only]
                blocked = {o.coin: f"order gate failed ({type(e).__name__}: {str(e)[:120]}), so reductions only" for o in original if not o.reduce_only}
                gate = {"error": f"{type(e).__name__}: {str(e)[:200]}", "blocked": blocked}
            plan.skipped.update(blocked)
            plan.orders = allowed
        sent, fills = [], []
        try:                                                    # B5: a venue that batches now (the testnet copy behind its flag file)
            batch = bool(self.venue.batches())
        except Exception:                                       # unknown: one by one, as before
            batch = False
        waiting: List[Order] = []                               # whole orders held for one action; always empty unless the venue batches
        mid_at = self.clock()
        cur_mids: Dict[str, float] = dict(mids)
        refreshed_once = False

        def ensure_fresh(o: Order, force: bool = False) -> Tuple[Optional[Order], Optional[Fill]]:
            """OMS M1: refresh mids when older than max_mid_age_s (or forced after a slice pause). Reductions never block; openings without a fresh quote skip."""
            nonlocal mid_at, cur_mids, refreshed_once
            if not force and self.max_mid_age_s is None:
                return o, None
            age = self.clock() - mid_at
            if force or (refreshed_once and not cur_mids) or age > self.max_mid_age_s:
                try:
                    self.venue.refresh()
                    got_mids = self.venue.mids()
                    if isinstance(got_mids, Mapping) and got_mids:
                        cur_mids = {str(k): float(v) for k, v in got_mids.items() if _num(v) is not None}
                        mid_at = self.clock()
                        refreshed_once = True
                    else:
                        cur_mids = {}
                except Exception:
                    cur_mids = {}
            elif not refreshed_once:
                return o, None
            px = cur_mids.get(o.coin)
            if px is not None and math.isfinite(px) and px > 0:
                return Order(o.coin, o.side, o.qty, o.reduce_only, float(px), o.cloid), None
            if o.reduce_only:
                return o, None                                  # reductions never wait on a fresh mid
            return None, Fill(o.coin, False, error=f"{VENUE_SKIP}: mid {age:.1f}s old with no fresh quote")

        def flush() -> None:
            if waiting:
                to_send: List[Order] = []
                for w_ord in waiting:
                    fresh_o, skip_f = ensure_fresh(w_ord)
                    if skip_f is not None:
                        sent.append(w_ord)
                        fills.append(skip_f)
                    elif fresh_o is not None:
                        to_send.append(fresh_o)
                if to_send:
                    got = list(self.venue.submit_many(to_send))
                    if len(got) != len(to_send):
                        raise RuntimeError(f"the venue answered {len(got)} fills for {len(to_send)} orders")
                    sent.extend(to_send)
                    fills.extend(got)
                waiting.clear()
        for parent in plan.orders:
            kids = slices(parent, self.slice_usd)
            if batch and len(kids) == 1:                        # a sliced parent keeps its pauses and fresh mids: it goes alone, in its place
                waiting.append(kids[0])
                continue
            flush()
            for k, o in enumerate(kids):
                if k:
                    self.pause(SLICE_PAUSE_S)
                fresh_o, skip_f = ensure_fresh(o, force=bool(k))
                if skip_f is not None:
                    sent.append(o)
                    fills.append(skip_f)
                    continue
                o = fresh_o
                sent.append(o)
                fills.append(self.venue.submit(o))
        flush()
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
