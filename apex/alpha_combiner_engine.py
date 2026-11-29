"""Paper-only causal cross-sectional alpha combiner, orthogonalizer & DEFCON portfolio allocator.

Pure, deterministic, strictly causal, exact-`Decimal` multi-signal research engine.
Zero network I/O, zero wall-clock reads, zero private keys, zero live orders,
and zero live-execution module imports. Every evaluation function requires an
explicit UTC epoch millisecond clock `now_ms`.

Architecture (schema `apex.alpha_combiner.v1`):

1. Cross-Sectional Normalization & Modified Gram-Schmidt Orthogonalization
   (`combine_alpha_signals`, `orthogonalize_signals`):
   - Validates `SignalObservation(signal_name, asset, raw_score, confidence, ts_ms)`
     strictly at `now_ms`. Rejects future timestamps (`ts_ms > now_ms`), stale
     observations (`now_ms - ts_ms > max_signal_age_ms`), non-finite numbers
     (`NaN`, `sNaN`, `Inf`, `-Inf`), booleans, out-of-range confidence outside
     `[0, 1]`, forbidden secret/customer keys, and conflicting duplicates at the
     newest timestamp.
   - Within each signal family, computes exact cross-sectional z-scores across
     valid observed assets at `now_ms` only (zero future peek; flat or single-
     asset signals normalize cleanly to `0` without divide-by-zero), winsorizes
     to `[-winsor_z, +winsor_z]`, and scales by observation `confidence`.
   - Runs iterated Modified Gram-Schmidt in explicit `priority_order` over
     cross-sectionally centered signal vectors so correlated lower-priority
     factors never double-count higher-priority directional bets. Collinear
     residuals below `collinear_tol` collapse cleanly to `0`, driving
     `max_abs_corr_after == 0`.
   - Combines surviving orthogonalized signals via normalized non-negative
     causal `signal_weights` (eliminated collinear signals receive `0` effective
     weight, making composite alpha invariant to adding collinear duplicates).

2. Turnover-Penalized, Risk-Capped & DEFCON-Throttled Allocator
   (`allocate_target_weights`):
   - Converts composite alpha and causal annualized volatility `vol_by_asset`
     into inverse-vol risk-adjusted weights scaled cleanly to the DEFCON budget:
       * `DEFCON_5_CALM`:      1.00x gross/asset/net budget
       * `DEFCON_4_GUARDED`:   0.75x gross/asset/net budget
       * `DEFCON_3_ELEVATED`:  0.50x gross/asset/net budget
       * `DEFCON_2_SEVERE`:    0.25x gross/asset/net budget, strictly reduce-only
                               (`|w_i| <= |w_curr_i|`, same sign or zero, no new
                               openings or gross expansion)
       * `DEFCON_1_EMERGENCY`: 0.00x full `FLATTEN` to `0` (deadband bypassed;
                               risk reductions are never blocked)
   - Applies convex L1 soft-thresholding turnover aversion (`turnover_penalty_bp`),
     projects deterministically onto the exact risk polytope (`|w_i| <= max_asset`,
     `sum(|w_i|) <= effective_max_gross`, `|sum(w_i)| <= effective_max_abs_net`),
     suppresses tiny churn inside `min_rebalance_delta` only when holding the
     current weight stays strictly inside all risk limits, and quantizes toward
     zero with exact net-band repair.
   - Reports exact `Decimal` `gross_leverage`, `net_exposure`, `one_way_turnover`
     (`0.5 * sum(|delta_i|)`), `two_way_turnover` (`sum(|delta_i|)`),
     `estimated_turnover_cost_bp` (`sum(|delta_i|) * turnover_penalty_bp`),
     `active_asset_count`, and per-asset `delta_weights`.

3. Causal Rolling IC Attribution, Tamper-Evident Snapshot, Replay Proof & CLI
   (`compute_causal_ic`, `build_alpha_combiner_snapshot`,
   `verify_alpha_combiner_snapshot`, `combiner_digest_series`):
   - Computes exact Pearson IC and average-tie-rank Spearman IC strictly over
     realized closed-bar pairs `(t-1 -> t)` with `signal_ts_ms < realized_ts_ms`
     and `realized_ts_ms <= now_ms`.
   - Emits canonical JSON stamped with `snapshot_sha256` and verified via
     constant-time `hmac.compare_digest`.
   - CLI `python -m apex.alpha_combiner_engine --offline-sample --out <path>`
     writes an atomic viewer-safe sample snapshot via temp + `fsync` + `os.replace`.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from pathlib import Path

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.alpha_combiner.v1"

MAX_NOW_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_CALC_CONTEXT = Context(prec=60)

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HALF = Decimal("0.5")
_BP = Decimal("0.0001")
_SCORE_PLACES = 8
_WEIGHT_PLACES = 6
_SCORE_QUANT = Decimal("0.00000001")
_WEIGHT_QUANT = Decimal("0.000001")
_MAX_EXPONENT = 100
_MAX_STR_LEN = 64

DEFAULT_SIGNAL_FAMILIES: tuple[str, ...] = (
    "funding_carry",
    "hip3_dislocation",
    "vol_vrp",
    "dealer_gex",
    "squeeze_asymmetry",
    "smart_money_flow",
    "trend_momentum",
)

DEFCON_GROSS_MULTIPLIERS: dict[str, Decimal] = {
    "DEFCON_5_CALM": Decimal("1.00"),
    "DEFCON_4_GUARDED": Decimal("0.75"),
    "DEFCON_3_ELEVATED": Decimal("0.50"),
    "DEFCON_2_SEVERE": Decimal("0.25"),
    "DEFCON_1_EMERGENCY": Decimal("0.00"),
}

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


class _Reject(Exception):
    """Internal fail-closed validation rejection."""

    def __init__(self, reason: str, field: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.field = field


# --------------------------------------------------------------------------- data models


@dataclass(frozen=True)
class SignalObservation:
    signal_name: str
    asset: str
    raw_score: Decimal | int | float | str
    confidence: Decimal | int | float | str
    ts_ms: int


_OBS_FIELDS = frozenset(f.name for f in fields(SignalObservation))


@dataclass(frozen=True)
class AlphaCombinerConfig:
    max_asset_weight: Decimal = Decimal("0.05")
    max_gross_leverage: Decimal = Decimal("2.0")
    max_abs_net_weight: Decimal = Decimal("0.25")
    turnover_penalty_bp: Decimal = Decimal("10")
    min_rebalance_delta: Decimal = Decimal("0.0025")
    max_signal_age_ms: int = 3_600_000
    winsor_z: Decimal = Decimal("3.0")
    collinear_tol: Decimal = Decimal("1e-12")
    unit_variance_after_ortho: bool = False
    ic_min_assets: int = 3
    ic_window: int | None = None
    use_causal_ic_weights: bool = False

    def __post_init__(self) -> None:
        nonneg_decimals = (
            "max_asset_weight",
            "max_gross_leverage",
            "max_abs_net_weight",
            "turnover_penalty_bp",
            "min_rebalance_delta",
        )
        pos_decimals = ("winsor_z", "collinear_tol")
        for name in nonneg_decimals:
            val = _parse_decimal_strict(getattr(self, name), name, nonnegative=True)
            object.__setattr__(self, name, val)
        for name in pos_decimals:
            val = _parse_decimal_strict(getattr(self, name), name, positive=True)
            object.__setattr__(self, name, val)
        if self.collinear_tol >= _ONE:
            raise ValueError("collinear_tol must be strictly less than 1")
        if isinstance(self.max_signal_age_ms, bool) or not isinstance(self.max_signal_age_ms, int) or self.max_signal_age_ms < 0:
            raise ValueError("max_signal_age_ms must be a nonnegative integer")
        if isinstance(self.ic_min_assets, bool) or not isinstance(self.ic_min_assets, int) or self.ic_min_assets < 2:
            raise ValueError("ic_min_assets must be an integer >= 2")
        if self.ic_window is not None:
            if isinstance(self.ic_window, bool) or not isinstance(self.ic_window, int) or self.ic_window < 1:
                raise ValueError("ic_window must be None or an integer >= 1")
        for flag in ("unit_variance_after_ortho", "use_causal_ic_weights"):
            if type(getattr(self, flag)) is not bool:
                raise ValueError(f"{flag} must be a bool")

    def to_json(self) -> dict:
        out = {}
        for key, value in asdict(self).items():
            if isinstance(value, Decimal):
                out[key] = _plain_decimal(value)
            else:
                out[key] = value
        return out


def _resolve_config(cfg: AlphaCombinerConfig | Mapping | None) -> AlphaCombinerConfig:
    if cfg is None:
        return AlphaCombinerConfig()
    if isinstance(cfg, AlphaCombinerConfig):
        return cfg
    if isinstance(cfg, Mapping):
        if _has_forbidden_keys(cfg):
            raise ValueError("forbidden key in config")
        try:
            return AlphaCombinerConfig(**cfg)
        except TypeError as exc:
            raise ValueError("invalid config") from exc
    raise ValueError("invalid config")


# --------------------------------------------------------------------------- validation & formatting helpers


def _is_forbidden_key(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9_]", "", key.casefold())
    compact = norm.replace("_", "")
    return any(part in norm or part.replace("_", "") in compact for part in _FORBIDDEN_KEY_PARTS)


def _has_forbidden_keys(obj: object) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str) and _is_forbidden_key(k):
                return True
            if _has_forbidden_keys(v):
                return True
    elif isinstance(obj, (list, tuple)):
        return any(_has_forbidden_keys(item) for item in obj)
    return False


def _mask_address(text: str) -> str:
    return _ADDRESS_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", text)


def _validate_ident(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise _Reject("invalid_identifier", field)
    cleaned = value.strip()
    if not cleaned or _LONG_HEX_RE.search(cleaned):
        raise _Reject("invalid_identifier", field)
    cleaned = _mask_address(cleaned)
    if not _IDENT_RE.fullmatch(cleaned):
        raise _Reject("invalid_identifier", field)
    return cleaned


def _parse_decimal(
    value: object,
    field: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    if isinstance(value, bool):
        raise _Reject("invalid_number", field)
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, int):
        num = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise _Reject("non_finite_number", field)
        num = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > _MAX_STR_LEN:
            raise _Reject("invalid_number", field)
        try:
            num = Decimal(stripped)
        except (InvalidOperation, ValueError) as exc:
            raise _Reject("invalid_number", field) from exc
    else:
        raise _Reject("invalid_number", field)

    if not num.is_finite():
        raise _Reject("non_finite_number", field)
    if num and abs(num.adjusted()) > _MAX_EXPONENT:
        raise _Reject("implausible_magnitude", field)
    if positive and num <= _ZERO:
        raise _Reject("non_positive_value", field)
    if nonnegative and num < _ZERO:
        raise _Reject("negative_value", field)
    return _ZERO if num == _ZERO else num


def _parse_decimal_strict(
    value: object,
    field: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    try:
        return _parse_decimal(value, field, positive=positive, nonnegative=nonnegative)
    except _Reject as exc:
        raise ValueError(f"{field}: {exc.reason}") from None


def _parse_clock(value: object, field: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_NOW_MS:
        raise _Reject("invalid_timestamp", field)
    return value


def _check_now_ms(now_ms: object) -> int:
    if type(now_ms) is not int or not 0 <= now_ms <= MAX_NOW_MS:
        raise ValueError("now_ms must be an integer epoch millisecond in [0, MAX_NOW_MS]")
    return now_ms


def _check_defcon(defcon_level: object) -> str:
    if not isinstance(defcon_level, str) or defcon_level not in DEFCON_GROSS_MULTIPLIERS:
        raise ValueError(f"invalid defcon_level: expected one of {sorted(DEFCON_GROSS_MULTIPLIERS)}")
    return defcon_level


def _q(value: Decimal, quantum: Decimal, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    out = value.quantize(quantum, rounding=rounding)
    if out == _ZERO:
        return _ZERO.quantize(quantum)
    return out


def _fmt(value: Decimal, places: int) -> str:
    quantum = Decimal(1).scaleb(-places)
    out = _q(value, quantum)
    return format(out, "f")


def _plain_decimal(value: Decimal) -> str:
    if value == _ZERO:
        return "0"
    if -18 <= value.adjusted() <= 18:
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    return format(value, "E")


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _sort_rejections(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=canonical_json)


# --------------------------------------------------------------------------- math primitives (exact Decimal)


def _pearson_corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    n = len(xs)
    if n < 2 or n != len(ys):
        return _ZERO
    dn = Decimal(n)
    mx = sum(xs, _ZERO) / dn
    my = sum(ys, _ZERO) / dn
    cov = _ZERO
    vx = _ZERO
    vy = _ZERO
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        cov += dx * dy
        vx += dx * dx
        vy += dy * dy
    if vx <= _ZERO or vy <= _ZERO:
        return _ZERO
    denom = (vx * vy).sqrt()
    if denom <= _ZERO:
        return _ZERO
    corr = cov / denom
    if corr > _ONE:
        return _ONE
    if corr < -_ONE:
        return -_ONE
    return _ZERO if corr == _ZERO else corr


def _average_ranks(values: Sequence[Decimal]) -> list[Decimal]:
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [_ZERO] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and indexed[j][1] == indexed[i][1]:
            j += 1
        # 1-based average rank across tied indices [i, j)
        avg_rank = Decimal(i + 1 + j) / Decimal(2)
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        i = j
    return ranks


def _spearman_corr(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    if len(xs) < 2 or len(xs) != len(ys):
        return _ZERO
    return _pearson_corr(_average_ranks(xs), _average_ranks(ys))


def _pairwise_correlations(ordered: Sequence[str], vectors: Mapping[str, list[Decimal]]) -> tuple[dict[str, Decimal], Decimal]:
    pairs: dict[str, Decimal] = {}
    max_abs = _ZERO
    m = len(ordered)
    for i in range(m):
        si = ordered[i]
        vi = vectors[si]
        for j in range(i + 1, m):
            sj = ordered[j]
            corr = _q(_pearson_corr(vi, vectors[sj]), _SCORE_QUANT)
            pairs[f"{si}|{sj}"] = corr
            abs_c = corr.copy_abs()
            if abs_c > max_abs:
                max_abs = abs_c
    return pairs, _q(max_abs, _SCORE_QUANT)


# --------------------------------------------------------------------------- Component 1: Normalization & Orthogonalization


def _ordered_signal_names(present: Iterable[str], priority_order: Sequence[str] | None) -> list[str]:
    present_set = set(present)
    ordered: list[str] = []
    seen: set[str] = set()
    preferred = DEFAULT_SIGNAL_FAMILIES if priority_order is None else priority_order
    for name in preferred:
        if isinstance(name, str) and name in present_set and name not in seen:
            ordered.append(name)
            seen.add(name)
    for name in sorted(present_set):
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    return ordered


def orthogonalize_signals(
    normalized_signals: Mapping[str, Mapping[str, Decimal | int | float | str]],
    priority_order: Sequence[str] | None = None,
    *,
    collinear_tol: Decimal = Decimal("1e-12"),
    unit_variance: bool = False,
) -> dict:
    """Iterated Modified Gram-Schmidt cross-sectional orthogonalization.

    Given signal_name -> {asset: score} and an explicit `priority_order`,
    centers each signal cross-sectionally across the sorted union of assets and
    projects out every higher-priority signal's linear component. Collinear
    lower-priority signals collapse to exact `0` so correlated factors never
    double-count the same directional bet.
    """
    if not isinstance(normalized_signals, Mapping):
        raise ValueError("normalized_signals must be a mapping")
    if _has_forbidden_keys(normalized_signals):
        raise ValueError("forbidden key in normalized_signals")
    tol = _parse_decimal_strict(collinear_tol, "collinear_tol", positive=True)
    if tol >= _ONE:
        raise ValueError("collinear_tol must be < 1")
    if type(unit_variance) is not bool:
        raise ValueError("unit_variance must be a bool")

    with localcontext(_CALC_CONTEXT):
        clean: dict[str, dict[str, Decimal]] = {}
        asset_set: set[str] = set()
        for raw_sig, raw_vec in normalized_signals.items():
            try:
                sig = _validate_ident(raw_sig, "signal_name")
            except _Reject as exc:
                raise ValueError(f"signal_name: {exc.reason}") from None
            if not isinstance(raw_vec, Mapping):
                raise ValueError(f"signal vector for {sig} must be a mapping")
            vec: dict[str, Decimal] = {}
            for raw_asset, raw_val in raw_vec.items():
                try:
                    asset = _validate_ident(raw_asset, "asset")
                    val = _parse_decimal(raw_val, "score")
                except _Reject as exc:
                    raise ValueError(f"{exc.field}: {exc.reason}") from None
                vec[asset] = val
                asset_set.add(asset)
            clean[sig] = vec

        assets = sorted(asset_set)
        n = len(assets)
        ordered = _ordered_signal_names(clean.keys(), priority_order)

        raw_vectors: dict[str, list[Decimal]] = {
            sig: [clean[sig].get(a, _ZERO) for a in assets]
            for sig in ordered
        }
        pairs_before, max_before = _pairwise_correlations(ordered, raw_vectors)

        basis: list[list[Decimal]] = []
        basis_norm_sq: list[Decimal] = []
        exact_orth: dict[str, list[Decimal]] = {}
        variance_retained: dict[str, Decimal] = {}
        eliminated: list[str] = []
        tol_sq = tol * tol

        for sig in ordered:
            vec = raw_vectors[sig]
            if n < 2:
                exact_orth[sig] = [_ZERO] * n
                variance_retained[sig] = _q(_ZERO, _SCORE_QUANT)
                eliminated.append(sig)
                continue
            mean_v = sum(vec, _ZERO) / Decimal(n)
            centered = [x - mean_v for x in vec]
            orig_norm_sq = sum((x * x for x in centered), _ZERO)
            if orig_norm_sq <= _ZERO:
                exact_orth[sig] = [_ZERO] * n
                variance_retained[sig] = _q(_ZERO, _SCORE_QUANT)
                eliminated.append(sig)
                continue

            w = list(centered)
            # Two passes of Modified Gram-Schmidt + re-centering guarantee ~55 digits of exact orthogonality.
            for _ in range(2):
                for b, b_sq in zip(basis, basis_norm_sq):
                    dot = sum((wi * bi for wi, bi in zip(w, b)), _ZERO)
                    coeff = dot / b_sq
                    w = [wi - coeff * bi for wi, bi in zip(w, b)]
                mean_w = sum(w, _ZERO) / Decimal(n)
                w = [wi - mean_w for wi in w]

            res_norm_sq = sum((wi * wi for wi in w), _ZERO)
            if res_norm_sq <= tol_sq * orig_norm_sq:
                exact_orth[sig] = [_ZERO] * n
                variance_retained[sig] = _q(_ZERO, _SCORE_QUANT)
                eliminated.append(sig)
                continue

            retained = min(_ONE, res_norm_sq / orig_norm_sq)
            variance_retained[sig] = _q(retained, _SCORE_QUANT)
            if unit_variance:
                scale = (Decimal(n) / res_norm_sq).sqrt()
                w = [wi * scale for wi in w]
                res_norm_sq = sum((wi * wi for wi in w), _ZERO)
            basis.append(w)
            basis_norm_sq.append(res_norm_sq)
            exact_orth[sig] = w

        pairs_after, max_after = _pairwise_correlations(ordered, exact_orth)
        orth_quantized = {
            sig: {a: _q(val, _SCORE_QUANT) for a, val in zip(assets, exact_orth[sig])}
            for sig in ordered
        }
        return {
            "priority_order": ordered,
            "assets": assets,
            "orthogonal_signals": orth_quantized,
            "_exact_orthogonal_vectors": exact_orth,
            "variance_retained": variance_retained,
            "eliminated_signals": eliminated,
            "pairwise_corr_before": pairs_before,
            "pairwise_corr_after": pairs_after,
            "max_abs_corr_before": max_before,
            "max_abs_corr_after": max_after,
        }


def _parse_observation(raw: object, now_ms: int, max_age_ms: int) -> tuple[str, str, Decimal, Decimal, int]:
    if isinstance(raw, SignalObservation):
        sig_raw, asset_raw, score_raw, conf_raw, ts_raw = (
            raw.signal_name, raw.asset, raw.raw_score, raw.confidence, raw.ts_ms,
        )
    elif isinstance(raw, Mapping):
        if _has_forbidden_keys(raw):
            raise _Reject("forbidden_key", "observation")
        unknown = set(raw.keys()) - _OBS_FIELDS
        missing = _OBS_FIELDS - set(raw.keys())
        if unknown or missing:
            raise _Reject("malformed_observation", "observation")
        sig_raw = raw["signal_name"]
        asset_raw = raw["asset"]
        score_raw = raw["raw_score"]
        conf_raw = raw["confidence"]
        ts_raw = raw["ts_ms"]
    else:
        raise _Reject("malformed_observation", "observation")

    sig = _validate_ident(sig_raw, "signal_name")
    asset = _validate_ident(asset_raw, "asset")
    ts = _parse_clock(ts_raw, "ts_ms")
    if ts > now_ms:
        raise _Reject("future_signal", "ts_ms")
    if now_ms - ts > max_age_ms:
        raise _Reject("stale_signal", "ts_ms")
    score = _parse_decimal(score_raw, "raw_score")
    conf = _parse_decimal(conf_raw, "confidence", nonnegative=True)
    if conf > _ONE:
        raise _Reject("confidence_out_of_range", "confidence")
    return sig, asset, score, conf, ts


def _obs_label(raw: object) -> tuple[str | None, str | None]:
    if isinstance(raw, SignalObservation):
        s, a = raw.signal_name, raw.asset
    elif isinstance(raw, Mapping):
        s, a = raw.get("signal_name"), raw.get("asset")
    else:
        return None, None
    sig = s.strip() if isinstance(s, str) and _IDENT_RE.fullmatch(_mask_address(s.strip())) and not _LONG_HEX_RE.search(s) else None
    asset = a.strip() if isinstance(a, str) and _IDENT_RE.fullmatch(_mask_address(a.strip())) and not _LONG_HEX_RE.search(a) else None
    return (_mask_address(sig) if sig else None, _mask_address(asset) if asset else None)


def combine_alpha_signals(
    observations: Iterable[SignalObservation | Mapping],
    now_ms: int,
    *,
    signal_weights: Mapping[str, Decimal | int | float | str] | None = None,
    priority_order: Sequence[str] | None = None,
    cfg: AlphaCombinerConfig | Mapping | None = None,
) -> dict:
    """Strictly causal cross-sectional normalization, Gram-Schmidt orthogonalization & alpha blend."""
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)

    with localcontext(_CALC_CONTEXT):
        validated_weights: dict[str, Decimal] | None = None
        if signal_weights is not None:
            if not isinstance(signal_weights, Mapping) or _has_forbidden_keys(signal_weights):
                raise ValueError("invalid signal_weights")
            validated_weights = {}
            for raw_k, raw_v in signal_weights.items():
                try:
                    sig_k = _validate_ident(raw_k, "signal_name")
                except _Reject as exc:
                    raise ValueError(f"signal_weights key: {exc.reason}") from None
                validated_weights[sig_k] = _parse_decimal_strict(raw_v, f"signal_weights[{sig_k}]", nonnegative=True)

        rejections: list[dict] = []
        # Deduplicate per (signal_name, asset): keep newest ts_ms <= now_ms; conflict at same ts_ms fails closed.
        latest_by_pair: dict[tuple[str, str], tuple[int, Decimal, Decimal, bool]] = {}
        if observations is None:
            obs_iter: Iterable = ()
        elif isinstance(observations, (str, bytes, Mapping)):
            raise ValueError("observations must be an iterable of SignalObservation or mapping records")
        else:
            obs_iter = observations

        for raw in obs_iter:
            try:
                sig, asset, score, conf, ts = _parse_observation(raw, now_ms, config.max_signal_age_ms)
            except _Reject as exc:
                sig_lbl, asset_lbl = _obs_label(raw)
                row = {"kind": "signal", "reason": exc.reason}
                if exc.field:
                    row["field"] = exc.field
                if sig_lbl is not None and exc.reason != "forbidden_key":
                    row["signal_name"] = sig_lbl
                if asset_lbl is not None and exc.reason != "forbidden_key":
                    row["asset"] = asset_lbl
                rejections.append(row)
                continue

            key = (sig, asset)
            existing = latest_by_pair.get(key)
            if existing is None or ts > existing[0]:
                latest_by_pair[key] = (ts, score, conf, False)
            elif ts == existing[0]:
                if score != existing[1] or conf != existing[2]:
                    latest_by_pair[key] = (ts, existing[1], existing[2], True)

        # Collect accepted observations grouped by signal family.
        by_signal: dict[str, dict[str, tuple[Decimal, Decimal]]] = {}
        all_assets: set[str] = set()
        for (sig, asset), (_ts, score, conf, conflicted) in sorted(latest_by_pair.items()):
            if conflicted:
                rejections.append({
                    "kind": "signal",
                    "signal_name": sig,
                    "asset": asset,
                    "reason": "duplicate_conflicting_signal",
                })
                continue
            by_signal.setdefault(sig, {})[asset] = (score, conf)
            all_assets.add(asset)

        # Cross-sectional winsorize & z-score within each signal family at current now_ms ONLY.
        normalized: dict[str, dict[str, Decimal]] = {}
        winsor = config.winsor_z
        for sig, asset_map in sorted(by_signal.items()):
            obs_assets = sorted(asset_map.keys())
            m = len(obs_assets)
            if m < 2:
                normalized[sig] = {a: _ZERO for a in obs_assets}
                continue
            scores = [asset_map[a][0] for a in obs_assets]
            mean_s = sum(scores, _ZERO) / Decimal(m)
            var_s = sum(((x - mean_s) * (x - mean_s) for x in scores), _ZERO) / Decimal(m)
            if var_s <= _ZERO:
                normalized[sig] = {a: _ZERO for a in obs_assets}
                continue
            std_s = var_s.sqrt()
            vec: dict[str, Decimal] = {}
            for a in obs_assets:
                raw_val, conf = asset_map[a]
                z = (raw_val - mean_s) / std_s
                if z > winsor:
                    z = winsor
                elif z < -winsor:
                    z = -winsor
                vec[a] = z * conf
            normalized[sig] = vec

        ortho = orthogonalize_signals(
            normalized,
            priority_order=priority_order,
            collinear_tol=config.collinear_tol,
            unit_variance=config.unit_variance_after_ortho,
        )
        ordered = ortho["priority_order"]
        assets = ortho["assets"]
        exact_orth = ortho["_exact_orthogonal_vectors"]
        eliminated_set = set(ortho["eliminated_signals"])

        raw_weights: dict[str, Decimal] = {}
        for sig in ordered:
            if validated_weights is None:
                raw_weights[sig] = _ONE
            else:
                raw_weights[sig] = validated_weights.get(sig, _ZERO)

        surviving = [s for s in ordered if s not in eliminated_set and raw_weights[s] > _ZERO]
        total_w = sum((raw_weights[s] for s in surviving), _ZERO)
        effective_weights: dict[str, Decimal] = {}
        for sig in ordered:
            if sig in surviving and total_w > _ZERO:
                effective_weights[sig] = _q(raw_weights[sig] / total_w, _SCORE_QUANT)
            else:
                effective_weights[sig] = _q(_ZERO, _SCORE_QUANT)

        combined_scores: dict[str, Decimal] = {}
        for idx, asset in enumerate(assets):
            if total_w > _ZERO:
                score_val = sum(
                    ((raw_weights[s] / total_w) * exact_orth[s][idx] for s in surviving),
                    _ZERO,
                )
            else:
                score_val = _ZERO
            combined_scores[asset] = _q(score_val, _SCORE_QUANT)

        orthogonality = {
            "priority_order": ordered,
            "max_abs_corr_before": ortho["max_abs_corr_before"],
            "max_abs_corr_after": ortho["max_abs_corr_after"],
            "variance_retained": ortho["variance_retained"],
            "eliminated_signals": ortho["eliminated_signals"],
            "pairwise_corr_before": ortho["pairwise_corr_before"],
            "pairwise_corr_after": ortho["pairwise_corr_after"],
            "raw_signal_weights": {s: _q(raw_weights[s], _SCORE_QUANT) for s in ordered},
            "effective_signal_weights": effective_weights,
        }

        return {
            "assets": assets,
            "normalized_signals": {
                s: {a: _q(v, _SCORE_QUANT) for a, v in sorted(vec.items())}
                for s, vec in sorted(normalized.items())
            },
            "orthogonal_signals": ortho["orthogonal_signals"],
            "combined_scores": combined_scores,
            "orthogonality": orthogonality,
            "rejections": _sort_rejections(rejections),
        }


# --------------------------------------------------------------------------- Component 2: DEFCON-Throttled Allocator


def _project_hard_limits(
    weights: dict[str, Decimal],
    current: dict[str, Decimal],
    invalid_assets: set[str],
    c_asset: Decimal,
    c_gross: Decimal,
    c_net: Decimal,
    *,
    reduce_only: bool,
) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for asset, w in weights.items():
        if asset in invalid_assets:
            out[asset] = _ZERO
            continue
        val = w
        if reduce_only:
            cur = current.get(asset, _ZERO)
            if cur == _ZERO:
                val = _ZERO
            elif (val > _ZERO and cur < _ZERO) or (val < _ZERO and cur > _ZERO):
                val = _ZERO
            elif val.copy_abs() > cur.copy_abs():
                val = cur
        if val > c_asset:
            val = c_asset
        elif val < -c_asset:
            val = -c_asset
        out[asset] = _ZERO if val == _ZERO else val

    # Enforce |sum(w_i)| <= c_net by scaling ONLY the dominant side toward zero.
    # This never flips signs, never increases any |w_i|, and preserves reduce_only + c_asset.
    long_sum = sum((w for w in out.values() if w > _ZERO), _ZERO)
    short_sum = sum((-w for w in out.values() if w < _ZERO), _ZERO)
    net = long_sum - short_sum
    if net > c_net and long_sum > _ZERO:
        factor = max(_ZERO, (short_sum + c_net) / long_sum)
        for asset in out:
            if out[asset] > _ZERO:
                out[asset] = out[asset] * factor
    elif net < -c_net and short_sum > _ZERO:
        factor = max(_ZERO, (long_sum + c_net) / short_sum)
        for asset in out:
            if out[asset] < _ZERO:
                out[asset] = out[asset] * factor

    # Enforce sum(|w_i|) <= c_gross uniformly. Preserves |w_i| <= c_asset, |net| <= c_net, and reduce_only.
    gross = sum((w.copy_abs() for w in out.values()), _ZERO)
    if gross > c_gross and gross > _ZERO:
        scale = c_gross / gross
        for asset in out:
            out[asset] = out[asset] * scale

    return out


def _quantize_and_repair_net(
    weights: dict[str, Decimal],
    held_assets: set[str],
    c_net: Decimal,
) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for asset, w in weights.items():
        if asset in held_assets:
            out[asset] = _ZERO if w == _ZERO else w
        else:
            out[asset] = _q(w, _WEIGHT_QUANT, rounding=ROUND_DOWN)

    net = sum(out.values(), _ZERO)
    if net.copy_abs() <= c_net:
        return out

    # Quantization toward zero can rarely leave a few 1e-6 of net excess if both sides rounded differently.
    # Trim strictly from the dominant side toward zero in deterministic largest-magnitude order.
    excess = net.copy_abs() - c_net
    if net > _ZERO:
        candidates = sorted((a for a, w in out.items() if w > _ZERO), key=lambda a: (-out[a], a))
        for asset in candidates:
            if excess <= _ZERO:
                break
            cur = out[asset]
            trim = min(cur, excess)
            new_w = _q(cur - trim, _WEIGHT_QUANT, rounding=ROUND_DOWN)
            removed = cur - new_w
            out[asset] = new_w
            excess -= removed
    else:
        candidates = sorted((a for a, w in out.items() if w < _ZERO), key=lambda a: (out[a], a))
        for asset in candidates:
            if excess <= _ZERO:
                break
            cur_abs = -out[asset]
            trim = min(cur_abs, excess)
            new_abs = _q(cur_abs - trim, _WEIGHT_QUANT, rounding=ROUND_DOWN)
            removed = cur_abs - new_abs
            out[asset] = -new_abs if new_abs > _ZERO else _ZERO.quantize(_WEIGHT_QUANT)
            excess -= removed
    return out


def allocate_target_weights(
    composite_scores: Mapping[str, Decimal | int | float | str],
    vol_by_asset: Mapping[str, Decimal | int | float | str],
    current_weights_by_asset: Mapping[str, Decimal | int | float | str] | None,
    defcon_level: str,
    cfg: AlphaCombinerConfig | Mapping | None = None,
) -> dict:
    """Turnover-penalized, risk-capped & DEFCON-throttled exact-Decimal portfolio allocator."""
    defcon = _check_defcon(defcon_level)
    config = _resolve_config(cfg)
    if not isinstance(composite_scores, Mapping) or _has_forbidden_keys(composite_scores):
        raise ValueError("invalid composite_scores")
    if not isinstance(vol_by_asset, Mapping) or _has_forbidden_keys(vol_by_asset):
        raise ValueError("invalid vol_by_asset")
    if current_weights_by_asset is not None and (
        not isinstance(current_weights_by_asset, Mapping) or _has_forbidden_keys(current_weights_by_asset)
    ):
        raise ValueError("invalid current_weights_by_asset")

    with localcontext(_CALC_CONTEXT):
        rejections: list[dict] = []
        current_weights: dict[str, Decimal] = {}
        for raw_a, raw_w in (current_weights_by_asset or {}).items():
            try:
                asset = _validate_ident(raw_a, "asset")
            except _Reject as exc:
                raise ValueError(f"current_weights asset: {exc.reason}") from None
            current_weights[asset] = _parse_decimal_strict(raw_w, f"current_weights[{asset}]")

        scores: dict[str, Decimal] = {}
        invalid_assets: set[str] = set()
        for raw_a, raw_s in composite_scores.items():
            try:
                asset = _validate_ident(raw_a, "asset")
            except _Reject as exc:
                rejections.append({"kind": "allocation", "field": "asset", "reason": exc.reason})
                continue
            try:
                scores[asset] = _parse_decimal(raw_s, "composite_score")
            except _Reject as exc:
                invalid_assets.add(asset)
                rejections.append({
                    "kind": "allocation", "asset": asset, "field": "composite_score", "reason": exc.reason,
                })

        vols: dict[str, Decimal] = {}
        for raw_a, raw_v in vol_by_asset.items():
            try:
                asset = _validate_ident(raw_a, "asset")
            except _Reject as exc:
                rejections.append({"kind": "allocation", "field": "asset", "reason": exc.reason})
                continue
            try:
                vols[asset] = _parse_decimal(raw_v, "vol_ann", positive=True)
            except _Reject as exc:
                invalid_assets.add(asset)
                rejections.append({
                    "kind": "allocation", "asset": asset, "field": "vol_ann", "reason": exc.reason,
                })

        assets = sorted(set(scores) | set(current_weights) | invalid_assets)
        for asset in assets:
            if asset not in invalid_assets and asset not in vols:
                # Missing volatility telemetry fails closed for that asset (no new risk; flatten existing).
                invalid_assets.add(asset)
                rejections.append({
                    "kind": "allocation", "asset": asset, "field": "vol_ann", "reason": "missing_volatility",
                })

        mult = DEFCON_GROSS_MULTIPLIERS[defcon]
        c_gross = _q(config.max_gross_leverage * mult, _WEIGHT_QUANT, rounding=ROUND_DOWN)
        c_asset = _q(config.max_asset_weight * mult, _WEIGHT_QUANT, rounding=ROUND_DOWN)
        c_net = _q(config.max_abs_net_weight * mult, _WEIGHT_QUANT, rounding=ROUND_DOWN)
        flatten_enforced = defcon == "DEFCON_1_EMERGENCY"
        reduce_only = defcon in ("DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY")

        if flatten_enforced:
            target_weights = {a: _ZERO.quantize(_WEIGHT_QUANT) for a in assets}
            deadband_suppressed = 0
        else:
            # 1. Inverse-vol risk-adjusted alpha scores.
            raw_risk_adj: dict[str, Decimal] = {}
            for asset in assets:
                if asset in invalid_assets:
                    raw_risk_adj[asset] = _ZERO
                else:
                    raw_risk_adj[asset] = scores.get(asset, _ZERO) / vols[asset]

            sum_abs_r = sum((v.copy_abs() for v in raw_risk_adj.values()), _ZERO)
            max_abs_r = max((v.copy_abs() for v in raw_risk_adj.values()), default=_ZERO)

            if sum_abs_r > _ZERO and max_abs_r > _ZERO and c_asset > _ZERO and c_gross > _ZERO:
                lam = min(c_asset / max_abs_r, c_gross / sum_abs_r)
                frictionless = {a: raw_risk_adj[a] * lam for a in assets}
            else:
                frictionless = {a: _ZERO for a in assets}

            # 2. Convex L1 turnover penalty (soft-thresholding around current_weights).
            tau = config.turnover_penalty_bp * _BP
            penalized: dict[str, Decimal] = {}
            for asset in assets:
                if asset in invalid_assets:
                    penalized[asset] = _ZERO
                    continue
                cur = current_weights.get(asset, _ZERO)
                diff = frictionless[asset] - cur
                if diff.copy_abs() <= tau:
                    penalized[asset] = cur
                elif diff > _ZERO:
                    penalized[asset] = cur + (diff - tau)
                else:
                    penalized[asset] = cur + (diff + tau)

            # 3. Exact projection onto hard risk polytope (never violates caps or reduce-only).
            projected = _project_hard_limits(
                penalized, current_weights, invalid_assets, c_asset, c_gross, c_net, reduce_only=reduce_only,
            )

            # 4. Deadband suppression for tiny churn (ONLY when keeping current weight remains strictly feasible!).
            deadband = config.min_rebalance_delta
            tentative: dict[str, Decimal] = {}
            held_assets: set[str] = set()
            for asset in assets:
                cur = current_weights.get(asset, _ZERO)
                proj = projected[asset]
                can_hold = (
                    deadband > _ZERO
                    and asset not in invalid_assets
                    and cur.copy_abs() <= c_asset
                    and (proj - cur).copy_abs() < deadband
                )
                if can_hold:
                    tentative[asset] = cur
                    held_assets.add(asset)
                else:
                    tentative[asset] = proj

            tent_gross = sum((w.copy_abs() for w in tentative.values()), _ZERO)
            tent_net = sum(tentative.values(), _ZERO).copy_abs()
            if held_assets and tent_gross <= c_gross and tent_net <= c_net:
                chosen = tentative
            else:
                chosen = projected
                held_assets = set()

            # 5. Quantize non-held targets toward zero and guarantee exact |net| <= c_net.
            target_weights = _quantize_and_repair_net(chosen, held_assets, c_net)
            deadband_suppressed = sum(
                1 for a in held_assets if target_weights[a] == current_weights.get(a, _ZERO)
            )

        delta_weights = {
            a: _q(target_weights[a] - current_weights.get(a, _ZERO), _WEIGHT_QUANT)
            for a in assets
        }
        long_exp = sum((w for w in target_weights.values() if w > _ZERO), _ZERO)
        short_exp = sum((-w for w in target_weights.values() if w < _ZERO), _ZERO)
        gross_lev = long_exp + short_exp
        net_exp = long_exp - short_exp
        two_way_to = sum((d.copy_abs() for d in delta_weights.values()), _ZERO)
        one_way_to = two_way_to * _HALF
        est_cost_bp = two_way_to * config.turnover_penalty_bp
        active_count = sum(1 for w in target_weights.values() if w != _ZERO)

        metrics = {
            "gross_leverage": _q(gross_lev, _WEIGHT_QUANT),
            "net_exposure": _q(net_exp, _WEIGHT_QUANT),
            "long_exposure": _q(long_exp, _WEIGHT_QUANT),
            "short_exposure": _q(short_exp, _WEIGHT_QUANT),
            "one_way_turnover": _q(one_way_to, _WEIGHT_QUANT),
            "two_way_turnover": _q(two_way_to, _WEIGHT_QUANT),
            "estimated_turnover_cost_bp": _q(est_cost_bp, _WEIGHT_QUANT),
            "active_asset_count": active_count,
            "deadband_suppressed_count": deadband_suppressed,
            "defcon_multiplier": mult,
            "effective_max_gross": c_gross,
            "effective_max_asset_weight": c_asset,
            "effective_max_abs_net": c_net,
            "reduce_only_enforced": reduce_only,
            "flatten_enforced": flatten_enforced,
        }
        return {
            "defcon_level": defcon,
            "target_weights": target_weights,
            "delta_weights": delta_weights,
            "portfolio_metrics": metrics,
            "rejections": _sort_rejections(rejections),
        }


# --------------------------------------------------------------------------- Component 3: Causal Rolling IC Attribution


def compute_causal_ic(
    signal_history: Sequence[Mapping],
    forward_return_history: Sequence[Mapping],
    *,
    now_ms: int | None = None,
    window: int | None = None,
    min_assets: int = 3,
) -> dict:
    """Compute strictly causal Spearman rank IC & Pearson IC over realized closed-bar pairs (t-1 -> t).

    `signal_history` rows: `{"ts_ms": int, "signals": {signal_name: {asset: score}}}`.
    `forward_return_history` rows: either
      - explicit `{"signal_ts_ms": t_prev, "realized_ts_ms": t_curr, "returns": {asset: ret}}`
        (strictly requires `signal_ts_ms < realized_ts_ms` and `realized_ts_ms <= now_ms`), OR
      - closed-bar `{"ts_ms": t_curr, "returns": {asset: ret}}`, paired strictly with the
        immediately preceding signal bar `t_prev < t_curr` (never same-bar!).
    """
    if now_ms is not None:
        now_ms = _check_now_ms(now_ms)
    if isinstance(min_assets, bool) or not isinstance(min_assets, int) or min_assets < 2:
        raise ValueError("min_assets must be an integer >= 2")
    if window is not None and (isinstance(window, bool) or not isinstance(window, int) or window < 1):
        raise ValueError("window must be None or an integer >= 1")
    if isinstance(signal_history, (str, bytes, Mapping)) or isinstance(forward_return_history, (str, bytes, Mapping)):
        raise ValueError("signal_history and forward_return_history must be sequences")

    with localcontext(_CALC_CONTEXT):
        rejections: list[dict] = []
        sig_by_ts: dict[int, dict[str, dict[str, Decimal]]] = {}
        conflicted_sig_ts: set[int] = set()

        for raw in signal_history:
            if not isinstance(raw, Mapping):
                rejections.append({"kind": "ic_signal", "reason": "malformed_row"})
                continue
            if _has_forbidden_keys(raw):
                rejections.append({"kind": "ic_signal", "reason": "forbidden_key"})
                continue
            try:
                ts = _parse_clock(raw.get("ts_ms"), "ts_ms")
            except _Reject as exc:
                rejections.append({"kind": "ic_signal", "field": "ts_ms", "reason": exc.reason})
                continue
            if now_ms is not None and ts > now_ms:
                rejections.append({"kind": "ic_signal", "ts_ms": ts, "reason": "future_signal_bar"})
                continue
            raw_signals = raw.get("signals")
            if not isinstance(raw_signals, Mapping):
                rejections.append({"kind": "ic_signal", "ts_ms": ts, "reason": "malformed_signals"})
                continue
            parsed_sigs: dict[str, dict[str, Decimal]] = {}
            for raw_sname, raw_amap in raw_signals.items():
                try:
                    sname = _validate_ident(raw_sname, "signal_name")
                except _Reject as exc:
                    rejections.append({"kind": "ic_signal", "ts_ms": ts, "field": "signal_name", "reason": exc.reason})
                    continue
                if not isinstance(raw_amap, Mapping):
                    rejections.append({"kind": "ic_signal", "ts_ms": ts, "signal_name": sname, "reason": "malformed_scores"})
                    continue
                clean_scores: dict[str, Decimal] = {}
                for raw_a, raw_val in raw_amap.items():
                    try:
                        asset = _validate_ident(raw_a, "asset")
                        val = _parse_decimal(raw_val, "score")
                    except _Reject as exc:
                        rejections.append({
                            "kind": "ic_signal", "ts_ms": ts, "signal_name": sname,
                            "field": exc.field, "reason": exc.reason,
                        })
                        continue
                    clean_scores[asset] = val
                parsed_sigs[sname] = clean_scores
            if ts in sig_by_ts:
                if sig_by_ts[ts] != parsed_sigs:
                    conflicted_sig_ts.add(ts)
                    rejections.append({"kind": "ic_signal", "ts_ms": ts, "reason": "duplicate_conflicting_bar"})
            else:
                sig_by_ts[ts] = parsed_sigs

        for ts in conflicted_sig_ts:
            sig_by_ts.pop(ts, None)
        sorted_sig_ts = sorted(sig_by_ts.keys())

        # Parse realized return bars strictly as closed-bar pairs (signal_ts < realized_ts <= now_ms).
        paired_returns: dict[tuple[int, int], dict[str, Decimal]] = {}
        conflicted_ret_pairs: set[tuple[int, int]] = set()
        for raw in forward_return_history:
            if not isinstance(raw, Mapping):
                rejections.append({"kind": "ic_return", "reason": "malformed_row"})
                continue
            if _has_forbidden_keys(raw):
                rejections.append({"kind": "ic_return", "reason": "forbidden_key"})
                continue
            explicit = "signal_ts_ms" in raw or "realized_ts_ms" in raw
            try:
                if explicit:
                    sig_ts = _parse_clock(raw.get("signal_ts_ms"), "signal_ts_ms")
                    real_ts = _parse_clock(raw.get("realized_ts_ms"), "realized_ts_ms")
                else:
                    real_ts = _parse_clock(raw.get("ts_ms"), "ts_ms")
                    prev_candidates = [t for t in sorted_sig_ts if t < real_ts]
                    if not prev_candidates:
                        continue
                    sig_ts = prev_candidates[-1]
            except _Reject as exc:
                rejections.append({"kind": "ic_return", "field": exc.field, "reason": exc.reason})
                continue

            if real_ts <= sig_ts:
                rejections.append({
                    "kind": "ic_return", "signal_ts_ms": sig_ts, "realized_ts_ms": real_ts,
                    "reason": "non_causal_return_pair",
                })
                continue
            if now_ms is not None and real_ts > now_ms:
                rejections.append({
                    "kind": "ic_return", "signal_ts_ms": sig_ts, "realized_ts_ms": real_ts,
                    "reason": "unrealized_future_return",
                })
                continue
            if sig_ts not in sig_by_ts:
                continue

            raw_rets = raw.get("returns")
            if not isinstance(raw_rets, Mapping):
                rejections.append({"kind": "ic_return", "realized_ts_ms": real_ts, "reason": "malformed_returns"})
                continue
            clean_rets: dict[str, Decimal] = {}
            for raw_a, raw_r in raw_rets.items():
                try:
                    asset = _validate_ident(raw_a, "asset")
                    val = _parse_decimal(raw_r, "return")
                except _Reject as exc:
                    rejections.append({
                        "kind": "ic_return", "realized_ts_ms": real_ts,
                        "field": exc.field, "reason": exc.reason,
                    })
                    continue
                clean_rets[asset] = val

            pair_key = (sig_ts, real_ts)
            if pair_key in paired_returns:
                if paired_returns[pair_key] != clean_rets:
                    conflicted_ret_pairs.add(pair_key)
                    rejections.append({
                        "kind": "ic_return", "signal_ts_ms": sig_ts, "realized_ts_ms": real_ts,
                        "reason": "duplicate_conflicting_return",
                    })
            else:
                paired_returns[pair_key] = clean_rets

        for pair_key in conflicted_ret_pairs:
            paired_returns.pop(pair_key, None)

        ordered_pairs = sorted(paired_returns.keys(), key=lambda pair: (pair[1], pair[0]))
        if window is not None and len(ordered_pairs) > window:
            ordered_pairs = ordered_pairs[-window:]

        all_signal_names = sorted({sname for bar in sig_by_ts.values() for sname in bar.keys()})
        by_signal: dict[str, dict] = {}
        pos_ic_map: dict[str, Decimal] = {}

        for sname in all_signal_names:
            pearson_list: list[Decimal] = []
            spearman_list: list[Decimal] = []
            latest_ts: int | None = None
            for sig_ts, real_ts in ordered_pairs:
                s_scores = sig_by_ts[sig_ts].get(sname)
                if not s_scores:
                    continue
                rets = paired_returns[(sig_ts, real_ts)]
                common = sorted(set(s_scores) & set(rets))
                if len(common) < min_assets:
                    continue
                xs = [s_scores[a] for a in common]
                ys = [rets[a] for a in common]
                pearson_list.append(_pearson_corr(xs, ys))
                spearman_list.append(_spearman_corr(xs, ys))
                latest_ts = real_ts

            k = len(spearman_list)
            if k == 0:
                mean_p = mean_s = std_s = ir_s = hit = _ZERO
            else:
                dk = Decimal(k)
                mean_p = sum(pearson_list, _ZERO) / dk
                mean_s = sum(spearman_list, _ZERO) / dk
                if k >= 2:
                    var_s = sum(((x - mean_s) * (x - mean_s) for x in spearman_list), _ZERO) / Decimal(k - 1)
                    std_s = var_s.sqrt() if var_s > _ZERO else _ZERO
                    if std_s <= Decimal("1e-24"):
                        std_s = _ZERO
                        ir_s = _ZERO
                    else:
                        ir_s = mean_s / std_s
                else:
                    std_s = _ZERO
                    ir_s = _ZERO
                hit = Decimal(sum(1 for x in spearman_list if x > _ZERO)) / dk

            pos_ic_map[sname] = mean_s if mean_s > _ZERO else _ZERO
            by_signal[sname] = {
                "periods_evaluated": k,
                "latest_realized_ts_ms": latest_ts,
                "mean_pearson_ic": _q(mean_p, _SCORE_QUANT),
                "mean_spearman_ic": _q(mean_s, _SCORE_QUANT),
                "ic_std_spearman": _q(std_s, _SCORE_QUANT),
                "ic_ir_spearman": _q(ir_s, _SCORE_QUANT),
                "hit_rate": _q(hit, _SCORE_QUANT),
            }

        total_pos = sum(pos_ic_map.values(), _ZERO)
        suggested_weights = {
            s: _q((pos_ic_map[s] / total_pos) if total_pos > _ZERO else _ZERO, _SCORE_QUANT)
            for s in all_signal_names
        }
        for s in all_signal_names:
            by_signal[s]["recommended_causal_weight"] = suggested_weights[s]

        return {
            "pairs_considered": len(ordered_pairs),
            "by_signal": by_signal,
            "suggested_signal_weights": suggested_weights,
            "rejections": _sort_rejections(rejections),
        }


# --------------------------------------------------------------------------- Snapshot & Verification


def _serialize_decimal_map(mapping: Mapping[str, Decimal], places: int) -> dict[str, str]:
    return {k: _fmt(v, places) for k, v in sorted(mapping.items())}


def _serialize_ic(ic: dict) -> dict:
    return {
        "pairs_considered": ic["pairs_considered"],
        "by_signal": {
            s: {
                "periods_evaluated": row["periods_evaluated"],
                "latest_realized_ts_ms": row["latest_realized_ts_ms"],
                "mean_pearson_ic": _fmt(row["mean_pearson_ic"], _SCORE_PLACES),
                "mean_spearman_ic": _fmt(row["mean_spearman_ic"], _SCORE_PLACES),
                "ic_std_spearman": _fmt(row["ic_std_spearman"], _SCORE_PLACES),
                "ic_ir_spearman": _fmt(row["ic_ir_spearman"], _SCORE_PLACES),
                "hit_rate": _fmt(row["hit_rate"], _SCORE_PLACES),
                "recommended_causal_weight": _fmt(row["recommended_causal_weight"], _SCORE_PLACES),
            }
            for s, row in sorted(ic["by_signal"].items())
        },
        "suggested_signal_weights": _serialize_decimal_map(ic["suggested_signal_weights"], _SCORE_PLACES),
    }


def build_alpha_combiner_snapshot(
    signals: Iterable[SignalObservation | Mapping],
    vol_by_asset: Mapping[str, Decimal | int | float | str],
    current_weights: Mapping[str, Decimal | int | float | str] | None,
    defcon_level: str,
    now_ms: int,
    cfg: AlphaCombinerConfig | Mapping | None = None,
    *,
    signal_weights: Mapping[str, Decimal | int | float | str] | None = None,
    priority_order: Sequence[str] | None = None,
    signal_history: Sequence[Mapping] | None = None,
    forward_return_history: Sequence[Mapping] | None = None,
) -> dict:
    """Build canonical, tamper-evident `apex.alpha_combiner.v1` JSON snapshot."""
    now_ms = _check_now_ms(now_ms)
    defcon = _check_defcon(defcon_level)
    config = _resolve_config(cfg)

    with localcontext(_CALC_CONTEXT):
        ic_raw = None
        ic_rejections: list[dict] = []
        if signal_history is not None and forward_return_history is not None:
            ic_raw = compute_causal_ic(
                signal_history,
                forward_return_history,
                now_ms=now_ms,
                window=config.ic_window,
                min_assets=config.ic_min_assets,
            )
            ic_rejections = ic_raw["rejections"]

        active_signal_weights = signal_weights
        if active_signal_weights is None and config.use_causal_ic_weights and ic_raw is not None:
            if any(w > _ZERO for w in ic_raw["suggested_signal_weights"].values()):
                active_signal_weights = ic_raw["suggested_signal_weights"]

        combined = combine_alpha_signals(
            signals,
            now_ms,
            signal_weights=active_signal_weights,
            priority_order=priority_order,
            cfg=config,
        )
        allocated = allocate_target_weights(
            combined["combined_scores"],
            vol_by_asset,
            current_weights,
            defcon,
            cfg=config,
        )

        ortho = combined["orthogonality"]
        pm = allocated["portfolio_metrics"]
        all_rejections = _sort_rejections(combined["rejections"] + allocated["rejections"] + ic_rejections)

        body = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms,
            "defcon_level": defcon,
            "config": config.to_json(),
            "combined_scores": _serialize_decimal_map(combined["combined_scores"], _SCORE_PLACES),
            "target_weights": _serialize_decimal_map(allocated["target_weights"], _WEIGHT_PLACES),
            "deltas": _serialize_decimal_map(allocated["delta_weights"], _WEIGHT_PLACES),
            "orthogonality": {
                "priority_order": list(ortho["priority_order"]),
                "max_abs_corr_before": _fmt(ortho["max_abs_corr_before"], _SCORE_PLACES),
                "max_abs_corr_after": _fmt(ortho["max_abs_corr_after"], _SCORE_PLACES),
                "variance_retained": _serialize_decimal_map(ortho["variance_retained"], _SCORE_PLACES),
                "eliminated_signals": list(ortho["eliminated_signals"]),
                "pairwise_corr_before": _serialize_decimal_map(ortho["pairwise_corr_before"], _SCORE_PLACES),
                "pairwise_corr_after": _serialize_decimal_map(ortho["pairwise_corr_after"], _SCORE_PLACES),
                "raw_signal_weights": _serialize_decimal_map(ortho["raw_signal_weights"], _SCORE_PLACES),
                "effective_signal_weights": _serialize_decimal_map(ortho["effective_signal_weights"], _SCORE_PLACES),
            },
            "portfolio_metrics": {
                "gross_leverage": _fmt(pm["gross_leverage"], _WEIGHT_PLACES),
                "net_exposure": _fmt(pm["net_exposure"], _WEIGHT_PLACES),
                "long_exposure": _fmt(pm["long_exposure"], _WEIGHT_PLACES),
                "short_exposure": _fmt(pm["short_exposure"], _WEIGHT_PLACES),
                "one_way_turnover": _fmt(pm["one_way_turnover"], _WEIGHT_PLACES),
                "two_way_turnover": _fmt(pm["two_way_turnover"], _WEIGHT_PLACES),
                "estimated_turnover_cost_bp": _fmt(pm["estimated_turnover_cost_bp"], _WEIGHT_PLACES),
                "active_asset_count": pm["active_asset_count"],
                "deadband_suppressed_count": pm["deadband_suppressed_count"],
                "defcon_multiplier": _fmt(pm["defcon_multiplier"], 2),
                "effective_max_gross": _fmt(pm["effective_max_gross"], _WEIGHT_PLACES),
                "effective_max_asset_weight": _fmt(pm["effective_max_asset_weight"], _WEIGHT_PLACES),
                "effective_max_abs_net": _fmt(pm["effective_max_abs_net"], _WEIGHT_PLACES),
                "reduce_only_enforced": pm["reduce_only_enforced"],
                "flatten_enforced": pm["flatten_enforced"],
            },
            "ic_attribution": None if ic_raw is None else _serialize_ic(ic_raw),
            "rejections": all_rejections,
        }
        return {**body, "snapshot_sha256": _digest(body)}


def verify_alpha_combiner_snapshot(doc: Mapping) -> bool:
    """Verify schema, paper-only flags, and constant-time SHA-256 digest of a snapshot."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    claimed = doc.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _HASH64_RE.fullmatch(claimed):
        return False
    try:
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        expected = _digest(body)
    except (TypeError, ValueError, RecursionError):
        return False
    return hmac.compare_digest(claimed, expected)


# --------------------------------------------------------------------------- Causality Replay Adapter


def combiner_digest_series(
    frames: Sequence[Mapping],
    cfg: AlphaCombinerConfig | Mapping | None = None,
) -> list[int]:
    """Causal per-frame digest series compatible with `apex.replay_harness.prove_causality`.

    Each frame is a mapping with keys `now_ms`, `signals`, `vol_by_asset`,
    `defcon_level`, and optional `current_weights`, `signal_weights`,
    `priority_order`, and `realized_returns` (closed-bar returns realized at
    `now_ms` over `(prev_now_ms -> now_ms)`). Output index `i` depends strictly
    on frames `[0, i]`; invalid or non-monotonic frames emit a deterministic
    rejection digest without mutating carried state.
    """
    config = _resolve_config(cfg)
    digests: list[int] = []
    last_now: int | None = None
    carried_weights: dict[str, Decimal] = {}
    sig_history: list[dict] = []
    ret_history: list[dict] = []

    for idx, frame in enumerate(frames):
        if not isinstance(frame, Mapping) or _has_forbidden_keys(frame):
            digests.append(int(_digest({"schema": SCHEMA, "reason": "malformed_frame", "idx": idx}), 16))
            continue
        try:
            now_ms = _check_now_ms(frame.get("now_ms"))
            if last_now is not None and now_ms <= last_now:
                digests.append(int(_digest({"schema": SCHEMA, "reason": "non_monotonic_frame", "idx": idx}), 16))
                continue
            defcon = _check_defcon(frame.get("defcon_level", "DEFCON_5_CALM"))
            curr_w = frame["current_weights"] if "current_weights" in frame else carried_weights
            raw_sigs = frame.get("signals", ())
            if isinstance(raw_sigs, (str, bytes, Mapping)):
                raise ValueError("signals must be an iterable")
            sigs = tuple(raw_sigs)

            if last_now is not None and "realized_returns" in frame and isinstance(frame["realized_returns"], Mapping):
                ret_history.append({
                    "signal_ts_ms": last_now,
                    "realized_ts_ms": now_ms,
                    "returns": frame["realized_returns"],
                })

            snap = build_alpha_combiner_snapshot(
                sigs,
                frame.get("vol_by_asset", {}),
                curr_w,
                defcon,
                now_ms,
                cfg=config,
                signal_weights=frame.get("signal_weights"),
                priority_order=frame.get("priority_order"),
                signal_history=sig_history if ret_history else None,
                forward_return_history=ret_history if ret_history else None,
            )
            # Record current frame's cross-sectional normalized signals for strictly future closed-bar IC only.
            comb_for_hist = combine_alpha_signals(
                sigs,
                now_ms,
                signal_weights=frame.get("signal_weights"),
                priority_order=frame.get("priority_order"),
                cfg=config,
            )
            sig_history.append({
                "ts_ms": now_ms,
                "signals": comb_for_hist["normalized_signals"],
            })
        except (ValueError, TypeError, KeyError):
            digests.append(int(_digest({"schema": SCHEMA, "reason": "invalid_frame", "idx": idx}), 16))
            continue

        last_now = now_ms
        carried_weights = {a: Decimal(w) for a, w in snap["target_weights"].items()}
        digests.append(int(snap["snapshot_sha256"], 16))

    return digests


# --------------------------------------------------------------------------- Offline Sample & Atomic CLI


SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z (fixed deterministic fixture)


def offline_sample_inputs(defcon_level: str = "DEFCON_5_CALM") -> dict:
    """Synthetic offline multi-vertical fixture: zero network, zero secrets."""
    _check_defcon(defcon_level)
    t = SAMPLE_NOW_MS - 60_000
    d = Decimal
    assets = ("BTC", "ETH", "SOL", "HYPE", "ARB", "AVAX", "DOGE", "SUI")

    # 7 APEX verticals with realistic partial correlation (e.g. smart_money_flow correlated with trend_momentum)
    raw_matrix: dict[str, tuple[str, ...]] = {
        "funding_carry": ("1.8", "0.9", "-1.4", "2.1", "-0.6", "-0.4", "-1.9", "0.5"),
        "hip3_dislocation": ("0.4", "1.5", "0.8", "1.1", "-1.2", "-0.9", "-0.3", "-1.4"),
        "vol_vrp": ("1.2", "0.6", "-0.5", "0.9", "0.3", "-1.1", "-1.6", "0.2"),
        "dealer_gex": ("0.7", "-0.8", "1.4", "0.5", "-0.4", "0.9", "-1.5", "-0.8"),
        "squeeze_asymmetry": ("-0.3", "0.5", "1.7", "1.3", "-1.5", "-0.8", "-1.1", "0.2"),
        "smart_money_flow": ("1.6", "0.8", "-1.1", "1.9", "-0.7", "-0.5", "-1.7", "0.4"),
        "trend_momentum": ("1.5", "0.7", "-1.0", "1.8", "-0.6", "-0.5", "-1.6", "0.3"),
    }
    signals = [
        SignalObservation(sig, asset, d(score), d("0.90"), t)
        for sig, vals in raw_matrix.items()
        for asset, score in zip(assets, vals)
    ]
    vol_by_asset = {
        "BTC": d("0.48"),
        "ETH": d("0.62"),
        "SOL": d("0.85"),
        "HYPE": d("0.92"),
        "ARB": d("0.95"),
        "AVAX": d("0.88"),
        "DOGE": d("1.10"),
        "SUI": d("0.98"),
    }
    current_weights = {
        "BTC": d("0.030000"),
        "ETH": d("0.015000"),
        "SOL": d("-0.010000"),
        "HYPE": d("0.025000"),
        "ARB": d("-0.012000"),
        "AVAX": d("-0.008000"),
        "DOGE": d("-0.020000"),
        "SUI": d("0.005000"),
    }
    t0 = SAMPLE_NOW_MS - 3 * 3_600_000
    t1 = SAMPLE_NOW_MS - 2 * 3_600_000
    t2 = SAMPLE_NOW_MS - 1 * 3_600_000
    signal_history = [
        {
            "ts_ms": t0,
            "signals": {
                "funding_carry": {"BTC": d("1.5"), "ETH": d("0.7"), "SOL": d("-1.2"), "HYPE": d("1.8"), "DOGE": d("-1.5")},
                "vol_vrp": {"BTC": d("1.0"), "ETH": d("0.5"), "SOL": d("-0.4"), "HYPE": d("0.8"), "DOGE": d("-1.2")},
            },
        },
        {
            "ts_ms": t1,
            "signals": {
                "funding_carry": {"BTC": d("1.2"), "ETH": d("0.8"), "SOL": d("-0.9"), "HYPE": d("1.6"), "DOGE": d("-1.4")},
                "vol_vrp": {"BTC": d("0.8"), "ETH": d("0.4"), "SOL": d("-0.6"), "HYPE": d("0.9"), "DOGE": d("-1.1")},
            },
        },
    ]
    forward_return_history = [
        {
            "signal_ts_ms": t0,
            "realized_ts_ms": t1,
            "returns": {"BTC": d("0.012"), "ETH": d("0.006"), "SOL": d("-0.009"), "HYPE": d("0.018"), "DOGE": d("-0.014")},
        },
        {
            "signal_ts_ms": t1,
            "realized_ts_ms": t2,
            "returns": {"BTC": d("0.009"), "ETH": d("0.004"), "SOL": d("-0.005"), "HYPE": d("0.015"), "DOGE": d("-0.011")},
        },
    ]
    return {
        "signals": signals,
        "vol_by_asset": vol_by_asset,
        "current_weights": current_weights,
        "defcon_level": defcon_level,
        "now_ms": SAMPLE_NOW_MS,
        "signal_history": signal_history,
        "forward_return_history": forward_return_history,
    }


def offline_sample_snapshot(
    cfg: AlphaCombinerConfig | Mapping | None = None,
    *,
    defcon_level: str = "DEFCON_5_CALM",
) -> dict:
    sample = offline_sample_inputs(defcon_level=defcon_level)
    return build_alpha_combiner_snapshot(
        sample["signals"],
        sample["vol_by_asset"],
        sample["current_weights"],
        sample["defcon_level"],
        sample["now_ms"],
        cfg=cfg,
        signal_history=sample["signal_history"],
        forward_return_history=sample["forward_return_history"],
    )


def write_atomic(path: Path | str, body: str) -> None:
    """Atomic durable file write: temp in target dir + flush + fsync + os.replace."""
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
        description="Paper-only causal multi-signal alpha combiner & DEFCON allocator (offline)."
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        help="Evaluate the deterministic offline synthetic fixture (zero network).",
    )
    parser.add_argument(
        "--defcon",
        default="DEFCON_5_CALM",
        choices=sorted(DEFCON_GROSS_MULTIPLIERS),
        help="DEFCON level for the offline sample evaluation.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Atomically write canonical JSON snapshot to this path.",
    )
    args = parser.parse_args(argv)
    if not args.offline_sample:
        parser.error("only --offline-sample is supported; this engine never touches the network")

    snapshot = offline_sample_snapshot(defcon_level=args.defcon)
    payload = canonical_json(snapshot)
    if args.out is not None:
        write_atomic(args.out, payload + "\n")
    print(payload)
    return 0


# ---------------------------------------------------------------------------
# Wave 30-C opt-in closed-family & IC-weighted turnover-penalized hook (100% backwards-compatible)
# ---------------------------------------------------------------------------


def combine_ic_weighted_alpha_with_family_gate(
    observations: Iterable[SignalObservation | Mapping],
    now_ms: int,
    *,
    closed_families: Iterable[str] = (),
    ic_attribution: Mapping[str, object] | None = None,
    signal_weights: Mapping[str, Decimal | int | float | str] | None = None,
    priority_order: Sequence[str] | None = None,
    min_ic_floor: Decimal | int | str = _ZERO,
    turnover_penalty_by_family: Mapping[str, Decimal | int | float | str] | None = None,
    cfg: AlphaCombinerConfig | Mapping | None = None,
) -> dict:
    """Opt-in Wave 30-C hook: reject closed families, weight by causal IC with turnover penalty, and orthogonalize.

    Strictly causal, exact-Decimal, fail-closed on forbidden keys or invalid thresholds.
    """
    now_ms = _check_now_ms(now_ms)
    config = _resolve_config(cfg)
    ic_floor = _parse_decimal_strict(min_ic_floor, "min_ic_floor")
    if isinstance(observations, (str, bytes, Mapping)):
        raise ValueError("observations must be an iterable of SignalObservation or mapping records")
    if isinstance(closed_families, (str, bytes, Mapping)):
        raise ValueError("closed_families must be an iterable of family names")

    with localcontext(_CALC_CONTEXT):
        closed_set: set[str] = set()
        for raw_fam in closed_families:
            try:
                closed_set.add(_validate_ident(raw_fam, "closed_family"))
            except _Reject as exc:
                raise ValueError(f"closed_families: {exc.reason}") from None

        tp_map: dict[str, Decimal] = {}
        if turnover_penalty_by_family is not None:
            if not isinstance(turnover_penalty_by_family, Mapping) or _has_forbidden_keys(turnover_penalty_by_family):
                raise ValueError("invalid turnover_penalty_by_family")
            for raw_k, raw_v in turnover_penalty_by_family.items():
                try:
                    fam = _validate_ident(raw_k, "signal_name")
                except _Reject as exc:
                    raise ValueError(f"turnover_penalty_by_family key: {exc.reason}") from None
                tp_map[fam] = _parse_decimal_strict(raw_v, f"turnover_penalty_by_family[{fam}]", nonnegative=True)

        base_weights: dict[str, Decimal] | None = None
        if signal_weights is not None:
            if not isinstance(signal_weights, Mapping) or _has_forbidden_keys(signal_weights):
                raise ValueError("invalid signal_weights")
            base_weights = {}
            for raw_k, raw_v in signal_weights.items():
                try:
                    fam = _validate_ident(raw_k, "signal_name")
                except _Reject as exc:
                    raise ValueError(f"signal_weights key: {exc.reason}") from None
                base_weights[fam] = _parse_decimal_strict(raw_v, f"signal_weights[{fam}]", nonnegative=True)

        # Extract causal Spearman IC per family if `ic_attribution` is provided (accepts compute_causal_ic output or flat map).
        ic_scores: dict[str, Decimal] = {}
        if ic_attribution is not None:
            if not isinstance(ic_attribution, Mapping) or _has_forbidden_keys(ic_attribution):
                raise ValueError("invalid ic_attribution")
            by_sig = ic_attribution.get("by_signal")
            if isinstance(by_sig, Mapping):
                for raw_fam, row in by_sig.items():
                    try:
                        fam = _validate_ident(raw_fam, "signal_name")
                    except _Reject as exc:
                        raise ValueError(f"ic_attribution key: {exc.reason}") from None
                    if isinstance(row, Mapping) and "mean_spearman_ic" in row:
                        ic_scores[fam] = _parse_decimal_strict(row["mean_spearman_ic"], f"ic[{fam}]")
            else:
                for raw_fam, raw_ic in ic_attribution.items():
                    try:
                        fam = _validate_ident(raw_fam, "signal_name")
                    except _Reject as exc:
                        raise ValueError(f"ic_attribution key: {exc.reason}") from None
                    ic_scores[fam] = _parse_decimal_strict(raw_ic, f"ic[{fam}]")

        # Filter closed families deterministically before normalization & orthogonalization.
        gate_rejections: list[dict] = []
        rejected_closed: set[str] = set()
        surviving_obs: list[SignalObservation | Mapping] = []
        present_families: set[str] = set()
        for raw in observations:
            if isinstance(raw, SignalObservation):
                sig_raw = raw.signal_name
            elif isinstance(raw, Mapping):
                if _has_forbidden_keys(raw):
                    surviving_obs.append(raw)
                    continue
                sig_raw = raw.get("signal_name")
            else:
                surviving_obs.append(raw)
                continue

            sig_clean: str | None = None
            if isinstance(sig_raw, str):
                try:
                    sig_clean = _validate_ident(sig_raw, "signal_name")
                except _Reject:
                    sig_clean = None
            if sig_clean is not None and sig_clean in closed_set:
                rejected_closed.add(sig_clean)
                _, asset_lbl = _obs_label(raw)
                rej_row = {"kind": "signal", "signal_name": sig_clean, "reason": "closed_signal_family"}
                if asset_lbl is not None:
                    rej_row["asset"] = asset_lbl
                gate_rejections.append(rej_row)
                continue
            if sig_clean is not None:
                present_families.add(sig_clean)
            surviving_obs.append(raw)

        # Build causal IC-weighted, turnover-penalized weights across surviving families.
        ic_gated: list[str] = []
        computed_weights: dict[str, Decimal] | None = None
        if ic_scores or tp_map or base_weights is not None:
            computed_weights = {}
            all_fams = sorted(present_families | set(ic_scores) | set(base_weights or {}))
            for fam in all_fams:
                if fam in closed_set:
                    continue
                prior_w = _ONE if base_weights is None else base_weights.get(fam, _ZERO)
                if fam in ic_scores:
                    fam_ic = ic_scores[fam]
                    if fam_ic <= ic_floor:
                        computed_weights[fam] = _ZERO
                        if fam in present_families:
                            ic_gated.append(fam)
                            gate_rejections.append({
                                "kind": "signal",
                                "signal_name": fam,
                                "reason": "ic_below_floor",
                            })
                        continue
                    raw_w = prior_w * (fam_ic - ic_floor if ic_floor > _ZERO else fam_ic)
                else:
                    raw_w = prior_w
                tp_bp = tp_map.get(fam, _ZERO)
                denom = _ONE + tp_bp / Decimal("100")
                computed_weights[fam] = _q(max(_ZERO, raw_w / denom), _SCORE_QUANT)

        combined = combine_alpha_signals(
            surviving_obs,
            now_ms,
            signal_weights=computed_weights,
            priority_order=priority_order,
            cfg=config,
        )
        all_rejections = _sort_rejections(list(combined["rejections"]) + gate_rejections)
        return {
            **combined,
            "rejections": all_rejections,
            "rejected_closed_families": sorted(rejected_closed),
            "ic_gated_families": sorted(ic_gated),
            "turnover_penalties_bp": {k: _q(v, _SCORE_QUANT) for k, v in sorted(tp_map.items())},
            "ic_weights_used": (
                {}
                if computed_weights is None
                else {k: _q(v, _SCORE_QUANT) for k, v in sorted(computed_weights.items())}
            ),
        }


if __name__ == "__main__":
    raise SystemExit(main())
