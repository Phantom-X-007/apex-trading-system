"""Wave 35-C (Pure Lane A): Strictly Causal Out-Of-Sample "Cherry-Picked" Max-Profit
Meta-Portfolio & Individual Strategy Leaderboard Allocator.

Evaluates a wide library of 25 real-data individual strategies across 7 orthogonal
verticals (CRYPTO_TREND, FUNDING_CARRY, BASIS_VRP, EVENTS_UNLOCKS, MACRO_ETF,
TRADFI_XYZ_GOLD, STATARB_MR) directly on local ``data/`` parquets (and automatically
ingests optional persisted return streams from ``state/max_profit_verticals.json`` and
``state/retired_resurrection_lab.json`` when present), then runs a **strictly causal
purged expanding walk-forward cherry-picking allocator** with zero lookahead.

Six transparent side-by-side portfolios over the identical walk-forward OOS window:
  - ``P1_ALL_INDIVIDUALS_EQUAL_1X``: Unfiltered equal-weight baseline across all active strategies.
  - ``P2_OOS_CHERRY_PICKED_ALPHA_1X``: Strictly causal purged WF top-K uncorrelated winners @ 1x.
  - ``P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL``: Causal 15% vol target (max 2.5x, borrow drag,
    causal drawdown brakes at -8% / -14%).
  - ``P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION``: Causal 25% vol target (max 3.5x, borrow drag,
    causal drawdown brakes at -12% / -20%).
  - ``P5_INSAMPLE_ORACLE_CHERRY_PICK``: Explicitly tagged ``IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE``
    to expose exact ``OOS Retention Ratio = P2.oos_sharpe / P5.oos_sharpe``.
  - ``P6_BTC_BUY_AND_HOLD``: Passive BTC benchmark on the exact same OOS window.

Collateral Stacking Overlay (``+602.04 bps/yr @ 0 delta`` from ``apex.collateral_stacking_engine``)
is reported strictly separately side-by-side and NEVER blended silently into alpha Sharpe.

Constitutional invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  - ZERO ``apex.live.*`` imports, zero network I/O, zero writes, zero OS paths/0x/secrets in output.
  - Exact ``decimal.Decimal`` arithmetic for all strategy accounting, weights, fees, metrics,
    equity curves, and snapshot sealing; fail-closed on ``NaN`` / ``Inf``.

CLI:
  python -m apex.max_profit_cherry_pick_allocator --json [--data-dir PATH] [--state-dir PATH] [--now-ms N]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from apex import holdout_guard as HG
from apex import master_fund_compound_study as mfs
from apex.collateral_stacking_engine import build_collateral_stacking_snapshot
from apex.trials import REGISTRY_TRIALS
from apex.universal_strategy_infra_adapter import find_viewer_safety_violations

# ---------------------------------------------------------------------------
# Constitutional boundary & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.max_profit_cherry_pick.v1"
WAVE: str = "35-C"
TARGET_CONTROL_CENTER_VERSION: str = "21.15.0"

ORIGIN_LOCAL: str = "LOCAL_REAL_PARQUET"
ORIGIN_CI: str = "CI_DETERMINISTIC_BENCHMARK"
ORIGIN_INSUFFICIENT: str = "LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED"

VERTICALS: Tuple[str, ...] = (
    "CRYPTO_TREND",
    "FUNDING_CARRY",
    "BASIS_VRP",
    "EVENTS_UNLOCKS",
    "MACRO_ETF",
    "TRADFI_XYZ_GOLD",
    "STATARB_MR",
)

# ---------------------------------------------------------------------------
# Exact Decimal arithmetic context & constants
# ---------------------------------------------------------------------------

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HALF = D("0.5")
HUNDRED = D("100")
TEN_THOUSAND = D("10000")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
_CALC_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_MAX_ABS = D("1e18")

ANNUAL_DAYS: int = 365
DAY_COUNT_365 = D("365")
SQRT_365 = _CALC_CTX.sqrt(DAY_COUNT_365)

# Walk-forward cherry-picking hyperparameters (fixed a priori, strictly causal)
WARMUP_DAYS: int = 180
REBALANCE_STEP_DAYS: int = 60
PURGE_DAYS: int = 5
MIN_TRAIN_ACTIVE_DAYS: int = 60
MIN_OVERLAP_CORR_DAYS: int = 30
MIN_STAT_DAYS: int = 30

CHERRY_MIN_IS_SHARPE = D("0.35")
CHERRY_MIN_IS_PF = D("1.03")
CHERRY_MAX_IS_DD = D("0.45")
CHERRY_MAX_ABS_CORR = D("0.40")
CHERRY_MAX_SLEEVES: int = 8
CHERRY_MIN_WEIGHT = D("0.05")
CHERRY_MAX_WEIGHT = D("0.30")
CHERRY_FALLBACK_MAX_SLEEVES: int = 2

# Vol-targeting, borrow financing & drawdown brake constants
VOL15_TARGET = D("0.15")
VOL15_MAX_LEV = D("2.50")
VOL15_DD_HALF = D("0.08")
VOL15_DD_QUARTER = D("0.14")

VOL25_TARGET = D("0.25")
VOL25_MAX_LEV = D("3.50")
VOL25_DD_HALF = D("0.12")
VOL25_DD_QUARTER = D("0.20")

MIN_LEVERAGE = D("0.25")
VOL_LOOKBACK_DAYS: int = 20
VOL_MIN_OBS: int = 10
VOL_FLOOR_ANN = D("0.02")
BORROW_RATE_APR = D("0.055")          # 550 bps/yr on leverage > 1x (>= 500 bps/yr mandate)
LEVERAGE_RESCALE_COST_BP = D("6.5")   # realistic 6.5 bp one-way execution cost on leverage adjustments
FOLD_REBALANCE_COST_BP = D("6.5")     # non-coin-weighted sleeve fold rebalance turnover cost

# Per-vertical realistic execution costs (one-way bp, strictly >= 5 bp/side + slippage)
HL_TAKER_LARGE_BP = D("6.5")          # 4.5 bp taker + 2.0 bp large-coin slip
HL_TAKER_OTHER_BP = D("10.5")         # 4.5 bp taker + 6.0 bp alt slip
SPOT_PLUS_PERP_ONEWAY_BP = D("14.5")  # 7.0 bp spot + 4.5 bp perp + 3.0 bp combined slip
ETF_ONEWAY_BP = D("5.0")              # 5.0 bp realistic ETF spread/commission
TRADFI_XYZ_ONEWAY_BP = D("10.0")      # 9.0 bp standard builder taker + 1.0 bp slip
GOLD_PAXG_ONEWAY_BP = D("6.5")        # 4.5 bp HL PAXG taker + 2.0 bp slip
BVOL_SELL_HAIRCUT_PTS = D("1.0")      # conservative 1.0 vol pt sell haircut
BVOL_BUY_HAIRCUT_PTS = D("2.0")       # conservative 2.0 vol pt buy haircut on wing put
BVOL_OPTION_FEE_BP = D("5.0")         # Deribit-style 5 bp underlying capped at 12.5% of premium
BVOL_FEE_CAP_SHARE = D("0.125")

# Promotion & overfit audit bars (docs/GROUND_TRUTH.md §5)
BAR_OOS_SHARPE = D("0.50")
BAR_DSR = D("0.90")
BAR_PBO_MAX = D("0.50")
BAR_MAX_DD_PCT = D("25.00")

EQUITY_CURVE_TARGET_POINTS: int = 90
MAX_ARTIFACT_BYTES: int = 8_000_000
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet"})
OPTIONAL_EXTERNAL_ARTIFACTS: Tuple[Tuple[str, str], ...] = (
    ("max_profit_verticals", "max_profit_verticals.json"),
    ("retired_resurrection_lab", "retired_resurrection_lab.json"),
)
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:+\- ]{1,80}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ---------------------------------------------------------------------------
# Fail-closed error class & exact Decimal helpers
# ---------------------------------------------------------------------------


class AllocatorError(ValueError):
    """Fail-closed validation or computation error with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _dec(value: Any, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None) -> Optional[Decimal]:
    """Parse Decimal/int/str into a finite bounded Decimal, else None (never accepts bool or float)."""
    if isinstance(value, (bool, float)) or value is None:
        return None
    try:
        if isinstance(value, Decimal):
            out = value
        elif isinstance(value, int):
            out = D(value)
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 48:
                return None
            out = D(text)
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not out.is_finite() or abs(out) > _MAX_ABS:
        return None
    if lo is not None and out < lo:
        return None
    if hi is not None and out > hi:
        return None
    return out


def _dec_from_parquet(value: Any, name: str) -> Decimal:
    """Strictly convert a numeric scalar at the parquet-loader boundary to finite Decimal."""
    if isinstance(value, bool) or value is None:
        raise AllocatorError("INVALID_PARQUET_SCALAR", f"{name} is bool/None")
    if isinstance(value, Decimal):
        if not value.is_finite() or abs(value) > _MAX_ABS:
            raise AllocatorError("NON_FINITE_PARQUET_SCALAR", name)
        return value
    if isinstance(value, int):
        return D(value)
    # numpy / pandas floating scalars at the loader boundary only
    if hasattr(value, "__float__"):
        fv = value.__float__()
        if not math.isfinite(fv):
            raise AllocatorError("NON_FINITE_PARQUET_SCALAR", f"{name} is non-finite")
        txt = f"{fv:.10f}".rstrip("0").rstrip(".")
        out = D(txt if txt and txt != "-0" else "0")
        if abs(out) > _MAX_ABS:
            raise AllocatorError("OUT_OF_RANGE_PARQUET_SCALAR", name)
        return out
    raise AllocatorError("UNSUPPORTED_PARQUET_TYPE", f"{name}: {type(value).__name__}")


def _q(val: Decimal, quantum: Decimal) -> Decimal:
    if not val.is_finite():
        raise AllocatorError("NON_FINITE_DECIMAL", "Refusing to quantize NaN/Inf")
    return val.quantize(quantum, rounding=ROUND_HALF_EVEN)


def _s(val: Optional[Decimal], quantum: Decimal = Q4) -> Optional[str]:
    if val is None:
        return None
    return str(_q(val, quantum))


def _clamp(val: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _mean(vals: Sequence[Decimal]) -> Decimal:
    acc = ZERO
    for v in vals:
        acc += v
    return acc / D(len(vals))


def _std(vals: Sequence[Decimal]) -> Decimal:
    n = len(vals)
    if n < 2:
        return ZERO
    acc = ZERO
    for v in vals:
        acc += v
    m = acc / D(n)
    sq = ZERO
    for v in vals:
        diff = v - m
        sq += diff * diff
    var = sq / D(n - 1)
    return var.sqrt() if var > ZERO else ZERO


def _corr(xs: Sequence[Decimal], ys: Sequence[Decimal], min_obs: int = MIN_OVERLAP_CORR_DAYS) -> Optional[Decimal]:
    n = len(xs)
    if n < min_obs or n != len(ys):
        return None
    sx = ZERO
    sy = ZERO
    for x, y in zip(xs, ys):
        sx += x
        sy += y
    nd = D(n)
    mx = sx / nd
    my = sy / nd
    sxx = ZERO
    syy = ZERO
    sxy = ZERO
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    if sxx <= ZERO or syy <= ZERO:
        return None
    return _clamp(sxy / (sxx * syy).sqrt(), -ONE, ONE)


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_obj(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj).encode("ascii")).hexdigest()


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return _sha256_obj(body)


def verify_snapshot_sha256(snapshot: Mapping[str, Any]) -> bool:
    claimed = snapshot.get("snapshot_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    expected = compute_snapshot_sha256(snapshot)
    return hmac.compare_digest(claimed, expected)


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _iso_close_ts(day: str) -> str:
    return (date.fromisoformat(day) + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")


def _day_close_epoch_ms(day: str) -> int:
    dt = datetime.combine(date.fromisoformat(day) + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _rebal_frac(coin: str) -> Decimal:
    bp = HL_TAKER_LARGE_BP if coin in mfs.LARGE_LIQUID_COINS else HL_TAKER_OTHER_BP
    return bp / TEN_THOUSAND


def _safe_label(value: Any, default: str = "UNKNOWN") -> str:
    if isinstance(value, str) and _LABEL_RE.match(value.strip()):
        return value.strip()
    return default


# ---------------------------------------------------------------------------
# Exact-Decimal Black-Scholes (for BVOL VRP hedged short straddle)
# ---------------------------------------------------------------------------


_BS_CTX = Context(prec=18, rounding=ROUND_HALF_EVEN)
_INV_SQRT2 = D("0.707106781186547524")
_ERF_P = D("0.3275911")
_ERF_A1 = D("0.254829592")
_ERF_A2 = D("-0.284496736")
_ERF_A3 = D("1.421413741")
_ERF_A4 = D("-1.453152027")
_ERF_A5 = D("1.061405429")


def _fast_dec_norm_cdf(x: Decimal) -> Decimal:
    """Pure-Decimal Abramowitz-Stegun 7.1.26 Normal CDF (exact Decimal, ~1.5e-7 accuracy, 30x faster)."""
    z = x * _INV_SQRT2
    sign = -ONE if z < ZERO else ONE
    az = abs(z)
    if az >= D("7.5"):
        return ONE if sign > ZERO else ZERO
    t = ONE / (ONE + _ERF_P * az)
    poly = ((((_ERF_A5 * t + _ERF_A4) * t + _ERF_A3) * t + _ERF_A2) * t + _ERF_A1) * t
    erf_z = sign * (ONE - poly * (-(az * az)).exp())
    return HALF * (ONE + erf_z)


def _bs_call(spot: Decimal, strike: Decimal, sigma: Decimal, t_yr: Decimal) -> Decimal:
    if spot <= ZERO or strike <= ZERO or t_yr <= ZERO:
        return ZERO
    if sigma <= ZERO:
        return max(spot - strike, ZERO)
    with localcontext(_BS_CTX):
        s_rt = sigma * t_yr.sqrt()
        if s_rt <= ZERO:
            return max(spot - strike, ZERO)
        d1 = ((spot / strike).ln() + HALF * s_rt * s_rt) / s_rt
        d2 = d1 - s_rt
        return max(ZERO, spot * _fast_dec_norm_cdf(d1) - strike * _fast_dec_norm_cdf(d2))


def _bs_put(spot: Decimal, strike: Decimal, sigma: Decimal, t_yr: Decimal) -> Decimal:
    return max(ZERO, _bs_call(spot, strike, sigma, t_yr) - spot + strike)


# ---------------------------------------------------------------------------
# Unified multi-vertical market bundle (real local parquets OR CI fixture)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FourHourBar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class MultiVerticalBundle:
    master_dates: Tuple[str, ...]
    crypto_panel: mfs.CryptoCompoundPanel
    xyz_panel: Optional[mfs.XyzWeekendPanel]
    spot_closes: Mapping[str, Mapping[str, Decimal]]         # coin -> {YYYY-MM-DD: close}
    bvol_iv: Mapping[str, Mapping[str, Decimal]]             # BTC/ETH -> {YYYY-MM-DD: iv_pct}
    unlock_schedules: Mapping[str, Mapping[str, Decimal]]    # coin -> {YYYY-MM-DD: unlocked_tokens}
    etf_closes: Mapping[str, Mapping[str, Decimal]]          # ticker -> {YYYY-MM-DD: close}
    tradfi_closes: Mapping[str, Mapping[str, Decimal]]       # symbol -> {YYYY-MM-DD: close}
    paxg_closes: Mapping[str, Decimal]                       # YYYY-MM-DD -> close
    h4_session_bars: Mapping[str, Mapping[str, Tuple[FourHourBar, ...]]]  # coin -> {day: 6x 4h bars}
    data_origin: str
    notes: Tuple[str, ...]


# ---------------------------------------------------------------------------
# Deterministic multi-regime CI fixture (pure stdlib + Decimal, < 2s)
# ---------------------------------------------------------------------------

CI_START = date(2025, 1, 1)
CI_END = date(2026, 9, 30)
CI_MASTER_START = "2025-04-15"
CI_COINS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK")
CI_ETFS: Tuple[str, ...] = (
    "SPY", "QQQ", "EFA", "TLT", "IEF", "SHY", "GLD", "SLV", "USO", "DBA", "UUP", "FXE",
)
CI_TRADFI: Tuple[str, ...] = ("NVDA", "TSLA", "PLTR", "AAPL", "MSFT", "AMZN", "GOLD", "SILVER")

_CI_REGIMES: Tuple[Tuple[int, str, str, str], ...] = (
    (95, "0.0024", "0.020", "0.00028"),    # bull 1
    (185, "0.0002", "0.018", "0.00014"),   # sideways chop
    (240, "-0.0065", "0.042", "-0.00008"), # sharp crash
    (360, "0.0020", "0.022", "0.00024"),   # sustained recovery
    (460, "-0.0012", "0.026", "0.00006"),  # bear grind
    (560, "0.0026", "0.021", "0.00032"),   # breakout bull 2
    (10_000, "0.0008", "0.023", "0.00020"),# late chop-up
)


class _Lcg:
    """Integer-only LCG for cross-platform bit-exact deterministic CI fixtures."""

    def __init__(self, stream: int) -> None:
        self.state = (0x9E3779B97F4A7C15 * (stream + 1)) % (1 << 64)

    def _u24(self) -> int:
        self.state = (self.state * 6364136223846793005 + 1442695040888963407) % (1 << 64)
        return self.state >> 40

    def normal(self) -> Decimal:
        # Irwin-Hall(6) scaled by sqrt(2): mean 0, variance 1, pure integer-exact
        acc = self._u24() + self._u24() + self._u24() + self._u24() + self._u24() + self._u24()
        return (D(acc) / D(1 << 24) - D(3)) * D("1.41421356")


def _build_ci_fixture_bundle() -> MultiVerticalBundle:
    """Build a rich, multi-regime deterministic CI fixture spanning all 7 verticals."""
    n_days = (CI_END - CI_START).days + 1
    all_dates = tuple((CI_START + timedelta(days=i)).isoformat() for i in range(n_days))
    master_dates = tuple(d for d in all_dates if d >= CI_MASTER_START)

    mkt_rng = _Lcg(11)
    macro_eq_rng = _Lcg(22)
    macro_bd_rng = _Lcg(33)
    macro_cm_rng = _Lcg(44)
    gold_rng = _Lcg(55)
    coin_rng = {c: _Lcg(100 + k) for k, c in enumerate(CI_COINS)}
    fund_rng = {c: _Lcg(200 + k) for k, c in enumerate(CI_COINS)}
    basis_rng = {c: _Lcg(300 + k) for k, c in enumerate(CI_COINS)}
    h4_rng = {c: _Lcg(400 + k) for k, c in enumerate(CI_COINS)}
    etf_rng = {t: _Lcg(500 + k) for k, t in enumerate(CI_ETFS)}
    tf_rng = {s: _Lcg(600 + k) for k, s in enumerate(CI_TRADFI)}

    beta = {c: D("0.95") + D(k) * D("0.07") for k, c in enumerate(CI_COINS)}
    idio_vol = {c: D("0.011") + D(k) * D("0.0014") for k, c in enumerate(CI_COINS)}
    # Persistent cross-sectional funding & unlock structure (strictly causal)
    fund_bias = {c: (D(k) - D("3.0")) * D("0.00004") for k, c in enumerate(CI_COINS)}

    px = {c: D("100") for c in CI_COINS}
    px_min = D("0.01")

    hl_ohlc: Dict[str, Dict[str, mfs.DailyOHLC]] = {c: {} for c in CI_COINS}
    hl_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in CI_COINS}
    bn_f: Dict[str, Dict[str, Decimal]] = {c: {} for c in CI_COINS}
    bn_c: Dict[str, Dict[str, Decimal]] = {c: {} for c in CI_COINS}
    spot_c: Dict[str, Dict[str, Decimal]] = {c: {} for c in CI_COINS}
    peak: Dict[str, Dict[str, Decimal]] = {c: {} for c in CI_COINS}
    pin: Dict[str, Dict[str, bool]] = {c: {} for c in CI_COINS}
    h4_bars: Dict[str, Dict[str, Tuple[FourHourBar, ...]]] = {c: {} for c in CI_COINS[:6]}
    btc_closes: Dict[str, Decimal] = {}

    bvol_iv: Dict[str, Dict[str, Decimal]] = {"BTC": {}, "ETH": {}}
    btc_ret_hist: List[Decimal] = []
    eth_ret_hist: List[Decimal] = []

    etf_px = {t: D("100") for t in CI_ETFS}
    etf_closes: Dict[str, Dict[str, Decimal]] = {t: {} for t in CI_ETFS}
    tf_px = {s: D("100") for s in CI_TRADFI}
    tf_closes: Dict[str, Dict[str, Decimal]] = {s: {} for s in CI_TRADFI}
    paxg_px = D("2000")
    paxg_closes: Dict[str, Decimal] = {}

    # Deterministic public unlock schedules extending +30d past CI_END
    unlock_schedules: Dict[str, Dict[str, Decimal]] = {}
    unlock_coins = ("SOL", "AVAX", "LINK", "DOGE")
    for idx_u, c in enumerate(unlock_coins):
        sched: Dict[str, Decimal] = {}
        supply = D("1000000")
        period = 45 + idx_u * 15
        for day_off in range(n_days + 35):
            dt_s = (CI_START + timedelta(days=day_off)).isoformat()
            if day_off > 30 and (day_off % period) == 0:
                supply = _q(supply * D("1.035"), Q2)
            sched[dt_s] = supply
        unlock_schedules[c] = sched

    # Track slight pre-unlock pressure & post-unlock relief in fixture returns
    etf_drifts = {
        "SPY": D("0.00045"), "QQQ": D("0.00058"), "IWM": D("0.00025"), "EFA": D("0.00028"),
        "EEM": D("0.00018"), "TLT": D("-0.00010"), "IEF": D("0.00008"), "SHY": D("0.00014"),
        "TIP": D("0.00012"), "LQD": D("0.00015"), "GLD": D("0.00052"), "SLV": D("0.00048"),
        "USO": D("0.00010"), "UNG": D("-0.00020"), "DBA": D("0.00022"), "DBB": D("0.00018"),
        "CPER": D("0.00030"), "UUP": D("0.00006"), "FXE": D("-0.00002"), "FXY": D("-0.00008"),
    }
    etf_vols = {
        "SPY": D("0.009"), "QQQ": D("0.012"), "IWM": D("0.013"), "EFA": D("0.009"),
        "EEM": D("0.011"), "TLT": D("0.010"), "IEF": D("0.005"), "SHY": D("0.0012"),
        "TIP": D("0.004"), "LQD": D("0.005"), "GLD": D("0.009"), "SLV": D("0.015"),
        "USO": D("0.018"), "UNG": D("0.025"), "DBA": D("0.008"), "DBB": D("0.012"),
        "CPER": D("0.013"), "UUP": D("0.0045"), "FXE": D("0.0045"), "FXY": D("0.0055"),
    }

    with localcontext(_CALC_CTX):
        prev_mkt_ret = ZERO
        for i, d in enumerate(all_dates):
            dt_obj = date.fromisoformat(d)
            wd = dt_obj.weekday()
            for end_idx, drift_s, vol_s, fund_s in _CI_REGIMES:
                if i < end_idx:
                    drift, vol, fund = D(drift_s), D(vol_s), D(fund_s)
                    break
            # Mild persistence in market factor so trend followers have realistic multi-regime behavior
            m_ret = drift + D("0.08") * prev_mkt_ret + vol * mkt_rng.normal()
            prev_mkt_ret = m_ret

            for c in CI_COINS:
                unlock_eff = ZERO
                if c in unlock_schedules:
                    u_now = unlock_schedules[c][d]
                    d_plus7 = (dt_obj + timedelta(days=7)).isoformat()
                    d_minus5 = (dt_obj - timedelta(days=5)).isoformat()
                    u_fwd = unlock_schedules[c].get(d_plus7, u_now)
                    u_prev = unlock_schedules[c].get(d_minus5, u_now)
                    if u_fwd > u_now * D("1.02"):
                        unlock_eff -= D("0.0030")
                    elif u_now > u_prev * D("1.02"):
                        unlock_eff += D("0.0020")

                prev = px[c]
                if c in h4_bars:
                    # Generate 6 independent 4h random-walk shocks FIRST (zero within-day hindsight drift!),
                    # then roll them up into the exact daily OHLC bar.
                    slot_drift = (beta[c] * drift + unlock_eff) / D("6")
                    slot_mkt = (beta[c] * vol * mkt_rng.normal()) / D("2.44949")
                    slot_vol = idio_vol[c] / D("2.44949")
                    cur_p = prev
                    open_ = cur_p
                    day_hi = cur_p
                    day_lo = cur_p
                    seg_list: List[FourHourBar] = []
                    for slot in range(6):
                        sh_m = slot_mkt if slot == 0 else (beta[c] * vol * h4_rng[c].normal() / D("2.44949"))
                        r_sl = _clamp(slot_drift + D("0.45") * sh_m + slot_vol * h4_rng[c].normal(), D("-0.14"), D("0.18"))
                        nxt_p = _q(max(px_min, cur_p * (ONE + r_sl)), Q4)
                        wick = abs(slot_vol * D("0.35"))
                        hi_s = _q(max(cur_p, nxt_p) * (ONE + wick), Q4)
                        lo_s = _q(max(px_min, min(cur_p, nxt_p) * (ONE - wick)), Q4)
                        seg_list.append(FourHourBar(open=cur_p, high=hi_s, low=lo_s, close=nxt_p))
                        if hi_s > day_hi:
                            day_hi = hi_s
                        if lo_s < day_lo:
                            day_lo = lo_s
                        cur_p = nxt_p
                    close = cur_p
                    high = max(day_hi, open_, close)
                    low = min(day_lo, open_, close)
                    ret = close / prev - ONE
                    h4_bars[c][d] = tuple(seg_list)
                else:
                    z = coin_rng[c].normal()
                    ret = _clamp(beta[c] * m_ret + idio_vol[c] * z + unlock_eff, D("-0.38"), D("0.48"))
                    close = _q(max(px_min, prev * (ONE + ret)), Q4)
                    open_ = _q(max(px_min, prev * (ONE + ret * D("0.15"))), Q4)
                    wick_up = abs(idio_vol[c] * coin_rng[c].normal()) * D("0.45") + vol * D("0.18")
                    wick_dn = abs(idio_vol[c] * coin_rng[c].normal()) * D("0.45") + vol * D("0.18")
                    high = _q(max(open_, close) * (ONE + wick_up), Q4)
                    low = _q(max(px_min, min(open_, close) * (ONE - min(wick_dn, D("0.85")))), Q4)
                    high = max(high, open_, close)
                    low = min(low, open_, close)
                px[c] = close
                hl_ohlc[c][d] = mfs.DailyOHLC(open=open_, high=high, low=low, close=close)

                # Deterministic funding correlated with regime + coin bias + noise; realistic spot-perp basis noise
                f_hl = _q(fund + fund_bias[c] + D("0.00018") * fund_rng[c].normal(), D("0.00000001"))
                hl_f[c][d] = f_hl
                bn_f[c][d] = _q(f_hl + D("0.00006") * fund_rng[c].normal(), D("0.00000001"))
                sp_px = _q(max(px_min, close * (ONE - f_hl * D("2.0") + D("0.0025") * basis_rng[c].normal())), Q4)
                bn_c[c][d] = sp_px
                spot_c[c][d] = sp_px
                peak[c][d] = abs(f_hl) / D("24")
                pin[c][d] = False

                if c == "BTC":
                    btc_closes[d] = close
                    btc_ret_hist.append(ret)
                elif c == "ETH":
                    eth_ret_hist.append(ret)

            # BVOL IV for BTC & ETH: realized vol + realistic positive variance risk premium (~8-12 vol pts)
            for sym, rh in (("BTC", btc_ret_hist), ("ETH", eth_ret_hist)):
                if len(rh) >= 20:
                    rv_ann = _std(rh[-20:]) * SQRT_365 * HUNDRED
                else:
                    rv_ann = D("52")
                vrp_prem = D("9.5") if sym == "BTC" else D("11.0")
                iv_val = _clamp(rv_ann + vrp_prem + D("2.5") * fund_rng[sym].normal(), D("28"), D("125"))
                bvol_iv[sym][d] = _q(iv_val, Q4)

            # Global Macro ETFs (weekdays only, mimicking real NYSE trading days)
            eq_f = macro_eq_rng.normal()
            bd_f = macro_bd_rng.normal()
            cm_f = macro_cm_rng.normal()
            if wd < 5:
                for t in CI_ETFS:
                    if t in ("SPY", "QQQ", "IWM", "EFA", "EEM"):
                        fac = eq_f
                    elif t in ("TLT", "IEF", "SHY", "TIP", "LQD"):
                        fac = bd_f
                    elif t in ("UUP", "FXE", "FXY"):
                        fac = -cm_f * D("0.5") + bd_f * D("0.3")
                    else:
                        fac = cm_f
                    r_etf = _clamp(
                        etf_drifts[t] + etf_vols[t] * (D("0.65") * fac + D("0.76") * etf_rng[t].normal()),
                        D("-0.12"),
                        D("0.12"),
                    )
                    etf_px[t] = _q(max(px_min, etf_px[t] * (ONE + r_etf)), Q4)
                    etf_closes[t][d] = etf_px[t]

            # TradFi / HIP-3 daily prices (staggered onboarding in CI fixture too)
            if d >= "2025-05-15":
                for s_idx, sym in enumerate(CI_TRADFI):
                    s_drift = (D(s_idx % 5) - D("1.5")) * D("0.0005") + D("0.0003")
                    r_tf = _clamp(s_drift + D("0.015") * (D("0.5") * eq_f + D("0.85") * tf_rng[sym].normal()), D("-0.15"), D("0.15"))
                    tf_px[sym] = _q(max(px_min, tf_px[sym] * (ONE + r_tf)), Q4)
                    tf_closes[sym][d] = tf_px[sym]

            # Gold PAXG daily close (24/7, low correlation to crypto, steady secular gold trend)
            r_gold = _clamp(D("0.00048") + D("0.0075") * (D("0.55") * cm_f + D("0.83") * gold_rng.normal()), D("-0.08"), D("0.08"))
            paxg_px = _q(max(px_min, paxg_px * (ONE + r_gold)), Q4)
            paxg_closes[d] = paxg_px

    crypto_panel = mfs.CryptoCompoundPanel(
        dates=all_dates,
        coins=CI_COINS,
        hl_ohlc=hl_ohlc,
        hl_funding=hl_f,
        binance_funding=bn_f,
        binance_closes=bn_c,
        btc_closes=btc_closes,
        hl_hourly_peak_abs=peak,
        hl_cap_pin_accelerating=pin,
    )
    return MultiVerticalBundle(
        master_dates=master_dates,
        crypto_panel=crypto_panel,
        xyz_panel=None,
        spot_closes=spot_c,
        bvol_iv=bvol_iv,
        unlock_schedules=unlock_schedules,
        etf_closes=etf_closes,
        tradfi_closes=tf_closes,
        paxg_closes=paxg_closes,
        h4_session_bars=h4_bars,
        data_origin=ORIGIN_CI,
        notes=("LOCAL_DATA_DIR_ABSENT_OR_EMPTY_USING_CI_FIXTURE",),
    )


# ---------------------------------------------------------------------------
# Local real-parquet loader (read-only, fail-closed, lazy pandas import)
# ---------------------------------------------------------------------------

H1_PREFERRED_COINS: Tuple[str, ...] = (
    "BTC", "ETH", "SOL", "AAVE", "ARB", "AVAX", "BNB", "DOGE", "LINK", "XRP",
)


# W62 F6: this allocator is not a registered study, so it opens no holdout. It no longer reads data/lab/y2026, and every series it
# reads from a folder a sealed window covers (hl/xyz, hl/d1) is clipped to development and asserted clean before any number.
HOLDOUT_GUARD_PURPOSE: str = "max_profit_cherry_pick_allocator"


def _dev_frame(df: Any, root: Path, path: Path) -> Any:
    dataset = path.relative_to(root).as_posix()
    clean = HG.clip_to_development(df, dataset=dataset)
    HG.assert_no_holdout_rows(clean.index, HOLDOUT_GUARD_PURPOSE, dataset=dataset)
    return clean


def _load_local_real_bundle(root: Path) -> MultiVerticalBundle:
    """Load real local parquets strictly read-only into an exact-Decimal MultiVerticalBundle."""
    import pandas as pd  # noqa: PLC0415 - lazy local parquet dependency

    notes: List[str] = []
    crypto_panel = mfs.load_local_crypto_compound_panel(root)
    all_dates = list(crypto_panel.dates)
    if len(all_dates) < 300:
        raise AllocatorError("INSUFFICIENT_CRYPTO_HISTORY", f"Need >=300 days, got {len(all_dates)}")

    # Anchor master evaluation calendar after 120d initial warmup (2023-10-01 .. 2026-09-30 on local data)
    start_anchor = all_dates[min(122, len(all_dates) // 5)]
    master_dates = tuple(d for d in all_dates if d >= start_anchor)
    min_d = all_dates[0]
    max_d = all_dates[-1]

    # 1. XYZ weekend panel
    xyz_panel: Optional[mfs.XyzWeekendPanel] = None
    try:
        xyz_panel = mfs.load_local_xyz_weekend_panel(root)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"XYZ_WEEKEND_UNAVAILABLE:{type(exc).__name__}")

    # 2. Binance Spot daily closes (for Spot-Perp Basis & PAXG)
    spot_closes: Dict[str, Dict[str, Decimal]] = {}
    spot_dir = root / "binance_spot"
    if spot_dir.is_dir():
        for coin in list(crypto_panel.coins) + ["PAXG"]:
            p = spot_dir / f"{coin}USDT.parquet"
            if not p.is_file():
                continue
            df = pd.read_parquet(p, columns=["close"])
            if df.empty or "close" not in df.columns:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            cmap: Dict[str, Decimal] = {}
            for ds, val in zip(idx, df["close"].tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    cmap[ds] = _dec_from_parquet(val, f"spot.{coin}.{ds}")
            if cmap:
                spot_closes[coin] = cmap

    # 3. Binance BVOL daily IV (BTC & ETH)
    bvol_iv: Dict[str, Dict[str, Decimal]] = {}
    bvol_dir = root / "binance_bvol"
    if bvol_dir.is_dir():
        for coin in ("BTC", "ETH"):
            p = bvol_dir / f"{coin}.parquet"
            if not p.is_file():
                continue
            df = pd.read_parquet(p)
            if df.empty or "iv" not in df.columns:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            imap: Dict[str, Decimal] = {}
            for ds, val in zip(idx, df["iv"].tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    imap[ds] = _dec_from_parquet(val, f"bvol.{coin}.{ds}")
            if imap:
                bvol_iv[coin] = imap

    # 4. Public Token Unlock Vesting Schedules (extends +30d past max_d because vesting schedule is public)
    unlock_schedules: Dict[str, Dict[str, Decimal]] = {}
    unlock_dir = root / "unlocks"
    unlock_end = (date.fromisoformat(max_d) + timedelta(days=35)).isoformat()
    if unlock_dir.is_dir():
        for coin in crypto_panel.coins:
            p = unlock_dir / f"{coin}.parquet"
            if not p.is_file():
                continue
            df = pd.read_parquet(p)
            if df.empty or "unlocked" not in df.columns:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            umap: Dict[str, Decimal] = {}
            for ds, val in zip(idx, df["unlocked"].tolist()):
                if min_d <= ds <= unlock_end and val is not None and math.isfinite(val) and val >= 0:
                    umap[ds] = _dec_from_parquet(val, f"unlock.{coin}.{ds}")
            if len(umap) >= 60:
                unlock_schedules[coin] = umap

    # 5. Global Macro ETFs (etf_live parquets preferred, fallback to etf CSVs)
    etf_closes: Dict[str, Dict[str, Decimal]] = {}
    etf_live_dir = root / "etf_live"
    etf_csv_dir = root / "etf"
    etf_start = (date.fromisoformat(min_d) - timedelta(days=200)).isoformat()
    if etf_live_dir.is_dir():
        for p in sorted(etf_live_dir.glob("*_D1.parquet")):
            sym = p.stem.replace("_D1", "")
            df = pd.read_parquet(p, columns=["close"])
            if df.empty or "close" not in df.columns:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            emap: Dict[str, Decimal] = {}
            for ds, val in zip(idx, df["close"].tolist()):
                if etf_start <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    emap[ds] = _dec_from_parquet(val, f"etf.{sym}.{ds}")
            if len(emap) >= 120:
                etf_closes[sym] = emap
    elif etf_csv_dir.is_dir():
        for p in sorted(etf_csv_dir.glob("*_D1.csv")):
            sym = p.stem.replace("_D1", "")
            df = pd.read_csv(p)
            if df.empty or "close" not in df.columns:
                continue
            tcol = "time" if "time" in df.columns else df.columns[0]
            idx = pd.to_datetime(df[tcol]).strftime("%Y-%m-%d")
            emap = {}
            for ds, val in zip(idx, df["close"].tolist()):
                if etf_start <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    emap[ds] = _dec_from_parquet(val, f"etf.{sym}.{ds}")
            if len(emap) >= 120:
                etf_closes[sym] = emap

    # 6. TradFi / HIP-3 xyz + binance_tradfi daily closes
    tradfi_closes: Dict[str, Dict[str, Decimal]] = {}
    # 6a. hl/xyz/d1 (top single stocks & indices)
    hl_xyz_d1 = root / "hl" / "xyz" / "d1"
    if hl_xyz_d1.is_dir():
        for p in sorted(hl_xyz_d1.glob("xyz_*.parquet")):
            sym = p.stem.replace("xyz_", "")
            df = pd.read_parquet(p, columns=["c"])
            if "c" not in df.columns:
                continue
            df = _dev_frame(df, root, p)                        # xyz_holdout 2026-07-01..2026-11-06
            if len(df) < 120:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            tmap: Dict[str, Decimal] = {}
            for ds, val in zip(idx, df["c"].tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    tmap[ds] = _dec_from_parquet(val, f"xyz.{sym}.{ds}")
            if len(tmap) >= 100:
                tradfi_closes[f"XYZ_{sym}"] = tmap
    # 6b. data/xyz/*_1d.parquet (macro xyz commodities/FX)
    xyz_macro_dir = root / "xyz"
    if xyz_macro_dir.is_dir():
        for p in sorted(xyz_macro_dir.glob("xyz_*_1d.parquet")):
            sym = p.stem.replace("xyz_", "").replace("_1d", "")
            key = f"XYZ_{sym}"
            if key in tradfi_closes:
                continue
            df = pd.read_parquet(p, columns=["close"])
            if len(df) < 80 or "close" not in df.columns:
                continue
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            tmap = {}
            for ds, val in zip(idx, df["close"].tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    tmap[ds] = _dec_from_parquet(val, f"xyz_m.{sym}.{ds}")
            if len(tmap) >= 80:
                tradfi_closes[key] = tmap
    # 6c. data/binance_tradfi/*USDT.parquet (hourly -> daily UTC close)
    bn_tf_dir = root / "binance_tradfi"
    if bn_tf_dir.is_dir():
        for p in sorted(bn_tf_dir.glob("*USDT.parquet")):
            sym = p.stem.replace("USDT", "")
            df = pd.read_parquet(p, columns=["close"])
            if df.empty or "close" not in df.columns:
                continue
            d1 = df["close"].resample("1D").last().dropna()
            idx = pd.to_datetime(d1.index).strftime("%Y-%m-%d")
            tmap = {}
            for ds, val in zip(idx, d1.tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    tmap[ds] = _dec_from_parquet(val, f"bn_tf.{sym}.{ds}")
            if len(tmap) >= 80:
                tradfi_closes[f"BNTF_{sym}"] = tmap

    # 7. Gold PAXG daily closes (binance_spot/PAXGUSDT + hl/d1/PAXG + live_paxg/PAXG_5m)
    paxg_closes: Dict[str, Decimal] = dict(spot_closes.get("PAXG", {}))
    hl_paxg = root / "hl" / "d1" / "PAXG.parquet"
    if hl_paxg.is_file():
        df = _dev_frame(pd.read_parquet(hl_paxg, columns=["c"]), root, hl_paxg)   # hl_native_holdout
        if not df.empty and "c" in df.columns:
            idx = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            for ds, val in zip(idx, df["c"].tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    paxg_closes[ds] = _dec_from_parquet(val, f"hl_paxg.{ds}")
    live_paxg_p = root / "live_paxg" / "PAXG_5m.parquet"
    if live_paxg_p.is_file():
        df = pd.read_parquet(live_paxg_p, columns=["close"])
        if not df.empty and "close" in df.columns:
            d1 = df["close"].resample("1D").last().dropna()
            idx = pd.to_datetime(d1.index).strftime("%Y-%m-%d")
            for ds, val in zip(idx, d1.tolist()):
                if min_d <= ds <= max_d and val is not None and math.isfinite(val) and val > 0:
                    paxg_closes[ds] = _dec_from_parquet(val, f"live_paxg.{ds}")

    # 8. Intraday 1h -> 4h closed session bars (h1_fresh + lab/build + live_hl). W62 F6: data/lab/y2026 is a sealed holdout, not read.
    h4_session_bars: Dict[str, Dict[str, Tuple[FourHourBar, ...]]] = {}
    for coin in H1_PREFERRED_COINS:
        frames = []
        # Priority order: older archives first, newer live_hl overrides on overlap
        for candidate in (
            root / "lab" / "build" / f"{coin}.parquet",
            root / "h1_fresh" / f"{coin}.parquet",
            root / "live_hl" / f"{coin}_1h.parquet",
        ):
            if not candidate.is_file():
                continue
            df = pd.read_parquet(candidate)
            if df.empty or "close" not in df.columns:
                continue
            df = _dev_frame(df, root, candidate)
            cols = [c for c in ("open", "high", "low", "close") if c in df.columns]
            sub = df[cols].copy()
            if "open" not in sub.columns:
                sub["open"] = sub["close"]
            if "high" not in sub.columns:
                sub["high"] = sub["close"]
            if "low" not in sub.columns:
                sub["low"] = sub["close"]
            frames.append(sub[["open", "high", "low", "close"]])
        if not frames:
            continue
        merged = pd.concat(frames).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
        merged = merged.loc[min_d:max_d]
        if len(merged) < 24 * 60:
            continue
        # Resample 1h closed bars to 4h UTC closed bars (6 bars per day: 00, 04, 08, 12, 16, 20)
        r4 = merged.resample("4h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        if r4.empty:
            continue
        r4_days = pd.to_datetime(r4.index).strftime("%Y-%m-%d").tolist()
        opens = r4["open"].tolist()
        highs = r4["high"].tolist()
        lows = r4["low"].tolist()
        closes = r4["close"].tolist()
        by_day: Dict[str, List[FourHourBar]] = {}
        for ds, o, h, lo, cl in zip(r4_days, opens, highs, lows, closes):
            if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(lo) and math.isfinite(cl)):
                continue
            if o <= 0 or h <= 0 or lo <= 0 or cl <= 0:
                continue
            do = _dec_from_parquet(o, f"h4.{coin}.{ds}.o")
            dh = _dec_from_parquet(h, f"h4.{coin}.{ds}.h")
            dl = _dec_from_parquet(lo, f"h4.{coin}.{ds}.l")
            dc = _dec_from_parquet(cl, f"h4.{coin}.{ds}.c")
            dh = max(dh, do, dc)
            dl = min(dl, do, dc)
            by_day.setdefault(ds, []).append(FourHourBar(open=do, high=dh, low=dl, close=dc))
        complete = {ds: tuple(bars) for ds, bars in by_day.items() if len(bars) == 6}
        if len(complete) >= 60:
            h4_session_bars[coin] = complete

    notes.append(
        f"LOADED_DATASETS:crypto={len(crypto_panel.coins)},spot={len(spot_closes)},"
        f"bvol={len(bvol_iv)},unlocks={len(unlock_schedules)},etf={len(etf_closes)},"
        f"tradfi={len(tradfi_closes)},paxg={len(paxg_closes)},h1_to_h4={len(h4_session_bars)}"
    )
    return MultiVerticalBundle(
        master_dates=master_dates,
        crypto_panel=crypto_panel,
        xyz_panel=xyz_panel,
        spot_closes=spot_closes,
        bvol_iv=bvol_iv,
        unlock_schedules=unlock_schedules,
        etf_closes=etf_closes,
        tradfi_closes=tradfi_closes,
        paxg_closes=paxg_closes,
        h4_session_bars=h4_session_bars,
        data_origin=ORIGIN_LOCAL,
        notes=tuple(notes),
    )


def _load_bundle(data_dir: Optional[Path | str]) -> MultiVerticalBundle:
    """Load real local data when ``data_dir`` exists and is non-empty; else deterministic CI fixture."""
    root = Path(data_dir) if data_dir is not None else _default_repo_root() / "data"
    if not root.is_dir():
        return _build_ci_fixture_bundle()
    # Empty directory -> CI fixture cleanly
    if not any(root.iterdir()):
        return _build_ci_fixture_bundle()
    return _load_local_real_bundle(root)


# ---------------------------------------------------------------------------
# Fail-closed optional persisted stream ingestion (state/*.json)
# ---------------------------------------------------------------------------


def _reject_json_constant(token: str) -> Any:
    raise AllocatorError("NON_FINITE_JSON_CONSTANT", token)


def _no_dup_json_pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise AllocatorError("DUPLICATE_JSON_KEY", k)
        out[k] = v
    return out


@dataclass
class StrategyResult:
    strategy_id: str
    name: str
    vertical: str
    data_source: str
    returns_1x: Dict[str, Decimal]
    returns_2x: Dict[str, Decimal]
    trade_count: int
    coin_weights: Optional[Dict[str, Dict[str, Decimal]]] = None
    external_source: Optional[str] = None


def _ingest_external_state_streams(
    state_dir: Optional[Path | str],
    master_dates: Sequence[str],
    existing_ids: set[str],
) -> Tuple[List[StrategyResult], List[Dict[str, Any]]]:
    """Optionally ingest persisted daily return streams from ``state/max_profit_verticals.json``
    and ``state/retired_resurrection_lab.json`` (strictly fail-closed, zero host paths in output).
    """
    audit: List[Dict[str, Any]] = []
    ingested: List[StrategyResult] = []
    if state_dir is None:
        for _, fname in OPTIONAL_EXTERNAL_ARTIFACTS:
            audit.append({"artifact": fname, "status": "ABSENT_NO_STATE_DIR", "ingested_count": 0})
        return ingested, audit

    root = Path(state_dir)
    if any(part.lower() in _FORBIDDEN_STATE_PARTS for part in root.parts):
        raise PermissionError("Refusing to read forbidden mainnet/testnet state directory.")

    date_set = set(master_dates)
    for key, fname in OPTIONAL_EXTERNAL_ARTIFACTS:
        path = root / fname
        if not path.exists():
            audit.append({"artifact": fname, "status": "ABSENT", "ingested_count": 0})
            continue
        try:
            resolved_root = root.resolve()
            resolved_path = path.resolve()
            if path.is_symlink() or not path.is_file() or resolved_root not in resolved_path.parents:
                audit.append({"artifact": fname, "status": "REFUSED_INVALID_PATH", "ingested_count": 0})
                continue
            if path.stat().st_size > MAX_ARTIFACT_BYTES:
                audit.append({"artifact": fname, "status": "REFUSED_TOO_LARGE", "ingested_count": 0})
                continue
            raw = path.read_bytes()
            file_sha = hashlib.sha256(raw).hexdigest()
            blob = json.loads(
                raw.decode("utf-8"),
                parse_float=D,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_no_dup_json_pairs,
            )
        except (AllocatorError, OSError, UnicodeDecodeError, ValueError, InvalidOperation) as exc:
            code = exc.code if isinstance(exc, AllocatorError) else "UNREADABLE_OR_CORRUPT"
            audit.append({"artifact": fname, "status": f"REFUSED_{code}", "ingested_count": 0})
            continue

        if not isinstance(blob, Mapping):
            audit.append({"artifact": fname, "status": "REFUSED_NOT_JSON_OBJECT", "ingested_count": 0})
            continue

        # Tolerantly scan known container keys for embedded daily return maps
        candidates: List[Tuple[str, Mapping[str, Any]]] = []
        for container_key in ("strategies", "vertical_strategies", "individual_strategies", "rows", "results", "streams"):
            node = blob.get(container_key)
            if isinstance(node, list):
                for item in node:
                    if isinstance(item, Mapping):
                        sid = item.get("strategy_id") or item.get("id") or item.get("name")
                        if isinstance(sid, str):
                            candidates.append((sid, item))
            elif isinstance(node, Mapping):
                for sid, item in node.items():
                    if isinstance(item, Mapping):
                        candidates.append((str(sid), item))

        count_added = 0
        for raw_sid, item in candidates:
            clean_sid = re.sub(r"[^A-Za-z0-9_]", "_", raw_sid.strip()).upper()[:48]
            if not clean_sid:
                continue
            full_sid = f"EXT_{clean_sid}" if clean_sid in existing_ids else clean_sid
            if full_sid in existing_ids:
                continue

            ret_map_raw: Any = (
                item.get("daily_returns")
                or item.get("returns_1x")
                or item.get("returns")
                or (item.get("after", {}).get("daily_returns") if isinstance(item.get("after"), Mapping) else None)
            )
            if not isinstance(ret_map_raw, Mapping):
                continue

            rets_1x: Dict[str, Decimal] = {}
            bad_val = False
            for ds, rv in ret_map_raw.items():
                if not isinstance(ds, str) or not _DATE_RE.match(ds):
                    continue
                if ds not in date_set:
                    continue
                dv = _dec(rv, lo=D("-0.95"), hi=D("2.0"))
                if dv is None:
                    bad_val = True
                    break
                rets_1x[ds] = dv
            if bad_val or len(rets_1x) < MIN_TRAIN_ACTIVE_DAYS:
                continue

            # Optional 2x stress series; if absent, apply conservative 10 bps/day cost stress haircut
            ret_2x_raw = item.get("daily_returns_2x") or item.get("returns_2x")
            rets_2x: Dict[str, Decimal] = {}
            if isinstance(ret_2x_raw, Mapping):
                for ds, rv in ret_2x_raw.items():
                    if ds in rets_1x:
                        dv = _dec(rv, lo=D("-0.95"), hi=D("2.0"))
                        if dv is not None:
                            rets_2x[ds] = dv
            if len(rets_2x) != len(rets_1x):
                rets_2x = {ds: r - D("0.0001") for ds, r in rets_1x.items()}

            vert = str(item.get("vertical") or "STATARB_MR").upper()
            if vert not in VERTICALS:
                vert = "CRYPTO_TREND" if "TREND" in vert else (
                    "FUNDING_CARRY" if "CARRY" in vert or "FUND" in vert else (
                        "BASIS_VRP" if "BASIS" in vert or "VOL" in vert or "VRP" in vert else (
                            "EVENTS_UNLOCKS" if "UNLOCK" in vert or "EVENT" in vert else (
                                "MACRO_ETF" if "MACRO" in vert or "ETF" in vert else (
                                    "TRADFI_XYZ_GOLD" if "XYZ" in vert or "GOLD" in vert or "TRADFI" in vert else "STATARB_MR"
                                )
                            )
                        )
                    )
                )
            existing_ids.add(full_sid)
            ingested.append(
                StrategyResult(
                    strategy_id=full_sid,
                    name=_safe_label(item.get("name") or item.get("human_name") or full_sid, full_sid),
                    vertical=vert,
                    data_source=f"external_state:{fname}",
                    returns_1x=rets_1x,
                    returns_2x=rets_2x,
                    trade_count=int(item.get("trade_count")) if isinstance(item.get("trade_count"), int) else len(rets_1x) // 7,
                    coin_weights=None,
                    external_source=fname,
                )
            )
            count_added += 1

        audit.append({
            "artifact": fname,
            "status": "LOADED",
            "file_sha256": file_sha,
            "ingested_count": count_added,
        })
    return ingested, audit


# ---------------------------------------------------------------------------
# Fast exact-Decimal crypto feature cache & generic portfolio simulator
# ---------------------------------------------------------------------------


class _CryptoFeatures:
    """Strictly causal per-coin daily feature matrix over ``crypto_panel``."""

    def __init__(self, panel: mfs.CryptoCompoundPanel) -> None:
        self.dates: List[str] = list(panel.dates)
        self.date_idx: Dict[str, int] = {d: i for i, d in enumerate(self.dates)}
        self.coins: List[str] = list(panel.coins)
        self.n: int = len(self.dates)
        self.close: Dict[str, List[Optional[Decimal]]] = {}
        self.high: Dict[str, List[Optional[Decimal]]] = {}
        self.low: Dict[str, List[Optional[Decimal]]] = {}
        self.ret1: Dict[str, List[Optional[Decimal]]] = {}
        self.f_hl: Dict[str, List[Optional[Decimal]]] = {}
        self.f_bn: Dict[str, List[Optional[Decimal]]] = {}

        with localcontext(_CALC_CTX):
            for c in self.coins:
                bars = panel.hl_ohlc.get(c, {})
                cl = [bars[d].close if d in bars else None for d in self.dates]
                hi = [bars[d].high if d in bars else None for d in self.dates]
                lo = [bars[d].low if d in bars else None for d in self.dates]
                self.close[c] = cl
                self.high[c] = hi
                self.low[c] = lo
                self.ret1[c] = [None] + [
                    (cl[i] / cl[i - 1] - ONE) if (cl[i] is not None and cl[i - 1] is not None and cl[i - 1] > ZERO) else None
                    for i in range(1, self.n)
                ]
                fhm = panel.hl_funding.get(c, {})
                fbm = panel.binance_funding.get(c, {})
                self.f_hl[c] = [fhm.get(d) for d in self.dates]
                self.f_bn[c] = [fbm.get(d) for d in self.dates]

            bt = [panel.btc_closes[d] for d in self.dates]
            self.btc_close: List[Decimal] = bt
            self.btc_ret1: List[Optional[Decimal]] = [None] + [bt[i] / bt[i - 1] - ONE for i in range(1, self.n)]

            # Precompute causal BTC MA200 & stress proxy & regime multiplier per date
            btc_ma = mfs.compute_causal_ma_series(self.dates, panel.btc_closes, window=mfs.BTC_MA200_WINDOW)
            box_bp = mfs.compute_causal_btc_stress_proxy_bp(self.dates, panel.btc_closes)
            self.regime_mult: Dict[str, Decimal] = {}
            self.btc_vol20_ann: List[Optional[Decimal]] = [None] * self.n
            for i, d in enumerate(self.dates):
                rm, _ = mfs.compute_throttle_multiplier(
                    throttle_mode="REGIME_GATE",
                    equity_dd=ZERO,
                    btc_close=panel.btc_closes[d],
                    btc_ma200=btc_ma[d],
                    box_stress_bp=box_bp[d],
                )
                self.regime_mult[d] = rm
                if i >= 20:
                    w = [r for r in self.btc_ret1[i - 19: i + 1] if r is not None]
                    if len(w) >= 15:
                        self.btc_vol20_ann[i] = _std(w) * SQRT_365 * HUNDRED

    def ret_between(self, coin: str, i0: int, i1: int) -> Optional[Decimal]:
        if i0 < 0 or i1 >= self.n or i0 >= i1:
            return None
        a, b = self.close[coin][i0], self.close[coin][i1]
        if a is None or b is None or a <= ZERO:
            return None
        return b / a - ONE

    def ret_k(self, coin: str, i: int, k: int) -> Optional[Decimal]:
        return self.ret_between(coin, i - k, i)

    def vol20(self, coin: str, i: int) -> Optional[Decimal]:
        if i < 15:
            return None
        w = [r for r in self.ret1[coin][max(1, i - 19): i + 1] if r is not None]
        if len(w) < 15:
            return None
        sd = _std(w)
        return sd if sd > ZERO else None

    def funding_sum(self, src: Mapping[str, List[Optional[Decimal]]], coin: str, i: int, k: int, min_obs: int) -> Optional[Decimal]:
        vals = [v for v in src[coin][max(0, i - k + 1): i + 1] if v is not None]
        return sum(vals, ZERO) if len(vals) >= min_obs else None


def _ls_thirds(scores: Mapping[str, Decimal], *, long_low: bool, min_coins: int = 6) -> Optional[Dict[str, Decimal]]:
    n = len(scores)
    if n < min_coins:
        return None
    ordered = sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))
    k = max(1, n // 3)
    low, high = ordered[:k], ordered[-k:]
    longs, shorts = (low, high) if long_low else (high, low)
    w = _q(HALF / D(k), Q6)
    out = {c: w for c, _ in longs}
    out.update({c: -w for c, _ in shorts})
    return out


def _simulate_crypto_weights(
    feat: _CryptoFeatures,
    master_dates: Sequence[str],
    raw_weights: Mapping[str, Mapping[str, Decimal]],
    *,
    apply_regime_gate: bool = True,
    include_funding: bool = True,
    cost_mult: Decimal = ONE,
    stop_pct: Decimal = D("0.18"),
) -> Tuple[Dict[str, Decimal], Dict[str, Dict[str, Decimal]], int]:
    """Strictly causal t-close target -> t+1 return + HL funding + taker/slippage + gap stop.

    Target weights decided at day ``d_prev`` close are held over day ``d`` and earn day ``d``'s
    price return and HL funding (minus taker+slippage on turnover and gap-adjusted stop exits).
    """
    rets: Dict[str, Decimal] = {}
    eff_weights: Dict[str, Dict[str, Decimal]] = {}
    held: Dict[str, Decimal] = {}
    trade_count = 0
    master_set = set(master_dates)

    with localcontext(_CALC_CTX):
        for i in range(1, feat.n):
            d_prev = feat.dates[i - 1]
            d = feat.dates[i]
            tgt_raw = raw_weights.get(d_prev, {})
            rm = feat.regime_mult[d_prev] if apply_regime_gate else ONE
            tgt = {c: _q(w * rm, Q6) for c, w in tgt_raw.items() if w != ZERO}

            # Turnover cost on rebalancing from held -> tgt at d_prev close
            rebal_cost = ZERO
            for c in set(tgt) | set(held):
                w_new = tgt.get(c, ZERO)
                w_old = held.get(c, ZERO)
                delta = abs(w_new - w_old)
                if delta > ZERO:
                    rebal_cost += delta * _rebal_frac(c) * cost_mult
                    if (w_old == ZERO and w_new != ZERO) or (w_old * w_new < ZERO):
                        trade_count += 1

            # PnL earned during day d on tgt weights
            day_pnl = ZERO
            next_held: Dict[str, Decimal] = {}
            for c, w in tgt.items():
                cl_prev = feat.close[c][i - 1]
                cl_now = feat.close[c][i]
                hi_now = feat.high[c][i]
                lo_now = feat.low[c][i]
                if cl_prev is None or cl_now is None or cl_prev <= ZERO:
                    next_held[c] = w
                    continue
                stopped = False
                if stop_pct > ZERO and hi_now is not None and lo_now is not None:
                    if w > ZERO and (lo_now / cl_prev - ONE) <= -stop_pct:
                        r_leg = -stop_pct - D("0.0006") * cost_mult
                        stopped = True
                    elif w < ZERO and (hi_now / cl_prev - ONE) >= stop_pct:
                        r_leg = stop_pct + D("0.0006") * cost_mult
                        stopped = True
                    else:
                        r_leg = cl_now / cl_prev - ONE
                else:
                    r_leg = cl_now / cl_prev - ONE

                fund_leg = ZERO
                if include_funding:
                    fr = feat.f_hl[c][i]
                    if fr is not None:
                        fund_leg = -w * fr  # long pays positive funding, short receives
                day_pnl += w * r_leg + fund_leg
                if stopped:
                    rebal_cost += abs(w) * _rebal_frac(c) * cost_mult
                else:
                    next_held[c] = w

            net_r = _clamp(day_pnl - rebal_cost, D("-0.95"), D("1.50"))
            held = next_held
            if d in master_set:
                rets[d] = net_r
                eff_weights[d] = tgt
    return rets, eff_weights, trade_count


def _simulate_asset_panel_weights(
    dates: Sequence[str],
    closes: Mapping[str, Mapping[str, Decimal]],
    raw_weights: Mapping[str, Mapping[str, Decimal]],
    *,
    oneway_bp: Decimal,
    cost_mult: Decimal = ONE,
    master_set: Optional[set[str]] = None,
) -> Tuple[Dict[str, Decimal], int]:
    """Generic strictly causal daily t-close -> t+1 close simulator for ETF / TradFi / Gold panels."""
    rets: Dict[str, Decimal] = {}
    held: Dict[str, Decimal] = {}
    trade_count = 0
    fee_frac = (oneway_bp * cost_mult) / TEN_THOUSAND

    # Track each asset's last known close (handles weekend non-trading days cleanly with 0 return)
    last_px: Dict[str, Decimal] = {}
    if dates:
        d0 = dates[0]
        for sym, cmap in closes.items():
            if d0 in cmap:
                last_px[sym] = cmap[d0]

    with localcontext(_CALC_CTX):
        for i in range(1, len(dates)):
            d_prev = dates[i - 1]
            d = dates[i]
            tgt = raw_weights.get(d_prev, {})
            # Turnover cost only on traded weight changes
            cost = ZERO
            for sym in set(tgt) | set(held):
                w_new = tgt.get(sym, ZERO)
                w_old = held.get(sym, ZERO)
                delta = abs(w_new - w_old)
                if delta > ZERO:
                    cost += delta * fee_frac
                    if (w_old == ZERO and w_new != ZERO) or (w_old * w_new < ZERO):
                        trade_count += 1

            pnl = ZERO
            for sym, w in tgt.items():
                px_now = closes.get(sym, {}).get(d)
                px_prev = last_px.get(sym)
                if px_now is not None and px_prev is not None and px_prev > ZERO:
                    pnl += w * (px_now / px_prev - ONE)

            # Update last known closes using day d
            for sym, cmap in closes.items():
                if d in cmap:
                    last_px[sym] = cmap[d]

            held = dict(tgt)
            if master_set is None or d in master_set:
                rets[d] = _clamp(pnl - cost, D("-0.95"), D("1.50"))
    return rets, trade_count


# ---------------------------------------------------------------------------
# 25 Strictly Causal Individual Strategy Builders Across 7 Verticals
# ---------------------------------------------------------------------------


def _build_weekly_crypto_strategy(
    feat: _CryptoFeatures,
    master_dates: Sequence[str],
    strategy_id: str,
    name: str,
    vertical: str,
    data_source: str,
    weight_fn: Callable[[_CryptoFeatures, int], Optional[Dict[str, Decimal]]],
    *,
    rebalance_daily: bool = False,
    apply_regime_gate: bool = True,
    include_cost_stress: bool = True,
) -> StrategyResult:
    raw: Dict[str, Dict[str, Decimal]] = {}
    held: Dict[str, Decimal] = {}
    with localcontext(_CALC_CTX):
        for i, d in enumerate(feat.dates):
            if rebalance_daily or date.fromisoformat(d).weekday() == 0:
                w = weight_fn(feat, i)
                if w is not None:
                    held = w
            raw[d] = dict(held)

    r1, w1, tc = _simulate_crypto_weights(
        feat, master_dates, raw, apply_regime_gate=apply_regime_gate, cost_mult=ONE,
    )
    if include_cost_stress:
        r2, _, _ = _simulate_crypto_weights(
            feat, master_dates, raw, apply_regime_gate=apply_regime_gate, cost_mult=TWO,
        )
    else:
        r2 = dict(r1)
    return StrategyResult(strategy_id, name, vertical, data_source, r1, r2, tc, coin_weights=w1)


# --- Individual Crypto Signal Functions (strictly causal at index i) ---


def _sig_tsmom(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    scores: Dict[str, Tuple[Decimal, Decimal]] = {}
    for c in f.coins:
        v = f.vol20(c, i)
        if v is None:
            continue
        zs: List[Decimal] = []
        for k in (20, 60, 120):
            rk = f.ret_k(c, i, k)
            if rk is None:
                zs = []
                break
            zs.append(rk / (v * D(k).sqrt()))
        if zs:
            scores[c] = (_mean(zs), v)
    if len(scores) < 6:
        return None
    n = D(len(scores))
    raw: Dict[str, Decimal] = {}
    for c, (z, v) in scores.items():
        if z >= D("0.50"):
            sign = ONE
        elif z <= D("-0.50"):
            sign = -ONE
        else:
            continue
        size = _clamp(D("0.02") / v, D("0.25"), TWO)
        raw[c] = sign * min(D("0.20"), size / n)
    gross = sum((abs(x) for x in raw.values()), ZERO)
    sc = ONE if gross <= D("1.50") else D("1.50") / gross
    return {c: _q(x * sc, Q6) for c, x in raw.items()}


def _sig_donchian(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    if i < 56:
        return None
    raw: Dict[str, Decimal] = {}
    for c in f.coins:
        cl = f.close[c][i]
        v = f.vol20(c, i)
        if cl is None or v is None:
            continue
        hi20_w = [x for x in f.high[c][i - 20: i] if x is not None]
        lo20_w = [x for x in f.low[c][i - 20: i] if x is not None]
        hi55_w = [x for x in f.high[c][i - 55: i] if x is not None]
        lo55_w = [x for x in f.low[c][i - 55: i] if x is not None]
        if len(hi20_w) < 15 or len(hi55_w) < 40:
            continue
        sig = ZERO
        if cl >= max(hi20_w):
            sig += HALF
        elif cl <= min(lo20_w):
            sig -= HALF
        if cl >= max(hi55_w):
            sig += HALF
        elif cl <= min(lo55_w):
            sig -= HALF
        if sig != ZERO:
            raw[c] = sig * _clamp(D("0.015") / v, D("0.20"), D("1.50"))
    if not raw:
        return {}
    gross = sum((abs(x) for x in raw.values()), ZERO)
    cap = D("1.25")
    sc = ONE if gross <= cap else cap / gross
    return {c: _q(_clamp(x * sc, D("-0.20"), D("0.20")), Q6) for c, x in raw.items()}


def _sig_xsmom(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    scores = {c: r for c in f.coins if (r := f.ret_between(c, i - 33, i - 3)) is not None}
    return _ls_thirds(scores, long_low=False)


def _sig_carry_multi_horizon(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    horizons = ((3, 2), (7, 5), (14, 10), (30, 20))
    rank_sum: Dict[str, Decimal] = {}
    rank_cnt: Dict[str, int] = {}
    for k, min_o in horizons:
        vals: Dict[str, Decimal] = {}
        for c in f.coins:
            fb = f.funding_sum(f.f_bn, c, i, k, min_o)
            fh = f.funding_sum(f.f_hl, c, i, k, min_o)
            if fb is not None and fh is not None:
                vals[c] = HALF * (fb + fh)
            elif fb is not None:
                vals[c] = fb
            elif fh is not None:
                vals[c] = fh
        if len(vals) < 6:
            continue
        ordered = sorted(vals.items(), key=lambda kv: (kv[1], kv[0]))
        m = D(len(ordered) - 1)
        for pos, (c, _) in enumerate(ordered):
            # Lower funding -> higher long score (+1), higher funding -> short score (-1)
            r_score = ONE - TWO * (D(pos) / m)
            rank_sum[c] = rank_sum.get(c, ZERO) + r_score
            rank_cnt[c] = rank_cnt.get(c, 0) + 1
    eligible = {c: rank_sum[c] / D(rank_cnt[c]) for c in rank_sum if rank_cnt[c] >= 2}
    if len(eligible) < 6:
        return None
    inv_vol_w: Dict[str, Decimal] = {}
    for c, sc in eligible.items():
        v = f.vol20(c, i)
        if v is not None:
            inv_vol_w[c] = sc / v
    if len(inv_vol_w) < 6:
        return None
    # Dollar-neutralize & scale to gross 1.0
    mean_w = _mean(list(inv_vol_w.values()))
    centered = {c: w - mean_w for c, w in inv_vol_w.items()}
    gross = sum((abs(w) for w in centered.values()), ZERO)
    if gross <= ZERO:
        return None
    return {c: _q(_clamp(w / gross, D("-0.20"), D("0.20")), Q6) for c, w in centered.items()}


def _sig_funding_ir(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    scores: Dict[str, Decimal] = {}
    for c in f.coins:
        vals = [v for v in f.f_hl[c][max(0, i - 29): i + 1] if v is not None]
        if len(vals) < 20:
            continue
        sd = _std(vals)
        if sd > ZERO:
            scores[c] = _mean(vals) / sd
    return _ls_thirds(scores, long_low=True)


def _sig_funding_squeeze(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    raw: Dict[str, Decimal] = {}
    for c in f.coins:
        vals = [v for v in f.f_hl[c][max(0, i - 29): i + 1] if v is not None]
        r3 = f.ret_k(c, i, 3)
        if len(vals) < 20 or r3 is None:
            continue
        sd = _std(vals)
        if sd <= ZERO:
            continue
        z = (vals[-1] - _mean(vals)) / sd
        # Extreme crowded longs + stalling momentum -> contrarian short; extreme crowded shorts + bounce -> long
        if z >= D("2.0") and r3 <= D("0.02"):
            raw[c] = -D("0.15")
        elif z <= D("-2.0") and r3 >= D("-0.02"):
            raw[c] = D("0.15")
    if not raw:
        return {}
    gross = sum((abs(w) for w in raw.values()), ZERO)
    sc = ONE if gross <= ONE else ONE / gross
    return {c: _q(w * sc, Q6) for c, w in raw.items()}


def _sig_carry_trend_hybrid(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    f_scores: Dict[str, Decimal] = {}
    t_scores: Dict[str, Decimal] = {}
    for c in f.coins:
        f7 = f.funding_sum(f.f_bn, c, i, 7, 5)
        if f7 is None:
            f7 = f.funding_sum(f.f_hl, c, i, 7, 5)
        r30 = f.ret_k(c, i, 30)
        v = f.vol20(c, i)
        if f7 is not None and r30 is not None and v is not None:
            f_scores[c] = -f7  # negative funding (short high funding, long low funding)
            t_scores[c] = r30 / (v * D("30").sqrt())
    if len(f_scores) < 6:
        return None
    coins_ok = sorted(f_scores)
    # Cross-sectional z-score blend: 60% carry + 40% trend confirmation
    mf, sf = _mean([f_scores[c] for c in coins_ok]), _std([f_scores[c] for c in coins_ok])
    mt, st = _mean([t_scores[c] for c in coins_ok]), _std([t_scores[c] for c in coins_ok])
    if sf <= ZERO or st <= ZERO:
        return None
    combo = {
        c: D("0.60") * ((f_scores[c] - mf) / sf) + D("0.40") * ((t_scores[c] - mt) / st)
        for c in coins_ok
    }
    return _ls_thirds(combo, long_low=False)


def _sig_btc_residual_mom(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    scores: Dict[str, Decimal] = {}
    for c in f.coins:
        pairs = [
            (f.ret1[c][j], f.btc_ret1[j])
            for j in range(max(1, i - 59), i + 1)
            if f.ret1[c][j] is not None and f.btc_ret1[j] is not None
        ]
        if len(pairs) < 40:
            continue
        xs = [p[1] for p in pairs]
        ys = [p[0] for p in pairs]
        mx, my = _mean(xs), _mean(ys)
        var = sum(((x - mx) * (x - mx) for x in xs), ZERO)
        if var <= ZERO:
            continue
        beta = sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), ZERO) / var
        resid = ZERO
        cnt = 0
        for j in range(max(1, i - 32), max(1, i - 2)):
            rc, rb = f.ret1[c][j], f.btc_ret1[j]
            if rc is not None and rb is not None:
                resid += rc - beta * rb
                cnt += 1
        if cnt >= 22:
            scores[c] = resid
    return _ls_thirds(scores, long_low=False)


def _sig_statarb_rev7(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    r7 = {c: r for c in f.coins if (r := f.ret_k(c, i, 7)) is not None}
    if len(r7) < 6:
        return None
    mkt = _mean(list(r7.values()))
    return _ls_thirds({c: r - mkt for c, r in r7.items()}, long_low=True)


def _sig_short_term_mr3(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    # Active only in non-crisis volatility regimes (BTC 20d ann vol < 85%)
    bv = f.btc_vol20_ann[i]
    if bv is not None and bv >= D("85"):
        return {}
    r3 = {}
    for c in f.coins:
        rk = f.ret_k(c, i, 3)
        v = f.vol20(c, i)
        if rk is not None and v is not None:
            r3[c] = rk / (v * D("3").sqrt())
    if len(r3) < 6:
        return None
    mkt = _mean(list(r3.values()))
    # Only fade genuine 3d dislocation outliers (|z_resid| >= 1.2)
    raw: Dict[str, Decimal] = {}
    for c, z in r3.items():
        res = z - mkt
        if res >= D("1.20"):
            raw[c] = -D("0.12")
        elif res <= D("-1.20"):
            raw[c] = D("0.12")
    if not raw:
        return {}
    # Dollar-neutralize net imbalance
    net = sum(raw.values(), ZERO)
    if net != ZERO and len(raw) >= 2:
        adj = net / D(len(raw))
        raw = {c: w - adj for c, w in raw.items()}
    gross = sum((abs(w) for w in raw.values()), ZERO)
    sc = ONE if gross <= ONE else ONE / gross
    return {c: _q(w * sc, Q6) for c, w in raw.items()}


def _sig_leaky_negative_control(f: _CryptoFeatures, i: int) -> Optional[Dict[str, Decimal]]:
    """NEGATIVE CONTROL ONLY: ranks on forward 5-day return. Never included in portfolios."""
    scores = {c: r for c in f.coins if (r := f.ret_between(c, i, i + 5)) is not None}
    return _ls_thirds(scores, long_low=False)


# --- Specialized Multi-Vertical Strategy Runners ---


def _run_intraday_h1_strategies(
    bundle: MultiVerticalBundle,
    *,
    include_cost_stress: bool = True,
) -> List[StrategyResult]:
    """Run CRYPTO_H1_ASIA_SESSION_BREAKOUT & CRYPTO_H1_FAST_HULL_MOMENTUM on 4h session bars built from 1h data."""
    coins = sorted(bundle.h4_session_bars)
    master_set = set(bundle.master_dates)
    all_days = sorted({d for c in coins for d in bundle.h4_session_bars[c]})

    def sim_asia(cost_mult: Decimal) -> Tuple[Dict[str, Decimal], int]:
        rets: Dict[str, Decimal] = {}
        trades = 0
        with localcontext(_CALC_CTX):
            for d in all_days:
                if d not in master_set:
                    continue
                day_pnls: List[Decimal] = []
                for c in coins:
                    bars = bundle.h4_session_bars[c].get(d)
                    if bars is None or len(bars) != 6:
                        continue
                    # Asia session = bars 0 and 1 (00:00..08:00 UTC), strictly known at 08:00 UTC
                    asia_hi = max(bars[0].high, bars[1].high)
                    asia_lo = min(bars[0].low, bars[1].low)
                    asia_mid = HALF * (asia_hi + asia_lo)
                    if asia_mid <= ZERO:
                        continue
                    rng_pct = (asia_hi - asia_lo) / asia_mid
                    # Filter dead/micro ranges (< 0.5%) or extreme blown-out ranges (> 8%)
                    if rng_pct < D("0.005") or rng_pct > D("0.08"):
                        continue
                    fee_rt = TWO * _rebal_frac(c) * cost_mult
                    # Trigger strictly on closed bar 2 (08-12 UTC) or bar 3 (12-16 UTC); enter at NEXT bar open!
                    entered = False
                    leg_ret = ZERO
                    for idx_b in (2, 3):
                        sig_bar = bars[idx_b]
                        next_bar = bars[idx_b + 1]
                        if sig_bar.close > asia_hi:
                            entry_px = next_bar.open
                            stop_px = asia_mid
                            # Hold through remaining bars to EOD close (bar 5 close)
                            exit_px = bars[5].close
                            for hb in bars[idx_b + 1:]:
                                if hb.low <= stop_px:
                                    exit_px = min(hb.open, stop_px)
                                    break
                            leg_ret = (exit_px / entry_px - ONE) - fee_rt
                            entered = True
                            trades += 1
                            break
                        if sig_bar.close < asia_lo:
                            entry_px = next_bar.open
                            stop_px = asia_mid
                            exit_px = bars[5].close
                            for hb in bars[idx_b + 1:]:
                                if hb.high >= stop_px:
                                    exit_px = max(hb.open, stop_px)
                                    break
                            leg_ret = -(exit_px / entry_px - ONE) - fee_rt
                            entered = True
                            trades += 1
                            break
                    if entered:
                        day_pnls.append(_clamp(leg_ret, D("-0.15"), D("0.20")))
                if day_pnls:
                    # Equal risk across coins active on this session, capped at 100% gross
                    rets[d] = sum(day_pnls, ZERO) / D(max(len(coins), len(day_pnls)))
                else:
                    rets[d] = ZERO
        return rets, trades

    def sim_hull(cost_mult: Decimal) -> Tuple[Dict[str, Decimal], int]:
        rets: Dict[str, Decimal] = {}
        trades = 0
        # Maintain strict chronological EMA state across 4h bars per coin:
        # fast=2 bars (8h), slow=6 bars (24h), trend=18 bars (72h)
        a_fast = TWO / D("3")
        a_slow = TWO / D("7")
        a_trend = TWO / D("19")
        ema_f: Dict[str, Optional[Decimal]] = {c: None for c in coins}
        ema_s: Dict[str, Optional[Decimal]] = {c: None for c in coins}
        ema_t: Dict[str, Optional[Decimal]] = {c: None for c in coins}
        pos: Dict[str, Decimal] = {c: ZERO for c in coins}
        prev_cl: Dict[str, Optional[Decimal]] = {c: None for c in coins}
        bar_cnt: Dict[str, int] = {c: 0 for c in coins}

        with localcontext(_CALC_CTX):
            for d in all_days:
                day_acc = ZERO
                active_c = 0
                for c in coins:
                    bars = bundle.h4_session_bars[c].get(d)
                    if bars is None:
                        continue
                    active_c += 1
                    fee_1w = _rebal_frac(c) * cost_mult
                    c_day_pnl = ZERO
                    for b in bars:
                        # 1. Earn return on position held entering this bar
                        if prev_cl[c] is not None and prev_cl[c] > ZERO and pos[c] != ZERO:
                            c_day_pnl += pos[c] * (b.close / prev_cl[c] - ONE)
                        # 2. Update causal EMAs at bar close
                        if ema_f[c] is None:
                            ema_f[c] = b.close
                            ema_s[c] = b.close
                            ema_t[c] = b.close
                        else:
                            ema_f[c] = a_fast * b.close + (ONE - a_fast) * ema_f[c]  # type: ignore[operator]
                            ema_s[c] = a_slow * b.close + (ONE - a_slow) * ema_s[c]  # type: ignore[operator]
                            ema_t[c] = a_trend * b.close + (ONE - a_trend) * ema_t[c]  # type: ignore[operator]
                        bar_cnt[c] += 1
                        # 3. Decide next bar position at bar close (minimum 18 bars warm-up, deadband 0.4%)
                        tgt = ZERO
                        if bar_cnt[c] >= 18 and ema_f[c] is not None and ema_s[c] is not None and ema_t[c] is not None:
                            spread = (ema_f[c] - ema_s[c]) / ema_s[c]
                            if spread >= D("0.004") and b.close > ema_t[c]:
                                tgt = ONE
                            elif spread <= D("-0.004") and b.close < ema_t[c]:
                                tgt = -ONE
                        delta = abs(tgt - pos[c])
                        if delta > ZERO:
                            c_day_pnl -= delta * fee_1w
                            if tgt != ZERO:
                                trades += 1
                        pos[c] = tgt
                        prev_cl[c] = b.close
                    day_acc += c_day_pnl
                if d in master_set and active_c > 0:
                    rets[d] = _clamp(day_acc / D(active_c), D("-0.25"), D("0.30"))
        return rets, trades

    a1, tc_a = sim_asia(ONE)
    a2 = sim_asia(TWO)[0] if include_cost_stress else dict(a1)
    h1, tc_h = sim_hull(ONE)
    h2 = sim_hull(TWO)[0] if include_cost_stress else dict(h1)

    return [
        StrategyResult(
            "CRYPTO_H1_ASIA_SESSION_BREAKOUT",
            "Intraday 1h Asia-Range Breakout (4h Session Bars)",
            "CRYPTO_TREND",
            "h1_fresh+lab_build+live_hl",
            a1, a2, tc_a,
        ),
        StrategyResult(
            "CRYPTO_H1_FAST_HULL_MOMENTUM",
            "Intraday 1h Fast-EMA/Hull Trend Continuation (8h/24h/72h)",
            "CRYPTO_TREND",
            "h1_fresh+lab_build+live_hl",
            h1, h2, tc_h,
        ),
    ]


def _run_spot_perp_basis_strategy(
    bundle: MultiVerticalBundle,
    feat: _CryptoFeatures,
    *,
    include_cost_stress: bool = True,
) -> StrategyResult:
    """Delta-neutral long Binance spot + short HL perp with turnover hysteresis (enter >=10%/yr, exit <2%/yr)."""
    coins = sorted(c for c in feat.coins if c in bundle.spot_closes)
    master_set = set(bundle.master_dates)
    enter_daily_fund = D("0.10") / DAY_COUNT_365  # 10% annualized entry hurdle
    exit_daily_fund = D("0.02") / DAY_COUNT_365   # 2% annualized exit hysteresis (prevents weekly churn)

    def sim(cost_mult: Decimal) -> Tuple[Dict[str, Decimal], int]:
        rets: Dict[str, Decimal] = {}
        held: Dict[str, Decimal] = {}
        trades = 0
        fee_frac = (SPOT_PLUS_PERP_ONEWAY_BP * cost_mult) / TEN_THOUSAND

        with localcontext(_CALC_CTX):
            for i in range(1, feat.n):
                d_prev = feat.dates[i - 1]
                d = feat.dates[i]
                # Keep existing positions whose 7d funding remains >= 2%/yr; only add new coins on Mondays when >= 10%/yr
                kept: List[str] = []
                for c in sorted(held):
                    f7 = feat.funding_sum(feat.f_hl, c, i - 1, 7, 5)
                    if f7 is not None and (f7 / D("7")) >= exit_daily_fund:
                        kept.append(c)

                if date.fromisoformat(d_prev).weekday() == 0 and len(kept) < 6:
                    cand: List[Tuple[Decimal, str]] = []
                    for c in coins:
                        if c in kept:
                            continue
                        f7 = feat.funding_sum(feat.f_hl, c, i - 1, 7, 5)
                        sp = bundle.spot_closes[c].get(d_prev)
                        pp = feat.close[c][i - 1]
                        if f7 is None or sp is None or pp is None or sp <= ZERO:
                            continue
                        avg_f = f7 / D("7")
                        basis = pp / sp - ONE
                        if avg_f >= enter_daily_fund and basis >= D("-0.005"):
                            cand.append((avg_f, c))
                    cand.sort(key=lambda x: (-x[0], x[1]))
                    for _, c in cand[: (6 - len(kept))]:
                        kept.append(c)

                # Fixed 1/6th slot sizing prevents resizing untouched legs when another slot opens/closes!
                slot_w = _q(ONE / D("6"), Q6)
                tgt = {c: slot_w for c in kept}

                cost = ZERO
                for c in set(tgt) | set(held):
                    delta = abs(tgt.get(c, ZERO) - held.get(c, ZERO))
                    if delta > ZERO:
                        cost += delta * fee_frac
                        if held.get(c, ZERO) == ZERO and tgt.get(c, ZERO) > ZERO:
                            trades += 1

                # Delta-neutral PnL = w * (r_spot - r_perp + hl_funding)
                pnl = ZERO
                for c, w in tgt.items():
                    sp_prev = bundle.spot_closes[c].get(d_prev)
                    sp_now = bundle.spot_closes[c].get(d)
                    pp_prev = feat.close[c][i - 1]
                    pp_now = feat.close[c][i]
                    fr = feat.f_hl[c][i]
                    if (
                        sp_prev is not None and sp_now is not None and sp_prev > ZERO
                        and pp_prev is not None and pp_now is not None and pp_prev > ZERO
                    ):
                        r_spot = sp_now / sp_prev - ONE
                        r_perp = pp_now / pp_prev - ONE
                        f_inc = fr if fr is not None else ZERO
                        # Capital backing 1x spot on Binance + 0.50x perp margin buffer on HL = 1.50x equity
                        pnl += (w / D("1.50")) * (r_spot - r_perp + f_inc)

                held = dict(tgt)
                if d in master_set:
                    rets[d] = _clamp(pnl - cost, D("-0.25"), D("0.25"))
        return rets, trades

    r1, tc = sim(ONE)
    r2 = sim(TWO)[0] if include_cost_stress else dict(r1)
    return StrategyResult(
        "SPOT_PERP_BASIS_CARRY_DN",
        "Delta-Neutral Spot-Perp Cash-and-Carry Basis",
        "BASIS_VRP",
        "binance_spot+hl_d1+funding",
        r1, r2, tc,
    )


def _run_bvol_vrp_strategies(
    bundle: MultiVerticalBundle,
    feat: _CryptoFeatures,
    *,
    include_cost_stress: bool = True,
) -> List[StrategyResult]:
    """Run BVOL_VRP_SHORT_STRADDLE_HEDGED & CRYPTO_VOL_RISK_PREM_TERM_TIMING on Binance BVOL."""
    master_set = set(bundle.master_dates)
    all_dates = feat.dates
    t_7d = D("7") / DAY_COUNT_365

    # Strategy A: 7-tranche rolling short 7d ATM straddle + long 10% OTM protective put (BTC & ETH)
    def sim_straddle(cost_mult: Decimal) -> Tuple[Dict[str, Decimal], int]:
        rets: Dict[str, Decimal] = {}
        trades = 0
        # Open tranches settle 7 days later: track pending settlement payoffs keyed by settle_date
        settle_payoffs: Dict[str, List[Decimal]] = {}
        with localcontext(_CALC_CTX):
            for i in range(len(all_dates) - 7):
                d_entry = all_dates[i]
                d_settle = all_dates[i + 7]
                for coin in ("BTC", "ETH"):
                    iv_val = bundle.bvol_iv.get(coin, {}).get(d_entry)
                    s0 = bundle.spot_closes.get(coin, {}).get(d_entry) or feat.close.get(coin, [None] * feat.n)[i]
                    st = bundle.spot_closes.get(coin, {}).get(d_settle) or feat.close.get(coin, [None] * feat.n)[i + 7]
                    if iv_val is None or s0 is None or st is None or s0 <= ZERO or st <= ZERO:
                        continue
                    # Causal crisis filter: halve size when IV >= 85%
                    size_mult = HALF if iv_val >= D("85") else ONE
                    sig = iv_val / HUNDRED
                    sig_sell = max(D("0.01"), sig - (BVOL_SELL_HAIRCUT_PTS * cost_mult) / HUNDRED)
                    sig_buy = max(D("0.01"), sig + (BVOL_BUY_HAIRCUT_PTS * cost_mult) / HUNDRED)
                    k_atm = s0
                    k_put = s0 * D("0.90")
                    c_atm = _bs_call(s0, k_atm, sig_sell, t_7d)
                    p_atm = _bs_put(s0, k_atm, sig_sell, t_7d)
                    p_otm = _bs_put(s0, k_put, sig_buy, t_7d)
                    prem_net = c_atm + p_atm - p_otm
                    # Deribit-style capped option fee per leg
                    f_base = (BVOL_OPTION_FEE_BP * cost_mult / TEN_THOUSAND) * s0
                    fees = (
                        min(f_base, BVOL_FEE_CAP_SHARE * c_atm)
                        + min(f_base, BVOL_FEE_CAP_SHARE * p_atm)
                        + min(f_base, BVOL_FEE_CAP_SHARE * p_otm)
                    )
                    payoff_short = abs(st - k_atm)
                    payoff_wing = max(k_put - st, ZERO)
                    tranche_ret = size_mult * ((prem_net - payoff_short + payoff_wing - fees) / s0)
                    # 1/7th capital per weekday tranche, 1/2 per coin (BTC, ETH)
                    settle_payoffs.setdefault(d_settle, []).append(tranche_ret / D("14"))
                    if d_settle in master_set:
                        trades += 1
            for d in bundle.master_dates:
                vals = settle_payoffs.get(d)
                if vals:
                    rets[d] = _clamp(sum(vals, ZERO), D("-0.25"), D("0.20"))
                elif d in bundle.bvol_iv.get("BTC", {}):
                    rets[d] = ZERO
        return rets, trades

    # Strategy B: Causal IV-minus-RV risk premium regime timing on BTC & ETH
    def sim_iv_rv_timing(cost_mult: Decimal) -> Tuple[Dict[str, Decimal], int]:
        raw: Dict[str, Dict[str, Decimal]] = {}
        with localcontext(_CALC_CTX):
            for i, d in enumerate(all_dates):
                w: Dict[str, Decimal] = {}
                for coin in ("BTC", "ETH"):
                    iv_val = bundle.bvol_iv.get(coin, {}).get(d)
                    rv_d = feat.vol20(coin, i)
                    if iv_val is None or rv_d is None:
                        continue
                    rv_ann = rv_d * SQRT_365 * HUNDRED
                    spread = iv_val - rv_ann
                    # Calm rich VRP (IV > RV + 5 pts, IV < 80): vol-managed long; RV spike > IV + 8: defensive short hedge
                    if spread >= D("5.0") and iv_val < D("80"):
                        w[coin] = _q(_clamp(D("0.15") / (rv_d * SQRT_365), D("0.10"), D("0.45")), Q6)
                    elif spread <= D("-8.0"):
                        w[coin] = _q(-_clamp(D("0.10") / (rv_d * SQRT_365), D("0.05"), D("0.25")), Q6)
                raw[d] = w
        r, _, tc = _simulate_crypto_weights(
            feat, bundle.master_dates, raw, apply_regime_gate=False, include_funding=True, cost_mult=cost_mult,
        )
        return r, tc

    s1, tc_s = sim_straddle(ONE)
    s2 = sim_straddle(TWO)[0] if include_cost_stress else dict(s1)
    t1, tc_t = sim_iv_rv_timing(ONE)
    t2 = sim_iv_rv_timing(TWO)[0] if include_cost_stress else dict(t1)

    return [
        StrategyResult(
            "BVOL_VRP_SHORT_STRADDLE_HEDGED",
            "BVOL Variance Risk Premium (7d Short Straddle + 10% OTM Put Wing)",
            "BASIS_VRP",
            "binance_bvol+binance_spot",
            s1, s2, tc_s,
        ),
        StrategyResult(
            "CRYPTO_VOL_RISK_PREM_TERM_TIMING",
            "Causal IV-minus-RV Volatility Risk Premium Regime Timing",
            "BASIS_VRP",
            "binance_bvol+hl_d1",
            t1, t2, tc_t,
        ),
    ]


def _run_unlock_event_strategies(
    bundle: MultiVerticalBundle,
    feat: _CryptoFeatures,
    *,
    include_cost_stress: bool = True,
) -> List[StrategyResult]:
    """Run TOKEN_UNLOCK_CLIFF_SHORT_HEDGED & TOKEN_UNLOCK_POST_REBOUND using public vesting schedules."""
    u_coins = sorted(c for c in bundle.unlock_schedules if c in feat.close and c not in ("BTC", "ETH"))
    raw_short: Dict[str, Dict[str, Decimal]] = {}
    raw_rebound: Dict[str, Dict[str, Decimal]] = {}

    with localcontext(_CALC_CTX):
        for i, d in enumerate(feat.dates):
            dt_obj = date.fromisoformat(d)
            d_fwd14 = (dt_obj + timedelta(days=14)).isoformat()
            d_back7 = (dt_obj - timedelta(days=7)).isoformat()

            # 1. Pre-unlock cliff short (public deterministic vesting schedule >= +1.5% over next 14d)
            short_cands: List[Tuple[Decimal, str]] = []
            for c in u_coins:
                if feat.close[c][i] is None:
                    continue
                umap = bundle.unlock_schedules[c]
                u_now = umap.get(d)
                u_fwd = umap.get(d_fwd14)
                if u_now is not None and u_fwd is not None and u_now > ZERO:
                    growth = u_fwd / u_now - ONE
                    if growth >= D("0.015"):
                        short_cands.append((growth, c))
            short_cands.sort(key=lambda x: (-x[0], x[1]))
            w_sh: Dict[str, Decimal] = {}
            if short_cands:
                picks = short_cands[:6]
                per_leg = _q(min(D("0.15"), HALF / D(len(picks))), Q6)
                tot_short = ZERO
                for _, c in picks:
                    w_sh[c] = -per_leg
                    tot_short += per_leg
                # Market-neutral hedge with 50/50 BTC & ETH
                w_sh["BTC"] = _q(tot_short * HALF, Q6)
                w_sh["ETH"] = _q(tot_short * HALF, Q6)
            raw_short[d] = w_sh

            # 2. Post-unlock overhang relief rebound (past 7d unlock >= 1.5% AND 7d price drop <= -5%)
            reb_cands: List[Tuple[Decimal, str]] = []
            for c in u_coins:
                r7 = feat.ret_k(c, i, 7)
                if r7 is None or r7 > D("-0.05"):
                    continue
                umap = bundle.unlock_schedules[c]
                u_now = umap.get(d)
                u_prev = umap.get(d_back7)
                if u_now is not None and u_prev is not None and u_prev > ZERO:
                    past_unlock = u_now / u_prev - ONE
                    if past_unlock >= D("0.015"):
                        reb_cands.append((-r7, c))
            reb_cands.sort(key=lambda x: (-x[0], x[1]))
            w_rb: Dict[str, Decimal] = {}
            if reb_cands:
                picks = reb_cands[:5]
                per_leg = _q(min(D("0.15"), HALF / D(len(picks))), Q6)
                tot_long = ZERO
                for _, c in picks:
                    w_rb[c] = per_leg
                    tot_long += per_leg
                w_rb["BTC"] = _q(-tot_long, Q6)
            raw_rebound[d] = w_rb

    # Smooth to weekly rebalance for pre-unlock short (reduces churn) and 3-day hold for rebound
    raw_short_wk: Dict[str, Dict[str, Decimal]] = {}
    held_s: Dict[str, Decimal] = {}
    for d in feat.dates:
        if date.fromisoformat(d).weekday() in (0, 3):
            held_s = raw_short[d]
        raw_short_wk[d] = dict(held_s)

    rs1, ws1, tc_s = _simulate_crypto_weights(feat, bundle.master_dates, raw_short_wk, apply_regime_gate=False, cost_mult=ONE)
    rs2 = _simulate_crypto_weights(feat, bundle.master_dates, raw_short_wk, apply_regime_gate=False, cost_mult=TWO)[0] if include_cost_stress else dict(rs1)

    rb1, wb1, tc_r = _simulate_crypto_weights(feat, bundle.master_dates, raw_rebound, apply_regime_gate=False, cost_mult=ONE)
    rb2 = _simulate_crypto_weights(feat, bundle.master_dates, raw_rebound, apply_regime_gate=False, cost_mult=TWO)[0] if include_cost_stress else dict(rb1)

    return [
        StrategyResult(
            "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED",
            "Token Unlock Pre-Dump Cliff Short (BTC/ETH Hedged)",
            "EVENTS_UNLOCKS",
            "unlocks+hl_d1+funding",
            rs1, rs2, tc_s, coin_weights=ws1,
        ),
        StrategyResult(
            "TOKEN_UNLOCK_POST_REBOUND",
            "Post-Unlock Forced-Selling Relief Rebound (BTC Hedged)",
            "EVENTS_UNLOCKS",
            "unlocks+hl_d1+funding",
            rb1, rb2, tc_r, coin_weights=wb1,
        ),
    ]


def _run_macro_etf_strategies(
    bundle: MultiVerticalBundle,
    *,
    include_cost_stress: bool = True,
) -> List[StrategyResult]:
    """Run 3 orthogonal Global Macro ETF strategies on data/etf_live (or etf)."""
    tickers = sorted(bundle.etf_closes)
    if len(tickers) < 5:
        return []
    all_dates = list(bundle.crypto_panel.dates)
    master_set = set(bundle.master_dates)

    # Precompute daily trading-day sequences per ETF for exact causal lookbacks (e.g. 20/60/120 trading days)
    etf_tdates: Dict[str, List[str]] = {t: sorted(bundle.etf_closes[t]) for t in tickers}
    etf_pos: Dict[str, Dict[str, int]] = {t: {d: idx for idx, d in enumerate(ds)} for t, ds in etf_tdates.items()}

    def last_tidx(t: str, d: str) -> Optional[int]:
        ds = etf_tdates[t]
        # Binary search for rightmost trading date <= d
        lo, hi = 0, len(ds) - 1
        ans: Optional[int] = None
        while lo <= hi:
            mid = (lo + hi) // 2
            if ds[mid] <= d:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    def etf_ret(t: str, idx: int, k: int) -> Optional[Decimal]:
        if idx < k:
            return None
        ds = etf_tdates[t]
        p0 = bundle.etf_closes[t][ds[idx - k]]
        p1 = bundle.etf_closes[t][ds[idx]]
        return (p1 / p0 - ONE) if p0 > ZERO else None

    def etf_vol20(t: str, idx: int) -> Optional[Decimal]:
        if idx < 20:
            return None
        ds = etf_tdates[t]
        rs: List[Decimal] = []
        for j in range(idx - 19, idx + 1):
            p0 = bundle.etf_closes[t][ds[j - 1]]
            p1 = bundle.etf_closes[t][ds[j]]
            if p0 > ZERO:
                rs.append(p1 / p0 - ONE)
        if len(rs) < 15:
            return None
        sd = _std(rs)
        return sd if sd > ZERO else None

    w_dual: Dict[str, Dict[str, Decimal]] = {}
    w_rp: Dict[str, Dict[str, Decimal]] = {}
    w_cmfx: Dict[str, Dict[str, Decimal]] = {}

    held_dual: Dict[str, Decimal] = {}
    held_rp: Dict[str, Decimal] = {}
    held_cmfx: Dict[str, Decimal] = {}

    rp_pillars = {
        "EQUITY": [t for t in ("SPY", "QQQ", "EFA", "EEM", "IWM") if t in bundle.etf_closes],
        "BOND": [t for t in ("TLT", "IEF", "TIP", "LQD") if t in bundle.etf_closes],
        "COMMODITY": [t for t in ("GLD", "SLV", "USO", "DBA", "CPER", "DBB") if t in bundle.etf_closes],
        "USD": [t for t in ("UUP", "SHY") if t in bundle.etf_closes],
    }
    cmfx_universe = [
        t for t in ("GLD", "SLV", "USO", "UNG", "DBA", "DBB", "DBE", "CPER", "CORN", "SOYB", "WEAT", "UUP", "FXE", "FXY")
        if t in bundle.etf_closes
    ]

    with localcontext(_CALC_CTX):
        for i, d in enumerate(all_dates):
            dt_obj = date.fromisoformat(d)
            # Rebalance dual momentum bi-weekly (1st & 15th or Mondays every 14d), risk parity & cmfx weekly on Mondays
            if i % 14 == 0:
                scores: List[Tuple[Decimal, str, Decimal]] = []
                for t in tickers:
                    if t == "SHY":
                        continue
                    ti = last_tidx(t, d)
                    if ti is None:
                        continue
                    r40 = etf_ret(t, ti, 40)
                    r100 = etf_ret(t, ti, 100)
                    v = etf_vol20(t, ti)
                    if r40 is not None and r100 is not None and v is not None:
                        blend = HALF * r40 + HALF * r100
                        if blend > ZERO:
                            scores.append((blend / v, t, v))
                scores.sort(key=lambda x: (-x[0], x[1]))
                top = scores[:5]
                if top:
                    invs = {t: ONE / v for _, t, v in top}
                    tot = sum(invs.values(), ZERO)
                    held_dual = {t: _q(invs[t] / tot, Q6) for t in invs}
                elif "SHY" in bundle.etf_closes:
                    held_dual = {"SHY": ONE}
                else:
                    held_dual = {}

            if dt_obj.weekday() == 0:
                # Risk Parity Trend across 4 macro pillars
                raw_rp: Dict[str, Decimal] = {}
                active_pillars = [p for p, members in rp_pillars.items() if members]
                if active_pillars:
                    p_budget = ONE / D(len(active_pillars))
                    for p_name in active_pillars:
                        mems = rp_pillars[p_name]
                        invs: Dict[str, Decimal] = {}
                        trends: Dict[str, Decimal] = {}
                        for t in mems:
                            ti = last_tidx(t, d)
                            if ti is None:
                                continue
                            v = etf_vol20(t, ti)
                            r60 = etf_ret(t, ti, 60)
                            if v is not None and r60 is not None:
                                invs[t] = ONE / v
                                trends[t] = ONE if r60 >= ZERO else D("0.25")
                        tot_i = sum(invs.values(), ZERO)
                        if tot_i > ZERO:
                            for t, iv in invs.items():
                                raw_rp[t] = _q(p_budget * (iv / tot_i) * trends[t], Q6)
                held_rp = raw_rp

                # Commodity & FX Long/Short TSMOM
                raw_cf: Dict[str, Decimal] = {}
                for t in cmfx_universe:
                    ti = last_tidx(t, d)
                    if ti is None:
                        continue
                    v = etf_vol20(t, ti)
                    r20 = etf_ret(t, ti, 20)
                    r60 = etf_ret(t, ti, 60)
                    r120 = etf_ret(t, ti, 120)
                    if v is not None and r20 is not None and r60 is not None and r120 is not None:
                        z = (r20 / (v * D("20").sqrt()) + r60 / (v * D("60").sqrt()) + r120 / (v * D("120").sqrt())) / D("3")
                        if z >= D("0.35"):
                            raw_cf[t] = ONE / v
                        elif z <= D("-0.35"):
                            raw_cf[t] = -ONE / v
                if raw_cf:
                    gross = sum((abs(x) for x in raw_cf.values()), ZERO)
                    held_cmfx = {t: _q(_clamp(x / gross, D("-0.25"), D("0.25")), Q6) for t, x in raw_cf.items()}
                else:
                    held_cmfx = {}

            w_dual[d] = dict(held_dual)
            w_rp[d] = dict(held_rp)
            w_cmfx[d] = dict(held_cmfx)

    out: List[StrategyResult] = []
    for sid, name, wmap in (
        ("MACRO_ETF_DUAL_MOMENTUM_ROTATION", "Global Macro ETF Dual Momentum Rotation (28 ETFs)", w_dual),
        ("MACRO_ETF_RISK_PARITY_TREND", "Global Macro 4-Pillar Trend-Filtered Risk Parity", w_rp),
        ("MACRO_COMMODITY_FX_TREND", "Global Macro Commodities & FX Long/Short TSMOM", w_cmfx),
    ):
        r1, tc = _simulate_asset_panel_weights(
            all_dates, bundle.etf_closes, wmap, oneway_bp=ETF_ONEWAY_BP, cost_mult=ONE, master_set=master_set,
        )
        r2 = (
            _simulate_asset_panel_weights(
                all_dates, bundle.etf_closes, wmap, oneway_bp=ETF_ONEWAY_BP, cost_mult=TWO, master_set=master_set,
            )[0]
            if include_cost_stress
            else dict(r1)
        )
        out.append(StrategyResult(sid, name, "MACRO_ETF", "etf_live", r1, r2, tc))
    return out


def _run_tradfi_xyz_gold_strategies(
    bundle: MultiVerticalBundle,
    *,
    include_cost_stress: bool = True,
) -> List[StrategyResult]:
    """Run XYZ_WEEKEND_GAP_FADE_FILTERED, XYZ_TRADFI_CROSS_MOMENTUM, and GOLD_PAXG_TREND_CARRY."""
    out: List[StrategyResult] = []
    all_dates = list(bundle.crypto_panel.dates)
    master_set = set(bundle.master_dates)

    # 1. XYZ Weekend Gap Fade (Filtered arm via repo's verified mfs engine when xyz_panel exists)
    if bundle.xyz_panel is not None:
        feats_xyz = mfs._xyz_friday_features(bundle.xyz_panel)  # noqa: SLF001 - verified sibling helper
        wf1 = mfs.simulate_weekend_fade_book(
            bundle.xyz_panel, filtered=True, cost_multiplier=ONE, precomputed_features=feats_xyz,
        )
        r1 = {d: v for d, v in wf1["daily_returns"].items() if d in master_set}
        if include_cost_stress:
            wf2 = mfs.simulate_weekend_fade_book(
                bundle.xyz_panel, filtered=True, cost_multiplier=TWO, precomputed_features=feats_xyz,
            )
            r2 = {d: v for d, v in wf2["daily_returns"].items() if d in master_set}
        else:
            r2 = dict(r1)
        out.append(
            StrategyResult(
                "XYZ_WEEKEND_GAP_FADE_FILTERED",
                "HIP-3 xyz: Stress-Filtered Weekend Gap Fade",
                "TRADFI_XYZ_GOLD",
                "hl_xyz_4h+funding",
                r1, r2, int(wf1["total_legs_traded"]),
            )
        )
    else:
        # CI deterministic proxy: weekend dislocation fade on tradfi_closes
        w_wf: Dict[str, Dict[str, Decimal]] = {}
        tf_syms = sorted(bundle.tradfi_closes)
        with localcontext(_CALC_CTX):
            for i in range(3, len(all_dates)):
                d = all_dates[i]
                if date.fromisoformat(d).weekday() == 6:  # Sunday close -> fade weekend move into Monday
                    d_fri = all_dates[i - 2]
                    fades: Dict[str, Decimal] = {}
                    for sym in tf_syms:
                        p_fri = bundle.tradfi_closes[sym].get(d_fri)
                        p_sun = bundle.tradfi_closes[sym].get(d)
                        if p_fri is not None and p_sun is not None and p_fri > ZERO:
                            mv = p_sun / p_fri - ONE
                            if abs(mv) >= D("0.015") and abs(mv) <= D("0.08"):
                                fades[sym] = -ONE if mv > ZERO else ONE
                    if fades:
                        w_each = _q(min(D("0.20"), ONE / D(len(fades))), Q6)
                        w_wf[d] = {s: sg * w_each for s, sg in fades.items()}
                    else:
                        w_wf[d] = {}
                else:
                    w_wf[d] = {}
        r1, tc = _simulate_asset_panel_weights(
            all_dates, bundle.tradfi_closes, w_wf, oneway_bp=TRADFI_XYZ_ONEWAY_BP, cost_mult=ONE, master_set=master_set,
        )
        # Keep only dates where tradfi actually exists
        tf_active = {d for cmap in bundle.tradfi_closes.values() for d in cmap}
        r1 = {d: v for d, v in r1.items() if d in tf_active}
        r2 = (
            {
                d: v
                for d, v in _simulate_asset_panel_weights(
                    all_dates, bundle.tradfi_closes, w_wf, oneway_bp=TRADFI_XYZ_ONEWAY_BP, cost_mult=TWO, master_set=master_set,
                )[0].items()
                if d in tf_active
            }
            if include_cost_stress
            else dict(r1)
        )
        out.append(
            StrategyResult(
                "XYZ_WEEKEND_GAP_FADE_FILTERED",
                "HIP-3 xyz: Stress-Filtered Weekend Gap Fade",
                "TRADFI_XYZ_GOLD",
                "hl_xyz_4h+funding",
                r1, r2, tc,
            )
        )

    # 2. TradFi / HIP-3 Single-Stock & Macro Perp Cross-Sectional + Trend Momentum
    tf_syms = sorted(bundle.tradfi_closes)
    if len(tf_syms) >= 6:
        tf_active_days = sorted({d for s in tf_syms for d in bundle.tradfi_closes[s]})
        tf_dates_set = set(tf_active_days)
        w_tf: Dict[str, Dict[str, Decimal]] = {}
        held_tf: Dict[str, Decimal] = {}
        with localcontext(_CALC_CTX):
            for i in range(21, len(all_dates)):
                d = all_dates[i]
                if d not in tf_dates_set:
                    continue
                if date.fromisoformat(d).weekday() == 0:
                    scores: Dict[str, Decimal] = {}
                    for sym in tf_syms:
                        cmap = bundle.tradfi_closes[sym]
                        p_now = cmap.get(d)
                        p5 = cmap.get(all_dates[i - 5])
                        p20 = cmap.get(all_dates[i - 20])
                        if p_now is not None and p5 is not None and p20 is not None and p5 > ZERO and p20 > ZERO:
                            scores[sym] = HALF * (p_now / p5 - ONE) + HALF * (p_now / p20 - ONE)
                    w_new = _ls_thirds(scores, long_low=False, min_coins=6)
                    if w_new is not None:
                        held_tf = w_new
                w_tf[d] = dict(held_tf)
        r1_all, tc_tf = _simulate_asset_panel_weights(
            all_dates, bundle.tradfi_closes, w_tf, oneway_bp=TRADFI_XYZ_ONEWAY_BP, cost_mult=ONE, master_set=master_set,
        )
        r1_tf = {d: v for d, v in r1_all.items() if d in tf_dates_set}
        r2_tf = (
            {
                d: v
                for d, v in _simulate_asset_panel_weights(
                    all_dates, bundle.tradfi_closes, w_tf, oneway_bp=TRADFI_XYZ_ONEWAY_BP, cost_mult=TWO, master_set=master_set,
                )[0].items()
                if d in tf_dates_set
            }
            if include_cost_stress
            else dict(r1_tf)
        )
        out.append(
            StrategyResult(
                "XYZ_TRADFI_CROSS_MOMENTUM",
                "TradFi / HIP-3 Equities & Commodities Momentum (xyz + Binance TradFi)",
                "TRADFI_XYZ_GOLD",
                "hl_xyz+xyz+binance_tradfi",
                r1_tf, r2_tf, tc_tf,
            )
        )

    # 3. Gold PAXG Adaptive Trend & Vol-Managed Carry
    if len(bundle.paxg_closes) >= 120:
        paxg_map = {"PAXG": bundle.paxg_closes}
        w_gold: Dict[str, Dict[str, Decimal]] = {}
        px_hist: List[Decimal] = []
        r_hist: List[Decimal] = []
        with localcontext(_CALC_CTX):
            for d in all_dates:
                px = bundle.paxg_closes.get(d)
                if px is None:
                    w_gold[d] = {}
                    continue
                if px_hist and px_hist[-1] > ZERO:
                    r_hist.append(px / px_hist[-1] - ONE)
                px_hist.append(px)
                if len(px_hist) < 100 or len(r_hist) < 20:
                    w_gold[d] = {}
                    continue
                ma10 = _mean(px_hist[-10:])
                ma50 = _mean(px_hist[-50:])
                ma20 = _mean(px_hist[-20:])
                ma100 = _mean(px_hist[-100:])
                sig = ZERO
                sig += HALF if ma10 > ma50 else -HALF
                sig += HALF if ma20 > ma100 else -HALF
                # Asymmetric gold tilt: full long on bull trend, flat on mixed, half-short on confirmed downtrend
                if sig > ZERO:
                    dir_w = sig
                elif sig < ZERO:
                    dir_w = sig * HALF
                else:
                    dir_w = ZERO
                rv_ann = _std(r_hist[-20:]) * SQRT_365
                vol_scale = _clamp(D("0.12") / max(rv_ann, D("0.04")), D("0.30"), D("1.25"))
                w_gold[d] = {"PAXG": _q(dir_w * vol_scale, Q6)} if dir_w != ZERO else {}
        rg1, tc_g = _simulate_asset_panel_weights(
            all_dates, paxg_map, w_gold, oneway_bp=GOLD_PAXG_ONEWAY_BP, cost_mult=ONE, master_set=master_set,
        )
        rg1 = {d: v for d, v in rg1.items() if d in bundle.paxg_closes}
        rg2 = (
            {
                d: v
                for d, v in _simulate_asset_panel_weights(
                    all_dates, paxg_map, w_gold, oneway_bp=GOLD_PAXG_ONEWAY_BP, cost_mult=TWO, master_set=master_set,
                )[0].items()
                if d in bundle.paxg_closes
            }
            if include_cost_stress
            else dict(rg1)
        )
        out.append(
            StrategyResult(
                "GOLD_PAXG_TREND_CARRY",
                "Gold (PAXG) Dual-Speed Adaptive Trend & Vol-Managed Carry",
                "TRADFI_XYZ_GOLD",
                "binance_spot+hl_d1+live_paxg",
                rg1, rg2, tc_g,
            )
        )
    return out


def _run_l1_pairs_statarb(
    bundle: MultiVerticalBundle,
    feat: _CryptoFeatures,
    *,
    include_cost_stress: bool = True,
) -> StrategyResult:
    """Relative-value major L1 pairs StatArb (30d log-spread z-score entry/exit/stop)."""
    candidate_pairs: Tuple[Tuple[str, str], ...] = (
        ("ETH", "BTC"),
        ("SOL", "ETH"),
        ("AVAX", "SOL"),
        ("LINK", "ETH"),
        ("BNB", "ETH"),
        ("SUI", "SOL"),
    )
    active_pairs = [(a, b) for a, b in candidate_pairs if a in feat.close and b in feat.close]
    raw: Dict[str, Dict[str, Decimal]] = {}
    pair_pos: Dict[Tuple[str, str], Decimal] = {p: ZERO for p in active_pairs}
    spread_hist: Dict[Tuple[str, str], List[Decimal]] = {p: [] for p in active_pairs}
    per_pair_w = _q(HALF / D(max(1, len(active_pairs))), Q6)

    with localcontext(_CALC_CTX):
        for i, d in enumerate(feat.dates):
            w_day: Dict[str, Decimal] = {}
            for pair in active_pairs:
                a, b = pair
                pa, pb = feat.close[a][i], feat.close[b][i]
                if pa is None or pb is None or pa <= ZERO or pb <= ZERO:
                    continue
                sp = (pa / pb).ln()
                hist = spread_hist[pair]
                hist.append(sp)
                if len(hist) < 30:
                    continue
                win = hist[-30:]
                sd = _std(win)
                if sd <= ZERO:
                    continue
                z = (sp - _mean(win)) / sd
                cur = pair_pos[pair]
                if cur == ZERO:
                    if z >= D("1.50") and z < D("3.50"):
                        cur = -ONE  # short A / long B
                    elif z <= D("-1.50") and z > D("-3.50"):
                        cur = ONE   # long A / short B
                else:
                    # Mean-reversion take-profit or divergence stop-out
                    if abs(z) <= D("0.25") or abs(z) >= D("3.50"):
                        cur = ZERO
                pair_pos[pair] = cur
                if cur != ZERO:
                    w_day[a] = w_day.get(a, ZERO) + cur * per_pair_w
                    w_day[b] = w_day.get(b, ZERO) - cur * per_pair_w
            raw[d] = {c: _q(v, Q6) for c, v in w_day.items() if v != ZERO}

    r1, w1, tc = _simulate_crypto_weights(
        feat, bundle.master_dates, raw, apply_regime_gate=False, include_funding=True, cost_mult=ONE,
    )
    r2 = (
        _simulate_crypto_weights(
            feat, bundle.master_dates, raw, apply_regime_gate=False, include_funding=True, cost_mult=TWO,
        )[0]
        if include_cost_stress
        else dict(r1)
    )
    return StrategyResult(
        "CRYPTO_PAIR_L1_SPREAD_STATARB",
        "Major L1 Relative-Value Pairs Spread StatArb (30d Z-Score)",
        "STATARB_MR",
        "hl_d1+funding",
        r1, r2, tc, coin_weights=w1,
    )


def _evaluate_all_individual_strategies(
    bundle: MultiVerticalBundle,
    *,
    include_cost_stress: bool = True,
) -> Tuple[_CryptoFeatures, List[StrategyResult]]:
    """Evaluate all 25 built-in real-data individual strategies across all 7 verticals."""
    feat = _CryptoFeatures(bundle.crypto_panel)
    master_dates = bundle.master_dates
    master_set = set(master_dates)
    results: List[StrategyResult] = []

    # 1. Flagship APEX Upgraded Carry Book (direct upgraded-only mfs engine run for speed & full coverage)
    atr_map = {
        c: mfs.compute_causal_atr_pct_series(bundle.crypto_panel.dates, bundle.crypto_panel.hl_ohlc.get(c, {}), window=mfs.ATR_WINDOW)
        for c in bundle.crypto_panel.coins
    }
    btc_ma_mfs = mfs.compute_causal_ma_series(bundle.crypto_panel.dates, bundle.crypto_panel.btc_closes, window=mfs.BTC_MA200_WINDOW)
    box_bp_mfs = mfs.compute_causal_btc_stress_proxy_bp(bundle.crypto_panel.dates, bundle.crypto_panel.btc_closes)
    raw_bn = mfs.build_causal_carry_raw_weights(bundle.crypto_panel, rank_source="binance", signal_lag_days=0)
    carry_1x = mfs.simulate_carry_with_risk_policy(
        bundle.crypto_panel,
        raw_weights_by_date=raw_bn,
        throttle_mode="REGIME_GATE",
        stop_mode="ATR_4X",
        cost_multiplier=ONE,
        eval_start=master_dates[0],
        eval_end=master_dates[-1],
        precomputed_atr=atr_map,
        precomputed_btc_ma=btc_ma_mfs,
        precomputed_box_bp=box_bp_mfs,
    )
    h7_1x = mfs.simulate_h7_basis_overlay(
        bundle.crypto_panel,
        throttle_mult_by_date=feat.regime_mult,
        cost_multiplier=ONE,
        eval_start=master_dates[0],
        eval_end=master_dates[-1],
    )
    up1_rets = {
        d: carry_1x["daily_returns"][d] + h7_1x["daily_returns"].get(d, ZERO)
        for d in master_dates
        if d in carry_1x["daily_returns"]
    }
    if include_cost_stress:
        carry_2x = mfs.simulate_carry_with_risk_policy(
            bundle.crypto_panel,
            raw_weights_by_date=raw_bn,
            throttle_mode="REGIME_GATE",
            stop_mode="ATR_4X",
            cost_multiplier=TWO,
            eval_start=master_dates[0],
            eval_end=master_dates[-1],
            precomputed_atr=atr_map,
            precomputed_btc_ma=btc_ma_mfs,
            precomputed_box_bp=box_bp_mfs,
        )
        h7_2x = mfs.simulate_h7_basis_overlay(
            bundle.crypto_panel,
            throttle_mult_by_date=feat.regime_mult,
            cost_multiplier=TWO,
            eval_start=master_dates[0],
            eval_end=master_dates[-1],
        )
        up2_rets = {
            d: carry_2x["daily_returns"][d] + h7_2x["daily_returns"].get(d, ZERO)
            for d in master_dates
            if d in carry_2x["daily_returns"]
        }
    else:
        up2_rets = dict(up1_rets)
    up_weights: Dict[str, Dict[str, Decimal]] = {}
    for row in carry_1x["daily_audit"]:
        ds = row.get("d")
        wm = row.get("w", {})
        if isinstance(ds, str) and ds in master_set and isinstance(wm, Mapping):
            up_weights[ds] = {c: D(v) for c, v in wm.items()}
    carry_opens = 0
    prev_w: Dict[str, Decimal] = {}
    for d in master_dates:
        cur_w = up_weights.get(d, {})
        for c, w in cur_w.items():
            if w != ZERO and prev_w.get(c, ZERO) == ZERO:
                carry_opens += 1
        prev_w = cur_w
    results.append(
        StrategyResult(
            "FUNDING_CARRY_BINANCE_RANKED_FUSED",
            "APEX Flagship Binance-Ranked Carry + ATR4x + Regime Gate + H7",
            "FUNDING_CARRY",
            "hl_d1+funding+universe",
            up1_rets, up2_rets, carry_opens, coin_weights=up_weights,
        )
    )

    # 2..10. Core Crypto Daily Signal Strategies
    daily_specs: Tuple[Tuple[str, str, str, str, Callable[[_CryptoFeatures, int], Optional[Dict[str, Decimal]]], bool, bool], ...] = (
        ("CRYPTO_TSMOM_VT_DAILY", "Vol-Targeted Time-Series Momentum (20/60/120d)", "CRYPTO_TREND", "hl_d1", _sig_tsmom, False, True),
        ("CRYPTO_DONCHIAN_BREAKOUT_DAILY", "Dual-Horizon Donchian Channel Breakout (20d/55d)", "CRYPTO_TREND", "hl_d1", _sig_donchian, True, True),
        ("CRYPTO_XSMOM_30D_SKIP3", "Cross-Sectional Crypto Momentum (30d Skip-3d)", "CRYPTO_TREND", "hl_d1", _sig_xsmom, False, True),
        ("FUNDING_CARRY_MULTI_HORIZON_BLEND", "Multi-Horizon Funding Carry Blend (3/7/14/30d)", "FUNDING_CARRY", "hl_d1+funding+universe", _sig_carry_multi_horizon, False, True),
        ("FUNDING_PERSISTENCE_IR", "Funding Information-Ratio Persistence Carry (30d)", "FUNDING_CARRY", "hl_d1+funding", _sig_funding_ir, False, True),
        ("FUNDING_EXTREME_SQUEEZE_CONTRA", "Extreme Funding Crowding Squeeze Contrarian", "FUNDING_CARRY", "hl_d1+funding", _sig_funding_squeeze, True, False),
        ("CRYPTO_CARRY_TREND_HYBRID", "Multi-Horizon Carry x Trend Confirmation Blend", "FUNDING_CARRY", "hl_d1+funding+universe", _sig_carry_trend_hybrid, False, True),
        ("BTC_RESIDUAL_MOMENTUM", "BTC-Beta-Neutral Residual Momentum (60d OLS)", "EVENTS_UNLOCKS", "hl_d1", _sig_btc_residual_mom, False, True),
        ("CRYPTO_STATARB_RESIDUAL_MR_7D", "Cross-Sectional 7d Market-Residual Mean Reversion", "STATARB_MR", "hl_d1", _sig_statarb_rev7, False, True),
        ("CRYPTO_SHORT_TERM_PULLBACK_MR_3D", "Fast 3d Vol-Filtered Pullback Mean Reversion", "STATARB_MR", "hl_d1", _sig_short_term_mr3, True, False),
    )
    for sid, name, vert, src, fn, reb_daily, use_gate in daily_specs:
        results.append(
            _build_weekly_crypto_strategy(
                feat, master_dates, sid, name, vert, src, fn,
                rebalance_daily=reb_daily, apply_regime_gate=use_gate, include_cost_stress=include_cost_stress,
            )
        )

    # 12..13. Intraday 1h -> 4h Session Strategies
    results.extend(_run_intraday_h1_strategies(bundle, include_cost_stress=include_cost_stress))

    # 14. Spot-Perp Basis Cash-and-Carry
    results.append(_run_spot_perp_basis_strategy(bundle, feat, include_cost_stress=include_cost_stress))

    # 15..16. BVOL Variance Risk Premium & IV-RV Timing
    results.extend(_run_bvol_vrp_strategies(bundle, feat, include_cost_stress=include_cost_stress))

    # 17..18. Token Unlock Events (Pre-Dump Cliff Short + Post-Unlock Rebound)
    results.extend(_run_unlock_event_strategies(bundle, feat, include_cost_stress=include_cost_stress))

    # 19..21. Global Macro ETFs (3 strategies)
    results.extend(_run_macro_etf_strategies(bundle, include_cost_stress=include_cost_stress))

    # 22..24. TradFi / HIP-3 xyz & Gold PAXG (3 strategies)
    results.extend(_run_tradfi_xyz_gold_strategies(bundle, include_cost_stress=include_cost_stress))

    # 25. Major L1 Pairs Spread StatArb
    results.append(_run_l1_pairs_statarb(bundle, feat, include_cost_stress=include_cost_stress))

    return feat, results


# ---------------------------------------------------------------------------
# Strictly Causal Purged Walk-Forward Cherry-Picking Allocator
# ---------------------------------------------------------------------------


def _project_bounded_weights(
    raw_scores: Mapping[str, Decimal],
    *,
    min_w: Decimal = CHERRY_MIN_WEIGHT,
    max_w: Decimal = CHERRY_MAX_WEIGHT,
) -> Dict[str, Decimal]:
    """Exact KKT bisection projection of proportional weights onto ``[min_w, max_w]``.

    Finds the unique multiplier ``lam`` such that ``sum(clamp(lam * raw_i, min_w, max_w)) == target_sum``.
    When ``k >= 4``, ``target_sum == 1.00`` (100% invested). When ``1 <= k <= 3``, each sleeve
    is still capped at ``max_w = 0.30`` (so ``target_sum = k * 0.30``, remainder safely in cash).
    """
    keys = sorted(k for k, v in raw_scores.items() if v > ZERO)
    k = len(keys)
    if k == 0:
        return {}
    target_sum = min(ONE, D(k) * max_w)
    if target_sum <= D(k) * min_w:
        eq = _q(target_sum / D(k), Q6)
        return {s: eq for s in keys}
    if target_sum >= D(k) * max_w:
        eq = _q(max_w, Q6)
        return {s: eq for s in keys}

    with localcontext(_CALC_CTX):
        min_score = min(raw_scores[s] for s in keys)
        lo = ZERO
        hi = (max_w / min_score) * TWO
        for _ in range(80):
            mid = (lo + hi) * HALF
            s_val = ZERO
            for s in keys:
                s_val += _clamp(mid * raw_scores[s], min_w, max_w)
            if s_val < target_sum:
                lo = mid
            else:
                hi = mid
        lam = (lo + hi) * HALF
        out = {s: _q(_clamp(lam * raw_scores[s], min_w, max_w), Q6) for s in keys}
        # Exact rounding residual adjustment on an interior weight (never violating [min_w, max_w])
        diff = _q(target_sum, Q6) - sum(out.values(), ZERO)
        if diff != ZERO:
            for s in sorted(keys, key=lambda x: (-out[x], x)):
                cand = out[s] + diff
                if min_w <= cand <= max_w:
                    out[s] = cand
                    break
        return out


@dataclass
class FoldSelection:
    fold_index: int
    train_start: str
    train_end: str
    train_days: int
    purge_start: str
    purge_end: str
    purge_days: int
    test_start: str
    test_end: str
    test_days: int
    eligible_count: int
    passing_count: int
    fallback_used: str
    selected_weights: Dict[str, Decimal]
    train_stats: Dict[str, Dict[str, Decimal]]
    train_basket_ann_vol: Decimal


def _train_metrics_for_series(rets: Sequence[Decimal]) -> Dict[str, Decimal]:
    n = len(rets)
    if n < 2:
        return {"sharpe": ZERO, "pf": ZERO, "max_dd": ONE, "daily_vol": ZERO}
    with localcontext(_CALC_CTX):
        m = _mean(rets)
        sd = _std(rets)
        sr = (m / sd) * SQRT_365 if sd > ZERO else ZERO
        gains = sum((r for r in rets if r > ZERO), ZERO)
        losses = -sum((r for r in rets if r < ZERO), ZERO)
        pf = (gains / losses) if losses > ZERO else (D("99.0") if gains > ZERO else ZERO)
        eq, pk, mdd = ONE, ONE, ZERO
        for r in rets:
            eq = max(ZERO, eq * (ONE + r))
            if eq > pk:
                pk = eq
            if pk > ZERO:
                dd = ONE - eq / pk
                if dd > mdd:
                    mdd = dd
        return {"sharpe": sr, "pf": pf, "max_dd": mdd, "daily_vol": sd}


def _select_cherry_picked_basket(
    train_dates: Sequence[str],
    series_by_id: Mapping[str, Mapping[str, Decimal]],
    *,
    min_obs: int = MIN_TRAIN_ACTIVE_DAYS,
) -> Tuple[Dict[str, Decimal], int, int, str, Dict[str, Dict[str, Decimal]], Decimal]:
    """Strictly causal cherry-pick selection + Inverse-Vol x Positive-Sharpe weighting."""
    eligible_ids: List[str] = []
    train_stats: Dict[str, Dict[str, Decimal]] = {}
    with localcontext(_CALC_CTX):
        for sid in sorted(series_by_id):
            smap = series_by_id[sid]
            r_train = [smap[d] for d in train_dates if d in smap]
            if len(r_train) < min_obs:
                continue
            st = _train_metrics_for_series(r_train)
            if st["daily_vol"] <= ZERO:
                continue
            eligible_ids.append(sid)
            train_stats[sid] = st

        # Pairwise correlation cache (computed strictly on train_dates)
        corr_cache: Dict[Tuple[str, str], Decimal] = {}

        def pair_corr(a: str, b: str) -> Decimal:
            key = (a, b) if a < b else (b, a)
            if key in corr_cache:
                return corr_cache[key]
            ma, mb = series_by_id[a], series_by_id[b]
            xs: List[Decimal] = []
            ys: List[Decimal] = []
            for d in train_dates:
                if d in ma and d in mb:
                    xs.append(ma[d])
                    ys.append(mb[d])
            c = _corr(xs, ys, min_obs=MIN_OVERLAP_CORR_DAYS)
            val = c if c is not None else ZERO
            corr_cache[key] = val
            return val

        passing = [
            sid
            for sid in eligible_ids
            if train_stats[sid]["sharpe"] >= CHERRY_MIN_IS_SHARPE
            and train_stats[sid]["pf"] >= CHERRY_MIN_IS_PF
            and train_stats[sid]["max_dd"] <= CHERRY_MAX_IS_DD
        ]
        passing.sort(key=lambda s: (-train_stats[s]["sharpe"], -train_stats[s]["pf"], s))

        selected: List[str] = []
        fallback_used = "NONE"

        for cand in passing:
            if len(selected) >= CHERRY_MAX_SLEEVES:
                break
            if all(abs(pair_corr(cand, sel)) <= CHERRY_MAX_ABS_CORR for sel in selected):
                selected.append(cand)

        if not selected:
            positives = [
                sid
                for sid in eligible_ids
                if train_stats[sid]["sharpe"] > ZERO and train_stats[sid]["pf"] > ONE
            ]
            positives.sort(key=lambda s: (-train_stats[s]["sharpe"], -train_stats[s]["pf"], s))
            for cand in positives:
                if len(selected) >= CHERRY_FALLBACK_MAX_SLEEVES:
                    break
                if all(abs(pair_corr(cand, sel)) <= CHERRY_MAX_ABS_CORR for sel in selected):
                    selected.append(cand)
            fallback_used = "TOP2_POSITIVE" if selected else "CASH_100PCT"

        if not selected:
            return {}, len(eligible_ids), len(passing), fallback_used, train_stats, D("0.10")

        # Causal Inverse-Vol x Positive-Sharpe Tilt with institutional 8% ann vol floor
        # and Bayes-Stein sample Sharpe cap (2.50) so no single ultra-low-vol or outlier sleeve dominates
        vol_floor_daily = D("0.08") / SQRT_365
        raw_scores: Dict[str, Decimal] = {}
        for sid in selected:
            sr_pos = _clamp(train_stats[sid]["sharpe"], D("0.10"), D("2.50"))
            vol_d = max(train_stats[sid]["daily_vol"], vol_floor_daily)
            raw_scores[sid] = sr_pos / vol_d
        weights = _project_bounded_weights(raw_scores)

        # Causal prior annualized vol of selected basket over train_dates
        basket_rets: List[Decimal] = []
        for d in train_dates:
            r_d = sum((weights[s] * series_by_id[s].get(d, ZERO) for s in weights), ZERO)
            basket_rets.append(r_d)
        b_vol = _std(basket_rets) * SQRT_365
        if b_vol < VOL_FLOOR_ANN:
            b_vol = D("0.08")
        return weights, len(eligible_ids), len(passing), fallback_used, train_stats, b_vol


@dataclass
class WalkForwardRun:
    oos_dates: List[str]
    folds: List[FoldSelection]
    returns_p2: Dict[str, Decimal]
    fold_oos_metrics: List[Dict[str, Any]]
    sleeve_contrib: Dict[str, Dict[str, Decimal]]
    crossing_credit_total: Decimal
    rescale_cost_total: Decimal
    daily_weights: Dict[str, Dict[str, Decimal]]


def _run_purged_walk_forward_cherry_pick(
    master_dates: Sequence[str],
    series_by_id: Mapping[str, Mapping[str, Decimal]],
    coin_weights_by_id: Mapping[str, Optional[Mapping[str, Mapping[str, Decimal]]]],
    *,
    cost_mult: Decimal = ONE,
    fixed_folds: Optional[Sequence[FoldSelection]] = None,
) -> WalkForwardRun:
    """Execute strictly causal purged expanding walk-forward cherry-picking across ``master_dates``."""
    n = len(master_dates)
    first_test_idx = WARMUP_DAYS + PURGE_DAYS
    if n <= first_test_idx + 10:
        raise AllocatorError("INSUFFICIENT_MASTER_DATES", f"Need > {first_test_idx + 10} dates, got {n}")

    folds: List[FoldSelection] = []
    if fixed_folds is not None:
        folds = list(fixed_folds)
    else:
        fold_idx = 0
        test_start_i = first_test_idx
        while test_start_i < n:
            train_end_i = test_start_i - PURGE_DAYS  # exclusive; last train day is train_end_i - 1
            test_end_i = min(n, test_start_i + REBALANCE_STEP_DAYS)
            train_dates = master_dates[:train_end_i]
            wts, elig_n, pass_n, fb, t_stats, b_vol = _select_cherry_picked_basket(train_dates, series_by_id)
            folds.append(
                FoldSelection(
                    fold_index=fold_idx,
                    train_start=master_dates[0],
                    train_end=master_dates[train_end_i - 1],
                    train_days=len(train_dates),
                    purge_start=master_dates[train_end_i],
                    purge_end=master_dates[test_start_i - 1],
                    purge_days=PURGE_DAYS,
                    test_start=master_dates[test_start_i],
                    test_end=master_dates[test_end_i - 1],
                    test_days=test_end_i - test_start_i,
                    eligible_count=elig_n,
                    passing_count=pass_n,
                    fallback_used=fb,
                    selected_weights=wts,
                    train_stats=t_stats,
                    train_basket_ann_vol=b_vol,
                )
            )
            fold_idx += 1
            test_start_i = test_end_i

    # Evaluate each fold strictly out-of-sample with Center Book crossing credit & rescale cost
    oos_dates = list(master_dates[first_test_idx:])
    date_to_fold: Dict[str, FoldSelection] = {}
    for f in folds:
        for d in oos_dates:
            if f.test_start <= d <= f.test_end:
                date_to_fold[d] = f

    returns_p2: Dict[str, Decimal] = {}
    daily_weights: Dict[str, Dict[str, Decimal]] = {}
    sleeve_contrib: Dict[str, Dict[str, Decimal]] = {sid: {} for sid in series_by_id}
    prev_alloc: Dict[str, Decimal] = {}
    prev_coin_w: Dict[str, Mapping[str, Decimal]] = {}
    crossing_total = ZERO
    rescale_total = ZERO
    fold_crossing: Dict[int, Decimal] = {f.fold_index: ZERO for f in folds}
    fold_rets: Dict[int, List[Decimal]] = {f.fold_index: [] for f in folds}
    rebal_fee_noncoin = (FOLD_REBALANCE_COST_BP * cost_mult) / TEN_THOUSAND

    with localcontext(_CALC_CTX):
        for d in oos_dates:
            f = date_to_fold[d]
            alloc = f.selected_weights
            daily_weights[d] = dict(alloc)

            gross_r = ZERO
            for sid, w in alloc.items():
                r_s = series_by_id[sid].get(d, ZERO)
                c_r = w * r_s
                gross_r += c_r
                sleeve_contrib[sid][d] = c_r

            # Center Book internal crossing across coin-weighted sleeves active today
            standalone_trade_cost = ZERO
            net_coin_delta: Dict[str, Decimal] = {}
            cur_coin_w: Dict[str, Mapping[str, Decimal]] = {}
            for sid, w in alloc.items():
                cw_map = coin_weights_by_id.get(sid)
                if cw_map is None:
                    continue
                w_today = cw_map.get(d, {})
                w_yest = prev_coin_w.get(sid, {})
                cur_coin_w[sid] = w_today
                for coin in set(w_today) | set(w_yest):
                    delta = w * (w_today.get(coin, ZERO) - w_yest.get(coin, ZERO))
                    if delta == ZERO:
                        continue
                    standalone_trade_cost += _rebal_frac(coin) * cost_mult * abs(delta)
                    net_coin_delta[coin] = net_coin_delta.get(coin, ZERO) + delta
            netted_trade_cost = sum(
                (_rebal_frac(coin) * cost_mult * abs(dx) for coin, dx in net_coin_delta.items()),
                ZERO,
            )
            credit = max(ZERO, standalone_trade_cost - netted_trade_cost)
            crossing_total += credit
            fold_crossing[f.fold_index] += credit

            # Allocation rescale cost when fold weights change
            rescale = ZERO
            if alloc != prev_alloc:
                coin_drift: Dict[str, Decimal] = {}
                for sid in set(alloc) | set(prev_alloc):
                    dw = alloc.get(sid, ZERO) - prev_alloc.get(sid, ZERO)
                    if dw == ZERO:
                        continue
                    cw_map = coin_weights_by_id.get(sid)
                    if cw_map is not None:
                        w_ref = prev_coin_w.get(sid) or cw_map.get(d, {})
                        for coin, wc in w_ref.items():
                            coin_drift[coin] = coin_drift.get(coin, ZERO) + dw * wc
                    else:
                        rescale += abs(dw) * rebal_fee_noncoin
                rescale += sum((_rebal_frac(coin) * cost_mult * abs(dx) for coin, dx in coin_drift.items()), ZERO)
            rescale_total += rescale

            net_d = _clamp(gross_r + credit - rescale, D("-0.95"), D("1.50"))
            returns_p2[d] = net_d
            fold_rets[f.fold_index].append(net_d)
            prev_alloc = alloc
            prev_coin_w = cur_coin_w

    fold_audit: List[Dict[str, Any]] = []
    for f in folds:
        fr = fold_rets[f.fold_index]
        eq = ONE
        for r in fr:
            eq = max(ZERO, eq * (ONE + r))
        st = _train_metrics_for_series(fr)
        fold_audit.append({
            "fold_index": f.fold_index,
            "train_start": f.train_start,
            "train_end": f.train_end,
            "train_days": f.train_days,
            "purge_start": f.purge_start,
            "purge_end": f.purge_end,
            "purge_days": f.purge_days,
            "test_start": f.test_start,
            "test_end": f.test_end,
            "test_days": f.test_days,
            "eligible_count": f.eligible_count,
            "passing_count": f.passing_count,
            "fallback_used": f.fallback_used,
            "selected_strategy_ids": sorted(f.selected_weights),
            "selected_weights": {k: _s(v, Q4) for k, v in sorted(f.selected_weights.items())},
            "fold_oos_return_pct": _s((eq - ONE) * HUNDRED, Q2),
            "fold_oos_sharpe": _s(st["sharpe"], Q4),
            "fold_center_book_crossing_bps": _s(fold_crossing[f.fold_index] * TEN_THOUSAND, Q2),
        })

    return WalkForwardRun(
        oos_dates=oos_dates,
        folds=folds,
        returns_p2=returns_p2,
        fold_oos_metrics=fold_audit,
        sleeve_contrib=sleeve_contrib,
        crossing_credit_total=crossing_total,
        rescale_cost_total=rescale_total,
        daily_weights=daily_weights,
    )


@dataclass
class VolTargetResult:
    returns: Dict[str, Decimal]
    leverages: Dict[str, Decimal]
    avg_leverage: Decimal
    max_leverage: Decimal
    borrow_drag_bps_yr: Decimal
    dd_brake_days: int


def _apply_causal_vol_target(
    oos_dates: Sequence[str],
    base_returns: Mapping[str, Decimal],
    prior_ann_vol: Decimal,
    *,
    target_vol: Decimal,
    max_leverage: Decimal,
    dd_half: Decimal,
    dd_quarter: Decimal,
    cost_mult: Decimal = ONE,
) -> VolTargetResult:
    """Strictly causal 20d realized-vol scaling + borrow financing + causal DD brakes."""
    rets: Dict[str, Decimal] = {}
    levs: Dict[str, Decimal] = {}
    hist: List[Decimal] = []
    eq = ONE
    peak = ONE
    prev_lev = ONE
    borrow_total = ZERO
    dd_brake_days = 0
    rescale_fee = (LEVERAGE_RESCALE_COST_BP * cost_mult) / TEN_THOUSAND
    daily_borrow = BORROW_RATE_APR / DAY_COUNT_365

    with localcontext(_CALC_CTX):
        for d in oos_dates:
            # 1. Causal vol estimate strictly from hist (< d)
            if len(hist) >= VOL_MIN_OBS:
                rv_ann = _std(hist[-VOL_LOOKBACK_DAYS:]) * SQRT_365
            else:
                rv_ann = prior_ann_vol
            rv_eff = max(rv_ann, VOL_FLOOR_ANN)
            raw_lev = _clamp(target_vol / rv_eff, MIN_LEVERAGE, max_leverage)

            # 2. Causal drawdown brake strictly from eq/peak through d-1
            dd_prev = (ONE - eq / peak) if peak > ZERO else ZERO
            if dd_prev >= dd_quarter:
                dd_mult = D("0.25")
                dd_brake_days += 1
            elif dd_prev >= dd_half:
                dd_mult = HALF
                dd_brake_days += 1
            else:
                dd_mult = ONE
            lev = _q(min(max_leverage, raw_lev * dd_mult), Q4)
            levs[d] = lev

            # 3. Financing drag on borrowed notional (lev > 1.0x) + leverage rescale turnover cost
            borrow = max(ZERO, lev - ONE) * daily_borrow
            borrow_total += borrow
            rescale = abs(lev - prev_lev) * rescale_fee

            r_base = base_returns[d]
            r_net = _clamp(lev * r_base - borrow - rescale, D("-0.95"), D("1.50"))
            rets[d] = r_net

            # 4. Update causal state strictly AFTER day d executes
            hist.append(r_base)
            eq = max(ZERO, eq * (ONE + r_net))
            if eq > peak:
                peak = eq
            prev_lev = lev

        n = D(max(1, len(oos_dates)))
        avg_l = sum(levs.values(), ZERO) / n
        max_l = max(levs.values(), default=ZERO)
        borrow_bps_yr = (borrow_total / n) * DAY_COUNT_365 * TEN_THOUSAND

    return VolTargetResult(
        returns=rets,
        leverages=levs,
        avg_leverage=avg_l,
        max_leverage=max_l,
        borrow_drag_bps_yr=borrow_bps_yr,
        dd_brake_days=dd_brake_days,
    )


def _run_insample_oracle_cherry_pick(
    eval_dates: Sequence[str],
    series_by_id: Mapping[str, Mapping[str, Decimal]],
) -> Tuple[Dict[str, Decimal], Dict[str, Decimal]]:
    """EXPLICITLY IN-SAMPLE HINDSIGHT ORACLE (NOT TRADEABLE) to expose OOS Retention Ratio."""
    weights, _, _, _, _, _ = _select_cherry_picked_basket(eval_dates, series_by_id, min_obs=MIN_TRAIN_ACTIVE_DAYS)
    rets: Dict[str, Decimal] = {}
    with localcontext(_CALC_CTX):
        for d in eval_dates:
            rets[d] = sum((w * series_by_id[s].get(d, ZERO) for s, w in weights.items()), ZERO)
    return rets, weights


# ---------------------------------------------------------------------------
# Performance metrics, CSCV PBO, Equity Curve, Attribution & Causality Proof
# ---------------------------------------------------------------------------


def _compute_full_stats(
    dates: Sequence[str],
    rets: Mapping[str, Decimal],
    *,
    n_trials: int,
) -> Dict[str, Optional[Decimal]]:
    ds = [d for d in dates if d in rets]
    if len(ds) < MIN_STAT_DAYS:
        return {
            "sharpe": None, "sortino": None, "cagr_pct": None, "total_return_pct": None,
            "max_dd_pct": None, "calmar": None, "ann_vol_pct": None, "win_rate_pct": None,
            "profit_factor": None, "dsr": None, "end_nav": None,
        }
    m = mfs.compute_return_metrics(ds, rets, n_trials=n_trials)
    vals = [rets[d] for d in ds]
    with localcontext(_CALC_CTX):
        mean_r = _mean(vals)
        std_r = _std(vals)
        ann_vol_pct = std_r * SQRT_365 * HUNDRED
        down = [v for v in vals if v < ZERO]
        if down:
            down_var = sum((v * v for v in down), ZERO) / D(len(vals))
            down_sd = down_var.sqrt()
            sortino = (mean_r / down_sd) * SQRT_365 if down_sd > ZERO else ZERO
        else:
            sortino = D("99.0") if mean_r > ZERO else ZERO
        nonzero = [v for v in vals if v != ZERO]
        win_rate = (D(sum(1 for v in nonzero if v > ZERO)) * HUNDRED / D(len(nonzero))) if nonzero else ZERO
        gains = sum((v for v in vals if v > ZERO), ZERO)
        losses = -sum((v for v in vals if v < ZERO), ZERO)
        pf = (gains / losses) if losses > ZERO else (D("99.0") if gains > ZERO else ZERO)
        end_nav = D(m["final_equity"]) * HUNDRED
    return {
        "sharpe": D(m["sharpe"]),
        "sortino": sortino,
        "cagr_pct": D(m["cagr_pct"]),
        "total_return_pct": D(m["total_return_pct"]),
        "max_dd_pct": D(m["max_dd_pct"]),
        "calmar": D(m["calmar"]),
        "ann_vol_pct": ann_vol_pct,
        "win_rate_pct": win_rate,
        "profit_factor": pf,
        "dsr": D(m["dsr"]),
        "end_nav": end_nav,
    }


def _single_strategy_block_pbo(dates: Sequence[str], rets: Mapping[str, Decimal]) -> Decimal:
    """Exact CSCV-style probability of OOS degradation across C(8,4)=70 chronological block splits."""
    ds = [d for d in dates if d in rets]
    if len(ds) < 60:
        return ONE
    # Compare strategy against 0-return cash & negated mirror across chronological blocks via exact CSCV
    s_cash = {d: ZERO for d in ds}
    s_neg = {d: -rets[d] for d in ds}
    res = mfs.compute_cscv_pbo(ds, {"a_strategy": rets, "b_cash": s_cash, "c_inverse": s_neg}, max_splits=8)
    return D(res["pbo"])


def _nav_and_dd(dates: Sequence[str], rets: Mapping[str, Decimal]) -> Tuple[List[Decimal], List[Decimal]]:
    nav = HUNDRED
    peak = HUNDRED
    navs: List[Decimal] = []
    dds: List[Decimal] = []
    with localcontext(_CALC_CTX):
        for d in dates:
            nav = max(ZERO, nav * (ONE + rets.get(d, ZERO)))
            if nav > peak:
                peak = nav
            dd = (ONE - nav / peak) * HUNDRED if peak > ZERO else ZERO
            navs.append(nav)
            dds.append(dd)
    return navs, dds


def _sample_curve_indices(n: int, target: int, must_include: Sequence[int]) -> List[int]:
    if n <= target:
        return list(range(n))
    picks = {(k * (n - 1)) // (target - 1) for k in range(target)}
    for idx in must_include:
        if 0 <= idx < n:
            picks.add(idx)
    return sorted(picks)


def _portfolio_verdict(
    *,
    portfolio_id: str,
    data_origin: str,
    oos_sharpe: Optional[Decimal],
    dsr: Optional[Decimal],
    pbo: Optional[Decimal],
    max_dd_pct: Optional[Decimal],
    stress_2x: Optional[Decimal],
) -> str:
    if portfolio_id == "P5_INSAMPLE_ORACLE_CHERRY_PICK":
        return "IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE"
    if portfolio_id == "P6_BTC_BUY_AND_HOLD":
        return "PASSIVE_BENCHMARK"
    if oos_sharpe is None:
        return "INSUFFICIENT_DATA"
    if data_origin == ORIGIN_CI:
        return "CI_BENCHMARK_ONLY_NOT_MARKET_EVIDENCE"
    bars_ok = (
        oos_sharpe >= BAR_OOS_SHARPE
        and dsr is not None and dsr >= BAR_DSR
        and pbo is not None and pbo <= BAR_PBO_MAX
        and max_dd_pct is not None and max_dd_pct <= BAR_MAX_DD_PCT
        and stress_2x is not None and stress_2x > ZERO
    )
    if bars_ok:
        return "PROMOTION_BARS_MET_PENDING_FORWARD_TEST"
    if oos_sharpe >= BAR_OOS_SHARPE and stress_2x is not None and stress_2x > ZERO:
        return "OOS_POSITIVE_BUT_NOT_YET_PROMOTABLE"
    if oos_sharpe > ZERO:
        return "OOS_MARGINAL_OR_COST_SENSITIVE"
    return "OOS_NEGATIVE_OR_FAILED"


def _strategy_verdict(
    *,
    oos_sharpe: Optional[Decimal],
    stress_2x: Optional[Decimal],
    dsr: Optional[Decimal],
    days_active: int,
) -> str:
    if days_active < MIN_STAT_DAYS or oos_sharpe is None:
        return "INSUFFICIENT_HISTORY"
    if oos_sharpe >= BAR_OOS_SHARPE and (stress_2x is not None and stress_2x > ZERO) and (dsr is not None and dsr >= BAR_DSR):
        return "STRONG_OOS_PASS"
    if oos_sharpe >= CHERRY_MIN_IS_SHARPE and (stress_2x is not None and stress_2x > ZERO):
        return "POSITIVE_OOS_CANDIDATE"
    if oos_sharpe > ZERO:
        return "MARGINAL_OR_COST_SENSITIVE"
    return "NEGATIVE_OR_FAIL"


def _prove_full_causality(
    bundle: MultiVerticalBundle,
    feat: _CryptoFeatures,
    strategies: Sequence[StrategyResult],
    wf_base: WalkForwardRun,
    p3_base: VolTargetResult,
    p4_base: VolTargetResult,
) -> Dict[str, Any]:
    """Full prefix_sha256 lookahead-shuffling proof covering BOTH signal generation AND cherry-pick selection."""
    oos_dates = wf_base.oos_dates
    # Pick a cut date near the middle of OOS on a Wednesday so Monday rebalances sit inside leaky 5d window
    mid = len(oos_dates) // 2
    cut_date = next((d for d in oos_dates[mid: mid + 7] if date.fromisoformat(d).weekday() == 2), oos_dates[mid])

    def hash_series(s: Mapping[str, Decimal]) -> str:
        return _sha256_obj({d: str(v) for d, v in sorted(s.items()) if d <= cut_date})

    def hash_weights(w: Mapping[str, Mapping[str, Decimal]]) -> str:
        return _sha256_obj({d: {k: str(v) for k, v in sorted(wm.items())} for d, wm in sorted(w.items()) if d <= cut_date})

    checks: List[Dict[str, Any]] = []
    neg_controls: List[Dict[str, Any]] = []

    # 1. Signal Causality Proof: perturb crypto_panel strictly after cut_date and re-run signals
    perturbed_panel = mfs._perturb_crypto_panel_after_cut(bundle.crypto_panel, cut_date)  # noqa: SLF001
    feat_pert = _CryptoFeatures(perturbed_panel)

    for sname, sfn in (
        ("signal_TSMOM", _sig_tsmom),
        ("signal_CARRY_MULTI", _sig_carry_multi_horizon),
        ("signal_STATARB_REV7", _sig_statarb_rev7),
    ):
        wb: Dict[str, Dict[str, Decimal]] = {}
        wp: Dict[str, Dict[str, Decimal]] = {}
        hb_h: Dict[str, Decimal] = {}
        hp_h: Dict[str, Decimal] = {}
        for i, d in enumerate(feat.dates):
            if date.fromisoformat(d).weekday() == 0:
                t1 = sfn(feat, i)
                t2 = sfn(feat_pert, i)
                if t1 is not None:
                    hb_h = t1
                if t2 is not None:
                    hp_h = t2
            wb[d] = dict(hb_h)
            wp[d] = dict(hp_h)
        h_base, h_pert = hash_weights(wb), hash_weights(wp)
        checks.append({
            "check": sname,
            "base_prefix_sha256": h_base,
            "perturbed_prefix_sha256": h_pert,
            "equal": h_base == h_pert,
        })

    # Negative Control 1: Leaky forward-5d signal MUST break prefix hash!
    lb: Dict[str, Dict[str, Decimal]] = {}
    lp: Dict[str, Dict[str, Decimal]] = {}
    hb_l: Dict[str, Decimal] = {}
    hp_l: Dict[str, Decimal] = {}
    for i, d in enumerate(feat.dates):
        if date.fromisoformat(d).weekday() == 0:
            t1 = _sig_leaky_negative_control(feat, i)
            t2 = _sig_leaky_negative_control(feat_pert, i)
            if t1 is not None:
                hb_l = t1
            if t2 is not None:
                hp_l = t2
        lb[d] = dict(hb_l)
        lp[d] = dict(hp_l)
    hl_base, hl_pert = hash_weights(lb), hash_weights(lp)
    neg_controls.append({
        "check": "negative_control_leaky_signal_5d_forward",
        "base_prefix_sha256": hl_base,
        "perturbed_prefix_sha256": hl_pert,
        "detected_leak": hl_base != hl_pert,
    })

    # 2. Cherry-Pick Allocator Causality Proof: violently invert/perturb ALL strategy returns strictly > cut_date
    series_base = {s.strategy_id: s.returns_1x for s in strategies}
    coin_w = {s.strategy_id: s.coin_weights for s in strategies}
    series_pert: Dict[str, Dict[str, Decimal]] = {}
    for idx_s, s in enumerate(strategies):
        pmap: Dict[str, Decimal] = {}
        bias = D("0.015") if (idx_s % 2 == 0) else D("-0.015")
        for d, r in s.returns_1x.items():
            pmap[d] = r if d <= cut_date else _clamp(-TWO * r + bias, D("-0.50"), D("0.50"))
        series_pert[s.strategy_id] = pmap

    wf_pert = _run_purged_walk_forward_cherry_pick(bundle.master_dates, series_pert, coin_w, cost_mult=ONE)
    prior_vol_pert = wf_pert.folds[0].train_basket_ann_vol if wf_pert.folds else D("0.10")
    p3_pert = _apply_causal_vol_target(
        wf_pert.oos_dates, wf_pert.returns_p2, prior_vol_pert,
        target_vol=VOL15_TARGET, max_leverage=VOL15_MAX_LEV, dd_half=VOL15_DD_HALF, dd_quarter=VOL15_DD_QUARTER,
    )
    p4_pert = _apply_causal_vol_target(
        wf_pert.oos_dates, wf_pert.returns_p2, prior_vol_pert,
        target_vol=VOL25_TARGET, max_leverage=VOL25_MAX_LEV, dd_half=VOL25_DD_HALF, dd_quarter=VOL25_DD_QUARTER,
    )

    h_p2_b, h_p2_p = hash_series(wf_base.returns_p2), hash_series(wf_pert.returns_p2)
    h_w_b, h_w_p = hash_weights(wf_base.daily_weights), hash_weights(wf_pert.daily_weights)
    h_p3_b, h_p3_p = hash_series(p3_base.returns), hash_series(p3_pert.returns)
    h_p4_b, h_p4_p = hash_series(p4_base.returns), hash_series(p4_pert.returns)
    checks.extend([
        {"check": "allocator_P2_oos_returns", "base_prefix_sha256": h_p2_b, "perturbed_prefix_sha256": h_p2_p, "equal": h_p2_b == h_p2_p},
        {"check": "allocator_cherry_pick_weights", "base_prefix_sha256": h_w_b, "perturbed_prefix_sha256": h_w_p, "equal": h_w_b == h_w_p},
        {"check": "allocator_P3_vol15_returns", "base_prefix_sha256": h_p3_b, "perturbed_prefix_sha256": h_p3_p, "equal": h_p3_b == h_p3_p},
        {"check": "allocator_P4_vol25_returns", "base_prefix_sha256": h_p4_b, "perturbed_prefix_sha256": h_p4_p, "equal": h_p4_b == h_p4_p},
    ])

    # Negative Control 2: In-Sample Oracle P5 MUST change before cut_date when future > cut_date is perturbed!
    p5_b, _ = _run_insample_oracle_cherry_pick(oos_dates, series_base)
    p5_p, _ = _run_insample_oracle_cherry_pick(oos_dates, series_pert)
    h_p5_b, h_p5_p = hash_series(p5_b), hash_series(p5_p)
    neg_controls.append({
        "check": "negative_control_oracle_P5_hindsight_selection",
        "base_prefix_sha256": h_p5_b,
        "perturbed_prefix_sha256": h_p5_p,
        "detected_leak": h_p5_b != h_p5_p,
    })

    all_causal_ok = all(c["equal"] for c in checks)
    all_neg_detected = all(nc["detected_leak"] for nc in neg_controls)
    return {
        "method": "Future-data perturbation strictly after cut_date; signal weights, cherry-pick selections, and P2/P3/P4 prefix hashes must match bit-for-bit while leaky controls must diverge.",
        "cut_date": cut_date,
        "prefix_sha256": h_p2_b,
        "checks": checks,
        "check_count": len(checks),
        "negative_controls": neg_controls,
        "negative_control_detects_lookahead": all_neg_detected,
        "causal_invariant_holds": all_causal_ok and all_neg_detected,
    }


# ---------------------------------------------------------------------------
# Main Snapshot Builder (Canonical Public API)
# ---------------------------------------------------------------------------


def build_max_profit_cherry_pick_snapshot(
    data_dir: Optional[Path | str] = None,
    state_dir: Optional[Path | str] = None,
    now_ms: Optional[int] = None,
    *,
    include_cost_stress: bool = True,
    include_causality_proof: bool = True,
) -> Dict[str, Any]:
    """Build the complete viewer-safe Wave 35-C Cherry-Picked Max-Profit Meta-Portfolio snapshot."""
    if now_ms is not None:
        if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
            raise AllocatorError("INVALID_NOW_MS", "now_ms must be a positive integer epoch ms")

    bundle = _load_bundle(data_dir)
    master_dates = list(bundle.master_dates)
    as_of_ms = now_ms if now_ms is not None else _day_close_epoch_ms(master_dates[-1])

    # 1. Evaluate all 25 built-in individual strategies + ingest any optional persisted external streams
    feat, strategies = _evaluate_all_individual_strategies(bundle, include_cost_stress=include_cost_stress)
    existing_ids = {s.strategy_id for s in strategies}
    ext_streams, ext_audit = _ingest_external_state_streams(state_dir, master_dates, existing_ids)
    strategies.extend(ext_streams)

    n_candidates = len(strategies)
    effective_trials = int(REGISTRY_TRIALS) + n_candidates

    series_1x = {s.strategy_id: s.returns_1x for s in strategies}
    series_2x = {s.strategy_id: s.returns_2x for s in strategies}
    coin_w_map = {s.strategy_id: s.coin_weights for s in strategies}

    # 2. Run strictly causal purged expanding walk-forward cherry-picking (1x and 2x cost stress)
    wf_1x = _run_purged_walk_forward_cherry_pick(master_dates, series_1x, coin_w_map, cost_mult=ONE)
    oos_dates = wf_1x.oos_dates
    oos_set = set(oos_dates)
    is_dates = master_dates[: WARMUP_DAYS]

    wf_2x = (
        _run_purged_walk_forward_cherry_pick(
            master_dates, series_2x, coin_w_map, cost_mult=TWO, fixed_folds=wf_1x.folds,
        )
        if include_cost_stress
        else wf_1x
    )

    # 3. Build all 6 Side-by-Side Portfolios over exact same OOS evaluation window
    # P1: Equal weight across ALL active individual strategies @ 1x
    def _equal_weight(dates: Sequence[str], smap: Mapping[str, Mapping[str, Decimal]]) -> Dict[str, Decimal]:
        out: Dict[str, Decimal] = {}
        sids = sorted(smap)
        for d in dates:
            vals = [smap[s][d] for s in sids if d in smap[s]]
            if vals:
                out[d] = _mean(vals)
        return out

    p1_full_1x = _equal_weight(master_dates, series_1x)
    p1_oos_1x = {d: p1_full_1x[d] for d in oos_dates if d in p1_full_1x}
    p1_oos_2x = _equal_weight(oos_dates, series_2x)

    # P2: Strictly Causal OOS Cherry-Picked Alpha @ 1x
    p2_oos_1x = wf_1x.returns_p2
    p2_oos_2x = wf_2x.returns_p2

    # P3: Strictly Causal OOS Cherry-Picked Vol 15% Institutional (max 2.5x, DD brakes -8%/-14%)
    prior_vol = wf_1x.folds[0].train_basket_ann_vol if wf_1x.folds else D("0.10")
    p3_1x = _apply_causal_vol_target(
        oos_dates, p2_oos_1x, prior_vol,
        target_vol=VOL15_TARGET, max_leverage=VOL15_MAX_LEV,
        dd_half=VOL15_DD_HALF, dd_quarter=VOL15_DD_QUARTER, cost_mult=ONE,
    )
    p3_2x = (
        _apply_causal_vol_target(
            oos_dates, p2_oos_2x, prior_vol,
            target_vol=VOL15_TARGET, max_leverage=VOL15_MAX_LEV,
            dd_half=VOL15_DD_HALF, dd_quarter=VOL15_DD_QUARTER, cost_mult=TWO,
        )
        if include_cost_stress
        else p3_1x
    )

    # P4: Strictly Causal OOS Cherry-Picked Vol 25% Max Extraction (max 3.5x, DD brakes -12%/-20%)
    p4_1x = _apply_causal_vol_target(
        oos_dates, p2_oos_1x, prior_vol,
        target_vol=VOL25_TARGET, max_leverage=VOL25_MAX_LEV,
        dd_half=VOL25_DD_HALF, dd_quarter=VOL25_DD_QUARTER, cost_mult=ONE,
    )
    p4_2x = (
        _apply_causal_vol_target(
            oos_dates, p2_oos_2x, prior_vol,
            target_vol=VOL25_TARGET, max_leverage=VOL25_MAX_LEV,
            dd_half=VOL25_DD_HALF, dd_quarter=VOL25_DD_QUARTER, cost_mult=TWO,
        )
        if include_cost_stress
        else p4_1x
    )

    # P5: In-Sample Hindsight Oracle Cherry-Pick (EXPLICITLY NOT TRADEABLE)
    p5_oos_1x, p5_oracle_weights = _run_insample_oracle_cherry_pick(oos_dates, series_1x)
    p5_oos_2x = {
        d: sum((w * series_2x[s].get(d, ZERO) for s, w in p5_oracle_weights.items()), ZERO)
        for d in oos_dates
    }

    # P6: Passive BTC Buy-and-Hold
    btc_full: Dict[str, Decimal] = {}
    for i in range(1, feat.n):
        d = feat.dates[i]
        if d in set(master_dates) and feat.btc_ret1[i] is not None:
            btc_full[d] = feat.btc_ret1[i]  # type: ignore[assignment]
    p6_oos = {d: btc_full[d] for d in oos_dates if d in btc_full}

    # 4. Compute multi-configuration CSCV PBO across all candidate strategies + portfolio variants
    cscv_configs: Dict[str, Dict[str, Decimal]] = {
        "00_P1_ALL_EQUAL": {d: p1_oos_1x.get(d, ZERO) for d in oos_dates},
        "01_P2_OOS_CHERRY_1X": {d: p2_oos_1x.get(d, ZERO) for d in oos_dates},
        "02_P3_OOS_VOL15": {d: p3_1x.returns.get(d, ZERO) for d in oos_dates},
        "03_P4_OOS_VOL25": {d: p4_1x.returns.get(d, ZERO) for d in oos_dates},
    }
    for s in strategies:
        if sum(1 for d in oos_dates if d in s.returns_1x) >= MIN_TRAIN_ACTIVE_DAYS:
            cscv_configs[f"S_{s.strategy_id}"] = {d: s.returns_1x.get(d, ZERO) for d in oos_dates}
    cscv_res = mfs.compute_cscv_pbo(oos_dates, cscv_configs, max_splits=12)
    portfolio_pbo = D(cscv_res["pbo"])

    # Helper to format each portfolio block cleanly
    n_oos_dec = D(max(1, len(oos_dates)))
    crossing_bps_yr = (wf_1x.crossing_credit_total / n_oos_dec) * DAY_COUNT_365 * TEN_THOUSAND

    def build_pf_block(
        pid: str,
        label: str,
        desc: str,
        full_series: Mapping[str, Decimal],
        full_dates: Sequence[str],
        oos_series: Mapping[str, Decimal],
        stress_2x_series: Mapping[str, Decimal],
        *,
        avg_lev: Decimal,
        max_lev: Decimal,
        tradeable_oos: bool,
        pbo_val: Optional[Decimal],
        in_sample_tag: Optional[str] = None,
        crossing_bps: Decimal = ZERO,
        borrow_bps: Decimal = ZERO,
        dd_brake_days: int = 0,
    ) -> Tuple[Dict[str, Any], Dict[str, Optional[Decimal]]]:
        st_full = _compute_full_stats(full_dates, full_series, n_trials=effective_trials)
        st_oos = _compute_full_stats(oos_dates, oos_series, n_trials=effective_trials)
        st_2x = _compute_full_stats(oos_dates, stress_2x_series, n_trials=effective_trials)
        verdict = _portfolio_verdict(
            portfolio_id=pid,
            data_origin=bundle.data_origin,
            oos_sharpe=st_oos["sharpe"],
            dsr=st_oos["dsr"],
            pbo=pbo_val,
            max_dd_pct=st_oos["max_dd_pct"],
            stress_2x=st_2x["sharpe"],
        )
        block = {
            "portfolio_id": pid,
            "label": label,
            "description": desc,
            "full_sharpe": _s(st_full["sharpe"], Q4),
            "oos_sharpe": _s(st_oos["sharpe"], Q4),
            "sortino": _s(st_oos["sortino"], Q4),
            "cagr_pct": _s(st_oos["cagr_pct"], Q2),
            "total_return_pct": _s(st_oos["total_return_pct"], Q2),
            "max_dd_pct": _s(st_oos["max_dd_pct"], Q2),
            "calmar": _s(st_oos["calmar"], Q4),
            "ann_vol_pct": _s(st_oos["ann_vol_pct"], Q2),
            "win_rate_pct": _s(st_oos["win_rate_pct"], Q2),
            "profit_factor": _s(st_oos["profit_factor"], Q4),
            "avg_leverage": _s(avg_lev, Q2),
            "max_leverage": _s(max_lev, Q2),
            "cost_stress_2x_sharpe": _s(st_2x["sharpe"], Q4),
            "dsr": _s(st_oos["dsr"], Q4),
            "pbo": _s(pbo_val, Q4),
            "end_nav": _s(st_oos["end_nav"], Q2),
            "tradeable_oos_verified": tradeable_oos,
            "in_sample_tag": in_sample_tag,
            "center_book_crossing_savings_bps_yr": _s(crossing_bps, Q2),
            "borrow_financing_drag_bps_yr": _s(borrow_bps, Q2),
            "dd_brake_active_days": dd_brake_days,
            "verdict": verdict,
        }
        return block, st_oos

    p1_blk, p1_st = build_pf_block(
        "P1_ALL_INDIVIDUALS_EQUAL_1X",
        "All Individual Strategies Equal-Weighted (1x Baseline)",
        "Unfiltered equal-weight average across every active individual strategy at 1x leverage.",
        p1_full_1x, master_dates, p1_oos_1x, p1_oos_2x,
        avg_lev=ONE, max_lev=ONE, tradeable_oos=True, pbo_val=portfolio_pbo,
    )
    p2_blk, p2_st = build_pf_block(
        "P2_OOS_CHERRY_PICKED_ALPHA_1X",
        "Causal OOS Cherry-Picked Alpha (1x Unlevered)",
        "Strictly causal purged expanding walk-forward top-K uncorrelated winners (IS Sharpe>=0.35, PF>=1.03, |corr|<=0.40) + Inverse-Vol x Sharpe weights + Center Book crossing.",
        p2_oos_1x, oos_dates, p2_oos_1x, p2_oos_2x,
        avg_lev=ONE, max_lev=ONE, tradeable_oos=True, pbo_val=portfolio_pbo,
        crossing_bps=crossing_bps_yr,
    )
    p3_blk, p3_st = build_pf_block(
        "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL",
        "Causal OOS Cherry-Picked Vol-15% Institutional",
        "P2 causal OOS cherry-picked winners vol-targeted to 15% ann vol (20d causal RV, max 2.5x gross, 550bp/yr borrow financing on lev>1x, causal DD brakes at -8%/-14%).",
        p3_1x.returns, oos_dates, p3_1x.returns, p3_2x.returns,
        avg_lev=p3_1x.avg_leverage, max_lev=p3_1x.max_leverage, tradeable_oos=True, pbo_val=portfolio_pbo,
        crossing_bps=crossing_bps_yr * p3_1x.avg_leverage,
        borrow_bps=p3_1x.borrow_drag_bps_yr, dd_brake_days=p3_1x.dd_brake_days,
    )
    p4_blk, p4_st = build_pf_block(
        "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION",
        "Causal OOS Cherry-Picked Vol-25% Max Extraction",
        "P2 causal OOS cherry-picked winners vol-targeted to 25% ann vol (20d causal RV, max 3.5x gross, 550bp/yr borrow financing on lev>1x, causal DD brakes at -12%/-20%).",
        p4_1x.returns, oos_dates, p4_1x.returns, p4_2x.returns,
        avg_lev=p4_1x.avg_leverage, max_lev=p4_1x.max_leverage, tradeable_oos=True, pbo_val=portfolio_pbo,
        crossing_bps=crossing_bps_yr * p4_1x.avg_leverage,
        borrow_bps=p4_1x.borrow_drag_bps_yr, dd_brake_days=p4_1x.dd_brake_days,
    )
    p5_blk, p5_st = build_pf_block(
        "P5_INSAMPLE_ORACLE_CHERRY_PICK",
        "In-Sample Oracle Cherry-Pick (UPPER BOUND - NOT TRADEABLE)",
        "Hindsight best-K selection over the full evaluation window. Shown ONLY to measure OOS Retention Ratio and prevent overfitting self-deception.",
        p5_oos_1x, oos_dates, p5_oos_1x, p5_oos_2x,
        avg_lev=ONE, max_lev=ONE, tradeable_oos=False, pbo_val=portfolio_pbo,
        in_sample_tag="IN_SAMPLE_UPPER_BOUND_NOT_TRADEABLE",
    )
    p6_blk, p6_st = build_pf_block(
        "P6_BTC_BUY_AND_HOLD",
        "BTC Buy-and-Hold Benchmark",
        "Passive BTC daily close-to-close buy-and-hold over the exact same OOS date window (zero fees).",
        btc_full, master_dates, p6_oos, p6_oos,
        avg_lev=ONE, max_lev=ONE, tradeable_oos=True, pbo_val=None,
    )

    portfolios = {
        "P1_ALL_INDIVIDUALS_EQUAL_1X": p1_blk,
        "P2_OOS_CHERRY_PICKED_ALPHA_1X": p2_blk,
        "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL": p3_blk,
        "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION": p4_blk,
        "P5_INSAMPLE_ORACLE_CHERRY_PICK": p5_blk,
        "P6_BTC_BUY_AND_HOLD": p6_blk,
    }

    # 5. Transparent Collateral Stacking Overlay Comparison (SEPARATE from pure alpha!)
    cs_snap = build_collateral_stacking_snapshot()
    cs_node = cs_snap["collateral_stacking"]
    overlay_bps = _dec(cs_node.get("incremental_yield_boost_bps"), lo=ZERO, hi=D("5000"))
    overlay_delta = _dec(cs_node.get("directional_delta_added"))
    if overlay_bps is None or overlay_delta != ZERO or not cs_snap.get("drift_hard_blocked", False):
        raise AllocatorError("COLLATERAL_OVERLAY_INVALID", "Collateral overlay failed 0-delta / Drift-block invariant")
    daily_overlay = overlay_bps / TEN_THOUSAND / DAY_COUNT_365

    overlay_portfolios: Dict[str, Any] = {}
    for pid, base_ser, base_st in (
        ("P2_OOS_CHERRY_PICKED_ALPHA_1X", p2_oos_1x, p2_st),
        ("P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL", p3_1x.returns, p3_st),
        ("P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION", p4_1x.returns, p4_st),
    ):
        with_ov = {d: r + daily_overlay for d, r in base_ser.items()}
        ov_st = _compute_full_stats(oos_dates, with_ov, n_trials=effective_trials)
        cagr_boost = (
            ov_st["cagr_pct"] - base_st["cagr_pct"]
            if (ov_st["cagr_pct"] is not None and base_st["cagr_pct"] is not None)
            else None
        )
        sh_delta = (
            ov_st["sharpe"] - base_st["sharpe"]
            if (ov_st["sharpe"] is not None and base_st["sharpe"] is not None)
            else None
        )
        overlay_portfolios[pid] = {
            "pure_alpha": {
                "oos_sharpe": _s(base_st["sharpe"], Q4),
                "cagr_pct": _s(base_st["cagr_pct"], Q2),
                "total_return_pct": _s(base_st["total_return_pct"], Q2),
                "max_dd_pct": _s(base_st["max_dd_pct"], Q2),
                "end_nav": _s(base_st["end_nav"], Q2),
            },
            "with_collateral_overlay": {
                "oos_sharpe": _s(ov_st["sharpe"], Q4),
                "cagr_pct": _s(ov_st["cagr_pct"], Q2),
                "total_return_pct": _s(ov_st["total_return_pct"], Q2),
                "max_dd_pct": _s(ov_st["max_dd_pct"], Q2),
                "end_nav": _s(ov_st["end_nav"], Q2),
            },
            "cagr_boost_pct": _s(cagr_boost, Q2),
            "sharpe_delta": _s(sh_delta, Q4),
        }

    collateral_overlay_comparison = {
        "overlay_source": "apex.collateral_stacking_engine",
        "overlay_bps_per_year": _s(overlay_bps, Q2),
        "directional_delta_added": "0",
        "drift_hard_blocked": True,
        "is_offline_subsystem_estimate": True,
        "is_realized_pnl": False,
        "blended_into_alpha": False,
        "caveat": (
            f"Collateral stacking overlay (+{_s(overlay_bps, Q2)} bps/yr at 0.00 directional delta) is a "
            "structural estimate from an offline subsystem, NOT realized PnL and NEVER blended into pure alpha Sharpe."
        ),
        "portfolios": overlay_portfolios,
    }

    # 6. Individual Strategy Leaderboard (all evaluated strategies, ranked by oos_sharpe)
    n_folds = max(1, len(wf_1x.folds))
    latest_fold = wf_1x.folds[-1]
    latest_selected = set(latest_fold.selected_weights)

    indiv_rows: List[Dict[str, Any]] = []
    for s in strategies:
        sid = s.strategy_id
        st_full = _compute_full_stats(master_dates, s.returns_1x, n_trials=effective_trials)
        st_is = _compute_full_stats(is_dates, s.returns_1x, n_trials=effective_trials)
        st_oos = _compute_full_stats(oos_dates, s.returns_1x, n_trials=effective_trials)
        st_2x = _compute_full_stats(oos_dates, s.returns_2x, n_trials=effective_trials)
        pbo_s = _single_strategy_block_pbo(master_dates, s.returns_1x)

        common_btc = [d for d in master_dates if d in s.returns_1x and d in btc_full]
        corr_btc = _corr([s.returns_1x[d] for d in common_btc], [btc_full[d] for d in common_btc])

        sel_weights = [f.selected_weights[sid] for f in wf_1x.folds if sid in f.selected_weights]
        sel_rate = (D(len(sel_weights)) * HUNDRED) / D(n_folds)
        avg_w_sel = (_mean(sel_weights) * HUNDRED) if sel_weights else ZERO
        days_active = sum(1 for d in master_dates if d in s.returns_1x)

        indiv_rows.append({
            "strategy_id": sid,
            "name": s.name,
            "vertical": s.vertical,
            "data_source": s.data_source,
            "days_active": days_active,
            "full_sharpe": _s(st_full["sharpe"], Q4),
            "is_sharpe": _s(st_is["sharpe"], Q4),
            "oos_sharpe": _s(st_oos["sharpe"], Q4),
            "sortino": _s(st_oos["sortino"], Q4),
            "cagr_pct": _s(st_oos["cagr_pct"], Q2),
            "total_return_pct": _s(st_oos["total_return_pct"], Q2),
            "max_dd_pct": _s(st_oos["max_dd_pct"], Q2),
            "ann_vol_pct": _s(st_oos["ann_vol_pct"], Q2),
            "win_rate_pct": _s(st_oos["win_rate_pct"], Q2),
            "profit_factor": _s(st_oos["profit_factor"], Q4),
            "trade_count": s.trade_count,
            "corr_to_btc": _s(corr_btc, Q4),
            "cost_stress_2x_sharpe": _s(st_2x["sharpe"], Q4),
            "dsr": _s(st_full["dsr"], Q4),
            "pbo": _s(pbo_s, Q4),
            "folds_selected": len(sel_weights),
            "cherry_pick_selection_rate_pct": _s(sel_rate, Q2),
            "avg_weight_when_selected_pct": _s(avg_w_sel, Q2),
            "currently_selected_latest_fold": sid in latest_selected,
            "verdict": _strategy_verdict(
                oos_sharpe=st_oos["sharpe"],
                stress_2x=st_2x["sharpe"],
                dsr=st_full["dsr"],
                days_active=days_active,
            ),
            "_sort_oos": st_oos["sharpe"] if st_oos["sharpe"] is not None else D("-999"),
            "_sort_full": st_full["sharpe"] if st_full["sharpe"] is not None else D("-999"),
        })

    indiv_rows.sort(key=lambda r: (-r["_sort_oos"], -r["_sort_full"], r["strategy_id"]))
    indiv_by_id: Dict[str, Dict[str, Any]] = {}
    for rank_idx, r in enumerate(indiv_rows, start=1):
        r.pop("_sort_oos")
        r.pop("_sort_full")
        r["rank"] = rank_idx
        indiv_by_id[r["strategy_id"]] = r

    # 7. Current Cherry-Picked Basket (latest walk-forward fold exact holdings)
    invested_w = sum(latest_fold.selected_weights.values(), ZERO)
    cash_w = max(ZERO, ONE - invested_w)
    holdings: List[Dict[str, Any]] = []
    for sid, w in sorted(latest_fold.selected_weights.items(), key=lambda kv: (-kv[1], kv[0])):
        ts = latest_fold.train_stats.get(sid, {})
        meta_r = indiv_by_id[sid]
        holdings.append({
            "strategy_id": sid,
            "name": meta_r["name"],
            "vertical": meta_r["vertical"],
            "weight_pct": _s(w * HUNDRED, Q2),
            "train_sharpe": _s(ts.get("sharpe"), Q4),
            "train_pf": _s(ts.get("pf"), Q4),
            "train_ann_vol_pct": _s(ts["daily_vol"] * SQRT_365 * HUNDRED, Q2) if "daily_vol" in ts else None,
            "oos_sharpe": meta_r["oos_sharpe"],
        })
    current_cherry_picked_basket = {
        "fold_index": latest_fold.fold_index,
        "train_start": latest_fold.train_start,
        "train_end": latest_fold.train_end,
        "purge_start": latest_fold.purge_start,
        "purge_end": latest_fold.purge_end,
        "test_start": latest_fold.test_start,
        "test_end": latest_fold.test_end,
        "selected_count": len(holdings),
        "fallback_used": latest_fold.fallback_used,
        "invested_weight_pct": _s(invested_w * HUNDRED, Q2),
        "cash_weight_pct": _s(cash_w * HUNDRED, Q2),
        "holdings": holdings,
        "selection_rules": {
            "min_is_sharpe": _s(CHERRY_MIN_IS_SHARPE, Q2),
            "min_is_pf": _s(CHERRY_MIN_IS_PF, Q2),
            "max_abs_corr": _s(CHERRY_MAX_ABS_CORR, Q2),
            "max_sleeves": CHERRY_MAX_SLEEVES,
            "min_weight_pct": _s(CHERRY_MIN_WEIGHT * HUNDRED, Q2),
            "max_weight_pct": _s(CHERRY_MAX_WEIGHT * HUNDRED, Q2),
        },
    }

    # 8. Chart-Ready Equity & Drawdown Curve (~90 evenly spaced points + key extremes)
    nav_p1, _ = _nav_and_dd(oos_dates, p1_oos_1x)
    nav_p2, _ = _nav_and_dd(oos_dates, p2_oos_1x)
    nav_p3, dd_p3 = _nav_and_dd(oos_dates, p3_1x.returns)
    nav_p4, dd_p4 = _nav_and_dd(oos_dates, p4_1x.returns)
    nav_btc, dd_btc = _nav_and_dd(oos_dates, p6_oos)

    peak_dd_p3_i = max(range(len(oos_dates)), key=lambda idx: dd_p3[idx])
    peak_dd_p4_i = max(range(len(oos_dates)), key=lambda idx: dd_p4[idx])
    peak_dd_btc_i = max(range(len(oos_dates)), key=lambda idx: dd_btc[idx])
    sample_idxs = _sample_curve_indices(
        len(oos_dates), EQUITY_CURVE_TARGET_POINTS, (0, len(oos_dates) - 1, peak_dd_p3_i, peak_dd_p4_i, peak_dd_btc_i),
    )

    first_oos_pos = master_dates.index(oos_dates[0])
    base_curve_date = master_dates[first_oos_pos - 1] if first_oos_pos > 0 else oos_dates[0]
    equity_curve: List[Dict[str, Any]] = [{
        "date": base_curve_date,
        "all_equal_nav": "100.00",
        "oos_cherry_1x_nav": "100.00",
        "oos_cherry_vol15_nav": "100.00",
        "oos_cherry_vol25_nav": "100.00",
        "btc_nav": "100.00",
        "vol15_dd_pct": "0.00",
        "vol25_dd_pct": "0.00",
        "btc_dd_pct": "0.00",
    }]
    for idx in sample_idxs:
        equity_curve.append({
            "date": oos_dates[idx],
            "all_equal_nav": _s(nav_p1[idx], Q2),
            "oos_cherry_1x_nav": _s(nav_p2[idx], Q2),
            "oos_cherry_vol15_nav": _s(nav_p3[idx], Q2),
            "oos_cherry_vol25_nav": _s(nav_p4[idx], Q2),
            "btc_nav": _s(nav_btc[idx], Q2),
            "vol15_dd_pct": _s(dd_p3[idx], Q2),
            "vol25_dd_pct": _s(dd_p4[idx], Q2),
            "btc_dd_pct": _s(dd_btc[idx], Q2),
        })

    # 9. Vertical Attribution across all 7 verticals
    p2_mean = _mean([p2_oos_1x[d] for d in oos_dates])
    p2_std = _std([p2_oos_1x[d] for d in oos_dates])
    p2_total_sum = sum(p2_oos_1x.values(), ZERO)
    vertical_attribution: Dict[str, Any] = {}
    for vert in VERTICALS:
        v_strats = [s for s in strategies if s.vertical == vert]
        v_ids = [s.strategy_id for s in v_strats]
        v_daily_contrib = [
            sum((wf_1x.sleeve_contrib[sid].get(d, ZERO) for sid in v_ids), ZERO)
            for d in oos_dates
        ]
        v_pnl_sum = sum(v_daily_contrib, ZERO)
        v_avg_w = (
            sum((sum((wf_1x.daily_weights[d].get(sid, ZERO) for sid in v_ids), ZERO) for d in oos_dates), ZERO)
            / n_oos_dec
        )
        # Exact additive Sharpe contribution = (mean_contrib / p2_std) * sqrt(365)
        v_sharpe_contrib = ((_mean(v_daily_contrib) / p2_std) * SQRT_365) if p2_std > ZERO else ZERO
        v_eq = _equal_weight(oos_dates, {sid: series_1x[sid] for sid in v_ids}) if v_ids else {}
        v_eq_st = _compute_full_stats(oos_dates, v_eq, n_trials=effective_trials)
        best_r = next((r for r in indiv_rows if r["vertical"] == vert), None)
        vertical_attribution[vert] = {
            "strategy_count": len(v_strats),
            "selected_strategy_count_latest": sum(1 for sid in v_ids if sid in latest_selected),
            "avg_allocation_weight_pct": _s(v_avg_w * HUNDRED, Q2),
            "pnl_contribution_pct": _s(v_pnl_sum * HUNDRED, Q2),
            "share_of_p2_pnl_pct": _s((v_pnl_sum * HUNDRED) / p2_total_sum, Q2) if p2_total_sum != ZERO else None,
            "sharpe_contribution": _s(v_sharpe_contrib, Q4),
            "vertical_equal_oos_sharpe": _s(v_eq_st["sharpe"], Q4),
            "best_strategy_id": best_r["strategy_id"] if best_r else None,
            "best_strategy_oos_sharpe": best_r["oos_sharpe"] if best_r else None,
        }

    # 10. Compact Pairwise Correlation Matrix across top selected strategies
    top_corr_ids: List[str] = []
    # Prioritize currently selected basket, then highest selection-rate strategies (up to 10 total)
    for h in holdings:
        if h["strategy_id"] not in top_corr_ids:
            top_corr_ids.append(h["strategy_id"])
    by_sel = sorted(
        indiv_rows,
        key=lambda r: (-r["folds_selected"], -(D(r["oos_sharpe"]) if r["oos_sharpe"] else D("-999")), r["strategy_id"]),
    )
    for r in by_sel:
        if len(top_corr_ids) >= 10:
            break
        if r["strategy_id"] not in top_corr_ids:
            top_corr_ids.append(r["strategy_id"])

    corr_mat: Dict[str, Dict[str, Optional[str]]] = {}
    off_diag_abs: List[Decimal] = []
    for a in top_corr_ids:
        corr_mat[a] = {}
        for b in top_corr_ids:
            if a == b:
                corr_mat[a][b] = "1.0000"
            else:
                ma, mb = series_1x[a], series_1x[b]
                xs = [ma[d] for d in oos_dates if d in ma and d in mb]
                ys = [mb[d] for d in oos_dates if d in ma and d in mb]
                cv = _corr(xs, ys, min_obs=MIN_OVERLAP_CORR_DAYS)
                corr_mat[a][b] = _s(cv, Q4) if cv is not None else None
                if cv is not None and a < b:
                    off_diag_abs.append(abs(cv))

    correlation_matrix = {
        "strategy_ids": top_corr_ids,
        "matrix": corr_mat,
        "avg_off_diagonal_abs_corr": _s(_mean(off_diag_abs), Q4) if off_diag_abs else None,
        "max_off_diagonal_abs_corr": _s(max(off_diag_abs), Q4) if off_diag_abs else None,
    }

    # 11. Overfit Audit & Honest Promotion Verdict
    p2_sh = p2_st["sharpe"] or ZERO
    p5_sh = p5_st["sharpe"] or ZERO
    p1_sh = p1_st["sharpe"] or ZERO
    oos_retention = (p2_sh / p5_sh) if p5_sh > ZERO else ZERO
    p2_2x_sh = D(p2_blk["cost_stress_2x_sharpe"]) if p2_blk["cost_stress_2x_sharpe"] is not None else ZERO
    p3_2x_sh = D(p3_blk["cost_stress_2x_sharpe"]) if p3_blk["cost_stress_2x_sharpe"] is not None else ZERO
    cost_stress_survives = p2_2x_sh > ZERO and p3_2x_sh > ZERO
    cherry_beats_eq = p2_sh > p1_sh

    p2_verdict = p2_blk["verdict"]
    plain_summary = (
        f"Evaluated {n_candidates} individual strategies across 7 verticals over {len(oos_dates)} strictly OOS days "
        f"({len(wf_1x.folds)} purged walk-forward folds, 5d embargo). "
        f"Unfiltered equal-weight P1 delivered OOS Sharpe {p1_blk['oos_sharpe']} ({p1_blk['cagr_pct']}% CAGR); "
        f"causal OOS cherry-picked P2 delivered OOS Sharpe {p2_blk['oos_sharpe']} ({p2_blk['cagr_pct']}% CAGR, "
        f"Max DD {p2_blk['max_dd_pct']}%, 2x cost Sharpe {p2_blk['cost_stress_2x_sharpe']}); "
        f"Vol-15% P3 delivered {p3_blk['cagr_pct']}% CAGR (Sharpe {p3_blk['oos_sharpe']}, Max DD {p3_blk['max_dd_pct']}%); "
        f"Vol-25% P4 delivered {p4_blk['cagr_pct']}% CAGR (Sharpe {p4_blk['oos_sharpe']}, Max DD {p4_blk['max_dd_pct']}%). "
        f"OOS Retention vs In-Sample Oracle P5 ({p5_blk['oos_sharpe']}) is {_s(oos_retention, Q4)}; "
        f"firm-trial DSR ({effective_trials} trials) is {p2_blk['dsr']} and CSCV PBO is {p2_blk['pbo']}. "
        f"Honest verdict: {p2_verdict}."
    )
    overfit_audit = {
        "oos_retention_ratio": _s(oos_retention, Q4),
        "cscv_pbo": _s(portfolio_pbo, Q4),
        "cscv_n_configs": cscv_res["n_configs"],
        "cscv_n_splits": cscv_res["n_splits"],
        "firm_trial_dsr": p2_blk["dsr"],
        "registry_trials_base": int(REGISTRY_TRIALS),
        "candidate_strategies_evaluated": n_candidates,
        "effective_trials_total": effective_trials,
        "cost_stress_2x_survives": cost_stress_survives,
        "cherry_pick_beats_equal_weight_oos": cherry_beats_eq,
        "honest_promotion_verdict": p2_verdict,
        "plain_english_summary": plain_summary,
    }

    # 12. Full Causality Proof (Signal + Cherry-Pick Allocator + Negative Controls)
    if include_causality_proof:
        causality_proof = _prove_full_causality(bundle, feat, strategies, wf_1x, p3_1x, p4_1x)
    else:
        causality_proof = {
            "method": "skipped_by_caller_flag",
            "cut_date": None,
            "prefix_sha256": None,
            "checks": [],
            "check_count": 0,
            "negative_controls": [],
            "negative_control_detects_lookahead": False,
            "causal_invariant_holds": False,
        }

    # 13. Assemble, audit viewer safety, and seal with canonical snapshot_sha256
    snapshot: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
        "data_origin": bundle.data_origin,
        "data_origin_notes": list(bundle.notes),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "as_of_ms": as_of_ms,
        "window": {
            "start_utc": f"{master_dates[0]}T00:00:00Z",
            "end_utc": _iso_close_ts(master_dates[-1]),
            "days": len(master_dates),
            "oos_start_utc": f"{oos_dates[0]}T00:00:00Z",
            "oos_end_utc": _iso_close_ts(oos_dates[-1]),
            "oos_days": len(oos_dates),
            "warmup_days": WARMUP_DAYS,
            "rebalance_step_days": REBALANCE_STEP_DAYS,
            "purge_days": PURGE_DAYS,
            "fold_count": len(wf_1x.folds),
        },
        "portfolios": portfolios,
        "collateral_overlay_comparison": collateral_overlay_comparison,
        "individual_strategies": indiv_rows,
        "current_cherry_picked_basket": current_cherry_picked_basket,
        "walk_forward_folds": wf_1x.fold_oos_metrics,
        "equity_curve": equity_curve,
        "vertical_attribution": vertical_attribution,
        "correlation_matrix": correlation_matrix,
        "overfit_audit": overfit_audit,
        "causality_proof": causality_proof,
        "ingested_external_streams": ext_audit,
    }

    violations = find_viewer_safety_violations(snapshot)
    if violations:
        raise AllocatorError("VIEWER_SAFETY_VIOLATION", "; ".join(violations[:10]))

    snapshot["snapshot_sha256"] = compute_snapshot_sha256(snapshot)
    return snapshot


# ---------------------------------------------------------------------------
# CLI entrypoint (read-only stdout only)
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Wave 35-C Strictly Causal OOS Cherry-Picked Max-Profit Meta-Portfolio Allocator")
    ap.add_argument("--data-dir", default=None, help="Path to local data/ directory (omitted/absent uses CI fixture)")
    ap.add_argument("--state-dir", default=None, help="Path to local state/ directory for optional persisted streams")
    ap.add_argument("--now-ms", type=int, default=None, help="Optional explicit UTC epoch ms timestamp")
    ap.add_argument("--json", action="store_true", help="Print full canonical JSON snapshot")
    args = ap.parse_args(argv)

    snap = build_max_profit_cherry_pick_snapshot(
        data_dir=args.data_dir,
        state_dir=args.state_dir,
        now_ms=args.now_ms,
    )
    if args.json:
        print(json.dumps(snap, indent=2, sort_keys=True))
    else:
        print(f"Schema: {snap['schema']} | Origin: {snap['data_origin']} | OOS Days: {snap['window']['oos_days']}")
        print("-" * 100)
        for pid, pf in snap["portfolios"].items():
            print(
                f"{pid:<42} OOS_SR={str(pf['oos_sharpe']):>7}  CAGR={str(pf['cagr_pct']):>7}%  "
                f"MaxDD={str(pf['max_dd_pct']):>6}%  2xSR={str(pf['cost_stress_2x_sharpe']):>7}  "
                f"Lev={str(pf['avg_leverage']):>4}x  EndNAV={str(pf['end_nav']):>7}"
            )
        print("-" * 100)
        print("Overfit Audit:", snap["overfit_audit"]["plain_english_summary"])
        print("Causality Proof Holds:", snap["causality_proof"]["causal_invariant_holds"])
        print("Snapshot SHA-256:", snap["snapshot_sha256"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
