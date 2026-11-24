"""The twin-listing arbitrage executor: both legs in one action, on the live feed, on paper (docs/ARCHITECTURE_REVIEW.md section D).

python -m apex.live.twin_exec --paper --loop              runs until stopped
python -m apex.live.twin_exec --paper --loop --minutes 30
python -m apex.live.twin_exec --compare                   this record against twin_tight's tape record
python -m apex.live.twin_exec                             prints the status file

PAPER ONLY. The one venue built here is PaperTwinVenue, which holds no key and signs nothing; the executor refuses any other
(ALLOWED_VENUES). The feed is public market data. A live venue is a registered change after twin_tight's 12-week verdict
(docs/HL_EDGE.md section 75), never a flag on this file.

What decides. The registered rule `twin_tight` (cluster 260), imported from apex/twin_tape.py and run as it stands: every decision is
taken by twin_tape.Book._step itself, fed the live quotes, with its _leg replaced by a note of the order it asked for. Its pairs, gap,
baseline (median of the last 180 closed 4-hour bars), entry 0.30 %, exit 0.10 %, the three-round-trips gate, the 5-day limit and the
leg size are read from that module and none is restated here.

Cadence. The rule decides on 5-minute steps, and it scored the same 5 minutes late, so it is NOT evaluated tick by tick: one decision
per pair per 5-minute step, as registered. The feed changes two things only. Prices: the decision at a step uses each leg's newest
live quote, no older than 2 s, where the tape rule takes a quote up to 30 s old; a step may wait up to those 30 s (WINDOW_MS) for both
legs to be fresh and is skipped after that, as the tape rule skips a step with no quote. Execution: both legs go in one
venue.submit_many call at the decision, where twin_tight on the tape rests each leg for up to 5 minutes (maker_exec policy B). So this
record is twin_tight's signals with both legs crossed at once: its entries can be set beside the tape's, its fills are a different
execution by design, and `compare` reports both.

Fees. The paper venue charges the standard builder taker fee, 9 bp a side (PAPER_FEE_BP, spec L5). The registered rule's gate, and
its tape record, use twin_tape's schedule: 0.9 bp where a market is in growth mode. Every fill and closed pair carries both
(fee_usd and net_usd at 9 bp, fee_reg_usd and net_reg_usd on the registered schedule), because they tell different stories: four
fees at 9 bp are 36 bp of a leg, more than the 20 bp between the rule's entry and exit, so a pair taken at the threshold loses on
the 9 bp figure and pays on the registered one. The daily loss stop reads the 9 bp equity, the stricter of the two.

What protects, and acts at once rather than on the 5-minute step:
  - a leg that did not fill: whatever the other leg filled is closed in the same call chain and the pair counted as failed;
  - any leg still to be closed is tried again on a fresh quote under a new order id each time, after 1 s, then 2, 4, up to a minute;
  - the daily loss stop: equity 3 % of the rule's $10,000 book under the day's start, seen twice a second apart, closes everything
    and opens nothing until the next UTC day;
  - HALT (state/twin_exec/HALT): no entries and no rule exits, as HALT means for the runners; the two protections above still fire;
  - caps on one pair's and on the whole book's gross, three failed pairs a day, a thin-book check before any pair is sent.
A disconnect drops every quote, so nothing is decided on a price from before the gap; positions are held through it.

Files in state/twin_exec/: decisions.jsonl (every 5-minute decision), fills.jsonl (every order and what came back), trades.jsonl
(closed pairs in twin_tape's trade shape, plus what the fees would have been on the registered schedule), events.jsonl, book.json,
paper_venue.json, status.json. Operator files: HALT, config.json (caps, read at start), DRILL_LEG_FAIL (the next pair's second leg is
refused once, to rehearse the unwind; the file is consumed).

Not modelled: margin (EWY and EWJ are isolated-only and are marked on every line; the measurement on a real account is still open),
size and tick rounding, funding in the paper equity (it is in each closed trade, from the recorded rates, as the tape book charges it).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import secrets
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

from .. import hl_xyz as x
from .. import twin_tape as tt
from ..compact import _try_lock
from ..desk.execution import MAX_SLIPPAGE, Fill, Order, Venue
from ..fsutil import replace_retry
from ..hl_maker import MAX_BBO_AGE_MS
from ..hl_recorder import MAX_BACKOFF_S, WS_URL, note

RULE = "twin_tight"                        # cluster 260. Its numbers live in twin_tape.RULES and nowhere in this file
STATE = Path("state/twin_exec")
LOG = Path("logs/twin_exec.log")
TAPE_BOOKS = Path("state/fund/statarb_shadow/tape_books.json")      # twin_tight's forward record on the tape (statarb_shadow.tape_books)
STALE_MS = 2_000                           # no order on a quote that arrived longer ago than this (FOUNDRY spec L5, 2026-11-17)
MAX_LAG_MS = 5_000                         # nor on one the exchange stamped this long before it arrived: this PC sleeps (142 of 336 hours,
                                           # deploy/README.md) and a socket read after a wake can hand over messages that are hours old
WINDOW_MS = MAX_BBO_AGE_MS                 # how long a 5-minute decision may wait for both legs to be fresh: the tape rule's own quote age
RETRY_MS = 1_000                           # first retry of a leg still to be closed (doubling to MAX_BACKOFF_S), and the gap between the loss stop's two looks
QUIET_S = 30                               # a feed silent this long is reconnected, as the recorder does
TICK_S = 1.0                               # the clock tick when no message arrives: a due decision, a retry and the stop do not wait for a quote
STATUS_S = 5.0
REFRESH_S = 3600                           # the baseline moves once per 4-hour bar; the bars on disk are refreshed by the hourly tick
REFRESH_RETRY_S = 60
QTY_TOL = 1e-6                             # a leg is whole, or flat, within this share of its size
DAILY_LOSS = 0.03                          # of the rule's book: the day-loss figure of hl_core_exec and of the mainnet pilot
ISOLATED_ONLY = frozenset({"xyz:EWY", "xyz:EWJ"})     # isolated margin only on the venue (ARCHITECTURE_REVIEW section D, 2026-11-17)
PAPER_FEE_BP = tt.TAKER_BP[False]          # the builder taker fee outside growth mode, 9 bp a side (spec L5). The registered schedule
                                           # charges 0.9 bp where a market is in growth mode; every fill records that figure beside this one
JOURNAL_MAX_BYTES = 50_000_000
DONE_KEEP = 400                            # order ids the paper venue remembers: enough to answer for any order still in doubt
MAX_BAD_NOTES = 20
NO_FUNDING = pd.DataFrame()

if len(set(tt.COINS)) != len(tt.COINS):    # a position is told apart by its coin, here and when a restart reads the venue's positions
    raise RuntimeError("a market is in two twin pairs: twin_exec tells a pair's legs apart by coin and cannot run on these pairs")


# ------------------------------------------------------------------------------------------------ the feed, as data
@dataclass
class Quote:
    coin: str
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    t: int                                 # the exchange's time on the message, ms
    recv: int                              # when it arrived here, ms

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    def ok(self) -> bool:
        return self.bid > 0 and self.ask > self.bid          # maker_exec.Market.quote's own test of a usable quote


class Board:
    """The newest quote per twin market, from the feed's `bbo` and `l2Book` messages (the shapes apex/hl_recorder.py records), and
    the levels behind the touch from the newest l2Book. `now` is the executor's clock: the board never reads one itself."""

    def __init__(self, coins: Sequence[str] = tt.COINS):
        self.coins: Tuple[str, ...] = tuple(coins)
        self.q: Dict[str, Quote] = {}
        self.depth: Dict[str, Tuple[int, List[Tuple[float, float]], List[Tuple[float, float]]]] = {}
        self.now = 0

    def on_message(self, msg: dict, recv_ms: int) -> Optional[str]:
        """The coin whose quote this message replaced, or None. Raises on a shape it cannot read; the caller counts those."""
        ch, d = msg.get("channel"), msg.get("data")
        if ch not in ("bbo", "l2Book") or d["coin"] not in self.coins:
            return None
        coin, t = d["coin"], int(d["time"])
        old = self.q.get(coin)
        if old is not None and t < old.t:
            return None                                       # an older message arriving late never replaces a newer quote
        if ch == "bbo":
            bid, ask = d["bbo"]
        else:
            bids, asks = ([(float(lv["px"]), float(lv["sz"])) for lv in side] for side in d["levels"])
            self.depth[coin] = (recv_ms, bids, asks)
            bid, ask = (d["levels"][0][0] if bids else None), (d["levels"][1][0] if asks else None)
        if not bid or not ask:
            self.q.pop(coin, None)                            # one side of the book is empty: there is no quote to trade on
            return None
        self.q[coin] = Quote(coin, float(bid["px"]), float(bid["sz"]), float(ask["px"]), float(ask["sz"]), t, recv_ms)
        return coin

    def fresh(self, coin: str, stale_ms: int = STALE_MS) -> Tuple[Optional[Quote], str]:
        """(quote, "") when it may be traded on, else (None, why)."""
        q = self.q.get(coin)
        if q is None:
            return None, "no quote"
        if not q.ok():
            return None, "crossed or empty quote"
        if self.now - q.recv > stale_ms:
            return None, f"stale quote: arrived {self.now - q.recv} ms ago"
        if q.recv - q.t > MAX_LAG_MS:
            return None, f"stale quote: the feed is {q.recv - q.t} ms behind"
        return q, ""

    def behind(self, coin: str, side: int, stale_ms: int = STALE_MS) -> List[Tuple[float, float]]:
        """Levels a taker of this side eats after the touch (asks for a buy), from an l2Book no older than the quote guard."""
        d = self.depth.get(coin)
        if d is None or self.now - d[0] > stale_ms:
            return []
        return d[2] if side > 0 else d[1]

    def clear(self) -> None:
        self.q.clear()
        self.depth.clear()


def take(q: Quote, behind: Sequence[Tuple[float, float]], side: int, qty: float, limit: float) -> Tuple[float, float]:
    """(quantity, cost) an immediate-or-cancel order gets: the touch first, then the recorded levels strictly behind it, never past
    its limit price and never more than is displayed."""
    top = (q.ask, q.ask_sz) if side > 0 else (q.bid, q.bid_sz)
    got = cost = 0.0
    for px, sz in [top] + [lv for lv in behind if side * (lv[0] - top[0]) > 0]:
        if side * (px - limit) > 0 or qty - got <= 1e-12:
            break
        n = min(qty - got, sz)
        got, cost = got + n, cost + n * px
    return got, cost


def ioc_limit(mid: float, side: int) -> float:
    """The price an order at this mid may pay: the desk's MAX_SLIPPAGE (0.5 %) from the mid, as every live venue here sends it."""
    return mid * (1 + side * float(MAX_SLIPPAGE))


def subscriptions(coins: Sequence[str]) -> List[dict]:
    return [{"method": "subscribe", "subscription": {"type": kind, "coin": c}} for c in coins for kind in ("bbo", "l2Book")]


def cloid(slot: int, pair: str, coin: str, leg: str) -> str:
    """Fixed by the decision it belongs to, so the same decision can never be sent as two different orders."""
    return "0x" + hashlib.sha256(f"twin_exec|{RULE}|{slot}|{pair}|{coin}|{leg}".encode()).hexdigest()[:32]


def _write_atomic(path: Path, text: str) -> None:
    """Write text to a unique temp file beside path, flush/fsync, then replace_retry (handles Windows WinError 5/32 locks)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        replace_retry(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------------------------------------ the paper venue
class PaperTwinVenue(Venue):
    """Fills at the live quote the board has just seen, in its own state file. No key, no request, nothing signed.

    An order is an immediate-or-cancel at 0.5 % from its mid: it takes the touch, then the levels behind it, up to what is displayed, so
    a thin book part-fills. It is refused on a missing or stale quote, when `fail` says so (how a test or a drill makes a leg fail),
    and when a reduce-only order has nothing to reduce. Every order in one submit_many call is priced from the same quotes, which is
    what one signed action landing in one block means on paper. The same order id twice is one order: the first answer is returned.
    Equity is cash plus positions at the last mid seen. Funding and margin are not modelled."""
    name = "paper-twin"

    def __init__(self, state_dir: Path, board: Board, equity: float = tt.BOOK_USD, fee_bp: float = PAPER_FEE_BP,
                 fail: Optional[Callable[[Order], Optional[str]]] = None):
        self.path = Path(state_dir) / "paper_venue.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.board, self.fee_bp, self.fail = board, float(fee_bp), fail
        self.refuse_once: Set[str] = set()                    # order ids the next call refuses (the DRILL_LEG_FAIL rehearsal)
        self.s = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"cash": float(equity), "qty": {}, "mark": {}, "done": {}}

    def _save(self) -> None:
        _write_atomic(self.path, json.dumps(self.s))

    def mids(self) -> Dict[str, float]:
        """The live mid of each quoted market; for one with no quote now, the last mid seen, so a held leg always has a value."""
        self.s["mark"].update({c: q.mid for c, q in self.board.q.items() if q.ok()})
        return dict(self.s["mark"])

    def tradable(self) -> Set[str]:
        return set(self.board.coins)

    def account(self) -> Tuple[float, Dict[str, float]]:
        m = self.mids()
        return self.s["cash"] + sum(q * m[c] for c, q in self.s["qty"].items()), dict(self.s["qty"])

    def fill_of(self, cloid: str) -> Optional[Fill]:
        """What this venue answered to that order id, or None if the order never arrived."""
        d = self.s["done"].get(cloid)
        return Fill(**d["fill"]) if d else None

    def fee_of(self, cloid: str) -> Optional[float]:
        d = self.s["done"].get(cloid)
        return float(d["fee_usd"]) if d else None

    def submit(self, o: Order) -> Fill:
        return self.submit_many([o])[0]

    def submit_many(self, orders: Sequence[Order]) -> List[Fill]:
        """One Fill per order, in order. Each order is checked on its own: a refused one does not stop the rest."""
        fills = [self._fill(o) for o in orders]
        self._save()
        return fills

    def _fill(self, o: Order) -> Fill:
        done = self.s["done"].get(o.cloid)
        if done is not None:
            return Fill(**done["fill"])
        f, fee = self._match(o)
        self.s["done"][o.cloid] = {"fill": asdict(f), "fee_usd": fee}
        for old in list(self.s["done"])[:-DONE_KEEP]:
            del self.s["done"][old]
        return f

    def _match(self, o: Order) -> Tuple[Fill, float]:
        if o.coin not in self.board.coins:
            return Fill(o.coin, False, error="not a twin market"), 0.0
        if o.cloid in self.refuse_once:
            self.refuse_once.discard(o.cloid)
            return Fill(o.coin, False, error="refused: leg-failure drill"), 0.0
        why = self.fail(o) if self.fail is not None else None
        if why:
            return Fill(o.coin, False, error=str(why)), 0.0
        q, why = self.board.fresh(o.coin)
        if q is None:
            return Fill(o.coin, False, error=why), 0.0
        if not (math.isfinite(o.qty) and o.qty > 0 and math.isfinite(o.mid) and o.mid > 0 and o.side in (1, -1)):
            return Fill(o.coin, False, error="not a valid order"), 0.0
        held = self.s["qty"].get(o.coin, 0.0)
        want = min(o.qty, max(-o.side * held, 0.0)) if o.reduce_only else o.qty
        if want <= 0:
            return Fill(o.coin, False, error="reduce-only: nothing to reduce"), 0.0
        got, cost = take(q, self.board.behind(o.coin, o.side), o.side, want, ioc_limit(o.mid, o.side))
        if got <= 0:
            return Fill(o.coin, False, error="nothing displayed inside the limit price"), 0.0
        fee = cost * self.fee_bp * 1e-4
        self.s["cash"] -= o.side * cost + fee
        left = held + o.side * got
        if abs(left) < 1e-12:
            self.s["qty"].pop(o.coin, None)
        else:
            self.s["qty"][o.coin] = left
        self.s["mark"][o.coin] = q.mid
        return Fill(o.coin, True, got, cost / got), fee


ALLOWED_VENUES = (PaperTwinVenue,)         # the executor runs on nothing else. Adding a venue here is a registered change, after the verdict


# ------------------------------------------------------------------------------------------------ the rule, asked
class _Live:
    """The one thing twin_tape.Book._step reads from a market: quote(t)."""

    def __init__(self, q: Quote):
        self.coin, self.q, self.mid = q.coin, q, q.mid

    def quote(self, t: int) -> Optional[dict]:
        return {"bid": self.q.bid, "ask": self.q.ask} if self.q.ok() else None


class _Asked(tt.Book):
    """twin_tape's own Book, asked what it would do at one step. _step is the registered code, untouched. It calls _leg once for each
    order it wants; here _leg fills nothing and notes the order, so the executor can send both together."""

    def __init__(self, growth: Dict[str, bool], key: str, pos: Optional[dict]):
        super().__init__(RULE, growth, {"last_t": None, "open": {key: pos} if pos else {}, "trades": []})
        self.orders: List[Tuple[str, int, float]] = []

    def _leg(self, m: _Live, t: int, side: int, qty: float) -> dict:
        self.orders.append((m.coin, side, qty))
        return {"px": m.mid, "mid": m.mid, "passive": 0.0, "wait_s": 0.0, "fee_usd": 0.0}


def ask_rule(growth: Dict[str, bool], base: dict, t: int, a: str, b: str, qa: Quote, qb: Quote, pos: Optional[dict]) -> Tuple[str, List[Tuple[str, int, float]], Optional[dict]]:
    """("enter" | "exit" | "hold" | "none", the orders the rule wants as (coin, side, qty), the position it would record on an entry)."""
    key = f"{a}|{b}"
    r = _Asked(growth, key, dict(pos) if pos else None)
    r._step({a: _Live(qa), b: _Live(qb)}, base, NO_FUNDING, t, a, b)
    if not r.orders:
        return ("hold" if pos else "none"), [], None
    return ("exit", r.orders, None) if pos else ("enter", r.orders, r.state["open"][key])


def gap_of(base: dict, t: int, a: str, b: str, mid_a: float, mid_b: float) -> Optional[float]:
    """The rule's gap, for the journal line only: no decision reads it (tests pin it to the gap Book._step stores on an entry)."""
    bs = base.get((a, b))
    if bs is None:
        return None
    i = int(bs.index.searchsorted(pd.Timestamp(t, unit="ms"), side="right")) - 1
    return None if i < 0 else math.log(mid_a / mid_b) - float(bs.iloc[i])


def load_inputs(now: Optional[pd.Timestamp] = None, root: Path = x.ROOT) -> Tuple[dict, pd.DataFrame, Dict[str, bool]]:
    """The rule's baseline, funding rates and growth-mode flags from the builder bars on disk, built as statarb_shadow.tape_books builds them."""
    d = x.load(now, root)
    return tt.baselines(d["H4"]), tt.funding_rates(d["H"]), {c: bool(d["growth"].get(c, True)) for c in tt.COINS}


# ------------------------------------------------------------------------------------------------ limits
@dataclass(frozen=True)
class Limits:
    pair_cap_usd: float = 2 * tt.LEG_USD * 1.05              # one pair's gross: the rule's two legs and 5 % for a price move
    total_cap_usd: float = tt.BOOK_USD                        # the whole book's gross: the rule's three pairs are $8,000 of this
    daily_loss_usd: float = DAILY_LOSS * tt.BOOK_USD
    max_failed_pairs: float = 3                               # failed pairs in one UTC day before entries stop for that day


def load_limits(path: Path) -> Limits:
    """config.json may set any of the limits. The rule's sizes and thresholds are not among them. A key it does not know, or a value
    that is not a finite number of zero or more, stops the start: a typing slip must not quietly leave a cap at its default."""
    if not Path(path).exists():
        return Limits()
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    known = {f.name for f in fields(Limits)}
    for k, v in raw.items():
        if k not in known:
            raise ValueError(f"{path}: unknown key {k!r}; expected one of {sorted(known)}")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{path}: {k} must be a finite number of zero or more, not {v!r}")
    return Limits(**{k: float(v) for k, v in raw.items()})


# ------------------------------------------------------------------------------------------------ the executor
def _new_state() -> dict:
    return {"rule": RULE, "started": None, "open": {}, "closing": {}, "slot": {}, "pending": None, "day": None, "day_start": None, "stopped": None,
            "failed_today": 0, "mismatch": None,
            "counts": {"entered": 0, "closed": 0, "failed_pairs": 0, "legged_exits": 0, "loss_stops": 0, "reconnects": 0, "bad_messages": 0}}


class TwinExecutor:
    """The decision and execution core. It is fed (message, time) and (time) and never opens a socket or reads a clock, so it runs the
    same under the feed loop and under a test. Every method that sends an order writes its intent to book.json first; a restart reads
    what the venue did with each order in doubt before anything else is sent."""

    def __init__(self, venue: Venue, board: Board, state_dir: Path = STATE, limits: Optional[Limits] = None, now_ms: Optional[int] = None):
        if not isinstance(venue, ALLOWED_VENUES):
            raise PermissionError(f"twin_exec runs on the paper venue only, not on {type(venue).__name__}")
        self.venue, self.board, self.dir = venue, board, Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lim = limits if limits is not None else load_limits(self.dir / "config.json")
        self.base: dict = {}
        self.F: pd.DataFrame = NO_FUNDING
        self.growth: Dict[str, bool] = {}
        self.connected = False
        self._breach: Optional[int] = None                    # when the day's loss was first seen past the stop
        self._waiting: Dict[str, str] = {}                    # why a pair's decision is still waiting in this step
        self._status_at = 0.0
        self._last: Dict[str, dict] = {}
        p = self.dir / "book.json"
        self.st = json.loads(p.read_text(encoding="utf-8")) if p.exists() else _new_state()
        if self.st.get("rule") != RULE:
            raise RuntimeError(f"{p} belongs to rule {self.st.get('rule')!r}, not {RULE}")
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        self.board.now = now
        if self.st["started"] is None:
            self.st["started"] = now
        self.first_slot = int(math.ceil(now / tt.STEP_MS) * tt.STEP_MS)
        self._recover(now)

    # ---- inputs and the feed's state
    def set_inputs(self, base: dict, F: pd.DataFrame, growth: Dict[str, bool]) -> None:
        self.base, self.F, self.growth = base, F, dict(growth)

    def on_connect(self, now: int) -> None:
        self.board.now = now
        self.connected = True
        self._event(now, "connected")

    def on_disconnect(self, now: int, why: str = "") -> None:
        """Every quote is dropped: nothing is decided, valued for a cap or filled on a price from before the gap."""
        self.board.now = now
        self.board.clear()
        self.connected = False
        self.st["counts"]["reconnects"] += 1
        self._event(now, "disconnected", why=why)
        self._save()
        self.write_status(now)

    def on_message(self, msg: dict, now: int) -> None:
        self.board.now = now
        try:
            coin = self.board.on_message(msg, now)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError) as e:       # one odd message must not end the loop
            self.bad_message(now, f"{type(e).__name__}: {str(e)[:80]}", msg)
            return
        if coin is not None:
            self._react(now)

    def bad_message(self, now: int, error: str, raw: object) -> None:
        """Counted always, written down for the first few: a feed that changes its format must not fill the disk."""
        self.st["counts"]["bad_messages"] += 1
        if self.st["counts"]["bad_messages"] <= MAX_BAD_NOTES:
            self._event(now, "bad_message", error=error, message=str(raw)[:160])

    def on_clock(self, now: int) -> None:
        self.board.now = now
        self._react(now)
        if now / 1000 - self._status_at >= STATUS_S:
            self.write_status(now)

    def _react(self, now: int) -> None:
        self._work_closing(now)
        self._loss_stop(now)
        self._decide_due(now)

    # ---- the 5-minute decision
    def _decide_due(self, now: int) -> None:
        slot = now // tt.STEP_MS * tt.STEP_MS
        late = now - slot > WINDOW_MS
        for a, b in tt.PAIRS:
            key = f"{a}|{b}"
            if self.st["slot"].get(key, -1) >= slot:
                continue
            (qa, why_a), (qb, why_b) = self.board.fresh(a), self.board.fresh(b)
            if not late and qa is not None and qb is not None:
                self.st["slot"][key] = slot
                self._waiting.pop(key, None)
                self._decide(slot, now, a, b, qa, qb)
            elif late:
                self.st["slot"][key] = slot
                if slot >= self.first_slot:                   # a step that began before this process did was never its to take
                    self._decision({"slot": slot, "now": now, "pair": key, "held": key in self.st["open"], "want": None, "action": "skip",
                                    "why": self._waiting.pop(key, None) or f"{a}: {why_a or 'fresh'}; {b}: {why_b or 'fresh'}"})
            else:
                self._waiting[key] = f"{a}: {why_a or 'fresh'}; {b}: {why_b or 'fresh'}"

    def _decide(self, slot: int, now: int, a: str, b: str, qa: Quote, qb: Quote) -> None:
        key = f"{a}|{b}"
        gap = gap_of(self.base, slot, a, b, qa.mid, qb.mid)
        line = {"slot": slot, "now": now, "pair": key, "held": key in self.st["open"], "gap": gap,
                "a": [qa.bid, qa.ask, now - qa.recv], "b": [qb.bid, qb.ask, now - qb.recv]}
        if gap is None:
            self._decision({**line, "want": None, "action": "none", "why": "no baseline for this pair yet"})
            return
        want, orders, pos = ask_rule(self.growth, self.base, slot, a, b, qa, qb, self.st["open"].get(key))
        line["want"] = want
        if want in ("none", "hold"):
            self._decision({**line, "action": want})
        elif want == "enter":
            why = self._entry_block(key, orders, {a: qa, b: qb})
            self._decision({**line, "action": "blocked" if why else "enter", **({"why": why} if why else {})})
            if not why:
                self._enter(slot, now, key, pos, orders, {a: qa, b: qb})
        elif self.halted():
            self._decision({**line, "action": "blocked", "why": "HALT"})
        else:
            self._decision({**line, "action": "exit"})
            self._begin_close(key, "rule", slot, now, gap)

    def halted(self) -> bool:
        return (self.dir / "HALT").exists()

    def _entry_block(self, key: str, orders: List[Tuple[str, int, float]], quotes: Dict[str, Quote]) -> Optional[str]:
        """Why this pair must not be opened now, or None. Every check can only take an entry away."""
        if self.halted():
            return "HALT"
        if self.st["mismatch"]:
            return "the venue's positions are not the book's: see mismatch in status.json"
        if self.st["stopped"] is not None and self.st["stopped"] == self.st["day"]:
            return "daily loss stop: flat until the next UTC day"
        if self.st["failed_today"] >= self.lim.max_failed_pairs:
            return f"{self.st['failed_today']} failed pairs today: no more entries until the next UTC day"
        if key in self.st["closing"]:
            return "a leg of this pair is still being closed"
        for coin, side, qty in orders:
            q = quotes[coin]
            if take(q, self.board.behind(coin, side), side, qty, ioc_limit(q.mid, side))[0] < qty * (1 - QTY_TOL):
                return f"thin book: {coin} does not show {qty:g} inside the limit price"
        _, held = self.venue.account()
        mids = self.venue.mids()
        if any(c not in mids for c in held):
            return "a held leg has no price to value it for the caps"
        new = sum(qty * quotes[coin].mid for coin, _, qty in orders)
        pair = new + sum(abs(held.get(c, 0.0)) * mids[c] for c in key.split("|") if c in held)
        if pair > self.lim.pair_cap_usd:
            return f"pair cap: ${pair:,.0f} gross would pass ${self.lim.pair_cap_usd:,.0f}"
        total = new + sum(abs(n) * mids[c] for c, n in held.items())
        if total > self.lim.total_cap_usd:
            return f"total cap: ${total:,.0f} gross would pass ${self.lim.total_cap_usd:,.0f}"
        return None

    # ---- orders
    def _enter(self, slot: int, now: int, key: str, pos: dict, wanted: List[Tuple[str, int, float]], quotes: Dict[str, Quote]) -> None:
        orders = [Order(coin, side, qty, False, quotes[coin].mid, cloid(slot, key, coin, "in")) for coin, side, qty in wanted]
        self.st["pending"] = {"key": key, "slot": slot, "pos": pos, "orders": [asdict(o) for o in orders]}
        self._save()                                          # the intent is on disk before anything is sent
        drill = self.dir / "DRILL_LEG_FAIL"
        if drill.exists():
            drill.unlink()
            self.venue.refuse_once.add(orders[-1].cloid)
            self._event(now, "drill", pair=key, refused=orders[-1].coin)
        self._settle_entry(now, self.venue.submit_many(orders))

    def _settle_entry(self, now: int, fills: Sequence[Fill]) -> None:
        p = self.st["pending"]
        key, pos = p["key"], p["pos"]
        orders = [Order(**o) for o in p["orders"]]
        legs = [self._leg(o, f, 0.0, now, key, "in") for o, f in zip(orders, fills)]
        self.st["pending"] = None
        if all(leg["qty"] >= o.qty * (1 - QTY_TOL) for leg, o in zip(legs, orders)):
            self.st["open"][key] = {**pos, "qty": [leg["qty"] for leg in legs], "in": legs}
            self.st["counts"]["entered"] += 1
            self._save()
            return
        self.st["counts"]["failed_pairs"] += 1                # a leg is missing or short: the pair is not a hedge, so none of it is kept
        self.st["failed_today"] += 1
        self._event(now, "failed_pair", pair=key, legs=[{"coin": o.coin, "asked": o.qty, "filled": leg["qty"], "error": f.error} for o, leg, f in zip(orders, legs, fills)])
        filled = [leg for leg in legs if leg["qty"] > 0]
        if filled:
            self.st["closing"][key] = self._closing(pos, filled, "failed_pair", p["slot"], pos["gap"])
        self._save()
        self._work_closing(now)                               # at once, on the quotes the entry was just sent on

    @staticmethod
    def _closing(pos: dict, legs: List[dict], why: str, slot: int, gap_out: Optional[float]) -> dict:
        return {"why": why, "sign": pos["sign"], "t": pos["t"], "gap": pos["gap"], "gap_out": gap_out, "slot": slot, "tries": 0, "last_try": 0, "pending": None,
                "legs": [{"coin": leg["coin"], "side": leg["side"], "qty": leg["qty"], "in": leg, "left": leg["qty"], "out": []} for leg in legs]}

    def _begin_close(self, key: str, why: str, slot: int, now: int, gap_out: Optional[float]) -> None:
        pos = self.st["open"].pop(key)
        self.st["closing"][key] = self._closing(pos, pos["in"], why, slot, gap_out)
        self._save()
        self._work_closing(now)

    def _work_closing(self, now: int) -> None:
        """Sends, in one call per pair, a reduce-only order for every leg still to be closed that has a fresh quote. A leg that stays
        open is tried again on a later quote under a new order id: the venue answered the last one, so nothing is sent blind."""
        for key in list(self.st["closing"]):
            c = self.st["closing"][key]
            if c["tries"] and now - c["last_try"] < min(RETRY_MS * 2 ** (c["tries"] - 1), MAX_BACKOFF_S * 1000):
                continue                                      # a venue that keeps refusing is not asked every second for ever
            orders = []
            for leg in c["legs"]:
                q = self.board.fresh(leg["coin"])[0] if leg["left"] > leg["qty"] * QTY_TOL else None
                if q is not None:
                    orders.append(Order(leg["coin"], -leg["side"], leg["left"], True, q.mid, cloid(c["slot"], key, leg["coin"], f"out{c['tries']}")))
            if not orders:
                continue
            c["tries"], c["last_try"], c["pending"] = c["tries"] + 1, now, [asdict(o) for o in orders]
            self._save()
            self._settle_close(key, now, self.venue.submit_many(orders))

    def _settle_close(self, key: str, now: int, fills: Sequence[Fill]) -> None:
        c = self.st["closing"][key]
        orders, c["pending"] = [Order(**o) for o in c["pending"]], None
        for o, f in zip(orders, fills):
            leg = next(g for g in c["legs"] if g["coin"] == o.coin)
            out = self._leg(o, f, leg["side"] * leg["left"], now, key, "out")
            if out["qty"] > 0:
                leg["out"].append(out)
                leg["left"] = max(leg["left"] - out["qty"], 0.0)
        if any(leg["left"] > leg["qty"] * QTY_TOL for leg in c["legs"]):
            if c["why"] == "rule" and not c.get("legged"):
                c["legged"] = True                            # an exit that did not close both legs together
                self.st["counts"]["legged_exits"] += 1
            self._save()
            return
        self._append("trades.jsonl", self._trade(key, c, now))
        del self.st["closing"][key]
        self.st["counts"]["closed"] += 1
        self._save()

    def _leg(self, o: Order, f: Fill, before: float, now: int, key: str, leg: str) -> dict:
        """What one order did, journalled. `before` is the signed position the book expected in that market when the order went.
        A venue that says an order was taken but not how much (filled_qty None) is answered from its positions, never assumed."""
        qty = 0.0
        if f.ok and f.filled_qty is None:
            have = self.venue.account()[1].get(o.coin, 0.0)
            qty = max(0.0, min(o.qty, o.side * (have - before)))
        elif f.ok:
            qty = float(f.filled_qty)
        px = float(f.avg_px) if f.ok and f.avg_px is not None else o.mid
        reg = tt.TAKER_BP[bool(self.growth.get(o.coin, True))] * 1e-4 * qty * px      # what twin_tape's Book would charge a taker here
        paid = self.venue.fee_of(o.cloid) if qty > 0 else 0.0
        out = {"coin": o.coin, "side": o.side, "qty": qty, "px": px, "mid": o.mid, "passive": 0.0, "wait_s": 0.0,
               "fee_usd": reg if paid is None else float(paid), "fee_reg_usd": reg, "isolated": o.coin in ISOLATED_ONLY}
        self._append("fills.jsonl", {"now": now, "pair": key, "leg": leg, **asdict(o), "ok": f.ok, "filled_qty": qty, "avg_px": px if qty > 0 else None,
                                     "error": f.error, "fee_usd": out["fee_usd"], "fee_reg_usd": reg, "isolated": out["isolated"],
                                     "cost_bp": o.side * (px - o.mid) / o.mid * 1e4 if qty > 0 else None})
        return out

    def _trade(self, key: str, c: dict, now: int) -> dict:
        """A closed pair with twin_tape's trade fields, defined as Book._step defines them, so the two records add up the same way."""
        rows = []
        for leg in c["legs"]:
            n = sum(o["qty"] for o in leg["out"])
            rows.append((leg, sum(o["qty"] * o["px"] for o in leg["out"]) / n, sum(o["qty"] * o["mid"] for o in leg["out"]) / n))
        price = sum(g["side"] * (px - g["in"]["px"]) * g["qty"] for g, px, _ in rows)
        mid = sum(g["side"] * (m - g["in"]["mid"]) * g["qty"] for g, _, m in rows)
        fees = sum(g["in"]["fee_usd"] + sum(o["fee_usd"] for o in g["out"]) for g, _, _ in rows)
        reg = sum(g["in"]["fee_reg_usd"] + sum(o["fee_reg_usd"] for o in g["out"]) for g, _, _ in rows)
        fund = sum(tt.held_funding(self.F, g["coin"], g["side"], g["qty"] * g["in"]["mid"], c["t"], c["slot"]) for g, _, _ in rows)
        return {"pair": key, "sign": c["sign"], "open": c["t"], "close": c["slot"], "closed_at": now, "gap_in": c["gap"], "gap_out": c["gap_out"],
                "mid_usd": mid, "spread_usd": mid - price, "fee_usd": fees, "funding_usd": fund, "net_usd": price - fees + fund,
                "fee_reg_usd": reg, "net_reg_usd": price - reg + fund, "why": c["why"], "tries": c["tries"], "legs": len(rows),
                "isolated": sorted(g["coin"] for g, _, _ in rows if g["coin"] in ISOLATED_ONLY)}

    # ---- the daily loss stop
    def _loss_stop(self, now: int) -> None:
        equity, _ = self.venue.account()
        day = time.strftime("%Y-%m-%d", time.gmtime(now / 1000))
        if self.st["day"] != day:
            self.st.update(day=day, day_start=equity, failed_today=0)
            self._breach = None
            self._save()
        if self.st["stopped"] == day:
            return
        if equity - self.st["day_start"] > -self.lim.daily_loss_usd:
            self._breach = None
            return
        if self._breach is None:
            self._breach = now                                # one bad quote must not flatten the book: the loss has to be seen twice
            return
        if now - self._breach < RETRY_MS:
            return
        self.st["stopped"] = day
        self.st["counts"]["loss_stops"] += 1
        self._event(now, "loss_stop", day_pnl=equity - self.st["day_start"], limit=self.lim.daily_loss_usd, pairs=sorted(self.st["open"]))
        for key in list(self.st["open"]):
            self._begin_close(key, "loss_stop", now // tt.STEP_MS * tt.STEP_MS, now, None)
        self._save()

    # ---- a restart
    def _recover(self, now: int) -> None:
        """Before anything new is sent: every order whose answer was not written down is looked up at the venue and settled as if the
        answer had just come. Then the venue's positions are set against the book's; a difference stops entries until it is cleared."""
        if self.st["pending"]:
            orders = [Order(**o) for o in self.st["pending"]["orders"]]
            self._event(now, "recovered", order="entry", pair=self.st["pending"]["key"])
            self._settle_entry(now, [self._landed(o) for o in orders])
        for key in list(self.st["closing"]):
            c = self.st["closing"][key]
            if c["pending"]:
                self._event(now, "recovered", order="close", pair=key)
                self._settle_close(key, now, [self._landed(Order(**o)) for o in c["pending"]])
        want: Dict[str, float] = {}
        for pos in self.st["open"].values():
            for leg in pos["in"]:
                want[leg["coin"]] = leg["side"] * leg["qty"]
        for c in self.st["closing"].values():
            for leg in c["legs"]:
                want[leg["coin"]] = leg["side"] * leg["left"]
        have = self.venue.account()[1]
        off = {c: {"book": want.get(c, 0.0), "venue": have.get(c, 0.0)} for c in sorted(set(want) | set(have))
               if abs(want.get(c, 0.0) - have.get(c, 0.0)) > QTY_TOL * max(abs(want.get(c, 0.0)), abs(have.get(c, 0.0)))}
        if off != (self.st["mismatch"] or {}):
            self.st["mismatch"] = off or None
            self._event(now, "mismatch" if off else "mismatch_cleared", positions=off)
        self._save()

    def _landed(self, o: Order) -> Fill:
        """The venue's own answer for an order in doubt. Where it has none, the order is taken as unanswered and _leg reads the position."""
        f = self.venue.fill_of(o.cloid)
        return f if f is not None else Fill(o.coin, True, None, None, "no answer on record: read from the position")

    # ---- files
    def _append(self, name: str, row: dict) -> None:
        path = self.dir / name
        if path.exists() and path.stat().st_size > JOURNAL_MAX_BYTES:
            replace_retry(path, path.with_suffix(".jsonl.1"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def _decision(self, line: dict) -> None:
        self._last[line["pair"]] = line
        self._append("decisions.jsonl", line)
        self._save()                                          # the step is marked taken on disk, so a restart does not take it twice

    def _event(self, now: int, what: str, **more) -> None:
        self._append("events.jsonl", {"now": now, "utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now / 1000)), "event": what, **more})

    def _save(self) -> None:
        _write_atomic(self.dir / "book.json", json.dumps(self.st))

    def write_status(self, now: int) -> dict:
        self._status_at = now / 1000
        equity, held = self.venue.account()
        out = {"ran": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now / 1000)), "rule": RULE, "venue": self.venue.name, "paper": True,
               "connected": self.connected, "halt": self.halted(), "equity": equity,
               "baseline_at": {f"{a}|{b}": str(s.index[-1]) for (a, b), s in self.base.items()},      # the newest 4-hour bar the gap is measured from
               "day": self.st["day"], "day_pnl": None if self.st["day_start"] is None else equity - self.st["day_start"],
               "loss_stop_usd": self.lim.daily_loss_usd, "stopped": self.st["stopped"] is not None and self.st["stopped"] == self.st["day"],
               "limits": asdict(self.lim), "counts": self.st["counts"], "failed_today": self.st["failed_today"], "mismatch": self.st["mismatch"],
               "positions": held, "isolated_only": sorted(c for c in held if c in ISOLATED_ONLY),
               "open": [{"pair": k, "side": "short a, long b" if p["sign"] > 0 else "long a, short b", "since": p["t"], "gap_at_entry": p["gap"]} for k, p in self.st["open"].items()],
               "closing": [{"pair": k, "why": c["why"], "tries": c["tries"], "left": {g["coin"]: g["left"] for g in c["legs"]}} for k, c in self.st["closing"].items()],
               "quotes": {c: {"bid": q.bid, "ask": q.ask, "age_ms": now - q.recv, "lag_ms": q.recv - q.t} for c, q in sorted(self.board.q.items())},
               "last_decision": self._last}
        _write_atomic(self.dir / "status.json", json.dumps(out, indent=1))
        return out


# ------------------------------------------------------------------------------------------------ the socket loop
def _own(fn: Callable, *a) -> None:
    """The executor's side of the loop. A failure there (a state file that cannot be written, say) is not a dropped connection and must
    not be answered with a reconnect: it ends the loop, and the next start reads from the venue what became of any order in doubt."""
    try:
        fn(*a)
    except OSError as e:
        raise RuntimeError(f"twin_exec could not keep its state: {type(e).__name__}: {str(e)[:160]}") from e


async def feed(ex: TwinExecutor, connect: Optional[Callable] = None, minutes: Optional[float] = None, inputs: Callable = load_inputs,
               clock: Callable[[], float] = time.time, sleep: Callable = asyncio.sleep) -> dict:
    """Connects, subscribes, hands every message and a clock tick to the executor, and reconnects with a doubling wait (1 s to
    MAX_BACKOFF_S). The wait goes back to 1 s only once data flows again, so a server that accepts and drops is not hammered.
    `connect` is a stand-in for websockets.connect in tests; `inputs` loads the rule's baseline off the event loop."""
    import websockets
    if connect is None:
        def connect():
            return websockets.connect(WS_URL, ping_interval=20, max_size=2 ** 24)
    ms = lambda: int(clock() * 1000)
    stop_at = clock() + minutes * 60 if minutes else None
    running = lambda: stop_at is None or clock() < stop_at
    backoff, reconnects, loaded = 1, 0, None

    async def refresh() -> None:
        nonlocal loaded
        if loaded is not None and clock() < loaded:
            return
        try:
            ex.set_inputs(*await asyncio.to_thread(inputs))
            loaded = clock() + REFRESH_S
        except Exception as e:                                # pandas, pyarrow and a missing file raise many types; the old baseline stays
            note(f"twin_exec: could not load the rule's baseline: {type(e).__name__}: {str(e)[:160]}", LOG)
            loaded = clock() + REFRESH_RETRY_S

    while running():
        try:
            await refresh()
            async with connect() as ws:
                for s in subscriptions(ex.board.coins):
                    await ws.send(json.dumps(s))
                _own(ex.on_connect, ms())
                last = ticked = clock()
                while running():
                    await refresh()
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=TICK_S)
                    except asyncio.TimeoutError:
                        if clock() - last > QUIET_S:
                            raise ConnectionError(f"no data for {QUIET_S} seconds")
                        _own(ex.on_clock, ms())
                        ticked = clock()
                        continue
                    last, backoff = clock(), 1
                    try:
                        msg = json.loads(raw)
                    except ValueError as e:                   # not JSON: counted, and the clock below still runs
                        _own(ex.bad_message, ms(), f"{type(e).__name__}: {str(e)[:80]}", raw)
                    else:
                        _own(ex.on_message, msg, ms())
                    if clock() - ticked >= TICK_S:
                        _own(ex.on_clock, ms())
                        ticked = clock()
        except (OSError, ConnectionError, websockets.WebSocketException, asyncio.IncompleteReadError) as e:
            ex.on_disconnect(ms(), f"{type(e).__name__}: {str(e)[:120]}")
            note(f"twin_exec: reconnecting in {backoff} s after {type(e).__name__}: {str(e)[:120]}", LOG)
            reconnects += 1
            await sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)
    ex.write_status(ms())
    return {"reconnects": reconnects, "counts": ex.st["counts"]}


# ------------------------------------------------------------------------------------------------ this record against the tape's
def _jsonl(path: Path) -> List[dict]:
    return [json.loads(s) for s in Path(path).read_text(encoding="utf-8").splitlines() if s.strip()] if Path(path).exists() else []


def compare(state: Path = STATE, tape: Path = TAPE_BOOKS) -> dict:
    """Same entries? What did execution cost? Sets this executor's pairs beside twin_tight's on the tape, over the span both cover:
    from this executor's first start to the tape book's last decision. An entry matches when pair and side agree and the two were
    opened within one 5-minute step. Costs are per leg in bp as twin_tape.evaluate prints them: (spread + fees) / leg size / 2."""
    state = Path(state)
    book = json.loads((state / "book.json").read_text(encoding="utf-8")) if (state / "book.json").exists() else _new_state()
    closed = _jsonl(state / "trades.jsonl")
    theirs = (json.loads(Path(tape).read_text(encoding="utf-8")) if Path(tape).exists() else {}).get(RULE) or {"trades": [], "open": {}, "last_t": None}
    since, until = book["started"], theirs["last_t"]
    if since is None or until is None or until <= since:
        return {"rule": RULE, "since": since, "until": until, "note": "no span covered by both records yet"}
    inside = lambda t: since <= t < until
    kept = [t for t in closed if t["why"] != "failed_pair" and inside(t["open"])]
    mine = [(t["pair"], t["sign"], t["open"]) for t in kept]
    mine += [(k, p["sign"], p["t"]) for k, p in {**book["open"], **{k: c for k, c in book["closing"].items() if c["why"] != "failed_pair"}}.items() if inside(p["t"])]
    tape_closed = [t for t in theirs["trades"] if inside(t["open"])]
    tape_all = [(t["pair"], t["sign"], t["open"]) for t in tape_closed] + [(k, p["sign"], p["t"]) for k, p in theirs["open"].items() if inside(p["t"])]
    left = list(tape_all)
    matched, exec_only = 0, []
    for m in mine:
        hit = next((t for t in left if t[0] == m[0] and t[1] == m[1] and abs(t[2] - m[2]) <= tt.STEP_MS), None)
        if hit is None:
            exec_only.append(m)
        else:
            left.remove(hit)
            matched += 1
    bp = lambda rows, fee: round(sum((t["spread_usd"] + t[fee]) / tt.LEG_USD / 2 * 1e4 for t in rows) / len(rows), 2) if rows else None
    usd = lambda rows, k: round(sum(t[k] for t in rows), 2)
    failed = [t for t in closed if t["why"] == "failed_pair" and inside(t["open"])]
    return {"rule": RULE, "since": since, "until": until, "tape_entries": len(tape_all), "exec_entries": len(mine), "matched": matched,
            "tape_only": [list(t) for t in left], "exec_only": [list(t) for t in exec_only],
            "exec_closed": len(kept), "tape_closed": len(tape_closed), "exec_failed_pairs": len(failed), "exec_failed_pairs_usd": usd(failed, "net_usd"),
            "exec_cost_bp_per_leg": bp(kept, "fee_usd"), "exec_cost_bp_per_leg_registered_fees": bp(kept, "fee_reg_usd"), "tape_cost_bp_per_leg": bp(tape_closed, "fee_usd"),
            "exec_net_usd": usd(kept, "net_usd"), "exec_net_usd_registered_fees": usd(kept, "net_reg_usd"), "tape_net_usd": usd(tape_closed, "net_usd")}


# ------------------------------------------------------------------------------------------------ entry point
def build(state: Path = STATE) -> TwinExecutor:
    """The one place a venue is made, and it is the paper one."""
    board = Board()
    return TwinExecutor(PaperTwinVenue(state, board), board, state)


def hold_lock(state: Path = STATE) -> Optional[int]:
    """One loop per state folder: two would trade one paper book twice. The operating system drops the lock with the process."""
    Path(state).mkdir(parents=True, exist_ok=True)
    fd = os.open(Path(state) / "loop.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        _try_lock(fd)
    except OSError:
        os.close(fd)
        return None
    return fd


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="The twin-listing arbitrage executor. Paper only.")
    ap.add_argument("--paper", action="store_true", help="required with --loop: the paper venue is the only one there is")
    ap.add_argument("--loop", action="store_true", help="run on the live feed until stopped")
    ap.add_argument("--minutes", type=float, help="with --loop: stop after this long")
    ap.add_argument("--compare", action="store_true", help="this record against twin_tight's tape record")
    a = ap.parse_args(argv)
    if a.compare:
        print(json.dumps(compare(STATE), indent=1))
        return 0
    if not a.loop:
        p = STATE / "status.json"
        print(p.read_text(encoding="utf-8") if p.exists() else "twin_exec has not run yet")
        return 0
    if not a.paper:
        ap.error("--loop needs --paper: this executor has a paper venue and no other")
    lock = hold_lock(STATE)
    if lock is None:
        print(f"another copy of twin_exec is running (it holds {STATE / 'loop.lock'}); this one exits", flush=True)
        return 3
    try:
        ex = build(STATE)
        note(f"twin_exec: started on paper, rule {RULE}, {len(tt.PAIRS)} pairs, limits {asdict(ex.lim)}", LOG)
        out = asyncio.run(feed(ex, minutes=a.minutes))
        note(f"twin_exec: finished {json.dumps(out)}", LOG)
    except BaseException as e:                                # including Ctrl-C: the reason the loop ended is what this log is for
        note(f"twin_exec: stopped by {type(e).__name__}: {str(e)[:200]}", LOG)
        raise
    finally:
        os.close(lock)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
