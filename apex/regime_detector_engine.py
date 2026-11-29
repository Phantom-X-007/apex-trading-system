"""Paper-only causal systemic regime detector: absorption ratio, turbulence & sleeve tilts.

Pure, deterministic, strictly causal, exact-`Decimal` research engine (schema
`apex.regime_detector.v1`). Zero network I/O, zero wall-clock reads, zero
private keys, zero live orders, and zero `apex.live.*` imports. Every
evaluation function takes an explicit UTC epoch-millisecond clock `now_ms`.
Output is ADVISORY ONLY (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`): it
never sizes, sends or cancels an order, and a lower gross cap never blocks a
risk reduction (HALT / FLATTEN are always allowed).

Why: multi-strategy desks move capital between market making, carry/arb,
directional trend and OEV/MEV sleeves when the market's structure changes. The
two failure modes that hurt most are a volatility regime switch and a sudden
loss of diversification (assets start moving as one during a crash). This
engine measures both from closed-bar returns only and maps them to an
advisory sleeve tilt and a gross-exposure cap.

Math spec (units, sign conventions, time labels)
------------------------------------------------
Inputs. `R` is a `T x N` matrix of simple per-bar returns (dimensionless, e.g.
`0.01` = +1 %), oldest row first, one column per asset (columns ordered by
sorted asset name). Every row is a CLOSED bar. GROUND_TRUTH section 2: APEX
loaders label bars by their OPEN time; a bar is usable only once
`open + bar_interval <= now`. Snapshot frames therefore carry either
`close_ts_ms` (availability time) or `open_ts_ms` (then
`close = open + bar_interval_ms`), and a frame is used only if
`close_ts_ms <= now_ms`. Returns must satisfy `-1 < r <= max_abs_return`.

1. Kritzman absorption ratio (`compute_absorption_ratio`).
   Sample covariance (ddof = 1) over the last `F = fast_window` rows:
       mu_j = (1/F) sum_t r_tj ;  S_jk = (1/(F-1)) sum_t (r_tj - mu_j)(r_tk - mu_k)
   Eigenvalues `l_1 >= ... >= l_N >= 0` by deterministic cyclic Jacobi
   rotations (only +, -, *, /, sqrt in a 50-digit `Decimal` context; tiny
   negative round-off is clamped to 0). With `k = top_k` or
   `k = max(1, ceil(top_k_fraction * N))` (default 20 %, `k < N` required):
       AR = (l_1 + ... + l_k) / (l_1 + ... + l_N)          in [k/N, 1]
   AR -> 1 when one factor explains everything (lockstep), AR = k/N when the
   assets are independent with equal volatility.
   Absorption-ratio shift: with `S = slow_window`, the reference set is the AR
   of every F-row window inside the last S rows that ENDS BEFORE the current
   bar (`S - F` windows). `ar_shift_z = (AR - mean_ref) / max(sd_ref,
   ar_std_floor)` (sample sd). It flags a sudden jump in coupling.

2. Financial turbulence (`compute_turbulence_index`, Kritzman-Li / Chow).
   `mu_{t-1}` and `S_{t-1}` come ONLY from the last S history rows before
   bar t (the current row is never inside its own moments). Ridge:
   `S_reg = S_{t-1} + delta I` with `delta = ridge * trace(S_{t-1}) / N`.
   With `d = r_t - mu_{t-1}` solved by Cholesky (`S_reg x = d`):
       turbulence_t = (1/N) d' S_reg^{-1} d          (about 1 on a normal bar)
       magnitude_surprise = (1/N) sum_j d_j^2 / S_reg_jj   (correlations ignored)
       correlation_surprise = turbulence / magnitude_surprise   (Kinlaw-Turkington)
   `turbulence_spike` when turbulence >= `turbulence_threshold` (default 3).
   A spike with `correlation_surprise >= correlation_surprise_threshold` is a
   CORRELATION_INVERSION shock (normally co-moving assets diverge); otherwise
   it is a MAGNITUDE shock.

3. Volatility clustering, trend persistence & classification.
   Per asset, zero-mean EWMA variance (RiskMetrics) over the last S rows,
   seeded with the mean square of the window's oldest `min_window` rows
   (warm-up), then `v <- lam v + (1 - lam) r^2` bar by bar through bar t.
   `vol_ratio = mean_j sqrt(v_fast_j) / mean_j sqrt(v_slow_j)`.
   `trend_strength` = cross-sectional mean Kaufman efficiency ratio over the
   last F rows, `|sum r| / sum |r|` in [0, 1] (1 = straight-line trend,
   ~1/sqrt(F) for noise). Diagnostic `variance_ratio` = cross-sectional mean
   Lo-MacKinlay VR(q) over the last S rows (>1 persistent, <1 mean reverting).
   Regime precedence (first gate that fires wins):
     1. LIQUIDITY_CRUNCH: AR >= ar_high AND (spread_mult >= spread_crunch_mult
        OR funding_dispersion_bp >= funding_crunch_bp OR turbulence >=
        turbulence_extreme)
     2. CORRELATION_BREAKDOWN_CRISIS: turbulence spike OR AR >= ar_critical OR
        (ar_shift_z >= ar_shift_z_spike AND AR >= ar_high)
     3. VOL_EXPANSION: vol_ratio >= vol_expansion_ratio
     4. TRENDING_CALM: trend_strength >= trend_threshold
     5. MEAN_REVERTING_RANGE: otherwise (prime house-MM & carry environment)
   Every leaf has a margin strength `min(1, |x - th| / (th * confidence_band))`
   (above the threshold the scale is capped at `1 - th` for AR and trend, which
   are bounded by 1);
   OR/AND gates combine leaves with fuzzy max/min. Decision strength `s` is the
   min over the winning gate and every earlier gate that did not fire,
   `confidence_pct = 50 + 50 s`. Advisory sleeve weights blend the strategic
   baseline toward the regime tilt, `w = base + s (tilt - base)`, rounded to
   0.01 with largest-remainder repair so they sum to exactly `1.00`; weights
   are therefore continuous across a regime boundary. The gross-cap
   multiplier is a step function of the regime (1.00 calm -> 0.25 crunch),
   capped at 0.50 when spread/funding stress fires outside a crunch.

4. Snapshot, causality proof & CLI.
   `build_regime_snapshot` uses the newest `S + 1` accepted closed bars. It
   FAILS CLOSED (regime `UNDETERMINED`, gross cap `0.00`, defensive tilt) on
   insufficient history, a stale latest bar (`now - close > max_bar_age_ms`),
   a gap in the window (dropped NaN / Inf / bool / malformed bars create one),
   an asset-set mismatch, a conflicting duplicate bar, invalid optional stress
   inputs, or a numerical failure. Bars stamped after `now_ms` are rejected as
   `future_bar`. Out-of-order bars are dropped. Canonical JSON is stamped with
   `snapshot_sha256` (`verify_regime_snapshot`, constant-time compare).
   `regime_digest_series` is compatible with
   `apex.replay_harness.prove_causality`. CLI:
   `python -m apex.regime_detector_engine --offline-sample --out <path>` writes
   an atomic (temp + fsync + os.replace) viewer-safe synthetic sample.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import random
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.regime_detector.v1"

MAX_NOW_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_CALC_CONTEXT = Context(prec=50)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_TWO = Decimal(2)
_HALF = Decimal("0.5")
_FIFTY = Decimal(50)
_HUNDRED = Decimal(100)
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q8 = Decimal("0.00000001")
_Q10 = Decimal("0.0000000001")
_METRIC_CLAMP = Decimal("1e12")  # reporting bound: keeps quantize inside the 50-digit context
_JACOBI_MAX_SWEEPS = 64
_JACOBI_REL_TOL2 = Decimal("1e-48")  # off-diagonal Frobenius^2 <= 1e-48 * total (off-norm <= 1e-24 relative)
_SYMMETRY_REL_TOL = Decimal("1e-30")
_MAX_EXPONENT = 100
_MAX_STR_LEN = 64

REGIME_LIQUIDITY_CRUNCH = "LIQUIDITY_CRUNCH"
REGIME_CORRELATION_CRISIS = "CORRELATION_BREAKDOWN_CRISIS"
REGIME_VOL_EXPANSION = "VOL_EXPANSION"
REGIME_TRENDING_CALM = "TRENDING_CALM"
REGIME_MEAN_REVERTING = "MEAN_REVERTING_RANGE"
REGIME_UNDETERMINED = "UNDETERMINED"
REGIMES: tuple[str, ...] = (
    REGIME_LIQUIDITY_CRUNCH,
    REGIME_CORRELATION_CRISIS,
    REGIME_VOL_EXPANSION,
    REGIME_TRENDING_CALM,
    REGIME_MEAN_REVERTING,
)

SHOCK_NONE = "NONE"
SHOCK_MAGNITUDE = "MAGNITUDE"
SHOCK_CORRELATION = "CORRELATION_INVERSION"

SLEEVES: tuple[str, ...] = ("prop_mm", "cross_venue_arb", "hip3_arb", "hedge_fund_core", "mev_evm")


def _weights(*values: str) -> dict[str, Decimal]:
    return {sleeve: Decimal(v) for sleeve, v in zip(SLEEVES, values, strict=True)}


STRATEGIC_BASELINE_WEIGHTS: dict[str, Decimal] = _weights("0.25", "0.25", "0.15", "0.20", "0.15")
REGIME_SLEEVE_TILTS: dict[str, dict[str, Decimal]] = {
    # Range-bound, calm, uncoupled: prime house market-making & carry.
    REGIME_MEAN_REVERTING: _weights("0.35", "0.25", "0.15", "0.15", "0.10"),
    # Calm with persistent direction: lean into the directional core book.
    REGIME_TRENDING_CALM: _weights("0.20", "0.20", "0.10", "0.40", "0.10"),
    # Vol up without systemic stress: dislocations widen, MM inventory risk rises.
    REGIME_VOL_EXPANSION: _weights("0.15", "0.30", "0.15", "0.20", "0.20"),
    # Diversification failing: market-neutral arb & liquidation-driven MEV/OEV.
    REGIME_CORRELATION_CRISIS: _weights("0.10", "0.35", "0.15", "0.10", "0.30"),
    # Spreads / funding blown out while everything is coupled: minimal inventory.
    REGIME_LIQUIDITY_CRUNCH: _weights("0.05", "0.35", "0.10", "0.10", "0.40"),
}
FAIL_CLOSED_SLEEVE_WEIGHTS: dict[str, Decimal] = dict(REGIME_SLEEVE_TILTS[REGIME_LIQUIDITY_CRUNCH])
REGIME_GROSS_CAP: dict[str, Decimal] = {
    REGIME_MEAN_REVERTING: Decimal("1.00"),
    REGIME_TRENDING_CALM: Decimal("1.00"),
    REGIME_VOL_EXPANSION: Decimal("0.75"),
    REGIME_CORRELATION_CRISIS: Decimal("0.50"),
    REGIME_LIQUIDITY_CRUNCH: Decimal("0.25"),
}
STRESS_OVERLAY_GROSS_CAP = Decimal("0.50")
FAIL_CLOSED_GROSS_CAP = Decimal("0.00")

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_HASH64_RE = re.compile(r"^[0-9a-f]{64}$")
_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])")
_LONG_HEX_RE = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_FORBIDDEN_KEY_PARTS = (
    "private", "privkey", "secret", "mnemonic", "seed", "api_key", "apikey",
    "password", "passphrase", "credential", "authorization", "bearer", "token",
    "signature", "customer", "client_order", "cloid", "email", "phone", "kyc",
    "ssn", "passport", "wallet_key", "mainnet_armed",
)


def _check_tables() -> None:
    for name, table in (("baseline", STRATEGIC_BASELINE_WEIGHTS), *REGIME_SLEEVE_TILTS.items()):
        if tuple(table) != SLEEVES or sum(table.values(), _ZERO) != _ONE or min(table.values()) < _ZERO:
            raise RuntimeError(f"sleeve table {name} must be a nonnegative simplex over SLEEVES")


_check_tables()


class RegimeInputError(ValueError):
    """Fail-closed validation or numerical rejection with a stable machine-readable reason."""

    def __init__(self, reason: str, field: str | None = None, detail: str | None = None):
        super().__init__(reason if field is None else f"{field}: {reason}")
        self.reason = reason
        self.field = field
        self.detail = detail


# --------------------------------------------------------------------------- parsing helpers


def _parse_decimal(value: object, field: str, *, positive: bool = False, nonnegative: bool = False) -> Decimal:
    if isinstance(value, bool):
        raise RegimeInputError("invalid_number", field)
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise RegimeInputError("non_finite_number", field)
        num = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > _MAX_STR_LEN:
            raise RegimeInputError("invalid_number", field)
        try:
            num = Decimal(stripped)
        except (InvalidOperation, ValueError) as exc:
            raise RegimeInputError("invalid_number", field) from exc
    else:
        raise RegimeInputError("invalid_number", field)
    if not num.is_finite():
        raise RegimeInputError("non_finite_number", field)
    if num and abs(num.adjusted()) > _MAX_EXPONENT:
        raise RegimeInputError("implausible_magnitude", field)
    if positive and num <= _ZERO:
        raise RegimeInputError("non_positive_value", field)
    if nonnegative and num < _ZERO:
        raise RegimeInputError("negative_value", field)
    return _ZERO if num == _ZERO else num


def _config_decimal(value: object, field: str, *, positive: bool = False) -> Decimal:
    try:
        return _parse_decimal(value, field, positive=positive, nonnegative=not positive)
    except RegimeInputError as exc:
        raise ValueError(f"{field}: {exc.reason}") from None


def _config_int(value: object, field: str, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _check_now_ms(now_ms: object) -> int:
    if type(now_ms) is not int or not 0 <= now_ms <= MAX_NOW_MS:
        raise ValueError("now_ms must be an integer epoch millisecond in [0, MAX_NOW_MS]")
    return now_ms


def _parse_clock(value: object, field: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_NOW_MS:
        raise RegimeInputError("invalid_timestamp", field)
    return value


def _is_forbidden_key(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9_]", "", key.casefold())
    compact = norm.replace("_", "")
    return any(part in norm or part.replace("_", "") in compact for part in _FORBIDDEN_KEY_PARTS)


def _has_forbidden_keys(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str) and _is_forbidden_key(key):
                return True
            if _has_forbidden_keys(value):
                return True
    elif isinstance(obj, (list, tuple)):
        return any(_has_forbidden_keys(item) for item in obj)
    return False


def _mask_address(text: str) -> str:
    return _ADDRESS_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)


def _validate_ident(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise RegimeInputError("invalid_identifier", field)
    cleaned = value.strip()
    if not cleaned or _LONG_HEX_RE.search(cleaned):
        raise RegimeInputError("invalid_identifier", field)
    cleaned = _mask_address(cleaned)
    if not _IDENT_RE.fullmatch(cleaned):
        raise RegimeInputError("invalid_identifier", field)
    return cleaned


def _q(value: Decimal, quantum: Decimal) -> Decimal:
    if value > _METRIC_CLAMP:
        value = _METRIC_CLAMP
    elif value < -_METRIC_CLAMP:
        value = -_METRIC_CLAMP
    out = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return _ZERO.quantize(quantum) if out == _ZERO else out


def _fmt(value: Decimal | None, quantum: Decimal) -> str | None:
    if value is None:
        return None
    with localcontext(_CALC_CONTEXT):
        return format(_q(value, quantum), "f")


def _plain_decimal(value: Decimal) -> str:
    if value == _ZERO:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- configuration


@dataclass(frozen=True)
class RegimeDetectorConfig:
    fast_window: int = 60
    slow_window: int = 180
    min_window: int = 30
    bar_interval_ms: int = 3_600_000
    max_bar_age_ms: int = 3_600_000
    top_k_fraction: Decimal = Decimal("0.20")
    top_k: int | None = None
    ridge: Decimal = Decimal("0.0001")
    ewma_fast_lambda: Decimal = Decimal("0.90")
    ewma_slow_lambda: Decimal = Decimal("0.99")
    variance_ratio_q: int = 2
    turbulence_threshold: Decimal = Decimal("3.0")
    turbulence_extreme: Decimal = Decimal("12.0")
    correlation_surprise_threshold: Decimal = Decimal("1.5")
    ar_high: Decimal = Decimal("0.75")
    ar_critical: Decimal = Decimal("0.90")
    ar_shift_z_spike: Decimal = Decimal("2.0")
    ar_std_floor: Decimal = Decimal("0.01")
    vol_expansion_ratio: Decimal = Decimal("1.50")
    trend_threshold: Decimal = Decimal("0.40")
    spread_crunch_mult: Decimal = Decimal("3.0")
    funding_crunch_bp: Decimal = Decimal("100")
    confidence_band: Decimal = Decimal("0.50")
    max_assets: int = 64
    max_abs_return: Decimal = Decimal("10")

    def __post_init__(self) -> None:
        positive = (
            "top_k_fraction", "ridge", "ewma_fast_lambda", "ewma_slow_lambda", "turbulence_threshold",
            "turbulence_extreme", "correlation_surprise_threshold", "ar_high", "ar_critical", "ar_shift_z_spike",
            "ar_std_floor", "vol_expansion_ratio", "trend_threshold", "spread_crunch_mult", "funding_crunch_bp",
            "confidence_band", "max_abs_return",
        )
        for name in positive:
            object.__setattr__(self, name, _config_decimal(getattr(self, name), name, positive=True))
        _config_int(self.min_window, "min_window", 4)
        _config_int(self.fast_window, "fast_window", self.min_window)
        _config_int(self.slow_window, "slow_window", self.fast_window + 2)
        _config_int(self.bar_interval_ms, "bar_interval_ms", 1)
        _config_int(self.max_bar_age_ms, "max_bar_age_ms", 0)
        _config_int(self.max_assets, "max_assets", 3)
        _config_int(self.variance_ratio_q, "variance_ratio_q", 2)
        if self.variance_ratio_q + 2 > self.min_window:
            raise ValueError("variance_ratio_q + 2 must be <= min_window")
        if self.top_k is not None:
            _config_int(self.top_k, "top_k", 1)
        if self.top_k_fraction > _ONE:
            raise ValueError("top_k_fraction must be in (0, 1]")
        if not self.ewma_fast_lambda < self.ewma_slow_lambda < _ONE:
            raise ValueError("require 0 < ewma_fast_lambda < ewma_slow_lambda < 1")
        if not self.ar_high <= self.ar_critical <= _ONE:
            raise ValueError("require 0 < ar_high <= ar_critical <= 1")
        if self.trend_threshold > _ONE:
            raise ValueError("trend_threshold must be in (0, 1]")
        if self.turbulence_extreme < self.turbulence_threshold:
            raise ValueError("turbulence_extreme must be >= turbulence_threshold")
        if self.vol_expansion_ratio <= _ONE:
            raise ValueError("vol_expansion_ratio must be > 1")

    def to_json(self) -> dict:
        return {
            key: _plain_decimal(value) if isinstance(value, Decimal) else value
            for key, value in asdict(self).items()
        }


def _resolve_config(cfg: RegimeDetectorConfig | Mapping | None) -> RegimeDetectorConfig:
    if cfg is None:
        return RegimeDetectorConfig()
    if isinstance(cfg, RegimeDetectorConfig):
        return cfg
    if isinstance(cfg, Mapping):
        if _has_forbidden_keys(cfg):
            raise ValueError("forbidden key in config")
        try:
            return RegimeDetectorConfig(**cfg)
        except TypeError as exc:
            raise ValueError("invalid config") from exc
    raise ValueError("invalid config")


# --------------------------------------------------------------------------- exact linear algebra


def _parse_return(value: object, field: str, cfg: RegimeDetectorConfig) -> Decimal:
    number = _parse_decimal(value, field)
    if number <= -_ONE or number > cfg.max_abs_return:
        raise RegimeInputError("implausible_return", field)
    return number


def _parse_matrix(rows: object, field: str, cfg: RegimeDetectorConfig, *, min_rows: int) -> list[list[Decimal]]:
    if not isinstance(rows, (list, tuple)):
        raise RegimeInputError("invalid_matrix", field)
    parsed: list[list[Decimal]] = []
    width: int | None = None
    for t, row in enumerate(rows):
        if not isinstance(row, (list, tuple)):
            raise RegimeInputError("invalid_matrix", f"{field}[{t}]")
        if width is None:
            width = len(row)
        elif len(row) != width:
            raise RegimeInputError("ragged_matrix", f"{field}[{t}]")
        parsed.append([_parse_return(value, f"{field}[{t}][{j}]", cfg) for j, value in enumerate(row)])
    if len(parsed) < min_rows:
        raise RegimeInputError("insufficient_history", field, f"have={len(parsed)} need={min_rows}")
    _check_asset_count(width or 0, cfg, field)
    return parsed


def _check_asset_count(n: int, cfg: RegimeDetectorConfig, field: str) -> None:
    if n < 3:
        raise RegimeInputError("insufficient_assets", field, f"have={n} need=3")
    if n > cfg.max_assets:
        raise RegimeInputError("too_many_assets", field, f"have={n} max={cfg.max_assets}")


def _mean_cov(rows: Sequence[Sequence[Decimal]]) -> tuple[list[Decimal], list[list[Decimal]]]:
    t = len(rows)
    n = len(rows[0])
    count = Decimal(t)
    means = [sum((row[j] for row in rows), _ZERO) / count for j in range(n)]
    centered = [[row[j] - means[j] for j in range(n)] for row in rows]
    dof = Decimal(t - 1)
    cov = [[_ZERO] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            value = sum((c[i] * c[j] for c in centered), _ZERO) / dof
            cov[i][j] = cov[j][i] = value
    return means, cov


def _jacobi(matrix: list[list[Decimal]], with_vectors: bool) -> tuple[list[Decimal], list[list[Decimal]] | None]:
    """Cyclic Jacobi on a symmetric matrix; returns eigenvalues (unsorted) and vectors as columns."""
    n = len(matrix)
    a = [row[:] for row in matrix]
    v = [[_ONE if i == j else _ZERO for j in range(n)] for i in range(n)] if with_vectors else None
    frob2 = sum((x * x for row in a for x in row), _ZERO)
    if frob2 == _ZERO:
        return [_ZERO] * n, v
    tol2 = frob2 * _JACOBI_REL_TOL2
    skip2 = tol2 / Decimal(n * n)  # an element this small cannot keep the matrix above tol2
    for _ in range(_JACOBI_MAX_SWEEPS):
        off2 = sum((a[p][q] * a[p][q] for p in range(n) for q in range(p + 1, n)), _ZERO)
        if off2 <= tol2:
            return [a[i][i] for i in range(n)], v
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = a[p][q]
                if apq * apq <= skip2:
                    continue
                app, aqq = a[p][p], a[q][q]
                theta = (aqq - app) / (_TWO * apq)
                t = _ONE / (abs(theta) + (theta * theta + _ONE).sqrt())
                if theta < _ZERO:
                    t = -t
                c = _ONE / (t * t + _ONE).sqrt()
                s = t * c
                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = a[q][p] = _ZERO
                for r in range(n):
                    if r == p or r == q:
                        continue
                    arp, arq = a[r][p], a[r][q]
                    a[r][p] = a[p][r] = c * arp - s * arq
                    a[r][q] = a[q][r] = s * arp + c * arq
                if v is not None:
                    for r in range(n):
                        vrp, vrq = v[r][p], v[r][q]
                        v[r][p] = c * vrp - s * vrq
                        v[r][q] = s * vrp + c * vrq
    off2 = sum((a[p][q] * a[p][q] for p in range(n) for q in range(p + 1, n)), _ZERO)
    if off2 <= tol2:
        return [a[i][i] for i in range(n)], v
    raise RegimeInputError("jacobi_not_converged")


def _parse_square(matrix: object) -> list[list[Decimal]]:
    if not isinstance(matrix, (list, tuple)) or not matrix:
        raise RegimeInputError("invalid_matrix", "matrix")
    n = len(matrix)
    rows: list[list[Decimal]] = []
    for i, row in enumerate(matrix):
        if not isinstance(row, (list, tuple)) or len(row) != n:
            raise RegimeInputError("matrix_not_square", f"matrix[{i}]")
        rows.append([_parse_decimal(x, f"matrix[{i}][{j}]") for j, x in enumerate(row)])
    scale = max(abs(x) for row in rows for x in row)
    for i in range(n):
        for j in range(i + 1, n):
            if abs(rows[i][j] - rows[j][i]) > _SYMMETRY_REL_TOL * scale:
                raise RegimeInputError("matrix_not_symmetric", f"matrix[{i}][{j}]")
            rows[i][j] = rows[j][i] = (rows[i][j] + rows[j][i]) / _TWO
    return rows


def jacobi_eigen(
    matrix: Sequence[Sequence[object]],
    *,
    with_vectors: bool = True,
) -> tuple[list[Decimal], list[list[Decimal]] | None]:
    """Eigen-decompose a finite symmetric matrix with deterministic cyclic Jacobi rotations.

    Returns eigenvalues sorted descending (ties keep column order) and, when
    requested, the matching unit eigenvectors as `vectors[k]` (a list of N
    components) in the same order. Arithmetic runs in a 50-digit Decimal
    context independent of the caller's ambient context.
    """
    with localcontext(_CALC_CONTEXT):
        rows = _parse_square(matrix)
        values, columns = _jacobi(rows, with_vectors)
        order = sorted(range(len(values)), key=lambda i: (-values[i], i))
        sorted_values = [values[i] for i in order]
        if columns is None:
            return sorted_values, None
        vectors = [[columns[r][i] for r in range(len(values))] for i in order]
        return sorted_values, vectors


def _cholesky(a: list[list[Decimal]]) -> list[list[Decimal]]:
    n = len(a)
    lower = [[_ZERO] * n for _ in range(n)]
    for j in range(n):
        pivot = a[j][j] - sum((lower[j][k] * lower[j][k] for k in range(j)), _ZERO)
        if pivot <= _ZERO:
            raise RegimeInputError("covariance_not_positive_definite")
        lower[j][j] = pivot.sqrt()
        for i in range(j + 1, n):
            lower[i][j] = (a[i][j] - sum((lower[i][k] * lower[j][k] for k in range(j)), _ZERO)) / lower[j][j]
    return lower


def _cholesky_solve(lower: list[list[Decimal]], rhs: list[Decimal]) -> list[Decimal]:
    n = len(rhs)
    y = [_ZERO] * n
    for i in range(n):
        y[i] = (rhs[i] - sum((lower[i][k] * y[k] for k in range(i)), _ZERO)) / lower[i][i]
    x = [_ZERO] * n
    for i in range(n - 1, -1, -1):
        x[i] = (y[i] - sum((lower[k][i] * x[k] for k in range(i + 1, n)), _ZERO)) / lower[i][i]
    return x


def sample_mean_covariance(
    rows: Sequence[Sequence[object]],
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> tuple[list[Decimal], list[list[Decimal]]]:
    """Exact sample mean and ddof=1 covariance of a finite `T x N` return matrix (T >= 2, N >= 3)."""
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        parsed = _parse_matrix(rows, "rows", config, min_rows=2)
        return _mean_cov(parsed)


# --------------------------------------------------------------------------- component 1: absorption ratio


def _resolve_top_k(n: int, cfg: RegimeDetectorConfig, override: object = None) -> int:
    k = cfg.top_k if override is None else override
    if k is None:
        k = max(1, int((cfg.top_k_fraction * Decimal(n)).to_integral_value(rounding=ROUND_CEILING)))
    elif type(k) is not int or k < 1:
        raise RegimeInputError("invalid_top_k", "top_k")
    if k >= n:
        raise RegimeInputError("top_k_exceeds_assets", "top_k", f"top_k={k} n_assets={n}")
    return k


def _ar_from_rows(rows: Sequence[Sequence[Decimal]], k: int) -> tuple[Decimal, list[Decimal], Decimal]:
    _, cov = _mean_cov(rows)
    values, _ = _jacobi(cov, False)
    clamped = sorted((x if x > _ZERO else _ZERO for x in values), reverse=True)
    total = sum(clamped, _ZERO)
    if total <= _ZERO:
        raise RegimeInputError("degenerate_covariance")
    return sum(clamped[:k], _ZERO) / total, clamped, total


def _absorption_core(rows: list[list[Decimal]], cfg: RegimeDetectorConfig, k: int) -> dict:
    t = len(rows)
    f, s = cfg.fast_window, cfg.slow_window
    current = rows[-f:] if t >= f else rows
    ar, values, total = _ar_from_rows(current, k)
    shift = ref_mean = ref_std = None
    ref_count = 0
    if t >= s:
        reference = [_ar_from_rows(rows[end - f:end], k)[0] for end in range(t - (s - f), t)]
        ref_count = len(reference)
        count = Decimal(ref_count)
        ref_mean = sum(reference, _ZERO) / count
        ref_std = (sum(((x - ref_mean) ** 2 for x in reference), _ZERO) / (count - _ONE)).sqrt()
        shift = (ar - ref_mean) / max(ref_std, cfg.ar_std_floor)
    return {
        "absorption_ratio": ar,
        "eigenvalues": values,
        "eigenvalue_shares": [x / total for x in values],
        "total_variance": total,
        "window_bars": len(current),
        "ar_shift_z": shift,
        "ar_reference_mean": ref_mean,
        "ar_reference_std": ref_std,
        "ar_reference_count": ref_count,
    }


def compute_absorption_ratio(
    returns: Sequence[Sequence[object]],
    now_ms: int,
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
    top_k: int | None = None,
) -> dict:
    """Kritzman absorption ratio of a causal trailing `T x N` closed-bar return matrix.

    The current AR uses the last `fast_window` rows (all rows when fewer);
    `ar_shift_z` is available once `T >= slow_window`. Raises
    `RegimeInputError` (a `ValueError`) on non-finite / bool / ragged input,
    `T < min_window`, `N < 3`, `top_k >= N`, or a zero-variance window.
    """
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        rows = _parse_matrix(returns, "returns", config, min_rows=config.min_window)
        n = len(rows[0])
        k = _resolve_top_k(n, config, top_k)
        core = _absorption_core(rows, config, k)
        return {
            "now_ms": now_ms,
            "n_assets": n,
            "n_bars": len(rows),
            "top_k": k,
            "window_bars": core["window_bars"],
            "absorption_ratio": _q(core["absorption_ratio"], _Q6),
            "eigenvalues": [_sig(x) for x in core["eigenvalues"]],
            "eigenvalue_shares": [_q(x, _Q8) for x in core["eigenvalue_shares"]],
            "total_variance": _sig(core["total_variance"]),
            "ar_shift_z": None if core["ar_shift_z"] is None else _q(core["ar_shift_z"], _Q4),
            "ar_reference_mean": None if core["ar_reference_mean"] is None else _q(core["ar_reference_mean"], _Q6),
            "ar_reference_std": None if core["ar_reference_std"] is None else _q(core["ar_reference_std"], _Q6),
            "ar_reference_count": core["ar_reference_count"],
        }


def _sig(value: Decimal) -> Decimal:
    """Round to 20 significant digits (deterministic, context independent)."""
    return Context(prec=20).plus(value)


# --------------------------------------------------------------------------- component 2: turbulence


def _turbulence_core(
    current: list[Decimal], mean: list[Decimal], cov: list[list[Decimal]], cfg: RegimeDetectorConfig,
) -> dict:
    n = len(current)
    trace = sum((cov[i][i] for i in range(n)), _ZERO)
    if trace <= _ZERO:
        raise RegimeInputError("degenerate_covariance")
    delta = cfg.ridge * trace / Decimal(n)
    reg = [[cov[i][j] + (delta if i == j else _ZERO) for j in range(n)] for i in range(n)]
    d = [current[i] - mean[i] for i in range(n)]
    x = _cholesky_solve(_cholesky(reg), d)
    count = Decimal(n)
    turbulence = sum((d[i] * x[i] for i in range(n)), _ZERO) / count
    if turbulence < _ZERO:
        turbulence = _ZERO
    magnitude = sum((d[i] * d[i] / reg[i][i] for i in range(n)), _ZERO) / count
    corr_surprise = turbulence / magnitude if magnitude > _ZERO else _ONE
    return {
        "turbulence_index": turbulence,
        "magnitude_surprise": magnitude,
        "correlation_surprise": corr_surprise,
        "ridge_delta": delta,
    }


def _shock_type(turbulence: Decimal, corr_surprise: Decimal, cfg: RegimeDetectorConfig) -> tuple[bool, str]:
    spike = turbulence >= cfg.turbulence_threshold
    if not spike:
        return False, SHOCK_NONE
    return True, SHOCK_CORRELATION if corr_surprise >= cfg.correlation_surprise_threshold else SHOCK_MAGNITUDE


def mahalanobis_turbulence(
    current: Sequence[object],
    mean: Sequence[object],
    cov: Sequence[Sequence[object]],
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> Decimal:
    """`(1/N) (r - mu)' (cov + ridge I)^{-1} (r - mu)` for caller-supplied moments, quantized to 1e-6.

    The caller decides which bars the moments come from; `compute_turbulence_index`
    is the causal wrapper that never lets bar t into its own moments.
    """
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        if not isinstance(current, (list, tuple)) or not isinstance(mean, (list, tuple)):
            raise RegimeInputError("invalid_vector", "current")
        n = len(current)
        _check_asset_count(n, config, "current")
        if len(mean) != n:
            raise RegimeInputError("dimension_mismatch", "mean")
        cur = [_parse_decimal(x, f"current[{j}]") for j, x in enumerate(current)]
        mu = [_parse_decimal(x, f"mean[{j}]") for j, x in enumerate(mean)]
        sigma = _parse_square(cov)
        if len(sigma) != n:
            raise RegimeInputError("dimension_mismatch", "cov")
        return _q(_turbulence_core(cur, mu, sigma, config)["turbulence_index"], _Q6)


def compute_turbulence_index(
    history: Sequence[Sequence[object]],
    current: Sequence[object],
    now_ms: int,
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Causal Mahalanobis turbulence of bar t against moments of the bars BEFORE t only.

    `history` holds closed bars strictly before `current` (oldest first); the
    last `slow_window` of them (all when fewer, but at least `min_window`)
    estimate `mu_{t-1}` and the ridge-regularized `S_{t-1}`.
    """
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        rows = _parse_matrix(history, "history", config, min_rows=config.min_window)
        if not isinstance(current, (list, tuple)):
            raise RegimeInputError("invalid_vector", "current")
        cur = [_parse_return(x, f"current[{j}]", config) for j, x in enumerate(current)]
        if len(cur) != len(rows[0]):
            raise RegimeInputError("dimension_mismatch", "current")
        window = rows[-config.slow_window:]
        mean, cov = _mean_cov(window)
        core = _turbulence_core(cur, mean, cov, config)
        turbulence = _q(core["turbulence_index"], _Q6)
        corr = _q(core["correlation_surprise"], _Q6)
        spike, shock = _shock_type(turbulence, corr, config)
        return {
            "now_ms": now_ms,
            "n_assets": len(cur),
            "history_bars": len(window),
            "turbulence_index": turbulence,
            "turbulence_spike": spike,
            "shock_type": shock,
            "magnitude_surprise": _q(core["magnitude_surprise"], _Q6),
            "correlation_surprise": corr,
            "ridge_delta": _sig(core["ridge_delta"]),
        }


# --------------------------------------------------------------------------- component 3: vol, trend, classifier


def _vol_core(rows: list[list[Decimal]], cfg: RegimeDetectorConfig) -> dict:
    window = rows[-cfg.slow_window:]
    n = len(window[0])
    lam_f, lam_s = cfg.ewma_fast_lambda, cfg.ewma_slow_lambda
    sig_f = sig_s = _ZERO
    for j in range(n):
        squares = [row[j] * row[j] for row in window]
        warmup = squares[: cfg.min_window]
        seed = sum(warmup, _ZERO) / Decimal(len(warmup))
        var_f = var_s = seed
        for sq in squares:
            var_f = lam_f * var_f + (_ONE - lam_f) * sq
            var_s = lam_s * var_s + (_ONE - lam_s) * sq
        sig_f += var_f.sqrt()
        sig_s += var_s.sqrt()
    count = Decimal(n)
    sig_f, sig_s = sig_f / count, sig_s / count
    if sig_s <= _ZERO:
        raise RegimeInputError("degenerate_volatility")
    return {"vol_ratio": sig_f / sig_s, "sigma_fast": sig_f, "sigma_slow": sig_s, "window_bars": len(window)}


def _trend_core(rows: list[list[Decimal]], cfg: RegimeDetectorConfig) -> dict:
    n = len(rows[0])
    count = Decimal(n)
    er_rows = rows[-cfg.fast_window:]
    efficiency = _ZERO
    for j in range(n):
        path = sum((abs(row[j]) for row in er_rows), _ZERO)
        if path > _ZERO:
            efficiency += abs(sum((row[j] for row in er_rows), _ZERO)) / path
    vr_rows = rows[-cfg.slow_window:]
    q = cfg.variance_ratio_q
    t = len(vr_rows)
    vr_total = _ZERO
    for j in range(n):
        col = [row[j] for row in vr_rows]
        mu = sum(col, _ZERO) / Decimal(t)
        var1 = sum(((x - mu) ** 2 for x in col), _ZERO) / Decimal(t - 1)
        if var1 == _ZERO:
            vr_total += _ONE
            continue
        sums = [sum(col[i - q + 1:i + 1], _ZERO) for i in range(q - 1, t)]
        varq = sum(((x - q * mu) ** 2 for x in sums), _ZERO) / Decimal(t - q)
        vr_total += varq / (Decimal(q) * var1)
    return {
        "trend_strength": efficiency / count,
        "variance_ratio": vr_total / count,
        "trend_window_bars": len(er_rows),
        "variance_ratio_window_bars": t,
    }


def compute_vol_ratio(
    returns: Sequence[Sequence[object]],
    now_ms: int,
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Cross-sectional mean fast/slow EWMA volatility ratio over the last `slow_window` closed bars."""
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        rows = _parse_matrix(returns, "returns", config, min_rows=config.min_window)
        core = _vol_core(rows, config)
        return {
            "now_ms": now_ms,
            "vol_ratio": _q(core["vol_ratio"], _Q6),
            "sigma_fast": _q(core["sigma_fast"], _Q10),
            "sigma_slow": _q(core["sigma_slow"], _Q10),
            "window_bars": core["window_bars"],
        }


def compute_trend_strength(
    returns: Sequence[Sequence[object]],
    now_ms: int,
    *,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Cross-sectional mean efficiency ratio (trend persistence) and Lo-MacKinlay variance ratio."""
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        rows = _parse_matrix(returns, "returns", config, min_rows=config.min_window)
        core = _trend_core(rows, config)
        return {
            "now_ms": now_ms,
            "trend_strength": _q(core["trend_strength"], _Q6),
            "variance_ratio": _q(core["variance_ratio"], _Q6),
            "trend_window_bars": core["trend_window_bars"],
            "variance_ratio_window_bars": core["variance_ratio_window_bars"],
        }


@dataclass(frozen=True)
class _Gate:
    fired: bool
    strength: Decimal
    leaves: tuple[tuple[str, bool], ...]


def _leaf(name: str, value: Decimal, threshold: Decimal, band: Decimal, upper: Decimal | None = None) -> _Gate:
    """Fires when value >= threshold; strength = distance past (or short of) it over the band scale.

    For a metric bounded above by `upper` (absorption ratio, trend strength),
    the scale above the threshold never exceeds `upper - threshold`, so the
    bound itself is always a fully decisive reading.
    """
    fired = value >= threshold
    scale = threshold * band
    if fired and upper is not None and upper > threshold:
        scale = min(scale, upper - threshold)
    strength = min(_ONE, abs(value - threshold) / scale)
    return _Gate(fired, strength, ((name, fired),))


def _any(children: Sequence[_Gate]) -> _Gate:
    leaves = tuple(leaf for child in children for leaf in child.leaves)
    fired = [c.strength for c in children if c.fired]
    if fired:
        return _Gate(True, max(fired), leaves)
    return _Gate(False, min(c.strength for c in children), leaves)


def _all(children: Sequence[_Gate]) -> _Gate:
    leaves = tuple(leaf for child in children for leaf in child.leaves)
    failed = [c.strength for c in children if not c.fired]
    if failed:
        return _Gate(False, max(failed), leaves)
    return _Gate(True, min(c.strength for c in children), leaves)


def _blend_weights(regime: str, strength: Decimal) -> dict[str, Decimal]:
    tilt = REGIME_SLEEVE_TILTS[regime]
    raw = {s: STRATEGIC_BASELINE_WEIGHTS[s] + strength * (tilt[s] - STRATEGIC_BASELINE_WEIGHTS[s]) for s in SLEEVES}
    cents = {s: int((raw[s] * _HUNDRED).to_integral_value(rounding=ROUND_FLOOR)) for s in SLEEVES}
    remaining = 100 - sum(cents.values())
    order = sorted(SLEEVES, key=lambda s: (-(raw[s] * _HUNDRED - cents[s]), SLEEVES.index(s)))
    for sleeve in order[:remaining]:
        cents[sleeve] += 1
    return {s: (Decimal(cents[s]) / _HUNDRED).quantize(_Q2) for s in SLEEVES}


def _classify_core(
    ar: Decimal,
    turbulence: Decimal,
    vol_ratio: Decimal,
    trend: Decimal,
    ar_shift_z: Decimal | None,
    funding_bp: Decimal | None,
    spread_mult: Decimal | None,
    cfg: RegimeDetectorConfig,
) -> dict:
    band = cfg.confidence_band
    high_abs = _leaf("absorption_high", ar, cfg.ar_high, band, _ONE)
    stress = [_leaf("turbulence_extreme", turbulence, cfg.turbulence_extreme, band)]
    liquidity_leaves = []
    if spread_mult is not None:
        liquidity_leaves.append(_leaf("spread_crunch", spread_mult, cfg.spread_crunch_mult, band))
    if funding_bp is not None:
        liquidity_leaves.append(_leaf("funding_dispersion_extreme", funding_bp, cfg.funding_crunch_bp, band))
    crunch = _all([high_abs, _any(liquidity_leaves + stress)])
    crisis_children = [
        _leaf("turbulence_spike", turbulence, cfg.turbulence_threshold, band),
        _leaf("absorption_critical", ar, cfg.ar_critical, band, _ONE),
    ]
    if ar_shift_z is not None:
        crisis_children.append(_all([_leaf("ar_shift_spike", ar_shift_z, cfg.ar_shift_z_spike, band), high_abs]))
    gates = (
        (REGIME_LIQUIDITY_CRUNCH, crunch),
        (REGIME_CORRELATION_CRISIS, _any(crisis_children)),
        (REGIME_VOL_EXPANSION, _leaf("vol_expansion", vol_ratio, cfg.vol_expansion_ratio, band)),
        (REGIME_TRENDING_CALM, _leaf("trend_persistence", trend, cfg.trend_threshold, band, _ONE)),
    )
    regime = REGIME_MEAN_REVERTING
    strength = _ONE
    for name, gate in gates:
        strength = min(strength, gate.strength)
        if gate.fired:
            regime = name
            break
    strength = _q(strength, _Q4)
    triggers = sorted({leaf for _, gate in gates for leaf, fired in gate.leaves if fired})
    cap = REGIME_GROSS_CAP[regime]
    liquidity_stress = any(g.fired for g in liquidity_leaves)
    if liquidity_stress and regime != REGIME_LIQUIDITY_CRUNCH and cap > STRESS_OVERLAY_GROSS_CAP:
        cap = STRESS_OVERLAY_GROSS_CAP
        triggers.append("liquidity_stress_overlay")
    return {
        "regime": regime,
        "confidence_pct": _q(_FIFTY + _FIFTY * strength, _Q2),
        "tilt_strength": strength,
        "advisory_sleeve_weights": _blend_weights(regime, strength),
        "recommended_gross_cap_multiplier": cap.quantize(_Q2),
        "triggers": triggers,
        "gates": {name: {"fired": gate.fired, "strength": _q(gate.strength, _Q4)} for name, gate in gates},
    }


def classify_market_regime(
    *,
    absorption_ratio: object,
    turbulence_index: object,
    vol_ratio: object,
    trend_strength: object,
    now_ms: int,
    ar_shift_z: object = None,
    funding_dispersion_bp: object = None,
    spread_mult: object = None,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Deterministically map regime metrics to one of five regimes, sleeve tilts and a gross cap.

    Returns `regime`, `confidence_pct` (50-100), `tilt_strength`, advisory
    sleeve weights summing to exactly `1.00`, `recommended_gross_cap_multiplier`,
    sorted `triggers`, and per-gate `fired` / `strength`.
    """
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        ar = _parse_decimal(absorption_ratio, "absorption_ratio", nonnegative=True)
        if ar > _ONE:
            raise RegimeInputError("out_of_range", "absorption_ratio")
        turbulence = _parse_decimal(turbulence_index, "turbulence_index", nonnegative=True)
        vol = _parse_decimal(vol_ratio, "vol_ratio", nonnegative=True)
        trend = _parse_decimal(trend_strength, "trend_strength", nonnegative=True)
        if trend > _ONE:
            raise RegimeInputError("out_of_range", "trend_strength")
        shift = None if ar_shift_z is None else _parse_decimal(ar_shift_z, "ar_shift_z")
        funding = None if funding_dispersion_bp is None else _parse_decimal(
            funding_dispersion_bp, "funding_dispersion_bp", nonnegative=True)
        spread = None if spread_mult is None else _parse_decimal(spread_mult, "spread_mult", positive=True)
        out = _classify_core(ar, turbulence, vol, trend, shift, funding, spread, config)
        return {"now_ms": now_ms, **out}


# --------------------------------------------------------------------------- component 4: snapshot


def _reject(reason: str, field: str | None = None, frame_index: int | None = None, detail: str | None = None) -> dict:
    return {"reason": reason, "field": field, "frame_index": frame_index, "detail": detail}


def _frame_close_ms(frame: Mapping, cfg: RegimeDetectorConfig) -> int:
    has_close, has_open = "close_ts_ms" in frame, "open_ts_ms" in frame
    if not has_close and not has_open:
        raise RegimeInputError("missing_timestamp", "close_ts_ms")
    close = _parse_clock(frame["close_ts_ms"], "close_ts_ms") if has_close else None
    if has_open:
        opened = _parse_clock(frame["open_ts_ms"], "open_ts_ms") + cfg.bar_interval_ms
        if opened > MAX_NOW_MS:
            raise RegimeInputError("invalid_timestamp", "open_ts_ms")
        if close is not None and close != opened:
            raise RegimeInputError("conflicting_bar_labels", "open_ts_ms")
        close = opened
    return close


def _frame_returns(frame: Mapping, cfg: RegimeDetectorConfig) -> dict[str, Decimal]:
    raw = frame.get("returns")
    if not isinstance(raw, Mapping) or not raw:
        raise RegimeInputError("invalid_returns", "returns")
    out: dict[str, Decimal] = {}
    for key, value in raw.items():
        asset = _validate_ident(key, "returns")
        if asset in out:
            raise RegimeInputError("duplicate_asset", f"returns.{asset}")
        out[asset] = _parse_return(value, f"returns.{asset}", cfg)
    return out


def _accept_frames(
    frames: object, now_ms: int, cfg: RegimeDetectorConfig,
) -> tuple[list[tuple[int, dict[str, Decimal]]], list[dict], list[dict]]:
    """Validate frames in order. Returns accepted bars, dropped-bar rejections, fatal rejections."""
    accepted: list[tuple[int, dict[str, Decimal]]] = []
    dropped: list[dict] = []
    fatal: list[dict] = []
    if isinstance(frames, (str, bytes, bytearray, Mapping)) or not isinstance(frames, (list, tuple)):
        fatal.append(_reject("malformed_return_frames", "return_frames"))
        return accepted, dropped, fatal
    for idx, frame in enumerate(frames):
        if not isinstance(frame, Mapping):
            dropped.append(_reject("malformed_frame", None, idx))
            continue
        if any(isinstance(k, str) and _is_forbidden_key(k) for k in frame):
            dropped.append(_reject("forbidden_key", None, idx))
            continue
        try:
            close_ms = _frame_close_ms(frame, cfg)
            if close_ms > now_ms:
                dropped.append(_reject("future_bar", "close_ts_ms", idx))
                continue
            returns = _frame_returns(frame, cfg)
        except RegimeInputError as exc:
            dropped.append(_reject(exc.reason, exc.field, idx, exc.detail))
            continue
        if accepted:
            last_close, last_returns = accepted[-1]
            if close_ms < last_close:
                dropped.append(_reject("non_monotonic_timestamp", "close_ts_ms", idx))
                continue
            if close_ms == last_close:
                if returns == last_returns:
                    dropped.append(_reject("duplicate_bar", "close_ts_ms", idx))
                else:
                    fatal.append(_reject("conflicting_duplicate_bar", "close_ts_ms", idx))
                continue
        accepted.append((close_ms, returns))
    return accepted, dropped, fatal


def _optional_stress(value: object, field: str, *, positive: bool) -> Decimal | None:
    if value is None:
        return None
    return _parse_decimal(value, field, positive=positive, nonnegative=not positive)


def _base_body(now_ms: int, cfg: RegimeDetectorConfig) -> dict:
    return {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "config": cfg.to_json(),
    }


def _fail_closed_body(
    now_ms: int, cfg: RegimeDetectorConfig, rejections: list[dict], stress: dict, window: dict | None,
) -> dict:
    return {
        **_base_body(now_ms, cfg),
        "fail_closed": True,
        "regime": REGIME_UNDETERMINED,
        "confidence_pct": "0.00",
        "absorption_ratio": None,
        "ar_shift_z": None,
        "turbulence_index": None,
        "turbulence_spike": None,
        "vol_ratio": None,
        "trend_strength": None,
        "funding_dispersion_bp": stress.get("funding_dispersion_bp"),
        "spread_mult": stress.get("spread_mult"),
        "advisory_sleeve_weights": {s: format(w, "f") for s, w in FAIL_CLOSED_SLEEVE_WEIGHTS.items()},
        "recommended_gross_cap_multiplier": format(FAIL_CLOSED_GROSS_CAP, "f"),
        "triggers": ["fail_closed"],
        "diagnostics": None,
        "window": window,
        "rejections": rejections,
    }


def build_regime_snapshot(
    return_frames: Sequence[Mapping],
    now_ms: int,
    funding_dispersion_bp: object = None,
    spread_mult: object = None,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Canonical `apex.regime_detector.v1` snapshot from closed-bar return frames at `now_ms`.

    Each frame is `{"close_ts_ms" | "open_ts_ms": int, "returns": {asset: return}}`
    (oldest first). The newest `slow_window + 1` accepted bars are used: bar t
    is the latest, its turbulence moments come from the `slow_window` bars
    before it. Any data-quality failure produces a fail-closed snapshot
    (`regime = UNDETERMINED`, gross cap `0.00`) rather than an exception;
    only an invalid `now_ms` or `cfg` raises `ValueError`.
    """
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    with localcontext(_CALC_CONTEXT):
        accepted, rejections, fatal = _accept_frames(return_frames, now_ms, config)
        stress: dict[str, str | None] = {"funding_dispersion_bp": None, "spread_mult": None}
        funding = spread = None
        try:
            funding = _optional_stress(funding_dispersion_bp, "funding_dispersion_bp", positive=False)
            stress["funding_dispersion_bp"] = _fmt(funding, _Q4)
        except RegimeInputError as exc:
            fatal.append(_reject(exc.reason, exc.field))
        try:
            spread = _optional_stress(spread_mult, "spread_mult", positive=True)
            stress["spread_mult"] = _fmt(spread, _Q4)
        except RegimeInputError as exc:
            fatal.append(_reject(exc.reason, exc.field))

        need = config.slow_window + 1
        window_frames = accepted[-need:]
        window = None
        if window_frames:
            assets = sorted(window_frames[-1][1])
            window = {
                "bars": len(window_frames),
                "first_close_ts_ms": window_frames[0][0],
                "last_close_ts_ms": window_frames[-1][0],
                "bar_interval_ms": config.bar_interval_ms,
                "assets": assets,
                "n_assets": len(assets),
            }
            if now_ms - window_frames[-1][0] > config.max_bar_age_ms:
                fatal.append(_reject("stale_latest_bar", "close_ts_ms", None,
                                     f"age_ms={now_ms - window_frames[-1][0]} max={config.max_bar_age_ms}"))
        if len(window_frames) < need:
            fatal.append(_reject("insufficient_history", "return_frames", None,
                                 f"have={len(window_frames)} need={need}"))
        else:
            for (prev, _), (cur, _) in zip(window_frames, window_frames[1:]):
                if cur - prev != config.bar_interval_ms:
                    fatal.append(_reject("bar_gap_in_window", "close_ts_ms", None, f"gap_ms={cur - prev} after={prev}"))
                    break
            asset_set = set(window["assets"])
            if any(set(r) != asset_set for _, r in window_frames):
                fatal.append(_reject("asset_set_mismatch", "returns"))
            else:
                try:
                    _check_asset_count(len(asset_set), config, "returns")
                    _resolve_top_k(len(asset_set), config)
                except RegimeInputError as exc:
                    fatal.append(_reject(exc.reason, exc.field, None, exc.detail))
        if fatal:
            return _seal(_fail_closed_body(now_ms, config, rejections + fatal, stress, window))

        assets = window["assets"]
        rows = [[r[a] for a in assets] for _, r in window_frames]
        try:
            k = _resolve_top_k(len(assets), config)
            absorption = _absorption_core(rows[1:], config, k)
            mean, cov = _mean_cov(rows[:-1])
            turb = _turbulence_core(rows[-1], mean, cov, config)
            vol = _vol_core(rows[1:], config)
            trend = _trend_core(rows[1:], config)
        except RegimeInputError as exc:
            failure = _reject(exc.reason, exc.field, None, exc.detail)
            return _seal(_fail_closed_body(now_ms, config, rejections + [failure], stress, window))
        except ArithmeticError:
            return _seal(_fail_closed_body(now_ms, config, rejections + [_reject("arithmetic_error")], stress, window))

        ar = _q(absorption["absorption_ratio"], _Q6)
        shift = _q(absorption["ar_shift_z"], _Q4)
        turbulence = _q(turb["turbulence_index"], _Q6)
        corr = _q(turb["correlation_surprise"], _Q6)
        vol_ratio = _q(vol["vol_ratio"], _Q6)
        trend_strength = _q(trend["trend_strength"], _Q6)
        spike, shock = _shock_type(turbulence, corr, config)
        verdict = _classify_core(ar, turbulence, vol_ratio, trend_strength, shift, funding, spread, config)
        body = {
            **_base_body(now_ms, config),
            "fail_closed": False,
            "regime": verdict["regime"],
            "confidence_pct": format(verdict["confidence_pct"], "f"),
            "absorption_ratio": format(ar, "f"),
            "ar_shift_z": format(shift, "f"),
            "turbulence_index": format(turbulence, "f"),
            "turbulence_spike": spike,
            "vol_ratio": format(vol_ratio, "f"),
            "trend_strength": format(trend_strength, "f"),
            **stress,
            "advisory_sleeve_weights": {s: format(w, "f") for s, w in verdict["advisory_sleeve_weights"].items()},
            "recommended_gross_cap_multiplier": format(verdict["recommended_gross_cap_multiplier"], "f"),
            "triggers": verdict["triggers"],
            "diagnostics": {
                "top_k": k,
                "eigenvalue_shares": [_fmt(x, _Q8) for x in absorption["eigenvalue_shares"]],
                "ar_reference_mean": _fmt(absorption["ar_reference_mean"], _Q6),
                "ar_reference_std": _fmt(absorption["ar_reference_std"], _Q6),
                "ar_reference_count": absorption["ar_reference_count"],
                "magnitude_surprise": _fmt(turb["magnitude_surprise"], _Q6),
                "correlation_surprise": format(corr, "f"),
                "shock_type": shock,
                "sigma_fast": _fmt(vol["sigma_fast"], _Q10),
                "sigma_slow": _fmt(vol["sigma_slow"], _Q10),
                "variance_ratio": _fmt(trend["variance_ratio"], _Q6),
                "tilt_strength": format(verdict["tilt_strength"], "f"),
                "gates": {
                    name: {"fired": g["fired"], "strength": format(g["strength"], "f")}
                    for name, g in verdict["gates"].items()
                },
            },
            "window": window,
            "rejections": rejections,
        }
        return _seal(body)


def _seal(body: dict) -> dict:
    return {**body, "snapshot_sha256": _digest(body)}


def verify_regime_snapshot(doc: Mapping) -> bool:
    """Verify schema, paper-only flags, sleeve-weight simplex and the constant-time SHA-256 digest."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    if doc.get("regime") not in (*REGIMES, REGIME_UNDETERMINED):
        return False
    claimed = doc.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _HASH64_RE.fullmatch(claimed):
        return False
    try:
        weights = doc.get("advisory_sleeve_weights")
        if not isinstance(weights, Mapping) or set(weights) != set(SLEEVES):
            return False
        if any(not isinstance(w, str) for w in weights.values()):
            return False
        with localcontext(_CALC_CONTEXT):
            if sum((Decimal(w) for w in weights.values()), _ZERO) != Decimal("1.00"):
                return False
        expected = _digest({k: v for k, v in doc.items() if k != "snapshot_sha256"})
    except (TypeError, ValueError, ArithmeticError, RecursionError):
        return False
    return hmac.compare_digest(claimed, expected)


# --------------------------------------------------------------------------- causality replay adapter


def regime_digest_series(frames: Sequence[Mapping], cfg: RegimeDetectorConfig | Mapping | None = None) -> list[int]:
    """Per-frame snapshot digests compatible with `apex.replay_harness.prove_causality`.

    Output `i` is the snapshot built from frames `[0, i]` at `now_ms =
    frames[i].get("now_ms", close time of frames[i])`, with that frame's
    optional `funding_dispersion_bp` / `spread_mult`. It never sees frames
    after `i`. A malformed frame or a non-advancing clock yields a
    deterministic rejection digest without advancing the series clock.
    """
    config = _resolve_config(cfg)
    rows = list(frames)
    digests: list[int] = []
    last_now: int | None = None
    for idx, frame in enumerate(rows):
        try:
            if not isinstance(frame, Mapping):
                raise RegimeInputError("malformed_frame")
            if "now_ms" in frame:
                now_ms = _check_now_ms(frame["now_ms"])
            else:
                with localcontext(_CALC_CONTEXT):
                    now_ms = _frame_close_ms(frame, config)
            if last_now is not None and now_ms <= last_now:
                digests.append(int(_digest({"schema": SCHEMA, "reason": "non_monotonic_clock", "idx": idx}), 16))
                continue
            snap = build_regime_snapshot(
                rows[: idx + 1],
                now_ms,
                funding_dispersion_bp=frame.get("funding_dispersion_bp"),
                spread_mult=frame.get("spread_mult"),
                cfg=config,
            )
        except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
            digests.append(int(_digest({"schema": SCHEMA, "reason": "invalid_frame", "idx": idx}), 16))
            continue
        last_now = now_ms
        digests.append(int(snap["snapshot_sha256"], 16))
    return digests


# --------------------------------------------------------------------------- offline synthetic sample & atomic CLI


SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z (fixed deterministic fixture)
SAMPLE_ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "ARB", "DOGE", "AVAX", "SUI")
DEFAULT_SAMPLE_SCENARIO = REGIME_CORRELATION_CRISIS

# scenario -> (sigma, factor correlation rho, funding_dispersion_bp, spread_mult)
_SCENARIO_PARAMS: dict[str, tuple[str, str, str, str]] = {
    REGIME_MEAN_REVERTING: ("0.004", "0.20", "6", "1.0"),
    REGIME_TRENDING_CALM: ("0.0008", "0.20", "9", "1.1"),
    REGIME_VOL_EXPANSION: ("0.004", "0.15", "30", "1.4"),
    REGIME_CORRELATION_CRISIS: ("0.005", "0.50", "25", "1.2"),
    REGIME_LIQUIDITY_CRUNCH: ("0.006", "0.85", "180", "4.5"),
}


def _std_normal(rng: random.Random) -> Decimal:
    """Irwin-Hall N(0, 1) approximation from integer draws only (bit-identical on every platform)."""
    scale = Decimal(1 << 24)
    return sum((Decimal(rng.getrandbits(24)) / scale for _ in range(12)), _ZERO) - Decimal(6)


def synthetic_return_frames(
    scenario: str,
    *,
    assets: Sequence[str] = SAMPLE_ASSETS,
    n_bars: int = 181,
    end_close_ms: int = SAMPLE_NOW_MS,
    bar_interval_ms: int = 3_600_000,
    seed: int = 7,
) -> list[dict]:
    """Deterministic synthetic closed-bar frames that exhibit `scenario` (offline fixtures only)."""
    if scenario not in _SCENARIO_PARAMS:
        raise ValueError(f"unknown scenario: expected one of {sorted(_SCENARIO_PARAMS)}")
    _config_int(n_bars, "n_bars", 8)
    _config_int(bar_interval_ms, "bar_interval_ms", 1)
    end_close_ms = _check_now_ms(end_close_ms)
    if end_close_ms - (n_bars - 1) * bar_interval_ms < 0 or len(assets) < 3:
        raise ValueError("need a nonnegative first close and at least three assets")
    rng = random.Random(seed * 1009 + REGIMES.index(scenario))
    quant = _Q8
    with localcontext(_CALC_CONTEXT):
        sigma, rho = Decimal(_SCENARIO_PARAMS[scenario][0]), Decimal(_SCENARIO_PARAMS[scenario][1])
        load, idio = rho.sqrt(), (_ONE - rho).sqrt()
        previous = [_ZERO] * len(assets)
        frames = []
        for t in range(n_bars):
            factor = _std_normal(rng)
            shocks = [load * factor + idio * _std_normal(rng) for _ in assets]
            if scenario == REGIME_MEAN_REVERTING:
                # MA(1) with theta = -0.6: bar-to-bar reversal keeps the efficiency ratio low.
                values = [sigma * (e - Decimal("0.6") * p) for e, p in zip(shocks, previous)]
                previous = shocks
            elif scenario == REGIME_TRENDING_CALM:
                values = [Decimal("0.0025") + sigma * e for e in shocks]
            elif scenario == REGIME_VOL_EXPANSION:
                scale = _HALF if t == n_bars - 1 else (Decimal("2.5") if t >= n_bars - 12 else _ONE)
                values = [sigma * scale * e for e in shocks]
            elif scenario == REGIME_CORRELATION_CRISIS and t == n_bars - 1:
                # Correlation inversion: normally co-moving assets split +2 sd / -2 sd.
                values = [sigma * (Decimal(2) if j % 2 == 0 else Decimal(-2)) for j in range(len(assets))]
            elif scenario == REGIME_LIQUIDITY_CRUNCH and t == n_bars - 1:
                values = [sigma * Decimal(-3) for _ in assets]
            else:
                values = [sigma * e for e in shocks]
            close = end_close_ms - (n_bars - 1 - t) * bar_interval_ms
            frames.append({
                "close_ts_ms": close,
                "returns": {a: v.quantize(quant, rounding=ROUND_HALF_EVEN) for a, v in zip(assets, values)},
            })
        return frames


def offline_sample_inputs(scenario: str = DEFAULT_SAMPLE_SCENARIO) -> dict:
    """Synthetic offline fixture for one scenario: zero network, zero secrets, fixed clock."""
    frames = synthetic_return_frames(scenario)
    _, _, funding, spread = _SCENARIO_PARAMS[scenario]
    return {
        "return_frames": frames,
        "now_ms": SAMPLE_NOW_MS,
        "funding_dispersion_bp": Decimal(funding),
        "spread_mult": Decimal(spread),
    }


def offline_sample_snapshot(
    scenario: str = DEFAULT_SAMPLE_SCENARIO,
    cfg: RegimeDetectorConfig | Mapping | None = None,
) -> dict:
    """Snapshot of the deterministic synthetic sample for `scenario`."""
    sample = offline_sample_inputs(scenario)
    return build_regime_snapshot(
        sample["return_frames"],
        sample["now_ms"],
        funding_dispersion_bp=sample["funding_dispersion_bp"],
        spread_mult=sample["spread_mult"],
        cfg=cfg,
    )


def write_atomic(path: Path | str, body: str) -> None:
    """Atomic durable file write: temp in the target dir + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(body.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Paper-only causal systemic regime detector & sleeve-allocation advisor (offline)."
    )
    parser.add_argument("--offline-sample", action="store_true",
                        help="Evaluate the deterministic offline synthetic fixture (zero network).")
    parser.add_argument("--scenario", default=DEFAULT_SAMPLE_SCENARIO, choices=sorted(_SCENARIO_PARAMS),
                        help="Synthetic scenario for the offline sample.")
    parser.add_argument("--out", type=Path, help="Atomically write the canonical JSON snapshot to this path.")
    args = parser.parse_args(argv)
    if not args.offline_sample:
        parser.error("only --offline-sample is supported; this engine never touches the network")
    payload = canonical_json(offline_sample_snapshot(args.scenario))
    if args.out is not None:
        write_atomic(args.out, payload + "\n")
    print(payload)
    return 0


# ---------------------------------------------------------------------------
# Wave 30-C opt-in alpha-conditioning & box-stress hooks (100% backwards-compatible)
# ---------------------------------------------------------------------------

_BOX_STRESS_START_BP = Decimal("100")
_BOX_STRESS_CRISIS_BP = Decimal("180")
_BOX_STRESS_BASE_MULT = Decimal("0.75")
_BOX_STRESS_SLOPE_PER_BP = Decimal("0.005")
_BOX_STRESS_FLOOR_MULT = Decimal("0.20")
_VALID_MESH_ACTION_MODES: frozenset[str] = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})
_VALID_SLEEVE_ARCHETYPES: frozenset[str] = frozenset({"balanced", "trend", "mean_reversion", "carry"})

_REGIME_ARCHETYPE_MULTIPLIERS: dict[str, dict[str, Decimal]] = {
    REGIME_TRENDING_CALM: {
        "balanced": Decimal("1.00"),
        "trend": Decimal("1.10"),
        "mean_reversion": Decimal("0.85"),
        "carry": Decimal("0.95"),
    },
    REGIME_MEAN_REVERTING: {
        "balanced": Decimal("1.00"),
        "trend": Decimal("0.85"),
        "mean_reversion": Decimal("1.05"),
        "carry": Decimal("1.05"),
    },
    REGIME_VOL_EXPANSION: {
        "balanced": Decimal("0.75"),
        "trend": Decimal("0.80"),
        "mean_reversion": Decimal("0.65"),
        "carry": Decimal("0.70"),
    },
    REGIME_CORRELATION_CRISIS: {
        "balanced": Decimal("0.45"),
        "trend": Decimal("0.40"),
        "mean_reversion": Decimal("0.35"),
        "carry": Decimal("0.50"),
    },
    REGIME_LIQUIDITY_CRUNCH: {
        "balanced": Decimal("0.25"),
        "trend": Decimal("0.20"),
        "mean_reversion": Decimal("0.15"),
        "carry": Decimal("0.25"),
    },
    REGIME_UNDETERMINED: {
        "balanced": Decimal("0.00"),
        "trend": Decimal("0.00"),
        "mean_reversion": Decimal("0.00"),
        "carry": Decimal("0.00"),
    },
}


def compute_box_stress_multiplier(box_stress_bp: object = None) -> dict:
    """Exact-Decimal C10 box-spread stress throttle (>= 100 bp over T-bill smoothly cuts leverage)."""
    with localcontext(_CALC_CONTEXT):
        if box_stress_bp is None:
            return {
                "box_stress_bp": None,
                "box_stress_state": "NORMAL",
                "box_stress_multiplier": Decimal("1.0000"),
            }
        bp = _parse_decimal(box_stress_bp, "box_stress_bp", nonnegative=True)
        if bp < _BOX_STRESS_START_BP:
            return {
                "box_stress_bp": _q(bp, _Q4),
                "box_stress_state": "NORMAL",
                "box_stress_multiplier": Decimal("1.0000"),
            }
        excess = bp - _BOX_STRESS_START_BP
        raw_mult = _BOX_STRESS_BASE_MULT - _BOX_STRESS_SLOPE_PER_BP * excess
        mult = max(_BOX_STRESS_FLOOR_MULT, min(_ONE, raw_mult))
        state = "CRISIS" if bp >= _BOX_STRESS_CRISIS_BP else "STRESS"
        return {
            "box_stress_bp": _q(bp, _Q4),
            "box_stress_state": state,
            "box_stress_multiplier": _q(mult, _Q4),
        }


def regime_to_defcon_level(
    regime: str,
    *,
    box_stress_bp: object = None,
    fail_closed: bool = False,
) -> str:
    """Deterministically map regime + box-spread stress + fail-closed state to APEX DEFCON level."""
    if type(fail_closed) is not bool:
        raise RegimeInputError("invalid_bool", "fail_closed")
    if not isinstance(regime, str) or regime not in (*REGIMES, REGIME_UNDETERMINED):
        raise RegimeInputError("invalid_regime", "regime")
    box_info = compute_box_stress_multiplier(box_stress_bp)
    box_state = box_info["box_stress_state"]

    # Severe / fail-closed conditions map to DEFCON_2_SEVERE (reduce-only defensive floor; never blocks exits).
    if fail_closed or regime in (REGIME_UNDETERMINED, REGIME_LIQUIDITY_CRUNCH) or box_state == "CRISIS":
        return "DEFCON_2_SEVERE"
    if regime == REGIME_CORRELATION_CRISIS or box_state == "STRESS":
        return "DEFCON_3_ELEVATED"
    if regime == REGIME_VOL_EXPANSION:
        return "DEFCON_4_GUARDED"
    return "DEFCON_5_CALM"


def condition_alpha_for_regime(
    scores_by_asset: Mapping[str, object],
    *,
    regime: str,
    confidence_pct: object = Decimal("100.00"),
    recommended_gross_cap_multiplier: object | None = None,
    box_stress_bp: object = None,
    sleeve_archetype: str = "balanced",
    action_mode: str = "NORMAL",
    current_weights: Mapping[str, object] | None = None,
) -> dict:
    """Opt-in Wave 30-C hook: condition cross-sectional alpha scores by regime & box stress.

    Exact Decimal, strictly causal, fail-closed on invalid regime/numbers, and NEVER blocks
    risk-reducing signals (`REDUCE_ONLY`, `HALT`, `FLATTEN` always remain risk-reduction exempt).
    """
    if not isinstance(scores_by_asset, Mapping) or _has_forbidden_keys(scores_by_asset):
        raise RegimeInputError("invalid_scores", "scores_by_asset")
    if current_weights is not None and (not isinstance(current_weights, Mapping) or _has_forbidden_keys(current_weights)):
        raise RegimeInputError("invalid_current_weights", "current_weights")
    if not isinstance(regime, str) or regime not in (*REGIMES, REGIME_UNDETERMINED):
        raise RegimeInputError("invalid_regime", "regime")
    if not isinstance(sleeve_archetype, str) or sleeve_archetype not in _VALID_SLEEVE_ARCHETYPES:
        raise RegimeInputError("invalid_sleeve_archetype", "sleeve_archetype")
    if not isinstance(action_mode, str) or action_mode not in _VALID_MESH_ACTION_MODES:
        raise RegimeInputError("invalid_action_mode", "action_mode")

    with localcontext(_CALC_CONTEXT):
        conf = _parse_decimal(confidence_pct, "confidence_pct", nonnegative=True)
        if conf > _HUNDRED:
            raise RegimeInputError("out_of_range", "confidence_pct")
        default_cap = FAIL_CLOSED_GROSS_CAP if regime == REGIME_UNDETERMINED else REGIME_GROSS_CAP[regime]
        gross_cap = (
            default_cap
            if recommended_gross_cap_multiplier is None
            else _parse_decimal(recommended_gross_cap_multiplier, "recommended_gross_cap_multiplier", nonnegative=True)
        )
        if gross_cap > _ONE:
            raise RegimeInputError("out_of_range", "recommended_gross_cap_multiplier")

        box_info = compute_box_stress_multiplier(box_stress_bp)
        box_mult: Decimal = box_info["box_stress_multiplier"]
        arch_target = _REGIME_ARCHETYPE_MULTIPLIERS[regime][sleeve_archetype]

        # Blend smoothly from neutral 1.00 toward the regime multiplier using decision conviction (conf in [50, 100]).
        # For UNDETERMINED (fail-closed) or gross_cap == 0, keep exact 0.00 new-risk multiplier.
        if regime == REGIME_UNDETERMINED or gross_cap == _ZERO:
            alpha_mult = _ZERO
            eff_gross_cap = _ZERO
        else:
            tilt_weight = max(_ZERO, min(_ONE, (conf - _FIFTY) / _FIFTY))
            blended_arch = _ONE + tilt_weight * (arch_target - _ONE)
            raw_mult = blended_arch * box_mult
            eff_gross_cap = min(gross_cap, box_mult)
            if regime in (REGIME_VOL_EXPANSION, REGIME_CORRELATION_CRISIS, REGIME_LIQUIDITY_CRUNCH) or box_mult < _ONE:
                alpha_mult = min(raw_mult, eff_gross_cap)
            else:
                alpha_mult = min(Decimal("1.15"), raw_mult)

        alpha_mult = _q(alpha_mult, _Q6)
        eff_gross_cap = _q(eff_gross_cap, _Q4)

        parsed_curr: dict[str, Decimal] = {}
        for raw_a, raw_w in (current_weights or {}).items():
            asset = _validate_ident(raw_a, "current_weights.asset")
            parsed_curr[asset] = _parse_decimal(raw_w, f"current_weights.{asset}")

        conditioned: dict[str, Decimal] = {}
        for raw_a, raw_s in sorted(scores_by_asset.items()):
            asset = _validate_ident(raw_a, "scores_by_asset.asset")
            score = _parse_decimal(raw_s, f"scores_by_asset.{asset}")
            if action_mode == "FLATTEN":
                conditioned[asset] = _ZERO.quantize(_Q8)
                continue
            scaled = score * alpha_mult
            if action_mode in ("REDUCE_ONLY", "HALT"):
                cur_w = parsed_curr.get(asset, _ZERO)
                # Preserve risk-reducing direction only (score opposing current weight); zero any risk addition.
                if cur_w == _ZERO or (scaled * cur_w > _ZERO):
                    scaled = _ZERO
            conditioned[asset] = _q(scaled, _Q8)

        return {
            "regime": regime,
            "sleeve_archetype": sleeve_archetype,
            "action_mode": action_mode,
            "reduce_only_exempt": True,
            "box_stress_bp": box_info["box_stress_bp"],
            "box_stress_state": box_info["box_stress_state"],
            "box_stress_multiplier": box_mult,
            "regime_alpha_multiplier": alpha_mult,
            "effective_gross_cap_multiplier": eff_gross_cap,
            "effective_defcon": regime_to_defcon_level(
                regime,
                box_stress_bp=box_stress_bp,
                fail_closed=(regime == REGIME_UNDETERMINED),
            ),
            "conditioned_scores": conditioned,
        }


if __name__ == "__main__":
    raise SystemExit(main())
