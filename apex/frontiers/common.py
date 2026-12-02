"""Shared exact-Decimal, causal lookahead-proof, viewer-safety, and SHA-256 sealing primitives for apex/frontiers (Wave 49-S5, Pure Lane A)."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from apex.data_catalog import discover_local_data_dir, discover_local_state_dir
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & honest status vocabulary
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
WAVE: str = "49-S5"

STATUS_REAL_DATA_VERIFIED: str = "REAL_DATA_VERIFIED"
STATUS_REAL_DATA_RECORDED_FAILURE: str = "REAL_DATA_RECORDED_FAILURE"
STATUS_AWAITING_EXTERNAL_VENUE_DATA: str = "AWAITING_EXTERNAL_VENUE_DATA"
ALL_HONEST_STATUSES: Tuple[str, ...] = (
    STATUS_REAL_DATA_VERIFIED,
    STATUS_REAL_DATA_RECORDED_FAILURE,
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
)

# Holdout boundaries (docs/HL_EDGE.md) - bars after each cutoff are never read.
STUDY_START_ISO: str = "2020-01-01 00:00:00"
STUDY_END_ISO: str = "2026-08-31 23:59:59"
SEALED_FROM: str = "2026-09-01"
CARRY_FAMILY_END_ISO: str = "2024-12-31 23:59:59"
VOL_FAMILY_END_ISO: str = "2025-06-30 23:59:59"

# Hyperliquid base-tier fees & slippage (docs/GROUND_TRUTH.md §1.1)
HL_PERP_TAKER_BP: Decimal = Decimal("4.5")
HL_PERP_MAKER_BP: Decimal = Decimal("1.5")
HL_SLIP_TOP10_BP: Decimal = Decimal("2.0")
HL_SLIP_ALT_BP: Decimal = Decimal("6.0")

D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
HUNDRED = D("100")
BP_SCALE = D("10000")
Q2 = D("0.01")
Q4 = D("0.0001")
Q6 = D("0.000001")
Q8 = D("0.00000001")
_PI_DEC = D("3.14159265358979323846264338327950288419716939937510582097494")
_DEC_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})

DEFAULT_NOW_MS: int = 1_796_038_920_192  # Fixed deterministic fallback clock when caller passes None


class FrontierError(ValueError):
    """Fail-closed validation error for non-finite, malformed, stale, or out-of-range inputs."""


# ---------------------------------------------------------------------------
# Strict Decimal helpers (fail-closed on bool, None, float, NaN, Inf)
# ---------------------------------------------------------------------------
def dec(value: Any, name: str = "value") -> Decimal:
    """Parse strict finite Decimal. Refuses bool, None, float, NaN, Inf, and non-numeric strings."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise FrontierError(f"{name}: bool/None/float rejected; pass Decimal, int, or numeric str")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, int):
        out = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise FrontierError(f"{name}: empty string")
        try:
            out = Decimal(s)
        except InvalidOperation as exc:
            raise FrontierError(f"{name}: invalid decimal string {value!r}") from exc
    else:
        raise FrontierError(f"{name}: unsupported type {type(value).__name__}")
    if not out.is_finite():
        raise FrontierError(f"{name}: non-finite decimal")
    return ZERO if out == 0 else out


def pos_dec(value: Any, name: str) -> Decimal:
    out = dec(value, name)
    if out <= ZERO:
        raise FrontierError(f"{name}: must be > 0 (got {out})")
    return out


def nonneg_dec(value: Any, name: str) -> Decimal:
    out = dec(value, name)
    if out < ZERO:
        raise FrontierError(f"{name}: must be >= 0 (got {out})")
    return out


def unit_dec(value: Any, name: str) -> Decimal:
    out = dec(value, name)
    if out < ZERO or out > ONE:
        raise FrontierError(f"{name}: must be in [0, 1] (got {out})")
    return out


def q(value: Decimal, quant: Decimal = Q6) -> Decimal:
    with localcontext(_DEC_CTX):
        res = value.quantize(quant, rounding=ROUND_HALF_EVEN)
    return ZERO if res == 0 else res


def dec_from_float(value: Any, places: int = 6) -> Optional[Decimal]:
    """Convert a research statistic float into a quantized wire Decimal; non-finite -> None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    quant = Decimal(1).scaleb(-places)
    with localcontext(_DEC_CTX):
        out = Decimal(repr(f)).quantize(quant, rounding=ROUND_HALF_EVEN)
    return ZERO if out == 0 else out


def dec_sqrt(value: Decimal) -> Decimal:
    if not value.is_finite() or value < ZERO:
        raise FrontierError("dec_sqrt requires finite non-negative Decimal")
    with localcontext(_DEC_CTX):
        return value.sqrt()


def dec_exp(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise FrontierError("dec_exp requires finite Decimal")
    with localcontext(_DEC_CTX):
        return value.exp()


def dec_ln(value: Decimal) -> Decimal:
    if not value.is_finite() or value <= ZERO:
        raise FrontierError("dec_ln requires finite positive Decimal")
    with localcontext(_DEC_CTX):
        return value.ln()


def dec_norm_cdf(x: Decimal) -> Decimal:
    """Exact high-precision standard normal CDF N(x) in Decimal."""
    if not x.is_finite():
        raise FrontierError("dec_norm_cdf requires finite Decimal")
    with localcontext(Context(prec=60, rounding=ROUND_HALF_EVEN)):
        z = x / Decimal(2).sqrt()
        if z > Decimal("7.5"):
            return ONE
        if z < Decimal("-7.5"):
            return ZERO
        term, total, n = z, z, 0
        z2 = z * z
        eps = Decimal(10) ** -48
        while abs(term) > eps and n < 500:
            n += 1
            term = -term * z2 / Decimal(n)
            total += term / Decimal(2 * n + 1)
        erf_val = Decimal(2) / _PI_DEC.sqrt() * total
        res = (ONE + erf_val) / Decimal(2)
        return max(ZERO, min(ONE, res))


def dec_norm_pdf(x: Decimal) -> Decimal:
    """Exact standard normal PDF n(x) in Decimal."""
    if not x.is_finite():
        raise FrontierError("dec_norm_pdf requires finite Decimal")
    with localcontext(Context(prec=60, rounding=ROUND_HALF_EVEN)):
        return (-(x * x) / TWO).exp() / (TWO * _PI_DEC).sqrt()


def bs_greeks_decimal(kind: str, spot: Any, strike: Any, years: Any, sigma: Any) -> Dict[str, Decimal]:
    """Exact zero-rate European Black-Scholes price, delta, gamma, vega, and theta (per day) in Decimal."""
    if kind not in ("call", "put"):
        raise FrontierError("kind must be 'call' or 'put'")
    S = pos_dec(spot, "spot")
    K = pos_dec(strike, "strike")
    T = pos_dec(years, "years")
    sg = pos_dec(sigma, "sigma")
    with localcontext(Context(prec=60, rounding=ROUND_HALF_EVEN)):
        sqrt_t = T.sqrt()
        sd = sg * sqrt_t
        d1 = ((S / K).ln() + sg * sg * T / TWO) / sd
        d2 = d1 - sd
        nd1 = dec_norm_cdf(d1)
        nd2 = dec_norm_cdf(d2)
        pdf1 = dec_norm_pdf(d1)
        call_px = S * nd1 - K * nd2
        price = call_px if kind == "call" else call_px - S + K
        delta = nd1 if kind == "call" else nd1 - ONE
        gamma = pdf1 / (S * sd)
        vega = S * pdf1 * sqrt_t
        theta_annual = -(S * pdf1 * sg) / (TWO * sqrt_t)
        theta_daily = theta_annual / Decimal("365")
    return {
        "price": q(max(ZERO, price), Q8),
        "delta": q(delta, Q8),
        "gamma": q(gamma, Decimal("0.000000000001")),
        "vega": q(vega, Q8),
        "theta_daily": q(theta_daily, Q8),
    }


def dec_str(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("Non-finite Decimal cannot be serialized")
    txt = format(value, "f")
    if txt.lstrip("-").strip("0.") == "":
        return "0"
    return txt


def _to_json_clean(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return dec_str(obj)
    if isinstance(obj, float):
        raise TypeError("Raw float forbidden on the wire; convert to Decimal first")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported JSON wire type: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic RFC-8259 strict ASCII JSON (zero floats, zero NaN, sorted keys)."""
    return json.dumps(
        _to_json_clean(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_content_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in ("content_sha256", "snapshot_sha256")}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Viewer-safety & read-only strict JSON I/O
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")


def assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    """Fail closed if any URL, raw 0x address, secret token, PEM, or OS host path appears."""
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise ValueError("Viewer safety violation: external URL in payload")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: raw 0x address or hex64 key in payload")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: credential token in payload")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: OS host path in payload")


def read_strict_json(path: Path, *, limit: int = 16 * 1024 * 1024) -> Optional[Any]:
    """Read-only strict JSON parser (refuses symlinks, duplicate keys, NaN/Inf, mainnet/testnet)."""
    try:
        if any(part.lower() in _FORBIDDEN_STATE_PARTS for part in path.parts):
            return None
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        raw = path.read_text(encoding="utf-8")

        def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError("duplicate JSON key")
                out[k] = v
            return out

        def _no_const(name: str) -> Any:
            raise ValueError(f"non-finite constant {name}")

        return json.loads(raw, object_pairs_hook=_no_dupes, parse_constant=_no_const)
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def validate_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return DEFAULT_NOW_MS
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise FrontierError("now_ms must be a non-negative integer epoch ms")
    return now_ms


# ---------------------------------------------------------------------------
# Causal lookahead-shuffling proof (`prefix_sha256` + leaky negative control)
# ---------------------------------------------------------------------------
def _digest_array(arr_in: Any) -> str:
    arr = np.asarray(arr_in, dtype=np.float64)
    finite = np.isfinite(arr)
    clean = np.where(finite, arr, 0.0)
    clean = np.where(clean == 0.0, 0.0, clean)
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(finite).tobytes())
    h.update(np.ascontiguousarray(clean, dtype="<f8").tobytes())
    h.update(str(arr.shape).encode("ascii"))
    return h.hexdigest()


def shuffle_suffix(arr: np.ndarray, cut: int, seed: int) -> np.ndarray:
    """Permute every value at rows >= cut; constant columns are perturbed; row ``cut`` always changes."""
    out = np.array(arr, dtype=np.float64, copy=True)
    if out.shape[0] <= cut + 1:
        return out
    rng = np.random.default_rng(seed)
    cols = out.reshape(out.shape[0], -1)
    for j in range(cols.shape[1]):
        tail = cols[cut:, j].copy()
        finite = np.flatnonzero(np.isfinite(tail))
        if finite.size < 2:
            continue
        vals = rng.permutation(tail[finite])
        if np.ptp(vals) == 0:
            vals = vals * 1.37 + 1.0
        elif vals[0] == tail[finite][0]:
            k = int(np.flatnonzero(vals != vals[0])[0])
            vals[0], vals[k] = vals[k], vals[0]
        tail[finite] = vals
        cols[cut:, j] = tail
    return cols.reshape(out.shape)


def prove_prefix_causality(
    fn: Callable[..., Any],
    inputs: Mapping[str, np.ndarray],
    *,
    shuffle: Optional[Sequence[str]] = None,
    cut_frac: float = 0.6,
    seed: int = 49001,
    origin: str = "REAL_DATA",
) -> Dict[str, Any]:
    """Prove ``fn`` has zero lookahead via suffix shuffling and a leaky negative control.

    Shuffling rows >= cut in every shuffled input must preserve bit-identical ``prefix_sha256``
    for rows < cut, both at ``cut_frac`` and at up to 8 event rows. A vacuous (all-zero) signal
    fails closed.
    """
    keys = list(shuffle) if shuffle is not None else [k for k, v in inputs.items() if np.asarray(v).dtype.kind == "f"]
    if not keys:
        raise FrontierError("prove_prefix_causality requires at least one float array input")
    n = int(np.asarray(inputs[keys[0]]).shape[0])
    if n < 6:
        raise FrontierError("prove_prefix_causality requires at least 6 rows")
    cut = max(2, min(n - 2, int(n * cut_frac)))
    base = np.asarray(fn(**inputs), dtype=np.float64)
    shuffled_inputs = dict(inputs)
    for j, k in enumerate(keys):
        shuffled_inputs[k] = shuffle_suffix(np.asarray(inputs[k]), cut, seed + j)
    after = np.asarray(fn(**shuffled_inputs), dtype=np.float64)
    d0, d1 = _digest_array(base[:cut]), _digest_array(after[:cut])
    all_ok = d0 == d1

    flat = np.nan_to_num(base.reshape(base.shape[0], -1)) != 0
    events = np.flatnonzero(flat.any(axis=1)) if base.ndim >= 1 and base.shape[0] == n else np.zeros(0, dtype=int)
    mid = events[(events > n * 0.2) & (events < n * 0.8)]
    event_cuts = sorted({int(mid[i]) + 1 for i in np.linspace(0, mid.size - 1, min(8, mid.size)).astype(int)}) if mid.size else []
    for ec in event_cuts:
        alt_inputs = dict(inputs)
        for j, k in enumerate(keys):
            alt_inputs[k] = shuffle_suffix(np.asarray(inputs[k]), ec, seed + 101 + j)
        alt = np.asarray(fn(**alt_inputs), dtype=np.float64)
        if _digest_array(base[:ec]) != _digest_array(alt[:ec]):
            all_ok = False

    def _leaky(x: np.ndarray) -> np.ndarray:
        arr = np.asarray(x, dtype=np.float64)
        return np.concatenate([arr[1:], arr[-1:]], axis=0)

    nc0 = _digest_array(_leaky(np.asarray(inputs[keys[0]]))[:cut])
    nc1 = _digest_array(_leaky(shuffled_inputs[keys[0]])[:cut])
    active = int(flat.any(axis=1).sum()) if base.ndim >= 1 and base.shape[0] == n else 0
    vacuous = active == 0
    return {
        "prefix_rows": cut,
        "total_rows": n,
        "prefix_sha256": d0,
        "shuffled_prefix_sha256": d1,
        "cuts_checked": 1 + len(event_cuts),
        "active_rows": active,
        "vacuous": bool(vacuous),
        "passed": bool(all_ok and not vacuous),
        "negative_control_detected": bool(nc0 != nc1),
        "inputs_shuffled": sorted(keys),
        "proof_input_origin": origin,
    }


# ---------------------------------------------------------------------------
# Research statistics helpers (wire output is strictly Decimal)
# ---------------------------------------------------------------------------
def period_stats_decimal(
    returns: np.ndarray,
    *,
    periods_per_year: float = 365.0,
    n_trials: int = REGISTRY_TRIALS,
) -> Dict[str, Any]:
    x = np.asarray(returns, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = int(x.size)
    if n < 3:
        return {
            "n": n,
            "sharpe": None,
            "t_stat": None,
            "cagr_pct": None,
            "max_drawdown_pct": None,
            "mean_bp_per_period": None,
            "dsr": None,
        }
    mean = float(x.mean())
    sd = float(x.std(ddof=1))
    sharpe = (mean / sd * math.sqrt(periods_per_year)) if sd > 0.0 and math.isfinite(sd) else None
    t_stat = (mean / (sd / math.sqrt(n))) if sd > 0.0 and math.isfinite(sd) else None
    eq = np.cumprod(1.0 + np.clip(x, -0.999999, None))
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    mdd = float(np.max(1.0 - eq / peak)) * 100.0
    cagr_pct = None
    if n >= 30 and float(eq[-1]) > 0.0:
        cagr_pct = (float(eq[-1]) ** (periods_per_year / n) - 1.0) * 100.0
    dsr_val = None
    if n >= 30 and sd > 0.0:
        sr_per = mean / sd
        c = x - mean
        s2 = float((c * c).mean())
        skew = float((c ** 3).mean() / (s2 ** 1.5)) if s2 > 0 else 0.0
        kurt = float((c ** 4).mean() / (s2 ** 2)) if s2 > 0 else 3.0
        nd = NormalDist()
        gamma = 0.5772156649015329
        trials = max(2, int(n_trials))
        z_max = (1.0 - gamma) * nd.inv_cdf(1.0 - 1.0 / trials) + gamma * nd.inv_cdf(1.0 - 1.0 / (trials * math.e))
        sr0 = z_max / math.sqrt(n - 1)
        denom = 1.0 - skew * sr_per + (kurt - 1.0) / 4.0 * sr_per * sr_per
        if denom > 0.0:
            dsr_val = float(nd.cdf((sr_per - sr0) * math.sqrt(n - 1) / math.sqrt(denom)))
    return {
        "n": n,
        "sharpe": dec_from_float(sharpe, 4),
        "t_stat": dec_from_float(t_stat, 3),
        "cagr_pct": dec_from_float(cagr_pct, 3),
        "max_drawdown_pct": dec_from_float(mdd, 3),
        "mean_bp_per_period": dec_from_float(mean * 1e4, 4),
        "dsr": dec_from_float(dsr_val, 4),
    }


# ---------------------------------------------------------------------------
# Standard sealed frontier envelope
# ---------------------------------------------------------------------------
def seal_frontier_envelope(
    *,
    frontier_id: str,
    title: str,
    pillars_lifted: Sequence[str],
    now_ms: int,
    honest_status: str,
    data_origin: str,
    causal_proof: Mapping[str, Any],
    result: Mapping[str, Any],
    hard_lines_note: str,
    verdict_summary: Mapping[str, Any],
    schema: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrap any F01-F08 engine result in a canonical, viewer-safe, content_sha256-sealed envelope."""
    if honest_status not in ALL_HONEST_STATUSES:
        raise FrontierError(f"invalid honest_status {honest_status!r}; must be in {ALL_HONEST_STATUSES}")
    if data_origin != "REAL_LOCAL_LAKE" and honest_status == STATUS_REAL_DATA_VERIFIED:
        raise FrontierError("cannot claim REAL_DATA_VERIFIED without REAL_LOCAL_LAKE data_origin")

    envelope: Dict[str, Any] = {
        "schema": schema or f"apex.frontiers.{frontier_id.lower()}.v2",
        "wave": WAVE,
        "frontier_id": frontier_id,
        "title": title,
        "pillars_lifted": list(pillars_lifted),
        "generated_at_ms": validate_now_ms(now_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "hard_lines_1_5_clean": True,
        "hard_lines_note": hard_lines_note,
        "honest_status": honest_status,
        "data_origin": data_origin,
        "causal_proof_passed": bool(causal_proof.get("passed") and causal_proof.get("negative_control_detected")),
        "causal_proof": dict(causal_proof),
        "verdict": dict(verdict_summary),
        "result": dict(result),
    }
    assert_viewer_safe(envelope)
    envelope["content_sha256"] = compute_content_sha256(envelope)
    return envelope


def verify_frontier_envelope(doc: Any) -> bool:
    """Verify content_sha256, paper/shadow posture, honest status, causal proof, and viewer safety."""
    try:
        if not isinstance(doc, Mapping):
            return False
        if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
            return False
        if doc.get("execution_mode") != EXECUTION_MODE or doc.get("viewer_safe") is not True:
            return False
        if doc.get("hard_lines_1_5_clean") is not True:
            return False
        status = doc.get("honest_status")
        if status not in ALL_HONEST_STATUSES:
            return False
        if status == STATUS_REAL_DATA_VERIFIED and doc.get("data_origin") != "REAL_LOCAL_LAKE":
            return False
        proof = doc.get("causal_proof")
        if not isinstance(proof, Mapping):
            return False
        if doc.get("causal_proof_passed") is True:
            if proof.get("passed") is not True or proof.get("negative_control_detected") is not True:
                return False
            p_sha = proof.get("prefix_sha256")
            if not isinstance(p_sha, str) or len(p_sha) != 64:
                return False
        claimed = doc.get("content_sha256")
        if not isinstance(claimed, str) or len(claimed) != 64:
            return False
        if not hmac.compare_digest(claimed, compute_content_sha256(doc)):
            return False
        assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001
        return False


__all__ = [
    "ALL_HONEST_STATUSES",
    "BP_SCALE",
    "CARRY_FAMILY_END_ISO",
    "D",
    "DEFAULT_NOW_MS",
    "EXECUTION_MODE",
    "FrontierError",
    "HL_PERP_MAKER_BP",
    "HL_PERP_TAKER_BP",
    "HL_SLIP_ALT_BP",
    "HL_SLIP_TOP10_BP",
    "HUNDRED",
    "LIVE_ORDER_CAPABLE",
    "ONE",
    "PAPER_SHADOW_ONLY",
    "Q2",
    "Q4",
    "Q6",
    "Q8",
    "REGISTRY_TRIALS",
    "SEALED_FROM",
    "STATUS_AWAITING_EXTERNAL_VENUE_DATA",
    "STATUS_REAL_DATA_RECORDED_FAILURE",
    "STATUS_REAL_DATA_VERIFIED",
    "STUDY_END_ISO",
    "STUDY_START_ISO",
    "TWO",
    "VOL_FAMILY_END_ISO",
    "WAVE",
    "ZERO",
    "assert_viewer_safe",
    "bs_greeks_decimal",
    "canonical_json",
    "compute_content_sha256",
    "dec",
    "dec_exp",
    "dec_from_float",
    "dec_ln",
    "dec_norm_cdf",
    "dec_norm_pdf",
    "dec_sqrt",
    "dec_str",
    "discover_local_data_dir",
    "discover_local_state_dir",
    "nonneg_dec",
    "period_stats_decimal",
    "pos_dec",
    "prove_prefix_causality",
    "q",
    "read_strict_json",
    "seal_frontier_envelope",
    "shuffle_suffix",
    "unit_dec",
    "validate_now_ms",
    "verify_frontier_envelope",
]
