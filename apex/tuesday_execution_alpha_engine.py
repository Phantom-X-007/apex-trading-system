"""Offline Hyperliquid execution and funding carry research for Track 2.

Execution compares immediate IOC with an ALO quote on the same-side touch or
one or two venue ticks farther from the market. Depth is visible USD on the
execution side and volatility is recent realized bps. For maker clip Q, depth
D, volatility V and offset k, fill probability is D/(D+Q)/(1+k)/(1+V/20).
Savings vs immediate IOC are p * (fee difference + half spread + tick distance
- adverse selection) - (1-p) * chase slippage. These are model assumptions.
The split candidate crosses half immediately and applies this model to the
other half. Unfilled ALO clips incur the modeled chase cost.

Funding timestamps label settled UTC hours. A positive rate pays shorts.
The carry score is abs(EWMA) * sign persistence * 8760 less one modeled annual
round trip (two per-leg costs) and annual turnover drag. The continuous target
maximizes the sum of those positive scores times absolute weights, within the
four exposure limits. The USD minimum applies to the rebalance deltas.

Cascade telemetry timestamps are event times. Compare the latest OI/depth
and funding to their prior baselines; optional available_ms records latency.
Drawdowns are positive fractions (0.03 is 3%). Risk pressure reduces leverage
as 0.25 + 0.75 / (1 + pressure), with hard flat at 90% of the 3% daily stop
or at the 10% peak drawdown stop. Freshness uses the caller's UTC replay clock.

Numeric telemetry accepts Decimal, decimal strings, and integers with up to
25 integral and 36 fractional digits. Modeled ratios use 50 significant
digits. Weights, clip sizes and minimum-order deltas use a wider context.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, localcontext
from random import Random

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.tuesday_execution_alpha.v1"

MAKER_FEE_BP = Decimal("1.5")
TAKER_FEE_BP = Decimal("4.5")
MIN_ORDER_USD = Decimal("10")
CARRY_MAX_NET_DOLLAR = Decimal("0.25")
CARRY_MAX_NET_ALTS = Decimal("0.25")
MAX_COIN_WEIGHT = Decimal("0.05")
MAX_GROSS_LEVERAGE = Decimal("2.0")
DAILY_LOSS_LIMIT = Decimal("0.03")
PEAK_DRAWDOWN_LIMIT = Decimal("0.10")

_HOUR_MS = 3_600_000
_HOURS_PER_YEAR = 8760
_BPS = 10_000
_ZERO = Decimal(0)
_ONE = Decimal(1)
_MODEL_CONTEXT = Context(prec=50)
_WEIGHT_CONTEXT = Context(prec=180)
_NORMAL = "NORMAL"
_IOC = "IOC_TAKER"
_ALO = "ALO_POST_ONLY"
_SPLIT = "SPLIT_ALO_IOC"
_REDUCTIONS = ("REDUCE_ONLY", "EMERGENCY_FLATTEN", "STOP_EXIT")
_CORE_COINS = frozenset({"BTC", "ETH"})
_COIN = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,31}")

Exact = Decimal | str | int
Bar = Mapping[str, object]


def _decimal(value: object, name: str, *, minimum: Decimal | None = None) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError(f"{name} must be Decimal, an integer, or a decimal string")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} must be a valid decimal") from exc
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    if minimum is not None and number < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    # Bound fixed-point inputs so exposure and minimum-order arithmetic fit
    # exactly in the private working context, even under adversarial inputs.
    if not number:
        return _ZERO
    sign, digits, exponent = number.as_tuple()
    trailing_zeros = next(i for i, digit in enumerate(reversed(digits)) if digit)
    if exponent + trailing_zeros < -36 or number.adjusted() > 24:
        raise ValueError(f"{name} is outside the supported fixed-point range")
    if trailing_zeros:
        return Decimal((sign, digits[:-trailing_zeros], exponent + trailing_zeros))
    return number


def _positive(value: object, name: str) -> Decimal:
    result = _decimal(value, name, minimum=_ZERO)
    if not result:
        raise ValueError(f"{name} must be positive")
    return result


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer at least {minimum}")
    return value


def _fresh(timestamp_ms: int, now_ms: int, max_age_ms: int) -> None:
    age = now_ms - timestamp_ms
    if not 0 <= age <= max_age_ms:
        raise ValueError("telemetry is stale or in the future")


def _coin_map(values: object, name: str) -> Mapping[str, object]:
    if not isinstance(values, Mapping) or any(
        not isinstance(key, str) or _COIN.fullmatch(key) is None for key in values
    ):
        raise ValueError(f"{name} must be keyed by uppercase Hyperliquid coin symbols")
    return values


def _bar_times(rows: Sequence[Bar], *, now_ms: int | None = None) -> list[int]:
    if not isinstance(rows, Sequence):
        raise ValueError("bar history must be a sequence")
    times: list[int] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("each bar must be a mapping")
        timestamp = _integer(row.get("timestamp_ms"), "timestamp_ms")
        available = _integer(row.get("available_ms", timestamp), "available_ms", minimum=timestamp)
        if times and timestamp <= times[-1]:
            raise ValueError("bar timestamps must be strictly increasing")
        if now_ms is not None and available > now_ms:
            raise ValueError("bar is in the future or was not yet available")
        times.append(timestamp)
    return times


@dataclass(frozen=True)
class _AloCandidate:
    order_type: str
    tick_offset: int
    alo_notional_usd: Decimal
    fill_probability: Decimal
    half_spread_capture_bp: Decimal
    adverse_selection_bp: Decimal
    chase_slippage_bp: Decimal
    breakeven_fill_prob: Decimal | None
    expected_savings_bp: Decimal


def _alo_candidate(
    order_type: str, offset: int, clip: Decimal, total: Decimal, depth: Decimal,
    spread: Decimal, vol: Decimal, tick: Decimal, fee_difference: Decimal,
) -> _AloCandidate:
    pressure = clip / depth
    fill = depth / (depth + clip) / (1 + offset) / (1 + vol / 20)
    distance = offset * tick
    capture = spread / 2 + distance
    adverse = (vol + distance) / 4
    chase = vol / 2 + spread / 4 * pressure
    fill_gain = fee_difference + capture - adverse
    breakeven = chase / (chase + fill_gain) if fill_gain > 0 else None
    savings = (fill * fill_gain - (1 - fill) * chase) * (clip / total)
    return _AloCandidate(order_type, offset, clip, fill, capture, adverse, chase, breakeven, savings)


def optimize_alo_execution(
    *, spread_bp: Exact, book_depth_usd: Exact, realized_vol_bp: Exact,
    order_notional_usd: Exact, tick_size_bp: Exact, observed_ms: int, now_ms: int,
    urgency: str = _NORMAL, maker_fee_bp: Exact = MAKER_FEE_BP,
    taker_fee_bp: Exact = TAKER_FEE_BP, max_age_ms: int = 30_000,
) -> dict[str, object]:
    """Return a Decimal execution recommendation and the evaluated ALO quotes.

    An IOC decision has zero savings relative to the IOC baseline. When ALO
    loses, breakeven_fill_prob still describes the best evaluated ALO quote.
    None means there is no profitable breakeven or no ALO was evaluated.
    """
    with localcontext(_MODEL_CONTEXT):
        _fresh(_integer(observed_ms, "observed_ms"), _integer(now_ms, "now_ms"),
               _integer(max_age_ms, "max_age_ms", minimum=1))
        spread = _positive(spread_bp, "spread_bp")
        depth = _decimal(book_depth_usd, "book_depth_usd", minimum=_ZERO)
        vol = _decimal(realized_vol_bp, "realized_vol_bp", minimum=_ZERO)
        total = _positive(order_notional_usd, "order_notional_usd")
        tick = _positive(tick_size_bp, "tick_size_bp")
        maker_fee = _decimal(maker_fee_bp, "maker_fee_bp", minimum=_ZERO)
        taker_fee = _decimal(taker_fee_bp, "taker_fee_bp", minimum=_ZERO)
        if urgency not in (_NORMAL, *_REDUCTIONS):
            raise ValueError("unknown execution urgency")

        skip = urgency == _NORMAL and total < MIN_ORDER_USD
        candidates: list[_AloCandidate] = []
        if urgency == _NORMAL and not skip and depth:
            clips = [(_ALO, total)]
            if total >= 2 * MIN_ORDER_USD:
                with localcontext(_WEIGHT_CONTEXT):
                    clips.append((_SPLIT, total / 2))
            candidates = [
                _alo_candidate(kind, offset, clip, total, depth, spread, vol, tick, taker_fee - maker_fee)
                for kind, clip in clips for offset in range(3)
            ]
        best = max(candidates, key=lambda candidate: candidate.expected_savings_bp, default=None)
        chosen = best if best is not None and best.expected_savings_bp > 0 else None
        savings = chosen.expected_savings_bp if chosen else _ZERO
        maker_clip = chosen.alo_notional_usd if chosen else _ZERO
        with localcontext(_WEIGHT_CONTEXT):
            ioc_clip = _ZERO if skip else total - maker_clip
            savings_usd = savings * total / _BPS
        order_type = chosen.order_type if chosen else _IOC
        return {
            "urgency": urgency,
            "status": "VENUE_SKIP" if skip else "RECOMMENDED",
            "order_type": None if skip else order_type,
            "tick_offset": chosen.tick_offset if chosen else None,
            "order_notional_usd": total,
            "alo_notional_usd": maker_clip,
            "ioc_notional_usd": ioc_clip,
            "expected_savings_bp": savings,
            "expected_savings_usd": savings_usd,
            "breakeven_fill_prob": best.breakeven_fill_prob if best else None,
            "candidates": [asdict(candidate) for candidate in candidates],
        }


def _funding_score(
    bars: Sequence[Bar], now_ms: int, alpha: Decimal, annual_drag: Decimal,
) -> dict[str, Decimal]:
    times = _bar_times(bars, now_ms=now_ms)
    if not times:
        raise ValueError("at least one hourly funding settlement is required per coin")
    if times[0] % _HOUR_MS or any(b - a != _HOUR_MS for a, b in zip(times, times[1:])):
        raise ValueError("funding settlements must cover contiguous whole UTC hours")
    _fresh(times[-1], now_ms, _HOUR_MS - 1)
    rates = [_decimal(row.get("funding_rate"), "funding_rate") for row in bars]
    ewma = rates[0]
    for rate in rates[1:]:
        ewma += alpha * (rate - ewma)
    matching = sum((ewma > 0 and rate > 0) or (ewma < 0 and rate < 0) for rate in rates)
    persistence = Decimal(matching) / len(rates)
    gross = ewma.copy_abs() * persistence * _HOURS_PER_YEAR
    return {
        "funding_ewma_hourly": ewma,
        "sign_persistence": persistence,
        "gross_annualized_carry": gross,
        "net_annualized_carry": gross - annual_drag,
    }


def _optimal_weights(
    scores: Mapping[str, Decimal], coin_cap: Decimal, gross_cap: Decimal,
    dollar_cap: Decimal, alt_cap: Decimal,
) -> dict[str, Decimal]:
    """Primal simplex on nonnegative sizes with signs fixed by funding.

    Zero is feasible. The only non-identity rows are gross and the signed
    dollar and alt exposures, each with an upper and lower bound. Nonzero
    basis determinants have magnitude 1, 2, or 4, so pivot arithmetic on
    finite Decimal scores and bounds terminates exactly in the weight context.
    Bland's pivot rule makes ties deterministic and prevents cycling.
    """
    coins = sorted(scores, key=lambda coin: (-scores[coin].copy_abs(), coin))
    count = len(coins)
    if not count or not coin_cap or not gross_cap:
        return dict.fromkeys(coins, _ZERO)

    signs = [_ONE.copy_sign(scores[coin]) for coin in coins]
    alt_signs = [sign if coin not in _CORE_COINS else _ZERO for coin, sign in zip(coins, signs)]
    constraints = [
        *[([_ONE if i == j else _ZERO for j in range(count)], coin_cap) for i in range(count)],
        ([_ONE] * count, gross_cap),
        (signs, dollar_cap), ([-sign for sign in signs], dollar_cap),
        (alt_signs, alt_cap), ([-sign for sign in alt_signs], alt_cap),
    ]
    size = len(constraints)
    tableau = [
        row + [_ONE if i == j else _ZERO for j in range(size)] + [cap]
        for i, (row, cap) in enumerate(constraints)
    ]
    objective = [-scores[coin].copy_abs() for coin in coins] + [_ZERO] * (size + 1)
    basis = list(range(count, count + size))
    while (entering := next((j for j, cost in enumerate(objective[:-1]) if cost < 0), None)) is not None:
        leaving = min(
            (i for i, row in enumerate(tableau) if row[entering] > 0),
            key=lambda i: (tableau[i][-1] / tableau[i][entering], basis[i]),
        )
        row = tableau[leaving]
        pivot = [value / row[entering] for value in row]
        tableau[leaving] = pivot
        basis[leaving] = entering
        for other in (*tableau[:leaving], *tableau[leaving + 1:], objective):
            factor = other[entering]
            if factor:
                other[:] = [value - factor * term for value, term in zip(other, pivot)]

    weights = dict.fromkeys(coins, _ZERO)
    for variable, row in zip(basis, tableau):
        if variable < count:
            weights[coins[variable]] = row[-1] * signs[variable]
    return weights


def _exposure(weights: Mapping[str, Decimal]) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    return (
        max((weight.copy_abs() for weight in weights.values()), default=_ZERO),
        sum((weight.copy_abs() for weight in weights.values()), _ZERO),
        sum(weights.values(), _ZERO),
        sum((weight for coin, weight in weights.items() if coin not in _CORE_COINS), _ZERO),
    )


def allocate_carry_tilt(
    funding_by_coin: Mapping[str, Sequence[Bar]], *, now_ms: int, equity_usd: Exact,
    current_weights: Mapping[str, Exact] | None = None, ewma_alpha: Exact = "0.25",
    execution_cost_bp: Exact = TAKER_FEE_BP, turnover_drag_bp: Exact = 0,
    max_net_dollar: Exact = CARRY_MAX_NET_DOLLAR, max_net_alts: Exact = CARRY_MAX_NET_ALTS,
    max_coin_weight: Exact = MAX_COIN_WEIGHT, max_gross_leverage: Exact = MAX_GROSS_LEVERAGE,
) -> dict[str, object]:
    """Optimize carry targets, then filter USD orders from the supplied book.

    Net and gross exposure fields refer to the continuous optimum. Projected
    weights apply only eligible deltas. If skipping dust breaks neutrality
    or another cap, hold the basket. When the target is hard flat, eligible
    closes still reduce positions and any subminimum remainder is reported.
    """
    now = _integer(now_ms, "now_ms")
    histories = _coin_map(funding_by_coin, "funding_by_coin")
    current = {} if current_weights is None else _coin_map(current_weights, "current_weights")
    coins = sorted(histories.keys() | current.keys())
    with localcontext(_MODEL_CONTEXT):
        alpha = _positive(ewma_alpha, "ewma_alpha")
        if alpha > 1:
            raise ValueError("ewma_alpha must be at most 1")
        execution_cost = _decimal(execution_cost_bp, "execution_cost_bp", minimum=_ZERO)
        turnover_drag = _decimal(turnover_drag_bp, "turnover_drag_bp", minimum=_ZERO)
        annual_drag = (2 * execution_cost + turnover_drag) / _BPS
        metrics = {coin: _funding_score(histories[coin], now, alpha, annual_drag) for coin in coins if coin in histories}
        signed_scores = {
            coin: score["net_annualized_carry"].copy_sign(score["funding_ewma_hourly"].copy_negate())
            for coin, score in metrics.items() if score["net_annualized_carry"] > 0
        }

    with localcontext(_WEIGHT_CONTEXT):
        equity = _positive(equity_usd, "equity_usd")
        limits = (
            _decimal(max_coin_weight, "max_coin_weight", minimum=_ZERO),
            _decimal(max_gross_leverage, "max_gross_leverage", minimum=_ZERO),
            _decimal(max_net_dollar, "max_net_dollar", minimum=_ZERO),
            _decimal(max_net_alts, "max_net_alts", minimum=_ZERO),
        )
        existing = {coin: _decimal(current.get(coin, 0), f"current_weights[{coin}]") for coin in coins}
        optimum = _optimal_weights(signed_scores, *limits)
        targets = {coin: optimum.get(coin, _ZERO) for coin in coins}
        deltas = {coin: (targets[coin] - existing[coin]) * equity for coin in coins}
        eligible = {coin for coin, delta in deltas.items() if delta.copy_abs() >= MIN_ORDER_USD}
        projected = {coin: targets[coin] if coin in eligible else existing[coin] for coin in coins}
        violates = any(value.copy_abs() > limit for value, limit in zip(_exposure(projected), limits))
        hold = violates and limits[1] > 0
        if hold:
            projected = existing

        orders = {}
        for coin, delta in deltas.items():
            executable = coin in eligible and not hold
            if not delta:
                status = "UNCHANGED"
            elif coin not in eligible:
                status = "VENUE_SKIP"
            else:
                status = "ELIGIBLE" if executable else "CAP_HOLD"
            orders[coin] = {
                **metrics.get(coin, {}), "order_status": status,
                "desired_delta_usd": delta, "order_delta_usd": delta if executable else _ZERO,
            }
        _, gross, net, net_alts = _exposure(targets)
        return {
            "target_weights": targets, "projected_weights": projected, "coins": orders,
            "gross_leverage": gross, "net_dollar": net, "net_alts": net_alts,
            "projected_within_caps": all(
                value.copy_abs() <= limit for value, limit in zip(_exposure(projected), limits)
            ),
            "max_gross_leverage": limits[1],
        }


def compute_cascade_throttle(
    bars: Sequence[Bar], *, now_ms: int, drawdown_pct: Exact,
    peak_drawdown_pct: Exact = 0, max_age_ms: int = 60_000,
) -> dict[str, object]:
    """Evaluate latest closed telemetry against at least two prior observations."""
    now = _integer(now_ms, "now_ms")
    times = _bar_times(bars, now_ms=now)
    if len(times) < 3:
        raise ValueError("cascade telemetry requires at least three closed bars")
    _fresh(times[-1], now, _integer(max_age_ms, "max_age_ms", minimum=1))
    with localcontext(_MODEL_CONTEXT):
        daily = _decimal(drawdown_pct, "drawdown_pct", minimum=_ZERO)
        peak = _decimal(peak_drawdown_pct, "peak_drawdown_pct", minimum=_ZERO)
        ratios = [
            _decimal(bar.get("open_interest_usd"), "open_interest_usd", minimum=_ZERO)
            / _positive(bar.get("book_depth_usd"), "book_depth_usd") for bar in bars
        ]
        funding = [_decimal(bar.get("funding_rate"), "funding_rate") for bar in bars]
        prior_count = len(bars) - 1
        baseline = sum(ratios[:-1]) / prior_count
        # Floor the OI/depth baseline at 1x and the funding scale at 0.1 bp.
        oi_excess = max(_ZERO, ratios[-1] / max(baseline, _ONE) - 1)
        funding_mean = sum(funding[:-1]) / prior_count
        variance = sum((rate - funding_mean) ** 2 for rate in funding[:-1]) / prior_count
        zscore = (funding[-1] - funding_mean) / max(variance.sqrt(), Decimal("0.00001"))
        flat_daily = DAILY_LOSS_LIMIT * Decimal("0.9")
        hard_flat = daily >= flat_daily or peak >= PEAK_DRAWDOWN_LIMIT
        pressure = oi_excess + max(_ZERO, zscore.copy_abs() - 1) / 2 + daily / flat_daily + peak / PEAK_DRAWDOWN_LIMIT
        multiplier = Decimal("0.25") + Decimal("0.75") / (1 + pressure)
        return {
            "k_eff": Decimal("0.00") if hard_flat else multiplier, "hard_flat": hard_flat,
            "oi_to_depth": ratios[-1], "prior_oi_to_depth_mean": baseline,
            "funding_skew_zscore": zscore, "drawdown_pct": daily, "peak_drawdown_pct": peak,
        }


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal) and value.is_finite():
        if not value:
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return {key: _jsonable(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    raise ValueError("canonical output requires finite Decimals, JSON scalars, arrays and string-keyed objects")


def _sha256(value: object) -> str:
    data = json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def prove_causal_prefix_invariance(
    rows: Sequence[Bar], signal: Callable[[Sequence[Bar], int], object], *, t: int, seed: int = 0,
) -> dict[str, object]:
    """Compare the signal at zero-based index t with shuffled and removed futures.

    The callback receives the entire observed series and the decision index.
    Moving future payloads between time slots preserves timestamp and arrival
    metadata. Truncation also catches leakage from order-invariant future data.
    """
    _bar_times(rows)
    cut = _integer(t, "t") + 1
    if cut >= len(rows):
        raise ValueError("the prefix must have at least one future row")
    rng = Random(_integer(seed, "seed"))
    prefix = tuple(rows[:cut])
    suffix = tuple(rows[cut:])
    order = list(range(len(suffix)))
    # Sattolo's shuffle moves every future row when the suffix has two or more.
    for index in range(len(order) - 1, 0, -1):
        other = rng.randrange(index)
        order[index], order[other] = order[other], order[index]
    clock_keys = ("timestamp_ms", "available_ms")
    shuffled = tuple(
        {**{key: val for key, val in suffix[index].items() if key not in clock_keys},
         **{key: slot[key] for key in clock_keys if key in slot}}
        for slot, index in zip(suffix, order)
    )
    before = _sha256(signal(deepcopy(prefix + suffix), t))
    after = _sha256(signal(deepcopy(prefix + shuffled), t))
    truncated = _sha256(signal(deepcopy(prefix), t))
    passed = before == after == truncated
    return {
        "t": t, "passed": passed, "prefix_sha256": before if passed else None,
        "prefix_sha256_before": before, "prefix_sha256_after": after,
        "prefix_sha256_truncated": truncated,
        "shuffled_rows": len(suffix) if len(suffix) > 1 else 0,
    }


def build_tuesday_alpha_snapshot(
    *, now_ms: int, execution_orders: Sequence[Mapping[str, object]],
    funding_by_coin: Mapping[str, Sequence[Bar]], risk_bars: Sequence[Bar],
    equity_usd: Exact, drawdown_pct: Exact, peak_drawdown_pct: Exact = 0,
    current_weights: Mapping[str, Exact] | None = None,
    carry_options: Mapping[str, Exact] | None = None, risk_max_age_ms: int = 60_000,
) -> dict[str, object]:
    """Build and hash a JSON snapshot of execution, carry and cascade advice."""
    cascade = compute_cascade_throttle(
        risk_bars, now_ms=now_ms, drawdown_pct=drawdown_pct,
        peak_drawdown_pct=peak_drawdown_pct, max_age_ms=risk_max_age_ms,
    )
    options = {} if carry_options is None else dict(carry_options)
    with localcontext(_WEIGHT_CONTEXT):
        base_gross = _decimal(options.pop("max_gross_leverage", MAX_GROSS_LEVERAGE), "max_gross_leverage", minimum=_ZERO)
        options["max_gross_leverage"] = (base_gross * cascade["k_eff"]).quantize(
            Decimal("1e-36"), rounding=ROUND_DOWN,
        )
    carry = allocate_carry_tilt(
        funding_by_coin, now_ms=now_ms, equity_usd=equity_usd, current_weights=current_weights, **options,
    )
    execution = []
    for order in execution_orders:
        plan = optimize_alo_execution(now_ms=now_ms, **order)
        if cascade["hard_flat"] and plan["urgency"] == _NORMAL:
            plan.update(
                status="RISK_HOLD", order_type=None, tick_offset=None, alo_notional_usd=_ZERO,
                ioc_notional_usd=_ZERO, expected_savings_bp=_ZERO, expected_savings_usd=_ZERO,
                breakeven_fill_prob=None, candidates=[],
            )
        execution.append(plan)
    payload = {
        "schema": SCHEMA, "PAPER_SHADOW_ONLY": PAPER_SHADOW_ONLY, "LIVE_ORDER_CAPABLE": LIVE_ORDER_CAPABLE,
        "EXECUTION_MODE": EXECUTION_MODE, "now_ms": now_ms, "execution": execution,
        "carry": carry, "cascade": cascade,
    }
    return {**_jsonable(payload), "snapshot_sha256": _sha256(payload)}
