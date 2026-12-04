"""Pure core of the Binance spot / Hyperliquid perp pair executor (docs/design/bn_hl_pair_executor.md sections 2-4).

decide() takes the book's confirmed position per coin, one pass's market view, the kill-switch flags, the config, the targets and the
wall clock, and returns the ONE next order to send, or why nothing goes. It reads no clock, network or file: the same inputs give the
same order and the same client id. The executor (executor.py) does the I/O and feeds every answer back through apply_intent() and
apply_outcome(); replaying the journal through the same two functions rebuilds the state after a crash.

Units: base quantities and USDC values are exact Decimal. imb = spot + perp (perp <= 0): positive means more spot than perp short.
A Binance price x is USDT; its USDC value is x / fx, fx = USDCUSDT mid (USDT per USDC).

Multi-symbol risk envelope (every coin of the book shares it): each venue's margin <= max_venue_margin_frac on its own (no netting);
the whole book's gross notional (spot + perp, all coins, both venues) <= portfolio_lev_cap() x its equity (1x in production, always);
and each coin's own HL funding stop. The envelope is split across coins pro rata to their targets (desired_qty); openings stop at it
and every clip is sized inside it (_open_clip). Reductions, unwinds and FLATTEN are never blocked by any of it.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.desk.venue_spine import encode_client_id
from apex.fund import carry_forward_book as cfb

from .gate import MAX_PORTFOLIO_LEVERAGE

ZERO, ONE, BP = Decimal(0), Decimal(1), Decimal(10000)
D = cfb.D
DataError = cfb.DataError

BN, HL = "binance", "hyperliquid"
BUY, SELL = "BUY", "SELL"
DONE, UNKNOWN, UNSENT = "DONE", "UNKNOWN", "UNSENT"
OPEN, CLOSE, REPAIR = "OPEN", "CLOSE", "REPAIR"
LEAD, HEDGE, UNWIND = "lead", "hedge", "unwind"
FLAT, ENTERING, HELD, REBALANCING, EXITING, BROKEN = "FLAT", "ENTERING", "HELD", "REBALANCING", "EXITING", "BROKEN"
SEND, WAIT, IDLE = "SEND", "WAIT", "IDLE"
DEFENSE_GREEN, DEFENSE_AMBER, DEFENSE_RED, DEFENSE_BLACK = "GREEN", "AMBER", "RED", "BLACK"
_DEFENSE_RANK = {DEFENSE_GREEN: 0, DEFENSE_AMBER: 1, DEFENSE_RED: 2, DEFENSE_BLACK: 3}
HL_MIN_ORDER_USDC = Decimal(10)          # GROUND_TRUTH 1.1: $10 minimum order on Hyperliquid


def floor_to(x: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise DataError(f"step {step} is not positive")
    return (x / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to(x: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        raise DataError(f"step {step} is not positive")
    return (x / step).to_integral_value(rounding=ROUND_CEILING) * step


def dec_or_none(x: Any) -> Optional[Decimal]:
    return None if x is None else D(x)


# ------------------------------------------------------------------------------------------------ market view
@dataclass(frozen=True)
class Rules:
    """A venue's trading rules for one instrument. min_notional is in the venue's quote: USDT on Binance, USDC on Hyperliquid."""
    step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    tick: Optional[Decimal] = None
    max_qty: Optional[Decimal] = None


@dataclass(frozen=True)
class Book:
    """Best-first levels (price, quantity). recv_ms: receipt on the local monotonic clock. exch_ms: the venue's own time, if it gives one."""
    bids: Tuple[Tuple[Decimal, Decimal], ...]
    asks: Tuple[Tuple[Decimal, Decimal], ...]
    recv_ms: int
    exch_ms: Optional[int] = None

    @property
    def mid(self) -> Decimal:
        return (self.bids[0][0] + self.asks[0][0]) / 2

    @property
    def spread_bp(self) -> Decimal:
        return (self.asks[0][0] - self.bids[0][0]) / self.mid * BP


def make_book(bids: Sequence, asks: Sequence, recv_ms: int, exch_ms: Optional[int] = None) -> Book:
    """A checked book: positive levels, sorted best first, not crossed (carry_forward_book.check_book). Raises DataError."""
    b = [(D(p), D(q)) for p, q in bids]
    a = [(D(p), D(q)) for p, q in asks]
    cfb.check_book({"bids": b, "asks": a, "t": exch_ms}, "book")
    return Book(tuple(b), tuple(a), int(recv_ms), None if exch_ms is None else int(exch_ms))


@dataclass(frozen=True)
class CoinView:
    coin: str
    bn_symbol: str
    bn_base: str
    bn: Optional[Book] = None
    hl: Optional[Book] = None
    bn_rules: Optional[Rules] = None
    hl_rules: Optional[Rules] = None
    errors: Tuple[str, ...] = ()
    hl_liq_px: Optional[Decimal] = None             # Hyperliquid reported liquidationPx for this short perp
    daily_sigma: Optional[Decimal] = None           # fractional 1-day vol (e.g. 0.06 = 6%/day)
    hl_funding_h: Optional[Decimal] = None          # HL funding rate per hour as published (a short pays when it is negative)


@dataclass(frozen=True)
class MarginDefense:
    state: str
    d_sigma: Optional[Decimal] = None
    coin: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class Market:
    now_ms: int                                     # receipt clock of this view (monotonic ms)
    coins: Mapping[str, CoinView]
    fx: Optional[Decimal] = None                    # USDCUSDT mid: USDT per USDC
    fx_errors: Tuple[str, ...] = ()
    bn_free: Optional[Mapping[str, Decimal]] = None  # Binance free balance per asset; None = unread
    bn_baseline: Mapping[str, Decimal] = field(default_factory=dict)   # holdings before the executor's first trade: never sold
    hl_account_value: Optional[Decimal] = None
    hl_total_ntl: Optional[Decimal] = None
    venue_ok: Mapping[str, bool] = field(default_factory=lambda: {BN: True, HL: True})
    blockers: Tuple[str, ...] = ()                  # reasons no pair may open (reconcile, clock, foreign order, rate budget, ...)
    hl_margin_used: Optional[Decimal] = None        # clearinghouseState marginSummary.totalMarginUsed; None = unread


@dataclass(frozen=True)
class Flags:
    halt: bool = False
    flatten: bool = False
    reduce_only: bool = False


@dataclass(frozen=True)
class Config:
    env: str = "testnet"
    tag: str = "apex"
    clip_usdc: Decimal = Decimal("200")
    min_clip_usdc: Decimal = Decimal("30")
    pair_cap_usdc: Decimal = Decimal("1000")
    total_cap_usdc: Decimal = Decimal("3000")
    max_pairs: int = 3
    dust_usdc: Decimal = Decimal("20")
    lead_slip_bp: Decimal = Decimal("10")
    hedge_slip_bp: Decimal = Decimal("30")
    unwind_slip_bp: Decimal = Decimal("50")         # at most the shared HL path's 0.5 % (desk/execution.MAX_SLIPPAGE)
    max_legging_ms: int = 15000
    max_hedge_attempts: int = 4
    max_book_age_ms: int = 3000
    max_spread_bp: Optional[Decimal] = Decimal("30")
    max_entry_abs_basis_bp: Optional[Decimal] = Decimal("100")
    depth_frac: Decimal = Decimal("0.5")
    band_frac: Decimal = Decimal("0.10")
    lev_max_open: Decimal = Decimal("4.5")
    lev_trim: Decimal = Decimal("6")
    lev_target: Decimal = Decimal("3")
    liq_amber_sigma: Decimal = Decimal("4")         # d < 4 sigma: block openings
    liq_red_sigma: Decimal = Decimal("3")           # d < 3 sigma: proportionally trim both legs
    liq_black_sigma: Decimal = Decimal("2")         # d < 2 sigma: emergency reduce-only IOC on HL short FIRST
    liq_default_daily_sigma: Decimal = Decimal("0.06")
    liq_red_trim_frac: Decimal = Decimal("0.5")     # proportional cut in RED state when lev_trim alone isn't tighter
    max_venue_margin_frac: Optional[Decimal] = Decimal("0.80")   # per venue, independent: openings stop at this utilization
    hl_funding_stop_h: Optional[Decimal] = Decimal("0.004")      # 0.40 %/h: a short paying this much an hour is closed
    max_portfolio_leverage: Optional[Decimal] = None             # gross / equity, all coins, both venues; production: 1x if unset
    bn_fee_bp: Decimal = Decimal("10")
    allow_neutralize: bool = True
    lead_fail_limit: int = 3
    lead_cooldown_ms: int = 60000
    broken_cooldown_ms: int = 300000                # no new clip on a coin for this long after a broken pair was unwound
    first_leg: str = "auto"                         # auto | binance | hyperliquid
    max_orders_per_pass: int = 6                    # clips started per pass (their hedges are not counted)

    def to_json(self) -> Dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Config":
        base = cls()
        kw: Dict[str, Any] = {}
        for k, v in raw.items():
            if not hasattr(base, k):
                raise ValueError(f"unknown config key {k!r}")
            cur = getattr(base, k)
            if isinstance(cur, Decimal) or (cur is None and k in ("max_spread_bp", "max_entry_abs_basis_bp", "max_portfolio_leverage")):
                kw[k] = None if v is None else D(v)
            elif isinstance(cur, bool):
                if not isinstance(v, bool):
                    raise ValueError(f"config {k} must be true or false")
                kw[k] = v
            elif isinstance(cur, int):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError(f"config {k} must be an integer")
                kw[k] = v
            else:
                kw[k] = str(v)
        return replace(base, **kw)


# ------------------------------------------------------------------------------------------------ orders and the book's pairs
@dataclass(frozen=True)
class Intent:
    cloid: str
    venue: str
    coin: str
    symbol: str
    side: str
    qty: Decimal
    ref_px: Decimal              # the price it was sized from: Binance best ask/bid, HL mid
    limit_px: Optional[Decimal]  # Binance IOC limit (tick-rounded); None on HL (the shared HL path prices from ref_px and slip)
    slip_bp: Decimal
    reduce_only: bool
    role: str
    kind: str
    seq: int
    attempt: int
    ts_ms: int = 0               # venue stamp: Binance request timestamp; HL wall ms just before the send

    def to_json(self) -> Dict[str, Any]:
        return {k: (cfb.S(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, j: Mapping[str, Any]) -> "Intent":
        return cls(cloid=str(j["cloid"]), venue=str(j["venue"]), coin=str(j["coin"]), symbol=str(j["symbol"]), side=str(j["side"]),
                   qty=D(j["qty"]), ref_px=D(j["ref_px"]), limit_px=dec_or_none(j.get("limit_px")), slip_bp=D(j["slip_bp"]),
                   reduce_only=bool(j["reduce_only"]), role=str(j["role"]), kind=str(j["kind"]), seq=int(j["seq"]),
                   attempt=int(j["attempt"]), ts_ms=int(j.get("ts_ms") or 0))


@dataclass(frozen=True)
class Outcome:
    """What became of one order. DONE: terminal, with the quantity executed (0 when refused or an empty IOC). UNSENT: proven never
    executable. UNKNOWN: not established; the same id is looked up, never resent."""
    state: str
    filled: Decimal = ZERO
    avg_px: Optional[Decimal] = None
    base_delta: Optional[Decimal] = None   # Binance: signed change of the base holding net of a commission paid in the base asset
    fee: Decimal = ZERO
    fee_ccy: str = ""
    status: str = ""
    via: str = "answer"
    reason: str = ""
    venue_order_id: Optional[str] = None

    def to_json(self) -> Dict[str, Any]:
        return {k: (cfb.S(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}

    @classmethod
    def from_json(cls, j: Mapping[str, Any]) -> "Outcome":
        return cls(state=str(j["state"]), filled=D(j.get("filled") or "0"), avg_px=dec_or_none(j.get("avg_px")),
                   base_delta=dec_or_none(j.get("base_delta")), fee=D(j.get("fee") or "0"), fee_ccy=str(j.get("fee_ccy") or ""),
                   status=str(j.get("status") or ""), via=str(j.get("via") or ""), reason=str(j.get("reason") or ""),
                   venue_order_id=None if j.get("venue_order_id") is None else str(j["venue_order_id"]))


@dataclass(frozen=True)
class Clip:
    seq: int
    kind: str
    lead: str
    qty: Decimal
    started_wall_ms: int

    def to_json(self) -> Dict[str, Any]:
        return {"seq": self.seq, "kind": self.kind, "lead": self.lead, "qty": cfb.S(self.qty), "started_wall_ms": self.started_wall_ms}

    @classmethod
    def from_json(cls, j: Mapping[str, Any]) -> "Clip":
        return cls(int(j["seq"]), str(j["kind"]), str(j["lead"]), D(j["qty"]), int(j["started_wall_ms"]))


@dataclass
class Pair:
    coin: str
    spot: Decimal = ZERO
    perp: Decimal = ZERO
    seq: int = 0
    clip: Optional[Clip] = None
    attempts: Dict[str, int] = field(default_factory=dict)
    pending: Dict[str, Intent] = field(default_factory=dict)
    broken: bool = False
    lead_fails: int = 0
    cooldown_until_wall_ms: int = 0
    fees_usdt: Decimal = ZERO
    fees_usdc: Decimal = ZERO
    orders: int = 0


@dataclass(frozen=True)
class Decision:
    kind: str
    coin: str = ""
    intent: Optional[Intent] = None
    new_clip: Optional[Clip] = None
    reason: str = ""
    events: Tuple[Dict[str, Any], ...] = ()


def client_id(venue: str, cfg: Config, coin: str, seq: int, role: str, attempt: int) -> str:
    """Deterministic per order: the same clip, role and attempt give the same id after a restart (and the venue's own alphabet)."""
    return encode_client_id(venue, f"bnhl|{cfg.env}|{cfg.tag}|{coin}|c{seq}", coin, f"{role}{attempt}")


# ------------------------------------------------------------------------------------------------ small pure helpers
def imbalance(p: Pair) -> Decimal:
    return p.spot + p.perp


def coarse_lot(cv: CoinView) -> Decimal:
    a, b = cv.bn_rules.step, cv.hl_rules.step
    big, small = max(a, b), min(a, b)
    if (big / small) != (big / small).to_integral_value():
        raise DataError(f"{cv.coin}: lot steps {a} and {b} do not nest")
    return big


def px_usdc(cv: CoinView, fx: Optional[Decimal]) -> Optional[Decimal]:
    """USDC value of one unit of the coin, from the Binance mid and the FX rate; the HL mid when Binance or FX is unreadable."""
    if cv is not None and cv.bn is not None and fx:
        return cv.bn.mid / fx
    if cv is not None and cv.hl is not None:
        return cv.hl.mid
    return None


def spot_value_usdc(qty: Decimal, cv: CoinView, fx: Decimal) -> Decimal:
    return qty * cv.bn.mid / fx


def basis_bp(cv: CoinView, fx: Decimal) -> Decimal:
    """carry_forward_book._Ctx.basis_bp: HL perp mid over the Binance mid valued in USDC."""
    return (cv.hl.mid / (cv.bn.mid / fx) - ONE) * BP


def is_hedged(p: Pair, cv: Optional[CoinView], fx: Optional[Decimal], cfg: Config) -> bool:
    imb = abs(imbalance(p))
    if imb == 0:
        return True
    if cv is not None and cv.bn_rules is not None and cv.hl_rules is not None:
        try:
            if imb < coarse_lot(cv):
                return True
        except DataError:
            pass
    px = px_usdc(cv, fx) if cv is not None else None
    return px is not None and imb * px <= cfg.dust_usdc


def fresh(book: Optional[Book], now_ms: int, cfg: Config) -> bool:
    return book is not None and 0 <= now_ms - book.recv_ms <= cfg.max_book_age_ms


def depth_within(levels: Sequence[Tuple[Decimal, Decimal]], limit: Decimal, buying: bool) -> Decimal:
    """Visible quantity at prices no worse than limit (asks <= limit when buying, bids >= limit when selling)."""
    tot = ZERO
    for px, sz in levels:
        if (buying and px > limit) or (not buying and px < limit):
            break
        tot += sz
    return tot


def bn_limit(book: Book, side: str, slip_bp: Decimal, tick: Optional[Decimal]) -> Decimal:
    """IOC limit on Binance: the touch moved slip_bp against us, rounded to the tick toward the touch, so it never passes the band."""
    if side == BUY:
        px = book.asks[0][0] * (ONE + slip_bp / BP)
        return floor_to(px, tick) if tick else px
    px = book.bids[0][0] * (ONE - slip_bp / BP)
    return ceil_to(px, tick) if tick else px


def bn_sellable(p: Pair, cv: CoinView, mk: Market) -> Decimal:
    """I3: never more than the book bought, nor more than Binance shows free above the baseline (pre-existing coins are not ours)."""
    if mk.bn_free is None:
        return ZERO
    free = mk.bn_free.get(cv.bn_base, ZERO) - mk.bn_baseline.get(cv.bn_base, ZERO)
    return max(ZERO, min(p.spot, free))


def dust_ok(cv: CoinView, fx: Decimal, cfg: Config) -> Optional[str]:
    """Why dust_usdc cannot cover this coin's minimums and lot, or None. Any imbalance above dust must be tradable on either venue."""
    need = max(HL_MIN_ORDER_USDC, cv.bn_rules.min_notional / fx) * Decimal("1.5")
    if cfg.dust_usdc < need:
        return f"dust_usdc {cfg.dust_usdc} below 1.5x the venues' minimum order ({need.quantize(Decimal('0.01'))})"
    px = px_usdc(cv, fx)
    if px is not None and coarse_lot(cv) * px > cfg.dust_usdc:
        return "one coarse lot is worth more than dust_usdc"
    return None


# ------------------------------------------------------------------------------------------------ the decision
def _intent(cfg: Config, p: Pair, cv: CoinView, venue: str, side: str, qty: Decimal, slip: Decimal, role: str, kind: str,
            seq: int) -> Intent:
    attempt = p.attempts.get(role, 0) if p.clip is not None and p.clip.seq == seq else 0
    if venue == BN:
        ref = cv.bn.asks[0][0] if side == BUY else cv.bn.bids[0][0]
        lim = bn_limit(cv.bn, side, slip, cv.bn_rules.tick)
        sym, ro = cv.bn_symbol, False
    else:
        ref, lim, sym = cv.hl.mid, None, cv.coin
        ro = side == BUY                                     # I4: a perp buy only ever reduces the short
    return Intent(client_id(venue, cfg, cv.coin, seq, role, attempt), venue, cv.coin, sym, side, qty, ref, lim, slip, ro, role, kind,
                  seq, attempt)


def _venue_ready(venue: str, cv: CoinView, mk: Market, cfg: Config) -> Optional[str]:
    if not mk.venue_ok.get(venue, False):
        return f"{venue} unhealthy"
    book, rules = (cv.bn, cv.bn_rules) if venue == BN else (cv.hl, cv.hl_rules)
    if rules is None:
        return f"{venue} rules unread"
    if not fresh(book, mk.now_ms, cfg):
        return f"{venue} book stale"
    if venue == BN and mk.bn_free is None:
        return "binance balances unread"
    return None


def _order_ok(venue: str, side: str, qty: Decimal, cv: CoinView, whole_close: bool = False) -> Optional[str]:
    """Why the venue would refuse this size, or None."""
    if qty <= 0:
        return "rounds to zero"
    if venue == BN:
        r, book = cv.bn_rules, cv.bn
        px = book.asks[0][0] if side == BUY else book.bids[0][0]
        if qty < r.min_qty:
            return "below Binance minQty"
        if r.max_qty is not None and qty > r.max_qty:
            return "above Binance maxQty"
        if qty * px < r.min_notional:
            return "below Binance minNotional"
        return None
    if qty * cv.hl.mid < max(cv.hl_rules.min_notional, HL_MIN_ORDER_USDC) and not whole_close:
        return "below the HL $10 minimum"
    return None


def _resolve(p: Pair, cv: Optional[CoinView], mk: Market, fl: Flags, cfg: Config, wall_ms: int,
             reduce_only: bool = False) -> Decision:
    """The one unhedged pair: complete the clip (OPEN, in time) or reduce the excess leg; never blocked, never more than the excess.
    reduce_only (another pair's outcome is unknown): only the excess leg's reduction goes (a Binance sell or a reduce-only HL buy)."""
    coin = p.coin
    if cv is None or cv.bn_rules is None or cv.hl_rules is None:
        return Decision(WAIT, coin, reason="unhedged pair without market data or rules")
    imb = imbalance(p)
    clip = p.clip
    expired = clip is not None and wall_ms - clip.started_wall_ms > cfg.max_legging_ms
    exhausted = p.attempts.get(HEDGE, 0) >= cfg.max_hedge_attempts
    events: List[Dict[str, Any]] = []
    broken = p.broken
    if (expired or exhausted) and not broken:
        broken = True
        events.append({"event": "BROKEN", "coin": coin, "imbalance": cfb.S(imb),
                       "why": "legging window passed" if expired else "hedge refused too often"})
    md = coin_margin_defense(p, cv, mk, cfg)
    stressed = fl.halt or fl.flatten or fl.reduce_only or broken or md.state in (DEFENSE_RED, DEFENSE_BLACK)
    completing = clip is not None and clip.kind == OPEN and not stressed
    if imb > 0:
        reduce_opt = (BN, SELL, floor_to(min(imb, bn_sellable(p, cv, mk)), cv.bn_rules.step))
        complete_opt = (HL, SELL, floor_to(imb, cv.hl_rules.step))
    else:
        reduce_opt = (HL, BUY, floor_to(-imb, cv.hl_rules.step))
        complete_opt = (BN, BUY, floor_to(-imb, cv.bn_rules.step))
    order = [complete_opt, reduce_opt] if completing else [reduce_opt] + ([complete_opt] if cfg.allow_neutralize else [])
    if md.state in (DEFENSE_RED, DEFENSE_BLACK):
        # Under RED/BLACK margin defense, never increase HL short exposure via NEUTRALIZE_FALLBACK.
        order = [opt for opt in order if not (opt[0] == HL and opt[1] == SELL)]
    if reduce_only:
        order = [reduce_opt]
    why_not: List[str] = []
    for venue, side, qty in order:
        bad = _venue_ready(venue, cv, mk, cfg) or _order_ok(venue, side, qty, cv)
        if bad is None and venue == BN and side == BUY:
            usdt = (mk.bn_free or {}).get("USDT", ZERO)
            if qty * bn_limit(cv.bn, BUY, cfg.unwind_slip_bp, cv.bn_rules.tick) * (ONE + cfg.bn_fee_bp / BP) > usdt:
                bad = "not enough USDT"
        if bad:
            why_not.append(f"{venue} {side}: {bad}")
            continue
        is_reduce = (venue, side, qty) == reduce_opt
        role = UNWIND if (stressed or expired or exhausted) else HEDGE
        slip = cfg.unwind_slip_bp if role == UNWIND else cfg.hedge_slip_bp
        new_clip = None
        seq = clip.seq if clip is not None else p.seq + 1
        if clip is None:
            new_clip = Clip(seq, REPAIR, venue, qty, wall_ms)
        if not completing and not is_reduce:
            events.append({"event": "NEUTRALIZE_FALLBACK", "coin": coin, "why": "; ".join(why_not)})
        q = p if new_clip is None else replace(p, clip=new_clip, attempts={})
        it = _intent(cfg, q, cv, venue, side, qty, slip, role, clip.kind if clip else REPAIR, seq)
        return Decision(SEND, coin, it, new_clip, reason=("complete" if not is_reduce else "reduce") + f" imbalance {cfb.S(imb)}",
                        events=tuple(events))
    return Decision(WAIT, coin, reason="unhedged and no venue can take the order: " + "; ".join(why_not), events=tuple(events))


def _lev(mk: Market) -> Optional[Decimal]:
    if mk.hl_account_value is None or mk.hl_total_ntl is None or mk.hl_account_value <= 0:
        return None
    return mk.hl_total_ntl / mk.hl_account_value


# ------------------------------------------------------------------------------------------------ funding stop and venue margin caps
def funding_stop(cv: Optional[CoinView], cfg: Config) -> Optional[str]:
    """Why this pair's HL short must close on funding, or None. A short pays when the hourly rate is negative (GROUND_TRUTH 1); at
    hl_funding_stop_h or more (0.40 %/h, stack_exec.EMERGENCY_RATE) the pair goes to 0. An unread rate never fires a trade."""
    if cfg.hl_funding_stop_h is None or cv is None or cv.hl_funding_h is None or not cv.hl_funding_h.is_finite():
        return None
    if cv.hl_funding_h <= -cfg.hl_funding_stop_h:
        return (f"{cv.coin} HL funding {(cv.hl_funding_h * 100).quantize(Decimal('0.0001'))} %/h: the short pays at or past the "
                f"{(cfg.hl_funding_stop_h * 100).quantize(Decimal('0.01'))} %/h stop")
    return None


def bn_equity(pairs: Mapping[str, Pair], mk: Market) -> Optional[Tuple[Decimal, Decimal]]:
    """(free USDT, the book's own spot valued at the Binance bid) on Binance; None when a held coin has no book to value it. Coins held
    before the first trade (the baseline) are not the executor's and are left out."""
    if mk.bn_free is None:
        return None
    held = ZERO
    for c, p in pairs.items():
        if p.spot <= 0:
            continue
        cv = mk.coins.get(c)
        if cv is None or cv.bn is None:
            return None
        held += p.spot * cv.bn.bids[0][0]
    return mk.bn_free.get("USDT", ZERO), held


def venue_utilization(pairs: Mapping[str, Pair], mk: Market) -> Dict[str, Optional[Decimal]]:
    """Each venue's margin use as a fraction, measured on its own (no cross-venue netting). Hyperliquid: totalMarginUsed / accountValue.
    Binance spot (no margin): the share of the venue's capital in the book's coins, so 1 - cap stays in USDT for repairs and fees."""
    out: Dict[str, Optional[Decimal]] = {BN: None, HL: None}
    if mk.hl_margin_used is not None and mk.hl_account_value is not None and mk.hl_account_value > 0:
        out[HL] = max(ZERO, mk.hl_margin_used) / mk.hl_account_value
    eq = bn_equity(pairs, mk)
    if eq is not None and eq[0] + eq[1] > 0:
        out[BN] = eq[1] / (eq[0] + eq[1])
    return out


def margin_blockers(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> List[str]:
    """Openings stop when either venue is at or above max_venue_margin_frac. Production fails closed on an unread venue."""
    cap = cfg.max_venue_margin_frac
    if cap is None:
        return []
    why = []
    for v, u in sorted(venue_utilization(pairs, mk).items()):
        if u is None:
            if cfg.env == "production":
                why.append(f"{v} margin utilization unread")
        elif u >= cap:
            why.append(f"{v} margin utilization {(u * 100).quantize(Decimal('0.1'))} % at or above the {(cap * 100).quantize(Decimal('0.1'))} % cap")
    return why


# ------------------------------------------------------------------------------------------------ portfolio leverage envelope (1x prod)
def portfolio_lev_cap(cfg: Config) -> Optional[Decimal]:
    """The book's gross / equity cap: the config's, never above MAX_PORTFOLIO_LEVERAGE (1x) in production, 1x there when unset. A cap
    that is not a finite positive number is 0: nothing opens (it never sizes a reduction, desired_qty)."""
    cap = cfg.max_portfolio_leverage
    if cap is not None and (not isinstance(cap, Decimal) or not cap.is_finite() or cap <= 0):
        cap = ZERO
    if cfg.env == "production":
        return MAX_PORTFOLIO_LEVERAGE if cap is None else min(cap, MAX_PORTFOLIO_LEVERAGE)
    return cap


def portfolio_exposure(pairs: Mapping[str, Pair], mk: Market) -> Optional[Tuple[Decimal, Decimal]]:
    """(gross, equity) of the whole book in USDC: its own spot at the Binance bid plus HL's total perp notional, over free USDT plus that
    spot plus HL accountValue. None when any part is unread or not finite (NaN, Inf), or fx is not positive."""
    eq = bn_equity(pairs, mk)
    fx, av, ntl = mk.fx, mk.hl_account_value, mk.hl_total_ntl
    if eq is None or fx is None or av is None or ntl is None:
        return None
    if not all(isinstance(x, Decimal) and x.is_finite() for x in (fx, av, ntl, *eq)) or fx <= 0:
        return None
    usdt, held = eq
    return held / fx + abs(ntl), (usdt + held) / fx + av


def portfolio_leverage(pairs: Mapping[str, Pair], mk: Market) -> Optional[Decimal]:
    ex = portfolio_exposure(pairs, mk)
    return None if ex is None or ex[1] <= 0 else ex[0] / ex[1]


def portfolio_blockers(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> List[str]:
    """Openings stop at the portfolio cap, and whenever a cap applies but the exposure is unread (fail closed)."""
    cap = portfolio_lev_cap(cfg)
    if cap is None:
        return []
    lev = portfolio_leverage(pairs, mk)
    if lev is None:
        return ["portfolio leverage unread"]
    if lev >= cap:
        return [f"portfolio leverage {lev.quantize(Decimal('0.001'))}x at or above the {cap}x cap"]
    return []


def _portfolio_room(pairs: Mapping[str, Pair], mk: Market, cfg: Config, cv: CoinView, bn_lim: Decimal, lot: Decimal) -> Optional[Decimal]:
    """The largest opening clip the portfolio cap allows: the spot bought at its IOC limit plus fee and the perp at the mid plus the
    hedge band, so gross after the clip stays within cap x the equity left after paying for it. None: no cap; 0: exposure unread."""
    cap = portfolio_lev_cap(cfg)
    if cap is None:
        return None
    ex = portfolio_exposure(pairs, mk)
    if ex is None or cv.hl is None:
        return ZERO
    per = max(ONE, cap) * bn_lim * (ONE + cfg.bn_fee_bp / BP) / mk.fx + cv.hl.mid * (ONE + cfg.hedge_slip_bp / BP)
    return floor_to(max(cap * ex[1] - ex[0], ZERO) / per, lot)


def margin_per_notional(used: Optional[Decimal], ntl: Optional[Decimal], env: str = "testnet") -> Decimal:
    """Hyperliquid margin per unit of notional: conservative 1 (1x) in production so a single coin clip cannot
    overshoot max_venue_margin_frac using an account-average ratio; elsewhere the account's own ratio when it holds
    any, else 1 (1x), an upper bound since no HL position takes more margin than its notional."""
    if env == "production":
        return ONE
    if used is not None and ntl is not None and used > 0 and ntl > 0:
        return min(ONE, used / ntl)
    return ONE


def _margin_room(pairs: Mapping[str, Pair], mk: Market, cfg: Config, cv: CoinView, bn_lim: Decimal, lot: Decimal) -> Optional[Decimal]:
    """The largest opening clip both venues' margin caps allow, or None when no cap applies. Binance: USDT after the buy stays at least
    (1 - cap) of the venue's capital. Hyperliquid: conservative 1x margin bound (notional / equity) in production so no single coin clip
    can overshoot the ceiling; elsewhere the account's own margin per notional (1x when unknown)."""
    cap = cfg.max_venue_margin_frac
    if cap is None:
        return None
    q: Optional[Decimal] = None
    eq = bn_equity(pairs, mk)
    if eq is not None:
        usdt, held = eq
        room = usdt - (ONE - cap) * (usdt + held)
        q = floor_to(max(room, ZERO) / (bn_lim * (ONE + cfg.bn_fee_bp / BP)), lot)
    used, av = mk.hl_margin_used, mk.hl_account_value
    if used is not None and av is not None and cv.hl is not None:
        per = margin_per_notional(used, mk.hl_total_ntl, env=cfg.env)
        h = floor_to(max(cap * av - used, ZERO) / (per * cv.hl.mid), lot)
        q = h if q is None else min(q, h)
    return q


def coin_margin_defense(p: Pair, cv: Optional[CoinView], mk: Market, cfg: Config) -> MarginDefense:
    """Classify one pair's Hyperliquid short liquidation distance `d` in units of 1-day sigma.

    States: GREEN (d >= amber), AMBER (red <= d < amber, or stale HL book with liquidationPx: block openings,
    rely on exchange stop, never fire a blind trade), RED (black <= d < red: proportional two-leg clip trim),
    BLACK (d < black: emergency reduce-only IOC on HL short FIRST).
    """
    if p.perp >= 0 or cv is None or cv.hl_liq_px is None:
        return MarginDefense(DEFENSE_GREEN, None, p.coin, "")
    if cv.hl is None or not fresh(cv.hl, mk.now_ms, cfg) or cv.hl.mid <= 0:
        return MarginDefense(DEFENSE_AMBER, None, p.coin, f"{p.coin} stale HL book; holding on exchange stop")
    sigma = cv.daily_sigma if (cv.daily_sigma is not None and cv.daily_sigma > ZERO) else cfg.liq_default_daily_sigma
    if sigma <= 0:
        return MarginDefense(DEFENSE_AMBER, None, p.coin, f"{p.coin} non-positive sigma")
    dist_frac = max(ZERO, (cv.hl_liq_px - cv.hl.mid) / cv.hl.mid)
    d_sigma = dist_frac / sigma
    q_d = d_sigma.quantize(Decimal("0.01"))
    if d_sigma < cfg.liq_black_sigma:
        return MarginDefense(DEFENSE_BLACK, d_sigma, p.coin, f"{p.coin} liq distance {q_d}s < {cfg.liq_black_sigma}s")
    if d_sigma < cfg.liq_red_sigma:
        return MarginDefense(DEFENSE_RED, d_sigma, p.coin, f"{p.coin} liq distance {q_d}s < {cfg.liq_red_sigma}s")
    if d_sigma < cfg.liq_amber_sigma:
        return MarginDefense(DEFENSE_AMBER, d_sigma, p.coin, f"{p.coin} liq distance {q_d}s < {cfg.liq_amber_sigma}s")
    return MarginDefense(DEFENSE_GREEN, d_sigma, p.coin, "")


def book_margin_defense(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> Tuple[MarginDefense, Dict[str, MarginDefense]]:
    """Return `(worst_book_defense, per_coin_defense)` across all pairs in deterministic coin order."""
    worst = MarginDefense(DEFENSE_GREEN)
    per: Dict[str, MarginDefense] = {}
    for c in sorted(pairs):
        md = coin_margin_defense(pairs[c], mk.coins.get(c), mk, cfg)
        per[c] = md
        if _DEFENSE_RANK[md.state] > _DEFENSE_RANK[worst.state]:
            worst = md
    return worst, per


def desired_qty(coins: Sequence[str], pairs: Mapping[str, Pair], mk: Market, fl: Flags, cfg: Config,
                targets: Optional[Mapping[str, Decimal]]) -> Dict[str, Optional[Decimal]]:
    """Base quantity each pair should hold now: 0 under FLATTEN, BLACK margin defense or the HL funding stop; proportionally trimmed
    under RED margin defense or HL leverage past lev_trim; None (hold) without targets or prices unless RED/BLACK/funding overrides."""
    out: Dict[str, Optional[Decimal]] = {}
    if fl.flatten:
        return {c: ZERO for c in coins}
    _, per_def = book_margin_defense(pairs, mk, cfg)
    if targets is None:
        for c in coins:
            md = per_def.get(c)
            p, cv = pairs.get(c), mk.coins.get(c)
            if md is None or p is None or cv is None or cv.bn_rules is None or cv.hl_rules is None:
                out[c] = None
            elif md.state == DEFENSE_BLACK or funding_stop(cv, cfg):
                out[c] = ZERO
            elif md.state == DEFENSE_RED:
                out[c] = floor_to(p.spot * max(ZERO, ONE - cfg.liq_red_trim_frac), coarse_lot(cv))
            else:
                out[c] = None
        return out
    want_val, px_of = {}, {}
    for c in coins:
        cv = mk.coins.get(c)
        px = px_usdc(cv, mk.fx) if (cv is not None and mk.fx) else None
        px_of[c] = px
        if px is None or cv.bn_rules is None or cv.hl_rules is None:
            out[c] = None
            continue
        want_val[c] = min(max(D(targets.get(c, ZERO)), ZERO), cfg.pair_cap_usdc)
    tot = sum(want_val.values(), ZERO)
    scale = min(ONE, cfg.total_cap_usdc / tot) if tot > 0 else ONE
    cap, ex = portfolio_lev_cap(cfg), portfolio_exposure(pairs, mk)
    if cap is not None and cap > 0 and ex is not None and tot > 0 and ex[1] > 0:
        scale = min(scale, cap * ex[1] / (2 * tot))          # a hedged pair's gross is twice its spot: the envelope, pro rata to targets
    lev = _lev(mk)
    trim = None
    if lev is not None and lev > cfg.lev_trim:
        trim = cfg.lev_target / lev
    for c, v in want_val.items():
        cv, px = mk.coins[c], px_of[c]
        try:
            lot = coarse_lot(cv)
            q = floor_to(v * scale / px, lot)
        except DataError:
            out[c] = None
            continue
        p = pairs.get(c)
        if trim is not None:
            q = min(q, floor_to((p.spot if p else ZERO) * trim, lot))
        md = per_def.get(c)
        if (md is not None and md.state == DEFENSE_BLACK) or funding_stop(cv, cfg):
            q = ZERO
        elif md is not None and md.state == DEFENSE_RED and p is not None:
            q = min(q, floor_to(p.spot * max(ZERO, ONE - cfg.liq_red_trim_frac), lot))
        out[c] = q
    return out


def open_blockers(pairs: Mapping[str, Pair], mk: Market, fl: Flags, cfg: Config, targets: Optional[Mapping[str, Decimal]]) -> List[str]:
    why = list(mk.blockers)
    if fl.halt:
        why.append("HALT")
    if fl.flatten:
        why.append("FLATTEN")
    if fl.reduce_only:
        why.append("reduce-only mode")
    book_def, _ = book_margin_defense(pairs, mk, cfg)
    if book_def.state != DEFENSE_GREEN:
        why.append(f"margin_defense {book_def.state}: {book_def.reason}")
    if targets is None:
        why.append("targets unknown or stale")
    if mk.fx is None or mk.fx_errors:
        why.append("fx: " + ("; ".join(mk.fx_errors) or "missing"))
    for v in (BN, HL):
        if not mk.venue_ok.get(v, False):
            why.append(f"{v} unhealthy")
    lev = _lev(mk)
    if lev is None:
        why.append("HL account unread")
    elif lev > cfg.lev_max_open:
        why.append(f"HL leverage {lev.quantize(Decimal('0.01'))} above lev_max_open")
    if mk.bn_free is None:
        why.append("binance balances unread")
    why += margin_blockers(pairs, mk, cfg)
    why += portfolio_blockers(pairs, mk, cfg)
    return why


def coin_open_reasons(p: Pair, cv: Optional[CoinView], mk: Market, cfg: Config, wall_ms: int) -> List[str]:
    if cv is None:
        return ["no market data"]
    why = list(cv.errors)
    if cv.bn_rules is None or cv.hl_rules is None:
        return why + ["rules unread"]
    for venue, book in ((BN, cv.bn), (HL, cv.hl)):
        if not fresh(book, mk.now_ms, cfg):
            why.append(f"{venue} book stale or missing")
    if why or mk.fx is None:
        return why or ["fx missing"]
    try:
        d = dust_ok(cv, mk.fx, cfg)
    except DataError as e:
        return [str(e)]
    if d:
        why.append(d)
    if cfg.max_spread_bp is not None:
        for venue, book in ((BN, cv.bn), (HL, cv.hl)):
            if book.spread_bp > cfg.max_spread_bp:
                why.append(f"{venue} spread {book.spread_bp.quantize(Decimal('0.1'))} bp")
    if cfg.max_entry_abs_basis_bp is not None and abs(basis_bp(cv, mk.fx)) > cfg.max_entry_abs_basis_bp:
        why.append(f"basis {basis_bp(cv, mk.fx).quantize(Decimal('0.1'))} bp")
    if wall_ms < p.cooldown_until_wall_ms:
        why.append("lead cooldown")
    fs = funding_stop(cv, cfg)
    if fs:
        why.append(fs)
    elif cfg.env == "production" and cfg.hl_funding_stop_h is not None and (cv.hl_funding_h is None or not cv.hl_funding_h.is_finite()):
        why.append("HL funding rate unread")                 # production never opens a short it cannot price the carry of
    return why


def _lead_of(cfg: Config, avail_bn: Decimal, avail_hl: Decimal, qty: Decimal, shrink: Optional[str] = None) -> str:
    """The lead venue. Forced by first_leg; otherwise the leg that shrinks a dust residual carried in (so the clip's peak imbalance
    falls, not grows); otherwise the less liquid leg; a tie goes to HL (the slower venue, so the hedge lands on the fast one)."""
    if cfg.first_leg in (BN, HL):
        return cfg.first_leg
    if shrink is not None:
        return shrink
    return BN if avail_bn / qty < avail_hl / qty else HL


def _close_clip(p: Pair, cv: CoinView, d: Decimal, mk: Market, cfg: Config, wall_ms: int,
                defense: Optional[MarginDefense] = None, lead_on: Optional[str] = None) -> Optional[Decision]:
    """One close clip toward d. lead_on (another pair's order there is UNKNOWN, W62 A-1): the clip leads on that venue only, so a stuck
    lead leaves this pair hedged; it never leads on the healthy venue and then hedges into the stuck one."""
    def_state = defense.state if defense is not None else DEFENSE_GREEN
    if def_state == DEFENSE_BLACK:
        hl_bad = _venue_ready(HL, cv, mk, cfg)
        if hl_bad:
            return Decision(WAIT, p.coin, reason=f"BLACK margin defense waits on HL: {hl_bad}")
        hl_px = cv.hl.mid
        lot = coarse_lot(cv) if cv.bn_rules is not None else cv.hl_rules.step
        short_qty = max(-p.perp, ZERO)
        if short_qty <= 0:
            return None
        q = floor_to(min(short_qty, cfg.clip_usdc / hl_px), lot)
        whole = (short_qty - q) * hl_px < cfg.min_clip_usdc
        perp_q = short_qty if whole else q
        if perp_q <= 0:
            return None
        bad = _order_ok(HL, BUY, perp_q, cv, whole_close=whole)
        if bad is not None:
            return Decision(WAIT, p.coin, reason=f"BLACK margin defense HL order blocked: {bad}")
        seq = p.seq + 1
        clip = Clip(seq, CLOSE, HL, perp_q, wall_ms)
        it = _intent(cfg, replace(p, clip=clip, attempts={}), cv, HL, BUY, perp_q, cfg.unwind_slip_bp, LEAD, CLOSE, seq)
        ev = ({"event": "MARGIN_DEFENSE_BLACK", "coin": p.coin, "qty": cfb.S(perp_q), "reason": defense.reason if defense else ""},)
        return Decision(SEND, p.coin, it, clip, reason=f"BLACK margin defense: reduce HL short first ({cfb.S(perp_q)})", events=ev)
    px = px_usdc(cv, mk.fx)
    lot = coarse_lot(cv)
    want = p.spot - d
    q = floor_to(min(want, cfg.clip_usdc / px), lot)
    whole = d == 0 and (p.spot - q) * px < cfg.min_clip_usdc
    spot_q = floor_to(bn_sellable(p, cv, mk) if whole else min(q, bn_sellable(p, cv, mk)), cv.bn_rules.step)
    perp_q = -p.perp if whole else q
    if (spot_q <= 0 and perp_q <= 0) or (not whole and q <= 0):
        return None
    for v in (BN, HL):
        if _venue_ready(v, cv, mk, cfg):
            return Decision(WAIT, p.coin, reason=f"close waits: {_venue_ready(v, cv, mk, cfg)}")
    avail_bn = depth_within(cv.bn.bids, bn_limit(cv.bn, SELL, cfg.hedge_slip_bp, cv.bn_rules.tick), False)
    avail_hl = depth_within(cv.hl.asks, cv.hl.mid * (ONE + cfg.hedge_slip_bp / BP), True)
    imb = imbalance(p)
    shrink = (BN if imb > 0 else HL) if abs(imb) >= lot else None       # spot excess: sell spot first; perp excess: buy perp first
    lead = lead_on or _lead_of(cfg, avail_bn, avail_hl, max(spot_q, perp_q, lot), shrink)
    order = [lead] if lead_on else [lead, HL if lead == BN else BN]
    ev = ({"event": "MARGIN_DEFENSE_RED", "coin": p.coin, "target": cfb.S(d), "reason": defense.reason if defense else ""},) if def_state == DEFENSE_RED else ()
    for v in order:
        qty = spot_q if v == BN else perp_q
        bad = _order_ok(v, SELL if v == BN else BUY, qty, cv, whole_close=whole and v == HL)
        if bad is None:
            seq = p.seq + 1
            clip = Clip(seq, CLOSE, v, qty, wall_ms)
            it = _intent(cfg, replace(p, clip=clip, attempts={}), cv, v, SELL if v == BN else BUY, qty, cfg.lead_slip_bp, LEAD, CLOSE, seq)
            return Decision(SEND, p.coin, it, clip, reason=f"close toward {cfb.S(d)}", events=ev)
    if lead_on:
        return Decision(WAIT, p.coin, reason=f"close must lead on {lead_on} (an outcome there is unknown) and its size is refused there")
    return Decision(WAIT, p.coin, reason="close size under both venues' minimums (dust)")


def _open_clip(p: Pair, cv: CoinView, d: Decimal, pairs: Mapping[str, Pair], mk: Market, cfg: Config, wall_ms: int) -> Tuple[Optional[Decision], str]:
    fx = mk.fx
    px = px_usdc(cv, fx)
    lot = coarse_lot(cv)
    cur_val = p.spot * px
    all_val = sum((q.spot * px_usdc(mk.coins[c], fx) for c, q in pairs.items() if c in mk.coins and mk.coins[c].bn is not None), ZERO)
    if p.spot * px <= cfg.dust_usdc:
        held = sum(1 for c, q in pairs.items() if c != p.coin and c in mk.coins and is_hedged(q, mk.coins[c], fx, cfg)
                   and q.spot * (px_usdc(mk.coins[c], fx) or ZERO) > cfg.dust_usdc)
        if held >= cfg.max_pairs:
            return None, "max_pairs reached"
    room = min(cfg.clip_usdc, (d - p.spot) * px, cfg.pair_cap_usdc - cur_val, cfg.total_cap_usdc - all_val)
    if room < cfg.min_clip_usdc:
        return None, "no room under the caps"
    q = floor_to(room / px, lot)
    bn_lim = bn_limit(cv.bn, BUY, cfg.hedge_slip_bp, cv.bn_rules.tick)
    avail_bn = depth_within(cv.bn.asks, bn_lim, True)
    avail_hl = depth_within(cv.hl.bids, cv.hl.mid * (ONE - cfg.hedge_slip_bp / BP), False)
    q = min(q, floor_to(avail_bn * cfg.depth_frac, lot), floor_to(avail_hl * cfg.depth_frac, lot))
    usdt = (mk.bn_free or {}).get("USDT", ZERO)
    q = min(q, floor_to(usdt / (bn_lim * (ONE + cfg.bn_fee_bp / BP)), lot))
    lev_room = cfg.lev_max_open * mk.hl_account_value - mk.hl_total_ntl
    q = min(q, floor_to(max(lev_room, ZERO) / cv.hl.mid, lot))
    for room_q in (_margin_room(pairs, mk, cfg, cv, bn_lim, lot), _portfolio_room(pairs, mk, cfg, cv, bn_lim, lot)):
        if room_q is not None:
            q = min(q, room_q)
    if q <= 0 or q * px < cfg.min_clip_usdc:
        return None, "clip below min_clip_usdc after depth, USDT, leverage, the venue margin caps and the portfolio cap"
    for v, side in ((BN, BUY), (HL, SELL)):
        bad = _order_ok(v, side, q, cv)
        if bad:
            return None, bad
    imb = imbalance(p)
    shrink = (HL if imb > 0 else BN) if abs(imb) >= lot else None       # spot excess: sell perp first; perp excess: buy spot first
    lead = _lead_of(cfg, avail_bn, avail_hl, q, shrink)
    seq = p.seq + 1
    clip = Clip(seq, OPEN, lead, q, wall_ms)
    side = BUY if lead == BN else SELL
    it = _intent(cfg, replace(p, clip=clip, attempts={}), cv, lead, side, q, cfg.lead_slip_bp, LEAD, OPEN, seq)
    return Decision(SEND, p.coin, it, clip, reason=f"open toward {cfb.S(d)}"), ""


def _band(d: Decimal, cur: Decimal, px: Decimal, cfg: Config) -> Decimal:
    return max(cfg.band_frac * max(d, cur), cfg.min_clip_usdc / px)


def decide(pairs: Mapping[str, Pair], mk: Market, fl: Flags, cfg: Config, targets: Optional[Mapping[str, Decimal]], wall_ms: int) -> Decision:
    """The next single order, in priority: (1) nothing on a pair whose outcome is unknown (lookup first); (2) the unhedged pair (I1,
    I2); (3) reductions toward the desired sizes (FLATTEN, BLACK/RED defense, funding stop, exits, cap and leverage trims); (4) one opening
    clip, only when nothing blocks openings. An unknown outcome freezes only its own pair: every other pair keeps its risk-driven
    reductions (W62 A-1: one lookup stuck UNKNOWN through a venue outage must not freeze the book's margin defense), each leading on the
    venue of the unknown order; ordinary exits, band rebalances, cap trims and all openings wait for the lookup book-wide."""
    coins = sorted(set(pairs) | set(targets or {}))
    frozen = [c for c in coins if c in pairs and pairs[c].pending]
    hold = Decision(WAIT, frozen[0], reason="unknown outcome: lookup first, never resend") if frozen else None
    stuck = {it.venue for c in frozen for it in pairs[c].pending.values()}
    lead_on = (HL if HL in stuck else BN) if stuck else None     # both stuck: reduce the short first, as BLACK does
    lev = _lev(mk)
    unhedged = [c for c in coins if c in pairs and c not in frozen and not is_hedged(pairs[c], mk.coins.get(c), mk.fx, cfg)]
    if unhedged:
        d = _resolve(pairs[unhedged[0]], mk.coins.get(unhedged[0]), mk, fl, cfg, wall_ms, reduce_only=hold is not None)
        if len(unhedged) > 1:
            d = replace(d, events=d.events + ({"event": "I2_BREACH", "coins": unhedged},))
        return d
    want = desired_qty(coins, pairs, mk, fl, cfg, targets)
    _, per_def = book_margin_defense(pairs, mk, cfg)
    for c in coins:                                           # (3) reductions are never blocked by what blocks openings
        p, d, cv = pairs.get(c), want.get(c), mk.coins.get(c)
        if p is None or d is None or cv is None or max(p.spot, -p.perp) <= 0 or c in frozen:
            continue
        md = per_def.get(c)
        if hold is not None and not (fl.flatten or (md is not None and md.state in (DEFENSE_RED, DEFENSE_BLACK))
                                     or funding_stop(cv, cfg) or (lev is not None and lev > cfg.lev_trim)):
            continue                                          # beside an unknown, only risk-driven reductions go
        if md is not None and md.state == DEFENSE_BLACK and -p.perp > 0:
            dec = _close_clip(p, cv, ZERO, mk, cfg, wall_ms, defense=md)
            if dec is not None:
                return dec
        px = px_usdc(cv, mk.fx)
        if px is None:
            continue
        big = max(p.spot, -p.perp)                            # either leg above dust keeps a flatten going (a dust spot can sit
        stressed_red = md is not None and md.state == DEFENSE_RED and p.spot > d
        if (d == 0 and big * px > cfg.dust_usdc) or (d > 0 and (stressed_red or p.spot - d > _band(d, p.spot, px, cfg))):
            dec = _close_clip(p, cv, d, mk, cfg, wall_ms, defense=md, lead_on=lead_on)
            if dec is not None:
                fs = funding_stop(cv, cfg)
                if fs and dec.kind == SEND and dec.new_clip is not None:
                    dec = replace(dec, events=dec.events + ({"event": "FUNDING_STOP", "coin": c, "rate_h": cfb.S(cv.hl_funding_h),
                                                             "reason": fs},))
                return dec
    if hold is not None:
        return hold
    blocked = open_blockers(pairs, mk, fl, cfg, targets)
    if blocked:
        return Decision(IDLE, reason="openings blocked: " + "; ".join(blocked))
    skipped = []
    for c in coins:                                           # (4) openings, deterministic order
        p = pairs.get(c) or Pair(c)
        d, cv = want.get(c), mk.coins.get(c)
        if d is None or cv is None:
            continue
        why = coin_open_reasons(p, cv, mk, cfg, wall_ms)
        px = px_usdc(cv, mk.fx)
        if why or px is None:
            if d > p.spot:
                skipped.append(f"{c}: " + "; ".join(why))
            continue
        if d - p.spot > _band(d, p.spot, px, cfg):
            dec, why1 = _open_clip(p, cv, d, pairs, mk, cfg, wall_ms)
            if dec is not None:
                return dec
            skipped.append(f"{c}: {why1}")
    return Decision(IDLE, reason="; ".join(skipped) or "at target")


# ------------------------------------------------------------------------------------------------ applying what happened
def ensure(pairs: Dict[str, Pair], coin: str) -> Pair:
    if coin not in pairs:
        pairs[coin] = Pair(coin)
    return pairs[coin]


def apply_clip(pairs: Dict[str, Pair], clip: Clip, coin: str) -> None:
    p = ensure(pairs, coin)
    p.clip, p.attempts, p.seq = clip, {}, max(p.seq, clip.seq)


def apply_intent(pairs: Dict[str, Pair], it: Intent) -> None:
    p = ensure(pairs, it.coin)
    p.pending[it.cloid] = it
    p.attempts[it.role] = max(p.attempts.get(it.role, 0), it.attempt + 1)
    p.seq = max(p.seq, it.seq)
    p.orders += 1


def fill_delta(it: Intent, out: Outcome) -> Decimal:
    """Signed change of the leg's base position from one DONE outcome."""
    if it.venue == BN and out.base_delta is not None:
        return out.base_delta
    return out.filled if it.side == BUY else -out.filled


def apply_outcome(pairs: Dict[str, Pair], it: Intent, out: Outcome, wall_ms: int, cfg: Config) -> None:
    if out.state == UNKNOWN:
        return
    p = ensure(pairs, it.coin)
    p.pending.pop(it.cloid, None)
    if out.state != DONE:
        return
    delta = fill_delta(it, out)
    if it.venue == BN:
        p.spot += delta
        if out.fee_ccy == "USDT":
            p.fees_usdt += out.fee
    else:
        p.perp += delta
        p.fees_usdc += out.fee
    if it.role == LEAD:
        if out.filled > 0:
            p.lead_fails = 0
        else:
            p.lead_fails += 1
            if p.lead_fails >= cfg.lead_fail_limit:
                p.cooldown_until_wall_ms = wall_ms + cfg.lead_cooldown_ms
                p.lead_fails = 0


def apply_event(pairs: Dict[str, Pair], ev: Mapping[str, Any]) -> None:
    if ev.get("event") in ("BROKEN", "MARGIN_DEFENSE_BLACK"):
        ensure(pairs, str(ev["coin"])).broken = True


def end_clip(pairs: Dict[str, Pair], coin: str, cooldown_until_wall_ms: int = 0) -> None:
    p = ensure(pairs, coin)
    p.clip, p.attempts, p.broken = None, {}, False
    p.cooldown_until_wall_ms = max(p.cooldown_until_wall_ms, int(cooldown_until_wall_ms or 0))


def clip_done(p: Pair, cv: Optional[CoinView], fx: Optional[Decimal], cfg: Config) -> bool:
    return p.clip is not None and not p.pending and is_hedged(p, cv, fx, cfg)


# ------------------------------------------------------------------------------------------------ invariants and status
def _adds_exposure(it: Intent) -> bool:
    """A Binance buy or an HL sell grows a leg, whatever kind of clip it serves (a REPAIR or CLOSE neutralize buy adds too)."""
    return (it.venue, it.side) in ((BN, BUY), (HL, SELL))


def open_risk(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> Tuple[List[str], List[str]]:
    """(pairs unhedged or with an unknown outcome, those of them adding exposure): a pending Binance buy or HL sell, or an unhedged
    pair inside an OPEN clip (or outside any clip). I2 judges by what the orders do, not by the clip's kind."""
    risk, adding = [], []
    for c, p in sorted(pairs.items()):
        hedged = is_hedged(p, mk.coins.get(c), mk.fx, cfg)
        if p.pending or not hedged:
            risk.append(c)
            if any(_adds_exposure(it) for it in p.pending.values()) or (not hedged and (p.clip is None or p.clip.kind == OPEN)):
                adding.append(c)
    return risk, adding


def open_risk_report(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> Optional[Dict[str, Any]]:
    """Not a breach: how many pairs are open-risk at once when more than one is (reductions beside an unknown, W62 A-1). None at most one."""
    risk, adding = open_risk(pairs, mk, cfg)
    return {"count": len(risk), "coins": risk, "adding": adding} if len(risk) > 1 else None


def check_invariants(pairs: Mapping[str, Pair], mk: Market, cfg: Config) -> List[str]:
    """I1-I4 on the book's state. Empty when all hold."""
    bad: List[str] = []
    for c, p in sorted(pairs.items()):
        cv = mk.coins.get(c)
        if p.spot < 0:
            bad.append(f"I3 {c}: spot {p.spot} is short")
        if p.perp > 0:
            bad.append(f"I4 {c}: perp {p.perp} is long")
        hedged = is_hedged(p, cv, mk.fx, cfg)
        if not hedged:
            lot = coarse_lot(cv) if cv is not None and cv.bn_rules and cv.hl_rules else ZERO
            px = px_usdc(cv, mk.fx) if cv is not None else None
            dust_q = cfg.dust_usdc / px if px else ZERO                  # a clip may start from a residual up to dust (I1)
            lim = (p.clip.qty + lot + dust_q) if p.clip is not None else None
            if lim is None and not p.pending:
                bad.append(f"I1 {c}: unhedged by {imbalance(p)} with no clip open")
            elif lim is not None and abs(imbalance(p)) > lim:
                bad.append(f"I1 {c}: imbalance {imbalance(p)} beyond one clip ({lim})")
    risk, adding = open_risk(pairs, mk, cfg)
    if len(adding) > 1:                                       # beside one, only reducing orders may run (W62 A-1)
        bad.append(f"I2: {len(adding)} pairs adding exposure while unhedged or unknown ({', '.join(adding)}; open: {', '.join(risk)})")
    return bad


def status_of(p: Pair, d: Optional[Decimal], cv: Optional[CoinView], fx: Optional[Decimal], cfg: Config) -> str:
    if p.broken:
        return BROKEN
    if not is_hedged(p, cv, fx, cfg) or p.pending:
        return {OPEN: ENTERING, CLOSE: EXITING}.get(p.clip.kind if p.clip else "", REBALANCING)
    px = px_usdc(cv, fx) if cv is not None else None
    if p.spot == 0 and p.perp == 0 or (px is not None and p.spot * px <= cfg.dust_usdc and -p.perp * px <= cfg.dust_usdc):
        return FLAT if not d else ENTERING
    if p.clip is not None and p.clip.kind == REPAIR:
        return REBALANCING
    if d is None or px is None:
        return HELD
    band = _band(d, p.spot, px, cfg)
    if d < p.spot - band:
        return EXITING if d == 0 else REBALANCING
    if d > p.spot + band:
        return ENTERING
    return HELD


def dumps(obj: Any) -> str:
    return json.dumps(cfb._plain(obj), sort_keys=True, separators=(",", ":"))
