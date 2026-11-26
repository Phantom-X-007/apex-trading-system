"""Offline European options surface and tail-risk analytics over as-of quotes.

Use USD spot/strikes and UTC epoch milliseconds (quote availability time), with
ACT/365 and continuously compounded rates r and q. Black-Scholes-Merton uses
d1 = (log(S/K) + (r - q + IV²/2)T)/(IV sqrt(T)) and d2 = d1 - IV sqrt(T).
Greeks are per underlying unit, with vega per unit IV and theta per calendar
year. Quote marks and snapshot model prices are USD per option contract.

The positioning proxy assumes dealers are long calls and short puts. Signed
GEX per 1% spot move is +/- gamma * OI contracts * contract size * spot² * .01.
The flip is the closest bracketed sign-change root on the 70%-130% spot sweep,
with expiry and IV held fixed. Walls use total contracts across expiries and venues.
Front-expiry max pain minimizes contract-size-weighted intrinsic payout.

ATM uses the nearest forward strike, and wings interpolate by signed spot
delta with a nearest-quote fallback. Equal coordinates average the quote IVs.
30-day IV interpolates total variance inside the available expiries. VRP is
30-day implied less trailing realized volatility, in vol points. Spot and RV
are supplied as of now_ms, with RV supplied as an annualized fraction.

Hedges size each underlying separately to hedge_ratio times supplied equity
at current spot. Cost uses a supplied mark or the model price as an indicative
premium. Shock payoffs use intrinsic at expiry and fractional theoretical
contracts. Score = gross payoff/premium at -25% divided by annualized premium
spend as a percentage of equity. Results are indicative research estimates.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, InvalidOperation, localcontext
import hashlib
import json
import math


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.vol_surface.v1"

_CONTEXT = Context(prec=50, Emax=MAX_EMAX, Emin=MIN_EMIN)
_ZERO = Decimal(0)
_ONE = Decimal(1)
_DAY_MS = 86_400_000
_YEAR_MS = 365 * _DAY_MS
_MAX_MS = 2**63 - 1
_GEX_MOVE = Decimal("0.01")
_IV_MIN, _IV_MAX = Decimal("0.01"), Decimal("5.00")
_SHOCKS = (Decimal("-0.15"), Decimal("-0.25"), Decimal("-0.40"))
_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_LN_10 = math.log(10.0)


@dataclass(frozen=True)
class OptionQuote:
    underlying: str
    venue: str
    expiry_ms: int
    strike: Decimal
    opt_type: str
    bid_iv: Decimal | None
    ask_iv: Decimal | None
    mark_iv: Decimal
    open_interest_contracts: Decimal
    contract_size: Decimal = _ONE
    mark_px_usd: Decimal | None = None
    ts_ms: int = 0


@dataclass(frozen=True)
class VolSurfaceConfig:
    max_quote_age_ms: int = 60_000
    r: Decimal = _ZERO
    q: Decimal = _ZERO
    hedge_ratio: Decimal = _ONE
    max_annualized_carry_cost_pct: Decimal = Decimal(5)
    gamma_grid_steps: int = 240


@dataclass(frozen=True)
class BlackScholesGreeks:
    delta: Decimal
    gamma: Decimal
    vega: Decimal
    theta: Decimal
    price_usd: Decimal


def _number(value: object, field: str, *, positive: bool = False, nonnegative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float, str)):
        raise ValueError(f"invalid_{field}")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"invalid_{field}") from None
    # The model must be able to represent prices, inputs and scaled Greeks.
    if not result.is_finite() or (result and not -300 <= result.adjusted() <= 300):
        raise ValueError(f"invalid_{field}")
    if (positive and result <= 0) or (nonnegative and result < 0):
        raise ValueError(f"invalid_{field}")
    return result if result else _ZERO


def _clock(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_MS:
        raise ValueError(f"invalid_{field}")
    return value


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _model_decimal(value: float) -> Decimal:
    if not math.isfinite(value):
        raise ValueError("invalid_model_output")
    # Significant digits preserve small gammas used in large-notional GEX.
    return Decimal(format(value, ".15g")) if value else _ZERO


def _cdf(value: float) -> float:
    return math.erfc(-value / _SQRT_2) * 0.5


class _BlackScholes:
    """Precompute spot-independent factors once for pricing and the GEX sweep."""

    def __init__(self, strike: Decimal, years: Decimal, iv: Decimal, r: Decimal, q: Decimal):
        self.strike, time, self.iv, self.r, self.q = map(float, (strike, years, iv, r, q))
        self.sqrt_time = math.sqrt(time)
        self.vol_time = self.iv * self.sqrt_time
        self.drift = (self.r - self.q + self.iv**2 / 2) * time
        self.df = math.exp(-self.r * time)
        self.dq = math.exp(-self.q * time)
        if not (self.df and self.dq and self.vol_time and math.isfinite(self.drift)):
            raise ValueError("invalid_model_output")

    def _d1_density(self, spot: float) -> tuple[float, float]:
        ratio = spot / self.strike
        log_moneyness = math.log(ratio) if 0 < ratio < math.inf else math.log(spot) - math.log(self.strike)
        d1 = (log_moneyness + self.drift) / self.vol_time
        density = math.exp(-0.5 * d1 * d1) / _SQRT_2PI
        return d1, density

    def _gamma(self, spot: float, d1: float, density: float) -> Decimal:
        gamma = (self.dq * density / self.vol_time) / spot
        if abs(d1) < 37 and 0 < gamma < math.inf:
            return _model_decimal(gamma)
        # Near expiry, binary normal densities can underflow across multiple
        # adjacent strikes. Convert the log gamma to a Decimal mantissa and
        # exponent so the GEX grid can still distinguish their relative sizes.
        log_gamma = (-0.5 * d1 * d1 + math.log(self.dq) - math.log(self.vol_time)
                     - math.log(spot) - math.log(_SQRT_2PI)) / _LN_10
        if log_gamma < MIN_EMIN + 1000:
            return _ZERO
        exponent = math.floor(log_gamma)
        return _model_decimal(10.0 ** (log_gamma - exponent)).scaleb(exponent, context=_CONTEXT)

    def gamma(self, spot: float) -> Decimal:
        d1, density = self._d1_density(spot)
        return self._gamma(spot, d1, density)

    def greeks(self, spot: float, opt_type: str) -> BlackScholesGreeks:
        d1, density = self._d1_density(spot)
        d2 = d1 - self.vol_time
        sign = 1 if opt_type == "call" else -1
        nd1, nd2 = _cdf(sign * d1), _cdf(sign * d2)
        discounted_spot, discounted_strike = spot * self.dq, self.strike * self.df
        delta = sign * self.dq * nd1
        vega = discounted_spot * density * self.sqrt_time
        theta = (-discounted_spot * density * self.iv / (2 * self.sqrt_time)
                 + sign * (self.q * discounted_spot * nd1 - self.r * discounted_strike * nd2))
        price = sign * (discounted_spot * nd1 - discounted_strike * nd2)
        return BlackScholesGreeks(
            delta=_model_decimal(delta), gamma=self._gamma(spot, d1, density),
            vega=_model_decimal(vega), theta=_model_decimal(theta),
            price_usd=max(_ZERO, _model_decimal(price)),
        )


def black_scholes(
    spot: Decimal, strike: Decimal, t_years: Decimal, iv: Decimal, opt_type: str,
    *, r: Decimal = _ZERO, q: Decimal = _ZERO,
) -> BlackScholesGreeks:
    """Price one underlying unit and return analytical Greeks as Decimals."""
    if opt_type not in ("call", "put"):
        raise ValueError("invalid_opt_type")
    s = _number(spot, "spot", positive=True)
    k = _number(strike, "strike", positive=True)
    t = _number(t_years, "t_years", positive=True)
    vol = _number(iv, "iv", positive=True)
    rate, carry = _number(r, "r"), _number(q, "q")
    try:
        return _BlackScholes(k, t, vol, rate, carry).greeks(float(s), opt_type)
    except ArithmeticError:
        raise ValueError("invalid_model_output") from None


@dataclass(frozen=True)
class _PricedQuote:
    quote: OptionQuote
    greeks: BlackScholesGreeks
    model: _BlackScholes


def _parse_quote(raw: OptionQuote | Mapping, now_ms: int, max_age: int) -> OptionQuote:
    if isinstance(raw, Mapping):
        try:
            raw = OptionQuote(**raw)
        except TypeError:
            raise ValueError("invalid_quote") from None
    if not isinstance(raw, OptionQuote):
        raise ValueError("invalid_quote")
    if not _label(raw.underlying):
        raise ValueError("invalid_underlying")
    if not _label(raw.venue):
        raise ValueError("invalid_venue")
    if raw.opt_type not in ("call", "put"):
        raise ValueError("invalid_opt_type")
    expiry = _clock(raw.expiry_ms, "expiry_ms")
    ts = _clock(raw.ts_ms, "ts_ms")
    if expiry <= now_ms:
        raise ValueError("expired_quote")
    if ts > now_ms:
        raise ValueError("future_quote")
    if now_ms - ts > max_age:
        raise ValueError("stale_quote")
    mark_iv = _number(raw.mark_iv, "mark_iv")
    if not _IV_MIN <= mark_iv <= _IV_MAX:
        raise ValueError("invalid_mark_iv")
    bid = None if raw.bid_iv is None else _number(raw.bid_iv, "bid_iv", nonnegative=True)
    ask = None if raw.ask_iv is None else _number(raw.ask_iv, "ask_iv", nonnegative=True)
    if bid is not None and ask is not None and bid > ask:
        raise ValueError("inverted_iv_spread")
    mark_px = None if raw.mark_px_usd is None else _number(raw.mark_px_usd, "mark_px_usd", nonnegative=True)
    return replace(
        raw, strike=_number(raw.strike, "strike", positive=True), bid_iv=bid, ask_iv=ask, mark_iv=mark_iv,
        open_interest_contracts=_number(raw.open_interest_contracts, "open_interest_contracts", nonnegative=True),
        contract_size=_number(raw.contract_size, "contract_size", positive=True), mark_px_usd=mark_px,
    )


def _rejection(raw: object, reason: str) -> dict:
    row = {"reason": reason}
    if isinstance(raw, OptionQuote):
        raw = vars(raw)
    if isinstance(raw, Mapping):
        for field in ("underlying", "venue", "opt_type"):
            value = raw.get(field)
            if _label(value):
                row[field] = value
        for field in ("expiry_ms", "ts_ms", "strike"):
            try:
                row[field] = _number(raw.get(field), field) if field == "strike" else _clock(raw.get(field), field)
            except ValueError:
                continue
    return row


def _priced_chains(spots, quotes, now_ms, cfg, rejections) -> dict[str, list[_PricedQuote]]:
    instruments = defaultdict(list)
    for raw in quotes:
        try:
            quote = _parse_quote(raw, now_ms, cfg.max_quote_age_ms)
            if quote.underlying not in spots:
                raise ValueError("missing_spot")
        except ValueError as exc:
            rejections.append(_rejection(raw, str(exc)))
            continue
        key = (quote.underlying, quote.expiry_ms, quote.strike, quote.opt_type, quote.venue)
        instruments[key].append(quote)

    chains = defaultdict(list)
    for key in sorted(instruments):
        rows = instruments[key]
        newest = max(q.ts_ms for q in rows)
        latest = [q for q in rows if q.ts_ms == newest]
        rejections.extend(_rejection(q, "superseded_quote") for q in rows if q.ts_ms < newest)
        quote = latest[0]
        if any(q != quote for q in latest[1:]):
            rejections.extend(_rejection(q, "conflicting_quote") for q in latest)
            continue
        rejections.extend(_rejection(q, "duplicate_quote") for q in latest[1:])
        try:
            years = Decimal(quote.expiry_ms - now_ms) / _YEAR_MS
            model = _BlackScholes(quote.strike, years, quote.mark_iv, cfg.r, cfg.q)
            greeks = model.greeks(float(spots[quote.underlying]), quote.opt_type)
        except (ArithmeticError, ValueError):
            rejections.append(_rejection(quote, "invalid_model_output"))
            continue
        chains[quote.underlying].append(_PricedQuote(quote, greeks, model))
    return chains


def _interpolate(points: Mapping[Decimal, list[Decimal]], target: Decimal) -> Decimal | None:
    if not points:
        return None
    xs = sorted(points)
    upper = bisect_left(xs, target)
    hi, lo = xs[min(upper, len(xs) - 1)], xs[max(upper - 1, 0)]
    hi_iv = sum(points[hi], _ZERO) / len(points[hi])
    if target >= hi or lo == hi:
        return hi_iv
    lo_iv = sum(points[lo], _ZERO) / len(points[lo])
    return lo_iv + (hi_iv - lo_iv) * (target - lo) / (hi - lo)


def _expiry_bucket(spot, expiry, now_ms, cfg, chain) -> dict:
    dte = Decimal(expiry - now_ms) / _DAY_MS
    forward = spot * ((cfg.r - cfg.q) * dte / 365).exp()
    strike_ivs = defaultdict(list)
    delta_ivs = {"call": defaultdict(list), "put": defaultdict(list)}
    contracts = []
    for point in chain:
        quote, greeks = point.quote, point.greeks
        strike_ivs[quote.strike].append(quote.mark_iv)
        delta_ivs[quote.opt_type][greeks.delta].append(quote.mark_iv)
        contracts.append({**asdict(quote), **asdict(greeks), "price_usd": greeks.price_usd * quote.contract_size})
    atm_strike = min(strike_ivs, key=lambda strike: (abs(strike - forward), strike))
    atm = sum(strike_ivs[atm_strike], _ZERO) / len(strike_ivs[atm_strike])
    call_iv = _interpolate(delta_ivs["call"], Decimal("0.25"))
    put_iv = _interpolate(delta_ivs["put"], Decimal("-0.25"))
    has_wings = call_iv is not None and put_iv is not None
    return {
        "expiry_ms": expiry, "dte_days": dte, "forward_usd": forward, "atm_strike": atm_strike,
        "atm_iv": atm, "call_25d_iv": call_iv, "put_25d_iv": put_iv,
        "rr25_vol_pts": (call_iv - put_iv) * 100 if has_wings else None,
        "bf25_vol_pts": ((call_iv + put_iv) / 2 - atm) * 100 if has_wings else None,
        "contracts": contracts,
    }


def _atm_30d(expiries: list[dict]) -> Decimal | None:
    variances = {row["dte_days"]: [row["dte_days"] * row["atm_iv"]**2] for row in expiries}
    if not variances or not min(variances) <= 30 <= max(variances):
        return None
    return (_interpolate(variances, Decimal(30)) / 30).sqrt()


def _regime(net: Decimal, has_data: bool) -> str:
    if net > 0:
        return "POSITIVE_GAMMA_PIN"
    if net < 0:
        return "NEGATIVE_GAMMA_ACCEL"
    return "NEUTRAL_GAMMA" if has_data else "NO_DATA"


def _zero_gamma_flip(spot, chain, steps) -> Decimal | None:
    weights = {}
    for point in chain:
        quote = point.quote
        key = (quote.expiry_ms, quote.strike, quote.mark_iv)
        model, weight = weights.get(key, (point.model, _ZERO))
        size = quote.open_interest_contracts * quote.contract_size
        weights[key] = (model, weight + (size if quote.opt_type == "call" else -size))
    terms = [(model, weight) for model, weight in weights.values() if weight]
    if not any(weight > 0 for _, weight in terms) or not any(weight < 0 for _, weight in terms):
        return None

    roots = []
    previous_x, previous_gex, zero_x = None, None, None
    zero_count = 0
    for step in range(steps + 1):
        x = spot * (Decimal("0.70") + Decimal("0.60") * step / steps)
        x_float = float(x)
        # The positive spot² factor is required for interpolation in GEX units.
        net = sum((model.gamma(x_float) * weight for model, weight in terms), _ZERO) * x**2 * _GEX_MOVE
        if not net:
            if zero_count == 0:
                zero_x = x
            zero_count += 1
            continue
        if previous_gex is not None and (net > 0) != (previous_gex > 0) and zero_count <= 1:
            root = zero_x if zero_x is not None else previous_x - previous_gex * (x - previous_x) / (net - previous_gex)
            roots.append(root)
        previous_x, previous_gex, zero_x, zero_count = x, net, None, 0
    return min(roots, key=lambda root: (abs(root - spot), root), default=None)


def _max_pain(front: list[_PricedQuote]) -> Decimal | None:
    weights = defaultdict(Decimal)
    slope = _ZERO
    for point in front:
        quote = point.quote
        units = quote.open_interest_contracts * quote.contract_size
        weights[quote.strike] += units
        if quote.opt_type == "put":
            slope -= units
    if not any(weights.values()):
        return None
    # At each strike the payout slope increases by all open underlying units
    # at that strike. The first nonnegative slope gives the lowest minimizer.
    for strike in sorted(weights):
        slope += weights[strike]
        if slope >= 0:
            return strike
    return None


def _dealer_gamma(spot, chain, front, steps) -> dict:
    strikes = {}
    scale = spot**2 * _GEX_MOVE
    for point in chain:
        quote = point.quote
        row = strikes.setdefault(quote.strike, {
            "strike": quote.strike, "call_gex_usd": _ZERO, "put_gex_usd": _ZERO,
            "call_oi_contracts": _ZERO, "put_oi_contracts": _ZERO,
        })
        gex = point.greeks.gamma * quote.open_interest_contracts * quote.contract_size * scale
        side = quote.opt_type
        row[f"{side}_gex_usd"] += gex if side == "call" else -gex
        row[f"{side}_oi_contracts"] += quote.open_interest_contracts
    rows = [strikes[strike] for strike in sorted(strikes)]
    for row in rows:
        row["net_gex_usd"] = row["call_gex_usd"] + row["put_gex_usd"]
    total = sum((row["net_gex_usd"] for row in rows), _ZERO)
    walls = {}
    for side in ("call", "put"):
        field = f"{side}_oi_contracts"
        leader = max(rows, key=lambda row: row[field], default=None)
        walls[f"{side}_wall_strike"] = leader["strike"] if leader and leader[field] > 0 else None
    return {
        "strikes": rows, "total_net_gex_usd": total, "regime": _regime(total, bool(chain)),
        "zero_gamma_flip_px": _zero_gamma_flip(spot, chain, steps), "max_pain_strike": _max_pain(front), **walls,
    }


def _tail_hedge(spot, chain, now_ms, equity, cfg) -> dict | None:
    if equity is None:
        return None
    candidates = []
    hedge_notional = equity * cfg.hedge_ratio
    units = hedge_notional / spot
    for point in chain:
        quote, greeks = point.quote, point.greeks
        if quote.opt_type != "put" or quote.strike >= spot or not Decimal("-0.30") <= greeks.delta <= Decimal("-0.05"):
            continue
        premium = quote.mark_px_usd if quote.mark_px_usd is not None else greeks.price_usd * quote.contract_size
        if not premium:
            continue
        contracts = units / quote.contract_size
        cost = contracts * premium
        dte = Decimal(quote.expiry_ms - now_ms) / _DAY_MS
        carry_pct = cost * 100 * 365 / (equity * dte)
        scenarios = []
        for shock in _SHOCKS:
            stressed_spot = spot * (_ONE + shock)
            payoff = max(quote.strike - stressed_spot, _ZERO) * units
            scenarios.append({"shock_pct": shock * 100, "spot_usd": stressed_spot,
                              "gross_payoff_usd": payoff, "net_payoff_usd": payoff - cost})
        convexity = scenarios[1]["gross_payoff_usd"] / cost
        candidates.append({
            "venue": quote.venue, "expiry_ms": quote.expiry_ms, "strike": quote.strike, "delta": greeks.delta,
            "dte_days": dte, "contracts": contracts, "premium_usd_per_contract": premium, "premium_cost_usd": cost,
            "premium_source": "mark" if quote.mark_px_usd is not None else "model",
            "annualized_carry_cost_pct": carry_pct, "convexity_payoff_ratio_25pct": convexity,
            "convexity_per_carry": convexity / carry_pct, "within_budget": carry_pct <= cfg.max_annualized_carry_cost_pct,
            "scenarios": scenarios,
        })
    candidates.sort(key=lambda row: (-row["convexity_per_carry"], row["annualized_carry_cost_pct"],
                                     row["expiry_ms"], row["strike"], row["venue"]))
    recommended = next((row for row in candidates if row["within_budget"] and row["convexity_per_carry"] > 0), None)
    return {
        "hedge_ratio": cfg.hedge_ratio, "hedge_notional_usd": hedge_notional,
        "max_annualized_carry_cost_pct": cfg.max_annualized_carry_cost_pct,
        "candidates": candidates, "recommended_put": recommended,
    }


def _asset_snapshot(spot, chain, realized, equity, now_ms, cfg) -> dict:
    by_expiry = defaultdict(list)
    for point in chain:
        by_expiry[point.quote.expiry_ms].append(point)
    expiries = [_expiry_bucket(spot, expiry, now_ms, cfg, group) for expiry, group in by_expiry.items()]
    term = None
    if expiries:
        front_atm, back_atm = expiries[0]["atm_iv"], expiries[-1]["atm_iv"]
        slope = (back_atm - front_atm) * 100
        shape = "SINGLE_EXPIRY"
        if len(expiries) > 1:
            shape = "CONTANGO" if slope > 0 else "BACKWARDATION" if slope < 0 else "FLAT"
        term = {"front_atm_iv": front_atm, "back_atm_iv": back_atm, "slope_vol_pts": slope, "shape": shape}
    atm_30d_iv = _atm_30d(expiries)
    return {
        "spot_usd": spot, "expiries": expiries, "term_structure": term,
        "atm_30d_iv_pct": atm_30d_iv * 100 if atm_30d_iv is not None else None,
        "realized_vol_30d_pct": realized * 100 if realized is not None else None,
        "vrp_vol_pts": (atm_30d_iv - realized) * 100 if atm_30d_iv is not None and realized is not None else None,
        "gex": _dealer_gamma(spot, chain, next(iter(by_expiry.values()), []), cfg.gamma_grid_steps),
        "tail_hedge": _tail_hedge(spot, chain, now_ms, equity, cfg),
    }


def _summary(assets: dict) -> dict:
    net = {asset: row["gex"]["total_net_gex_usd"] for asset, row in assets.items()}
    skew = {asset: row["expiries"][0]["rr25_vol_pts"] for asset, row in assets.items() if row["expiries"]}
    top_negative = min((asset for asset in net if net[asset] < 0), key=net.get, default=None)
    steepest_put = min((asset for asset in skew if skew[asset] is not None and skew[asset] < 0), key=skew.get, default=None)
    return {
        "regime": _regime(sum(net.values(), _ZERO), any(row["expiries"] for row in assets.values())),
        "top_negative_gex_asset": top_negative, "steepest_put_skew_asset": steepest_put,
        "term_structure_alert": any(row["term_structure"] and row["term_structure"]["shape"] == "BACKWARDATION"
                                    for row in assets.values()),
    }


def _decimal_json(value: object) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("snapshot values must be JSON-compatible or finite Decimal")
    if not value:
        return "0"
    if not -18 <= value.adjusted() <= 18:
        mantissa, exponent = format(value, "E").split("E")
        if "." in mantissa:
            mantissa = mantissa.rstrip("0").rstrip(".")
        return f"{mantissa}E{exponent}"
    plain = format(value, "f")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


def snapshot_json(snapshot: dict) -> str:
    """Canonical JSON wire format. Decimal values are exact base-10 strings."""
    return json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False, default=_decimal_json)


def _digest(snapshot: dict) -> str:
    return hashlib.sha256(snapshot_json(snapshot).encode("utf-8")).hexdigest()


def _config(cfg: VolSurfaceConfig | Mapping | None) -> VolSurfaceConfig:
    if isinstance(cfg, Mapping):
        try:
            cfg = VolSurfaceConfig(**cfg)
        except TypeError:
            raise ValueError("invalid_config") from None
    cfg = cfg if cfg is not None else VolSurfaceConfig()
    if not isinstance(cfg, VolSurfaceConfig):
        raise ValueError("invalid_config")
    _clock(cfg.max_quote_age_ms, "max_quote_age_ms")
    steps = _clock(cfg.gamma_grid_steps, "gamma_grid_steps")
    if not 2 <= steps <= 2400:
        raise ValueError("invalid_gamma_grid_steps")
    hedge_ratio = _number(cfg.hedge_ratio, "hedge_ratio", positive=True)
    cap = _number(cfg.max_annualized_carry_cost_pct, "max_annualized_carry_cost_pct", nonnegative=True)
    return replace(cfg, r=_number(cfg.r, "r"), q=_number(cfg.q, "q"),
                   hedge_ratio=hedge_ratio, max_annualized_carry_cost_pct=cap)


def build_vol_surface_snapshot(
    spot_by_asset: Mapping,
    quotes: Iterable[OptionQuote | Mapping],
    now_ms: int,
    realized_vol_by_asset: Mapping | None = None,
    portfolio_equity_usd: Decimal | None = None,
    cfg: VolSurfaceConfig | Mapping | None = None,
) -> dict:
    """Build canonical snapshot data from a single as-of frame.

    The newest valid quote per venue instrument supplies OI once. Conflicting
    values at the same newest timestamp exclude that instrument. The digest
    covers the canonical JSON of every field preceding snapshot_sha256.
    """
    now_ms = _clock(now_ms, "now_ms")
    with localcontext(_CONTEXT):
        cfg = _config(cfg)
        rejections = []
        spots, realized = {}, {}
        for asset, value in spot_by_asset.items():
            if not _label(asset):
                rejections.append({"reason": "invalid_underlying"})
                continue
            try:
                spots[asset] = _number(value, "spot", positive=True)
            except ValueError as exc:
                rejections.append({"underlying": asset, "reason": str(exc)})
        for asset, value in (realized_vol_by_asset or {}).items():
            if asset in spots and value is not None:
                try:
                    realized[asset] = _number(value, "realized_vol_ann", nonnegative=True)
                except ValueError as exc:
                    rejections.append({"underlying": asset, "reason": str(exc)})
        equity = None
        if portfolio_equity_usd is not None:
            try:
                equity = _number(portfolio_equity_usd, "portfolio_equity_usd", positive=True)
            except ValueError as exc:
                rejections.append({"reason": str(exc)})
        chains = _priced_chains(spots, quotes, now_ms, cfg, rejections)
        assets = {asset: _asset_snapshot(spots[asset], chains.get(asset, []), realized.get(asset), equity, now_ms, cfg)
                  for asset in sorted(spots)}
        snapshot = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms, "assets": assets, "summary": _summary(assets),
            "rejections": sorted(rejections, key=snapshot_json),
        }
        return {**snapshot, "snapshot_sha256": _digest(snapshot)}


def vol_surface_digest_series(frames: Iterable[Mapping], cfg: VolSurfaceConfig | Mapping | None = None) -> list[Decimal]:
    """Encode each frame's SHA-256 as an exact integer-valued Decimal for replay.

    Frames use the snapshot builder's keyword inputs, omitting cfg. An invalid
    frame clock, including a negated clock in replay, yields a rejection digest.
    """
    digests = []
    for frame in frames:
        try:
            _clock(frame.get("now_ms"), "now_ms")
        except ValueError:
            digest = _digest({"schema": SCHEMA, "reason": "invalid_now_ms"})
        else:
            digest = build_vol_surface_snapshot(**frame, cfg=cfg)["snapshot_sha256"]
        digests.append(Decimal(int(digest, 16)))
    return digests


def _offline_sample() -> dict:
    now_ms = 1_800_000_000_000
    quotes = [
        OptionQuote("BTC", "offline-sample", now_ms + days * _DAY_MS, Decimal(strike), side, None, None,
                    Decimal(iv), Decimal(oi), ts_ms=now_ms)
        for days, rows in (
            (30, ((85, "put", "0.65", 220), (100, "put", "0.55", 90),
                  (100, "call", "0.55", 80), (112, "call", "0.52", 180))),
            (60, ((100, "put", "0.57", 60), (100, "call", "0.57", 65))),
        )
        for strike, side, iv, oi in rows
    ]
    return build_vol_surface_snapshot({"BTC": Decimal(100)}, quotes, now_ms, {"BTC": Decimal("0.48")}, Decimal(100_000))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline-sample", action="store_true", required=True, help="Use a fixed synthetic option chain")
    parser.add_argument("--out", help="Atomically write JSON here. Defaults to stdout.")
    args = parser.parse_args()
    payload = snapshot_json(_offline_sample())
    if args.out:
        from apex.fsutil import write_durable

        write_durable(args.out, payload + "\n", backup=False)
    else:
        print(payload)


if __name__ == "__main__":
    main()
