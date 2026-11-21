"""Option prices, greeks, implied volatility and a volatility surface for the coming options book, through QuantLib (C++).

Why a library and not more of our own lines: vol_premium prices its proxy with a few lines of Black-Scholes, which is right for that one use
(spot-settled, zero rate, one volatility). A real options book needs forwards, discounting, greeks, an implied-volatility solver and a smile,
and those are where hand-written code goes wrong quietly. QuantLib (QuantLib-Python 1.44, BSD-style licence) is the reference C++ library for
them. Its wheels exist for Windows CPython 3.13 (cp39-abi3-win_amd64), so the PC installs it from requirements-optional.txt. Nothing that runs
today imports this module; vol_premium calls it only behind its PRICER flag, and the proxy stays the default there.

Conventions (all functions):
  T in years (Deribit expiries are 08:00 UTC: T = seconds to expiry / (365 x 86400)), sigma a fraction a year, rates continuous a year.
  cp is "C" or "P". Prices of linear options are in USD per coin; inverse prices are in coin per coin of notional.

Deribit's BTC and ETH options are INVERSE: settled in the coin. A call pays max(S_T - K, 0) / S_T coins at expiry (Deribit's support page,
"Inverse Options": the USD difference divided by the delivery price), worth max(S_T - K, 0) USD then. So the coin price today is the USD value
divided by the index price S: V_coin = D x Black(F, K, sigma, T) / S, with D the USD discount factor (Deribit marks at a zero rate, D = 1) and
F the forward of that expiry (Deribit reads implied volatility off the future, not the index). With no basis (S = F) this is Black / F.
Two consequences that a linear model misses, both handled here:
  - The premium is received in coin, so its USD value moves with the coin. A seller's USD result at expiry is premium_coin x S_T - payoff.
  - Delta comes in two forms. delta_usd = dV_usd/dS (the plain Black delta, coins of underlying); delta_coin = S dV_coin/dS = delta_usd -
    V_coin, the premium-adjusted delta (the hedge of the option's value in coin). Inverse greeks treat the basis F/S as fixed.

Nothing here reads a file, the network or a key. Pure functions, plus VolSurface built from quotes passed in.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

try:                                            # optional: requirements-optional.txt. Importing this module without it must not fail,
    import QuantLib as ql                       # so vol_premium and the tests can say what is missing instead of crashing on import
except ImportError:                             # pragma: no cover - depends on the machine
    ql = None

DAYS_A_YEAR = 365.0                             # Deribit's and QuantLib's Actual/365 Fixed
IV_ACCURACY = 1e-12                             # on the standard deviation sigma x sqrt(T)
IV_MAX_ITER = 200
SVI_MIN_QUOTES = 5                              # SVI has five parameters: fewer quotes and a slice is interpolated linearly instead
SVI_MAX_RMS = 0.02                              # vol points / 100: a fit worse than 2 vol points RMS falls back to linear, and says so


def require() -> None:
    if ql is None:
        raise ImportError("QuantLib is not installed: pip install -r requirements-optional.txt (QuantLib==1.44, a ready-made wheel)")


def _kind(cp: str):
    c = str(cp).upper()[:1]
    if c not in ("C", "P"):
        raise ValueError(f"cp must be 'C' or 'P', not {cp!r}")
    return ql.Option.Call if c == "C" else ql.Option.Put


def _check(K: float, T: float, sigma: float, F: Optional[float] = None) -> None:
    if not (K > 0 and T > 0 and sigma > 0) or (F is not None and not F > 0):
        raise ValueError(f"need strike, forward, T and sigma above zero (K={K}, F={F}, T={T}, sigma={sigma})")


@dataclass(frozen=True)
class Greeks:
    """price and its sensitivities. delta per unit of the underlying (spot for Black-Scholes, the forward for Black-76), gamma its derivative,
    vega per 1.00 of volatility (divide by 100 for one vol point), theta per year of calendar time (divide by 365 for a day), rho per 1.00 of
    the rate. For inverse options every figure is in coin; delta_usd and gamma_usd are the linear (USD-value) forms."""
    price: float
    delta: float
    gamma: float
    vega: float
    theta: float
    rho: float = float("nan")
    delta_usd: float = float("nan")
    gamma_usd: float = float("nan")


# ------------------------------------------------------------------------------------------------ Black-Scholes on spot
def black_scholes(S: float, K: float, T: float, sigma: float, cp: str = "C", r: float = 0.0, q: float = 0.0) -> Greeks:
    """A European option on spot, paying max(S_T - K, 0) (call) in USD. r the USD rate, q the coin's yield (its lending rate or carry)."""
    require()
    _check(K, T, sigma, S)
    F, D = S * math.exp((r - q) * T), math.exp(-r * T)
    bc = ql.BlackCalculator(ql.PlainVanillaPayoff(_kind(cp), K), F, sigma * math.sqrt(T), D)
    return Greeks(price=bc.value(), delta=bc.delta(S), gamma=bc.gamma(S), vega=bc.vega(T), theta=bc.theta(S, T), rho=bc.rho(T))


# ------------------------------------------------------------------------------------------------ Black-76 on a forward
def black76(F: float, K: float, T: float, sigma: float, cp: str = "C", r: float = 0.0) -> Greeks:
    """A European option on the forward F of its expiry, discounted at the USD rate r. delta and gamma are with respect to F.
    theta holds F fixed: d/dt of exp(-r T) Black = r V - vega sigma / (2 T)."""
    require()
    _check(K, T, sigma, F)
    D = math.exp(-r * T)
    bc = ql.BlackCalculator(ql.PlainVanillaPayoff(_kind(cp), K), F, sigma * math.sqrt(T), D)
    v, vega = bc.value(), bc.vega(T)
    return Greeks(price=v, delta=bc.deltaForward(), gamma=bc.gammaForward(), vega=vega, theta=r * v - vega * sigma / (2.0 * T), rho=-T * v)


# ------------------------------------------------------------------------------------------------ inverse (coin-settled, Deribit)
def inverse(F: float, K: float, T: float, sigma: float, cp: str = "C", S: Optional[float] = None, D: float = 1.0) -> Greeks:
    """Deribit's coin-settled option: pays max(S_T - K, 0) / S_T coins (call) or max(K - S_T, 0) / S_T (put). Price in coin =
    D x Black(F) / S, S the index used to convert (default F: no basis), D the USD discount factor (default 1, Deribit's zero rate).
    Greeks in coin, with the basis F/S held fixed as the coin moves: delta = S dV/dS (premium-adjusted: delta_usd - price), gamma = dDelta/dS,
    vega = dV/dsigma, theta = dV/dt with D read as exp(-r T). delta_usd = dV_usd/dS and gamma_usd its derivative: the linear forms."""
    require()
    S = F if S is None else S
    _check(K, T, sigma, F)
    if not S > 0 or not 0 < D <= 1.5:
        raise ValueError(f"need S > 0 and a discount factor near 1 (S={S}, D={D})")
    bc = ql.BlackCalculator(ql.PlainVanillaPayoff(_kind(cp), K), F, sigma * math.sqrt(T), D)
    b, bp, bpp, vega_b = bc.value(), bc.deltaForward(), bc.gammaForward(), bc.vega(T)       # all discounted by D: D x Black and its F-derivatives
    c = F / S                                                                               # the basis, held fixed
    price = b / S
    delta_usd = bp * c                                                                      # d(D Black(F))/dS with F = c S
    gamma_usd = bpp * c * c
    delta = delta_usd - price
    gamma = gamma_usd - (delta_usd - price) / S                                             # d/dS of (delta_usd - V)
    r = -math.log(D) / T
    theta = (r * b - vega_b * sigma / (2.0 * T)) / S                                        # -d/dT of D(T) Black(T) / S, D = exp(-r T)
    return Greeks(price=price, delta=delta, gamma=gamma, vega=vega_b / S, theta=theta, delta_usd=delta_usd, gamma_usd=gamma_usd)


def inverse_payoff(S_T, K, cp: str = "C") -> np.ndarray:
    """What an inverse option pays at expiry, in coin per coin of notional."""
    S_T, K = np.asarray(S_T, dtype=float), np.asarray(K, dtype=float)
    intrinsic = np.maximum(S_T - K, 0.0) if str(cp).upper()[:1] == "C" else np.maximum(K - S_T, 0.0)
    return intrinsic / S_T


# ------------------------------------------------------------------------------------------------ implied volatility
def implied_vol_black76(price: float, F: float, K: float, T: float, cp: str = "C", D: float = 1.0, guess: Optional[float] = None) -> float:
    """sigma for a discounted Black-76 price (QuantLib's blackFormulaImpliedStdDev). A price outside the no-arbitrage bounds raises."""
    require()
    _check(K, T, 1.0, F)
    kind = _kind(cp)
    lo = D * max(F - K, 0.0) if kind == ql.Option.Call else D * max(K - F, 0.0)
    hi = D * F if kind == ql.Option.Call else D * K
    if not (lo < price < hi):
        raise ValueError(f"price {price} is outside the bounds ({lo}, {hi}) for {cp} K={K} F={F}: no volatility fits it")
    g = ql.nullDouble() if guess is None else guess * math.sqrt(T)
    sd = ql.blackFormulaImpliedStdDev(kind, K, F, price, D, 0.0, g, IV_ACCURACY, IV_MAX_ITER)
    return sd / math.sqrt(T)


def implied_vol_bs(price: float, S: float, K: float, T: float, cp: str = "C", r: float = 0.0, q: float = 0.0) -> float:
    """sigma for a Black-Scholes price on spot: the same solve on the forward S exp((r - q) T) with discount exp(-r T)."""
    return implied_vol_black76(price, S * math.exp((r - q) * T), K, T, cp, math.exp(-r * T))


def implied_vol_inverse(price_coin: float, F: float, K: float, T: float, cp: str = "C", S: Optional[float] = None, D: float = 1.0) -> float:
    """sigma for a coin price of an inverse option: the coin price times S is the discounted Black price in USD."""
    return implied_vol_black76(price_coin * (F if S is None else S), F, K, T, cp, D)


# ------------------------------------------------------------------------------------------------ arrays, for vol_premium's flag
def bs_price_array(S, K, sigma, T: float, cp: str = "C", r: float = 0.0, q: float = 0.0) -> np.ndarray:
    """black_scholes(...).price over arrays (broadcast). sigma <= 0 is the discounted intrinsic value on the forward; a NaN input gives NaN
    (the proxy in vol_premium returns intrinsic for a NaN volatility, a known difference: see docs/NAUTILUS_TRIAL.md)."""
    require()
    S, K, sig = np.broadcast_arrays(*(np.asarray(v, dtype=float) for v in (S, K, sigma)))
    out = np.full(S.shape, np.nan)
    call = str(cp).upper()[:1] == "C"
    for i in np.ndindex(S.shape):
        s, k, v = S[i], K[i], sig[i]
        if not (np.isfinite(s) and np.isfinite(k) and np.isfinite(v)) or s <= 0 or k <= 0:
            continue
        if v <= 0:
            f, d = s * math.exp((r - q) * T), math.exp(-r * T)
            out[i] = d * (max(f - k, 0.0) if call else max(k - f, 0.0))
        else:
            out[i] = black_scholes(s, k, T, v, cp, r, q).price
    return out


# ------------------------------------------------------------------------------------------------ volatility surface
@dataclass
class Slice:
    """One expiry's smile as total variance w(k) = sigma^2 T in log-moneyness k = ln(K / F)."""
    T: float
    F: float
    method: str                                  # "svi" (QuantLib's SVI fit) or "linear" (too few quotes, or the fit failed)
    params: Tuple[float, ...] = ()               # SVI a, b, sigma, rho, m (raw, in total variance)
    k: np.ndarray = field(default_factory=lambda: np.zeros(0))
    w: np.ndarray = field(default_factory=lambda: np.zeros(0))
    rms_vol: float = float("nan")                # fit error on the quotes, in volatility
    note: str = ""

    def total_variance(self, k) -> np.ndarray:
        k = np.asarray(k, dtype=float)
        if self.method == "svi":
            a, b, s, rho, m = self.params
            return a + b * (rho * (k - m) + np.sqrt((k - m) ** 2 + s * s))
        return np.interp(k, self.k, self.w)      # flat beyond the quoted strikes


def _svi_fit(T: float, F: float, strikes: np.ndarray, vols: np.ndarray, vega_weighted: bool = True) -> Tuple[Tuple[float, ...], float]:
    """QuantLib's SviInterpolatedSmileSection, calibrated on these quotes. QuantLib's SmileSection measures time by dates (Actual/365 from the
    evaluation date), so the expiry is put on a whole number of days n and each volatility is scaled by sqrt(T / (n/365)): the total variance
    it fits is then exactly sigma^2 T, and SVI's raw parameters are in total variance, so they hold at the true T. Returns (params, rms)."""
    today = ql.Settings.instance().evaluationDate
    n = max(1, int(math.ceil(T * DAYS_A_YEAR - 1e-9)))
    scale = math.sqrt(T / (n / DAYS_A_YEAR))
    k = np.log(strikes / F)
    w = vols ** 2 * T
    atm = float(np.sqrt(max(np.interp(0.0, k, w), 1e-12) / T)) * scale
    a0 = max(float(w.min()) * 0.5, 1e-6)
    sec = ql.SviInterpolatedSmileSection(today + n, F, [float(x) for x in strikes], False, atm, [float(v * scale) for v in vols],
                                         a0, 0.1, 0.1, -0.3, 0.0, False, False, False, False, False, vega_weighted,
                                         ql.EndCriteria(5000, 500, 1e-14, 1e-14, 1e-14), ql.LevenbergMarquardt(), ql.Actual365Fixed())
    params = (sec.a(), sec.b(), sec.sigma(), sec.rho(), sec.m())
    a, b, s, rho, m = params
    fit = np.sqrt(np.maximum(a + b * (rho * (k - m) + np.sqrt((k - m) ** 2 + s * s)), 0.0) / T)
    return params, float(np.sqrt(np.mean((fit - vols) ** 2)))


class VolSurface:
    """A surface from quotes: one smile per expiry (SVI through QuantLib, or linear in total variance where SVI cannot be fitted), and linear
    interpolation in total variance across expiries at fixed log-moneyness. Before the first expiry and after the last, the nearest smile's
    volatility is held (total variance in proportion to T). calendar_violations() lists where total variance falls with T (an arbitrage)."""

    def __init__(self, slices: List[Slice]):
        if not slices:
            raise ValueError("a surface needs at least one expiry")
        self.slices = sorted(slices, key=lambda s: s.T)

    @classmethod
    def from_quotes(cls, quotes: Iterable[Mapping[str, float]], vega_weighted: bool = True) -> "VolSurface":
        """quotes: dicts with T, K, F and either iv, or price and cp (and kind: "inverse" for a coin price, the default; "black76" for a USD
        price; with optional S and D as in inverse()). Where both a call and a put are quoted at one strike, the out-of-the-money one is used."""
        require()
        by_t: Dict[float, Dict[float, Tuple[float, float, bool]]] = {}
        for qt in quotes:
            T, K, F = float(qt["T"]), float(qt["K"]), float(qt["F"])
            if "iv" in qt and qt["iv"] is not None and np.isfinite(qt["iv"]):
                iv, otm = float(qt["iv"]), True
            else:
                cp = str(qt.get("cp", "C"))
                if str(qt.get("kind", "inverse")) == "inverse":
                    iv = implied_vol_inverse(float(qt["price"]), F, K, T, cp, qt.get("S"), float(qt.get("D", 1.0)))
                else:
                    iv = implied_vol_black76(float(qt["price"]), F, K, T, cp, float(qt.get("D", 1.0)))
                otm = (cp.upper()[:1] == "C") == (K >= F)
            row = by_t.setdefault(T, {})
            if K not in row or (otm and not row[K][2]):
                row[K] = (iv, F, otm)
        slices = []
        for T, row in by_t.items():
            ks = np.array(sorted(row))
            vols = np.array([row[k][0] for k in ks])
            F = float(np.mean([row[k][1] for k in ks]))
            w = vols ** 2 * T
            kk = np.log(ks / F)
            sl = Slice(T=T, F=F, method="linear", k=kk, w=w, rms_vol=0.0)
            if len(ks) >= SVI_MIN_QUOTES:
                try:
                    params, rms = _svi_fit(T, F, ks, vols, vega_weighted)
                    if np.isfinite(rms) and rms <= SVI_MAX_RMS:
                        sl = Slice(T=T, F=F, method="svi", params=params, k=kk, w=w, rms_vol=rms)
                    else:
                        sl.note = f"SVI fit {rms:.4f} RMS in volatility, over {SVI_MAX_RMS}: linear instead"
                except RuntimeError as e:                    # QuantLib raises RuntimeError when the calibration or its checks fail
                    sl.note = f"SVI fit failed ({str(e)[:80]}): linear instead"
            else:
                sl.note = f"{len(ks)} quotes, fewer than {SVI_MIN_QUOTES}: linear"
            slices.append(sl)
        return cls(slices)

    def forward(self, T: float) -> float:
        """Log-linear in T between the expiries' forwards, held flat outside them."""
        ts = np.array([s.T for s in self.slices])
        fs = np.log([s.F for s in self.slices])
        return float(np.exp(np.interp(T, ts, fs)))

    def total_variance(self, T: float, k) -> np.ndarray:
        sl = self.slices
        if T <= sl[0].T:
            return sl[0].total_variance(k) * (T / sl[0].T)
        if T >= sl[-1].T:
            return sl[-1].total_variance(k) * (T / sl[-1].T)
        j = int(np.searchsorted([s.T for s in sl], T))
        a, b = sl[j - 1], sl[j]
        x = (T - a.T) / (b.T - a.T)
        return (1.0 - x) * a.total_variance(k) + x * b.total_variance(k)

    def vol(self, T: float, K, F: Optional[float] = None) -> np.ndarray:
        F = self.forward(T) if F is None else F
        k = np.log(np.asarray(K, dtype=float) / F)
        return np.sqrt(np.maximum(self.total_variance(T, k), 0.0) / T)

    def calendar_violations(self, k_grid: Sequence[float] = tuple(np.linspace(-1.0, 1.0, 41))) -> List[Tuple[float, float, float]]:
        """(T before, T after, k) wherever total variance falls from one expiry to the next."""
        out = []
        k = np.asarray(k_grid, dtype=float)
        for a, b in zip(self.slices, self.slices[1:]):
            bad = b.total_variance(k) < a.total_variance(k) - 1e-12
            out += [(a.T, b.T, float(x)) for x in k[bad]]
        return out
