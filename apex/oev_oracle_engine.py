"""Paper-only OEV competitor radar: multi-oracle quorum, liquidation cliffs and OEV auction economics.

Why this exists: on HyperEVM, RedStone Atom OEV executors capture 80-90% of Morpho and HyperLend
liquidation bonus (docs/research/mev/F_morpho_liquidation_map.md, G_flashloan_round2.md). The edge
lives in three measurable gaps: how far an on-chain push oracle trails fast pull/CEX prices, how
much lending debt sits just above its liquidation price, and what is left of a liquidation bonus
after flash fees, DEX exit, gas and the priority bid. This module measures all three from public
or synthetic inputs. It never signs, sends or simulates a transaction, never holds a key and never
reads a clock: every pure function takes an explicit ``now_ms``. The optional CLI is the only code
that touches the network (read-only Hyperliquid ``info``) or the wall clock, and it isolates every
HTTP failure into ``errors[]``. Design and promotion gates: docs/design/REDSTONE_OEV_COMPETITOR_SPEC.md.

Math spec. Every price, bp, ratio and USD amount is an exact ``Decimal`` evaluated under a 40-digit
context; 1 bp = 1e-4. Floats, bools, NaN and Inf are refused, never coerced.

1. Oracle quorum, per asset. A quote is (source, price, ts_ms, confidence_bp). Every ts_ms in one
   call must be on the same clock as ``now_ms`` (the CLI stamps both with its receipt clock; exchange,
   receipt and PC clocks are never mixed). ``age = now_ms - ts_ms``; a quote is fresh iff
   ``0 <= age <= max_quote_age_ms``. ``age < 0`` is a future quote (clock skew) and is refused.
   Per source only the newest quote counts (older ones are ``superseded_quote``; two newest quotes
   with different prices are both ``conflicting_duplicate``). With fewer than ``min_quorum`` fresh
   quotes the asset is ``NO_QUORUM`` and nothing downstream uses it. Otherwise:
     quorum_mid_px = median(fresh prices)            (mean of the two middle values when even)
     deviation_bp  = (px - quorum_mid_px) / quorum_mid_px * 10000
     dispersion_bp = (max px - min px) / quorum_mid_px * 10000
   A source is an outlier when |deviation_bp| > outlier_threshold_bp. ``consensus_px`` is the median
   of the non-outliers when at least ``min_quorum`` remain (``trimmed``), else quorum_mid_px.
   ``oracle_lag_ms`` = max age of fresh on-chain oracle quotes (hyperliquid_oracle, hip3_oracle,
   redstone_ref, chainlink_ref) minus min age of fresh fast quotes (pyth_hermes, cex_*): how long the
   push oracle trails what a fast searcher already knows, i.e. the OEV window. Drift is reported
   between medians of source kinds: mark vs on-chain oracle, on-chain oracle vs CEX, pull vs on-chain.
   Severity: CRIT on no quorum, dispersion >= crit_dispersion_bp, a stale on-chain oracle, two or
   more stale feeds, or oracle_lag_ms > max_oracle_lag_ms; WARN on dispersion >= warn_dispersion_bp,
   one stale feed, an outlier, a future-dated or malformed quote; OK otherwise.

2. Liquidation cliffs. A position holds ``collateral_qty`` of an asset against ``debt_usd`` (held
   fixed in USD: stable debt is assumed; correlated debt such as kHYPE/WHYPE must be pre-netted).
     collateral_usd = collateral_qty * px
     health_factor  = collateral_usd * lltv / debt_usd           (none when debt_usd == 0)
     liquidatable   <=> debt_usd > 0 and collateral_usd * lltv < debt_usd   (exact, HF < 1 strictly)
     liq_price      = debt_usd / (collateral_qty * lltv)
   px is the trimmed consensus: the price the next oracle push is expected to publish. A position
   liquidatable at consensus but not at the on-chain oracle median is an ``oev_unlock``. The shock
   ladder applies px * (1 + s) for s in {0} U shock_grid (default -2%..-30%) to every collateral
   asset at once. At each level, for each liquidatable position:
     repay    = min(debt_usd * close_factor, collateral_usd / (1 + bonus))   (collateral-capped)
     seizable = repay * (1 + bonus);  gross_bonus = repay * bonus;  bonus = liquidation_bonus_bp / 1e4
   summed per level and per protocol, with cumulative and newly liquidatable counts. Morpho's bonus
   follows from its LLTV: LIF = min(1.15, 1 / (0.3 * lltv + 0.7)) (``morpho_liquidation_incentive_bp``).

3. OEV priority-bid auction (RedStone Atom competitor model, bid rule mirrors mev_bot v2.1
   ``priorityBid``: share 0.30, hard max 0.50, $250 per transaction, $250 per day by default):
     repay_usd        = min(debt_usd * close_factor, max_repay_usd, collateral_usd / (1 + bonus))
     gross_bonus_usd  = repay_usd * liquidation_bonus_bp / 1e4
     flash_fee_usd    = repay_usd * flash_fee_bp / 1e4
     dex_slippage_usd = repay_usd * slippage_bp / 1e4
     pre_bid_net_usd  = gross_bonus_usd - flash_fee_usd - dex_slippage_usd - gas_usd
     max_bid_usd      = min(pre_bid_net_usd * max_bid_share, max_bid_usd_cap)   (0 when net <= 0)
     priority_bid_usd = min(max_bid_usd, daily cap left)                      (0 when the day is spent)
     net_profit_after_bid_usd = pre_bid_net_usd - priority_bid_usd
     expected_ev_usd  = win_prob * net_profit_after_bid_usd - (1 - win_prob) * revert_gas_usd
   viable iff liquidatable, pre_bid_net_usd > 0, expected_ev_usd > min_net_profit_usd and the daily
   bid budget is not exhausted. ``competitor_bid_usd = gross_bonus_usd * competitor_bid_share``
   (measured Atom solvers bid 75-90% of bonus) flags opportunities the APEX cap would lose.
   In a snapshot the daily budget is consumed in rank order (pre-budget EV desc, position_id asc).

Outputs are hash-stamped ``apex.oev_oracle.v1`` JSON (Decimals as strings, sorted keys).
``oev_digest_series`` gives one integer per frame for ``apex.replay_harness.prove_causality``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Context, Decimal, InvalidOperation, localcontext
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.oev_oracle.v1"

BP = Decimal("10000")
ONE = Decimal(1)
ZERO = Decimal(0)
CALCULATION_CONTEXT = Context(prec=40)
DAY_MS = 86_400_000
MAX_MAGNITUDE = Decimal("1e15")
MIN_POSITIVE = Decimal("1e-18")

HL_INFO = "https://api.hyperliquid.xyz/info"
HIP3_DEXES = ("xyz",)
DEFAULT_ASSETS = ("BTC", "ETH", "HYPE")
TIMEOUT_SECONDS = 6

PROTOCOLS = ("felix", "hyperlend", "morpho")
ONCHAIN_ORACLE = "onchain_oracle"
MARK = "mark"
PULL_ORACLE = "pull_oracle"
CEX = "cex"
SOURCE_KINDS = {
    "hyperliquid_oracle": ONCHAIN_ORACLE,
    "hip3_oracle": ONCHAIN_ORACLE,
    "redstone_ref": ONCHAIN_ORACLE,
    "chainlink_ref": ONCHAIN_ORACLE,
    "hyperliquid_mark": MARK,
    "hip3_mark": MARK,
    "pyth_hermes": PULL_ORACLE,
}
FAST_KINDS = frozenset({PULL_ORACLE, CEX})

DEFAULT_SHOCKS = tuple(Decimal(s) for s in ("-0.02", "-0.05", "-0.10", "-0.15", "-0.20", "-0.30"))
CLIFF_20PCT = Decimal("-0.20")
MORPHO_LIQUIDATION_CURSOR = Decimal("0.3")
MORPHO_MAX_LIF = Decimal("1.15")
MAX_BID_SHARE_HARD = Decimal("0.50")

_CEX_SOURCE = re.compile(r"cex_[a-z0-9]{2,24}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}")
_POSITION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_IDENTITY_LIKE = re.compile(r"[0-9a-fA-F]{40}")
_CRIT_REASONS = frozenset({"no_quorum", "dispersion_crit", "oracle_stale", "multi_feed_stale", "oracle_lag"})
_FRESHNESS_REASONS = frozenset({"stale_quote", "future_quote", "superseded_quote"})
_SEVERITY_RANK = {"OK": 0, "WARN": 1, "CRIT": 2}
_MISSING = object()


class _Reject(Exception):
    """Internal fail-closed signal carrying a machine-readable reason."""

    def __init__(self, reason: str, source: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.source = source


# --- records -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OracleQuote:
    """One price observation. Validated by the engine (bad fields are rejected, not raised)."""

    asset: str
    source: str
    price: Decimal
    ts_ms: int
    confidence_bp: Decimal = Decimal("0")


@dataclass(frozen=True)
class LendingPosition:
    """A public on-chain or synthetic borrow position. ``position_id`` is an opaque label, never an
    address or customer identity (40-hex runs are refused)."""

    position_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    collateral_qty: Decimal
    debt_usd: Decimal
    lltv: Decimal
    liquidation_bonus_bp: Decimal
    close_factor: Decimal = Decimal("0.50")


@dataclass(frozen=True)
class _Quote:
    source: str
    kind: str
    price: Decimal
    ts_ms: int
    confidence_bp: Decimal


@dataclass(frozen=True)
class _Position:
    position_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    collateral_qty: Decimal
    debt_usd: Decimal
    lltv: Decimal
    bonus_bp: Decimal
    close_factor: Decimal


_INT_FIELDS = frozenset({
    "max_quote_age_ms", "min_quorum", "max_oracle_lag_ms", "redstone_auction_latency_ms", "apex_pipeline_latency_ms",
})


@dataclass(frozen=True)
class OEVConfig:
    """Research assumptions, not measurements. Defaults cite docs/research/mev (F, G) and mev_bot v2.1."""

    max_quote_age_ms: int = 15_000
    min_quorum: int = 2
    outlier_threshold_bp: Decimal = Decimal("35")
    warn_dispersion_bp: Decimal = Decimal("25")
    crit_dispersion_bp: Decimal = Decimal("75")
    max_oracle_lag_ms: int = 10_000
    max_confidence_bp: Decimal = Decimal("50")
    shock_grid: tuple = DEFAULT_SHOCKS
    flash_fee_bp: Decimal = Decimal("5")          # HyperLend/Aave-style premium; Morpho flash loans are 0 bp
    slippage_bp: Decimal = Decimal("30")          # F: exits cost 8-75 bp at $100k
    gas_usd: Decimal = Decimal("2")
    revert_gas_usd: Decimal = Decimal("2")        # a sealed Atom auction loser pays 0; a public PGA loser burns gas
    max_repay_usd: Decimal = Decimal("250000")    # F: $250k exits at 55-73 bp
    max_bid_share: Decimal = Decimal("0.30")      # mev_bot v2.1 APEX_PRIORITY_BID_SHARE (hard max 0.50)
    max_bid_usd_cap: Decimal = Decimal("250")     # mev_bot v2.1 APEX_MAX_PRIORITY_SPEND_USD
    daily_bid_cap_usd: Decimal = Decimal("250")   # mev_bot v2.1 APEX_MAX_DAILY_PRIORITY_SPEND_USD
    win_prob: Decimal = Decimal("0.25")           # G: a 20-30% share of Atom auctions
    min_net_profit_usd: Decimal = Decimal("5")
    competitor_bid_share: Decimal = Decimal("0.80")  # G: measured Atom bids 75-88% of gross bonus
    redstone_auction_latency_ms: int = 350        # G: ~300-400 ms Atom WebSocket stream
    apex_pipeline_latency_ms: int = 50            # design budget (spec section 4), not a measurement

    def __post_init__(self):
        for item in fields(self):
            name, value = item.name, getattr(self, item.name)
            if name in _INT_FIELDS:
                minimum = 1 if name == "min_quorum" else 0
                if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                    raise ValueError(f"{name} must be an integer >= {minimum}")
            elif name == "shock_grid":
                object.__setattr__(self, name, _shock_levels(value))
            else:
                try:
                    number = _number(value)
                except _Reject as exc:
                    raise ValueError(f"{name}: {exc.reason}") from None
                if number < 0:
                    raise ValueError(f"{name} must be non-negative")
                object.__setattr__(self, name, number)
        if self.warn_dispersion_bp > self.crit_dispersion_bp:
            raise ValueError("warn_dispersion_bp must not exceed crit_dispersion_bp")
        if self.flash_fee_bp >= BP or self.slippage_bp >= BP or self.max_confidence_bp >= BP:
            raise ValueError("fee, slippage and confidence bp must be below 10000")
        if self.max_bid_share > MAX_BID_SHARE_HARD:
            raise ValueError("max_bid_share must not exceed the 0.50 hard maximum")
        if self.win_prob > ONE or self.competitor_bid_share > ONE:
            raise ValueError("win_prob and competitor_bid_share must lie in [0, 1]")
        if self.max_repay_usd <= 0:
            raise ValueError("max_repay_usd must be positive")

    def as_dict(self) -> dict:
        out = {}
        for item in fields(self):
            value = getattr(self, item.name)
            out[item.name] = [str(s) for s in value] if item.name == "shock_grid" else value
        return out


def _shock_levels(value) -> tuple:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValueError("shock_grid must be a sequence of shocks in (-1, 0]")
    levels = {ZERO}
    for shock in value:
        try:
            number = _number(shock)
        except _Reject as exc:
            raise ValueError(f"shock_grid: {exc.reason}") from None
        if not -ONE < number <= 0:
            raise ValueError("each shock must lie in (-1, 0]")
        levels.add(number)
    return tuple(sorted(levels, reverse=True))


# --- validation ----------------------------------------------------------------------------------


def _number(value) -> Decimal:
    """Exact finite Decimal from str/int/Decimal; bool, float, NaN and Inf fail closed."""
    if isinstance(value, bool):
        raise _Reject("bool_not_number")
    if isinstance(value, float):
        raise _Reject("inexact_float" if math.isfinite(value) else "non_finite_number")
    if not isinstance(value, (str, int, Decimal)):
        raise _Reject("malformed_number")
    try:
        number = value if isinstance(value, Decimal) else Decimal(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, ValueError):
        raise _Reject("malformed_number") from None
    if not number.is_finite():
        raise _Reject("non_finite_number")
    return number


def _price(value) -> Decimal:
    number = _number(value)
    if number <= 0:
        raise _Reject("non_positive_price")
    if not MIN_POSITIVE <= number <= MAX_MAGNITUDE:
        raise _Reject("price_out_of_range")
    return number


def _amount(value, name: str) -> Decimal:
    number = _number(value)
    if number < 0:
        raise _Reject(f"negative_{name}")
    if number and not MIN_POSITIVE <= number <= MAX_MAGNITUDE:
        raise _Reject(f"{name}_out_of_range")
    return number


def _timestamp(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Reject("malformed_timestamp")
    if value < 0:
        raise _Reject("negative_timestamp")
    return value


def _check_now(now_ms) -> int:
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (explicit clock, no wall-clock default)")
    return now_ms


def _label(value, reason: str = "malformed_asset") -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise _Reject(reason)
    return value


def _field(record, name: str, default=_MISSING):
    if isinstance(record, (OracleQuote, LendingPosition)):
        return getattr(record, name)
    if isinstance(record, Mapping):
        if name in record:
            return record[name]
        if default is _MISSING:
            raise _Reject(f"missing_{name}")
        return default
    raise _Reject("malformed_record")


def source_kind(source: str) -> str | None:
    """On-chain oracle, mark, pull oracle or CEX; None for an unknown source (refused)."""
    if source in SOURCE_KINDS:
        return SOURCE_KINDS[source]
    if isinstance(source, str) and _CEX_SOURCE.fullmatch(source):
        return CEX
    return None


def _parse_quote(record, asset: str, cfg: OEVConfig) -> _Quote:
    source = _field(record, "source")
    if not isinstance(source, str):
        raise _Reject("malformed_source")
    kind = source_kind(source)
    if kind is None:
        raise _Reject("unknown_source", source)
    try:
        if _field(record, "asset") != asset:
            raise _Reject("asset_mismatch")
        price = _price(_field(record, "price"))
        ts_ms = _timestamp(_field(record, "ts_ms"))
        confidence = _number(_field(record, "confidence_bp", "0"))
        if not 0 <= confidence < BP:
            raise _Reject("invalid_confidence")
        if confidence > cfg.max_confidence_bp:
            raise _Reject("wide_confidence")
    except _Reject as exc:
        raise _Reject(exc.reason, source) from None
    return _Quote(source, kind, price, ts_ms, confidence)


def _parse_position(record) -> _Position:
    position_id = _field(record, "position_id")
    if not isinstance(position_id, str) or not _POSITION_ID.fullmatch(position_id):
        raise _Reject("malformed_position_id")
    if _IDENTITY_LIKE.search(position_id):
        raise _Reject("identity_like_position_id")
    try:
        protocol = _field(record, "protocol")
        if protocol not in PROTOCOLS:
            raise _Reject("unknown_protocol")
        collateral_asset = _label(_field(record, "collateral_asset"))
        debt_asset = _label(_field(record, "debt_asset"))
        qty = _amount(_field(record, "collateral_qty"), "quantity")
        debt = _amount(_field(record, "debt_usd"), "debt")
        lltv = _number(_field(record, "lltv"))
        if not 0 < lltv <= 1:
            raise _Reject("invalid_lltv")
        bonus = _number(_field(record, "liquidation_bonus_bp"))
        if not 0 <= bonus < BP:
            raise _Reject("invalid_liquidation_bonus")
        close_factor = _number(_field(record, "close_factor", Decimal("0.50")))
        if not 0 < close_factor <= 1:
            raise _Reject("invalid_close_factor")
    except _Reject as exc:
        raise _Reject(exc.reason, position_id) from None
    return _Position(position_id, protocol, collateral_asset, debt_asset, qty, debt, lltv, bonus, close_factor)


# --- component 1: multi-oracle quorum ------------------------------------------------------------


def _median(values: Sequence[Decimal]) -> Decimal:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _bp(numerator: Decimal, base: Decimal) -> Decimal:
    return numerator / base * BP


def _drift(left: list, right: list) -> Decimal | None:
    if not left or not right:
        return None
    base = _median(right)
    return _bp(_median(left) - base, base)


def _quorum(asset: str, quotes: list, now_ms: int, cfg: OEVConfig) -> dict:
    rejections, by_source = [], {}
    for record in quotes:
        try:
            quote = _parse_quote(record, asset, cfg)
        except _Reject as exc:
            rejections.append({"source": exc.source if isinstance(exc.source, str) else "<invalid>",
                               "reason": exc.reason})
            continue
        by_source.setdefault(quote.source, []).append(quote)

    fresh = []
    for source in sorted(by_source):
        items = by_source[source]
        newest_ts = max(item.ts_ms for item in items)
        newest = [item for item in items if item.ts_ms == newest_ts]
        rejections.extend({"source": source, "reason": "superseded_quote"} for _ in range(len(items) - len(newest)))
        if len({item.price for item in newest}) > 1:
            rejections.extend({"source": source, "reason": "conflicting_duplicate"} for _ in newest)
            continue
        rejections.extend({"source": source, "reason": "superseded_quote"} for _ in range(len(newest) - 1))
        quote, age = newest[0], now_ms - newest_ts
        if age < 0:
            rejections.append({"source": source, "reason": "future_quote"})
        elif age > cfg.max_quote_age_ms:
            rejections.append({"source": source, "reason": "stale_quote"})
        else:
            fresh.append((quote, age))

    rejections.sort(key=lambda item: (item["source"], item["reason"]))
    reasons = set()
    stale = [item["source"] for item in rejections if item["reason"] == "stale_quote"]
    if any(source_kind(source) == ONCHAIN_ORACLE for source in stale):
        reasons.add("oracle_stale")
    if len(stale) >= 2:
        reasons.add("multi_feed_stale")
    elif stale:
        reasons.add("stale_feed")
    if any(item["reason"] == "future_quote" for item in rejections):
        reasons.add("future_quote")
    if any(item["reason"] not in _FRESHNESS_REASONS for item in rejections):
        reasons.add("malformed_quote")

    row = {
        "asset": asset, "status": "NO_QUORUM", "fresh_quotes": len(fresh), "rejected_quotes": len(rejections),
        "rejections": rejections, "quorum_mid_px": None, "consensus_px": None, "onchain_mid_px": None,
        "trimmed": False, "outliers": [], "dispersion_bp": None, "max_age_ms": None, "oracle_lag_ms": None,
        "drift_bp": {"mark_vs_oracle": None, "oracle_vs_cex": None, "pull_vs_onchain": None}, "sources": [],
    }
    if len(fresh) < cfg.min_quorum:
        reasons.add("no_quorum")
        return _with_severity(row, reasons)

    prices = [quote.price for quote, _ in fresh]
    mid = _median(prices)
    dispersion = _bp(max(prices) - min(prices), mid)
    sources, outliers, inliers = [], [], []
    for quote, age in fresh:
        deviation = _bp(quote.price - mid, mid)
        is_outlier = deviation.copy_abs() > cfg.outlier_threshold_bp
        (outliers if is_outlier else inliers).append(quote)
        sources.append({
            "source": quote.source, "kind": quote.kind, "price": quote.price, "ts_ms": quote.ts_ms, "age_ms": age,
            "confidence_bp": quote.confidence_bp, "deviation_bp": deviation, "outlier": is_outlier,
        })
    trimmed = bool(outliers) and len(inliers) >= cfg.min_quorum
    by_kind = {}
    for quote, age in fresh:
        by_kind.setdefault(quote.kind, []).append((quote.price, age))
    onchain = [px for px, _ in by_kind.get(ONCHAIN_ORACLE, [])]
    onchain_ages = [age for _, age in by_kind.get(ONCHAIN_ORACLE, [])]
    fast_ages = [age for kind in FAST_KINDS for _, age in by_kind.get(kind, [])]
    lag = max(onchain_ages) - min(fast_ages) if onchain_ages and fast_ages else None

    if dispersion >= cfg.crit_dispersion_bp:
        reasons.add("dispersion_crit")
    elif dispersion >= cfg.warn_dispersion_bp:
        reasons.add("dispersion_warn")
    if outliers:
        reasons.add("outlier_sources")
    if lag is not None and lag > cfg.max_oracle_lag_ms:
        reasons.add("oracle_lag")
    row.update({
        "status": "QUORUM",
        "quorum_mid_px": mid,
        "consensus_px": _median([quote.price for quote in inliers]) if trimmed else mid,
        "onchain_mid_px": _median(onchain) if onchain else None,
        "trimmed": trimmed,
        "outliers": sorted(quote.source for quote in outliers),
        "dispersion_bp": dispersion,
        "max_age_ms": max(age for _, age in fresh),
        "oracle_lag_ms": lag,
        "drift_bp": {
            "mark_vs_oracle": _drift([px for px, _ in by_kind.get(MARK, [])], onchain),
            "oracle_vs_cex": _drift(onchain, [px for px, _ in by_kind.get(CEX, [])]),
            "pull_vs_onchain": _drift([px for px, _ in by_kind.get(PULL_ORACLE, [])], onchain),
        },
        "sources": sorted(sources, key=lambda item: item["source"]),
    })
    return _with_severity(row, reasons)


def _with_severity(row: dict, reasons: set) -> dict:
    row["severity"] = "CRIT" if reasons & _CRIT_REASONS else "WARN" if reasons else "OK"
    row["severity_reasons"] = sorted(reasons)
    return row


def evaluate_oracle_quorum(asset: str, quotes: Iterable, *, now_ms: int, cfg: OEVConfig | None = None) -> dict:
    """Pure: quorum, consensus, outliers, dispersion, lag and severity for one asset's quotes."""
    cfg = OEVConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    try:
        asset = _label(asset)
    except _Reject:
        raise ValueError("asset must be a short label such as 'HYPE' or 'xyz:XYZ100'") from None
    with localcontext(CALCULATION_CONTEXT):
        return _quorum(asset, list(quotes), now_ms, cfg)


def _all_quorums(quotes: list, now_ms: int, cfg: OEVConfig) -> tuple[dict, list]:
    grouped, errors = {}, []
    for record in quotes:
        try:
            asset = _label(_field(record, "asset"))
        except _Reject as exc:
            errors.append({"source": "quote", "reason": "malformed_record" if exc.reason == "malformed_record"
                           else "malformed_asset"})
            continue
        grouped.setdefault(asset, []).append(record)
    return {asset: _quorum(asset, grouped[asset], now_ms, cfg) for asset in sorted(grouped)}, errors


def evaluate_all_quorums(quotes: Iterable, *, now_ms: int, cfg: OEVConfig | None = None) -> dict:
    """Pure: group quotes by asset; quotes with no valid asset label land in ``errors``."""
    cfg = OEVConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    with localcontext(CALCULATION_CONTEXT):
        assets, errors = _all_quorums(list(quotes), now_ms, cfg)
    return {"assets": assets, "errors": errors}


# --- component 2: liquidation cliffs and OEV auction ---------------------------------------------


def morpho_liquidation_incentive_bp(lltv) -> Decimal:
    """Morpho Blue bonus in bp: (min(1.15, 1 / (0.3 * lltv + 0.7)) - 1) * 1e4."""
    try:
        lltv = _number(lltv)
    except _Reject as exc:
        raise ValueError(f"lltv: {exc.reason}") from None
    if not 0 < lltv <= 1:
        raise ValueError("lltv must lie in (0, 1]")
    with localcontext(CALCULATION_CONTEXT):
        factor = min(MORPHO_MAX_LIF, ONE / (MORPHO_LIQUIDATION_CURSOR * lltv + (ONE - MORPHO_LIQUIDATION_CURSOR)))
        return (factor - ONE) * BP


def _liquidatable(position: _Position, collateral_usd: Decimal) -> bool:
    return position.debt_usd > 0 and collateral_usd * position.lltv < position.debt_usd


def _repay(position: _Position, collateral_usd: Decimal, cap: Decimal | None = None) -> Decimal:
    limits = [position.debt_usd * position.close_factor, collateral_usd / (ONE + position.bonus_bp / BP)]
    if cap is not None:
        limits.append(cap)
    return min(limits)


def _health(position: _Position, collateral_usd: Decimal) -> Decimal | None:
    return collateral_usd * position.lltv / position.debt_usd if position.debt_usd > 0 else None


def _parse_positions(records: list) -> tuple[list, list]:
    parsed, rejections = [], []
    for record in records:
        try:
            parsed.append(_parse_position(record))
        except _Reject as exc:
            rejections.append({"position_id": exc.source, "reason": exc.reason})
    counts = {}
    for position in parsed:
        counts[position.position_id] = counts.get(position.position_id, 0) + 1
    kept = []
    for position in parsed:
        if counts[position.position_id] > 1:
            rejections.append({"position_id": position.position_id, "reason": "duplicate_position_id"})
        else:
            kept.append(position)
    return kept, rejections


def _price_map(prices: Mapping | None) -> dict:
    out = {}
    if prices is None:
        return out
    for asset, value in prices.items():
        try:
            out[asset] = _price(value)
        except _Reject:
            out[asset] = None
    return out


def _empty_totals() -> dict:
    return {"cumulative_count": 0, "new_count": 0, "debt_at_risk_usd": ZERO, "liquidatable_debt_usd": ZERO,
            "seizable_collateral_usd": ZERO, "gross_bonus_usd": ZERO}


def _cliffs(positions: list, prices: Mapping | None, onchain_prices: Mapping | None, cfg: OEVConfig) -> dict:
    parsed, rejections = _parse_positions(positions)
    consensus, onchain = _price_map(prices), _price_map(onchain_prices)
    priced = []
    for position in parsed:
        px = consensus.get(position.collateral_asset, _MISSING)
        if px is _MISSING or px is None:
            reason = "no_oracle_quorum" if px is _MISSING else "invalid_oracle_price"
            rejections.append({"position_id": position.position_id, "reason": reason})
        else:
            priced.append((position, px))

    rows = []
    for position, px in priced:
        collateral_usd = position.collateral_qty * px
        denominator = position.collateral_qty * position.lltv
        liq_price = position.debt_usd / denominator if position.debt_usd > 0 and denominator > 0 else None
        first = next((s for s in cfg.shock_grid
                      if _liquidatable(position, position.collateral_qty * px * (ONE + s))), None)
        chain_px = onchain.get(position.collateral_asset)
        chain_liq = None if chain_px is None else _liquidatable(position, position.collateral_qty * chain_px)
        now = _liquidatable(position, collateral_usd)
        rows.append({
            "position_id": position.position_id, "protocol": position.protocol,
            "collateral_asset": position.collateral_asset, "debt_asset": position.debt_asset,
            "oracle_px": px, "collateral_qty": position.collateral_qty, "collateral_usd": collateral_usd,
            "debt_usd": position.debt_usd, "lltv": position.lltv, "liquidation_bonus_bp": position.bonus_bp,
            "close_factor": position.close_factor, "health_factor": _health(position, collateral_usd),
            "liq_price": liq_price, "distance_to_liq_bp": None if liq_price is None else _bp(liq_price - px, px),
            "liquidatable_now": now, "first_liquidating_shock": first, "onchain_px": chain_px,
            "liquidatable_onchain": chain_liq, "oev_unlock": bool(now and chain_liq is False),
        })
    rows.sort(key=lambda item: item["position_id"])

    ladder, previous = [], set()
    for shock in cfg.shock_grid:
        total = _empty_totals()
        by_protocol = {protocol: _empty_totals() for protocol in PROTOCOLS}
        current = set()
        for position, px in priced:
            collateral_usd = position.collateral_qty * px * (ONE + shock)
            if not _liquidatable(position, collateral_usd):
                continue
            current.add(position.position_id)
            repay = _repay(position, collateral_usd)
            bonus = repay * position.bonus_bp / BP
            for bucket in (total, by_protocol[position.protocol]):
                bucket["cumulative_count"] += 1
                bucket["new_count"] += position.position_id not in previous
                bucket["debt_at_risk_usd"] += position.debt_usd
                bucket["liquidatable_debt_usd"] += repay
                bucket["seizable_collateral_usd"] += repay + bonus
                bucket["gross_bonus_usd"] += bonus
        ladder.append({"shock": shock, **total, "by_protocol": by_protocol})
        previous = current
    rejections.sort(key=lambda item: (str(item["position_id"]), item["reason"]))
    return {"positions": rows, "ladder": ladder, "rejections": rejections, "_priced": priced}


def simulate_liquidation_cliffs(positions: Iterable, prices: Mapping, *, cfg: OEVConfig | None = None,
                                onchain_prices: Mapping | None = None) -> dict:
    """Pure: health factors, liquidation prices and the shock ladder for public/synthetic positions.

    ``prices`` maps collateral asset to its consensus price; ``onchain_prices`` (optional) to the
    on-chain oracle median, which marks positions the next oracle push would unlock.
    """
    cfg = OEVConfig() if cfg is None else cfg
    with localcontext(CALCULATION_CONTEXT):
        result = _cliffs(list(positions), prices, onchain_prices, cfg)
    result.pop("_priced")
    return result


_SCORE_KEYS = (
    "collateral_asset", "debt_asset", "shock", "oracle_px", "health_factor", "liquidatable", "repay_usd",
    "gross_bonus_usd", "flash_fee_usd", "dex_slippage_usd", "gas_usd", "pre_bid_net_usd", "max_bid_usd",
    "priority_bid_usd", "bid_limited_by", "net_profit_after_bid_usd", "win_prob", "revert_gas_usd",
    "expected_ev_usd", "competitor_bid_usd", "outbid_by_competitors", "oev_window_ms",
    "redstone_vs_apex_latency_edge_ms",
)


def _score(position: _Position, px: Decimal, cfg: OEVConfig, *, shock: Decimal,
           daily_remaining: Decimal | None, oracle_lag_ms: int | None) -> dict:
    shocked = px * (ONE + shock)
    collateral_usd = position.collateral_qty * shocked
    liquidatable = _liquidatable(position, collateral_usd)
    repay = _repay(position, collateral_usd, cfg.max_repay_usd)
    gross = repay * position.bonus_bp / BP
    flash = repay * cfg.flash_fee_bp / BP
    slippage = repay * cfg.slippage_bp / BP
    pre_bid = gross - flash - slippage - cfg.gas_usd
    reasons = []
    if pre_bid > 0:
        share_bid = pre_bid * cfg.max_bid_share
        max_bid, limited_by = ((cfg.max_bid_usd_cap, "per_tx_cap") if share_bid > cfg.max_bid_usd_cap
                               else (share_bid, "share"))
    else:
        max_bid, limited_by = ZERO, "no_net"
    bid = max_bid
    if daily_remaining is not None and max_bid > 0:
        if daily_remaining <= 0:
            bid, limited_by = ZERO, "daily_cap"
            reasons.append("daily_bid_cap_exhausted")
        elif max_bid > daily_remaining:
            bid, limited_by = daily_remaining, "daily_cap"
    net_after = pre_bid - bid
    expected = cfg.win_prob * net_after - (ONE - cfg.win_prob) * cfg.revert_gas_usd
    if not liquidatable:
        reasons.append("not_liquidatable")
    if pre_bid <= 0:
        reasons.append("non_positive_pre_bid_net")
    if expected <= cfg.min_net_profit_usd:
        reasons.append("ev_at_or_below_min_profit")
    competitor_bid = gross * cfg.competitor_bid_share
    return {
        "position_id": position.position_id, "protocol": position.protocol,
        "collateral_asset": position.collateral_asset, "debt_asset": position.debt_asset, "shock": shock,
        "oracle_px": shocked, "health_factor": _health(position, collateral_usd), "liquidatable": liquidatable,
        "repay_usd": repay, "gross_bonus_usd": gross, "flash_fee_usd": flash, "dex_slippage_usd": slippage,
        "gas_usd": cfg.gas_usd, "pre_bid_net_usd": pre_bid, "max_bid_usd": max_bid, "priority_bid_usd": bid,
        "bid_limited_by": limited_by, "net_profit_after_bid_usd": net_after, "win_prob": cfg.win_prob,
        "revert_gas_usd": cfg.revert_gas_usd, "expected_ev_usd": expected, "competitor_bid_usd": competitor_bid,
        "outbid_by_competitors": competitor_bid > bid, "oev_window_ms": oracle_lag_ms,
        "redstone_vs_apex_latency_edge_ms": cfg.redstone_auction_latency_ms - cfg.apex_pipeline_latency_ms,
        "viable": not reasons, "not_viable_reasons": sorted(reasons),
    }


def score_oev_auction(position, oracle_px, *, cfg: OEVConfig | None = None, shock=ZERO,
                      daily_bid_remaining_usd=None, oracle_lag_ms: int | None = None) -> dict:
    """Pure: OEV auction economics for one position at ``oracle_px * (1 + shock)``.

    Malformed inputs never raise: they return a row with ``viable=False`` and the reason.
    """
    cfg = OEVConfig() if cfg is None else cfg
    position_id = _field(position, "position_id", None) if isinstance(position, (Mapping, LendingPosition)) else None
    try:
        parsed = _parse_position(position)
        px = _price(oracle_px)
        shock = _number(shock)
        if not -ONE < shock < ONE:
            raise _Reject("invalid_shock")
        remaining = None if daily_bid_remaining_usd is None else _number(daily_bid_remaining_usd)
        if oracle_lag_ms is not None and (isinstance(oracle_lag_ms, bool) or not isinstance(oracle_lag_ms, int)):
            raise _Reject("malformed_oracle_lag")
    except _Reject as exc:
        row = {"position_id": position_id if isinstance(position_id, str) else None, "protocol": None}
        row.update(dict.fromkeys(_SCORE_KEYS))
        row.update({"viable": False, "not_viable_reasons": [exc.reason]})
        return row
    with localcontext(CALCULATION_CONTEXT):
        return _score(parsed, px, cfg, shock=shock, daily_remaining=remaining, oracle_lag_ms=oracle_lag_ms)


def _opportunities(priced: list, rows: dict, cfg: OEVConfig, spent: Decimal) -> tuple[list, Decimal]:
    candidates = []
    for position, px in priced:
        if not _liquidatable(position, position.collateral_qty * px):
            continue
        lag = rows[position.collateral_asset]["oracle_lag_ms"] if position.collateral_asset in rows else None
        ranked = _score(position, px, cfg, shock=ZERO, daily_remaining=None, oracle_lag_ms=lag)
        candidates.append((ranked["expected_ev_usd"], position, px, lag))
    candidates.sort(key=lambda item: (-item[0], item[1].position_id))
    remaining, final = cfg.daily_bid_cap_usd - spent, []
    for _, position, px, lag in candidates:
        row = _score(position, px, cfg, shock=ZERO, daily_remaining=max(remaining, ZERO), oracle_lag_ms=lag)
        if row["viable"]:
            remaining -= row["priority_bid_usd"]
            spent += row["priority_bid_usd"]
        final.append(row)
    final.sort(key=lambda item: (-item["expected_ev_usd"], item["position_id"]))
    return final, spent


# --- component 3: snapshot, series and causality hook --------------------------------------------


def _json_default(value):
    if isinstance(value, Decimal):
        return "0" if value.is_zero() else str(value)
    raise TypeError(f"cannot encode {type(value).__name__}")


def _canonical(value) -> str:
    return json.dumps(value, default=_json_default, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _clean_errors(errors: Iterable) -> list:
    out = []
    for error in errors:
        if (isinstance(error, Mapping) and isinstance(error.get("source"), str)
                and isinstance(error.get("reason"), str)):
            item = {"source": error["source"], "reason": error["reason"]}
            if isinstance(error.get("ref"), str):
                item["ref"] = error["ref"]
            out.append(item)
        else:
            out.append({"source": "errors", "reason": "malformed_error_record"})
    return out


def _stamp(snapshot: dict) -> dict:
    body = _canonical(snapshot)
    result = json.loads(body)
    result["snapshot_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return result


def verify_snapshot(snapshot: Mapping) -> bool:
    """True when ``snapshot_sha256`` matches the canonical JSON of everything else."""
    if not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("snapshot_sha256"), str):
        return False
    body = {key: value for key, value in snapshot.items() if key != "snapshot_sha256"}
    try:
        return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest() == snapshot["snapshot_sha256"]
    except (TypeError, ValueError):
        return False


def build_oev_snapshot(quotes: Iterable, positions: Iterable, now_ms: int, cfg: OEVConfig | None = None, *,
                       daily_bid_spent_usd=ZERO, errors: Iterable = ()) -> dict:
    """Pure: one hash-stamped ``apex.oev_oracle.v1`` snapshot (JSON-ready, Decimals as strings).

    ``daily_bid_spent_usd`` is what earlier cycles of the same UTC day already reserved; viable
    opportunities reserve their full bid (worst case: every bid wins). ``errors`` carries fetch
    failures from the caller's I/O layer.
    """
    cfg = OEVConfig() if cfg is None else cfg
    now_ms = _check_now(now_ms)
    try:
        spent = _number(daily_bid_spent_usd)
    except _Reject as exc:
        raise ValueError(f"daily_bid_spent_usd: {exc.reason}") from None
    if spent < 0:
        raise ValueError("daily_bid_spent_usd must be non-negative")
    error_rows = _clean_errors(errors)
    with localcontext(CALCULATION_CONTEXT):
        rows, quote_errors = _all_quorums(list(quotes), now_ms, cfg)
        error_rows.extend(quote_errors)
        prices = {asset: row["consensus_px"] for asset, row in rows.items() if row["status"] == "QUORUM"}
        onchain = {asset: row["onchain_mid_px"] for asset, row in rows.items()
                   if row["status"] == "QUORUM" and row["onchain_mid_px"] is not None}
        cliffs = _cliffs(list(positions), prices, onchain, cfg)
        priced = cliffs.pop("_priced")
        for rejection in cliffs["rejections"]:
            item = {"source": "position", "reason": rejection["reason"]}
            if isinstance(rejection["position_id"], str):
                item["ref"] = rejection["position_id"]
            error_rows.append(item)
        opportunities, spent_after = _opportunities(priced, rows, cfg, spent)
        quorum = [rows[asset] for asset in sorted(rows)]
        severities = [row["severity"] for row in quorum]
        status = max(severities, key=_SEVERITY_RANK.__getitem__) if severities else "CRIT"
        dispersions = [row["dispersion_bp"] for row in quorum if row["dispersion_bp"] is not None]
        viable = [row for row in opportunities if row["viable"]]
        cliff = next((row for row in cliffs["ladder"] if row["shock"] == CLIFF_20PCT), None)
        current = cliffs["ladder"][0]
        summary = {
            "status": status,
            "assets_monitored": len(quorum),
            "crit_assets": [row["asset"] for row in quorum if row["severity"] == "CRIT"],
            "warn_assets": [row["asset"] for row in quorum if row["severity"] == "WARN"],
            "max_dispersion_bp": max(dispersions) if dispersions else None,
            "positions_monitored": len(priced),
            "liquidatable_now_usd": current["liquidatable_debt_usd"],
            "debt_at_risk_now_usd": current["debt_at_risk_usd"],
            "cliff_20pct_bonus_usd": None if cliff is None else cliff["gross_bonus_usd"],
            "oev_unlock_positions": sum(1 for row in cliffs["positions"] if row["oev_unlock"]),
            "top_oev_ev_usd": max(row["expected_ev_usd"] for row in viable) if viable else ZERO,
            "viable_opportunities": len(viable),
            "daily_bid_cap_usd": cfg.daily_bid_cap_usd,
            "daily_bid_spent_usd": spent_after,
        }
        snapshot = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "generated_ms": now_ms,
            "config": cfg.as_dict(),
            "oracle_quorum": quorum,
            "liquidation_cliffs": cliffs,
            "oev_opportunities": opportunities,
            "summary": summary,
            "errors": sorted(error_rows, key=lambda item: (item["source"], item["reason"], item.get("ref", ""))),
        }
        return _stamp(snapshot)


def _refusal(reason: str) -> dict:
    return _stamp({"schema": SCHEMA, "generated_ms": None, "refused": reason})


def _frame(frame) -> tuple[int, list, list]:
    if not isinstance(frame, Mapping):
        raise _Reject("malformed_frame")
    now_ms = frame.get("now_ms")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise _Reject("malformed_frame_clock")
    quotes, positions = frame.get("quotes", []), frame.get("positions", [])
    if not isinstance(quotes, (list, tuple)) or not isinstance(positions, (list, tuple)):
        raise _Reject("malformed_frame")
    return now_ms, list(quotes), list(positions)


def evaluate_oev_series(frames: Iterable, cfg: OEVConfig | None = None) -> list[dict]:
    """Causal replay: snapshot i depends only on frames [0, i].

    A frame is ``{"now_ms": int, "quotes": [...], "positions": [...]}``. State carried forward is the
    last accepted ``now_ms`` (a frame that does not strictly advance it is refused) and the UTC-day
    bid budget already reserved (reset when ``now_ms // 86_400_000`` changes).
    """
    cfg = OEVConfig() if cfg is None else cfg
    snapshots, last_now, day, spent = [], None, None, ZERO
    for frame in frames:
        try:
            now_ms, quotes, positions = _frame(frame)
            if last_now is not None and now_ms <= last_now:
                raise _Reject("non_monotonic_frame")
            frame_day = now_ms // DAY_MS
            budget = spent if frame_day == day else ZERO
            snapshot = build_oev_snapshot(quotes, positions, now_ms, cfg, daily_bid_spent_usd=budget)
        except _Reject as exc:
            snapshots.append(_refusal(exc.reason))
            continue
        except (ValueError, TypeError, ArithmeticError):
            snapshots.append(_refusal("frame_evaluation_error"))
            continue
        last_now, day = now_ms, frame_day
        spent = Decimal(snapshot["summary"]["daily_bid_spent_usd"])
        snapshots.append(snapshot)
    return snapshots


def oev_digest_series(frames: Sequence, cfg: OEVConfig | None = None) -> list[int]:
    """One integer per frame (the snapshot hash) for ``apex.replay_harness.prove_causality``."""
    return [int(snapshot["snapshot_sha256"], 16) for snapshot in evaluate_oev_series(frames, cfg)]


# --- offline sample (synthetic, deterministic, zero network) -------------------------------------

SAMPLE_NOW_MS = 1_795_651_200_000  # 2026-11-26T00:00:00Z

_SAMPLE_QUOTES = (
    # HYPE: the push oracle trails the fast feeds by 10.8 s and prints 117 bp rich (OEV window, CRIT).
    ("HYPE", "hyperliquid_oracle", "38.00", 1_500, "0"), ("HYPE", "hyperliquid_mark", "38.02", 800, "0"),
    ("HYPE", "pyth_hermes", "37.98", 300, "4"), ("HYPE", "redstone_ref", "38.45", 11_000, "0"),
    ("HYPE", "cex_binance", "37.99", 200, "0"), ("HYPE", "cex_bybit", "38.01", 250, "0"),
    # BTC: tight and fresh (OK).
    ("BTC", "hyperliquid_oracle", "97000", 2_000, "0"), ("BTC", "hyperliquid_mark", "97010", 900, "0"),
    ("BTC", "pyth_hermes", "96995", 400, "2"), ("BTC", "cex_binance", "97005", 300, "0"),
    ("BTC", "cex_okx", "97002", 350, "0"),
    # ETH: one CEX feed is 40 s old (WARN).
    ("ETH", "hyperliquid_oracle", "3600.0", 1_800, "0"), ("ETH", "pyth_hermes", "3601.2", 500, "3"),
    ("ETH", "cex_binance", "3600.5", 300, "0"), ("ETH", "cex_bybit", "3599.0", 40_000, "0"),
    # HIP-3 builder market: oracle and mark only.
    ("xyz:XYZ100", "hip3_oracle", "21000", 2_500, "0"), ("xyz:XYZ100", "hip3_mark", "21030", 1_000, "0"),
    # SOL: one NaN print and one future-dated print leave no quorum (CRIT, fail closed).
    ("SOL", "cex_binance", "NaN", 200, "0"), ("SOL", "hyperliquid_oracle", "150", -5_000, "0"),
)

_SAMPLE_POSITIONS = (
    ("syn-morpho-hype-001", "morpho", "HYPE", "USDC", "10000", "300000", "0.77", "741.1386", "1"),
    ("syn-hyperlend-hype-002", "hyperlend", "HYPE", "USDT0", "2000", "61000", "0.80", "500", "0.50"),
    ("syn-felix-hype-003", "felix", "HYPE", "feUSD", "1000", "30000", "0.909", "500", "1"),
    ("syn-morpho-btc-004", "morpho", "BTC", "USDC", "10", "700000", "0.86", "438.4134", "1"),
    ("syn-hyperlend-eth-005", "hyperlend", "ETH", "USDC", "100", "260000", "0.825", "500", "0.50"),
    ("syn-morpho-khype-006", "morpho", "kHYPE", "WHYPE", "5000", "150000", "0.86", "438.4134", "1"),
    ("syn-morpho-hype-007", "morpho", "HYPE", "USDC", "50000", "900000", "0.625", "1267.6056", "1"),
)


def sample_quotes(now_ms: int = SAMPLE_NOW_MS) -> list[dict]:
    """Synthetic quotes ``age`` ms before ``now_ms`` (a negative age is a future-dated quote)."""
    now_ms = _check_now(now_ms)
    return [{"asset": asset, "source": source, "price": price, "ts_ms": now_ms - age, "confidence_bp": conf}
            for asset, source, price, age, conf in _SAMPLE_QUOTES]


def sample_positions() -> list[dict]:
    """Synthetic, anonymized positions; no customer identity and no on-chain address."""
    keys = ("position_id", "protocol", "collateral_asset", "debt_asset", "collateral_qty", "debt_usd", "lltv",
            "liquidation_bonus_bp", "close_factor")
    return [dict(zip(keys, row)) for row in _SAMPLE_POSITIONS]


# --- optional read-only CLI (the only network and wall-clock code) -------------------------------


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _post(url: str, *, payload: dict, timeout: int):
    from urllib.request import Request, urlopen  # read-only public info endpoint; CLI only

    request = Request(url, data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(request, timeout=timeout) as response:
        return json.load(response, parse_float=Decimal)


def _capture(errors: list, source: str, read):
    try:
        return read()
    except Exception as exc:  # isolate every transport or payload failure into errors[]
        errors.append({"source": source, "reason": type(exc).__name__})
        return None


def fetch_hyperliquid_quotes(*, post=_post, clock=_wall_ms, assets: Sequence[str] = DEFAULT_ASSETS,
                             dexes: Sequence[str] = HIP3_DEXES) -> tuple[list, list]:
    """Read public ``metaAndAssetCtxs`` (core plus HIP-3 DEXes) into quotes stamped at receipt.

    Hyperliquid contexts carry no publish time, so each quote takes the receipt clock of its reply;
    the caller must read ``now_ms`` from the same clock after all fetches.
    """
    quotes, errors = [], []

    def contexts(dex=None):
        payload = {"type": "metaAndAssetCtxs", **({"dex": dex} if dex else {})}
        reply = post(HL_INFO, payload=payload, timeout=TIMEOUT_SECONDS)
        received = clock()
        if not isinstance(reply, list) or len(reply) != 2:
            raise ValueError("expected Hyperliquid meta and asset contexts")
        universe, ctxs = reply[0]["universe"], reply[1]
        if not isinstance(universe, list) or not isinstance(ctxs, list) or len(universe) != len(ctxs):
            raise ValueError("Hyperliquid universe/context size mismatch")
        rows = [(market.get("name"), ctx) for market, ctx in zip(universe, ctxs)
                if isinstance(market, dict) and isinstance(ctx, dict) and market.get("isDelisted") is not True]
        return received, rows

    def add(name, ctx, received, oracle_source, mark_source):
        for field_name, source in (("oraclePx", oracle_source), ("markPx", mark_source)):
            if field_name in ctx:
                quotes.append({"asset": name, "source": source, "price": ctx[field_name], "ts_ms": received})

    core = _capture(errors, "hyperliquid", contexts)
    if core is not None:
        received, rows = core
        wanted = set(assets)
        for name, ctx in rows:
            if name in wanted:
                add(name, ctx, received, "hyperliquid_oracle", "hyperliquid_mark")
    for dex in dexes:
        got = _capture(errors, f"hip3:{dex}", lambda dex=dex: contexts(dex))
        if got is None:
            continue
        received, rows = got
        for name, ctx in rows:
            try:
                live = _number(ctx.get("openInterest", "0")) > 0
            except _Reject:
                errors.append({"source": f"hip3:{dex}", "reason": "malformed_open_interest"})
                continue
            if live and isinstance(name, str):
                add(name, ctx, received, "hip3_oracle", "hip3_mark")
    return quotes, errors


def load_positions_json(path: Path) -> tuple[list, list]:
    """Read a JSON list (or {"positions": [...]}) of public/synthetic positions; failures go to errors."""
    errors = []
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), parse_float=Decimal, parse_constant=Decimal)
    except (OSError, ValueError) as exc:
        return [], [{"source": "positions_json", "reason": type(exc).__name__}]
    if isinstance(data, Mapping):
        data = data.get("positions")
    if not isinstance(data, list):
        return [], [{"source": "positions_json", "reason": "expected_list_of_positions"}]
    return data, errors


def _write_atomic(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
            temporary = Path(file.name)
            file.write(body.encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _csv(text: str) -> tuple:
    return tuple(item.strip() for item in text.split(",") if item.strip())


def main(argv=None, *, post=_post, clock=_wall_ms) -> int:
    parser = argparse.ArgumentParser(prog="python -m apex.oev_oracle_engine",
                                     description="Paper-only OEV oracle radar snapshot (apex.oev_oracle.v1).")
    parser.add_argument("--out", type=Path, help="write the snapshot atomically here (e.g. state/oev_oracle.json)")
    parser.add_argument("--offline-sample", action="store_true", help="built-in synthetic inputs, zero network")
    parser.add_argument("--positions-json", type=Path, help="public/synthetic positions (JSON list)")
    parser.add_argument("--now-ms", type=int, help="evaluation clock for --offline-sample (default: fixed sample)")
    parser.add_argument("--assets", default=",".join(DEFAULT_ASSETS), help="core Hyperliquid assets to watch")
    parser.add_argument("--hip3-dexes", default=",".join(HIP3_DEXES), help="HIP-3 DEXes to read ('' for none)")
    args = parser.parse_args(argv)
    errors: list = []
    if args.offline_sample:
        now_ms = SAMPLE_NOW_MS if args.now_ms is None else args.now_ms
        if now_ms < 0:
            parser.error("--now-ms must be non-negative")
        quotes, positions = sample_quotes(now_ms), sample_positions()
    else:
        if args.now_ms is not None:
            parser.error("--now-ms is only valid with --offline-sample (live quotes use the receipt clock)")
        quotes, errors = fetch_hyperliquid_quotes(post=post, clock=clock, assets=_csv(args.assets),
                                                  dexes=_csv(args.hip3_dexes))
        positions, now_ms = [], clock()
    if args.positions_json is not None:
        positions, load_errors = load_positions_json(args.positions_json)
        errors.extend(load_errors)
    snapshot = build_oev_snapshot(quotes, positions, now_ms, errors=errors)
    if args.out is not None:
        _write_atomic(args.out, _canonical(snapshot) + "\n")
    print(_canonical({"out": None if args.out is None else str(args.out),
                      "snapshot_sha256": snapshot["snapshot_sha256"], "summary": snapshot["summary"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
