"""Offline factor risk and candidate hedge baskets for closed UTC return bars.

Fit each asset without an intercept using (X'X + ridge I) beta = X'y.
Factor and residual variances are centered sample estimates per bar, with
residuals uncorrelated across distinct assets. Signed weights are net symbol
USD divided by original book gross USD. The same denominator applies to the
hedges, so opening a hedge cannot reduce reported risk by diluting the book.

Minimize (b + B h)' W (b + B h) + h' C h, where h is signed hedge USD over
original gross, W is identity plus trace-normalized factor covariance, and C
approximates round-trip cost using each instrument's executable capacity.
Solve the box-constrained quadratic before choosing lots. Beta bounds are
targets and may be infeasible. Every proposed leg must reduce systematic
variance at its position in the basket. Post-hedge shares hold the original
idiosyncratic variance constant because hedge residuals are unspecified.

Bar timestamps are UTC close/availability times. The supplied positions,
hedge betas and depth must represent the caller's as-of view at now_ms.
Costs use supplied taker fees and size-dependent slippage on both legs of a
round trip. This estimates cost only and does not simulate fills or funding.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, Subnormal, localcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import MappingProxyType

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.factor_hedge.v1"

DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"
_DEFCON = (DEFCON_5_CALM, DEFCON_4_GUARDED, DEFCON_3_ELEVATED, DEFCON_2_SEVERE, DEFCON_1_EMERGENCY)

_CONTEXT = Context(prec=60, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, clamp=0,
                   traps=[InvalidOperation, DivisionByZero, Overflow, Subnormal])
_ZERO = Decimal(0)
_DEFAULT_RIDGE = Decimal("0.00000001")
_DEFAULT_BETA_LIMIT = Decimal("0.25")
_DEFAULT_SHARE_LIMIT = Decimal(75)
_DEFAULT_MAX_AGE_MS = 3_600_000
_DEFAULT_LOOKBACK = 252
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_FORBIDDEN_KEYS = {
    "apikey", "authorization", "accesstoken", "refreshtoken", "authtoken", "token", "mnemonic",
    "seed", "seedphrase", "passphrase", "passcode", "password", "signature", "credential",
    "credentials", "email", "emailaddress", "phone", "phonenumber", "ssn", "ipaddress",
    "firstname", "lastname", "fullname", "name", "address", "wallet", "walletaddress",
    "account", "accountid", "userid", "dob", "dateofbirth", "cookie", "sessionid", "pii",
}


@dataclass(frozen=True)
class AssetReturnBar:
    ts_ms: int
    returns: dict[str, Decimal]


@dataclass(frozen=True)
class FactorReturnBar:
    ts_ms: int
    factors: dict[str, Decimal]


@dataclass(frozen=True)
class PositionExposure:
    symbol: str
    notional_usd: Decimal
    sleeve: str


@dataclass(frozen=True)
class HedgeInstrument:
    symbol: str
    venue: str
    factor_betas: dict[str, Decimal]
    taker_fee_bps: Decimal
    slippage_bps_per_100k: Decimal
    l2_depth_10bps_usd: Decimal
    max_hedge_notional_usd: Decimal
    lot_notional_usd: Decimal


@dataclass(frozen=True)
class FactorModel:
    as_of_ms: int
    sample_count: int
    factor_names: tuple[str, ...]
    factor_betas: Mapping[str, Mapping[str, Decimal]]
    factor_covariance: tuple[tuple[Decimal, ...], ...]
    residual_variances: Mapping[str, Decimal]
    _centered_factors: tuple[tuple[Decimal, ...], ...]


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _decimal(value: object, name: str) -> Decimal:
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"{name} must be a finite Decimal-compatible number")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} must be a finite Decimal-compatible number") from exc
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite Decimal-compatible number")
    return number


def _nonnegative(value: object, name: str, *, positive: bool = False) -> Decimal:
    number = _decimal(value, name)
    if number < 0 or (positive and number == 0):
        raise ValueError(f"{name} is outside the allowed range")
    return number


def _check_key(key: object) -> None:
    if not isinstance(key, str):
        raise ValueError("telemetry keys must be strings")
    name = re.sub(r"[^a-z0-9]", "", key.lower())
    if (name in _FORBIDDEN_KEYS or name.startswith(("customer", "private", "personal", "secret", "pii"))
            or name.endswith(("secret", "password", "privatekey", "apikey", "token"))):
        raise ValueError("forbidden telemetry key")


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("telemetry labels must be non-empty printable strings")
    return _ADDRESS.sub(lambda match: "[redacted]-" + hashlib.sha256(
        match[0].lower().encode("ascii")).hexdigest()[:16], value.strip())


def _record(raw, cls) -> Mapping:
    names = tuple(field.name for field in fields(cls))
    if isinstance(raw, cls):
        return {name: getattr(raw, name) for name in names}
    if isinstance(raw, Mapping):
        for key in raw:
            _check_key(key)
        if raw.keys() == set(names):
            return raw
    raise ValueError(f"invalid {cls.__name__} fields")


def _vector(raw: object) -> dict[str, Decimal]:
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError("return and beta vectors must be non-empty mappings")
    result = {}
    for key, value in raw.items():
        _check_key(key)
        name = _label(key)
        if name in result:
            raise ValueError("duplicate vector identifier")
        result[name] = _decimal(value, "return or beta")
    return result


def _dot(left, right) -> Decimal:
    return sum((x * y for x, y in zip(left, right, strict=True)), _ZERO)


def _center(values: Sequence[Decimal]) -> tuple[Decimal, ...]:
    mean = sum(values, _ZERO) / len(values)
    return tuple(value - mean for value in values)


def _cholesky(matrix, rhs) -> list[Decimal]:
    """Solve a symmetric positive definite system inside the caller's context."""
    size = len(rhs)
    lower = [[_ZERO] * size for _ in rhs]
    for i in range(size):
        for j in range(i + 1):
            value = matrix[i][j] - _dot(lower[i][:j], lower[j][:j])
            if i == j:
                if value <= 0:
                    raise ValueError("ill-conditioned positive definite system")
                lower[i][j] = value.sqrt()
            else:
                lower[i][j] = value / lower[j][j]

    forward = []
    for i in range(size):
        forward.append((rhs[i] - _dot(lower[i][:i], forward)) / lower[i][i])
    result = [_ZERO] * size
    for i in reversed(range(size)):
        back = sum((lower[j][i] * result[j] for j in range(i + 1, size)), _ZERO)
        result[i] = (forward[i] - back) / lower[i][i]
    return result


def _closed_bars(bars: Iterable, cls, field: str, now_ms: int) -> dict[int, Mapping]:
    selected = {}
    for raw in bars:
        ts = _integer(raw.get("ts_ms") if isinstance(raw, Mapping) else getattr(raw, "ts_ms", None), "bar ts_ms")
        if ts > now_ms:
            continue
        if ts in selected:
            raise ValueError("duplicate closed bar timestamp")
        selected[ts] = _record(raw, cls)[field]
    return selected


def estimate_factor_model(
    asset_bars: Iterable[AssetReturnBar | Mapping], factor_bars: Iterable[FactorReturnBar | Mapping], *,
    now_ms: int, ridge: Decimal = _DEFAULT_RIDGE, lookback_bars: int = _DEFAULT_LOOKBACK,
    max_bar_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> FactorModel:
    """Fit the latest aligned closed bars with a stable asset/factor universe."""
    now_ms = _integer(now_ms, "now_ms")
    lookback_bars = _integer(lookback_bars, "lookback_bars", 3)
    max_bar_age_ms = _integer(max_bar_age_ms, "max_bar_age_ms")
    assets = _closed_bars(asset_bars, AssetReturnBar, "returns", now_ms)
    factors = _closed_bars(factor_bars, FactorReturnBar, "factors", now_ms)
    timestamps = sorted(assets.keys() | factors.keys())[-lookback_bars:]
    if len(timestamps) < 3 or any(ts not in assets or ts not in factors for ts in timestamps):
        raise ValueError("missing aligned closed bars")
    if now_ms - timestamps[-1] > max_bar_age_ms:
        raise ValueError("stale closed bars")

    with localcontext(_CONTEXT):
        ridge = _nonnegative(ridge, "ridge", positive=True)
        asset_rows = [_vector(assets[ts]) for ts in timestamps]
        factor_rows = [_vector(factors[ts]) for ts in timestamps]
        symbols = sorted(asset_rows[0])
        names = tuple(sorted(factor_rows[0]))
        if len(timestamps) <= len(names):
            raise ValueError("insufficient closed bars for factor count")
        if any(row.keys() != asset_rows[0].keys() for row in asset_rows[1:]) or any(
            row.keys() != factor_rows[0].keys() for row in factor_rows[1:]
        ):
            raise ValueError("missing or changing return vector identifiers")

        columns = [tuple(row[name] for row in factor_rows) for name in names]
        gram = [[_dot(x, y) + (ridge if i == j else _ZERO) for j, y in enumerate(columns)]
                for i, x in enumerate(columns)]
        centered = [_center(col) for col in columns]
        dof = len(timestamps) - 1
        covariance = tuple(tuple(_dot(x, y) / dof for y in centered) for x in centered)
        factor_matrix = tuple(zip(*columns))
        betas = {}
        residual_variances = {}
        for symbol in symbols:
            y = [row[symbol] for row in asset_rows]
            beta = _cholesky(gram, [_dot(x, y) for x in columns])
            residual = _center([actual - _dot(x, beta) for actual, x in zip(y, factor_matrix)])
            betas[symbol] = MappingProxyType(dict(zip(names, beta)))
            residual_variances[symbol] = _dot(residual, residual) / dof
        return FactorModel(timestamps[-1], len(timestamps), names, MappingProxyType(betas),
                           covariance, MappingProxyType(residual_variances), tuple(zip(*centered)))


def _check_model(model: FactorModel, now_ms: int, max_bar_age_ms: int) -> None:
    now_ms = _integer(now_ms, "now_ms")
    max_bar_age_ms = _integer(max_bar_age_ms, "max_bar_age_ms")
    if not isinstance(model, FactorModel):
        raise ValueError("expected a fitted FactorModel")
    ts = _integer(model.as_of_ms, "model as_of_ms")
    if not 0 <= now_ms - ts <= max_bar_age_ms:
        raise ValueError("factor model is stale or from the future")
    names = model.factor_names
    samples = _integer(model.sample_count, "model sample_count", 3)
    if (not isinstance(names, tuple) or not names or any(not isinstance(name, str) for name in names)
            or names != tuple(sorted(set(names))) or samples <= len(names)
            or not isinstance(model.factor_betas, Mapping) or not isinstance(model.residual_variances, Mapping)
            or not model.factor_betas or model.factor_betas.keys() != model.residual_variances.keys()):
        raise ValueError("invalid fitted model dimensions")
    for key in (*names, *model.factor_betas):
        _check_key(key)
        if key != _label(key):
            raise ValueError("invalid fitted model identifier")

    def finite_vector(values, size):
        return (len(values) == size and all(type(value) is Decimal and value.is_finite() for value in values))

    for matrix, row_count in ((model.factor_covariance, len(names)), (model._centered_factors, samples)):
        if (not isinstance(matrix, tuple) or len(matrix) != row_count
                or any(not isinstance(row, tuple) or not finite_vector(row, len(names)) for row in matrix)):
            raise ValueError("invalid fitted factor matrix")
    for symbol, betas in model.factor_betas.items():
        residual = model.residual_variances[symbol]
        if (not isinstance(betas, Mapping) or betas.keys() != set(names) or not finite_vector(betas.values(), len(names))
                or type(residual) is not Decimal or not residual.is_finite() or residual < 0):
            raise ValueError("invalid fitted loadings or residual variance")


def _limits(max_abs_factor_beta, max_factor_variance_share_pct) -> tuple[Decimal, Decimal]:
    beta = _nonnegative(max_abs_factor_beta, "max_abs_factor_beta")
    share = _nonnegative(max_factor_variance_share_pct, "max_factor_variance_share_pct")
    if share > 100:
        raise ValueError("max_factor_variance_share_pct must be at most 100")
    return beta, share


def _systematic(model: FactorModel, betas: Sequence[Decimal]) -> Decimal:
    # The centered sample form of b' Sigma b avoids cancellation near null factors.
    return sum((_dot(row, betas) ** 2 for row in model._centered_factors), _ZERO) / (model.sample_count - 1)


def _share(systematic: Decimal, total: Decimal) -> Decimal:
    return 100 * systematic / total if total else _ZERO


def _portfolio_slice(model, positions, beta_limit, share_limit) -> dict:
    gross = sum((abs(p.notional_usd) for p in positions), _ZERO)
    net = defaultdict(Decimal)
    for position in positions:
        net[position.symbol] += position.notional_usd
    weights = {symbol: amount / gross for symbol, amount in sorted(net.items()) if gross}
    exposures = {name: sum((weight * model.factor_betas[symbol][name] for symbol, weight in weights.items()),
                           _ZERO) for name in model.factor_names}
    systematic = _systematic(model, tuple(exposures.values()))
    residual = sum((weight ** 2 * model.residual_variances[symbol] for symbol, weight in weights.items()), _ZERO)
    total = systematic + residual
    factor_share = _share(systematic, total)
    breaches = [{"metric": "abs_factor_beta", "factor": name, "observed": abs(beta), "limit": beta_limit}
                for name, beta in exposures.items() if abs(beta) > beta_limit]
    if factor_share > share_limit:
        breaches.append({"metric": "factor_variance_share_pct", "observed": factor_share, "limit": share_limit})
    return {"gross_notional_usd": gross, "factor_exposures": exposures, "systematic_variance": systematic,
            "idiosyncratic_variance": residual, "total_variance": total, "factor_variance_share_pct": factor_share,
            "idiosyncratic_alpha_share_pct": 100 - factor_share if total else _ZERO, "mandate_breaches": breaches}


def _decompose(model, positions, beta_limit, share_limit) -> dict:
    book = []
    sleeves = defaultdict(list)
    for raw in positions:
        row = _record(raw, PositionExposure)
        symbol = _label(row["symbol"])
        if symbol not in model.factor_betas:
            raise ValueError("position has no fitted factor model")
        sleeve = _label(row["sleeve"])
        _check_key(sleeve)
        position = PositionExposure(symbol, _decimal(row["notional_usd"], "notional_usd"), sleeve)
        book.append(position)
        sleeves[position.sleeve].append(position)
    if not book:
        raise ValueError("missing portfolio positions")
    book.sort(key=lambda position: (position.symbol, position.sleeve, position.notional_usd))
    sleeve_risk = {
        name: _portfolio_slice(model, sorted(group, key=lambda p: (p.symbol, p.notional_usd)), beta_limit, share_limit)
        for name, group in sorted(sleeves.items())
    }
    return {**_portfolio_slice(model, book, beta_limit, share_limit), "sleeves": sleeve_risk}


def decompose_portfolio_risk(
    model: FactorModel, positions: Iterable[PositionExposure | Mapping], *, now_ms: int,
    max_abs_factor_beta: Decimal = _DEFAULT_BETA_LIMIT,
    max_factor_variance_share_pct: Decimal = _DEFAULT_SHARE_LIMIT, max_bar_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> dict:
    """Report per-bar variance and mandate breaches for the book and its sleeves."""
    _check_model(model, now_ms, max_bar_age_ms)
    with localcontext(_CONTEXT):
        return _decompose(model, positions, *_limits(max_abs_factor_beta, max_factor_variance_share_pct))


@dataclass(frozen=True)
class _Hedge:
    symbol: str
    venue: str
    betas: tuple[Decimal, ...]
    fee_bps: Decimal
    slippage_bps_per_100k: Decimal
    lot: Decimal
    cap: Decimal

    def costs(self, usd: Decimal) -> tuple[Decimal, Decimal]:
        unsigned = abs(usd)
        round_trip = 2 * unsigned / 10_000
        return round_trip * self.fee_bps, round_trip * unsigned * self.slippage_bps_per_100k / 100_000


def _hedges(instruments, names) -> list[_Hedge]:
    hedges = {}
    for raw in instruments:
        row = _record(raw, HedgeInstrument)
        key = (_label(row["symbol"]), _label(row["venue"]))
        if key in hedges:
            raise ValueError("duplicate hedge symbol and venue")
        betas = _vector(row["factor_betas"])
        if betas.keys() != set(names):
            raise ValueError("hedge beta identifiers must match fitted factors")
        liquidity = _nonnegative(row["l2_depth_10bps_usd"], "l2_depth_10bps_usd")
        maximum = _nonnegative(row["max_hedge_notional_usd"], "max_hedge_notional_usd")
        lot = _nonnegative(row["lot_notional_usd"], "lot_notional_usd", positive=True)
        fee = _nonnegative(row["taker_fee_bps"], "taker_fee_bps")
        slip = _nonnegative(row["slippage_bps_per_100k"], "slippage_bps_per_100k")
        cap = (min(liquidity, maximum) // lot) * lot
        hedges[key] = _Hedge(*key, tuple(betas[name] for name in names), fee, slip, lot, cap)
    return [hedge for _, hedge in sorted(hedges.items()) if hedge.cap and any(hedge.betas)]


def _box_solve(matrix, rhs, bounds) -> list[Decimal]:
    """Solve Q h = rhs with symmetric box bounds using a feasible active set."""
    size = len(rhs)
    current = [_ZERO] * size
    fixed: dict[int, Decimal] = {}
    for _ in range(8 * size ** 2 + 1):
        free = [i for i in range(size) if i not in fixed]
        values = _cholesky([[matrix[i][j] for j in free] for i in free],
                           [rhs[i] - sum((matrix[i][j] * value for j, value in fixed.items()), _ZERO)
                            for i in free])
        desired = current.copy()
        hits = []
        for i, value in zip(free, values):
            desired[i] = value
            if abs(value) > bounds[i]:
                edge = bounds[i].copy_sign(value)
                hits.append(((edge - current[i]) / (value - current[i]), i, edge))
        if hits:
            step, index, edge = min(hits)
            for i in free:
                current[i] = max(-bounds[i], min(bounds[i], current[i] + step * (desired[i] - current[i])))
            current[index] = fixed[index] = edge
            continue
        current = desired
        release = []
        for i, edge in fixed.items():
            gradient = _dot(matrix[i], current) - rhs[i]
            signed = gradient if edge > 0 else -gradient
            if signed > max(abs(rhs[i]), abs(matrix[i][i] * edge)) * Decimal("1e-50"):
                release.append((signed, i))
        if not release:
            return current
        del fixed[max(release)[1]]
    raise ValueError("hedge quadratic failed to converge")


def _round_lot(amount: Decimal, hedge: _Hedge, round_up: bool) -> Decimal:
    lots = abs(amount) // hedge.lot
    rounded = lots * hedge.lot
    if round_up and rounded < abs(amount):
        rounded += hedge.lot
    return min(hedge.cap, rounded).copy_sign(amount)


def _safe_sequence(model, initial, hedges, amounts, gross):
    """Keep only executable prefixes with strictly decreasing systematic variance."""
    pending = {i: amount for i, amount in enumerate(amounts) if amount}
    portfolio = initial
    variance = _systematic(model, initial)
    ordered = []
    while pending:
        candidates = []
        for i, amount in pending.items():
            weight = amount / gross
            betas = tuple(beta + weight * loading for beta, loading in zip(portfolio, hedges[i].betas))
            candidates.append((_systematic(model, betas), i, betas))
        new_variance, index, betas = min(candidates)
        if new_variance >= variance:
            break
        ordered.append((index, pending.pop(index)))
        portfolio, variance = betas, new_variance
    return ordered, portfolio, variance


def _target_shortfall(betas, beta_limit):
    return sum((max(_ZERO, abs(beta) - beta_limit) ** 2 for beta in betas), _ZERO)


def _choose_basket(model, initial, hedges, gross, beta_limit, reduce_only):
    cov = model.factor_covariance
    trace = sum((row[i] for i, row in enumerate(cov)), _ZERO)
    weight = [[(cov[i][j] / trace if trace else _ZERO) + (i == j) for j in range(len(initial))]
              for i in range(len(initial))]
    weighted = [[_dot(row, hedge.betas) for row in weight] for hedge in hedges]
    gram = [[_dot(hedge.betas, vector) for vector in weighted] for hedge in hedges]
    rhs = [-_dot(initial, vector) for vector in weighted]
    caps = [hedge.cap / gross for hedge in hedges]
    # Fit the cost proxy at executable capacity and keep C positive for free legs.
    penalty = [sum(hedge.costs(hedge.cap), _ZERO) / gross / cap ** 2 + Decimal("1e-12")
               for hedge, cap in zip(hedges, caps)]

    def score(plan):
        trades, exposures, variance = plan
        objective = _dot(exposures, [_dot(row, exposures) for row in weight])
        objective += sum((penalty[i] * (amount / gross) ** 2 for i, amount in trades), _ZERO)
        cost = sum((sum(hedges[i].costs(amount), _ZERO) for i, amount in trades), _ZERO)
        shortfall = _target_shortfall(exposures, beta_limit)
        return (shortfall, variance, objective, cost) if reduce_only else (shortfall, objective, cost)

    best = ([], initial, _systematic(model, initial))
    best_score = score(best)
    # Increase exposure priority when fees and the mandate compete. Among candidates
    # meeting the bounds, use the original cost-weighted objective to rank plans.
    for pressure in (1, 100, 10_000):
        matrix = [[value + (penalty[i] / pressure if i == j else _ZERO) for j, value in enumerate(row)]
                  for i, row in enumerate(gram)]
        continuous = _box_solve(matrix, rhs, caps)
        for round_up in (False, True):
            lots = [_round_lot(value * gross, hedge, round_up) for value, hedge in zip(continuous, hedges)]
            plan = _safe_sequence(model, initial, hedges, lots, gross)
            candidate_score = score(plan)
            if candidate_score < best_score:
                best, best_score = plan, candidate_score
        if best_score[0] == 0 and not reduce_only:
            break
    return best


def _solve(model, risk, instruments, beta_limit, defcon_level) -> dict:
    if defcon_level not in _DEFCON:
        raise ValueError("unknown defcon_level")
    reduce_only = defcon_level in (DEFCON_2_SEVERE, DEFCON_1_EMERGENCY)
    hedges = _hedges(instruments, model.factor_names)
    gross = risk["gross_notional_usd"]
    pre = risk["systematic_variance"]
    initial = tuple(risk["factor_exposures"].values())
    trades, exposures, post = [], initial, pre
    if hedges and pre and gross:
        trades, exposures, post = _choose_basket(model, initial, hedges, gross, beta_limit, reduce_only)
    trade_rows = []
    for index, amount in trades:
        hedge = hedges[index]
        fee, slip = hedge.costs(amount)
        trade_rows.append({"symbol": hedge.symbol, "venue": hedge.venue, "notional_usd": amount,
                           "fee_usd": fee, "slippage_usd": slip, "dry_run_only": True,
                           "requires_owner_approval": True})
    residual = risk["idiosyncratic_variance"]
    return {
        "defcon_level": defcon_level, "reduce_only": reduce_only,
        "pre_hedge_factor_betas": risk["factor_exposures"],
        "post_hedge_factor_betas": dict(zip(model.factor_names, exposures)),
        "pre_hedge_factor_share_pct": risk["factor_variance_share_pct"],
        "post_hedge_factor_share_pct": _share(post, post + residual),
        "pre_hedge_systematic_variance": pre, "post_hedge_systematic_variance": post,
        "variance_reduction_pct": 100 * (pre - post) / pre if pre else _ZERO,
        "factor_bounds_met": all(abs(beta) <= beta_limit for beta in exposures),
        "estimated_hedge_cost_usd": sum((row["fee_usd"] + row["slippage_usd"] for row in trade_rows), _ZERO),
        "hedge_trades": trade_rows,
    }


def solve_hedge_basket(
    model: FactorModel, positions: Iterable[PositionExposure | Mapping],
    hedge_instruments: Iterable[HedgeInstrument | Mapping], *, now_ms: int,
    max_abs_factor_beta: Decimal = _DEFAULT_BETA_LIMIT, defcon_level: str = DEFCON_5_CALM,
    max_bar_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> dict:
    """Propose signed dry-run notionals with systematic variance reduction in percent."""
    _check_model(model, now_ms, max_bar_age_ms)
    with localcontext(_CONTEXT):
        beta = _nonnegative(max_abs_factor_beta, "max_abs_factor_beta")
        risk = _decompose(model, positions, beta, _DEFAULT_SHARE_LIMIT)
        return _solve(model, risk, hedge_instruments, beta, defcon_level)


def _json_value(value):
    if isinstance(value, Decimal):
        return str(value.normalize()) if value else "0"
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _canonical_bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _digest(value) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def build_factor_hedge_snapshot(
    asset_bars: Iterable[AssetReturnBar | Mapping], factor_bars: Iterable[FactorReturnBar | Mapping],
    positions: Iterable[PositionExposure | Mapping], hedge_instruments: Iterable[HedgeInstrument | Mapping], *,
    now_ms: int, ridge: Decimal = _DEFAULT_RIDGE, lookback_bars: int = _DEFAULT_LOOKBACK,
    max_bar_age_ms: int = _DEFAULT_MAX_AGE_MS, max_abs_factor_beta: Decimal = _DEFAULT_BETA_LIMIT,
    max_factor_variance_share_pct: Decimal = _DEFAULT_SHARE_LIMIT, defcon_level: str = DEFCON_5_CALM,
) -> dict:
    """Build a canonical JSON-ready snapshot, raising on invalid telemetry."""
    model = estimate_factor_model(asset_bars, factor_bars, now_ms=now_ms, ridge=ridge,
                                  lookback_bars=lookback_bars, max_bar_age_ms=max_bar_age_ms)
    with localcontext(_CONTEXT):
        beta, share = _limits(max_abs_factor_beta, max_factor_variance_share_pct)
        risk = _decompose(model, positions, beta, share)
        basket = _solve(model, risk, hedge_instruments, beta, defcon_level)
        warnings = []
        if basket["hedge_trades"]:
            warnings.append("POST_HEDGE_RESIDUAL_VARIANCE_HELD_CONSTANT")
        if not basket["factor_bounds_met"]:
            warnings.append("FACTOR_BOUNDS_UNMET")
            if not basket["hedge_trades"]:
                warnings.append("NO_RISK_REDUCING_HEDGE")
        breaches = [{"scope": "portfolio", **item} for item in risk.pop("mandate_breaches")]
        for sleeve, sleeve_risk in risk["sleeves"].items():
            breaches.extend({"scope": "sleeve", "sleeve": sleeve, **item} for item in sleeve_risk["mandate_breaches"])
        payload = _json_value({
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED, "now_ms": now_ms,
            "summary": {"model_as_of_ms": model.as_of_ms, "sample_count": model.sample_count,
                        "gross_notional_usd": risk.pop("gross_notional_usd"), "sleeve_count": len(risk["sleeves"])},
            "factor_exposures": risk.pop("factor_exposures"), "variance_decomposition": risk,
            "mandate_breaches": breaches, "hedge_basket": basket, "risk_warnings": warnings,
        })
        return {**payload, "content_sha256": _digest(payload)}


def _check_json(value) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check_key(key)
            _check_json(key)
            _check_json(item)
    elif isinstance(value, list):
        for item in value:
            _check_json(item)
    elif isinstance(value, str):
        if _ADDRESS.search(value):
            raise ValueError("unmasked telemetry address")
    elif type(value) not in (bool, int):
        raise ValueError("non-canonical snapshot value")


def verify_factor_hedge_snapshot(snapshot: Mapping) -> bool:
    """Check canonical content and paper-only invariants with a SHA-256 digest."""
    fields = {"schema", "paper_shadow_only", "live_order_capable", "three_plane_isolated", "now_ms",
              "summary", "factor_exposures", "variance_decomposition", "mandate_breaches", "hedge_basket",
              "risk_warnings", "content_sha256"}
    if (not isinstance(snapshot, Mapping) or snapshot.keys() != fields or snapshot["schema"] != SCHEMA
            or snapshot["paper_shadow_only"] is not True or snapshot["live_order_capable"] is not False
            or snapshot["three_plane_isolated"] is not True):
        return False
    payload = dict(snapshot)
    digest = payload.pop("content_sha256")
    if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        return False
    if (any(not isinstance(payload[key], dict) for key in
            ("summary", "factor_exposures", "variance_decomposition", "hedge_basket"))
            or any(not isinstance(payload[key], list) for key in ("mandate_breaches", "risk_warnings"))):
        return False
    trades = payload["hedge_basket"].get("hedge_trades")
    if not isinstance(trades, list) or any(not isinstance(trade, dict) or trade.get("dry_run_only") is not True
                                          or trade.get("requires_owner_approval") is not True for trade in trades):
        return False
    try:
        _integer(payload["now_ms"], "now_ms")
        _check_json(payload)
        return hmac.compare_digest(digest, _digest(payload))
    except (TypeError, ValueError, RecursionError):
        return False


def factor_hedge_digest_series(
    bars: Iterable[Mapping], positions: Iterable[PositionExposure | Mapping],
    hedge_instruments: Iterable[HedgeInstrument | Mapping], *, lookback_bars: int = _DEFAULT_LOOKBACK, **options,
) -> list[int]:
    """Hash each arriving {ts_ms, returns, factors} prefix as a replay-harness integer.

    Positions and hedge metadata are fixed inputs known before the first frame.
    Invalid frames reset the lookback window. An unavailable fit emits a stable
    sentinel digest through warm-up rather than borrowing later observations.
    """
    lookback_bars = _integer(lookback_bars, "lookback_bars", 3)
    assets: deque[AssetReturnBar] = deque(maxlen=lookback_bars)
    factors: deque[FactorReturnBar] = deque(maxlen=lookback_bars)
    positions, hedge_instruments = tuple(positions), tuple(hedge_instruments)
    last = -1
    unavailable = int(_digest({"schema": SCHEMA, "risk_warnings": ["FACTOR_MODEL_UNAVAILABLE"]}), 16)
    result = []
    for row in bars:
        try:
            if not isinstance(row, Mapping) or row.keys() != {"ts_ms", "returns", "factors"}:
                raise ValueError("invalid replay frame")
            ts = _integer(row["ts_ms"], "ts_ms", last + 1)
            asset = AssetReturnBar(ts, _vector(row["returns"]))
            factor = FactorReturnBar(ts, _vector(row["factors"]))
        except ValueError:
            assets.clear()
            factors.clear()
            result.append(unavailable)
            continue
        last = ts
        assets.append(asset)
        factors.append(factor)
        try:
            snapshot = build_factor_hedge_snapshot(assets, factors, positions, hedge_instruments, now_ms=ts,
                                                   lookback_bars=lookback_bars, **options)
        except (ValueError, ArithmeticError):
            result.append(unavailable)
        else:
            result.append(int(snapshot["content_sha256"], 16))
    return result


# ---------------------------------------------------------------------------
# Wave 30-A Opt-In Hooks: Quarantine-Aware Hedge Routing & Mesh Signal Export
# ---------------------------------------------------------------------------

_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_DRIFT_TOKEN_RE = re.compile(r"(?<![a-z0-9])drift(?:[_-]?(?:v[0-9]+|perp|protocol|dex|solana))?(?![a-z0-9])", re.IGNORECASE)
_MESH_DEFCON_MAP = {
    "DEFCON_5_NOMINAL": DEFCON_5_CALM,
    "DEFCON_4_GUARDED": DEFCON_4_GUARDED,
    "DEFCON_3_ELEVATED": DEFCON_3_ELEVATED,
    "DEFCON_2_SEVERE": DEFCON_2_SEVERE,
    "DEFCON_1_LOCKDOWN": DEFCON_1_EMERGENCY,
    DEFCON_5_CALM: DEFCON_5_CALM,
    DEFCON_4_GUARDED: DEFCON_4_GUARDED,
    DEFCON_3_ELEVATED: DEFCON_3_ELEVATED,
    DEFCON_2_SEVERE: DEFCON_2_SEVERE,
    DEFCON_1_EMERGENCY: DEFCON_1_EMERGENCY,
}


def _is_quarantined_or_drift_venue(venue: str, quarantined: frozenset[str]) -> bool:
    norm = venue.strip().lower()
    if norm in quarantined:
        return True
    if _DRIFT_PROGRAM_ID in venue or _DRIFT_TOKEN_RE.search(venue):
        return True
    return False


def solve_mesh_aware_hedge_basket(
    model: FactorModel,
    positions: Iterable[PositionExposure | Mapping],
    hedge_instruments: Iterable[HedgeInstrument | Mapping],
    *,
    now_ms: int,
    max_abs_factor_beta: Decimal = _DEFAULT_BETA_LIMIT,
    defcon_level: str = DEFCON_5_CALM,
    quarantined_venues: Iterable[str] = (),
    max_bar_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> dict:
    """Opt-in Wave 30-A hook: solve dry-run hedge basket excluding quarantined & Drift venues."""
    _check_model(model, now_ms, max_bar_age_ms)
    if not isinstance(defcon_level, str) or defcon_level not in _MESH_DEFCON_MAP:
        raise ValueError("unknown defcon_level")
    mapped_defcon = _MESH_DEFCON_MAP[defcon_level]
    q_set: set[str] = set()
    for venue in quarantined_venues:
        lbl = _label(venue)
        _check_key(lbl)
        q_set.add(lbl.lower())
    quarantined_frozen = frozenset(q_set)

    eligible_raw = []
    excluded_venues: set[str] = set()
    eligible_venues: set[str] = set()
    for inst in hedge_instruments:
        row = _record(inst, HedgeInstrument)
        v_label = _label(row["venue"])
        if _is_quarantined_or_drift_venue(v_label, quarantined_frozen):
            excluded_venues.add(v_label.lower())
            continue
        eligible_venues.add(v_label.lower())
        eligible_raw.append(row)

    with localcontext(_CONTEXT):
        beta = _nonnegative(max_abs_factor_beta, "max_abs_factor_beta")
        risk = _decompose(model, positions, beta, _DEFAULT_SHARE_LIMIT)
        basket = _solve(model, risk, eligible_raw, beta, mapped_defcon)
        unhedged_breaches = {
            factor: val
            for factor, val in basket["post_hedge_factor_betas"].items()
            if abs(val) > beta
        }
        return {
            **basket,
            "mesh_defcon": defcon_level,
            "excluded_quarantined_venues": sorted(excluded_venues),
            "eligible_hedge_venues": sorted(eligible_venues),
            "quarantine_blocked_all_hedges": bool(excluded_venues) and not eligible_raw,
            "unhedged_beta_breaches": unhedged_breaches,
            "gross_reduction_fallback_required": bool(unhedged_breaches) and (not eligible_raw or not basket["factor_bounds_met"]),
            "reduce_only_always_allowed": True,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
        }


def extract_factor_hedge_mesh_signal(
    snapshot: Mapping,
    *,
    quarantined_venues: Iterable[str] = (),
) -> dict:
    """Opt-in Wave 30-A hook: verify and extract a Pillar 4 factor-hedge signal from a snapshot."""
    if not verify_factor_hedge_snapshot(snapshot):
        raise ValueError("factor hedge snapshot failed canonical verification")
    q_set = frozenset(_label(v).lower() for v in quarantined_venues)
    with localcontext(_CONTEXT):
        exposures = {k: _decimal(v, f"factor_exposures[{k}]") for k, v in snapshot["factor_exposures"].items()}
        basket = snapshot["hedge_basket"]
        post_betas = {k: _decimal(v, f"post_hedge_factor_betas[{k}]") for k, v in basket["post_hedge_factor_betas"].items()}
        gross = _nonnegative(snapshot["summary"]["gross_notional_usd"], "gross_notional_usd")
        var_share = _nonnegative(snapshot["variance_decomposition"]["factor_variance_share_pct"], "factor_variance_share_pct")
        trades = basket["hedge_trades"]
        kept_trades = []
        excluded_venues: set[str] = set()
        for trade in trades:
            v = str(trade["venue"])
            if _is_quarantined_or_drift_venue(v, q_set):
                excluded_venues.add(v.lower())
            else:
                kept_trades.append(dict(trade))
        return {
            "pillar": "factor_hedge",
            "source_schema": SCHEMA,
            "timestamp_ms": int(snapshot["now_ms"]),
            "model_as_of_ms": int(snapshot["summary"]["model_as_of_ms"]),
            "gross_notional_usd": gross,
            "factor_exposures": exposures,
            "post_hedge_factor_betas": post_betas,
            "factor_variance_share_pct": var_share,
            "factor_bounds_met": bool(basket["factor_bounds_met"]) and not excluded_venues,
            "mandate_breaches": list(snapshot["mandate_breaches"]),
            "proposed_hedge_trades": kept_trades,
            "excluded_quarantined_venues": sorted(excluded_venues),
            "risk_warnings": list(snapshot["risk_warnings"]),
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
        }


def _offline_sample() -> dict:
    epoch = 1_767_355_200_000
    assets = []
    factors = []
    for i, (market, carry) in enumerate(((1, 1), (-1, 1), (1, -1), (-1, -1))):
        ts = epoch + i * 3_600_000
        factors.append(FactorReturnBar(ts, {"BTC_MARKET": Decimal(market) / 100,
                                           "FUNDING_CARRY": Decimal(carry) / 1000}))
        assets.append(AssetReturnBar(ts, {"DEMO": Decimal(2 * market + carry) / 100}))
    positions = [PositionExposure("DEMO", Decimal(10_000), "sample")]
    hedges = [HedgeInstrument("BTC-HEDGE", "PAPER", {"BTC_MARKET": Decimal(1), "FUNDING_CARRY": _ZERO},
                              Decimal(5), Decimal(2), Decimal(30_000), Decimal(30_000), Decimal(10))]
    return build_factor_hedge_snapshot(assets, factors, positions, hedges, now_ms=factors[-1].ts_ms)


def _write_snapshot(path: Path, snapshot: Mapping) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                delete=False) as file:
            temporary = Path(file.name)
            file.write(_canonical_bytes(snapshot) + b"\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    with localcontext(_CONTEXT):
        _write_snapshot(args.out, _offline_sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
