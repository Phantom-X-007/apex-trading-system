"""APEX carry forward book: a paper-shadow, direction-neutral funding-carry book that earns a forward track record, hour by hour.

    python scripts/run_carry_book.py --if-due     # hourly; one tick per exchange hour per sleeve; a rerun inside the hour changes nothing
    python scripts/run_carry_book.py --verify     # re-check the daily hash chain in state/paper/carry_book/ledger.jsonl
    python scripts/run_carry_book.py --summary    # print the last summary without fetching anything

Nothing here schedules itself, signs, holds a key or knows an account: EXECUTION_MODE = "PAPER_SHADOW_ONLY", LIVE_ORDER_CAPABLE = False.
Public data only: Hyperliquid POST /info (metaAndAssetCtxs, spotMetaAndAssetCtxs, l2Book, fundingHistory, candleSnapshot) and Binance
spot GET /api/v3 (exchangeInfo, depth). Writes only under state/paper/carry_book/ and refuses anything inside state/mainnet.

Why: research D (2026-11-26) measured the two best direction-neutral carry routes this PC can reach, HL spot + HL perp HYPE (CC_HL) and
long Binance spot + short HL perp (CC_BX), from one live snapshot and trailing funding. A snapshot is not a record. This book trades
them on paper at the prices a taker would really get, books only the funding the venue really paid, and stamps each UTC day into a
hash chain, so a later promotion rests on forward evidence rather than on a backtest.

Math spec (GROUND_TRUTH sections 0, 1, 2, 6)
--------------------------------------------
Units. All money is exact Decimal. The book's unit is USDC: Hyperliquid settles perps and its spot pairs in USDC. Binance legs are quoted
in USDT and are valued in USDC with the live Binance USDCUSDT rate x (USDT per USDC): value_usdc = value_usdt / x. Research E: USDC
traded about +12.2 bp over USDT, HL perp oracles track USDT-quoted numbers (HYPE excepted), so an HL price and a USDT price are never
compared without x. Rates and statistics (annualised funding, shares) are Decimal too; nothing on the money path is a float.

Clocks, never mixed. (a) Hyperliquid exchange time: l2Book "time", funding "time", candle "t". The decision time t of a tick is the
newest HL l2Book time in its snapshot; every HL book used must be within MAX_BOOK_SKEW_S of it. (b) Receipt time (PC monotonic) bounds
how far apart the books of one snapshot were read, Binance included (Binance depth carries no exchange time), MAX_RECEIPT_SPREAD_S.
(c) PC wall time is used only by --if-due to skip a run already done this PC hour; it never enters a decision or a ledger line.

Sleeves (capital caps, paper USDC):
  CC_HL  long HL spot + short HL perp, same coin, same quantity. Universe HYPE (HYPE/USDC) and, as the optional second leg research D
         asked to test, BTC (UBTC/USDC). 100,000 USDC, at most 2 positions.
  CC_BX  long Binance spot <COIN>USDT + short HL perp <COIN>, same quantity. Universe research D's measured list: ZRO, MEGA, ETHFI, ZEC,
         PENDLE, STRK, LDO (HYPE stays out: CC_HL holds it and its oracle convention differs). 100,000 USDC, at most 5 positions.
  The list is research D's, captured on 2026-11-26 and used only from then on (forward), so it is known at every decision it feeds.
  Capital split per position: spot notional S and perp margin S / L0 with L0 = 3 (research D 3.6: 75 % spot, 25 % HL USDC margin at a
  safe 3x); slot size = capital x L0 / (L0 + 1) / max_positions of spot notional, so a full sleeve never spends more than its cap.
  Portfolio margin is not assumed: APEX refuses it on mainnet (GROUND_TRUTH 1.1, unified account), so spot does not back the perp.

Hedge. Long spot qty q and short perp qty q (equal base quantity on the coarser of the two lot grids). Because HL perps track the
USDT-quoted number of the price (research E) and HL spot HYPE trades at its USDC value, equal quantity is the price-neutral hedge on
both sleeves; the ~12 bp USDC/USDT difference in value is the FX (basis) exposure, booked as such, not a delta to trade away.

Funding (realized only, never predicted). Hourly settlements from fundingHistory. The payment stamped T covers the hour ending at T
(hour H = floor(T)). A position earns every settlement H with entry_hour < H <= hour of the tick that closes it; the payment at the entry
instant is not paid (GROUND_TRUTH 2). Sign: a long pays rate x notional when the rate is positive, so the short perp receives
    funding_usdc(H) = -perp_qty x px(H) x rate(H)        (perp_qty < 0 for a short)
px(H) is the close of HL's public 1h perp candle ending at H (the oracle has no public history; same choice as apex/fund/ledger.py); if
that candle is missing, the snapshot mid, and the record counts it. Completeness as ledger.funding_rows: a settlement missing within
FUNDING_GRACE_H of the tick hour refuses the tick (the answer is incomplete; the next run retries); one missing for longer is the venue's
record (a halt) and pays nothing. |rate| > 4 %/h (the venue cap) or a non-finite rate refuses the data.

Execution (no mid fills, GROUND_TRUTH 6.2). Every leg is a taker order that walks the visible book (20 levels): it pays the half-spread,
the slippage through the levels, and the base-tier taker fee: HL perp 4.5 bp, HL spot 7.0 bp (GROUND_TRUTH 1.1; unverified per
venue_profiles), Binance spot 10.0 bp (VIP0 without BNB, research D 1.2; unverified here). Spot fees are charged in the quote currency
so the two legs stay equal in quantity (as if paid in fee tokens, without the discount). CC_BX also pays, per slice, the USDC->USDT
(entry) or USDT->USDC (exit) conversion on Binance USDCUSDT walking its book plus FX_CONVERT_FEE_BP (10 bp: whether that pair is fee
exempt is unverified, research E 8), and one HL<->Binance transfer of TRANSFER_FEE_USDC (1 USDC, research D 3.7). Sizes are rounded down
to the common lot of both legs; HL's $10 minimum, Binance LOT_SIZE minQty and NOTIONAL minNotional, and the USDCUSDT step (1 USDC) are
honoured. A slice is at most MAX_DEPTH_FRAC of the visible quantity on each side it hits, so a position is built (and unwound) over
several hourly ticks when books are thin, which is how a real taker would slice it. Both legs fill whole or the slice is not taken
(a refused close trades again next hour). Maker fills are NOT modelled: a resting-fill model needs queue position from the tape.

Selection (causal; pure function of settlements with time <= t). For each coin, over the 168 and 720 hourly settlements before t:
    mean_w = sum(rate) / n,  ann_w = mean_w x 8760,  pos_w = share of hours with rate > 0,  cov_w = n / w
Enter (or keep building) only if cov_168, cov_720 >= 0.95; ann_168, ann_720 >= 5 %/yr (clearly above the 2.57 % HL USDC lending rate
research D measured); ann_168, ann_720 <= 60 %/yr (a spike regime: research D 3, 45 % of live funding spikes inverted within 7 days);
pos_168 >= 0.70; the latest settlement is at most FUNDING_GRACE_H old; and the carry over HORIZON_DAYS covers the round trip:
    min(ann_168, ann_720) x 45 / 365 x 1e4  >=  HURDLE_MULT x rt_cost_bp
rt_cost_bp (from the snapshot at t) = 2 x (spot fee + perp fee [+ FX fee]) + full spot spread + full perp spread [+ FX spread]
[+ 2 x transfer fee / slot]. Liquidity: HL perp 24h volume >= $500k, each leg's spread <= 30 bp, |entry basis| <= 100 bp, and a
position's target notional <= 2 % of the HL perp's 24h volume. Ranked by min(ann_168, ann_720), then coin name, for determinism.

Exits. A position is closed (over as many ticks as its books need) when the mean of the trailing EXIT_WINDOW_H = 72 settlements is
< 0 (funding has turned against the carry), or when its basis has moved more than BASIS_BLOWOUT_BP = 150 bp from its entry basis
(a broken hedge: depeg of a bridged spot token, venue fault, squeeze). basis_bp = (perp mid / spot mid value in USDC - 1) x 1e4.
Entry is refused while the exit rule's 72 h mean is negative (so the book never enters into its own exit), and a coin closed is not
entered again for COOLDOWN_H = 24 h (no churn on a blowout or a short dip).

Rebalancing. Sleeve-level cross margin: perp equity E = margin + unrealized perp P&L at the mid, perp notional N = sum |q| x mid,
leverage L = N / E. Above LEV_HIGH = 4.5 the sleeve tops the margin up to L0 from idle USDC (free: both sit on HL); if idle USDC is
short it trims every position by the fraction f = (N - L0 E) / (N + L0 S) (S = spot value), paying fees, the walk, and for CC_BX the
conversion and transfer. Below LEV_LOW = 1.5 the excess margin over N / L0 goes back to idle USDC. The quantity hedge is an invariant
(spot qty == -perp qty, equal lots); a breach is repaired on the perp and reported.

Yield. No staking or lending yield is credited: staked HYPE unstakes over days and could not meet an exit; nothing is borrowed, so
there is no borrow cost; idle USDC earns nothing here (keeps the record pure carry). SPOT_YIELD_APR is 0 and stated in PARAMS.

Valuation. nav = idle USDC + perp margin + sum perp_qty x (perp mid - entry) + HL spot qty x spot mid
                 + (USDT cash + Binance spot qty x Binance mid) / x mid.
liq_nav = what closing everything now would leave, walking the books (and the FX book), fees and transfers included; quantity beyond
the visible book is priced 10 % through the last level and flagged. Both are recorded every tick; the daily ledger line carries both.

Fail closed. Missing, stale, NaN/Inf, crossed or unsorted books, an out-of-band x (0.95..1.05), a numbers basis beyond 10 % on a held
coin, a clock going backwards, or incomplete recent funding on a held coin: that sleeve holds and nothing is written for it. A
candidate with bad data is only skipped. The ledger's day line waits until both sleeves have ticked cleanly on the new day.

Idempotency and crash safety. A sleeve ticks once per exchange hour (floor(t) > last_hour). The new state (with this tick's records
and ledger line as "pending") is written durably first; the append-only logs are then completed from it, and every run first repairs a
log a crash left short (an append is skipped when its key, or a ledger line's seq, is already there).

Ledger. state/paper/carry_book/ledger.jsonl, one canonical-JSON line per UTC day closed (seq, day, t_ms, prev = sha256 of the previous
line's bytes, both sleeves' units, cash, NAVs and totals, the state's sha256, PARAMS' sha256). Line 0 is the genesis (PARAMS, capital).
verify_ledger() re-checks it. It is the hash-chain style of apex/fund/ledger.py, kept separate: nothing here writes state/ledger.

Known limits. Hourly granularity cannot see an intra-hour liquidation (the 4.5x rebalance band and 10x+ venue limits leave a wide
margin, but a >15 % hourly move would be booked at the next tick's prices). Fee tiers are base tier and unverified. Leg risk (one leg
filled, the other refused) is not modelled: a refused slice is simply not taken. Binance's own 24h volume is not read; depth caps size.
"""
from __future__ import annotations

import datetime as _dt
import functools
import hashlib
import http.client
import json
import math
import os
import time
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import parse as _urlparse
from urllib import request as _urlrequest

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
API_KEYS_USED = False
SCHEMA = "APEX_CARRY_FORWARD_BOOK_V1"
ENGINE_ID = "carry_forward_book"
DEFAULT_SUBDIR = "state/paper/carry_book"
HL_INFO = "https://api.hyperliquid.xyz/info"
BN_API = "https://api.binance.com"
USER_AGENT = "APEX-CarryBook/1.0"

H_MS = 3_600_000
D_MS = 86_400_000
FIRST_PREV = "0" * 64
HOURS_PER_YEAR = Decimal(8760)
BP = Decimal(10000)
ZERO = Decimal(0)
ONE = Decimal(1)
MONEY_Q = Decimal("1E-10")
SLEEVES = ("CC_HL", "CC_BX")
CTX = Context(prec=40, rounding=ROUND_HALF_EVEN)

# Every number a decision uses. Its sha256 is in the genesis line and in every day line, so a change of rule is visible in the chain.
PARAMS: Dict[str, Any] = {
    "capital_usdc": {"CC_HL": "100000", "CC_BX": "100000"},
    "max_positions": {"CC_HL": 2, "CC_BX": 5},
    "universe": {"CC_HL": ["HYPE", "BTC"], "CC_BX": ["ZRO", "MEGA", "ETHFI", "ZEC", "PENDLE", "STRK", "LDO"]},
    "hl_spot_token": {"HYPE": "HYPE", "BTC": "UBTC"},
    "perp_leverage_target": "3",
    "lev_high": "4.5",
    "lev_low": "1.5",
    "fees_bp": {"hl_perp": "4.5", "hl_spot": "7.0", "bn_spot": "10.0", "fx_convert": "10.0"},
    "transfer_fee_usdc": "1.00",
    "spot_yield_apr": "0",
    "windows_h": [168, 720],
    "entry": {"min_ann": "0.05", "max_ann": "0.60", "min_pos_share": "0.70", "min_coverage": "0.95", "horizon_days": 45,
              "hurdle_mult": "1.0", "max_entry_abs_basis_bp": "100"},
    "exit": {"window_h": 72, "basis_blowout_bp": "150", "cooldown_h": 24},
    "liquidity": {"max_depth_frac": "0.30", "max_pos_frac_day_vol": "0.02", "max_spread_bp": "30", "min_hl_day_vol_usd": "500000",
                  "min_slice_usdc": "100", "hl_min_order_usdc": "10", "build_done_frac": "0.98"},
    "data": {"max_book_skew_s": 60, "max_receipt_spread_s": 120, "funding_grace_h": 2, "fx_band": ["0.95", "1.05"],
             "max_abs_rate": "0.04", "max_numbers_basis_bp": "1000", "funding_history_days": 31, "overflow_penalty": "0.10"},
}


class DataError(ValueError):
    """Missing, stale, NaN/Inf or inconsistent market data. The sleeve it belongs to holds; nothing is written for it."""


class InsufficientDepth(ValueError):
    """The visible book cannot fill the whole quantity."""


def _exact(fn: Callable) -> Callable:
    """Runs fn under one fixed Decimal context, so results do not depend on the caller's."""
    @functools.wraps(fn)
    def wrapped(*a, **k):
        with localcontext(CTX):
            return fn(*a, **k)
    return wrapped


# ------------------------------------------------------------------------------------------------ small exact helpers
def D(x: Any) -> Decimal:
    """Strict Decimal: None, bool, NaN, Inf and unparsable text are data errors, never zero."""
    if x is None or isinstance(x, bool):
        raise DataError(f"not a number: {x!r}")
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, int):
        d = Decimal(x)
    elif isinstance(x, float):
        if not math.isfinite(x):
            raise DataError(f"non-finite number: {x!r}")
        d = Decimal(repr(x))
    else:
        try:
            d = Decimal(str(x).strip())
        except (InvalidOperation, ValueError):
            raise DataError(f"not a number: {x!r}") from None
    if not d.is_finite():
        raise DataError(f"non-finite number: {x!r}")
    return d


def S(d: Decimal) -> str:
    """Canonical text of a Decimal (no exponent, no trailing zeros)."""
    if d == 0:
        return "0"
    t = format(d.normalize(), "f")
    return t


def q(x: Decimal) -> Decimal:
    return x.quantize(MONEY_Q, rounding=ROUND_HALF_EVEN)


def floor_step(x: Decimal, step: Decimal) -> Decimal:
    return (x / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_step(x: Decimal, step: Decimal) -> Decimal:
    return (x / step).to_integral_value(rounding=ROUND_UP) * step


def hour_of(ms: int) -> int:
    return int(ms) // H_MS * H_MS


def day_of(ms: int) -> str:
    return _dt.datetime.fromtimestamp(int(ms) // 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%d")


def iso(ms: Optional[int]) -> Optional[str]:
    if ms is None:
        return None
    return _dt.datetime.fromtimestamp(int(ms) / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canon(obj: Any) -> bytes:
    """The one way a ledger line or a hash input is written: sorted keys, no spaces, Decimals as text, no NaN."""
    return json.dumps(_plain(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def params_sha256(params: Mapping[str, Any] = PARAMS) -> str:
    return sha256_hex(canon(params))


def _plain(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return S(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float {obj!r}")
        return obj
    if isinstance(obj, Mapping):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _P(path: str, params: Mapping[str, Any]) -> Any:
    node: Any = params
    for part in path.split("."):
        node = node[part]
    return node


# ------------------------------------------------------------------------------------------------ books (pure)
def parse_hl_book(raw: Any) -> Dict[str, Any]:
    """Hyperliquid l2Book: {"coin", "time", "levels": [bids, asks]}, each level {"px", "sz", "n"}."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("levels"), list) or len(raw["levels"]) != 2:
        raise DataError("l2Book: unexpected shape")
    t = raw.get("time")
    if isinstance(t, bool) or not isinstance(t, int) or t <= 0:
        raise DataError("l2Book: no exchange time")
    bids = [(D(lv["px"]), D(lv["sz"])) for lv in raw["levels"][0]]
    asks = [(D(lv["px"]), D(lv["sz"])) for lv in raw["levels"][1]]
    return check_book({"bids": bids, "asks": asks, "t": int(t)}, f"l2Book {raw.get('coin')}")


def parse_bn_depth(raw: Any, symbol: str) -> Dict[str, Any]:
    """Binance GET /api/v3/depth: {"bids": [[px, qty]], "asks": [[px, qty]]}. No exchange time: freshness is the receipt time."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("bids"), list) or not isinstance(raw.get("asks"), list):
        raise DataError(f"depth {symbol}: unexpected shape")
    bids = [(D(px), D(sz)) for px, sz in raw["bids"]]
    asks = [(D(px), D(sz)) for px, sz in raw["asks"]]
    return check_book({"bids": bids, "asks": asks, "t": None}, f"depth {symbol}")


def check_book(book: Dict[str, Any], label: str) -> Dict[str, Any]:
    bids, asks = book["bids"], book["asks"]
    if not bids or not asks:
        raise DataError(f"{label}: empty side")
    for px, sz in bids + asks:
        if px <= 0 or sz <= 0:
            raise DataError(f"{label}: non-positive level")
    if any(bids[i][0] <= bids[i + 1][0] for i in range(len(bids) - 1)):
        raise DataError(f"{label}: bids not descending")
    if any(asks[i][0] >= asks[i + 1][0] for i in range(len(asks) - 1)):
        raise DataError(f"{label}: asks not ascending")
    if bids[0][0] >= asks[0][0]:
        raise DataError(f"{label}: crossed book")
    return book


def mid(book: Mapping[str, Any]) -> Decimal:
    return (book["bids"][0][0] + book["asks"][0][0]) / 2


def spread_bp(book: Mapping[str, Any]) -> Decimal:
    m = mid(book)
    return (book["asks"][0][0] - book["bids"][0][0]) / m * BP


def side_qty(levels: Sequence[Tuple[Decimal, Decimal]]) -> Decimal:
    return sum((sz for _, sz in levels), ZERO)


def walk(levels: Sequence[Tuple[Decimal, Decimal]], qty: Decimal) -> Tuple[Decimal, Decimal]:
    """(filled quantity, quote amount) for a taker order of qty against levels, best first."""
    left, quote = qty, ZERO
    for px, sz in levels:
        if left <= 0:
            break
        take = min(left, sz)
        quote += take * px
        left -= take
    return qty - max(left, ZERO), quote


def fill_quote(levels: Sequence[Tuple[Decimal, Decimal]], qty: Decimal) -> Decimal:
    """Quote amount for a whole fill of qty; the visible book must hold it."""
    filled, quote = walk(levels, qty)
    if filled < qty:
        raise InsufficientDepth(f"book holds {filled} of {qty}")
    return quote


def fill_quote_overflow(levels: Sequence[Tuple[Decimal, Decimal]], qty: Decimal, sell: bool, penalty: Decimal) -> Tuple[Decimal, bool]:
    """Quote amount for qty where the part beyond the visible book is priced `penalty` through its last level (liquidation marks)."""
    filled, quote = walk(levels, qty)
    if filled >= qty:
        return quote, False
    last = levels[-1][0]
    px = last * (ONE - penalty) if sell else last * (ONE + penalty)
    return quote + (qty - filled) * px, True


def base_for_quote(levels: Sequence[Tuple[Decimal, Decimal]], quote_target: Decimal) -> Decimal:
    """Base quantity whose walk through levels comes to exactly quote_target."""
    left, base = quote_target, ZERO
    for px, sz in levels:
        if left <= 0:
            break
        lvl = px * sz
        if lvl >= left:
            base += left / px
            left = ZERO
            break
        base += sz
        left -= lvl
    if left > 0:
        raise InsufficientDepth("book cannot absorb the amount")
    return base


# ------------------------------------------------------------------------------------------------ funding statistics and selection (pure, causal)
def known_rows(rows: Sequence[Tuple[int, int, Decimal]], t_ms: int) -> List[Tuple[int, int, Decimal]]:
    """Settlements published at or before t (exchange clock). Order of the input does not matter."""
    return sorted((r for r in rows if r[1] <= t_ms), key=lambda r: r[0])


@_exact
def funding_stats(rows: Sequence[Tuple[int, int, Decimal]], t_ms: int, window_h: int) -> Dict[str, Any]:
    """Mean, annualised mean, share of positive hours and coverage over the window_h settlement hours ending at floor(t)."""
    top = hour_of(t_ms)
    lo = top - window_h * H_MS
    by_hour: Dict[int, Decimal] = {}
    for h, tm, rate in known_rows(rows, t_ms):
        if lo < h <= top:
            by_hour[h] = rate
    n = len(by_hour)
    if n == 0:
        return {"n": 0, "window_h": window_h, "coverage": ZERO, "mean": None, "ann": None, "pos_share": None}
    tot = sum(by_hour.values(), ZERO)
    m = tot / n
    pos = Decimal(sum(1 for r in by_hour.values() if r > 0)) / n
    return {"n": n, "window_h": window_h, "coverage": Decimal(n) / Decimal(window_h), "mean": m, "ann": m * HOURS_PER_YEAR,
            "pos_share": pos}


def latest_hour(rows: Sequence[Tuple[int, int, Decimal]], t_ms: int) -> Optional[int]:
    k = known_rows(rows, t_ms)
    return k[-1][0] if k else None


@_exact
def evaluate_candidate(coin: str, rows: Sequence[Tuple[int, int, Decimal]], t_ms: int, market: Mapping[str, Any],
                       params: Mapping[str, Any] = PARAMS) -> Dict[str, Any]:
    """Whether a coin may be entered (or a position kept building) at t. market: rt_cost_bp, spreads, basis, day volume, from the snapshot
    at t. Funding enters only through settlements with time <= t."""
    ent = params["entry"]
    liq = params["liquidity"]
    w_short, w_long = params["windows_h"]
    st_s = funding_stats(rows, t_ms, w_short)
    st_l = funding_stats(rows, t_ms, w_long)
    w_exit = int(params["exit"]["window_h"])
    st_x = funding_stats(rows, t_ms, w_exit)
    reasons: List[str] = []
    if st_x["mean"] is not None and st_x["mean"] < 0:
        reasons.append(f"funding_negative_{w_exit}h")          # the exit rule would fire at once: never enter into it
    last = latest_hour(rows, t_ms)
    grace = int(params["data"]["funding_grace_h"])
    if last is None or hour_of(t_ms) - last > grace * H_MS:
        reasons.append("funding_stale")
    min_cov = D(ent["min_coverage"])
    if st_s["coverage"] < min_cov or st_l["coverage"] < min_cov:
        reasons.append("coverage")
    score = None
    if st_s["ann"] is not None and st_l["ann"] is not None:
        score = min(st_s["ann"], st_l["ann"])
        if score < D(ent["min_ann"]):
            reasons.append("carry_below_min")
        if max(st_s["ann"], st_l["ann"]) > D(ent["max_ann"]):
            reasons.append("spike_regime")
        if st_s["pos_share"] < D(ent["min_pos_share"]):
            reasons.append("persistence")
    else:
        reasons.append("no_funding")
    rt = market.get("rt_cost_bp")
    carry_bp = None
    if rt is None:
        reasons.append("no_cost_estimate")
    elif score is not None:
        carry_bp = score * Decimal(int(ent["horizon_days"])) / Decimal(365) * BP
        if carry_bp < D(ent["hurdle_mult"]) * rt:
            reasons.append("below_cost_hurdle")
    if market.get("day_vol") is None or market["day_vol"] < D(liq["min_hl_day_vol_usd"]):
        reasons.append("hl_volume")
    for k in ("spot_spread_bp", "perp_spread_bp"):
        if market.get(k) is None or market[k] > D(liq["max_spread_bp"]):
            reasons.append(k.replace("_bp", "_wide"))
    if market.get("basis_bp") is None or abs(market["basis_bp"]) > D(ent["max_entry_abs_basis_bp"]):
        reasons.append("entry_basis")
    for k in market.get("unavailable", ()):
        reasons.append(k)
    return {"coin": coin, "pass": not reasons, "reasons": reasons, "score": score,
            "ann_7d": st_s["ann"], "ann_30d": st_l["ann"], "pos_7d": st_s["pos_share"], "cov_7d": st_s["coverage"],
            "cov_30d": st_l["coverage"], "carry_bp_horizon": carry_bp, "rt_cost_bp": rt, "last_settlement_ms": last}


def rank(evals: Sequence[Mapping[str, Any]]) -> List[str]:
    ok = [e for e in evals if e["pass"]]
    ok.sort(key=lambda e: (-e["score"], e["coin"]))
    return [e["coin"] for e in ok]


@_exact
def exit_signal(rows: Sequence[Tuple[int, int, Decimal]], t_ms: int, basis_bp: Decimal, entry_basis_bp: Decimal,
                params: Mapping[str, Any] = PARAMS) -> Optional[str]:
    """Why a held position should be closed at t, or None."""
    w = int(params["exit"]["window_h"])
    st = funding_stats(rows, t_ms, w)
    if st["mean"] is not None and st["coverage"] >= D(params["entry"]["min_coverage"]) and st["mean"] < 0:
        return f"funding_negative_{w}h"
    if abs(basis_bp - entry_basis_bp) > D(params["exit"]["basis_blowout_bp"]):
        return "basis_blowout"
    return None


@_exact
def accrue_funding(perp_qty: Decimal, through_h: int, cut_h: int, rows: Sequence[Tuple[int, int, Decimal]],
                   px_at: Mapping[int, Decimal], fallback_px: Decimal, grace_h: int, t_ms: int) -> Dict[str, Any]:
    """Funding a perp position of perp_qty earns over settlement hours (through_h, cut_h], from settlements published by t.
    Payment = -perp_qty x px(H) x rate(H)."""
    by_hour: Dict[int, Decimal] = {}
    for h, tm, rate in rows:
        if through_h < h <= cut_h and tm <= t_ms:
            by_hour[h] = rate
    expected = range(through_h + H_MS, cut_h + H_MS, H_MS)
    missing = [h for h in expected if h not in by_hour]
    recent_missing = [h for h in missing if cut_h - h < grace_h * H_MS]
    if recent_missing:
        raise DataError(f"funding incomplete: {len(recent_missing)} recent settlement(s) not yet published")
    paid, fallbacks, detail = ZERO, 0, []
    for h in sorted(by_hour):
        px = px_at.get(h)
        if px is None:
            px, fallbacks = fallback_px, fallbacks + 1
        amt = q(-perp_qty * px * by_hour[h])
        paid += amt
        detail.append({"h": h, "rate": by_hour[h], "px": px, "usdc": amt})
    return {"usdc": paid, "n": len(by_hour), "venue_missing": len(missing), "px_fallbacks": fallbacks, "detail": detail}


# ------------------------------------------------------------------------------------------------ sleeve state
def new_sleeve(name: str, params: Mapping[str, Any] = PARAMS) -> Dict[str, Any]:
    cap = D(params["capital_usdc"][name])
    return {"name": name, "capital_usdc": cap, "cash_usdc": cap, "cash_usdt": ZERO, "perp_margin_usdc": ZERO,
            "last_hour_ms": None, "last_tick_ms": None, "peak_nav_usdc": cap, "last_nav_usdc": None, "last_liq_nav_usdc": None,
            "positions": {}, "cooldown": {},
            "totals": {"fees_usdc": ZERO, "funding_usdc": ZERO, "transfer_usdc": ZERO, "fx_pnl_usdc": ZERO, "realized_perp_usdc": ZERO,
                       "realized_spot_usdc": ZERO, "opened": 0, "closed": 0, "px_fallbacks": 0}}


def new_state(t_ms: int, params: Mapping[str, Any] = PARAMS) -> Dict[str, Any]:
    genesis = {"seq": 0, "kind": "genesis", "prev": FIRST_PREV, "t_ms": int(t_ms), "day": day_of(t_ms), "schema": SCHEMA,
               "execution_mode": EXECUTION_MODE, "live_order_capable": False, "params": params, "params_sha256": params_sha256(params),
               "note": "paper-shadow forward book; research D/E 2026-11-26; no orders, no keys"}
    raw = canon(genesis)
    first_closed = day_of(int(t_ms) - D_MS)
    return {"schema": SCHEMA, "engine_id": ENGINE_ID, "execution_mode": EXECUTION_MODE, "live_order_capable": False,
            "created_ms": int(t_ms), "params_sha256": params_sha256(params),
            "sleeves": {n: new_sleeve(n, params) for n in SLEEVES},
            "ledger_head": {"seq": 0, "hash": sha256_hex(raw), "day_closed": first_closed},
            "pending": {"ticks": [], "ledger_line": raw.decode("utf-8")},
            "last_ok_pc_hour": None}


_DEC_KEYS = frozenset({
    "capital_usdc", "cash_usdc", "cash_usdt", "perp_margin_usdc", "peak_nav_usdc", "last_nav_usdc", "last_liq_nav_usdc", "fees_usdc", "funding_usdc", "transfer_usdc",
    "fx_pnl_usdc", "realized_perp_usdc", "realized_spot_usdc", "target_spot_usdc", "spot_qty", "perp_qty", "perp_entry_px",
    "spot_cost_quote", "entry_basis_bp", "fx_ref",
})


def _revive(obj: Any, key: Optional[str] = None) -> Any:
    if isinstance(obj, dict):
        return {k: _revive(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_revive(v) for v in obj]
    if key in _DEC_KEYS and isinstance(obj, str):
        return D(obj)
    return obj


def load_state(raw: bytes) -> Dict[str, Any]:
    st = json.loads(raw.decode("utf-8"))
    if st.get("schema") != SCHEMA:
        raise DataError(f"unknown state schema {st.get('schema')!r}")
    st["sleeves"] = {n: _revive(s) for n, s in st["sleeves"].items()}
    return st


def dump_state(st: Mapping[str, Any]) -> bytes:
    return json.dumps(_plain(st), sort_keys=True, indent=1, allow_nan=False).encode("utf-8") + b"\n"


# ------------------------------------------------------------------------------------------------ the tick (pure)
class _Ctx:
    """One sleeve's tick: its snapshot, parameters and the fills it books."""

    def __init__(self, name: str, sl: Dict[str, Any], snap: Mapping[str, Any], params: Mapping[str, Any]):
        self.name, self.sl, self.params = name, sl, params
        self.t = int(snap["t_ms"])
        self.hour = hour_of(self.t)
        self.inst = snap["sleeves"][name]["inst"]
        self.fx = snap.get("fx")
        self.fills: List[Dict[str, Any]] = []
        self.events: List[Dict[str, Any]] = []
        f = params["fees_bp"]
        self.fee_perp = D(f["hl_perp"]) / BP
        self.fee_spot = D(f["bn_spot"] if name == "CC_BX" else f["hl_spot"]) / BP
        self.fee_fx = D(f["fx_convert"]) / BP
        self.transfer = D(params["transfer_fee_usdc"]) if name == "CC_BX" else ZERO
        self.L0 = D(params["perp_leverage_target"])
        self.depth_frac = D(params["liquidity"]["max_depth_frac"])
        self.uses_fx = name == "CC_BX"
        if self.uses_fx:
            if not self.fx:
                raise DataError("USDCUSDT book missing")
            lo, hi = (D(x) for x in params["data"]["fx_band"])
            self.x_mid = mid(self.fx["book"])
            if not lo <= self.x_mid <= hi:
                raise DataError(f"USDCUSDT {self.x_mid} outside {lo}..{hi}")
        else:
            self.x_mid = ONE

    # -- values
    def spot_value_usdc(self, coin: str, qty: Decimal) -> Decimal:
        m = mid(self.inst[coin]["spot"]["book"])
        return qty * m / self.x_mid if self.uses_fx else qty * m

    def basis_bp(self, coin: str) -> Decimal:
        perp_m = mid(self.inst[coin]["perp"]["book"])
        spot_v = mid(self.inst[coin]["spot"]["book"]) / self.x_mid
        return (perp_m / spot_v - ONE) * BP

    def numbers_basis_bp(self, coin: str) -> Decimal:
        return (mid(self.inst[coin]["perp"]["book"]) / mid(self.inst[coin]["spot"]["book"]) - ONE) * BP

    def rt_cost_bp(self, coin: str, slot_usdc: Decimal) -> Decimal:
        i = self.inst[coin]
        c = 2 * (self.fee_spot + self.fee_perp) * BP + spread_bp(i["spot"]["book"]) + spread_bp(i["perp"]["book"])
        if self.uses_fx:
            c += 2 * self.fee_fx * BP + spread_bp(self.fx["book"])
            if slot_usdc > 0:
                c += 2 * self.transfer / slot_usdc * BP
        return c

    def lot(self, coin: str) -> Decimal:
        a, b = self.inst[coin]["perp"]["step"], self.inst[coin]["spot"]["step"]
        big, small = max(a, b), min(a, b)
        if (big / small) != (big / small).to_integral_value():
            raise DataError(f"{coin}: lot steps {a} and {b} do not nest")
        return big

    def fill(self, coin: str, leg: str, side: str, qty: Decimal, quote: Decimal, fee: Decimal, ccy: str, why: str) -> None:
        fid = sha256_hex(f"{self.name}|{self.hour}|{coin}|{leg}|{side}|{len(self.fills)}".encode())[:32]
        self.fills.append({"id": fid, "t_ms": self.t, "sleeve": self.name, "coin": coin, "leg": leg, "side": side, "qty": qty,
                           "quote": q(quote), "vwap": (quote / qty).quantize(Decimal("1E-12")) if qty else ZERO, "fee": q(fee),
                           "ccy": ccy, "why": why})

    def add_fee(self, usdc: Decimal) -> None:
        self.sl["totals"]["fees_usdc"] = q(self.sl["totals"]["fees_usdc"] + usdc)

    # -- slices
    def max_slice_qty(self, coin: str, opening: bool) -> Decimal:
        i = self.inst[coin]
        sp, pp = i["spot"]["book"], i["perp"]["book"]
        if opening:          # buy spot (asks), sell perp (bids)
            cap = min(side_qty(sp["asks"]), side_qty(pp["bids"]))
        else:                # sell spot (bids), buy perp (asks)
            cap = min(side_qty(sp["bids"]), side_qty(pp["asks"]))
        return floor_step(cap * self.depth_frac, self.lot(coin))

    def min_ok(self, coin: str, qty: Decimal) -> bool:
        i = self.inst[coin]
        notional = qty * mid(i["perp"]["book"])
        if notional < D(self.params["liquidity"]["hl_min_order_usdc"]):
            return False
        if qty < i["spot"].get("min_qty", ZERO):
            return False
        if qty * mid(i["spot"]["book"]) < i["spot"].get("min_notional", ZERO):
            return False
        return True

    def open_cash_need(self, coin: str, qty: Decimal) -> Decimal:
        i = self.inst[coin]
        spot_cost = fill_quote(i["spot"]["book"]["asks"], qty) * (ONE + self.fee_spot)
        perp_px = i["perp"]["book"]["bids"][0][0]
        need = qty * perp_px / self.L0 + qty * perp_px * self.fee_perp
        if self.uses_fx:
            x_bid = self.fx["book"]["bids"][0][0]
            need += max(spot_cost / x_bid / (ONE - self.fee_fx) * (ONE + Decimal("0.001")) + self.fx["step"],
                        self.fx.get("min_notional", ZERO) / x_bid + self.fx["step"]) + self.transfer
        else:
            need += spot_cost
        return need

    def open_slice(self, pos: Dict[str, Any], qty: Decimal, why: str) -> None:
        """Buy qty spot and sell qty perp, both walking their books; move the USDC each leg needs."""
        coin = pos["coin"]
        i = self.inst[coin]
        sl = self.sl
        spot_quote = fill_quote(i["spot"]["book"]["asks"], qty)
        spot_fee = spot_quote * self.fee_spot
        perp_quote = fill_quote(i["perp"]["book"]["bids"], qty)
        perp_fee = perp_quote * self.fee_perp
        if self.uses_fx:
            need_usdt = spot_quote + spot_fee - sl["cash_usdt"]
            if need_usdt > 0:
                self.usdc_to_usdt(coin, need_usdt, why)
            sl["cash_usdt"] = q(sl["cash_usdt"] - spot_quote - spot_fee)
            sl["cash_usdc"] = q(sl["cash_usdc"] - self.transfer)
            sl["totals"]["transfer_usdc"] = q(sl["totals"]["transfer_usdc"] + self.transfer)
            self.add_fee(spot_fee / self.x_mid)
            self.fill(coin, "bn_spot", "buy", qty, spot_quote, spot_fee, "USDT", why)
        else:
            sl["cash_usdc"] = q(sl["cash_usdc"] - spot_quote - spot_fee)
            self.add_fee(spot_fee)
            self.fill(coin, "hl_spot", "buy", qty, spot_quote, spot_fee, "USDC", why)
        margin = perp_quote / self.L0
        sl["cash_usdc"] = q(sl["cash_usdc"] - margin)
        sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] + margin - perp_fee)
        self.add_fee(perp_fee)
        self.fill(coin, "hl_perp", "sell", qty, perp_quote, perp_fee, "USDC", why)
        old = -pos["perp_qty"]
        pos["perp_entry_px"] = (old * pos["perp_entry_px"] + perp_quote) / (old + qty) if old + qty > 0 else ZERO
        pos["perp_qty"] = pos["perp_qty"] - qty
        pos["spot_qty"] = pos["spot_qty"] + qty
        pos["spot_cost_quote"] = q(pos["spot_cost_quote"] + spot_quote)
        pos["fees_usdc"] = q(pos["fees_usdc"] + perp_fee + spot_fee / self.x_mid)

    def close_slice(self, pos: Dict[str, Any], qty: Decimal, why: str) -> None:
        """Sell qty spot and buy back qty perp, both walking their books; bring the USDC home."""
        coin = pos["coin"]
        i = self.inst[coin]
        sl = self.sl
        spot_quote = fill_quote(i["spot"]["book"]["bids"], qty)
        spot_fee = spot_quote * self.fee_spot
        perp_quote = fill_quote(i["perp"]["book"]["asks"], qty)
        perp_fee = perp_quote * self.fee_perp
        held = pos["spot_qty"]
        cost_part = pos["spot_cost_quote"] * qty / held
        realized_spot_quote = spot_quote - spot_fee - cost_part
        if self.uses_fx:
            sl["cash_usdt"] = q(sl["cash_usdt"] + spot_quote - spot_fee)
            self.usdt_to_usdc(coin, sl["cash_usdt"], why)
            sl["cash_usdc"] = q(sl["cash_usdc"] - self.transfer)
            sl["totals"]["transfer_usdc"] = q(sl["totals"]["transfer_usdc"] + self.transfer)
            self.add_fee(spot_fee / self.x_mid)
            self.fill(coin, "bn_spot", "sell", qty, spot_quote, spot_fee, "USDT", why)
            sl["totals"]["realized_spot_usdc"] = q(sl["totals"]["realized_spot_usdc"] + realized_spot_quote / self.x_mid)
        else:
            sl["cash_usdc"] = q(sl["cash_usdc"] + spot_quote - spot_fee)
            self.add_fee(spot_fee)
            self.fill(coin, "hl_spot", "sell", qty, spot_quote, spot_fee, "USDC", why)
            sl["totals"]["realized_spot_usdc"] = q(sl["totals"]["realized_spot_usdc"] + realized_spot_quote)
        realized = qty * pos["perp_entry_px"] - perp_quote
        release = min(qty * pos["perp_entry_px"] / self.L0, max(sl["perp_margin_usdc"] + realized - perp_fee, ZERO))
        sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] + realized - perp_fee - release)
        sl["cash_usdc"] = q(sl["cash_usdc"] + release)
        sl["totals"]["realized_perp_usdc"] = q(sl["totals"]["realized_perp_usdc"] + realized)
        self.add_fee(perp_fee)
        self.fill(coin, "hl_perp", "buy", qty, perp_quote, perp_fee, "USDC", why)
        pos["spot_cost_quote"] = q(pos["spot_cost_quote"] - cost_part)
        pos["spot_qty"] = held - qty
        pos["perp_qty"] = pos["perp_qty"] + qty
        pos["fees_usdc"] = q(pos["fees_usdc"] + perp_fee + spot_fee / self.x_mid)

    def usdc_to_usdt(self, coin: str, usdt_net: Decimal, why: str) -> None:
        fx, sl = self.fx, self.sl
        gross = usdt_net / (ONE - self.fee_fx)
        floor_usdc = ceil_step(fx.get("min_notional", ZERO) / fx["book"]["bids"][0][0], fx["step"])
        usdc = max(ceil_step(base_for_quote(fx["book"]["bids"], gross), fx["step"]), fx.get("min_qty", ZERO), floor_usdc)
        proceeds = fill_quote(fx["book"]["bids"], usdc)
        fee = proceeds * self.fee_fx
        sl["cash_usdc"] = q(sl["cash_usdc"] - usdc)
        sl["cash_usdt"] = q(sl["cash_usdt"] + proceeds - fee)
        self.add_fee(fee / self.x_mid)
        self.fill(coin, "fx", "sell_usdc", usdc, proceeds, fee, "USDT", why)

    def usdt_to_usdc(self, coin: str, usdt: Decimal, why: str) -> None:
        fx, sl = self.fx, self.sl
        if usdt <= 0:
            return
        try:
            usdc = floor_step(base_for_quote(fx["book"]["asks"], usdt), fx["step"])
        except InsufficientDepth:
            usdc = floor_step(side_qty(fx["book"]["asks"]), fx["step"])
        if usdc <= 0 or usdc < fx.get("min_qty", ZERO) or usdc * mid(fx["book"]) < fx.get("min_notional", ZERO):
            return                           # dust stays as USDT, valued at x
        cost = fill_quote(fx["book"]["asks"], usdc)
        fee = usdc * self.fee_fx
        sl["cash_usdt"] = q(sl["cash_usdt"] - cost)
        sl["cash_usdc"] = q(sl["cash_usdc"] + usdc - fee)
        self.add_fee(fee)
        self.fill(coin, "fx", "buy_usdc", usdc, cost, fee, "USDC", why)

    # -- valuation
    def perp_unrealized(self) -> Decimal:
        u = ZERO
        for coin, p in self.sl["positions"].items():
            u += p["perp_qty"] * (mid(self.inst[coin]["perp"]["book"]) - p["perp_entry_px"])
        return u

    def nav(self) -> Decimal:
        sl = self.sl
        v = sl["cash_usdc"] + sl["perp_margin_usdc"] + self.perp_unrealized() + sl["cash_usdt"] / self.x_mid
        for coin, p in sl["positions"].items():
            v += self.spot_value_usdc(coin, p["spot_qty"])
        return q(v)

    def liq_nav(self) -> Tuple[Decimal, bool]:
        sl = self.sl
        pen = D(self.params["data"]["overflow_penalty"])
        v = sl["cash_usdc"] + sl["perp_margin_usdc"]
        usdt = sl["cash_usdt"]
        partial = False
        for coin, p in sl["positions"].items():
            i = self.inst[coin]
            n = p["spot_qty"]
            buy_back, of1 = fill_quote_overflow(i["perp"]["book"]["asks"], -p["perp_qty"], False, pen)
            v += -p["perp_qty"] * p["perp_entry_px"] - buy_back * (ONE + self.fee_perp)
            sold, of2 = fill_quote_overflow(i["spot"]["book"]["bids"], n, True, pen)
            partial = partial or of1 or of2
            if self.uses_fx:
                usdt += sold * (ONE - self.fee_spot)
                v -= self.transfer
            else:
                v += sold * (ONE - self.fee_spot)
        if self.uses_fx and usdt > 0:
            try:
                usdc = base_for_quote(self.fx["book"]["asks"], usdt)
            except InsufficientDepth:
                usdc, partial = usdt / (self.fx["book"]["asks"][-1][0] * (ONE + pen)), True
            v += usdc * (ONE - self.fee_fx)
        return q(v), partial


@_exact
def tick_sleeve(name: str, sleeve: Mapping[str, Any], snap: Mapping[str, Any], funding: Mapping[str, Sequence[Tuple[int, int, Decimal]]],
                candles: Mapping[str, Mapping[int, Decimal]], params: Mapping[str, Any] = PARAMS) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """One sleeve, one exchange hour. Returns (new sleeve state, tick record). Raises DataError to hold the sleeve (fail closed).
    Same inputs, same outputs: no clock, no network, no file."""
    sl = json.loads(json.dumps(_plain(sleeve)))           # deep copy through text: the input is never changed
    sl = _revive(sl)
    t = int(snap["t_ms"])
    hour = hour_of(t)
    if sl["last_hour_ms"] is not None and hour <= int(sl["last_hour_ms"]):
        return sleeve if isinstance(sleeve, dict) else dict(sleeve), {"sleeve": name, "status": "ALREADY_DONE", "hour_ms": hour}
    if sl["last_tick_ms"] is not None and t < int(sl["last_tick_ms"]):
        raise DataError("exchange clock went backwards")
    errs = snap["sleeves"][name].get("errors") or []
    if errs:
        raise DataError("; ".join(errs))
    cx = _Ctx(name, sl, snap, params)
    grace = int(params["data"]["funding_grace_h"])
    unavailable = snap["sleeves"][name].get("unavailable") or {}

    # 1. held coins must be fully readable: a position never goes unmarked
    for coin in sorted(sl["positions"]):
        if coin not in cx.inst or coin in unavailable:
            raise DataError(f"held {coin}: {unavailable.get(coin, 'no market data')}")
        if abs(cx.numbers_basis_bp(coin)) > D(params["data"]["max_numbers_basis_bp"]):
            raise DataError(f"held {coin}: perp and spot differ by more than {params['data']['max_numbers_basis_bp']} bp")

    # 2. funding the venue paid since the last tick, on the quantities held through those hours
    funding_paid = {}
    for coin in sorted(sl["positions"]):
        p = sl["positions"][coin]
        acc = accrue_funding(p["perp_qty"], int(p["funding_through_h"]), hour, funding.get(coin, ()), candles.get(coin, {}),
                             mid(cx.inst[coin]["perp"]["book"]), grace, t)
        p["funding_usdc"] = q(p["funding_usdc"] + acc["usdc"])
        p["funding_through_h"] = hour
        sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] + acc["usdc"])
        sl["totals"]["funding_usdc"] = q(sl["totals"]["funding_usdc"] + acc["usdc"])
        sl["totals"]["px_fallbacks"] = int(sl["totals"]["px_fallbacks"]) + acc["px_fallbacks"]
        funding_paid[coin] = {"usdc": acc["usdc"], "settlements": acc["n"], "venue_missing": acc["venue_missing"],
                              "px_fallbacks": acc["px_fallbacks"]}

    # 3. USDC/USDT revaluation of the Binance legs since the last mark (attribution; the NAV is from balances)
    if cx.uses_fx:
        for coin in sorted(sl["positions"]):
            p = sl["positions"][coin]
            bn_mid = mid(cx.inst[coin]["spot"]["book"])
            fx_pnl = q(p["spot_qty"] * bn_mid * (ONE / cx.x_mid - ONE / p["fx_ref"]))
            sl["totals"]["fx_pnl_usdc"] = q(sl["totals"]["fx_pnl_usdc"] + fx_pnl)
            p["fx_ref"] = cx.x_mid

    slot = D(params["capital_usdc"][name]) * cx.L0 / (cx.L0 + ONE) / Decimal(int(params["max_positions"][name]))

    # 4. candidates (held coins included): the causal rule
    evals: Dict[str, Dict[str, Any]] = {}
    for coin in params["universe"][name]:
        if coin not in cx.inst:
            evals[coin] = {"coin": coin, "pass": False, "reasons": [unavailable.get(coin, "no_market_data")], "score": None}
            continue
        i = cx.inst[coin]
        try:
            market = {"rt_cost_bp": cx.rt_cost_bp(coin, slot), "day_vol": i["perp"].get("day_vol"),
                      "spot_spread_bp": spread_bp(i["spot"]["book"]), "perp_spread_bp": spread_bp(i["perp"]["book"]),
                      "basis_bp": cx.basis_bp(coin), "unavailable": [unavailable[coin]] if coin in unavailable else []}
            cx.lot(coin)
        except DataError as e:
            evals[coin] = {"coin": coin, "pass": False, "reasons": [str(e)], "score": None}
            continue
        evals[coin] = evaluate_candidate(coin, funding.get(coin, ()), t, market, params)
    order = rank(list(evals.values()))

    # 5. exits (a position marked exiting keeps closing every tick until flat)
    for coin in sorted(sl["positions"]):
        p = sl["positions"][coin]
        b = cx.basis_bp(coin)
        if p["status"] != "exiting":
            why = exit_signal(funding.get(coin, ()), t, b, p["entry_basis_bp"], params)
            if why:
                p["status"], p["exit_reason"] = "exiting", why
                cx.events.append({"event": "EXIT_SIGNAL", "coin": coin, "why": why, "basis_bp": b})
        if p["status"] == "exiting":
            _close_some(cx, p, p["exit_reason"])

    # 6. margin band
    _rebalance(cx)

    # 7. builds and new entries, best first; a coin closed within cooldown_h is not entered again
    liq = params["liquidity"]
    cool = sl.setdefault("cooldown", {})
    for c in [c for c, until in cool.items() if int(until) <= hour]:
        del cool[c]
    for coin in order:
        p = sl["positions"].get(coin)
        if p is None:
            if len(sl["positions"]) >= int(params["max_positions"][name]) or coin in cool:
                continue
            i = cx.inst[coin]
            target = min(slot, D(liq["max_pos_frac_day_vol"]) * i["perp"]["day_vol"])
            p = {"coin": coin, "status": "open", "spot_venue": i["spot"]["venue"], "spot_symbol": i["spot"]["symbol"],
                 "spot_quote": i["spot"]["quote"], "target_spot_usdc": q(target), "spot_qty": ZERO, "perp_qty": ZERO,
                 "perp_entry_px": ZERO, "spot_cost_quote": ZERO, "entry_basis_bp": cx.basis_bp(coin).quantize(Decimal("0.0001")),
                 "fx_ref": cx.x_mid, "funding_usdc": ZERO, "fees_usdc": ZERO, "opened_ms": t, "funding_through_h": hour,
                 "exit_reason": None}
            if _build_some(cx, p, "entry"):
                sl["positions"][coin] = p
                sl["totals"]["opened"] = int(sl["totals"]["opened"]) + 1
                cx.events.append({"event": "ENTRY", "coin": coin, "qty": p["spot_qty"], "target_spot_usdc": p["target_spot_usdc"]})
        elif p["status"] == "open":
            if cx.spot_value_usdc(coin, p["spot_qty"]) < p["target_spot_usdc"] * D(liq["build_done_frac"]):
                if _build_some(cx, p, "build"):
                    cx.events.append({"event": "BUILD", "coin": coin, "qty": p["spot_qty"]})

    # 8. the hedge invariant, and the margin band again after the trades
    for coin in sorted(sl["positions"]):
        p = sl["positions"][coin]
        if p["spot_qty"] != -p["perp_qty"]:
            cx.events.append({"event": "HEDGE_BREACH", "coin": coin, "spot_qty": p["spot_qty"], "perp_qty": p["perp_qty"]})
            raise DataError(f"{coin}: hedge invariant broken (spot {p['spot_qty']} vs perp {p['perp_qty']})")
    _rebalance(cx)
    if not sl["positions"] and sl["perp_margin_usdc"] != 0:
        sl["cash_usdc"] = q(sl["cash_usdc"] + sl["perp_margin_usdc"])
        sl["perp_margin_usdc"] = ZERO

    nav = cx.nav()
    liq_nav, partial = cx.liq_nav()
    sl["peak_nav_usdc"] = max(sl["peak_nav_usdc"], nav)
    sl["last_nav_usdc"], sl["last_liq_nav_usdc"] = nav, liq_nav
    sl["last_hour_ms"], sl["last_tick_ms"] = hour, t
    books = {}
    for coin in sorted(cx.inst):
        i = cx.inst[coin]
        books[coin] = {"perp_bid": i["perp"]["book"]["bids"][0][0], "perp_ask": i["perp"]["book"]["asks"][0][0],
                       "perp_t": i["perp"]["book"]["t"], "spot_bid": i["spot"]["book"]["bids"][0][0],
                       "spot_ask": i["spot"]["book"]["asks"][0][0], "spot_t": i["spot"]["book"].get("t")}
    cap = sl["capital_usdc"]
    pos_view = {}
    for coin in sorted(sl["positions"]):
        p = sl["positions"][coin]
        pos_view[coin] = {"status": p["status"], "spot_qty": p["spot_qty"], "perp_qty": p["perp_qty"],
                          "spot_usdc": q(cx.spot_value_usdc(coin, p["spot_qty"])),
                          "perp_usdc": q(-p["perp_qty"] * mid(cx.inst[coin]["perp"]["book"])),
                          "basis_bp": cx.basis_bp(coin).quantize(Decimal("0.01")), "entry_basis_bp": p["entry_basis_bp"],
                          "funding_usdc": p["funding_usdc"], "fees_usdc": p["fees_usdc"], "target_spot_usdc": p["target_spot_usdc"]}
    rec = {"key": f"{name}:{hour}", "sleeve": name, "status": "TICKED", "hour_ms": hour, "t_ms": t, "t_utc": iso(t),
           "nav_usdc": nav, "liq_nav_usdc": liq_nav, "liq_partial": partial, "return_pct": q((nav / cap - ONE) * 100),
           "drawdown_pct": q((ONE - nav / sl["peak_nav_usdc"]) * 100) if sl["peak_nav_usdc"] > 0 else ZERO,
           "cash_usdc": sl["cash_usdc"], "cash_usdt": sl["cash_usdt"], "perp_margin_usdc": sl["perp_margin_usdc"],
           "usdcusdt_mid": cx.x_mid if cx.uses_fx else None, "positions": pos_view, "funding": funding_paid,
           "events": cx.events, "fills": cx.fills, "totals": dict(sl["totals"]), "books": books,
           "candidates": {c: _slim_eval(e) for c, e in sorted(evals.items())}, "ranked": order}
    return sl, rec


def _slim_eval(e: Mapping[str, Any]) -> Dict[str, Any]:
    out = {"pass": e["pass"], "reasons": list(e["reasons"])}
    for k in ("ann_7d", "ann_30d", "pos_7d", "cov_30d", "carry_bp_horizon", "rt_cost_bp"):
        v = e.get(k)
        if isinstance(v, Decimal):
            out[k] = v.quantize(Decimal("0.0001"))
    return out


def _build_some(cx: _Ctx, p: Dict[str, Any], why: str) -> bool:
    """One slice toward the position's target: capped by depth, the target, the cash, lots and minimums. True when something filled."""
    coin = p["coin"]
    i = cx.inst[coin]
    lot = cx.lot(coin)
    spot_mid_usdc = cx.spot_value_usdc(coin, ONE)
    want = (p["target_spot_usdc"] - cx.spot_value_usdc(coin, p["spot_qty"])) / spot_mid_usdc
    qty = min(floor_step(max(want, ZERO), lot), cx.max_slice_qty(coin, opening=True))
    if qty <= 0:
        return False
    free = cx.sl["cash_usdc"]
    try:
        need = cx.open_cash_need(coin, qty)
    except InsufficientDepth:
        return False
    if need > free:
        qty = floor_step(qty * free / need * Decimal("0.99"), lot)
        if qty <= 0:
            return False
        try:
            if cx.open_cash_need(coin, qty) > free:
                return False
        except InsufficientDepth:
            return False
    if qty * spot_mid_usdc < D(cx.params["liquidity"]["min_slice_usdc"]) or not cx.min_ok(coin, qty):
        return False
    try:
        cx.open_slice(p, qty, why)
    except InsufficientDepth:
        return False
    return True


def _close_some(cx: _Ctx, p: Dict[str, Any], why: str, qty: Optional[Decimal] = None) -> None:
    """Close one slice (or qty) of a position; when nothing is left the position is removed and counted."""
    coin = p["coin"]
    lot = cx.lot(coin)
    held = p["spot_qty"]
    cap = cx.max_slice_qty(coin, opening=False)
    want = held if qty is None else min(held, ceil_step(qty, lot))
    take = min(want, cap)
    left = held - take
    if left > 0 and (left * cx.spot_value_usdc(coin, ONE) < 2 * D(cx.params["liquidity"]["min_slice_usdc"]) or not cx.min_ok(coin, left)):
        take = held if held <= cap else take        # do not leave dust behind when the book allows the whole close
    if take <= 0 or (take < held and not cx.min_ok(coin, take)):
        cx.events.append({"event": "CLOSE_DEFERRED", "coin": coin, "why": why, "held": held, "book_cap": cap})
        return
    try:
        cx.close_slice(p, take, why)
    except InsufficientDepth:
        cx.events.append({"event": "CLOSE_DEFERRED", "coin": coin, "why": why, "held": held, "book_cap": cap})
        return
    cx.events.append({"event": "CLOSE", "coin": coin, "qty": take, "why": why, "left": p["spot_qty"]})
    if p["spot_qty"] == 0:
        cx.events.append({"event": "CLOSED", "coin": coin, "why": why, "funding_usdc": p["funding_usdc"], "fees_usdc": p["fees_usdc"],
                          "opened_ms": p["opened_ms"], "closed_ms": cx.t})
        del cx.sl["positions"][coin]
        cx.sl["totals"]["closed"] = int(cx.sl["totals"]["closed"]) + 1
        cx.sl.setdefault("cooldown", {})[coin] = cx.hour + int(cx.params["exit"]["cooldown_h"]) * H_MS


def _rebalance(cx: _Ctx) -> None:
    """Keep perp leverage inside [lev_low, lev_high]: top up from idle USDC, else trim every position; release excess margin."""
    sl = cx.sl
    if not sl["positions"]:
        return
    n_perp = sum((-p["perp_qty"] * mid(cx.inst[c]["perp"]["book"]) for c, p in sl["positions"].items()), ZERO)
    if n_perp <= 0:
        return
    e = sl["perp_margin_usdc"] + cx.perp_unrealized()
    hi, lo = D(cx.params["lev_high"]), D(cx.params["lev_low"])
    lev = n_perp / e if e > 0 else None
    if lev is not None and lo <= lev <= hi:
        return
    if lev is not None and lev < lo:
        amt = q(min(e - n_perp / cx.L0, sl["perp_margin_usdc"]))
        if amt > 0:
            sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] - amt)
            sl["cash_usdc"] = q(sl["cash_usdc"] + amt)
            cx.events.append({"event": "MARGIN_RELEASE", "usdc": amt, "leverage": lev.quantize(Decimal("0.001"))})
        return
    need = n_perp / cx.L0 - e
    top = q(min(need, max(sl["cash_usdc"], ZERO)))
    if top > 0:
        sl["cash_usdc"] = q(sl["cash_usdc"] - top)
        sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] + top)
        cx.events.append({"event": "MARGIN_TOP_UP", "usdc": top, "leverage": lev.quantize(Decimal("0.001")) if lev else None})
    if top >= q(need):
        return
    e = sl["perp_margin_usdc"] + cx.perp_unrealized()
    s_val = sum((cx.spot_value_usdc(c, p["spot_qty"]) for c, p in sl["positions"].items()), ZERO)
    f = (n_perp - cx.L0 * e) / (n_perp + cx.L0 * s_val)
    if f <= 0:
        return
    cx.events.append({"event": "TRIM", "fraction": f.quantize(Decimal("0.000001"))})
    for coin in sorted(list(sl["positions"])):
        p = sl["positions"][coin]
        _close_some(cx, p, "margin_trim", p["spot_qty"] * f)
    if sl["positions"]:
        n_perp = sum((-p["perp_qty"] * mid(cx.inst[c]["perp"]["book"]) for c, p in sl["positions"].items()), ZERO)
        e = sl["perp_margin_usdc"] + cx.perp_unrealized()
        move = q(min(max(n_perp / cx.L0 - e, ZERO), max(sl["cash_usdc"], ZERO)))
        if move > 0:
            sl["cash_usdc"] = q(sl["cash_usdc"] - move)
            sl["perp_margin_usdc"] = q(sl["perp_margin_usdc"] + move)


@_exact
def tick_book(state: Mapping[str, Any], snap: Mapping[str, Any], funding: Mapping[str, Sequence[Tuple[int, int, Decimal]]],
              candles: Mapping[str, Mapping[int, Decimal]], params: Mapping[str, Any] = PARAMS) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Both sleeves and, when a UTC day has closed and both ticked cleanly on the new day, that day's ledger line.
    Returns (new state, report). The new state carries this tick's records and line under "pending" for the writer."""
    st = load_state(dump_state(state))
    t = int(snap["t_ms"])
    report: Dict[str, Any] = {"t_ms": t, "t_utc": iso(t), "sleeves": {}, "ledger_line": None}
    ticks: List[Dict[str, Any]] = []
    changed = False
    for name in SLEEVES:
        try:
            new_sl, rec = tick_sleeve(name, st["sleeves"][name], snap, funding, candles, params)
        except DataError as e:
            report["sleeves"][name] = {"status": "HELD_FAIL_CLOSED", "why": str(e)}
            continue
        if rec["status"] == "TICKED":
            st["sleeves"][name] = new_sl
            ticks.append(rec)
            changed = True
        cur = st["sleeves"][name]
        report["sleeves"][name] = {"status": rec["status"], "nav_usdc": cur.get("last_nav_usdc"), "liq_nav_usdc": cur.get("last_liq_nav_usdc"),
                                   "events": len(rec.get("events", ())), "positions": sorted((cur.get("positions") or {}).keys())}
    line = None
    today = day_of(t)
    closed = day_of(t - D_MS)
    head = st["ledger_head"]
    all_today = all(st["sleeves"][n]["last_tick_ms"] is not None and day_of(int(st["sleeves"][n]["last_tick_ms"])) == today
                    for n in SLEEVES)
    if closed > head["day_closed"] and all_today:
        body = {"seq": int(head["seq"]) + 1, "kind": "day", "day": closed, "prev": head["hash"], "t_ms": t, "t_utc": iso(t),
                "covers_from": _next_day(head["day_closed"]), "params_sha256": st["params_sha256"],
                "execution_mode": EXECUTION_MODE, "sleeves": {n: _ledger_view(st["sleeves"][n]) for n in SLEEVES}}
        body["state_sha256"] = sha256_hex(canon(st["sleeves"]))
        raw = canon(body)
        line = raw.decode("utf-8")
        st["ledger_head"] = {"seq": body["seq"], "hash": sha256_hex(raw), "day_closed": closed}
        report["ledger_line"] = {"seq": body["seq"], "day": closed}
        changed = True
    if changed:
        st["pending"] = {"ticks": ticks, "ledger_line": line}
    report["changed"] = changed
    return st, report


def _next_day(day: str) -> str:
    d = _dt.date.fromisoformat(day) + _dt.timedelta(days=1)
    return d.isoformat()


def _ledger_view(sl: Mapping[str, Any]) -> Dict[str, Any]:
    units = {c: {"spot_qty": p["spot_qty"], "perp_qty": p["perp_qty"], "perp_entry_px": p["perp_entry_px"], "status": p["status"]}
             for c, p in sorted(sl["positions"].items())}
    out = {"capital_usdc": sl["capital_usdc"], "cash_usdc": sl["cash_usdc"], "cash_usdt": sl["cash_usdt"],
           "perp_margin_usdc": sl["perp_margin_usdc"], "units": units, "totals": sl["totals"], "last_tick_ms": sl["last_tick_ms"],
           "nav_usdc": sl["last_nav_usdc"], "liq_nav_usdc": sl["last_liq_nav_usdc"]}
    return out


# ------------------------------------------------------------------------------------------------ ledger check
def verify_ledger(raw: bytes, expect_head: Optional[str] = None) -> Dict[str, Any]:
    """Re-check the chain: numbering, links, canonical form, days strictly increasing and not before the genesis day, and, when
    expect_head is given (the state's ledger_head hash, or a time-stamped copy), that the last line is the one it names: the chain
    protects every line before the head, the head itself needs an outside copy."""
    problems: List[str] = []
    prev, last_day, n, head, first_day = FIRST_PREV, None, 0, None, None
    if raw and not raw.endswith(b"\n"):
        problems.append("torn last line")
    for i, line in enumerate(x for x in raw.split(b"\n") if x):
        try:
            e = json.loads(line)
        except ValueError:
            problems.append(f"line {i}: not JSON")
            break
        if canon(e) != line:
            problems.append(f"line {i}: not in canonical form")
        if e.get("seq") != i:
            problems.append(f"line {i}: numbered {e.get('seq')}")
        if e.get("prev") != prev:
            problems.append(f"line {i}: does not follow the line before it")
        if i == 0:
            first_day = str(e.get("day"))
            if e.get("kind") != "genesis":
                problems.append("line 0 is not the genesis")
        if i > 0:
            if first_day is not None and str(e.get("day")) < first_day:
                problems.append(f"line {i}: day {e.get('day')} before the genesis day {first_day}")
            if e.get("kind") != "day":
                problems.append(f"line {i}: kind {e.get('kind')!r}")
            if last_day is not None and str(e.get("day")) <= last_day:
                problems.append(f"line {i}: day {e.get('day')} not after {last_day}")
            last_day = str(e.get("day"))
        prev = sha256_hex(line)
        head = prev
        n += 1
    if expect_head is not None and head != expect_head:
        problems.append("the last line is not the head the state names")
    return {"ok": not problems and n > 0, "lines": n, "head": head, "problems": problems + ([] if n else ["empty ledger"])}


# ================================================================================================ I/O (network, files); nothing above calls it
def _hl_post_default(body: Mapping[str, Any], timeout_s: float = 15.0) -> Any:
    """Hyperliquid info request through the machine's shared request budget (apex.ratelimit, research priority)."""
    from apex import ratelimit as RL
    RL.acquire(RL.info_weight(dict(body)), "research")
    data = json.dumps(body).encode("utf-8")
    payload = _retry(lambda: _urlopen_json(_urlrequest.Request(HL_INFO, data=data, method="POST",
                                                               headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}),
                                           timeout_s))
    RL.charge_items(dict(body), payload, "research")
    return payload


def _bn_get_default(path: str, params: Mapping[str, Any], timeout_s: float = 15.0) -> Any:
    qs = _urlparse.urlencode([(k, v) for k, v in params.items()])
    url = f"{BN_API}{path}?{qs}" if qs else f"{BN_API}{path}"
    return _retry(lambda: _urlopen_json(_urlrequest.Request(url, headers={"User-Agent": USER_AGENT}), timeout_s))


def _urlopen_json(req: _urlrequest.Request, timeout_s: float) -> Any:
    with _urlrequest.urlopen(req, timeout=timeout_s) as r:
        return json.loads(r.read().decode("utf-8"))


def _retry(call: Callable[[], Any], tries: int = 3, pause_s: float = 1.5) -> Any:
    """A read of public data, retried on a dropped connection (seen on api.binance.com from this PC). Never retried around a refusal:
    an HTTP error status is raised at once."""
    for i in range(tries):
        try:
            return call()
        except _urlrequest.HTTPError:
            raise
        except (OSError, http.client.HTTPException):
            if i == tries - 1:
                raise
            time.sleep(pause_s)
    raise RuntimeError("unreachable")


FETCH_ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, http.client.HTTPException)


def _assert_safe_dir(root: Path, target: Path) -> None:
    raw = str(target).replace("\\", "/").lower()
    if "state/mainnet" in raw:
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing {target}")
    rel = target.resolve().relative_to(root.resolve())
    parts = tuple(p.lower() for p in rel.parts)
    if parts[:2] == ("state", "mainnet") or parts[:2] != ("state", "paper"):
        raise ValueError(f"FAIL_CLOSED_PAPER_GUARD: {rel} is not under state/paper")


def parse_funding_page(coin: str, page: Any, max_abs: Decimal) -> List[Tuple[int, int, Decimal]]:
    if not isinstance(page, list):
        raise DataError(f"fundingHistory {coin}: not a list")
    out = []
    for r in page:
        if not isinstance(r, Mapping) or r.get("coin") != coin:
            raise DataError(f"fundingHistory {coin}: foreign or malformed row")
        tm = r.get("time")
        if isinstance(tm, bool) or not isinstance(tm, int):
            raise DataError(f"fundingHistory {coin}: bad time")
        rate = D(r.get("fundingRate"))
        if abs(rate) > max_abs:
            raise DataError(f"fundingHistory {coin}: rate {rate} beyond the venue cap")
        out.append((hour_of(tm), int(tm), rate))
    if [x[1] for x in out] != sorted(x[1] for x in out):
        raise DataError(f"fundingHistory {coin}: not in time order")
    return out


def refresh_funding(cache_path: Path, coin: str, hl_post: Callable[[Mapping[str, Any]], Any], hl_now_ms: int,
                    params: Mapping[str, Any] = PARAMS, write: Callable[[Path, bytes], None] = None) -> List[Tuple[int, int, Decimal]]:
    """The coin's hourly settlements for the last funding_history_days, from a local cache topped up from the venue (500 a page)."""
    keep_ms = int(params["data"]["funding_history_days"]) * D_MS
    max_abs = D(params["data"]["max_abs_rate"])
    rows: Dict[int, Tuple[int, int, Decimal]] = {}
    if cache_path.exists():
        try:
            doc = json.loads(cache_path.read_text(encoding="utf-8"))
            for h, tm, rate in doc.get("rows", []):
                rows[int(h)] = (int(h), int(tm), D(rate))
        except (ValueError, DataError, TypeError):
            rows = {}                              # a damaged cache is rebuilt from the venue, never trusted
    start = max(rows.values(), key=lambda r: r[1])[1] + 1 if rows else hl_now_ms - keep_ms
    while True:
        page = parse_funding_page(coin, hl_post({"type": "fundingHistory", "coin": coin, "startTime": int(start)}), max_abs)
        if not page:
            break
        for h, tm, rate in page:
            if h in rows and rows[h][2] != rate:
                raise DataError(f"fundingHistory {coin}: two different rates for hour {iso(h)}")
            rows[h] = (h, tm, rate)
        if len(page) < 500:
            break
        nxt = page[-1][1] + 1
        if nxt <= start:
            raise DataError(f"fundingHistory {coin}: non-progressing page")
        start = nxt
    floor = hl_now_ms - keep_ms
    kept = sorted((r for r in rows.values() if r[0] >= floor), key=lambda r: r[0])
    if write is not None:
        write(cache_path, json.dumps({"coin": coin, "rows": [[h, tm, S(rate)] for h, tm, rate in kept]}, separators=(",", ":")).encode())
    return kept


def _spot_markets(spot_meta: Any, want: Mapping[str, str]) -> Dict[str, Dict[str, Any]]:
    """HL spot market of each wanted token against USDC, found by token name (spot universe and ctx lists are not positional)."""
    meta = spot_meta[0]
    toks = {t["index"]: t for t in meta["tokens"]}
    found: Dict[str, Dict[str, Any]] = {}
    for u in meta["universe"]:
        base, quote = (toks[i]["name"] for i in u["tokens"])
        for coin, tok in want.items():
            if base == tok and quote == "USDC":
                if coin in found:
                    raise DataError(f"two {tok}/USDC spot markets")
                found[coin] = {"name": u["name"], "step": Decimal(1).scaleb(-int(toks[u["tokens"][0]]["szDecimals"]))}
    return found


def gather(state: Mapping[str, Any], funding_dir: Path, *, hl_post: Callable, bn_get: Callable, mono: Callable[[], float],
           params: Mapping[str, Any] = PARAMS, write_cache: Optional[Callable[[Path, bytes], None]] = None) -> Tuple[Dict, Dict, Dict]:
    """Read everything one tick needs. Returns (snapshot, funding rows, candles). Errors are attached to the sleeve they hold."""
    snap: Dict[str, Any] = {"t_ms": None, "fx": None, "sleeves": {n: {"inst": {}, "errors": [], "unavailable": {}} for n in SLEEVES}}
    recv: Dict[str, List[float]] = {n: [] for n in SLEEVES}
    held = {n: set((state["sleeves"][n].get("positions") or {}).keys()) for n in SLEEVES}

    def fail_all(msg: str) -> Tuple[Dict, Dict, Dict]:
        for n in SLEEVES:
            snap["sleeves"][n]["errors"].append(msg)
        return snap, {}, {}

    try:
        meta = hl_post({"type": "metaAndAssetCtxs"})
        spot_meta = hl_post({"type": "spotMetaAndAssetCtxs"})
        perp = {}
        for u, c in zip(meta[0]["universe"], meta[1]):
            perp[u["name"]] = {"step": Decimal(1).scaleb(-int(u["szDecimals"])), "max_lev": int(u.get("maxLeverage") or 1),
                               "delisted": bool(u.get("isDelisted")), "day_vol": D(c.get("dayNtlVlm"))}
        hl_spot = _spot_markets(spot_meta, params["hl_spot_token"])
    except (DataError, *FETCH_ERRORS) as e:
        return fail_all(f"hyperliquid meta: {type(e).__name__}: {e}")

    hl_times: List[int] = []
    hl_books: Dict[str, Dict[str, Any]] = {}

    def hl_book(name: str) -> Dict[str, Any]:
        if name not in hl_books:
            b = parse_hl_book(hl_post({"type": "l2Book", "coin": name}))
            b["recv"] = mono()
            hl_books[name] = b
            hl_times.append(b["t"])
        return hl_books[name]

    # CC_HL: HL spot + HL perp
    for coin in params["universe"]["CC_HL"]:
        try:
            if coin not in perp or perp[coin]["delisted"]:
                raise DataError("perp not listed")
            if coin not in hl_spot:
                raise DataError("no HL spot market")
            pb, sb = hl_book(coin), hl_book(hl_spot[coin]["name"])
            snap["sleeves"]["CC_HL"]["inst"][coin] = {
                "perp": {"book": pb, **perp[coin]},
                "spot": {"book": sb, "step": hl_spot[coin]["step"], "venue": "hyperliquid", "symbol": hl_spot[coin]["name"], "quote": "USDC"}}
            recv["CC_HL"] += [pb["recv"], sb["recv"]]
        except (DataError, *FETCH_ERRORS) as e:
            snap["sleeves"]["CC_HL"]["unavailable"][coin] = f"data: {type(e).__name__}: {e}"

    # CC_BX: Binance spot + HL perp, valued through USDCUSDT
    bx = list(params["universe"]["CC_BX"])
    symbols = {c: f"{c}USDT" for c in bx}
    try:
        info = bn_get("/api/v3/exchangeInfo", {"symbols": json.dumps(sorted(list(symbols.values()) + ["USDCUSDT"]), separators=(",", ":"))})
        filt = {}
        for s in info["symbols"]:
            f = {x["filterType"]: x for x in s["filters"]}
            filt[s["symbol"]] = {"status": s["status"], "base": s["baseAsset"], "quote": s["quoteAsset"],
                                 "step": D(f["LOT_SIZE"]["stepSize"]), "min_qty": D(f["LOT_SIZE"]["minQty"]),
                                 "min_notional": D((f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}).get("minNotional", "0"))}
        fxf = filt["USDCUSDT"]
        if fxf["status"] != "TRADING":
            raise DataError("USDCUSDT not trading")
        fxb = parse_bn_depth(bn_get("/api/v3/depth", {"symbol": "USDCUSDT", "limit": 20}), "USDCUSDT")
        fxb["recv"] = mono()
        recv["CC_BX"].append(fxb["recv"])
        snap["fx"] = {"book": fxb, "step": fxf["step"], "min_qty": fxf["min_qty"], "min_notional": fxf["min_notional"]}
        for coin in bx:
            sym = symbols[coin]
            try:
                f = filt.get(sym)
                if f is None or f["status"] != "TRADING" or f["quote"] != "USDT" or f["base"] != coin:
                    raise DataError(f"{sym} not a trading USDT pair")
                if coin not in perp or perp[coin]["delisted"]:
                    raise DataError("perp not listed")
                sb = parse_bn_depth(bn_get("/api/v3/depth", {"symbol": sym, "limit": 20}), sym)
                sb["recv"] = mono()
                pb = hl_book(coin)
                snap["sleeves"]["CC_BX"]["inst"][coin] = {
                    "perp": {"book": pb, **perp[coin]},
                    "spot": {"book": sb, "step": f["step"], "min_qty": f["min_qty"], "min_notional": f["min_notional"],
                             "venue": "binance", "symbol": sym, "quote": "USDT"}}
                recv["CC_BX"] += [sb["recv"], pb["recv"]]
            except (DataError, *FETCH_ERRORS) as e:
                snap["sleeves"]["CC_BX"]["unavailable"][coin] = f"data: {type(e).__name__}: {e}"
    except (DataError, *FETCH_ERRORS) as e:
        snap["sleeves"]["CC_BX"]["errors"].append(f"binance: {type(e).__name__}: {e}")

    if not hl_times:
        return fail_all("no Hyperliquid book read")
    t = max(hl_times)
    snap["t_ms"] = t
    skew_ms = int(params["data"]["max_book_skew_s"]) * 1000
    for n in SLEEVES:
        for coin, i in list(snap["sleeves"][n]["inst"].items()):
            for leg in ("perp", "spot"):
                bt = i[leg]["book"].get("t")
                if bt is not None and t - bt > skew_ms:
                    snap["sleeves"][n]["unavailable"][coin] = f"{leg} book {round((t - bt) / 1000)} s older than the newest"
                    del snap["sleeves"][n]["inst"][coin]
                    break
        if recv[n] and max(recv[n]) - min(recv[n]) > float(params["data"]["max_receipt_spread_s"]):
            snap["sleeves"][n]["errors"].append("books read too far apart")

    # funding: every coin any sleeve may hold or enter
    funding: Dict[str, List[Tuple[int, int, Decimal]]] = {}
    coins = sorted(set(params["universe"]["CC_HL"]) | set(params["universe"]["CC_BX"]) | held["CC_HL"] | held["CC_BX"])
    for coin in coins:
        try:
            funding[coin] = refresh_funding(funding_dir / f"{coin}.json", coin, hl_post, t, params, write_cache)
        except (DataError, *FETCH_ERRORS) as e:
            for n in SLEEVES:
                if coin in held[n]:
                    snap["sleeves"][n]["errors"].append(f"funding {coin}: {e}")
                elif coin in params["universe"][n]:
                    snap["sleeves"][n]["unavailable"].setdefault(coin, f"funding: {e}")

    # candle closes to price the settlements of held coins
    candles: Dict[str, Dict[int, Decimal]] = {}
    for n in SLEEVES:
        for coin in sorted(held[n]):
            if coin in candles:
                continue
            p = state["sleeves"][n]["positions"][coin]
            start = int(p["funding_through_h"])
            if hour_of(t) <= start:
                candles[coin] = {}
                continue
            try:
                raw = hl_post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": start, "endTime": hour_of(t)}})
                if not isinstance(raw, list):
                    raise DataError("candleSnapshot: not a list")
                candles[coin] = {int(c["t"]) + H_MS: D(c["c"]) for c in raw}
            except (DataError, *FETCH_ERRORS):
                candles[coin] = {}                 # priced at the snapshot mid instead, and counted as such
    return snap, funding, candles


# ------------------------------------------------------------------------------------------------ files
def _write_durable(path: Path, raw: bytes) -> None:
    from apex import fsutil
    fsutil.write_durable(path, raw, backup=True)


def _tail_lines(path: Path, max_bytes: int = 1 << 20) -> List[bytes]:
    if not path.exists():
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read()
    lines = data.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]
    return [x for x in lines if x]


def _append(path: Path, raw: bytes) -> None:
    with open(path, "ab") as f:
        f.write(raw + b"\n")
        f.flush()
        os.fsync(f.fileno())


def _repair_torn(path: Path) -> None:
    """A crash mid-append leaves a line with no newline: it is moved aside, never parsed or extended."""
    if not path.exists() or not path.stat().st_size:
        return
    raw = path.read_bytes()
    if raw.endswith(b"\n"):
        return
    cut = raw.rfind(b"\n") + 1
    aside = path.with_name(path.name + f".torn-{sha256_hex(raw[cut:])[:12]}")
    aside.write_bytes(raw[cut:])
    with open(path, "r+b") as f:
        f.truncate(cut)


def flush_pending(state_dir: Path, st: Mapping[str, Any]) -> Dict[str, int]:
    """Complete the append-only logs from the state's pending part. Idempotent: what is already there is not written again."""
    pend = st.get("pending") or {}
    out = {"ticks": 0, "ledger": 0}
    ticks_p = state_dir / "ticks.jsonl"
    _repair_torn(ticks_p)
    if pend.get("ticks"):
        have = set()
        for line in _tail_lines(ticks_p):
            try:
                have.add(json.loads(line).get("key"))
            except ValueError:
                continue
        for rec in pend["ticks"]:
            if rec["key"] not in have:
                _append(ticks_p, canon(rec))
                out["ticks"] += 1
    line = pend.get("ledger_line")
    if line:
        led = state_dir / "ledger.jsonl"
        _repair_torn(led)
        raw = line.encode("utf-8")
        want = json.loads(raw)
        tail = _tail_lines(led, 1 << 16)
        last = json.loads(tail[-1]) if tail else None
        last_seq = int(last["seq"]) if last else -1
        if last_seq == want["seq"]:
            if tail[-1] != raw:
                raise DataError(f"ledger line {want['seq']} on disk differs from the state's")
        elif last_seq == want["seq"] - 1:
            if want["prev"] != (sha256_hex(tail[-1]) if tail else FIRST_PREV):
                raise DataError("ledger line does not follow the last line on disk")
            _append(led, raw)
            out["ledger"] = 1
        else:
            raise DataError(f"ledger on disk ends at seq {last_seq}; the state expects {want['seq'] - 1}")
    return out


class _Lock:
    """One writer at a time in the book's folder. A lock older than STALE_S (a killed run) is taken over."""
    STALE_S = 900

    def __init__(self, path: Path, wall: Callable[[], float]):
        self.path, self.wall, self.fd = path, wall, None

    def __enter__(self):
        for _ in range(2):
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{os.getpid()} {self.wall():.0f}\n".encode())
                return self
            except FileExistsError:
                try:
                    age = self.wall() - self.path.stat().st_mtime
                except OSError:
                    continue
                if age < self.STALE_S:
                    raise RuntimeError(f"another carry-book run holds {self.path} ({age:.0f} s)")
                try:
                    self.path.unlink()
                except OSError:
                    pass
        raise RuntimeError(f"could not take {self.path}")

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            try:
                self.path.unlink()
            except OSError:
                pass


def run_tick(root: Path, *, hl_post: Optional[Callable] = None, bn_get: Optional[Callable] = None, mono: Callable[[], float] = time.monotonic,
             wall: Callable[[], float] = time.time, if_due: bool = False, params: Mapping[str, Any] = PARAMS,
             write: Callable[[Path, bytes], None] = None) -> Dict[str, Any]:
    """One hourly pass: repair the logs, read the market, tick both sleeves, write the state then the logs and the summary."""
    root = Path(root).resolve()
    state_dir = root / DEFAULT_SUBDIR
    _assert_safe_dir(root, state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    write = write or _write_durable
    hl_post = hl_post or _hl_post_default
    bn_get = bn_get or _bn_get_default
    state_p = state_dir / "book_state.json"
    pc_hour = int(wall()) // 3600
    with _Lock(state_dir / ".lock", wall):
        st = load_state(state_p.read_bytes()) if state_p.exists() else None
        if st is not None:
            flush_pending(state_dir, st)
            if if_due and st.get("last_ok_pc_hour") == pc_hour:
                return {"status": "NOT_DUE", "pc_hour": pc_hour}
        snap, funding, candles = gather(st or {"sleeves": {n: {"positions": {}} for n in SLEEVES}}, state_dir / "funding",
                                        hl_post=hl_post, bn_get=bn_get, mono=mono, params=params, write_cache=write)
        if snap["t_ms"] is None:
            return {"status": "HELD_FAIL_CLOSED", "why": [e for n in SLEEVES for e in snap["sleeves"][n]["errors"]][:3]}
        fresh = st is None
        if fresh:                                  # the genesis line goes down whole before anything trades
            st = new_state(snap["t_ms"], params)
            write(state_p, dump_state(st))
            flush_pending(state_dir, st)
        new, report = tick_book(st, snap, funding, candles, params)
        ok = all(report["sleeves"][n]["status"] in ("TICKED", "ALREADY_DONE") for n in SLEEVES)
        if ok:
            new["last_ok_pc_hour"] = pc_hour
        if report["changed"] or new.get("last_ok_pc_hour") != st.get("last_ok_pc_hour"):
            write(state_p, dump_state(new))
            flush_pending(state_dir, new)
            write(state_dir / "summary.json", json.dumps(_plain(summarize(new, report)), indent=1, sort_keys=True).encode() + b"\n")
        report["status"] = "OK" if ok else "PARTIAL_FAIL_CLOSED"
        report["fresh"] = fresh
        return report


def summarize(st: Mapping[str, Any], report: Mapping[str, Any]) -> Dict[str, Any]:
    out = {"engine_id": ENGINE_ID, "execution_mode": EXECUTION_MODE, "live_order_capable": False, "as_of_ms": report.get("t_ms"),
           "as_of_utc": report.get("t_utc"), "ledger_head": st["ledger_head"], "params_sha256": st["params_sha256"], "sleeves": {}}
    for n in SLEEVES:
        sl = st["sleeves"][n]
        rep = report["sleeves"].get(n, {})
        out["sleeves"][n] = {"status": rep.get("status"), "why": rep.get("why"), "nav_usdc": sl["last_nav_usdc"],
                             "liq_nav_usdc": sl["last_liq_nav_usdc"], "capital_usdc": sl["capital_usdc"],
                             "cash_usdc": sl["cash_usdc"], "perp_margin_usdc": sl["perp_margin_usdc"], "cash_usdt": sl["cash_usdt"],
                             "last_tick_utc": iso(sl["last_tick_ms"]), "totals": sl["totals"],
                             "positions": {c: {"status": p["status"], "spot_qty": p["spot_qty"], "perp_qty": p["perp_qty"],
                                               "target_spot_usdc": p["target_spot_usdc"], "funding_usdc": p["funding_usdc"],
                                               "fees_usdc": p["fees_usdc"], "entry_basis_bp": p["entry_basis_bp"],
                                               "opened_utc": iso(p["opened_ms"])} for c, p in sorted(sl["positions"].items())}}
    return out
