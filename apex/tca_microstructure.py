"""Offline transaction-cost attribution and displayed-depth analytics.

Fill bps use the requested decision and arrival benchmarks. USD legs use
the signed price differences times quantity, so total USD measures the
realized decision-price shortfall including fees. Because the spread leg
uses arrival mid in bps, the sum of the bps legs uses mixed denominators.
All divisions use a fixed 50-digit Decimal context. Report decimals are
serialized as strings so a JSON round trip preserves their values.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Context, Decimal, DecimalException, Inexact, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.tca_report.v1"

DEFAULT_CLIPS_USD = tuple(map(Decimal, (10_000, 50_000, 250_000, 1_000_000)))
MARKOUT_HORIZONS_S = (1, 5, 30, 60, 300)
_VENUES = ("hyperliquid", "intafaced", "binance", "okx", "bybit", "internal_cross")
_ZERO = Decimal(0)
_BP = Decimal(10_000)
_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)
_IMPACT_QUANTUM = Decimal("0.000001")
_MAX_EPOCH_MS = 2**63 - 1


@dataclass(frozen=True)
class ExecutionFill:
    fill_id: str
    order_id: str
    venue: str
    symbol: str
    sleeve: str
    side: str
    qty: Decimal
    exec_px: Decimal
    arrival_mid_px: Decimal
    decision_mid_px: Decimal
    fee_usd: Decimal
    is_maker: bool
    exec_ts_ms: int
    decision_ts_ms: int
    markout_mids_by_horizon_s: Mapping[int, Decimal] | None = None
    is_internal_cross: bool = False


@dataclass(frozen=True)
class L2Book:
    venue: str
    symbol: str
    bids: Sequence[tuple[Decimal, Decimal]]
    asks: Sequence[tuple[Decimal, Decimal]]
    ts_ms: int


@dataclass(frozen=True)
class TCAConfig:
    clips_usd: Sequence[Decimal] = DEFAULT_CLIPS_USD
    max_book_age_ms: int = 5_000
    venue_fee_bp: Mapping[str, Decimal] = field(default_factory=dict)


def _decimal(value: object, name: str, *, positive: bool = False) -> Decimal:
    # Require exact inputs. Decimal strings also support JSON-fed fixtures.
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"{name} must be a finite decimal")
    try:
        number = Decimal(value)
    except DecimalException:
        raise ValueError(f"{name} must be a finite decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite decimal")
    if number.is_zero():
        number = _ZERO
    elif abs(number.adjusted()) > 1_000:
        raise ValueError(f"{name} exceeds supported decimal magnitude")
    if positive and number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _timestamp(value: int, name: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_EPOCH_MS:
        raise ValueError(f"{name} must be a nonnegative 64-bit integer")
    return value


def _label(value: str, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}", value):
        raise ValueError(f"{name} must be a valid report label")
    return value


def _clips(values: Sequence[Decimal]) -> list[Decimal]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)) or not values:
        raise ValueError("clips_usd must be a nonempty sequence")
    return sorted({_decimal(value, "clip_usd", positive=True) for value in values})


def analyze_execution_tca(fill: ExecutionFill, *, now_ms: int) -> dict:
    """Decompose one fill using marks sampled at their stated horizons."""
    _timestamp(now_ms, "now_ms")
    if not isinstance(fill, ExecutionFill):
        raise ValueError("expected an ExecutionFill")
    for value in (fill.fill_id, fill.order_id):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("fill_id and order_id must be nonempty strings")
    _label(fill.venue, "venue")
    _label(fill.symbol, "symbol")
    _label(fill.sleeve, "sleeve")
    if not isinstance(fill.side, str) or fill.side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    if type(fill.is_maker) is not bool or type(fill.is_internal_cross) is not bool:
        raise ValueError("fill flags must be boolean")
    if fill.venue == "internal_cross" and not fill.is_internal_cross:
        raise ValueError("internal_cross venue requires an internal fill")
    if not _timestamp(fill.decision_ts_ms, "decision_ts_ms") <= _timestamp(fill.exec_ts_ms, "exec_ts_ms") <= now_ms:
        raise ValueError("timestamps must satisfy decision_ts_ms <= exec_ts_ms <= now_ms")

    qty = _decimal(fill.qty, "qty", positive=True)
    execution = _decimal(fill.exec_px, "exec_px", positive=True)
    arrival = _decimal(fill.arrival_mid_px, "arrival_mid_px", positive=True)
    decision = _decimal(fill.decision_mid_px, "decision_mid_px", positive=True)
    fee = _decimal(fill.fee_usd, "fee_usd")
    markout_mids = fill.markout_mids_by_horizon_s
    if markout_mids is None:
        markout_mids = {}
    if not isinstance(markout_mids, Mapping):
        raise ValueError("markout mids must be a mapping by horizon")
    if any(type(h) is not int or h not in MARKOUT_HORIZONS_S for h in markout_mids):
        raise ValueError("unsupported markout horizon")

    sign = 1 if fill.side == "buy" else -1
    try:
        with localcontext(_CONTEXT) as ctx:
            # Money legs are finite decimal operations. Fail closed if input
            # precision would round them before computing the bps ratios.
            ctx.traps[Inexact] = True
            notional = qty * decision
            delay_delta = sign * (arrival - decision)
            spread_delta = sign * (execution - arrival)
            delay_usd = qty * delay_delta
            spread_usd = qty * spread_delta
            total_usd = delay_usd + spread_usd + fee
            ctx.traps[Inexact] = False
            delay_bp = delay_delta / decision * _BP
            spread_bp = spread_delta / arrival * _BP
            fee_bp = fee / notional * _BP
            curve = {}
            for horizon, value in sorted(markout_mids.items()):
                if now_ms >= fill.exec_ts_ms + horizon * 1000:
                    mid = _decimal(value, "markout mid", positive=True)
                    pnl = sign * (mid - execution) / execution * _BP
                    adverse = -pnl
                    curve[horizon] = {
                        "markout_pnl_bp": pnl,
                        "adverse_selection_bp": adverse,
                        "realized_spread_bp": -spread_bp - adverse,
                    }
            return {
                "notional_usd": notional,
                "delay_cost_bp": delay_bp,
                "spread_impact_bp": spread_bp,
                "fee_bp": fee_bp,
                "total_is_bp": delay_bp + spread_bp + fee_bp,
                "delay_usd": delay_usd,
                "spread_impact_usd": spread_usd,
                "fee_usd": fee,
                "total_is_usd": total_usd,
                "markout_curve": curve,
            }
    except DecimalException:
        raise ValueError("fill exceeds supported decimal precision") from None


def _levels(levels: Sequence, *, descending: bool) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)) or not levels:
        raise ValueError("book must have bids and asks")
    parsed = []
    for level in levels:
        if not isinstance(level, (tuple, list)) or len(level) != 2:
            raise ValueError("book levels must be price and size pairs")
        price, size = level
        parsed.append((_decimal(price, "level price", positive=True),
                       _decimal(size, "level size", positive=True)))
    return sorted(parsed, reverse=descending)


def _book_key(book: L2Book, now_ms: int) -> tuple[str, str]:
    if not isinstance(book, L2Book):
        raise ValueError("expected an L2Book")
    if _timestamp(book.ts_ms, "ts_ms") > now_ms:
        raise ValueError("future book timestamp")
    return _label(book.symbol, "symbol"), _label(book.venue, "venue")


def estimate_l2_slippage_ladder(
    book: L2Book, *, now_ms: int, clips_usd: Sequence[Decimal] = DEFAULT_CLIPS_USD,
    max_book_age_ms: int = 5_000,
) -> list[dict]:
    """Walk quantity sized at the book mid to compare like-sized risk clips.

    With a single reference mid, effective half-spread and VWAP slippage
    versus mid are the same. The quoted half-spread measures the touch.
    Shortfall is unfilled mid notional.
    """
    _timestamp(now_ms, "now_ms")
    _book_key(book, now_ms)
    if now_ms - book.ts_ms > _timestamp(max_book_age_ms, "max_book_age_ms"):
        raise ValueError("stale book")
    bids, asks = _levels(book.bids, descending=True), _levels(book.asks, descending=False)
    bid, ask = bids[0][0], asks[0][0]
    if bid >= ask:
        raise ValueError("crossed or locked book")

    try:
        with localcontext(_CONTEXT) as ctx:
            ctx.traps[Inexact] = True
            mid = (bid + ask) / 2
            rows = []
            for clip in _clips(clips_usd):
                for side, sign, levels in (("buy", 1, asks), ("sell", -1, bids)):
                    ctx.traps[Inexact] = True
                    remaining = clip
                    weighted_px = _ZERO
                    for price, qty in levels:
                        take = min(remaining, qty * mid)
                        weighted_px += take * price
                        remaining -= take
                        if remaining == 0:
                            break
                    filled = clip - remaining
                    ctx.traps[Inexact] = False
                    vwap = weighted_px / filled
                    slippage = sign * (vwap - mid) / mid * _BP
                    rows.append({
                        "venue": book.venue,
                        "symbol": book.symbol,
                        "clip_usd": clip,
                        "side": side,
                        "mid_px": mid,
                        "vwap_px": vwap,
                        "quoted_half_spread_bp": sign * (levels[0][0] - mid) / mid * _BP,
                        "effective_half_spread_bp": slippage,
                        "slippage_vs_mid_bp": slippage,
                        "depth_sufficient": remaining == 0,
                        "shortfall_usd": remaining,
                    })
            return rows
    except DecimalException:
        raise ValueError("book exceeds supported decimal precision") from None


def estimate_sqrt_impact(
    order_notional_usd: Decimal, *, adv_usd: Decimal, daily_vol_bp: Decimal,
    y_coeff: Decimal = Decimal(1), half_spread_bp: Decimal = _ZERO,
    fee_bp: Decimal = _ZERO, twap_impact_multiplier: Decimal = Decimal("0.5"),
    maker_fee_bp: Decimal = _ZERO, adverse_selection_probability: Decimal = _ZERO,
    adverse_selection_bp: Decimal = _ZERO, internal_cross_fee_bp: Decimal = _ZERO,
) -> dict[str, Decimal]:
    """Estimate mode costs in bps, conditional on execution.

    TWAP applies the supplied impact multiplier. Maker captures half-spread
    and pays expected adverse selection (probability times loss). The internal
    cross is at mid, with an optional fee. Maker fill probability and TWAP
    timing risk are outside this cost model.
    """
    order = _decimal(order_notional_usd, "order_notional_usd", positive=True)
    adv = _decimal(adv_usd, "adv_usd", positive=True)
    vol = _decimal(daily_vol_bp, "daily_vol_bp")
    y = _decimal(y_coeff, "y_coeff")
    spread = _decimal(half_spread_bp, "half_spread_bp")
    multiplier = _decimal(twap_impact_multiplier, "twap_impact_multiplier")
    probability = _decimal(adverse_selection_probability, "adverse_selection_probability")
    adverse = _decimal(adverse_selection_bp, "adverse_selection_bp")
    fee = _decimal(fee_bp, "fee_bp")
    maker_fee = _decimal(maker_fee_bp, "maker_fee_bp")
    cross_fee = _decimal(internal_cross_fee_bp, "internal_cross_fee_bp")
    if min(vol, y, spread, adverse) < 0 or not (0 <= multiplier <= 1 and 0 <= probability <= 1):
        raise ValueError("impact inputs must be nonnegative and probabilities/multipliers in [0, 1]")
    try:
        with localcontext(_CONTEXT):
            impact = y * vol * (order / adv).sqrt()
            costs = {
                "impact_component_bp": impact,
                "IOC": impact + spread + fee,
                "TWAP": impact * multiplier + spread + fee,
                "POST_ONLY_MAKER": -spread + maker_fee + probability * adverse,
                "INTERNAL_CROSS": cross_fee,
            }
            return {mode: cost.quantize(_IMPACT_QUANTUM) for mode, cost in costs.items()}
    except DecimalException:
        raise ValueError("impact exceeds supported decimal precision") from None


def _sum_usd(values: Iterable[Decimal]) -> Decimal:
    """Preserve every decimal place when adding amounts of different scales."""
    amounts = [value for value in values if value]
    if not amounts:
        return _ZERO
    low = min(value.as_tuple().exponent for value in amounts)
    high = max(value.adjusted() for value in amounts)
    with localcontext(_CONTEXT) as ctx:
        ctx.prec = max(ctx.prec, high - low + 1 + len(str(len(amounts))))
        return sum(amounts, _ZERO)


def _scorecard(rows: list[dict]) -> dict:
    notional = _sum_usd(row["notional_usd"] for row in rows)
    maker_count = sum(row["is_maker"] for row in rows)
    weighted = {
        name: (sum(row[name] * row["notional_usd"] for row in rows) / notional if notional else None)
        for name in ("total_is_bp", "delay_cost_bp", "spread_impact_bp", "fee_bp")
    }
    curve = {}
    for horizon in MARKOUT_HORIZONS_S:
        observations = [
            (row["notional_usd"], row["markout_curve"][horizon])
            for row in rows if horizon in row["markout_curve"]
        ]
        if observations:
            coverage = _sum_usd(weight for weight, _ in observations)
            curve[horizon] = {
                "fill_count": len(observations),
                "notional_usd": coverage,
                **{
                    name: sum(weight * point[name] for weight, point in observations) / coverage
                    for name in ("markout_pnl_bp", "adverse_selection_bp", "realized_spread_bp")
                },
            }
    return {
        "fill_count": len(rows),
        "total_notional_usd": notional,
        "total_is_usd": _sum_usd(row["total_is_usd"] for row in rows),
        "maker_fill_ratio_pct": Decimal(100 * maker_count) / len(rows) if rows else None,
        **weighted,
        "markout_curve": curve,
    }


def _grade(cost: Decimal | None) -> str | None:
    """Heuristic grade with inclusive thresholds of 0, 5 and 15 bp."""
    if cost is None:
        return None
    return next((grade for limit, grade in ((0, "A"), (5, "B"), (15, "C")) if cost <= limit), "D")


def _cross_attribution(rows: list[dict]) -> dict:
    """Compare internal against external USD cost per decision dollar.

    Match symbol, side and sleeve within the as-of report. Unmatched
    internal flow contributes to share and is excluded from savings.
    """
    external = defaultdict(list)
    internal = defaultdict(list)
    for row in rows:
        group = internal if row["is_internal_cross"] else external
        key = row["symbol"], row["side"], row["sleeve"]
        group[key].append(row)

    savings_legs = []
    matched_notionals = []
    for key in sorted(internal.keys() & external.keys()):
        cross_notional = _sum_usd(row["notional_usd"] for row in internal[key])
        cross_cost = _sum_usd(row["total_is_usd"] for row in internal[key])
        venue_notional = _sum_usd(row["notional_usd"] for row in external[key])
        venue_cost = _sum_usd(row["total_is_usd"] for row in external[key])
        savings_legs.extend((cross_notional * venue_cost / venue_notional, cross_cost.copy_negate()))
        matched_notionals.append(cross_notional)
    savings = _sum_usd(savings_legs)
    matched = _sum_usd(matched_notionals)
    cross_volume = _sum_usd(row["notional_usd"] for group in internal.values() for row in group)
    volume = _sum_usd(row["notional_usd"] for row in rows)
    return {
        "internal_cross_share_pct": cross_volume / volume * 100 if volume else _ZERO,
        "internal_cross_savings_usd": savings,
        "internal_cross_savings_bp": savings / matched * _BP if matched else None,
        "internal_cross_benchmarked_notional_usd": matched,
    }


def _execution_rows(fills: Sequence[ExecutionFill], now_ms: int, rejected: Counter) -> list[dict]:
    candidates = defaultdict(list)
    for fill in fills:
        try:
            row = analyze_execution_tca(fill, now_ms=now_ms)
        except ValueError as exc:
            rejected["fill", str(exc)] += 1
            continue
        venue = "internal_cross" if fill.is_internal_cross else fill.venue
        candidates[venue, fill.symbol, fill.fill_id].append({
            **row, "venue": venue, "symbol": fill.symbol, "side": fill.side, "sleeve": fill.sleeve,
            "is_maker": fill.is_maker, "is_internal_cross": fill.is_internal_cross,
        })

    rows = []
    for _, matches in sorted(candidates.items()):
        if len(matches) == 1:
            rows.append(matches[0])
        else:
            rejected["fill", "duplicate fill identity"] += len(matches)
    return rows


def _pre_trade_ladders(
    books: Sequence[L2Book], now_ms: int, clips: list[Decimal], max_age: int,
    fees: Mapping[str, Decimal], rejected: Counter,
) -> dict:
    snapshots = defaultdict(list)
    for book in books:
        try:
            key = _book_key(book, now_ms)
        except ValueError as exc:
            rejected["book", str(exc)] += 1
            continue
        snapshots[key].append(book)

    by_clip = defaultdict(list)
    for _, group in sorted(snapshots.items()):
        latest = max(book.ts_ms for book in group)
        current = [book for book in group if book.ts_ms == latest]
        if len(current) != 1:
            rejected["book", "ambiguous latest book timestamp"] += len(current)
            continue
        book = current[0]
        try:
            ladder = estimate_l2_slippage_ladder(
                book, now_ms=now_ms, clips_usd=clips, max_book_age_ms=max_age,
            )
        except ValueError as exc:
            rejected["book", str(exc)] += 1
            continue
        fee = fees.get(book.venue, _ZERO)
        for row in ladder:
            by_clip[row["symbol"], row["clip_usd"], row["side"]].append({**row, "fee_bp": fee})

    result = defaultdict(list)
    for (symbol, clip, side), venues in sorted(by_clip.items()):
        reference_mid = median(row["mid_px"] for row in venues)
        sign = 1 if side == "buy" else -1
        for row in venues:
            row["total_expected_cost_bp"] = (
                sign * (row["vwap_px"] - reference_mid) / reference_mid * _BP + row["fee_bp"]
                if row["depth_sufficient"] else None
            )
        ranked = sorted(
            (row for row in venues if row["depth_sufficient"]),
            key=lambda row: (row["total_expected_cost_bp"], row["venue"]),
        )
        result[symbol].append({
            "clip_usd": clip,
            "side": side,
            "reference_mid_px": reference_mid,
            "venues": venues,
            "rankings": [
                {"venue": row["venue"], "total_expected_cost_bp": row["total_expected_cost_bp"]}
                for row in ranked
            ],
            "best_venue": ranked[0]["venue"] if ranked else None,
        })
    return dict(result)


def _json_ready(value):
    if isinstance(value, Decimal):
        if not value:
            return "0"
        parts = value.as_tuple()
        digits = parts.digits
        end = len(digits)
        while digits[end - 1] == 0:
            end -= 1
        canonical = Decimal((parts.sign, digits[:end], parts.exponent + len(digits) - end))
        return format(canonical, "f") if -50 <= canonical.adjusted() <= 50 else str(canonical)
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


def _canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def build_tca_report(
    fills: Sequence[ExecutionFill], books: Sequence[L2Book], now_ms: int, cfg: TCAConfig | None = None,
) -> dict:
    """Build a canonical, as-of report of accepted inputs and rejection counts.

    Bps and cross share are weighted by decision notional. Maker ratio is by
    fill count. Missing markouts are excluded from means and the maker-only
    toxicity signal. Venue rankings filter for full depth and compare VWAP
    with the median venue mid, adding supplied fees, which default to zero.
    Fill and order IDs stay out of JSON.
    """
    _timestamp(now_ms, "now_ms")
    if cfg is None:
        cfg = TCAConfig()
    if not isinstance(cfg, TCAConfig):
        raise ValueError("cfg must be a TCAConfig")
    clips = _clips(cfg.clips_usd)
    max_age = _timestamp(cfg.max_book_age_ms, "max_book_age_ms")
    if not isinstance(cfg.venue_fee_bp, Mapping):
        raise ValueError("venue_fee_bp must be a mapping")
    fees = {
        _label(venue, "venue"): _decimal(fee, "venue fee")
        for venue, fee in cfg.venue_fee_bp.items()
    }
    rejected = Counter()
    rows = _execution_rows(fills, now_ms, rejected)
    by_venue = {venue: [] for venue in _VENUES}
    by_sleeve = defaultdict(list)
    for row in rows:
        by_venue.setdefault(row["venue"], []).append(row)
        by_sleeve[row["sleeve"]].append(row)

    with localcontext(_CONTEXT):
        venue_scores = {venue: _scorecard(group) for venue, group in sorted(by_venue.items())}
        for score in venue_scores.values():
            score["best_exec_grade"] = _grade(score["total_is_bp"])
        summary = _scorecard(rows)
        summary["delay_bp"] = summary.pop("delay_cost_bp")
        summary["avg_markout_30s_bp"] = summary["markout_curve"].get(30, {}).get("markout_pnl_bp")
        maker_30s = [
            (row["notional_usd"], row["markout_curve"][30]["markout_pnl_bp"])
            for row in rows if row["is_maker"] and 30 in row["markout_curve"]
        ]
        summary["toxicity_alert"] = (
            sum(weight * pnl for weight, pnl in maker_30s) < -5 * sum(weight for weight, _ in maker_30s)
        )
        summary.update(_cross_attribution(rows))
        report = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms,
            "summary": summary,
            "by_venue": venue_scores,
            "by_sleeve": {sleeve: _scorecard(group) for sleeve, group in sorted(by_sleeve.items())},
            "pre_trade_ladders": _pre_trade_ladders(books, now_ms, clips, max_age, fees, rejected),
            "rejections": [
                {"kind": kind, "reason": reason, "count": count}
                for (kind, reason), count in sorted(rejected.items())
            ],
        }
    report = _json_ready(report)
    report["snapshot_sha256"] = sha256(_canonical_json(report)).hexdigest()
    return report


def tca_digest_series(fill_batches: Sequence[Mapping], cfg: TCAConfig | None = None) -> list[int]:
    """Return one replay-harness-compatible integer digest per incremental batch.

    Batches have nondecreasing integer now_ms and a sequence of fills (typed
    fills or field mappings). Fills accumulate. Marks mature at each watermark.
    Invalid envelopes emit a zero sentinel and leave the prior watermark intact.
    """
    digests = []
    fills = []
    watermark = -1
    for batch in fill_batches:
        if not isinstance(batch, Mapping):
            digests.append(0)
            continue
        asof, new_fills = batch.get("now_ms"), batch.get("fills")
        if (type(asof) is not int or not max(0, watermark) <= asof <= _MAX_EPOCH_MS
                or not isinstance(new_fills, (list, tuple))):
            digests.append(0)
            continue
        watermark = asof
        for fill in new_fills:
            if isinstance(fill, Mapping):
                try:
                    fill = ExecutionFill(**fill)
                except TypeError:
                    fill = None
            # A malformed event timestamp stays rejected at later watermarks.
            if isinstance(fill, ExecutionFill) and (type(fill.exec_ts_ms) is not int or fill.exec_ts_ms > asof):
                fill = None
            fills.append(fill)
        report = build_tca_report(fills, (), asof, cfg)
        digests.append(int(report["snapshot_sha256"], 16))
    return digests


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline sample TCA report")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    from apex.fsutil import write_durable

    asof = 1_000_000
    fill = ExecutionFill(
        "sample-fill", "sample-order", "hyperliquid", "BTC", "prop_mm", "buy",
        Decimal("2"), Decimal("50001"), Decimal("50000"), Decimal("49999"),
        Decimal("-0.25"), True, 500_000, 499_000, {30: Decimal("49966")},
    )
    books = [
        L2Book(venue, "BTC", [(Decimal(bid), Decimal(10))], [(Decimal(ask), Decimal(10))], asof)
        for venue, bid, ask in (("hyperliquid", 49999, 50001), ("intafaced", 49998, 50002))
    ]
    report = build_tca_report([fill], books, now_ms=asof)
    write_durable(args.out, _canonical_json(report) + b"\n", backup=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
