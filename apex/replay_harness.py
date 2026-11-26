"""Offline, single-market tick-to-fill replay and research validation.

Rows are ordered by UTC availability time. A target in base units becomes
actionable on the next row. At a UTC hour, an explicitly supplied settlement
pays -position * mark * funding_rate before any new fill. A signed fill q
changes position by q and cash by -q * price - abs(q * price) * fee_rate.
Equity is cash plus marked inventory. Drawdown includes starting equity,
turnover is gross traded USD divided by starting equity, and annualized Sharpe
uses sample standard deviation and caller-supplied periods per year.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, localcontext
from itertools import combinations
from numbers import Integral
from pathlib import Path
from statistics import NormalDist

import numpy as np

from apex.data_catalog import sanitize_view_name
from apex.trials import REGISTRY_TRIALS

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
MIN_ORDER_USD = Decimal("10")

_BP = Decimal("0.0001")
_ZERO = Decimal(0)
_FEES_BP = {
    ("perp", "taker"): Decimal("4.5"),
    ("perp", "maker"): Decimal("1.5"),
    ("spot", "taker"): Decimal("7.0"),
    ("spot", "maker"): Decimal("4.0"),
}
_EPOCH = datetime(1970, 1, 1)
_TIME_COLUMNS = ("timestamp", "close_time", "ts", "time", "ts_ms", "event_ms")


def _integer(value: int, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _decimal(value: object, name: str) -> Decimal:
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except ArithmeticError as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite number")
    return number


def _timestamp(value: object) -> datetime:
    if isinstance(value, Integral) and not isinstance(value, bool):
        return _EPOCH + timedelta(milliseconds=int(value))
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("timestamp must be a datetime, ISO string, or integer epoch milliseconds")
    if value.utcoffset() is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _signal_bytes(
    fn: Callable, rows: list, prefix_length: int,
) -> list[bytes]:
    signal = fn(deepcopy(rows))
    if len(signal) != len(rows):
        raise ValueError("signal must return one value per bar")
    encoded = []
    for index, value in enumerate(signal[:prefix_length]):
        if isinstance(value, Decimal) and value.is_finite():
            encoded.append(b"d" + str(value).encode("ascii"))
        elif isinstance(value, (float, np.floating)):
            if not np.isfinite(value):
                raise ValueError(f"non-finite signal at index {index}")
            if isinstance(value, np.floating):
                dtype = value.dtype.newbyteorder(">")
                encoded.append(dtype.str.encode("ascii") + np.asarray(value, dtype=dtype).tobytes())
            else:
                encoded.append(b"f" + struct.pack(">d", value))
        elif isinstance(value, Integral) and not isinstance(value, bool):
            encoded.append(b"i" + str(value).encode("ascii"))
        else:
            raise ValueError(f"invalid signal at index {index}")
    return encoded


def _prefix_digest(values: list[bytes]) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(len(value).to_bytes(4, "big"))
        digest.update(value)
    return digest.hexdigest()


def _perturb(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, Mapping):
        return {key: _perturb(item, rng, negate=negate) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb(item, rng, negate=negate) for item in value)
    if isinstance(value, (int, float, Decimal, np.integer, np.floating)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else value * -1
        return value * rng.randint(2, 9) + rng.randint(1, 17)
    return value


def prove_causality(
    fn: Callable[[Sequence], Sequence[float | Decimal]],
    bars: Sequence,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
) -> dict:
    """Check seeded future changes at each prefix length in `cuts`.

    Defaults to all boundaries. The held prefix is rows [0, cut) and the
    suffix [cut, n) is shuffled, reversed, negated, perturbed, or removed.
    This is a falsification test over these counterfactuals. A mismatch gives
    the first differing output index for the failed counterfactual.
    """
    rows = list(bars)
    boundaries = (
        range(1, len(rows)) if cuts is None
        else sorted({_integer(cut, "cut", 1) for cut in cuts})
    )
    if not boundaries or boundaries[-1] >= len(rows):
        raise ValueError("provide at least one cut strictly between 0 and len(bars)")

    baseline = _signal_bytes(fn, rows, len(rows))
    rng = random.Random(seed)
    hashes = {}
    for cut in boundaries:
        prefix, suffix = rows[:cut], rows[cut:]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": suffix[::-1],
            "negate": [_perturb(row, rng, negate=True) for row in suffix],
            "perturb": [_perturb(row, rng, negate=False) for row in shuffled],
        }
        expected = baseline[:cut]
        hashes[cut] = _prefix_digest(expected)
        for name, tail in variants.items():
            observed = _signal_bytes(fn, prefix + tail, cut)
            if observed != expected:
                return {
                    "passed": False,
                    "prefix_sha256": hashes,
                    "cut": cut,
                    "perturbation": name,
                    "offending_index": next(
                        i for i, (before, after) in enumerate(zip(expected, observed)) if before != after
                    ),
                    "actual_sha256": _prefix_digest(observed),
                }
    return {"passed": True, "prefix_sha256": hashes, "offending_index": None}


def _quotes(bar: Mapping, spread: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    if bar.get("bid") is not None or bar.get("ask") is not None:
        bid = _decimal(bar.get("bid"), "bid")
        ask = _decimal(bar.get("ask"), "ask")
        if not 0 < bid < ask:
            raise ValueError("quote must satisfy 0 < bid < ask")
        return bid, ask, (bid + ask) / 2
    mid = bar.get("mid")
    mid = _decimal(bar.get("close") if mid is None else mid, "mid or close")
    if mid <= 0 or spread == 0:
        raise ValueError("fallback requires a positive mid and a nonzero spread or slippage")
    return mid * (1 - spread), mid * (1 + spread), mid


def _fill_size(
    change: Decimal, position: Decimal, price: Decimal, size_step: Decimal, depth: object,
) -> Decimal:
    size = abs(change)
    closing = min(size, abs(position)) if (change > 0) != (position > 0) else _ZERO
    opening = size - closing
    if opening * price < MIN_ORDER_USD:
        size = closing
    if depth is not None:
        available = _decimal(depth, "quote size")
        if available < 0:
            raise ValueError("quote size must be nonnegative")
        size = min(size, available)
    return size.quantize(size_step, rounding=ROUND_DOWN).copy_sign(change)


def _annualized_sharpe(returns: list[Decimal], periods_per_year: int) -> float:
    if len(returns) < 2:
        return 0.0
    values = np.asarray(returns, dtype=float)
    scale = np.max(np.abs(values))
    if not np.isfinite(scale):
        raise ValueError("returns exceed the finite range of Sharpe inputs")
    if scale == 0:
        return 0.0
    values /= scale
    deviation = values.std(ddof=1)
    if deviation == 0:
        return 0.0
    return float(values.mean() / deviation * math.sqrt(periods_per_year))


def _replay_json(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value.normalize())
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported replay value {type(value).__name__}")


def simulate_replay(
    bars: Sequence[Mapping],
    targets: Sequence[float | Decimal],
    *,
    sz_decimals: int,
    initial_cash: Decimal = Decimal("10000"),
    market: str = "perp",
    liquidity: str = "taker",
    half_spread_bp: Decimal = Decimal("2"),
    slip_bp: Decimal = Decimal("2"),
    price_tick: Decimal | None = None,
    periods_per_year: int = 365,
) -> dict:
    """Replay close-stamped targets with next-row fills at the touch.

    A fallback quote uses mid (or close) ± mid * (half_spread_bp + slip_bp)
    / 10,000. Optional bid_sz and ask_sz cap fills at the displayed size.
    An explicit price tick rounds outward. The fee tier parameter prices
    the same execution model and makes no assumptions about passive queues.
    Perp cash is a bookkeeping balance. Spot targets must be nonnegative
    and buys require cash. Missing funding rows generate no settlement.
    """
    if len(bars) != len(targets):
        raise ValueError("provide one target per bar")
    sz_decimals = _integer(sz_decimals, "sz_decimals", 0)
    periods_per_year = _integer(periods_per_year, "periods_per_year", 1)
    if (market, liquidity) not in _FEES_BP:
        raise ValueError("market must be perp or spot and liquidity must be taker or maker")

    with localcontext(Context(prec=50)):
        size_step = Decimal(1).scaleb(-sz_decimals)
        starting_cash = _decimal(initial_cash, "initial_cash")
        half_spread = _decimal(half_spread_bp, "half_spread_bp") * _BP
        slippage = _decimal(slip_bp, "slip_bp") * _BP
        tick = None if price_tick is None else _decimal(price_tick, "price_tick")
        if starting_cash <= 0 or min(half_spread, slippage) < 0 or half_spread + slippage >= 1:
            raise ValueError("require positive starting cash and total spread and slippage in [0, 10000) bp")
        if tick is not None and tick <= 0:
            raise ValueError("price_tick must be positive")
        fee_rate = _FEES_BP[market, liquidity] * _BP
        cash = peak = prior_equity = starting_cash
        position = target = total_fees = total_funding = traded_usd = drawdown = _ZERO
        last_time = None
        symbol = None
        blotter, curve, returns = [], [], []
        for bar, next_target in zip(bars, targets):
            time = _timestamp(bar.get("timestamp"))
            if last_time is not None and time <= last_time:
                raise ValueError("replay requires strictly increasing timestamps")
            last_time = time
            row_symbol = bar.get("coin", bar.get("symbol"))
            if row_symbol is not None:
                if symbol is not None and row_symbol != symbol:
                    raise ValueError("replay requires a single market")
                symbol = row_symbol

            bid, ask, mid = _quotes(bar, half_spread + slippage)
            published_mark = bar.get("mark")
            mark = mid if published_mark is None else _decimal(published_mark, "mark")
            if mark <= 0:
                raise ValueError("mark must be positive")
            funding = _ZERO
            rate = bar.get("funding_rate")
            if rate is not None:
                if market != "perp" or time.minute or time.second or time.microsecond:
                    raise ValueError("perp funding must settle at the UTC hour")
                if published_mark is None:
                    raise ValueError("funding settlement requires the published mark")
                funding = -position * mark * _decimal(rate, "funding_rate")
                cash += funding
                total_funding += funding

            change = target - position
            if change:
                buy = change > 0
                price = ask if buy else bid
                if tick is not None:
                    rounding = ROUND_CEILING if buy else ROUND_FLOOR
                    price = (price / tick).to_integral_value(rounding=rounding) * tick
                if not (price > mid if buy else 0 < price < mid):
                    raise ValueError("fill price must be positive and strictly off the mid")
                size = _fill_size(change, position, price, size_step, bar.get("ask_sz" if buy else "bid_sz"))
                notional = abs(size * price)
                fee = notional * fee_rate
                if size and (market == "perp" or not buy or cash >= notional + fee):
                    position += size
                    cash -= size * price + fee
                    total_fees += fee
                    traded_usd += notional
                    blotter.append({"timestamp": time, "size": size, "price": price, "fee": fee})

            equity = cash + position * mark
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
            if prior_equity > 0:
                returns.append(equity / prior_equity - 1)
            prior_equity = equity
            curve.append({
                "timestamp": time, "cash": cash, "position": position, "mark": mark,
                "funding": funding, "equity": equity,
            })

            target = _decimal(next_target, "target").quantize(size_step, rounding=ROUND_DOWN)
            if market == "spot" and target < 0:
                raise ValueError("spot target must be nonnegative")

        result = {
            "trades": blotter,
            "equity_curve": curve,
            "metrics": {
                "total_return": prior_equity / starting_cash - 1,
                "max_drawdown": drawdown,
                "ann_sharpe": _annualized_sharpe(returns, periods_per_year),
                "turnover": traded_usd / starting_cash,
                "total_fees": total_fees,
                "total_funding": total_funding,
                "trade_count": len(blotter),
            },
        }
        payload = json.dumps(result, sort_keys=True, separators=(",", ":"), default=_replay_json, allow_nan=False)
        result["replay_sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return result


def purged_walk_forward(
    n_bars: int,
    *,
    label_ends: Sequence[int] | None = None,
    min_train: int | None = None,
    n_splits: int = 5,
    embargo: int = 1,
) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """Yield expanding training indices and disjoint contiguous test folds.

    Labels span the inclusive interval [i, label_ends[i]]. A retained train
    label ends strictly before test_start - embargo. min_train is the size
    of the initial candidate training window before purge and embargo.
    """
    n_bars = _integer(n_bars, "n_bars", 3)
    n_splits = _integer(n_splits, "n_splits", 1)
    embargo = _integer(embargo, "embargo", 1)
    first = max(n_bars // 3, embargo + 1) if min_train is None else _integer(min_train, "min_train", 1)
    if n_bars - first < n_splits:
        raise ValueError("need at least one test bar per split")
    indices = np.arange(n_bars)
    ends = indices if label_ends is None else np.asarray(label_ends)
    if ends.shape != indices.shape or ends.dtype.kind not in "iu" or np.any(ends < indices):
        raise ValueError("label_ends must give one inclusive end index >= its start per bar")
    for test in np.array_split(indices[first:], n_splits):
        start = test[0]
        train = indices[:start][ends[:start] < start - embargo]
        if not len(train):
            raise ValueError("purge and embargo leave an empty training fold")
        yield train, test


def deflated_sharpe_ratio(
    returns: Sequence[float],
    n_trials: int = REGISTRY_TRIALS,
    *,
    var_sr_trials: float | None = None,
) -> float:
    """Compute Bailey and López de Prado's DSR using per-period Sharpe units.

    Pass empirical cross-trial Sharpe variance where available. The default
    1/(n - 1) is a zero-skill IID approximation. Constant returns give zero.
    """
    n_trials = _integer(n_trials, "n_trials", 1)
    values = np.asarray(returns, dtype=float)
    if values.ndim != 1 or len(values) < 3 or not np.isfinite(values).all():
        raise ValueError("DSR requires at least three finite per-period returns")
    variance = 1 / (len(values) - 1) if var_sr_trials is None else float(var_sr_trials)
    if not math.isfinite(variance) or variance < 0:
        raise ValueError("var_sr_trials must be finite and nonnegative")
    scale = np.max(np.abs(values))
    if scale == 0:
        return 0.0
    scaled = values / scale
    mean = scaled.mean()
    deviation = scaled.std(ddof=0)
    if deviation == 0:
        return 0.0
    n = len(values)
    sharpe = float(mean / deviation * math.sqrt((n - 1) / n))
    standardized = (scaled - mean) / deviation
    skew = np.mean(standardized ** 3)
    kurtosis = np.mean(standardized ** 4)
    error_variance = 1 - skew * sharpe + (kurtosis - 1) * sharpe ** 2 / 4
    normal = NormalDist()
    benchmark = 0.0
    if n_trials > 1 and variance > 0:
        euler = 0.5772156649015329
        tail = 1 / n_trials
        benchmark = -math.sqrt(variance) * (
            (1 - euler) * normal.inv_cdf(tail) + euler * normal.inv_cdf(tail / math.e)
        )
    z = (sharpe - benchmark) * math.sqrt(n - 1) / math.sqrt(max(error_variance, 1e-12))
    return math.erfc(-z / math.sqrt(2)) / 2


def probability_of_backtest_overfitting(
    returns: Sequence[Sequence[float]], *, n_splits: int = 8,
) -> float:
    """Estimate CSCV PBO from a matrix of periods by candidate strategies.

    Rank each in-sample Sharpe winner on complementary out-of-sample
    blocks. PBO is the fraction of ranks at or below the median (logit <= 0).
    Average ties out of sample and weight tied in-sample winners equally.
    """
    n_splits = _integer(n_splits, "n_splits", 4)
    values = np.asarray(returns, dtype=float)
    if (values.ndim != 2 or values.shape[1] < 2 or values.shape[0] < n_splits
            or n_splits % 2 or not np.isfinite(values).all()):
        raise ValueError("CSCV requires finite returns for >= 2 candidates and an even number of nonempty blocks")
    scale = np.max(np.abs(values), axis=0)
    values = values / np.where(scale > 0, scale, 1)
    blocks = np.array_split(values, n_splits)

    def scores(selection: Sequence[int]) -> np.ndarray:
        sample = np.concatenate([blocks[i] for i in selection])
        std = sample.std(axis=0, ddof=1)
        return np.divide(sample.mean(axis=0), std, out=np.zeros_like(std), where=std > 0)

    overfit = count = 0
    for selection in combinations(range(n_splits), n_splits // 2):
        inside = scores(selection)
        outside = scores([i for i in range(n_splits) if i not in selection])
        winners = outside[inside == inside.max()]
        ranks = (outside < winners[:, None]).sum(axis=1) + ((outside == winners[:, None]).sum(axis=1) + 1) / 2
        overfit += float(np.mean(ranks <= (len(outside) + 1) / 2))
        count += 1
    return overfit / count


def load_bars_from_catalog(
    catalog_path: Path | str,
    view_name: str,
    *,
    start: datetime | str | int | None = None,
    end: datetime | str | int | None = None,
    timestamp_column: str | None = None,
) -> list[dict]:
    """Scan a read-only catalog view over [start, end) without copying raw files.

    Native time columns may carry UTC datetime values, ISO strings, or
    integer epoch milliseconds. Output keeps the source columns and exposes
    a normalized naive UTC timestamp. Select the availability-time column
    when source timestamps include both bar-open and bar-close labels.
    Inputs are materialized as Python rows.
    """
    import duckdb

    if start is not None:
        start = _timestamp(start)
    if end is not None:
        end = _timestamp(end)
    if start is not None and end is not None and start >= end:
        raise ValueError("start must precede end")
    view = sanitize_view_name(view_name)
    with duckdb.connect(str(catalog_path), read_only=True) as connection:
        schema = connection.execute(f'DESCRIBE SELECT * FROM "{view}"').fetchall()
        columns = {name: kind for name, kind, *_ in schema}
        column = timestamp_column
        if column is None:
            column = next((name for name in _TIME_COLUMNS if name in columns), None)
        if column not in columns:
            raise ValueError("catalog view requires a timestamp column")
        clock = '"' + column.replace('"', '""') + '"'
        kind = columns[column]
        integer_clock = kind.endswith("INT")
        aware_clock = kind in {"VARCHAR", "TIMESTAMP WITH TIME ZONE"}
        where_clock = f"CAST({clock} AS TIMESTAMPTZ)" if kind == "VARCHAR" else clock
        connection.execute("SET TimeZone = 'UTC'")
        predicates, params = [f"{clock} IS NOT NULL"], []
        for bound, operator in ((start, ">="), (end, "<")):
            if bound is None:
                continue
            predicates.append(f"{where_clock} {operator} ?")
            if integer_clock:
                delta = bound - _EPOCH
                bound = delta.days * 86_400_000 + delta.seconds * 1_000 + (delta.microseconds + 999) // 1_000
            elif aware_clock:
                bound = bound.replace(tzinfo=timezone.utc)
            params.append(bound)
        where = " AND ".join(predicates)
        order = ", ".join([where_clock, *(str(i) for i in range(1, len(columns) + 1))])
        rows = connection.execute(
            f'SELECT * FROM "{view}" WHERE {where} ORDER BY {order}', params,
        ).fetchall()
    bars = [dict(zip(columns, row)) for row in rows]
    for bar in bars:
        bar["timestamp"] = _timestamp(bar[column])
    return bars
