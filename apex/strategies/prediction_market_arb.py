"""Institutional Prediction Market Arbitrage Engine (Frontier Edge #8).

Why (docs/pending/STRAT_PREDICTION_MARKET_ARB.md; docs/GROUND_TRUTH.md §0, §1, §5, §6):
  - Multi-outcome prediction markets (Polymarket CLOB / NegRisk, Kalshi) frequently drift away
    from probability-sum unity across mutually exclusive outcomes, but mid-price checks
    fabricate illusory arbitrage. Walking real finite-depth L2 asks/bids across all N outcomes,
    charging exact venue fees, and gating on annualized ROE over capital lockup separates
    executable Dutch-Book bundles from unfillable Mirage spreads.
  - Cross-venue event arbitrage (Polymarket vs. Kalshi) requires asymmetric fee modeling
    (Kalshi's quadratic cent-rounded taker fee vs. Polymarket's symmetric CTF tier), strict
    quote-skew/freshness gates, and an explicit resolution-rule mismatch haircut.
  - Crypto binary and barrier prediction contracts ("Will BTC >= K on T?" and "Will BTC touch
    B before T?") are structurally tethered to institutional options surfaces (Deribit SVI IV).
    Exact closed-form Black-Scholes European digital pricing, reflection-principle /
    Reiner-Rubinstein one-touch barrier pricing, and tight call/put-spread replication bounds
    expose actionable prediction-market vs. options dislocations net of replication friction.

Pure causal Python (stdlib + numpy + scipy only). ZERO network calls, ZERO disk I/O, ZERO
wallet/signing imports, and 100% JSON-safe finite outputs.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
import hashlib
import math
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
from scipy.special import log_ndtr, ndtr

# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------
BP_DENOM: float = 10_000.0
DAYS_PER_YEAR: float = 365.0

KALSHI_DEFAULT_TAKER_MULT: float = 0.07
KALSHI_DEFAULT_MAKER_MULT: float = 0.0175
POLYMARKET_DEFAULT_FEE_RATE: float = 0.0

DEFAULT_MAX_SIZE_USD: float = 10_000.0
DEFAULT_MIN_ANN_ROE: float = 0.10
DEFAULT_MAX_SKEW_MS: int = 2_000
DEFAULT_RESOLUTION_RISK_BP: float = 50.0
DEFAULT_REPLICATION_COST_BP: float = 150.0

_EPS: float = 1e-12
_CENT = Decimal("0.01")

FeeFn = Callable[[float, float], float]


# ---------------------------------------------------------------------------
# Validation & JSON-Safe Helpers
# ---------------------------------------------------------------------------
def _to_finite_float(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name} must be a finite real number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {val!r}")
    return out


def _validate_probability_price(price: float, name: str = "price", *, strict_open: bool = False) -> float:
    p = _to_finite_float(price, name)
    if strict_open:
        if not (0.0 < p < 1.0):
            raise ValueError(f"{name} must lie strictly in (0, 1), got {price!r}")
    else:
        if not (0.0 <= p <= 1.0):
            raise ValueError(f"{name} must lie in [0, 1], got {price!r}")
    return p


def _validate_non_negative(val: float, name: str) -> float:
    x = _to_finite_float(val, name)
    if x < 0.0:
        raise ValueError(f"{name} must be >= 0, got {val!r}")
    return x


def _validate_positive(val: float, name: str) -> float:
    x = _to_finite_float(val, name)
    if x <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return x


def _clean_float(val: float) -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"Non-finite float encountered in JSON-safe output: {val!r}")
    return 0.0 if f == 0.0 else f


# ---------------------------------------------------------------------------
# 1. Exact Venue Fee Models
# ---------------------------------------------------------------------------
def kalshi_fee_usd(
    price: float,
    contracts: float = 1.0,
    fee_mult: float = KALSHI_DEFAULT_TAKER_MULT,
    *,
    round_to_cent: bool = True,
) -> float:
    """Exact Kalshi quadratic fee in USD: ``ceil_cent(fee_mult * contracts * P * (1 - P))``.

    Uses exact base-10 ``Decimal`` cent ceiling (per ``GROUND_TRUTH.md`` §0.2) to avoid
    IEEE-754 rounding artifacts such as ``0.07 * 100 = 7.000000000000001`` adding phantom cents.
    Symmetric around ``P = 0.50``, where the quadratic term ``P * (1 - P)`` attains its peak.
    """
    p = _validate_probability_price(price, "price", strict_open=False)
    q = _validate_non_negative(contracts, "contracts")
    m = _validate_non_negative(fee_mult, "fee_mult")

    if q == 0.0 or m == 0.0 or p == 0.0 or p == 1.0:
        return 0.0

    p_dec = Decimal(str(p))
    q_dec = Decimal(str(q))
    m_dec = Decimal(str(m))
    raw_dec = m_dec * q_dec * p_dec * (Decimal("1") - p_dec)
    if raw_dec <= Decimal("0"):
        return 0.0
    if not round_to_cent:
        return _clean_float(float(raw_dec))
    rounded = raw_dec.quantize(_CENT, rounding=ROUND_CEILING)
    return _clean_float(float(rounded))


def polymarket_fee_usd(
    price: float,
    contracts: float = 1.0,
    fee_rate: float = POLYMARKET_DEFAULT_FEE_RATE,
    *,
    fee_mode: str = "ctf_min",
) -> float:
    """Exact Polymarket CLOB fee tier in USD.

    Modes:
      - ``"ctf_min"`` (default): Polymarket CTF Exchange symmetric fee
        ``fee_rate * min(P, 1 - P) * contracts`` (zero at default ``fee_rate = 0.0``).
      - ``"quadratic"``: ``fee_rate * P * (1 - P) * contracts``.
      - ``"notional"``: ``fee_rate * P * contracts``.
    """
    p = _validate_probability_price(price, "price", strict_open=False)
    q = _validate_non_negative(contracts, "contracts")
    r = _validate_non_negative(fee_rate, "fee_rate")

    if fee_mode not in ("ctf_min", "quadratic", "notional"):
        raise ValueError(f"Unsupported fee_mode {fee_mode!r}; expected 'ctf_min', 'quadratic', or 'notional'")

    if q == 0.0 or r == 0.0:
        return 0.0

    if fee_mode == "ctf_min":
        p_eff = min(p, 1.0 - p)
        return _clean_float(r * p_eff * q)
    if fee_mode == "quadratic":
        return _clean_float(r * p * (1.0 - p) * q)
    return _clean_float(r * p * q)


def _zero_fee_usd(price: float, contracts: float = 1.0) -> float:
    _validate_probability_price(price, "price", strict_open=False)
    _validate_non_negative(contracts, "contracts")
    return 0.0


def _resolve_fee_fn(fee_spec: Optional[Union[FeeFn, str]]) -> FeeFn:
    if fee_spec is None:
        return _zero_fee_usd
    if callable(fee_spec):
        return fee_spec
    if isinstance(fee_spec, str):
        key = fee_spec.strip().lower()
        if key in ("kalshi", "kalshi_taker"):
            return kalshi_fee_usd
        if key == "kalshi_maker":
            return lambda p, q: kalshi_fee_usd(p, q, fee_mult=KALSHI_DEFAULT_MAKER_MULT)
        if key in ("polymarket", "polymarket_zero", "zero", "none"):
            return polymarket_fee_usd
    raise ValueError(f"Unsupported fee_fn specification: {fee_spec!r}")


# ---------------------------------------------------------------------------
# 2. L2 Orderbook Parsing, Complement & Exact Depth-Walk Mechanics
# ---------------------------------------------------------------------------
def _parse_level(item: Any) -> Tuple[float, float]:
    if isinstance(item, Mapping):
        px_raw = item.get("px", item.get("price"))
        sz_raw = item.get("sz", item.get("size", item.get("qty")))
        if px_raw is None or sz_raw is None:
            raise ValueError(f"L2 level mapping missing price/size keys: {item!r}")
        px = _to_finite_float(px_raw, "level.price")
        sz = _to_finite_float(sz_raw, "level.size")
    else:
        if not isinstance(item, Sequence) or isinstance(item, (str, bytes)) or len(item) < 2:
            raise ValueError(f"L2 level must be a (price, size) pair, got {item!r}")
        px = _to_finite_float(item[0], "level.price")
        sz = _to_finite_float(item[1], "level.size")
    if not (0.0 < px < 1.0):
        raise ValueError(f"Prediction market L2 price must lie strictly in (0, 1), got {px!r}")
    if sz < 0.0:
        raise ValueError(f"L2 level size must be >= 0, got {sz!r}")
    return px, sz


def _normalize_book(
    raw_book: Mapping[str, Any],
    *,
    default_name: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(raw_book, Mapping):
        return None, "invalid_book"

    name = str(raw_book.get("outcome", raw_book.get("name", raw_book.get("id", default_name))))
    raw_bids = raw_book.get("bids", ())
    raw_asks = raw_book.get("asks", ())
    if raw_bids is None:
        raw_bids = ()
    if raw_asks is None:
        raw_asks = ()

    try:
        bids_parsed = [_parse_level(lv) for lv in raw_bids]
        asks_parsed = [_parse_level(lv) for lv in raw_asks]
    except (TypeError, ValueError):
        return None, "invalid_book"

    # Drop zero-size levels and sort strictly by best price first
    bids = tuple(sorted(((p, s) for p, s in bids_parsed if s > 0.0), key=lambda x: -x[0]))
    asks = tuple(sorted(((p, s) for p, s in asks_parsed if s > 0.0), key=lambda x: x[0]))

    # Reject strictly crossed books (best_bid > best_ask); locked best_bid == best_ask allowed
    if bids and asks and bids[0][0] > asks[0][0] + _EPS:
        return None, "crossed_book"

    ts_raw = raw_book.get("timestamp_ms", raw_book.get("exch_ms"))
    ts_val: Optional[float] = None
    if ts_raw is not None:
        try:
            ts_val = _to_finite_float(ts_raw, "timestamp_ms")
        except ValueError:
            return None, "invalid_timestamp"

    age_raw = raw_book.get("age_ms")
    age_val: Optional[float] = None
    if age_raw is not None:
        try:
            age_val = _to_finite_float(age_raw, "age_ms")
        except ValueError:
            return None, "invalid_timestamp"

    stale_flag = bool(raw_book.get("stale", False))

    return {
        "name": name,
        "bids": bids,
        "asks": asks,
        "timestamp_ms": ts_val,
        "age_ms": age_val,
        "stale": stale_flag,
    }, None


def complement_l2_book(book: Mapping[str, Any]) -> Dict[str, Any]:
    """Convert a binary YES L2 book into its exact complement NO L2 book.

    On unified binary CLOBs (Polymarket/Kalshi):
      - Buying NO at ask ``1 - p`` is economically identical to selling YES at bid ``p``.
      - Selling NO at bid ``1 - p`` is economically identical to buying YES at ask ``p``.
    """
    norm, err = _normalize_book(book, default_name="YES")
    if err is not None or norm is None:
        raise ValueError(f"Cannot complement invalid L2 book: {err}")

    no_asks = [
        (_clean_float(round(1.0 - p, 12)), _clean_float(s))
        for p, s in norm["bids"]
        if 0.0 < round(1.0 - p, 12) < 1.0
    ]
    no_bids = [
        (_clean_float(round(1.0 - p, 12)), _clean_float(s))
        for p, s in norm["asks"]
        if 0.0 < round(1.0 - p, 12) < 1.0
    ]
    no_asks.sort(key=lambda x: x[0])
    no_bids.sort(key=lambda x: -x[0])

    out: Dict[str, Any] = {
        "outcome": f"NO_OF_{norm['name']}",
        "bids": no_bids,
        "asks": no_asks,
    }
    if norm["timestamp_ms"] is not None:
        out["timestamp_ms"] = _clean_float(norm["timestamp_ms"])
    if norm["age_ms"] is not None:
        out["age_ms"] = _clean_float(norm["age_ms"])
    return out


def _check_book_freshness_and_skew(
    books: Sequence[Dict[str, Any]],
    *,
    max_skew_ms: float,
    as_of_ms: Optional[float],
    max_age_ms: Optional[float],
) -> Tuple[Optional[str], float, Optional[float]]:
    eff_max_age = float(max_skew_ms if max_age_ms is None else max_age_ms)
    if eff_max_age < 0.0 or not math.isfinite(eff_max_age):
        raise ValueError(f"max_age_ms must be finite and >= 0, got {eff_max_age!r}")

    for b in books:
        if b["stale"]:
            return "stale_book", 0.0, None
        if b["age_ms"] is not None:
            if b["age_ms"] < 0.0:
                return "future_timestamp", 0.0, _clean_float(b["age_ms"])
            if b["age_ms"] > eff_max_age + _EPS:
                return "stale_book", 0.0, _clean_float(b["age_ms"])

    ts_list = [b["timestamp_ms"] for b in books]
    n_present = sum(1 for t in ts_list if t is not None)

    if as_of_ms is not None:
        as_of = _to_finite_float(as_of_ms, "as_of_ms")
        if n_present < len(books):
            return "missing_timestamp", 0.0, None
        ages = [as_of - float(t) for t in ts_list if t is not None]
        if any(a < -_EPS for a in ages):
            return "future_timestamp", _clean_float(max(ts_list) - min(ts_list)), _clean_float(min(ages))
        skew = float(max(ts_list) - min(ts_list))
        max_age_obs = float(max(ages))
        if max_age_obs > eff_max_age + _EPS:
            return "stale_book", _clean_float(skew), _clean_float(max_age_obs)
        if skew > max_skew_ms + _EPS:
            return "timestamp_skew_exceeded", _clean_float(skew), _clean_float(max_age_obs)
        return None, _clean_float(skew), _clean_float(max_age_obs)

    if n_present == 0:
        max_age_field = max((b["age_ms"] for b in books if b["age_ms"] is not None), default=None)
        return None, 0.0, (_clean_float(max_age_field) if max_age_field is not None else None)
    if n_present < len(books):
        return "missing_timestamp", 0.0, None

    ts_floats = [float(t) for t in ts_list if t is not None]
    skew = float(max(ts_floats) - min(ts_floats))
    max_age_field = max((b["age_ms"] for b in books if b["age_ms"] is not None), default=None)
    if skew > max_skew_ms + _EPS:
        return "timestamp_skew_exceeded", _clean_float(skew), (
            _clean_float(max_age_field) if max_age_field is not None else None
        )
    return None, _clean_float(skew), (_clean_float(max_age_field) if max_age_field is not None else None)


def _walk_levels_exact(
    levels: Sequence[Tuple[float, float]],
    qty: float,
    fee_fn: FeeFn,
) -> Dict[str, Any]:
    """Walk sorted discrete L2 levels for exact quantity ``qty`` and evaluate per-level fees."""
    rem = float(qty)
    notional = 0.0
    total_fee = 0.0
    worst_px = 0.0
    levels_used = 0

    for px, sz in levels:
        if rem <= _EPS:
            break
        take = sz if sz < rem else rem
        if take <= 0.0:
            continue
        notional += px * take
        fee_slice = _validate_non_negative(fee_fn(px, take), "fee_fn output")
        total_fee += fee_slice
        worst_px = px
        levels_used += 1
        rem -= take

    filled = float(qty) - max(0.0, rem)
    vwap = notional / filled if filled > _EPS else 0.0
    return {
        "filled": _clean_float(filled),
        "unfilled": _clean_float(max(0.0, rem)),
        "notional_usd": _clean_float(notional),
        "fee_usd": _clean_float(total_fee),
        "vwap": _clean_float(vwap),
        "worst_price": _clean_float(worst_px),
        "levels_consumed": int(levels_used),
    }


def _merged_depth_breakpoints(level_lists: Sequence[Sequence[Tuple[float, float]]]) -> Tuple[float, List[float]]:
    """Compute common depth ceiling and sorted union of cumulative depth breakpoints across books."""
    if not level_lists:
        return 0.0, []
    totals = [sum(sz for _, sz in lvls) for lvls in level_lists]
    q_depth = float(min(totals))
    if q_depth <= _EPS:
        return 0.0, []

    raw_pts: List[float] = [q_depth]
    for lvls in level_lists:
        cum = 0.0
        for _, sz in lvls:
            cum += sz
            if cum > _EPS:
                if cum < q_depth - _EPS:
                    raw_pts.append(cum)
                else:
                    break

    raw_pts.sort()
    dedup: List[float] = []
    for pt in raw_pts:
        if not dedup or (pt - dedup[-1]) > 1e-9:
            dedup.append(pt)
    return q_depth, dedup


def _solve_capital_cap_qty(
    lo: float,
    hi: float,
    max_size_usd: float,
    capital_fn: Callable[[float], float],
    *,
    integer_contracts: bool,
) -> float:
    """Monotonic bisection for the largest ``Q in [lo, hi]`` satisfying ``capital_fn(Q) <= max_size_usd``."""
    if integer_contracts:
        ilo = max(0, int(math.floor(lo)))
        ihi = max(0, int(math.floor(hi)))
        if ihi <= 0:
            return 0.0
        if capital_fn(float(ilo)) > max_size_usd + _EPS:
            return 0.0
        best = ilo
        while ilo <= ihi:
            mid = (ilo + ihi) // 2
            if mid == 0 or capital_fn(float(mid)) <= max_size_usd + _EPS:
                best = mid
                ilo = mid + 1
            else:
                ihi = mid - 1
        return float(best)

    if hi <= _EPS:
        return 0.0
    if capital_fn(lo) > max_size_usd + _EPS:
        return 0.0
    a, b = float(lo), float(hi)
    for _ in range(64):
        mid = 0.5 * (a + b)
        if capital_fn(mid) <= max_size_usd + _EPS:
            a = mid
        else:
            b = mid
        if (b - a) <= max(1e-12, 1e-13 * max(1.0, b)):
            break
    return float(a)


def _build_candidate_quantities(
    breakpoints: Sequence[float],
    max_size_usd: float,
    capital_fn: Callable[[float], float],
    *,
    integer_contracts: bool,
) -> List[float]:
    """Generate exact feasible candidate bundle sizes (all breakpoints under cap + exact cap root)."""
    cands: List[float] = []
    prev_q = 0.0
    for bp in breakpoints:
        q_eval = float(math.floor(bp)) if integer_contracts else float(bp)
        if q_eval <= _EPS:
            continue
        cap_bp = capital_fn(q_eval)
        if cap_bp <= max_size_usd + _EPS:
            cands.append(q_eval)
            prev_q = q_eval
        else:
            q_cap = _solve_capital_cap_qty(
                prev_q, q_eval, max_size_usd, capital_fn, integer_contracts=integer_contracts
            )
            if q_cap > _EPS:
                cands.append(q_cap)
            break

    cands.sort()
    dedup: List[float] = []
    for q in cands:
        if q > _EPS and (not dedup or (q - dedup[-1]) > 1e-9):
            dedup.append(q)
    return dedup


# ---------------------------------------------------------------------------
# 3. Pillar 1: Multi-Outcome Dutch-Book & NegRisk Complement Arb
# ---------------------------------------------------------------------------
def _empty_dutch_book_result(
    *,
    n_outcomes: int,
    resolution_days: float,
    skew_ms: float,
    max_age_ms_observed: Optional[float],
    fixed_cost_usd: float,
    top_ask_sum: Optional[float],
    top_bid_sum: Optional[float],
    reject_reason: str,
) -> Dict[str, Any]:
    return {
        "executable": False,
        "direction": "NONE",
        "n_outcomes": int(n_outcomes),
        "resolution_days": _clean_float(resolution_days),
        "skew_ms": _clean_float(skew_ms),
        "max_age_ms_observed": max_age_ms_observed,
        "executable_contracts": 0.0,
        "executable_size_usd": 0.0,
        "gross_payout_usd": 0.0,
        "total_fees_usd": 0.0,
        "fixed_cost_usd": _clean_float(fixed_cost_usd),
        "net_profit_usd": 0.0,
        "bundle_sum_price": 0.0,
        "bundle_sum_effective": 0.0,
        "edge_per_bundle": 0.0,
        "edge_bp": 0.0,
        "simple_roe": 0.0,
        "ann_roe": 0.0,
        "top_of_book_ask_sum": top_ask_sum,
        "top_of_book_bid_sum": top_bid_sum,
        "legs": [],
        "reject_reason": reject_reason,
    }


def detect_dutch_book_arb(
    outcome_books: Union[Mapping[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    resolution_days: float,
    fee_fn: Optional[Union[FeeFn, str]] = None,
    max_size_usd: float = DEFAULT_MAX_SIZE_USD,
    min_ann_roe: float = DEFAULT_MIN_ANN_ROE,
    max_skew_ms: float = DEFAULT_MAX_SKEW_MS,
    *,
    min_edge: float = 0.0,
    as_of_ms: Optional[float] = None,
    max_age_ms: Optional[float] = None,
    fixed_cost_usd: float = 0.0,
    integer_contracts: bool = False,
) -> Dict[str, Any]:
    """Detect executable multi-outcome Dutch-Book & NegRisk complement arbitrage on finite L2 books.

    Checks BOTH:
      1. ``BUY_ALL_BUNDLE``: walk all N ask books; profitable if ``sum(ask_vwap_i + fee_i) < 1 - min_edge``.
      2. ``MINT_SELL_ALL``: mint complete sets at $1 and walk all N bid books; profitable if
         ``sum(bid_vwap_i - fee_i) > 1 + min_edge``.

    Strictly rejects stale, future-dated, timestamp-skewed, crossed, or thin books; never uses
    mid prices; caps capital deployed by ``max_size_usd`` and gates on annualized ROE over
    ``resolution_days``.
    """
    res_days = _validate_positive(resolution_days, "resolution_days")
    cap_usd = _validate_positive(max_size_usd, "max_size_usd")
    min_roe = _validate_non_negative(min_ann_roe, "min_ann_roe")
    skew_lim = _validate_non_negative(max_skew_ms, "max_skew_ms")
    edge_min = _validate_non_negative(min_edge, "min_edge")
    fixed_usd = _validate_non_negative(fixed_cost_usd, "fixed_cost_usd")
    eff_fee_fn = _resolve_fee_fn(fee_fn)

    # Normalize mapping or sequence of outcome books
    raw_items: List[Tuple[str, Any]] = []
    if isinstance(outcome_books, Mapping):
        for k, v in outcome_books.items():
            raw_items.append((str(k), v))
    elif isinstance(outcome_books, Sequence) and not isinstance(outcome_books, (str, bytes)):
        for idx, v in enumerate(outcome_books):
            raw_items.append((f"outcome_{idx}", v))
    else:
        return _empty_dutch_book_result(
            n_outcomes=0,
            resolution_days=res_days,
            skew_ms=0.0,
            max_age_ms_observed=None,
            fixed_cost_usd=fixed_usd,
            top_ask_sum=None,
            top_bid_sum=None,
            reject_reason="invalid_book",
        )

    if len(raw_items) < 2:
        return _empty_dutch_book_result(
            n_outcomes=len(raw_items),
            resolution_days=res_days,
            skew_ms=0.0,
            max_age_ms_observed=None,
            fixed_cost_usd=fixed_usd,
            top_ask_sum=None,
            top_bid_sum=None,
            reject_reason="insufficient_outcomes",
        )

    books: List[Dict[str, Any]] = []
    seen_names: set[str] = set()
    for default_name, raw_b in raw_items:
        norm, err = _normalize_book(raw_b, default_name=default_name)
        if err is not None or norm is None:
            return _empty_dutch_book_result(
                n_outcomes=len(raw_items),
                resolution_days=res_days,
                skew_ms=0.0,
                max_age_ms_observed=None,
                fixed_cost_usd=fixed_usd,
                top_ask_sum=None,
                top_bid_sum=None,
                reject_reason=err or "invalid_book",
            )
        if isinstance(outcome_books, Mapping):
            norm["name"] = default_name
        if norm["name"] in seen_names:
            return _empty_dutch_book_result(
                n_outcomes=len(raw_items),
                resolution_days=res_days,
                skew_ms=0.0,
                max_age_ms_observed=None,
                fixed_cost_usd=fixed_usd,
                top_ask_sum=None,
                top_bid_sum=None,
                reject_reason="duplicate_outcome",
            )
        seen_names.add(norm["name"])
        books.append(norm)

    top_ask_sum = (
        _clean_float(sum(b["asks"][0][0] for b in books))
        if all(len(b["asks"]) > 0 for b in books)
        else None
    )
    top_bid_sum = (
        _clean_float(sum(b["bids"][0][0] for b in books))
        if all(len(b["bids"]) > 0 for b in books)
        else None
    )

    clock_err, skew_ms, max_age_obs = _check_book_freshness_and_skew(
        books, max_skew_ms=skew_lim, as_of_ms=as_of_ms, max_age_ms=max_age_ms
    )
    if clock_err is not None:
        return _empty_dutch_book_result(
            n_outcomes=len(books),
            resolution_days=res_days,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            fixed_cost_usd=fixed_usd,
            top_ask_sum=top_ask_sum,
            top_bid_sum=top_bid_sum,
            reject_reason=clock_err,
        )

    if top_ask_sum is None and top_bid_sum is None:
        return _empty_dutch_book_result(
            n_outcomes=len(books),
            resolution_days=res_days,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            fixed_cost_usd=fixed_usd,
            top_ask_sum=None,
            top_bid_sum=None,
            reject_reason="thin_book",
        )

    best_exec: Optional[Dict[str, Any]] = None
    hurdle_simple = min_roe * (res_days / DAYS_PER_YEAR)
    saw_positive_edge_below_roe = False
    saw_positive_edge_below_min_edge = False
    saw_any_depth = False

    def _is_better_candidate(cand: Dict[str, Any], incumbent: Optional[Dict[str, Any]]) -> bool:
        if incumbent is None:
            return True
        # Economic Value Added above hurdle rate: Pi(Q) - hurdle_simple * K(Q).
        # Identical to maximizing net_profit_usd when min_ann_roe == 0, and prevents
        # deploying incremental capital into deep tranches whose marginal ROE < min_ann_roe.
        eva_cand = cand["net_profit"] - hurdle_simple * cand["capital"]
        eva_inc = incumbent["net_profit"] - hurdle_simple * incumbent["capital"]
        if eva_cand > eva_inc + _EPS:
            return True
        if abs(eva_cand - eva_inc) <= _EPS:
            if cand["net_profit"] > incumbent["net_profit"] + _EPS:
                return True
            if abs(cand["net_profit"] - incumbent["net_profit"]) <= _EPS:
                return cand["capital"] < incumbent["capital"] - _EPS
        return False

    # --- Direction 1: BUY_ALL_BUNDLE (walk asks of every outcome) ---
    ask_lists = [b["asks"] for b in books]
    q_depth_buy, bp_buy = _merged_depth_breakpoints(ask_lists)
    if q_depth_buy > _EPS:
        saw_any_depth = True

        def _buy_eval(q: float) -> Dict[str, Any]:
            walks = [_walk_levels_exact(b["asks"], q, eff_fee_fn) for b in books]
            total_notional = sum(w["notional_usd"] for w in walks)
            total_fees = sum(w["fee_usd"] for w in walks)
            capital = total_notional + total_fees + fixed_usd
            net_profit = q - capital
            sum_vwap = total_notional / q
            sum_eff = capital / q
            edge_per = 1.0 - sum_eff
            simple_roe = net_profit / capital if capital > _EPS else 0.0
            ann_roe = simple_roe * (DAYS_PER_YEAR / res_days)
            legs = [
                {
                    "outcome": b["name"],
                    "side": "BUY",
                    "contracts": _clean_float(q),
                    "vwap": w["vwap"],
                    "notional_usd": w["notional_usd"],
                    "fee_usd": w["fee_usd"],
                    "fee_per_contract": _clean_float(w["fee_usd"] / q),
                    "worst_price": w["worst_price"],
                    "levels_consumed": w["levels_consumed"],
                }
                for b, w in zip(books, walks)
            ]
            return {
                "direction": "BUY_ALL_BUNDLE",
                "q": _clean_float(q),
                "capital": _clean_float(capital),
                "gross_payout": _clean_float(q),
                "total_fees": _clean_float(total_fees),
                "net_profit": _clean_float(net_profit),
                "sum_vwap": _clean_float(sum_vwap),
                "sum_eff": _clean_float(sum_eff),
                "edge_per": _clean_float(edge_per),
                "simple_roe": _clean_float(simple_roe),
                "ann_roe": _clean_float(ann_roe),
                "legs": legs,
            }

        def _buy_capital(q: float) -> float:
            total = fixed_usd
            for b in books:
                w = _walk_levels_exact(b["asks"], q, eff_fee_fn)
                total += w["notional_usd"] + w["fee_usd"]
            return total

        buy_cands = _build_candidate_quantities(
            bp_buy, cap_usd, _buy_capital, integer_contracts=integer_contracts
        )
        for q_cand in buy_cands:
            ev = _buy_eval(q_cand)
            if ev["capital"] > cap_usd + _EPS or ev["net_profit"] <= _EPS:
                continue
            if edge_min > 0.0 and ev["edge_per"] < edge_min - _EPS:
                saw_positive_edge_below_min_edge = True
                continue
            if ev["ann_roe"] < min_roe - _EPS:
                saw_positive_edge_below_roe = True
                continue
            if _is_better_candidate(ev, best_exec):
                best_exec = ev

    # --- Direction 2: MINT_SELL_ALL (mint at $1.00, walk bids of every outcome) ---
    bid_lists = [b["bids"] for b in books]
    q_depth_sell, bp_sell = _merged_depth_breakpoints(bid_lists)
    if q_depth_sell > _EPS:
        saw_any_depth = True

        def _sell_eval(q: float) -> Dict[str, Any]:
            walks = [_walk_levels_exact(b["bids"], q, eff_fee_fn) for b in books]
            total_proceeds = sum(w["notional_usd"] for w in walks)
            total_fees = sum(w["fee_usd"] for w in walks)
            capital = q + fixed_usd
            net_proceeds = total_proceeds - total_fees
            net_profit = net_proceeds - capital
            sum_vwap = total_proceeds / q
            sum_eff = (net_proceeds - fixed_usd) / q
            edge_per = sum_eff - 1.0
            simple_roe = net_profit / capital if capital > _EPS else 0.0
            ann_roe = simple_roe * (DAYS_PER_YEAR / res_days)
            legs = [
                {
                    "outcome": b["name"],
                    "side": "SELL",
                    "contracts": _clean_float(q),
                    "vwap": w["vwap"],
                    "notional_usd": w["notional_usd"],
                    "fee_usd": w["fee_usd"],
                    "fee_per_contract": _clean_float(w["fee_usd"] / q),
                    "worst_price": w["worst_price"],
                    "levels_consumed": w["levels_consumed"],
                }
                for b, w in zip(books, walks)
            ]
            return {
                "direction": "MINT_SELL_ALL",
                "q": _clean_float(q),
                "capital": _clean_float(capital),
                "gross_payout": _clean_float(total_proceeds),
                "total_fees": _clean_float(total_fees),
                "net_profit": _clean_float(net_profit),
                "sum_vwap": _clean_float(sum_vwap),
                "sum_eff": _clean_float(sum_eff),
                "edge_per": _clean_float(edge_per),
                "simple_roe": _clean_float(simple_roe),
                "ann_roe": _clean_float(ann_roe),
                "legs": legs,
            }

        def _sell_capital(q: float) -> float:
            return q + fixed_usd

        sell_cands = _build_candidate_quantities(
            bp_sell, cap_usd, _sell_capital, integer_contracts=integer_contracts
        )
        for q_cand in sell_cands:
            ev = _sell_eval(q_cand)
            if ev["capital"] > cap_usd + _EPS or ev["net_profit"] <= _EPS:
                continue
            if edge_min > 0.0 and ev["edge_per"] < edge_min - _EPS:
                saw_positive_edge_below_min_edge = True
                continue
            if ev["ann_roe"] < min_roe - _EPS:
                saw_positive_edge_below_roe = True
                continue
            if _is_better_candidate(ev, best_exec):
                best_exec = ev

    if best_exec is None:
        if not saw_any_depth:
            reason = "thin_book"
        elif saw_positive_edge_below_roe:
            reason = "below_min_ann_roe"
        elif saw_positive_edge_below_min_edge:
            reason = "below_min_edge"
        else:
            reason = "no_positive_edge"
        return _empty_dutch_book_result(
            n_outcomes=len(books),
            resolution_days=res_days,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            fixed_cost_usd=fixed_usd,
            top_ask_sum=top_ask_sum,
            top_bid_sum=top_bid_sum,
            reject_reason=reason,
        )

    return {
        "executable": True,
        "direction": best_exec["direction"],
        "n_outcomes": len(books),
        "resolution_days": _clean_float(res_days),
        "skew_ms": _clean_float(skew_ms),
        "max_age_ms_observed": max_age_obs,
        "executable_contracts": best_exec["q"],
        "executable_size_usd": best_exec["capital"],
        "gross_payout_usd": best_exec["gross_payout"],
        "total_fees_usd": best_exec["total_fees"],
        "fixed_cost_usd": _clean_float(fixed_usd),
        "net_profit_usd": best_exec["net_profit"],
        "bundle_sum_price": best_exec["sum_vwap"],
        "bundle_sum_effective": best_exec["sum_eff"],
        "edge_per_bundle": best_exec["edge_per"],
        "edge_bp": _clean_float(best_exec["edge_per"] * BP_DENOM),
        "simple_roe": best_exec["simple_roe"],
        "ann_roe": best_exec["ann_roe"],
        "top_of_book_ask_sum": top_ask_sum,
        "top_of_book_bid_sum": top_bid_sum,
        "legs": best_exec["legs"],
        "reject_reason": None,
    }


# ---------------------------------------------------------------------------
# 4. Pillar 2: Cross-Venue Identical-Event Spread Arb (Polymarket vs. Kalshi)
# ---------------------------------------------------------------------------
def _empty_cross_venue_result(
    *,
    resolution_days: float,
    resolution_risk_bp: float,
    skew_ms: float,
    max_age_ms_observed: Optional[float],
    top_sum: Optional[float],
    reject_reason: str,
) -> Dict[str, Any]:
    return {
        "executable": False,
        "direction": "NONE",
        "resolution_days": _clean_float(resolution_days),
        "resolution_risk_bp": _clean_float(resolution_risk_bp),
        "skew_ms": _clean_float(skew_ms),
        "max_age_ms_observed": max_age_ms_observed,
        "executable_contracts": 0.0,
        "executable_size_usd": 0.0,
        "yes_vwap_a": 0.0,
        "no_vwap_b": 0.0,
        "fee_a_usd": 0.0,
        "fee_b_usd": 0.0,
        "total_fees_usd": 0.0,
        "resolution_risk_usd": 0.0,
        "nominal_net_profit_usd": 0.0,
        "net_profit_usd": 0.0,
        "edge_per_bundle": 0.0,
        "edge_bp": 0.0,
        "simple_roe": 0.0,
        "ann_roe": 0.0,
        "top_of_book_sum": top_sum,
        "legs": [],
        "reject_reason": reject_reason,
    }


def detect_cross_venue_event_arb(
    yes_book_a: Mapping[str, Any],
    no_book_b: Mapping[str, Any],
    resolution_days: float,
    fee_a_fn: Optional[Union[FeeFn, str]] = None,
    fee_b_fn: Optional[Union[FeeFn, str]] = None,
    resolution_risk_bp: float = DEFAULT_RESOLUTION_RISK_BP,
    max_skew_ms: float = DEFAULT_MAX_SKEW_MS,
    *,
    max_size_usd: float = DEFAULT_MAX_SIZE_USD,
    min_ann_roe: float = 0.0,
    as_of_ms: Optional[float] = None,
    max_age_ms: Optional[float] = None,
    integer_contracts: bool = False,
) -> Dict[str, Any]:
    """Detect risk-adjusted cross-platform arbitrage: Buy YES on A + Buy NO on B < 1 - fees - res_risk.

    Strictly walks finite L2 ask books on both venues, enforces timestamp skew & freshness checks,
    models asymmetric venue fee functions (e.g., Polymarket vs. Kalshi quadratic cent-rounded fee),
    applies the explicit resolution-rule mismatch haircut (``resolution_risk_bp``), and bounds
    deployed capital by ``max_size_usd``.
    """
    res_days = _validate_positive(resolution_days, "resolution_days")
    res_bp = _validate_non_negative(resolution_risk_bp, "resolution_risk_bp")
    if res_bp >= BP_DENOM:
        raise ValueError(f"resolution_risk_bp must be < 10000, got {resolution_risk_bp!r}")
    skew_lim = _validate_non_negative(max_skew_ms, "max_skew_ms")
    cap_usd = _validate_positive(max_size_usd, "max_size_usd")
    min_roe = _validate_non_negative(min_ann_roe, "min_ann_roe")
    fn_a = _resolve_fee_fn(fee_a_fn)
    fn_b = _resolve_fee_fn(fee_b_fn)

    book_a, err_a = _normalize_book(yes_book_a, default_name="venue_a_yes")
    if err_a is not None or book_a is None:
        return _empty_cross_venue_result(
            resolution_days=res_days,
            resolution_risk_bp=res_bp,
            skew_ms=0.0,
            max_age_ms_observed=None,
            top_sum=None,
            reject_reason=err_a or "invalid_book",
        )

    book_b, err_b = _normalize_book(no_book_b, default_name="venue_b_no")
    if err_b is not None or book_b is None:
        return _empty_cross_venue_result(
            resolution_days=res_days,
            resolution_risk_bp=res_bp,
            skew_ms=0.0,
            max_age_ms_observed=None,
            top_sum=None,
            reject_reason=err_b or "invalid_book",
        )

    top_sum = (
        _clean_float(book_a["asks"][0][0] + book_b["asks"][0][0])
        if (book_a["asks"] and book_b["asks"])
        else None
    )

    clock_err, skew_ms, max_age_obs = _check_book_freshness_and_skew(
        (book_a, book_b), max_skew_ms=skew_lim, as_of_ms=as_of_ms, max_age_ms=max_age_ms
    )
    if clock_err is not None:
        return _empty_cross_venue_result(
            resolution_days=res_days,
            resolution_risk_bp=res_bp,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            top_sum=top_sum,
            reject_reason=clock_err,
        )

    q_depth, breakpoints = _merged_depth_breakpoints((book_a["asks"], book_b["asks"]))
    if q_depth <= _EPS:
        return _empty_cross_venue_result(
            resolution_days=res_days,
            resolution_risk_bp=res_bp,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            top_sum=top_sum,
            reject_reason="thin_book",
        )

    res_frac = res_bp / BP_DENOM

    def _capital_fn(q: float) -> float:
        wa = _walk_levels_exact(book_a["asks"], q, fn_a)
        wb = _walk_levels_exact(book_b["asks"], q, fn_b)
        return wa["notional_usd"] + wa["fee_usd"] + wb["notional_usd"] + wb["fee_usd"]

    cands = _build_candidate_quantities(
        breakpoints, cap_usd, _capital_fn, integer_contracts=integer_contracts
    )

    best: Optional[Dict[str, Any]] = None
    saw_positive_adj_below_roe = False

    for q in cands:
        wa = _walk_levels_exact(book_a["asks"], q, fn_a)
        wb = _walk_levels_exact(book_b["asks"], q, fn_b)
        capital = wa["notional_usd"] + wa["fee_usd"] + wb["notional_usd"] + wb["fee_usd"]
        if capital > cap_usd + _EPS:
            continue
        res_usd = q * res_frac
        nominal_net = q - capital
        adj_net = q * (1.0 - res_frac) - capital
        if adj_net <= _EPS:
            continue
        simple_roe = adj_net / capital if capital > _EPS else 0.0
        ann_roe = simple_roe * (DAYS_PER_YEAR / res_days)
        if ann_roe < min_roe - _EPS:
            saw_positive_adj_below_roe = True
            continue
        edge_per = adj_net / q
        cand_obj = {
            "q": _clean_float(q),
            "capital": _clean_float(capital),
            "wa": wa,
            "wb": wb,
            "res_usd": _clean_float(res_usd),
            "nominal_net": _clean_float(nominal_net),
            "adj_net": _clean_float(adj_net),
            "edge_per": _clean_float(edge_per),
            "simple_roe": _clean_float(simple_roe),
            "ann_roe": _clean_float(ann_roe),
        }
        if best is None or (
            cand_obj["adj_net"] > best["adj_net"] + _EPS
            or (
                abs(cand_obj["adj_net"] - best["adj_net"]) <= _EPS
                and cand_obj["capital"] < best["capital"] - _EPS
            )
        ):
            best = cand_obj

    if best is None:
        if saw_positive_adj_below_roe:
            reason = "below_min_ann_roe"
        elif top_sum is not None and top_sum < 1.0 - _EPS:
            reason = "exceeded_by_fees_and_resolution_risk"
        else:
            reason = "no_positive_spread"
        return _empty_cross_venue_result(
            resolution_days=res_days,
            resolution_risk_bp=res_bp,
            skew_ms=skew_ms,
            max_age_ms_observed=max_age_obs,
            top_sum=top_sum,
            reject_reason=reason,
        )

    wa = best["wa"]
    wb = best["wb"]
    q_opt = best["q"]
    legs = [
        {
            "venue": str(yes_book_a.get("venue", "venue_a")),
            "outcome": book_a["name"],
            "side": "BUY_YES",
            "contracts": q_opt,
            "vwap": wa["vwap"],
            "notional_usd": wa["notional_usd"],
            "fee_usd": wa["fee_usd"],
            "fee_per_contract": _clean_float(wa["fee_usd"] / q_opt),
            "worst_price": wa["worst_price"],
            "levels_consumed": wa["levels_consumed"],
        },
        {
            "venue": str(no_book_b.get("venue", "venue_b")),
            "outcome": book_b["name"],
            "side": "BUY_NO",
            "contracts": q_opt,
            "vwap": wb["vwap"],
            "notional_usd": wb["notional_usd"],
            "fee_usd": wb["fee_usd"],
            "fee_per_contract": _clean_float(wb["fee_usd"] / q_opt),
            "worst_price": wb["worst_price"],
            "levels_consumed": wb["levels_consumed"],
        },
    ]

    return {
        "executable": True,
        "direction": "BUY_YES_A_BUY_NO_B",
        "resolution_days": _clean_float(res_days),
        "resolution_risk_bp": _clean_float(res_bp),
        "skew_ms": _clean_float(skew_ms),
        "max_age_ms_observed": max_age_obs,
        "executable_contracts": q_opt,
        "executable_size_usd": best["capital"],
        "yes_vwap_a": wa["vwap"],
        "no_vwap_b": wb["vwap"],
        "fee_a_usd": wa["fee_usd"],
        "fee_b_usd": wb["fee_usd"],
        "total_fees_usd": _clean_float(wa["fee_usd"] + wb["fee_usd"]),
        "resolution_risk_usd": best["res_usd"],
        "nominal_net_profit_usd": best["nominal_net"],
        "net_profit_usd": best["adj_net"],
        "edge_per_bundle": best["edge_per"],
        "edge_bp": _clean_float(best["edge_per"] * BP_DENOM),
        "simple_roe": best["simple_roe"],
        "ann_roe": best["ann_roe"],
        "top_of_book_sum": top_sum,
        "legs": legs,
        "reject_reason": None,
    }


# ---------------------------------------------------------------------------
# 5. Pillar 3: Crypto-Barrier Binary vs. Deribit Options Parity
# ---------------------------------------------------------------------------
def _bs_vanilla_price_delta(
    spot: float,
    strike: float,
    tte_years: float,
    iv: float,
    option_type: str,
    rate: float = 0.0,
) -> Tuple[float, float]:
    """Exact Black-Scholes European vanilla call/put price and delta."""
    disc = math.exp(-rate * tte_years)
    if tte_years <= 0.0:
        if option_type == "call":
            return max(0.0, spot - strike), (1.0 if spot > strike else 0.0)
        return max(0.0, strike - spot), (-1.0 if spot < strike else 0.0)

    if iv <= 0.0:
        fwd = spot * math.exp(rate * tte_years)
        if option_type == "call":
            if fwd > strike:
                return max(0.0, spot - strike * disc), 1.0
            return 0.0, 0.0
        if fwd < strike:
            return max(0.0, strike * disc - spot), -1.0
        return 0.0, 0.0

    sqrt_t = math.sqrt(tte_years)
    sig_sqrt_t = iv * sqrt_t
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * tte_years) / sig_sqrt_t
    d2 = d1 - sig_sqrt_t
    if option_type == "call":
        n_d1 = float(ndtr(d1))
        n_d2 = float(ndtr(d2))
        price = max(0.0, spot * n_d1 - strike * disc * n_d2)
        return price, n_d1
    n_md1 = float(ndtr(-d1))
    n_md2 = float(ndtr(-d2))
    price = max(0.0, strike * disc * n_md2 - spot * n_md1)
    return price, n_md1 - 1.0


def _safe_exp_log_prob(log_val: float) -> float:
    if log_val <= -745.0:
        return 0.0
    if log_val >= 0.0:
        return 1.0
    return float(math.exp(log_val))


def price_crypto_binary_and_onetouch(
    spot: float,
    barrier: float,
    tte_years: float,
    iv: float,
    direction: str = "above",
    is_one_touch: bool = False,
    rate: float = 0.0,
    *,
    spread_width_frac: float = 0.01,
    pay_at_expiry: bool = False,
) -> Dict[str, Any]:
    """Exact closed-form Black-Scholes European digital & Reflection-Principle One-Touch pricer.

    Computes:
      1. European cash-or-nothing digital probability ``N(d2)`` (``"above"``) or ``N(-d2)``
         (``"below"``) and discounted fair price ``exp(-rT) * P_digital``.
      2. Exact Reflection-Principle One-Touch barrier hitting probability ``P_touch in [0, 1]``
         (evaluated in log-space via ``scipy.special.log_ndtr`` to prevent overflow) AND exact
         Reiner-Rubinstein (1991) hit-at-touch present value ``V_OT_hit``.
      3. Tight call-spread (``"above"``) or put-spread (``"below"``) static replication bounds
         ``[K - dK, K + dK]`` and explicit Deribit option hedge legs (including the exact
         semi-static reflection decomposition ``2 * Digital(B) +/- (1/B) * Vanilla(B)`` for
         one-touch contracts).
    """
    s = _validate_positive(spot, "spot")
    b = _validate_positive(barrier, "barrier")
    t = _validate_non_negative(tte_years, "tte_years")
    sigma = _validate_non_negative(iv, "iv")
    r = _to_finite_float(rate, "rate")
    w = _validate_positive(spread_width_frac, "spread_width_frac")
    if w >= 0.5:
        raise ValueError(f"spread_width_frac must be in (0, 0.5), got {spread_width_frac!r}")

    dir_norm = str(direction).strip().lower()
    if dir_norm not in ("above", "below"):
        raise ValueError(f"direction must be 'above' or 'below', got {direction!r}")

    disc = math.exp(-r * t)
    in_barrier_zone = (s >= b) if dir_norm == "above" else (s <= b)
    already_touched = bool(is_one_touch and in_barrier_zone)
    d1_val: Optional[float] = None
    d2_val: Optional[float] = None

    # --- 1. European Digital & 2. One-Touch Probability / Present Value ---
    if t == 0.0:
        eur_prob = 1.0 if in_barrier_zone else 0.0
        eur_price = eur_prob
        ot_prob = eur_prob
        ot_hit_price = eur_prob
        ot_exp_price = eur_prob
    elif sigma == 0.0:
        fwd = s * math.exp(r * t)
        if abs(fwd - b) <= 1e-12 * max(1.0, b):
            eur_prob = 0.5
        elif dir_norm == "above":
            eur_prob = 1.0 if fwd > b else 0.0
        else:
            eur_prob = 1.0 if fwd < b else 0.0
        eur_price = disc * eur_prob

        if in_barrier_zone:
            ot_prob = 1.0
            ot_hit_price = 1.0
            ot_exp_price = disc
        elif dir_norm == "above":
            if fwd >= b - 1e-12 * b:
                ot_prob = 1.0
                # Deterministic monotone hitting time tau = ln(B/S)/r => exp(-r*tau) = S/B
                ot_hit_price = min(1.0, s / b) if r > 0.0 else disc
                ot_exp_price = disc
            else:
                ot_prob = 0.0
                ot_hit_price = 0.0
                ot_exp_price = 0.0
        else:
            if fwd <= b + 1e-12 * b:
                ot_prob = 1.0
                ot_hit_price = min(1.0, s / b) if r < 0.0 else disc
                ot_exp_price = disc
            else:
                ot_prob = 0.0
                ot_hit_price = 0.0
                ot_exp_price = 0.0
    else:
        sqrt_t = math.sqrt(t)
        sig_sqrt_t = sigma * sqrt_t
        log_s_over_b = math.log(s / b)
        nu = r - 0.5 * sigma * sigma

        d1 = (log_s_over_b + (r + 0.5 * sigma * sigma) * t) / sig_sqrt_t
        d2 = (log_s_over_b + nu * t) / sig_sqrt_t
        d1_val = _clean_float(d1)
        d2_val = _clean_float(d2)

        eur_prob = float(ndtr(d2)) if dir_norm == "above" else float(ndtr(-d2))
        eur_prob = float(np.clip(eur_prob, 0.0, 1.0))
        eur_price = float(np.clip(disc * eur_prob, 0.0, max(1.0, disc)))

        if in_barrier_zone:
            ot_prob = 1.0
            ot_hit_price = 1.0
            ot_exp_price = disc
        else:
            sign = 1.0 if dir_norm == "above" else -1.0
            log_b_over_s = -log_s_over_b
            b_pos = sign * log_b_over_s  # strictly > 0 for OTM barrier
            nu_eff = sign * nu

            z1 = (-b_pos + nu_eff * t) / sig_sqrt_t
            z2 = (-b_pos - nu_eff * t) / sig_sqrt_t
            term1 = float(ndtr(z1))
            log_term2 = (2.0 * nu_eff * b_pos) / (sigma * sigma) + float(log_ndtr(z2))
            term2 = _safe_exp_log_prob(log_term2)
            ot_prob = float(np.clip(term1 + term2, 0.0, 1.0))
            ot_exp_price = float(np.clip(disc * ot_prob, 0.0, max(1.0, disc)))

            # Reiner-Rubinstein (1991) exact hit-at-touch present value
            mu = nu / (sigma * sigma)
            radicand = mu * mu + (2.0 * r) / (sigma * sigma)
            if radicand < 0.0:
                raise ValueError(
                    f"Negative Reiner-Rubinstein radicand ({radicand:.6g}) for rate={r}, iv={sigma}"
                )
            lam = math.sqrt(radicand)
            eta = -sign  # -1 for up-and-in (S < B), +1 for down-and-in (S > B)
            x_term = log_b_over_s / sig_sqrt_t
            a1 = (mu + lam) * log_b_over_s + float(log_ndtr(eta * (x_term + lam * sig_sqrt_t)))
            a2 = (mu - lam) * log_b_over_s + float(log_ndtr(eta * (x_term - lam * sig_sqrt_t)))
            ot_hit_price = float(np.clip(_safe_exp_log_prob(a1) + _safe_exp_log_prob(a2), 0.0, max(1.0, disc)))

    fair_prob = ot_prob if is_one_touch else eur_prob
    if is_one_touch:
        fair_price = ot_exp_price if pay_at_expiry else ot_hit_price
    else:
        fair_price = eur_price

    # --- 3. Call-Spread / Put-Spread Static Replication Bounds & Hedge Legs ---
    dk = b * w
    k_low = b - dk
    k_high = b + dk
    opt_type = "call" if dir_norm == "above" else "put"

    v_low_k, delta_low_k = _bs_vanilla_price_delta(s, k_low, t, sigma, opt_type, r)
    v_mid_k, delta_mid_k = _bs_vanilla_price_delta(s, b, t, sigma, opt_type, r)
    v_high_k, delta_high_k = _bs_vanilla_price_delta(s, k_high, t, sigma, opt_type, r)

    if opt_type == "call":
        # C(K) is decreasing & convex in K:
        #   (C(K) - C(K+dK))/dK <= Digital(K) <= (C(K-dK) - C(K))/dK
        dig_lower = max(0.0, (v_mid_k - v_high_k) / dk)
        dig_upper = max(0.0, (v_low_k - v_mid_k) / dk)
        dig_centered = max(0.0, (v_low_k - v_high_k) / (2.0 * dk))
        spread_long_k, spread_long_px, spread_long_delta = k_low, v_low_k, delta_low_k
        spread_short_k, spread_short_px, spread_short_delta = k_high, v_high_k, delta_high_k
    else:
        # P(K) is increasing & convex in K:
        #   (P(K) - P(K-dK))/dK <= Digital(K) <= (P(K+dK) - P(K))/dK
        dig_lower = max(0.0, (v_mid_k - v_low_k) / dk)
        dig_upper = max(0.0, (v_high_k - v_mid_k) / dk)
        dig_centered = max(0.0, (v_high_k - v_low_k) / (2.0 * dk))
        spread_long_k, spread_long_px, spread_long_delta = k_high, v_high_k, delta_high_k
        spread_short_k, spread_short_px, spread_short_delta = k_low, v_low_k, delta_low_k

    # Build Deribit replication hedge legs for 1.0 unit of $1 binary payout
    hedge_legs: List[Dict[str, Any]] = []
    if is_one_touch and already_touched:
        rep_lower = 1.0
        rep_centered = 1.0
        rep_upper = 1.0
    elif not is_one_touch:
        scale = 1.0 / (2.0 * dk)
        rep_lower = dig_lower
        rep_centered = dig_centered
        rep_upper = dig_upper
        hedge_legs = [
            {
                "instrument": f"DERIBIT_{opt_type.upper()}",
                "option_type": opt_type,
                "side": "BUY",
                "strike": _clean_float(spread_long_k),
                "qty_per_binary": _clean_float(scale),
                "unit_option_price": _clean_float(spread_long_px),
                "leg_cost_per_binary": _clean_float(scale * spread_long_px),
                "unit_delta": _clean_float(spread_long_delta),
            },
            {
                "instrument": f"DERIBIT_{opt_type.upper()}",
                "option_type": opt_type,
                "side": "SELL",
                "strike": _clean_float(spread_short_k),
                "qty_per_binary": _clean_float(scale),
                "unit_option_price": _clean_float(spread_short_px),
                "leg_cost_per_binary": _clean_float(-scale * spread_short_px),
                "unit_delta": _clean_float(spread_short_delta),
            },
        ]
    else:
        # Exact r=0 semi-static reflection hedge:
        #   Up-and-In:   2 * DigitalCall(B) + (1/B) * Call(B)
        #   Down-and-In: 2 * DigitalPut(B)  - (1/B) * Put(B)
        scale = 2.0 / (2.0 * dk)  # 1 / dk
        vanilla_sign = 1.0 if opt_type == "call" else -1.0
        vanilla_qty = 1.0 / b
        vanilla_contrib = vanilla_sign * vanilla_qty * v_mid_k
        rep_lower = float(np.clip(2.0 * dig_lower + vanilla_contrib, 0.0, 1.0))
        rep_centered = float(np.clip(2.0 * dig_centered + vanilla_contrib, 0.0, 1.0))
        rep_upper = float(np.clip(2.0 * dig_upper + vanilla_contrib, 0.0, 1.0))
        hedge_legs = [
            {
                "instrument": f"DERIBIT_{opt_type.upper()}",
                "option_type": opt_type,
                "side": "BUY",
                "strike": _clean_float(spread_long_k),
                "qty_per_binary": _clean_float(scale),
                "unit_option_price": _clean_float(spread_long_px),
                "leg_cost_per_binary": _clean_float(scale * spread_long_px),
                "unit_delta": _clean_float(spread_long_delta),
            },
            {
                "instrument": f"DERIBIT_{opt_type.upper()}",
                "option_type": opt_type,
                "side": "SELL",
                "strike": _clean_float(spread_short_k),
                "qty_per_binary": _clean_float(scale),
                "unit_option_price": _clean_float(spread_short_px),
                "leg_cost_per_binary": _clean_float(-scale * spread_short_px),
                "unit_delta": _clean_float(spread_short_delta),
            },
            {
                "instrument": f"DERIBIT_{opt_type.upper()}",
                "option_type": opt_type,
                "side": "BUY" if vanilla_sign > 0 else "SELL",
                "strike": _clean_float(b),
                "qty_per_binary": _clean_float(vanilla_qty),
                "unit_option_price": _clean_float(v_mid_k),
                "leg_cost_per_binary": _clean_float(vanilla_contrib),
                "unit_delta": _clean_float(delta_mid_k),
            },
        ]

    band_width_bp = max(0.0, (rep_upper - rep_lower) * BP_DENOM)

    return {
        "spot": _clean_float(s),
        "barrier": _clean_float(b),
        "tte_years": _clean_float(t),
        "iv": _clean_float(sigma),
        "rate": _clean_float(r),
        "direction": dir_norm,
        "is_one_touch": bool(is_one_touch),
        "already_touched": bool(already_touched),
        "d1": d1_val,
        "d2": d2_val,
        "european_digital_prob": _clean_float(eur_prob),
        "european_digital_price": _clean_float(eur_price),
        "one_touch_prob": _clean_float(ot_prob),
        "one_touch_hit_price": _clean_float(ot_hit_price),
        "one_touch_expiry_price": _clean_float(ot_exp_price),
        "fair_probability": _clean_float(fair_prob),
        "fair_price": _clean_float(fair_price),
        "replication": {
            "option_type": opt_type,
            "strike_low": _clean_float(k_low),
            "strike_mid": _clean_float(b),
            "strike_high": _clean_float(k_high),
            "dk": _clean_float(dk),
            "lower_bound": _clean_float(rep_lower),
            "centered_estimate": _clean_float(rep_centered),
            "upper_bound": _clean_float(rep_upper),
            "band_width_bp": _clean_float(band_width_bp),
            "hedge_legs": hedge_legs,
        },
    }


def _flip_hedge_legs(legs: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    flipped: List[Dict[str, Any]] = []
    for leg in legs:
        new_leg = dict(leg)
        new_leg["side"] = "SELL" if leg["side"] == "BUY" else "BUY"
        new_leg["leg_cost_per_binary"] = _clean_float(-float(leg["leg_cost_per_binary"]))
        flipped.append(new_leg)
    return flipped


def detect_prediction_vs_options_dislocation(
    pm_yes_bid: float,
    pm_yes_ask: float,
    spot: float,
    barrier: float,
    tte_years: float,
    iv: float,
    direction: str = "above",
    is_one_touch: bool = False,
    replication_cost_bp: float = DEFAULT_REPLICATION_COST_BP,
    *,
    rate: float = 0.0,
    spread_width_frac: float = 0.01,
    min_edge_bp: float = 0.0,
    pay_at_expiry: bool = False,
) -> Dict[str, Any]:
    """Compare executable prediction-market bid/ask against options-implied fair value.

    Never executes on mid prices:
      - Buying PM YES hits ``pm_yes_ask`` and shorts the synthetic Deribit replication legs:
        ``net_edge = fair_price - pm_yes_ask - replication_cost``.
      - Selling PM YES (buying PM NO) hits ``pm_yes_bid`` and buys the synthetic Deribit legs:
        ``net_edge = pm_yes_bid - fair_price - replication_cost``.
    """
    bid = _validate_probability_price(pm_yes_bid, "pm_yes_bid", strict_open=False)
    ask = _validate_probability_price(pm_yes_ask, "pm_yes_ask", strict_open=False)
    rep_bp = _validate_non_negative(replication_cost_bp, "replication_cost_bp")
    min_bp = _validate_non_negative(min_edge_bp, "min_edge_bp")

    pricing = price_crypto_binary_and_onetouch(
        spot=spot,
        barrier=barrier,
        tte_years=tte_years,
        iv=iv,
        direction=direction,
        is_one_touch=is_one_touch,
        rate=rate,
        spread_width_frac=spread_width_frac,
        pay_at_expiry=pay_at_expiry,
    )
    fair_price = pricing["fair_price"]
    fair_prob = pricing["fair_probability"]
    rep = pricing["replication"]
    rep_cost = rep_bp / BP_DENOM
    min_edge = min_bp / BP_DENOM
    pm_mid = _clean_float(0.5 * (bid + ask))

    if bid > ask + _EPS:
        return {
            "executable": False,
            "action": "NONE",
            "fair_price": fair_price,
            "fair_probability": fair_prob,
            "pm_yes_bid": _clean_float(bid),
            "pm_yes_ask": _clean_float(ask),
            "pm_mid": pm_mid,
            "gross_edge": 0.0,
            "gross_edge_bp": 0.0,
            "replication_cost": _clean_float(rep_cost),
            "replication_cost_bp": _clean_float(rep_bp),
            "net_edge": 0.0,
            "net_edge_bp": 0.0,
            "replication": rep,
            "hedge_legs": [],
            "pricing": pricing,
            "reject_reason": "crossed_pm_book",
        }

    buy_gross = fair_price - ask
    buy_net = buy_gross - rep_cost
    sell_gross = bid - fair_price
    sell_net = sell_gross - rep_cost

    if buy_net > max(min_edge, _EPS) and buy_net >= sell_net:
        # Long PM YES + Short synthetic options
        return {
            "executable": True,
            "action": "BUY_PM_YES_SELL_OPT_SYNTHETIC",
            "fair_price": fair_price,
            "fair_probability": fair_prob,
            "pm_yes_bid": _clean_float(bid),
            "pm_yes_ask": _clean_float(ask),
            "pm_mid": pm_mid,
            "gross_edge": _clean_float(buy_gross),
            "gross_edge_bp": _clean_float(buy_gross * BP_DENOM),
            "replication_cost": _clean_float(rep_cost),
            "replication_cost_bp": _clean_float(rep_bp),
            "net_edge": _clean_float(buy_net),
            "net_edge_bp": _clean_float(buy_net * BP_DENOM),
            "replication": rep,
            "hedge_legs": _flip_hedge_legs(rep["hedge_legs"]),
            "pricing": pricing,
            "reject_reason": None,
        }

    if sell_net > max(min_edge, _EPS):
        # Short PM YES (buy PM NO) + Long synthetic options
        return {
            "executable": True,
            "action": "SELL_PM_YES_BUY_OPT_SYNTHETIC",
            "fair_price": fair_price,
            "fair_probability": fair_prob,
            "pm_yes_bid": _clean_float(bid),
            "pm_yes_ask": _clean_float(ask),
            "pm_mid": pm_mid,
            "gross_edge": _clean_float(sell_gross),
            "gross_edge_bp": _clean_float(sell_gross * BP_DENOM),
            "replication_cost": _clean_float(rep_cost),
            "replication_cost_bp": _clean_float(rep_bp),
            "net_edge": _clean_float(sell_net),
            "net_edge_bp": _clean_float(sell_net * BP_DENOM),
            "replication": rep,
            "hedge_legs": [dict(leg) for leg in rep["hedge_legs"]],
            "pricing": pricing,
            "reject_reason": None,
        }

    # Not executable — report the closer gross side for diagnostics
    if buy_gross >= sell_gross:
        best_gross, best_net = buy_gross, buy_net
    else:
        best_gross, best_net = sell_gross, sell_net
    reason = "exceeded_by_replication_cost" if best_gross > _EPS else "within_bid_ask_parity"

    return {
        "executable": False,
        "action": "NONE",
        "fair_price": fair_price,
        "fair_probability": fair_prob,
        "pm_yes_bid": _clean_float(bid),
        "pm_yes_ask": _clean_float(ask),
        "pm_mid": pm_mid,
        "gross_edge": _clean_float(best_gross),
        "gross_edge_bp": _clean_float(best_gross * BP_DENOM),
        "replication_cost": _clean_float(rep_cost),
        "replication_cost_bp": _clean_float(rep_bp),
        "net_edge": _clean_float(best_net),
        "net_edge_bp": _clean_float(best_net * BP_DENOM),
        "replication": rep,
        "hedge_legs": [],
        "pricing": pricing,
        "reject_reason": reason,
    }


# ---------------------------------------------------------------------------
# 6. Strictly Causal Stream Evaluator (Anti-Double-Count & Lookahead Safe)
# ---------------------------------------------------------------------------
def _canonical_book_digest_parts(raw_book: Any) -> str:
    """Deterministic structural representation of book price/size levels (ignoring wrapper poll ts)."""
    if not isinstance(raw_book, Mapping):
        return f"RAW:{raw_book!r}"
    norm, err = _normalize_book(raw_book, default_name="b")
    if err is not None or norm is None:
        return f"ERR:{err}:{sorted((str(k), repr(v)) for k, v in raw_book.items())}"
    bids_s = ",".join(f"{p:.10f}:{s:.10f}" for p, s in norm["bids"])
    asks_s = ",".join(f"{p:.10f}:{s:.10f}" for p, s in norm["asks"])
    return f"B[{bids_s}]|A[{asks_s}]"


def _frame_content_fingerprint(kind: str, frame: Mapping[str, Any]) -> str:
    """SHA-256 fingerprint of the economic book/quote content for anti-double-counting."""
    h = hashlib.sha256()
    h.update(kind.encode("utf-8"))
    if kind == "dutch_book":
        ob = frame.get("outcome_books")
        if isinstance(ob, Mapping):
            for k in sorted(ob.keys(), key=str):
                h.update(f"|{k}={_canonical_book_digest_parts(ob[k])}".encode("utf-8"))
        elif isinstance(ob, Sequence) and not isinstance(ob, (str, bytes)):
            for idx, item in enumerate(ob):
                name = item.get("outcome", idx) if isinstance(item, Mapping) else idx
                h.update(f"|{name}={_canonical_book_digest_parts(item)}".encode("utf-8"))
    elif kind == "cross_venue":
        h.update(f"|A={_canonical_book_digest_parts(frame.get('yes_book_a'))}".encode("utf-8"))
        h.update(f"|B={_canonical_book_digest_parts(frame.get('no_book_b'))}".encode("utf-8"))
    elif kind == "options_parity":
        parts = (
            frame.get("pm_yes_bid"),
            frame.get("pm_yes_ask"),
            frame.get("spot"),
            frame.get("barrier"),
            frame.get("tte_years"),
            frame.get("iv"),
            frame.get("direction", "above"),
            bool(frame.get("is_one_touch", False)),
            frame.get("rate", 0.0),
        )
        h.update(("|" + "|".join(repr(x) for x in parts)).encode("utf-8"))
    return h.hexdigest()


def _infer_frame_kind(frame: Mapping[str, Any]) -> str:
    explicit = frame.get("kind", frame.get("arb_type"))
    if explicit is not None:
        k = str(explicit).strip().lower()
        if k in ("dutch_book", "cross_venue", "options_parity"):
            return k
        raise ValueError(f"Unsupported frame kind {explicit!r}")
    if "outcome_books" in frame:
        return "dutch_book"
    if "yes_book_a" in frame and "no_book_b" in frame:
        return "cross_venue"
    if "pm_yes_bid" in frame and "pm_yes_ask" in frame and "spot" in frame:
        return "options_parity"
    raise ValueError("Cannot infer frame kind; provide 'kind' or matching schema keys")


def simulate_prediction_arb_stream_causal(
    frames: Iterable[Mapping[str, Any]],
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Single-pass strictly causal evaluator for prediction-market arbitrage streams.

    Guarantees (``GROUND_TRUTH.md`` §0.2, §6.1, §6.5):
      - Strictly chronological forward pass: never inspects future frames, never sorts ahead.
      - Out-of-order frames (``timestamp_ms < last_timestamp_ms``) are rejected causally.
      - Every book timestamp is validated against the frame's causal clock ``timestamp_ms``
        (rejecting future-dated or stale quotes).
      - Anti-double-counting: an executed opportunity's canonical book fingerprint is tracked
        per ``(kind, market_id)`` so identical unchanged book snapshots on subsequent polling
        frames are rejected with ``"unchanged_book_already_consumed"`` until the book updates
        or clears.
      - Optional per-market cooldown (``cooldown_ms``) and portfolio capital lockup budget
        (``max_total_locked_usd``).
      - 100% JSON-safe finite dictionary output.
    """
    cfg = dict(config) if config is not None else {}
    default_max_size = _validate_positive(cfg.get("max_size_usd", DEFAULT_MAX_SIZE_USD), "config.max_size_usd")
    default_min_ann_roe = _validate_non_negative(
        cfg.get("min_ann_roe", DEFAULT_MIN_ANN_ROE), "config.min_ann_roe"
    )
    default_xv_min_roe = _validate_non_negative(
        cfg.get("cross_venue_min_ann_roe", 0.0), "config.cross_venue_min_ann_roe"
    )
    default_max_skew = _validate_non_negative(cfg.get("max_skew_ms", DEFAULT_MAX_SKEW_MS), "config.max_skew_ms")
    default_max_age = _validate_non_negative(
        cfg.get("max_age_ms", default_max_skew), "config.max_age_ms"
    )
    default_res_bp = _validate_non_negative(
        cfg.get("resolution_risk_bp", DEFAULT_RESOLUTION_RISK_BP), "config.resolution_risk_bp"
    )
    default_rep_bp = _validate_non_negative(
        cfg.get("replication_cost_bp", DEFAULT_REPLICATION_COST_BP), "config.replication_cost_bp"
    )
    default_min_edge = _validate_non_negative(cfg.get("min_edge", 0.0), "config.min_edge")
    default_fixed_cost = _validate_non_negative(cfg.get("fixed_cost_usd", 0.0), "config.fixed_cost_usd")
    default_cooldown_ms = _validate_non_negative(cfg.get("cooldown_ms", 0.0), "config.cooldown_ms")
    default_int_contracts = bool(cfg.get("integer_contracts", False))
    default_fee_fn = _resolve_fee_fn(cfg.get("fee_fn"))
    default_fee_a_fn = _resolve_fee_fn(cfg.get("fee_a_fn"))
    default_fee_b_fn = _resolve_fee_fn(cfg.get("fee_b_fn"))
    max_total_locked_raw = cfg.get("max_total_locked_usd")
    max_total_locked: Optional[float] = (
        _validate_positive(max_total_locked_raw, "config.max_total_locked_usd")
        if max_total_locked_raw is not None
        else None
    )

    _NON_CLEARING_REJECTIONS = frozenset(
        {
            "stale_book",
            "future_timestamp",
            "timestamp_skew_exceeded",
            "missing_timestamp",
            "invalid_timestamp",
            "crossed_book",
            "crossed_pm_book",
            "invalid_book",
        }
    )

    last_stream_ts: Optional[float] = None
    last_consumed_fp: Dict[Tuple[str, str], Optional[str]] = {}
    last_exec_ts: Dict[Tuple[str, str], float] = {}

    decisions: List[Dict[str, Any]] = []
    rejection_counts: Dict[str, int] = {}

    n_frames = 0
    n_executed = 0
    total_capital = 0.0
    total_net_profit = 0.0
    ann_roes: List[float] = []
    weighted_roe_num = 0.0

    def _record_decision(
        *,
        idx: int,
        ts_ms: float,
        market_id: str,
        kind: str,
        executable: bool,
        direction: str,
        contracts: float,
        capital_usd: float,
        net_profit_usd: float,
        ann_roe: float,
        reject_reason: Optional[str],
        detail: Optional[Dict[str, Any]],
    ) -> None:
        nonlocal n_executed, total_capital, total_net_profit, weighted_roe_num
        if executable:
            n_executed += 1
            total_capital += capital_usd
            total_net_profit += net_profit_usd
            ann_roes.append(ann_roe)
            weighted_roe_num += capital_usd * ann_roe
        else:
            r_key = reject_reason or "rejected"
            rejection_counts[r_key] = rejection_counts.get(r_key, 0) + 1

        decisions.append(
            {
                "index": int(idx),
                "timestamp_ms": _clean_float(ts_ms),
                "market_id": market_id,
                "kind": kind,
                "executable": bool(executable),
                "direction": direction,
                "executable_contracts": _clean_float(contracts),
                "capital_required_usd": _clean_float(capital_usd),
                "net_profit_usd": _clean_float(net_profit_usd),
                "ann_roe": _clean_float(ann_roe),
                "cumulative_net_profit_usd": _clean_float(total_net_profit),
                "reject_reason": reject_reason,
                "detail": detail,
            }
        )

    for idx, frame in enumerate(frames):
        n_frames += 1
        if not isinstance(frame, Mapping):
            _record_decision(
                idx=idx,
                ts_ms=last_stream_ts if last_stream_ts is not None else 0.0,
                market_id="unknown",
                kind="unknown",
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="invalid_frame",
                detail=None,
            )
            continue

        market_id = str(frame.get("market_id", frame.get("event_id", "default")))
        ts_raw = frame.get("timestamp_ms")
        if ts_raw is None:
            _record_decision(
                idx=idx,
                ts_ms=last_stream_ts if last_stream_ts is not None else 0.0,
                market_id=market_id,
                kind=str(frame.get("kind", "unknown")),
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="missing_frame_timestamp",
                detail=None,
            )
            continue

        ts_ms = _to_finite_float(ts_raw, "frame.timestamp_ms")
        try:
            kind = _infer_frame_kind(frame)
        except ValueError:
            _record_decision(
                idx=idx,
                ts_ms=ts_ms,
                market_id=market_id,
                kind="unknown",
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="invalid_frame_kind",
                detail=None,
            )
            continue

        # 1. Strict forward-only clock monotonicity
        if last_stream_ts is not None and ts_ms < last_stream_ts - _EPS:
            _record_decision(
                idx=idx,
                ts_ms=ts_ms,
                market_id=market_id,
                kind=kind,
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="out_of_order",
                detail=None,
            )
            continue
        last_stream_ts = ts_ms

        key = (kind, market_id)
        fp = _frame_content_fingerprint(kind, frame)

        # 2. Anti-double-counting unchanged book state
        if last_consumed_fp.get(key) == fp:
            _record_decision(
                idx=idx,
                ts_ms=ts_ms,
                market_id=market_id,
                kind=kind,
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="unchanged_book_already_consumed",
                detail=None,
            )
            continue

        # 3. Optional per-market cooldown gate
        if (
            default_cooldown_ms > 0.0
            and key in last_exec_ts
            and (ts_ms - last_exec_ts[key]) < default_cooldown_ms - _EPS
        ):
            _record_decision(
                idx=idx,
                ts_ms=ts_ms,
                market_id=market_id,
                kind=kind,
                executable=False,
                direction="NONE",
                contracts=0.0,
                capital_usd=0.0,
                net_profit_usd=0.0,
                ann_roe=0.0,
                reject_reason="cooldown_active",
                detail=None,
            )
            continue

        # 4. Remaining portfolio locked capital budget (if configured)
        frame_max_size = _validate_positive(frame.get("max_size_usd", default_max_size), "frame.max_size_usd")
        if max_total_locked is not None:
            remaining_budget = max_total_locked - total_capital
            budget_dust = max(1e-6, 1e-9 * max_total_locked)
            if remaining_budget <= budget_dust:
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=False,
                    direction="NONE",
                    contracts=0.0,
                    capital_usd=0.0,
                    net_profit_usd=0.0,
                    ann_roe=0.0,
                    reject_reason="capital_budget_exhausted",
                    detail=None,
                )
                continue
            frame_max_size = min(frame_max_size, remaining_budget)

        # 5. Dispatch strictly causally to the appropriate mechanism detector
        if kind == "dutch_book":
            fee_fn_use = _resolve_fee_fn(frame.get("fee_fn", default_fee_fn))
            res = detect_dutch_book_arb(
                outcome_books=frame["outcome_books"],
                resolution_days=frame.get("resolution_days", 30.0),
                fee_fn=fee_fn_use,
                max_size_usd=frame_max_size,
                min_ann_roe=frame.get("min_ann_roe", default_min_ann_roe),
                max_skew_ms=frame.get("max_skew_ms", default_max_skew),
                min_edge=frame.get("min_edge", default_min_edge),
                as_of_ms=ts_ms,
                max_age_ms=frame.get("max_age_ms", default_max_age),
                fixed_cost_usd=frame.get("fixed_cost_usd", default_fixed_cost),
                integer_contracts=bool(frame.get("integer_contracts", default_int_contracts)),
            )
            if res["executable"]:
                last_consumed_fp[key] = fp
                last_exec_ts[key] = ts_ms
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=True,
                    direction=res["direction"],
                    contracts=res["executable_contracts"],
                    capital_usd=res["executable_size_usd"],
                    net_profit_usd=res["net_profit_usd"],
                    ann_roe=res["ann_roe"],
                    reject_reason=None,
                    detail=res,
                )
            else:
                # Only clear consumed fingerprint when a valid non-executable book clears the arb
                if res["reject_reason"] not in _NON_CLEARING_REJECTIONS:
                    last_consumed_fp[key] = None
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=False,
                    direction="NONE",
                    contracts=0.0,
                    capital_usd=0.0,
                    net_profit_usd=0.0,
                    ann_roe=0.0,
                    reject_reason=res["reject_reason"],
                    detail=res,
                )

        elif kind == "cross_venue":
            fee_a_use = _resolve_fee_fn(frame.get("fee_a_fn", default_fee_a_fn))
            fee_b_use = _resolve_fee_fn(frame.get("fee_b_fn", default_fee_b_fn))
            res = detect_cross_venue_event_arb(
                yes_book_a=frame["yes_book_a"],
                no_book_b=frame["no_book_b"],
                resolution_days=frame.get("resolution_days", 30.0),
                fee_a_fn=fee_a_use,
                fee_b_fn=fee_b_use,
                resolution_risk_bp=frame.get("resolution_risk_bp", default_res_bp),
                max_skew_ms=frame.get("max_skew_ms", default_max_skew),
                max_size_usd=frame_max_size,
                min_ann_roe=frame.get("min_ann_roe", default_xv_min_roe),
                as_of_ms=ts_ms,
                max_age_ms=frame.get("max_age_ms", default_max_age),
                integer_contracts=bool(frame.get("integer_contracts", default_int_contracts)),
            )
            if res["executable"]:
                last_consumed_fp[key] = fp
                last_exec_ts[key] = ts_ms
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=True,
                    direction=res["direction"],
                    contracts=res["executable_contracts"],
                    capital_usd=res["executable_size_usd"],
                    net_profit_usd=res["net_profit_usd"],
                    ann_roe=res["ann_roe"],
                    reject_reason=None,
                    detail=res,
                )
            else:
                if res["reject_reason"] not in _NON_CLEARING_REJECTIONS:
                    last_consumed_fp[key] = None
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=False,
                    direction="NONE",
                    contracts=0.0,
                    capital_usd=0.0,
                    net_profit_usd=0.0,
                    ann_roe=0.0,
                    reject_reason=res["reject_reason"],
                    detail=res,
                )

        else:  # options_parity
            # Optional quote freshness gate for options_parity frames
            pm_ts = frame.get("pm_timestamp_ms")
            opt_ts = frame.get("options_timestamp_ms")
            if pm_ts is not None or opt_ts is not None:
                if pm_ts is None or opt_ts is None:
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=False,
                        direction="NONE",
                        contracts=0.0,
                        capital_usd=0.0,
                        net_profit_usd=0.0,
                        ann_roe=0.0,
                        reject_reason="missing_timestamp",
                        detail=None,
                    )
                    continue
                pm_t = _to_finite_float(pm_ts, "pm_timestamp_ms")
                opt_t = _to_finite_float(opt_ts, "options_timestamp_ms")
                eff_age_lim = _validate_non_negative(
                    frame.get("max_age_ms", default_max_age), "max_age_ms"
                )
                eff_skew_lim = _validate_non_negative(
                    frame.get("max_skew_ms", default_max_skew), "max_skew_ms"
                )
                if pm_t > ts_ms + _EPS or opt_t > ts_ms + _EPS:
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=False,
                        direction="NONE",
                        contracts=0.0,
                        capital_usd=0.0,
                        net_profit_usd=0.0,
                        ann_roe=0.0,
                        reject_reason="future_timestamp",
                        detail=None,
                    )
                    continue
                if max(ts_ms - pm_t, ts_ms - opt_t) > eff_age_lim + _EPS:
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=False,
                        direction="NONE",
                        contracts=0.0,
                        capital_usd=0.0,
                        net_profit_usd=0.0,
                        ann_roe=0.0,
                        reject_reason="stale_book",
                        detail=None,
                    )
                    continue
                if abs(pm_t - opt_t) > eff_skew_lim + _EPS:
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=False,
                        direction="NONE",
                        contracts=0.0,
                        capital_usd=0.0,
                        net_profit_usd=0.0,
                        ann_roe=0.0,
                        reject_reason="timestamp_skew_exceeded",
                        detail=None,
                    )
                    continue

            res = detect_prediction_vs_options_dislocation(
                pm_yes_bid=frame["pm_yes_bid"],
                pm_yes_ask=frame["pm_yes_ask"],
                spot=frame["spot"],
                barrier=frame["barrier"],
                tte_years=frame["tte_years"],
                iv=frame["iv"],
                direction=frame.get("direction", "above"),
                is_one_touch=bool(frame.get("is_one_touch", False)),
                replication_cost_bp=frame.get("replication_cost_bp", default_rep_bp),
                rate=frame.get("rate", 0.0),
                spread_width_frac=frame.get("spread_width_frac", 0.01),
                min_edge_bp=frame.get("min_edge_bp", 0.0),
                pay_at_expiry=bool(frame.get("pay_at_expiry", False)),
            )
            if res["executable"]:
                # Size capital conservatively at $1.00 full collateral per binary contract
                contracts = _validate_non_negative(
                    frame.get("contracts", frame_max_size), "frame.contracts"
                )
                contracts = min(contracts, frame_max_size)
                if contracts <= _EPS:
                    last_consumed_fp[key] = None
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=False,
                        direction="NONE",
                        contracts=0.0,
                        capital_usd=0.0,
                        net_profit_usd=0.0,
                        ann_roe=0.0,
                        reject_reason="below_min_size",
                        detail=res,
                    )
                else:
                    capital_usd = contracts
                    net_usd = contracts * res["net_edge"]
                    tte_days = max(1.0 / 24.0, float(frame["tte_years"]) * DAYS_PER_YEAR)
                    ann_roe = (net_usd / capital_usd) * (DAYS_PER_YEAR / tte_days)
                    last_consumed_fp[key] = fp
                    last_exec_ts[key] = ts_ms
                    _record_decision(
                        idx=idx,
                        ts_ms=ts_ms,
                        market_id=market_id,
                        kind=kind,
                        executable=True,
                        direction=res["action"],
                        contracts=contracts,
                        capital_usd=capital_usd,
                        net_profit_usd=net_usd,
                        ann_roe=ann_roe,
                        reject_reason=None,
                        detail=res,
                    )
            else:
                if res["reject_reason"] not in _NON_CLEARING_REJECTIONS:
                    last_consumed_fp[key] = None
                _record_decision(
                    idx=idx,
                    ts_ms=ts_ms,
                    market_id=market_id,
                    kind=kind,
                    executable=False,
                    direction="NONE",
                    contracts=0.0,
                    capital_usd=0.0,
                    net_profit_usd=0.0,
                    ann_roe=0.0,
                    reject_reason=res["reject_reason"],
                    detail=res,
                )

    mean_ann_roe = float(np.mean(ann_roes)) if ann_roes else 0.0
    weighted_ann_roe = (weighted_roe_num / total_capital) if total_capital > _EPS else 0.0

    return {
        "n_frames": int(n_frames),
        "n_executed": int(n_executed),
        "n_rejected": int(n_frames - n_executed),
        "total_capital_deployed_usd": _clean_float(total_capital),
        "total_net_profit_usd": _clean_float(total_net_profit),
        "mean_ann_roe": _clean_float(mean_ann_roe),
        "weighted_ann_roe": _clean_float(weighted_ann_roe),
        "rejection_counts": dict(sorted(rejection_counts.items())),
        "decisions": decisions,
    }


__all__ = [
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "BP_DENOM",
    "DAYS_PER_YEAR",
    "DEFAULT_MAX_SIZE_USD",
    "DEFAULT_MAX_SKEW_MS",
    "DEFAULT_MIN_ANN_ROE",
    "DEFAULT_REPLICATION_COST_BP",
    "DEFAULT_RESOLUTION_RISK_BP",
    "KALSHI_DEFAULT_MAKER_MULT",
    "KALSHI_DEFAULT_TAKER_MULT",
    "POLYMARKET_DEFAULT_FEE_RATE",
    "complement_l2_book",
    "detect_cross_venue_event_arb",
    "detect_dutch_book_arb",
    "detect_prediction_vs_options_dislocation",
    "kalshi_fee_usd",
    "polymarket_fee_usd",
    "price_crypto_binary_and_onetouch",
    "simulate_prediction_arb_stream_causal",
]


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Reprice a weather contract from the NOAA/ECMWF public-feed ensemble.

    Model probabilities must target the same contract and forecast horizon.
    The snapshot timestamp is the local receipt of the public release. The
    H16 limit bounds release-to-decision latency. Entropy is in bits.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        noaa = number("noaa_probability", 0, 1)
        ecmwf = number("ecmwf_probability", 0, 1)
        weight = number("noaa_weight", 0, 1)
        outcome = snapshot["outcome"]
        ask = number("ask_price", 0, 1)
        fee = number("fee_per_contract", 0)
        public = flag("public_feed")
        published = integer("published_ms", 0)
        delay = integer("max_feed_delay_ms", 1)
        if type(outcome) is not str or outcome not in ("YES", "NO") or ask in (0, 1) or weight in (0, 1):
            raise ValueError("outcome, price or ensemble weight")
        if not public:
            return {"allowed": False, "reason": "H16_PUBLIC_FEED_REQUIRED"}
        if not published <= observed or now_ms - published > delay:
            return {"allowed": False, "reason": "H16_FEED_DELAY"}
        yes = noaa * weight + ecmwf * (1 - weight)
        no = 1 - yes
        entropy = Decimal(0) if yes in (0, 1) else -(yes * yes.ln() + no * no.ln()) / Decimal(2).ln()
        net = (yes if outcome == "YES" else no) - ask - fee
        return {
            "allowed": net > 0, "reason": "PASS" if net > 0 else "NONPOSITIVE_EDGE",
            "ensemble_probability": yes, "net_edge_per_contract": net, "event_entropy": entropy,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
