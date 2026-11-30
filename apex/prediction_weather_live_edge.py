"""APEX Wave 40-I, Pillar P11 (Pure Lane A): weather-ensemble calibration, cross-venue resolution guard and fast public-source latency scorer.

What this module is
-------------------
The 16-pillar audit scored P11 (prediction markets and ensemble weather arbitrage) at 39 %: the weather recorder runs on sample data, no
resolution history is stored and no edge is verified. This module adds the three missing engines and states plainly what the local record
can and cannot support:

  1. **Ensemble weather calibration (I2).** NOAA GFS / NBM and ECMWF ensemble summaries (mean, std, members, agreement spread) become
     calibrated binary-outcome probabilities in exact ``Decimal`` (a Normal mixture with a fixed variance inflation, a continuity
     correction for whole-degree reports, a Jeffreys-smoothed path for the recorder's empirical member frequencies, and a haircut that grows
     with model disagreement). Sizing is binary Kelly capped STRICTLY at 0.25x, never above a per-trade cap and never above the displayed
     depth. It re-scores ``state/weather_markets.json`` only when that file is fresh AND its origin is ``live_public``; otherwise it says so.
  2. **Cross-venue Polymarket <-> Kalshi net-edge scorer with a resolution-rule divergence guard.** After exact fee schedules (Polymarket
     taker bp, Kalshi ``0.07 * P * (1 - P)`` rounded up to the cent per order), capital-lock time to resolution annualised against the R1 USD
     opportunity cost, AND a structured comparison of the two venues' resolution rules (source, station, metric, unit, timezone, day
     definition, rounding and the canonical event interval). Any mismatch or any rule that was never attested is ``HOLD_RESOLUTION_RISK``,
     never a "riskless" arbitrage; the worst case (both legs lose) is always printed beside the best case.
  3. **Fast public-source latency scorer (H16).** A pure causal scorer that compares an OFFICIAL, PUBLIC observation (a station reading, a
     macro release, a results page) with the lagging market ask. Non-public, unverifiable or acausal sources are refused. The scorer carries
     a lookahead-shuffling ``prefix_sha256`` proof and a deliberately leaky negative control.

Honesty rules enforced in code
------------------------------
* ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports; read-only; no URLs or host paths in the output.
* Money, probabilities and fees are exact ``Decimal``; floats exist only inside the research arrays of the causal proof and the fixture
  generator, and a float anywhere in a snapshot raises. NaN, Inf, missing, stale, future-dated or out-of-range inputs fail closed.
* No resolved-market history exists on this PC, so no Brier score, Sharpe or P&L is reported from real data. The calibration defaults are
  fixed a priori and say so; the fitter is exercised on a labelled synthetic fixture only to show the mechanics work.
* Venue resolution rules are NEVER filled in from memory (docs/GROUND_TRUTH.md section 0): a rule that is not attested is a hold.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import time
from decimal import Context, Decimal, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from apex.prediction_arb_engine import kalshi_fee_usd
from apex.weather_markets import verify_weather_snapshot

# ---------------------------------------------------------------------------
# Constitutional safety and schema
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.prediction_weather_live_edge.v1"
WAVE: str = "40-I"
PILLAR_ID: str = "P11"

_Z = Decimal("0")
_ONE = Decimal("1")
_HALF = Decimal("0.5")
_TEN4 = Decimal("10000")
_DAY_MS = 86_400_000
_PI = Decimal("3.14159265358979323846264338327950288419716939937510582097494459")
_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN)

KELLY_FRACTION_CAP: Decimal = Decimal("0.25")      # strict ceiling on the Kelly fraction, whatever a caller asks for
LIVE_PUBLIC: str = "live_public"
OFFLINE_SAMPLE: str = "offline_sample"
MAX_STATE_AGE_MS: int = 6 * 3_600_000              # a weather state older than this is stale
MAX_FUTURE_SKEW_MS: int = 60_000
MAX_FORECAST_AGE_MS: int = 12 * 3_600_000             # the recorder's own limit; this engine is never looser than the recorder it re-scores

ENSEMBLE_MODELS: frozenset = frozenset({"NOAA_GFS", "NOAA_NBM", "ECMWF_ENS", "ECMWF_IFS"})
VENUES: frozenset = frozenset({"polymarket", "kalshi"})
COMPARATORS: frozenset = frozenset({"GE", "GT", "LE", "LT"})

# H16 vocabulary mirrors apex/real_mm_and_speed_holes.py (a test pins it): official public sources only.
H16_ALLOWED_VISIBILITY: str = "PUBLIC_OFFICIAL"
H16_FEED_CATEGORIES: frozenset = frozenset({"OFFICIAL_WEATHER_STATION", "OFFICIAL_SPORTS_FEED", "OFFICIAL_RESULTS_PAGE",
                                            "OFFICIAL_MACRO_RELEASE", "OFFICIAL_ONCHAIN_FINALITY"})

CALIBRATION_DEFAULTS: Dict[str, Decimal] = {
    "spread_inflation": Decimal("1.20"),        # ensembles are under-dispersed; fixed a priori, NOT fitted (no resolved history exists locally)
    "haircut_per_sigma": Decimal("0.05"),       # probability haircut per unit of model-disagreement (in sigmas)
    "max_haircut": Decimal("0.10"),
    "min_net_edge": Decimal("0.04"),            # the recorder's own minimum edge
    "bankroll_usd": Decimal("10000"),
    "per_bucket_cap_usd": Decimal("250"),
    "per_market_cap_frac": Decimal("0.05"),
    "per_day_cap_frac": Decimal("0.15"),
    "take_frac": Decimal("0.50"),               # never take more than this share of displayed depth
    "kelly_fraction": KELLY_FRACTION_CAP,
    "min_liquidity_usd": Decimal("50"),         # the recorder's own veto, enforced here too: a $2 book is not a market
    "max_prob_ratio": Decimal("5"),             # a model more than 5x the market's price is a model error or a stale quote until proven otherwise
    "model_weight_vs_market": Decimal("0.5"),   # no resolved history shows the ensemble beats the market, so the prior is an even blend
}
CROSS_VENUE_DEFAULTS: Dict[str, Any] = {
    "max_quote_age_ms": 30_000, "polymarket_taker_fee_bp": Decimal("0"), "polymarket_gas_usd": Decimal("0"),
    "resolution_risk_buffer_bp": Decimal("150"), "min_net_edge_bp": Decimal("50"), "min_excess_apr_pct": Decimal("2"),
    "max_basket_usd": Decimal("500"), "max_resolution_gap_ms": 6 * 3_600_000,
}
H16_DEFAULTS: Dict[str, Any] = {"fee_per_share": 0.02, "min_net_edge": 0.03, "max_quote_age_ms": 10_000, "max_window_ms": 300_000, "revision_haircut": 0.01}
ASSUMED_OPPORTUNITY_COST_APR_PCT: Decimal = Decimal("5")   # used ONLY when no fresh R1 rate map exists; flagged as assumed on the wire


class PredictionEdgeInputError(ValueError):
    """Raised when an input is non-finite, out of range, stale, future-dated or of the wrong type (fail closed)."""


# ---------------------------------------------------------------------------
# Exact decimal helpers, canonical JSON and SHA-256 sealing
# ---------------------------------------------------------------------------
def _d(value: Any, name: str = "value") -> Decimal:
    """Strict finite Decimal. bool, None, NaN, Inf, float and non-numeric text are refused."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise PredictionEdgeInputError(f"{name}: bool/None/float is not a valid exact decimal input")
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except Exception as exc:  # noqa: BLE001
        raise PredictionEdgeInputError(f"{name}: not a decimal") from exc
    if not out.is_finite():
        raise PredictionEdgeInputError(f"{name}: non-finite")
    return out


def _nonneg(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out < _Z:
        raise PredictionEdgeInputError(f"{name}: must be >= 0")
    return out


def _pos(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out <= _Z:
        raise PredictionEdgeInputError(f"{name}: must be > 0")
    return out


def _unit(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if not (_Z <= out <= _ONE):
        raise PredictionEdgeInputError(f"{name}: must be in [0, 1]")
    return out


def _open_unit(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if not (_Z < out < _ONE):
        raise PredictionEdgeInputError(f"{name}: must be strictly inside (0, 1)")
    return out


def _ms(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 253_402_300_799_999:
        raise PredictionEdgeInputError(f"{name}: must be a non-negative integer epoch-millisecond")
    return value


def _text(value: Any, name: str, *, maxlen: int = 96) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maxlen:
        raise PredictionEdgeInputError(f"{name}: must be a non-empty string")
    return value.strip()


def _fd(value: Any, places: int = 6) -> Optional[Decimal]:
    """Research float -> wire Decimal. Non-finite or missing -> None (fail closed, never NaN on the wire)."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return Decimal(repr(f)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _q(value: Decimal, places: int = 6) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _decimal_str(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("Non-finite Decimal in snapshot")
    text = format(value, "f")
    return "0" if text.lstrip("-").strip("0.") == "" else text


def _to_json_clean(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _decimal_str(obj)
    if isinstance(obj, float):
        raise TypeError("Floats are research-only; snapshot values must be Decimal")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic strict ASCII JSON (sorted keys, no NaN, no floats)."""
    return json.dumps(_to_json_clean(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Viewer safety (relative logical names only)
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)")
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")


def _assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    """Fail closed if any URL, 0x address, credential or OS host path survived into the snapshot."""
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise ValueError("Viewer safety violation: external URL in snapshot")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: 0x address or key-like value in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: credential pattern in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: OS host path in snapshot")


# ---------------------------------------------------------------------------
# Read-only path discovery (state lives in the main checkout, not in a worktree)
# ---------------------------------------------------------------------------
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _main_checkout_of(root: Path) -> Optional[Path]:
    """When ``root`` is a git worktree, ``.git`` is a file naming ``<main>/.git/worktrees/<name>``; return ``<main>``."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def _discover_dir(explicit: Any, env_name: str, leaf: str) -> Optional[Path]:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_dir() else None
    candidates: List[Path] = []
    env = os.environ.get(env_name)
    if env:
        candidates.append(Path(env))
    root = _repo_root()
    candidates.append(root / leaf)
    main = _main_checkout_of(root)
    if main is not None:
        candidates.append(main / leaf)
    for c in candidates:
        try:
            if c.is_dir():
                return c
        except OSError:
            continue
    return None


def _read_strict_json(path: Path, limit: int = 8 * 1024 * 1024) -> Optional[Any]:
    """Strict JSON read: NaN/Infinity, duplicate keys, symlinks, oversize files and anything under mainnet/testnet fail closed."""
    try:
        if any(part in _FORBIDDEN_STATE_PARTS for part in path.parts) or path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > limit:
            return None
        raw = path.read_text(encoding="utf-8")

        def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError("duplicate key")
                out[k] = v
            return out

        def _no_const(name: str) -> Any:
            raise ValueError(f"non-finite constant {name}")

        return json.loads(raw, object_pairs_hook=_no_dupes, parse_constant=_no_const)
    except (OSError, ValueError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------------------
# Causal lookahead-shuffling proof (identical discipline to the Wave 40-B / P14 engines)
# ---------------------------------------------------------------------------
def _digest_array(a: Any) -> str:
    arr = np.asarray(a, dtype=np.float64)
    finite = np.isfinite(arr)
    z = np.where(finite, arr, 0.0)
    z = np.where(z == 0.0, 0.0, z)
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(finite).tobytes())
    h.update(np.ascontiguousarray(z, dtype="<f8").tobytes())
    h.update(str(arr.shape).encode())
    return h.hexdigest()


def _shuffle_suffix(arr: np.ndarray, cut: int, seed: int) -> np.ndarray:
    """Permute the finite values at rows >= cut among themselves (NaN stays put); row ``cut`` is forced to change."""
    out = np.array(arr, dtype=np.float64, copy=True)
    if out.shape[0] <= cut + 1:
        return out
    rng = np.random.default_rng(seed)
    tail = out[cut:].copy()
    finite = np.flatnonzero(np.isfinite(tail))
    if finite.size < 2:
        return out
    vals = rng.permutation(tail[finite])
    if np.ptp(vals) == 0:
        vals = vals * 1.37 + 1.0
    elif vals[0] == tail[finite][0]:
        k = int(np.flatnonzero(vals != vals[0])[0])
        vals[0], vals[k] = vals[k], vals[0]
    tail[finite] = vals
    out[cut:] = tail
    return out


def causal_proof(fn: Callable[..., np.ndarray], inputs: Mapping[str, np.ndarray], *, event_col: Optional[int] = None, cut_frac: float = 0.6,
                 seed: int = 4101, origin: str = "SYNTHETIC_FIXTURE") -> Dict[str, Any]:
    """Prove ``fn`` never reads the future: shuffling every row after ``cut`` in every float input leaves the output before ``cut`` identical.

    A one-row look-ahead is pushed through the same harness and must be detected. When ``event_col`` names a decision column the proof is
    also cut at up to eight decision-change rows (cut = row + 1). A scorer that never decides proves nothing and fails as vacuous.
    """
    keys = [k for k, v in inputs.items() if np.asarray(v).dtype.kind == "f"]
    if not keys:
        raise PredictionEdgeInputError("causal_proof needs at least one float input to shuffle")
    n = int(np.asarray(inputs[keys[0]]).shape[0])
    cut = max(2, int(n * cut_frac))
    base = np.asarray(fn(**inputs), dtype=np.float64)

    def _shuffled(c: int, s: int) -> np.ndarray:
        alt = dict(inputs)
        for j, k in enumerate(keys):
            alt[k] = _shuffle_suffix(np.asarray(inputs[k]), c, s + j)
        return np.asarray(fn(**alt), dtype=np.float64)

    d0, d1 = _digest_array(base[:cut]), _digest_array(_shuffled(cut, seed)[:cut])
    all_ok = d0 == d1
    mismatched = int(d0 != d1)
    event_cuts: List[int] = []
    active = 0
    if event_col is not None and base.ndim == 2:
        dec = np.nan_to_num(base[:, event_col])
        change = np.flatnonzero(np.diff(dec) != 0) + 1
        active = int(change.size)
        mid = change[(change > n * 0.1) & (change < n * 0.9)]
        if mid.size:
            event_cuts = sorted({int(mid[i]) + 1 for i in np.linspace(0, mid.size - 1, min(8, mid.size)).astype(int)})
    for ec in event_cuts:
        if _digest_array(base[:ec]) != _digest_array(_shuffled(ec, seed + 101)[:ec]):
            all_ok = False
            mismatched += 1

    def leaky(x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        return np.concatenate([x[1:], x[-1:]], axis=0)

    probe = np.asarray(max((inputs[k] for k in keys), key=lambda a: int(np.isfinite(np.asarray(a, dtype=np.float64)).sum())), dtype=np.float64)
    nc0 = _digest_array(leaky(probe)[:cut])
    nc1 = _digest_array(leaky(_shuffle_suffix(probe, cut, seed))[:cut])
    vacuous = event_col is not None and active == 0
    return {"prefix_rows": cut, "total_rows": n, "prefix_sha256": d0, "shuffled_prefix_sha256": d1, "cuts_checked": 1 + len(event_cuts),
            "mismatched_cuts": mismatched, "decision_changes": active, "vacuous": bool(vacuous), "passed": bool(all_ok and not vacuous),
            "negative_control_detected": bool(nc0 != nc1), "inputs_shuffled": sorted(keys), "proof_input_origin": origin}


# ---------------------------------------------------------------------------
# Exact Decimal normal CDF and event probabilities
# ---------------------------------------------------------------------------
def normal_cdf(x: Any) -> Decimal:
    """Standard normal CDF in exact ``Decimal`` (60 digits): ``Phi(x) = 1/2 + phi(x) * sum x^(2k+1) / (2k+1)!!``. Same answer on every platform."""
    xd = _d(x, "x")
    with localcontext(_CTX):
        if xd >= 9:
            return _ONE
        if xd <= -9:
            return _Z
        x2 = xd * xd
        term = total = xd
        k = 0
        while k < 800:
            k += 1
            term = term * x2 / (2 * k + 1)
            total += term
            if abs(term) < Decimal("1e-45"):
                break
        phi = (-x2 / 2).exp() / (2 * _PI).sqrt()
        return min(max(_HALF + phi * total, _Z), _ONE)


def canonical_interval(comparator: str, threshold: Any, rounding_step: Any = None) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    """The event as a half-open interval ``[lo, hi)`` on the continuous axis, so ``>= 55`` and ``> 54`` on whole degrees compare equal.

    ``None`` means unbounded. ``rounding_step`` is the reporting granularity (1 for whole degrees); without it the threshold is used as is.
    """
    if comparator not in COMPARATORS:
        raise PredictionEdgeInputError("comparator must be one of GE, GT, LE, LT")
    t = _d(threshold, "threshold")
    step = _pos(rounding_step, "rounding_step") if rounding_step is not None else None
    half = step / 2 if step is not None else _Z
    if comparator == "GE":
        return (t - half, None)
    if comparator == "GT":
        return (t + half, None) if step is not None else (t, None)
    if comparator == "LE":
        return (None, t + half)
    return (None, t - half) if step is not None else (None, t)


def _interval_prob(mean: Decimal, std: Decimal, lo: Optional[Decimal], hi: Optional[Decimal]) -> Decimal:
    with localcontext(_CTX):
        c_lo = _Z if lo is None else normal_cdf((lo - mean) / std)
        c_hi = _ONE if hi is None else normal_cdf((hi - mean) / std)
        return min(max(c_hi - c_lo, _Z), _ONE)


def _coerce_model(row: Mapping[str, Any], now_ms: int, max_age_ms: int) -> Dict[str, Any]:
    if not isinstance(row, Mapping):
        raise PredictionEdgeInputError("model summary must be a mapping")
    name = _text(row.get("model"), "model")
    if name not in ENSEMBLE_MODELS:
        raise PredictionEdgeInputError("model: unsupported ensemble model")
    members = row.get("n_members")
    if isinstance(members, bool) or not isinstance(members, int) or members < 5:
        raise PredictionEdgeInputError("n_members: must be an integer >= 5")
    run, avail = _ms(row.get("run_ts_ms"), "run_ts_ms"), _ms(row.get("available_ts_ms"), "available_ts_ms")
    if not (run <= avail <= now_ms):
        raise PredictionEdgeInputError("forecast clocks must satisfy run <= available <= decision (no future forecast)")
    if now_ms - run > max_age_ms:
        raise PredictionEdgeInputError("forecast is stale")
    return {"model": name, "mean": _d(row.get("mean"), "mean"), "std": _pos(row.get("std"), "std"), "n_members": members,
            "weight": _pos(row["weight"], "weight") if row.get("weight") is not None else _ONE}


def combine_ensembles(models: Sequence[Mapping[str, Any]], comparator: str, threshold: Any, *, now_ms: int, rounding_step: Any = None,
                      cfg: Optional[Mapping[str, Decimal]] = None, max_age_ms: int = MAX_FORECAST_AGE_MS,
                      interval: Optional[Tuple[Optional[Any], Optional[Any]]] = None) -> Dict[str, Any]:
    """Pool NOAA / ECMWF ensemble summaries into one calibrated probability for a binary event.

    Each model contributes ``Phi`` of its own Normal with the standard deviation inflated by ``spread_inflation``; the pool is the
    weight-normalised linear opinion pool. ``agreement_spread`` is the max-minus-min of the per-model probabilities and ``disagreement_sigma``
    the gap between model means in pooled sigmas. A haircut that grows with disagreement is taken off the side being bought.
    """
    c = dict(CALIBRATION_DEFAULTS)
    if cfg:
        c.update({k: _d(v, k) for k, v in cfg.items()})
    now = _ms(now_ms, "now_ms")
    rows = [_coerce_model(m, now, max_age_ms) for m in models]
    if not rows:
        raise PredictionEdgeInputError("at least one ensemble model is required")
    if len({r["model"] for r in rows}) != len(rows):
        raise PredictionEdgeInputError("duplicate ensemble model")
    infl = _pos(c["spread_inflation"], "spread_inflation")
    if infl < _ONE:
        raise PredictionEdgeInputError("spread_inflation must be >= 1 (an ensemble is never over-dispersed by assumption)")
    if interval is not None:
        lo = None if interval[0] is None else _d(interval[0], "interval_lo")
        hi = None if interval[1] is None else _d(interval[1], "interval_hi")
        if lo is not None and hi is not None and not lo < hi:
            raise PredictionEdgeInputError("interval must satisfy lo < hi")
    else:
        lo, hi = canonical_interval(comparator, threshold, rounding_step)
    with localcontext(_CTX):
        wsum = sum((r["weight"] for r in rows), _Z)
        per: List[Dict[str, Any]] = []
        for r in rows:
            p = _interval_prob(r["mean"], r["std"] * infl, lo, hi)
            per.append({"model": r["model"], "mean": r["mean"], "std": r["std"], "n_members": r["n_members"], "weight": _q(r["weight"] / wsum, 6),
                        "p_event": _q(p, 10)})
        pool = sum((_d(pr["p_event"]) * (rows[i]["weight"] / wsum) for i, pr in enumerate(per)), _Z)
        pool = min(max(pool, _Z), _ONE)
        spread = max(p["p_event"] for p in per) - min(p["p_event"] for p in per)
        means = [r["mean"] for r in rows]
        pooled_sigma = sum((r["std"] * infl * (r["weight"] / wsum) for r in rows), _Z)
        disagree = (max(means) - min(means)) / pooled_sigma
        hair = min(_d(c["max_haircut"], "max_haircut"), _d(c["haircut_per_sigma"], "haircut_per_sigma") * disagree)
        out = {"models": per, "p_pool": _q(pool, 10), "agreement_spread": _q(spread, 10), "disagreement_sigma": _q(disagree, 8),
               "haircut": _q(hair, 8), "p_conservative_yes": _q(max(pool - hair, _Z), 10), "p_conservative_no": _q(max(_ONE - pool - hair, _Z), 10),
               "interval_lo": lo, "interval_hi": hi, "spread_inflation": infl}
    return out


def jeffreys_smooth(p_raw: Any, n_members: int) -> Decimal:
    """Jeffreys-smoothed probability from an empirical member frequency: ``(p*n + 1/2) / (n + 1)``. An ensemble that says 0/82 or 82/82 is not certain."""
    p = _unit(p_raw, "p_raw")
    if isinstance(n_members, bool) or not isinstance(n_members, int) or n_members < 1:
        raise PredictionEdgeInputError("n_members: must be a positive integer")
    with localcontext(_CTX):
        return (p * n_members + _HALF) / (n_members + 1)


def calibrate_empirical_probability(p_raw: Any, n_members: int, disagreement_sigma: Any = _Z, cfg: Optional[Mapping[str, Decimal]] = None) -> Dict[str, Decimal]:
    """Empirical ensemble frequency -> calibrated, conservative win probabilities for the YES and the NO side."""
    c = dict(CALIBRATION_DEFAULTS)
    if cfg:
        c.update({k: _d(v, k) for k, v in cfg.items()})
    p = jeffreys_smooth(p_raw, n_members)
    dis = _nonneg(disagreement_sigma, "disagreement_sigma")
    with localcontext(_CTX):
        hair = min(_d(c["max_haircut"], "max_haircut"), _d(c["haircut_per_sigma"], "haircut_per_sigma") * dis)
        return {"p_calibrated": _q(p, 10), "haircut": _q(hair, 8), "p_win_yes": _q(max(p - hair, _Z), 10), "p_win_no": _q(max(_ONE - p - hair, _Z), 10)}


# ---------------------------------------------------------------------------
# Venue fees (exact) and strictly capped binary Kelly sizing
# ---------------------------------------------------------------------------
def kalshi_fee_per_share(price: Any, *, assumed_qty: int = 100) -> Decimal:
    """Kalshi quadratic fee ``0.07 * P * (1 - P)`` rounded UP to the cent on an order of ``assumed_qty``, expressed per share (conservative)."""
    p = _open_unit(price, "price")
    q = Decimal(assumed_qty)
    return kalshi_fee_usd(p, q) / q


def venue_fee_usd(venue: str, price: Any, qty: Any, *, polymarket_taker_fee_bp: Any = Decimal("0"), polymarket_gas_usd: Any = Decimal("0")) -> Decimal:
    """Order-level fee in USD. Kalshi: ``0.07 * qty * P * (1 - P)`` rounded up to the cent once per order. Polymarket: configured taker bp plus gas."""
    p, n = _open_unit(price, "price"), _nonneg(qty, "qty")
    if venue == "kalshi":
        return kalshi_fee_usd(p, n)
    if venue == "polymarket":
        bp, gas = _nonneg(polymarket_taker_fee_bp, "polymarket_taker_fee_bp"), _nonneg(polymarket_gas_usd, "polymarket_gas_usd")
        with localcontext(_CTX):
            return p * n * bp / _TEN4 + (gas if n > 0 else _Z)
    raise PredictionEdgeInputError("venue must be polymarket or kalshi")


def binary_kelly(p_win: Any, ask: Any, fee_per_share: Any, bankroll_usd: Any, *, kelly_fraction: Any = KELLY_FRACTION_CAP, per_trade_cap_usd: Any = None,
                 depth_usd: Any = None, take_frac: Any = Decimal("0.5"), min_net_edge: Any = Decimal("0.02")) -> Dict[str, Any]:
    """Fractional Kelly for a $1 binary contract bought at ``ask`` plus ``fee_per_share``. Never overbets.

    ``f* = (p - c) / (1 - c)`` with ``c = ask + fee``. The applied fraction is clamped to ``KELLY_FRACTION_CAP`` (0.25) whatever the caller
    asks for, the stake is clipped to ``per_trade_cap_usd`` and to ``take_frac`` of displayed depth, and shares are whole contracts rounded
    DOWN, so the stake can only be smaller than the target. A stake above ``0.25 * f* * bankroll`` is impossible by construction.
    """
    p = _unit(p_win, "p_win")
    a = _open_unit(ask, "ask")
    fee = _nonneg(fee_per_share, "fee_per_share")
    bank = _pos(bankroll_usd, "bankroll_usd")
    req = _d(kelly_fraction, "kelly_fraction")
    if req <= _Z:
        raise PredictionEdgeInputError("kelly_fraction: must be > 0")
    frac = min(req, KELLY_FRACTION_CAP)
    out: Dict[str, Any] = {"cost_per_share": None, "net_edge": None, "full_kelly": _Z, "applied_fraction": frac, "kelly_fraction_clamped": bool(req > KELLY_FRACTION_CAP),
                           "shares": Decimal(0), "stake_usd": _Z, "reason": None}
    cost = a + fee
    out["cost_per_share"] = cost
    if cost >= _ONE:
        out["reason"] = "COST_EXCEEDS_PAYOUT"
        return out
    with localcontext(_CTX):
        edge = p - cost
        out["net_edge"] = _q(edge, 10)
        if edge < _nonneg(min_net_edge, "min_net_edge") or edge <= _Z:
            out["reason"] = "EDGE_BELOW_MIN"
            return out
        full = edge / (_ONE - cost)
        out["full_kelly"] = _q(full, 10)
        budget = frac * full * bank
        if per_trade_cap_usd is not None:
            budget = min(budget, _nonneg(per_trade_cap_usd, "per_trade_cap_usd"))
        if depth_usd is not None:
            budget = min(budget, _nonneg(depth_usd, "depth_usd") * _unit(take_frac, "take_frac"))
        shares = (budget / cost).to_integral_value(rounding=ROUND_FLOOR)
        if shares < 1:
            out["reason"] = "STAKE_BELOW_ONE_CONTRACT"
            return out
        out["shares"] = shares
        out["stake_usd"] = _q(shares * cost, 4)
        out["expected_profit_usd"] = _q(shares * edge, 4)
    return out


# ---------------------------------------------------------------------------
# Calibration mechanics: Brier / reliability and a variance-inflation fitter (no resolved history exists locally)
# ---------------------------------------------------------------------------
def brier_report(history: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Brier score, Brier skill versus climatology and a 5-bin reliability table for ``[{p, outcome, p_market(optional)}]`` (exact Decimal)."""
    if not history:
        raise PredictionEdgeInputError("history is empty")
    with localcontext(_CTX):
        ps = [_unit(h["p"], "p") for h in history]
        ys = [Decimal(1) if h["outcome"] in (1, True) else Decimal(0) for h in history]
        n = Decimal(len(ps))
        brier = sum(((p - y) ** 2 for p, y in zip(ps, ys)), _Z) / n
        base = sum(ys, _Z) / n
        clim = sum(((base - y) ** 2 for y in ys), _Z) / n
        bss = None if clim == 0 else _ONE - brier / clim
        bins: List[Dict[str, Any]] = []
        for i in range(5):
            lo, hi = Decimal(i) / 5, Decimal(i + 1) / 5
            idx = [j for j, p in enumerate(ps) if (lo <= p < hi) or (i == 4 and p == _ONE)]
            if idx:
                bins.append({"bin": f"{lo}-{hi}", "n": len(idx), "mean_forecast": _q(sum((ps[j] for j in idx), _Z) / len(idx), 6),
                             "observed_frequency": _q(sum((ys[j] for j in idx), _Z) / len(idx), 6)})
        out = {"n": len(ps), "brier": _q(brier, 8), "climatology_brier": _q(clim, 8), "brier_skill_vs_climatology": None if bss is None else _q(bss, 8),
               "reliability": bins}
        if all(h.get("p_market") is not None for h in history):
            mk = sum(((_unit(h["p_market"], "p_market") - y) ** 2 for h, y in zip(history, ys)), _Z) / n
            out["market_brier"] = _q(mk, 8)
            out["brier_skill_vs_market"] = None if mk == 0 else _q(_ONE - brier / mk, 8)
    return out


def fit_spread_inflation(records: Sequence[Mapping[str, Any]], grid: Sequence[Any] = ("1.0", "1.1", "1.2", "1.3", "1.5", "1.75", "2.0")) -> Dict[str, Any]:
    """Choose the variance inflation from a fixed grid by minimum log loss over resolved ``[{mean, std, comparator, threshold, outcome}]``.

    Needs at least 30 resolved events (below that the a-priori default is kept). Deterministic; ties go to the smaller inflation.
    """
    if len(records) < 30:
        return {"status": "TOO_FEW_RESOLVED_EVENTS_DEFAULT_KEPT", "n": len(records), "spread_inflation": CALIBRATION_DEFAULTS["spread_inflation"]}
    eps = Decimal("1e-6")
    best: Optional[Tuple[Decimal, Decimal]] = None
    table: List[Dict[str, Any]] = []
    with localcontext(_CTX):
        for g in grid:
            k = _pos(g, "grid value")
            loss = _Z
            for r in records:
                lo, hi = canonical_interval(str(r["comparator"]), r["threshold"], r.get("rounding_step"))
                p = min(max(_interval_prob(_d(r["mean"], "mean"), _pos(r["std"], "std") * k, lo, hi), eps), _ONE - eps)
                loss += -(p.ln() if r["outcome"] in (1, True) else (_ONE - p).ln())
            loss /= len(records)
            table.append({"spread_inflation": k, "log_loss": _q(loss, 8)})
            if best is None or loss < best[1]:
                best = (k, loss)
    assert best is not None
    return {"status": "FITTED_ON_RESOLVED_EVENTS", "n": len(records), "spread_inflation": best[0], "log_loss": _q(best[1], 8), "grid": table}


# ---------------------------------------------------------------------------
# Live weather state re-scoring (only when fresh AND live_public)
# ---------------------------------------------------------------------------
def _weather_provenance(doc: Mapping[str, Any], sidecar_origin: Optional[str]) -> Dict[str, Any]:
    inline = doc.get("data_origin") if isinstance(doc.get("data_origin"), str) else None
    if inline is not None and sidecar_origin is not None and inline != sidecar_origin:
        status, origin = "PROVENANCE_CONFLICT_FAIL_CLOSED", None
    else:
        origin = inline or sidecar_origin
        status = "LIVE_PUBLIC_VERIFIED" if origin == LIVE_PUBLIC else ("ORIGIN_NOT_LIVE_PUBLIC" if origin else "ORIGIN_UNKNOWN_FAIL_CLOSED")
    return {"inline_data_origin": inline, "sidecar_data_origin": sidecar_origin, "effective_origin": origin, "status": status,
            "is_live_public": bool(status == "LIVE_PUBLIC_VERIFIED")}


def _bucket_sigma(buckets: Sequence[Mapping[str, Any]], probs: Mapping[str, Any]) -> Optional[Decimal]:
    """Distribution width recovered from the recorder's own bucket probabilities (inner buckets by midpoint, tails by a neighbouring width)."""
    pts: List[Tuple[Decimal, Decimal]] = []
    widths = [(_d(b["upper_bound"]) - _d(b["lower_bound"])) for b in buckets if b.get("lower_bound") is not None and b.get("upper_bound") is not None]
    if not widths:
        return None
    w = widths[0]
    for b in buckets:
        p = probs.get(str(b.get("bucket_id")))
        if p is None:
            continue
        lo = None if b.get("lower_bound") is None else _d(b["lower_bound"])
        hi = None if b.get("upper_bound") is None else _d(b["upper_bound"])
        mid = (lo + hi) / 2 if (lo is not None and hi is not None) else (hi - w / 2 if hi is not None and lo is None else lo + w / 2)
        pts.append((mid, _d(p)))
    tot = sum((p for _, p in pts), _Z)
    if tot <= _Z:
        return None
    with localcontext(_CTX):
        mu = sum((m * p for m, p in pts), _Z) / tot
        var = sum((p * (m - mu) ** 2 for m, p in pts), _Z) / tot + (w * w) / 12     # Sheppard-style bin-width term
        return var.sqrt()


def score_weather_state(doc: Mapping[str, Any], now_ms: int, *, sidecar_origin: Optional[str] = None, cfg: Optional[Mapping[str, Decimal]] = None) -> Dict[str, Any]:
    """Re-score a recorder snapshot (``apex.weather_markets.i2.v1`` aggregate) with the calibrated, conservative, Kelly-capped engine.

    Fail closed: an unverifiable hash, a stale or future-dated decision clock, or an origin that is not exactly ``live_public`` means the
    state is reported but NEVER scored as a live edge. Per-bucket and per-market caps and the daily cap are enforced deterministically.
    """
    c = dict(CALIBRATION_DEFAULTS)
    if cfg:
        c.update({k: _d(v, k) for k, v in cfg.items()})
    now = _ms(now_ms, "now_ms")
    prov = _weather_provenance(doc if isinstance(doc, Mapping) else {}, sidecar_origin)
    out: Dict[str, Any] = {"provenance": prov, "hash_verified": False, "fresh": False, "status": "NOT_SCORED", "age_ms": None, "markets": [], "totals": {}}
    if not isinstance(doc, Mapping) or doc.get("schema") != "apex.weather_markets.i2.v1":
        out["status"] = "UNSUPPORTED_SCHEMA"
        return out
    out["hash_verified"] = bool(verify_weather_snapshot(doc))
    try:
        dts = int(str(doc.get("decision_ts_ms")))
    except ValueError:
        dts = -1
    out["fresh"] = bool(0 <= dts <= now + MAX_FUTURE_SKEW_MS and now - dts <= MAX_STATE_AGE_MS)
    out["age_ms"] = (now - dts) if dts >= 0 else None
    if not out["hash_verified"]:
        out["status"] = "HASH_NOT_VERIFIED_FAIL_CLOSED"
        return out
    if not out["fresh"]:
        out["status"] = "STALE_OR_FUTURE_NOT_SCORED"
        return out
    scored_live = prov["is_live_public"]
    bankroll = _pos(c["bankroll_usd"], "bankroll_usd")
    per_market_cap = bankroll * _d(c["per_market_cap_frac"], "per_market_cap_frac")
    per_day_cap = bankroll * _d(c["per_day_cap_frac"], "per_day_cap_frac")
    day_total = _Z                                  # the daily cap is shared by every market decided on the same day, as in the recorder
    tot = {"markets": 0, "buckets": 0, "recorder_qualifying": 0, "recalibrated_qualifying": 0, "survived": 0, "dropped": 0, "added": 0,
           "vetoed_low_liquidity": 0, "vetoed_extreme_model_market_gap": 0,
           "recalibrated_stake_usd": _Z, "recorder_capped_stake_usd": _Z, "recalibrated_expected_profit_usd": _Z}
    for m in doc.get("markets") or []:
        if not isinstance(m, Mapping) or not verify_weather_snapshot(m):
            continue
        ens = m.get("ensemble") or {}
        n_members = int(ens.get("total_members") or 0)
        mus = [_d(mm["model_mean"]) for mm in ens.get("models") or [] if mm.get("model_mean") is not None]
        sigma = _bucket_sigma(m.get("bucket_evaluations") or [], ens.get("bucket_probabilities") or {})
        dis = (max(mus) - min(mus)) / sigma if (len(mus) >= 2 and sigma and sigma > _Z) else _Z
        venue = str(m.get("venue"))
        date = str(m.get("target_date_utc"))
        used = day_total
        mk_stake = mk_profit = mk_rec_stake = _Z
        rec_q = recal_q = survived = dropped = added = 0
        veto_counts: Dict[str, int] = {}
        best_edge: Optional[Decimal] = None
        for b in m.get("bucket_evaluations") or []:
            try:
                cal = calibrate_empirical_probability(b["p_ens"], max(n_members, 1), dis, c)
                sides = []
                w_model = _unit(c["model_weight_vs_market"], "model_weight_vs_market")
                liq = _nonneg(b.get("best_liquidity_usd", "0"), "best_liquidity_usd")
                for side, ask_k, fee_k, p_k in (("BUY_YES", "yes_ask", "yes_fee", "p_win_yes"), ("BUY_NO", "no_ask", "no_fee", "p_win_no")):
                    ask = _open_unit(b[ask_k], ask_k)
                    fee = max(_nonneg(b[fee_k], fee_k), kalshi_fee_per_share(ask) if venue == "kalshi" else _Z)
                    p_side = cal[p_k]
                    would_qualify = (p_side - (ask + fee)) >= _d(c["min_net_edge"], "min_net_edge")
                    veto = None
                    if liq < _d(c["min_liquidity_usd"], "min_liquidity_usd"):
                        veto = "LIQUIDITY_BELOW_MIN"
                    elif p_side / ask > _d(c["max_prob_ratio"], "max_prob_ratio"):
                        veto = "EXTREME_MODEL_MARKET_GAP"
                    if veto is not None:
                        sz = {"net_edge": None, "shares": Decimal(0), "stake_usd": _Z, "reason": veto}
                        if would_qualify:
                            veto_counts[veto] = veto_counts.get(veto, 0) + 1
                    else:
                        p_used = w_model * p_side + (_ONE - w_model) * ask          # blend toward the market's own price
                        room = max(min(per_market_cap - mk_stake, per_day_cap - used, _d(c["per_bucket_cap_usd"], "per_bucket_cap_usd")), _Z)
                        sz = binary_kelly(p_used, ask, fee, bankroll, kelly_fraction=c["kelly_fraction"], per_trade_cap_usd=room,
                                          depth_usd=liq, take_frac=c["take_frac"], min_net_edge=c["min_net_edge"])
                    sides.append((side, sz))
                best = max(sides, key=lambda s: (s[1]["net_edge"] if s[1]["net_edge"] is not None else Decimal("-9"), s[0]))
            except (PredictionEdgeInputError, KeyError, ArithmeticError):
                continue
            tot["buckets"] += 1
            recorder_q = bool(b.get("qualifies"))
            if best[1]["net_edge"] is not None and (best_edge is None or best[1]["net_edge"] > best_edge):
                best_edge = best[1]["net_edge"]
            acted = best[1]["shares"] >= 1
            rec_q += int(recorder_q)
            recal_q += int(acted)
            survived += int(recorder_q and acted)
            dropped += int(recorder_q and not acted)
            added += int((not recorder_q) and acted)
            if acted:
                mk_stake += best[1]["stake_usd"]
                mk_profit += best[1]["expected_profit_usd"]
                used += best[1]["stake_usd"]
        mk_rec_stake = _nonneg(m.get("total_market_stake_usd", "0"), "total_market_stake_usd")
        day_total = used
        out["markets"].append({"market_id": str(m.get("market_id")), "venue": venue, "station_id": str(m.get("station_id")), "metric": str(m.get("metric")),
                               "target_date_utc": date, "buckets": len(m.get("bucket_evaluations") or []), "recorder_qualifying": rec_q,
                               "recalibrated_qualifying": recal_q, "survived": survived, "dropped": dropped, "added": added,
                               "vetoed_low_liquidity": veto_counts.get("LIQUIDITY_BELOW_MIN", 0),
                               "vetoed_extreme_model_market_gap": veto_counts.get("EXTREME_MODEL_MARKET_GAP", 0),
                               "recorder_capped_stake_usd": _q(mk_rec_stake, 4), "best_net_edge": best_edge, "recalibrated_stake_usd": _q(mk_stake, 4), "recalibrated_expected_profit_usd": _q(mk_profit, 4),
                               "model_disagreement_sigma": _q(dis, 6), "ensemble_total_members": n_members})
        tot["markets"] += 1
        tot["recorder_qualifying"] += rec_q
        tot["recalibrated_qualifying"] += recal_q
        tot["survived"] += survived
        tot["dropped"] += dropped
        tot["added"] += added
        tot["vetoed_low_liquidity"] += veto_counts.get("LIQUIDITY_BELOW_MIN", 0)
        tot["vetoed_extreme_model_market_gap"] += veto_counts.get("EXTREME_MODEL_MARKET_GAP", 0)
        tot["recalibrated_stake_usd"] += mk_stake
        tot["recalibrated_expected_profit_usd"] += mk_profit
        tot["recorder_capped_stake_usd"] += mk_rec_stake
    for k in ("recalibrated_stake_usd", "recalibrated_expected_profit_usd", "recorder_capped_stake_usd"):
        tot[k] = _q(tot[k], 4)
    tot["max_day_deployed_usd"] = _q(day_total, 4)
    out["totals"] = tot
    out["status"] = "SCORED_LIVE_PUBLIC" if scored_live else "SCORED_BUT_NOT_LIVE_PUBLIC_ORIGIN_UNVERIFIED"
    out["scored_as_live_edge"] = bool(scored_live)
    return out


def build_episode_records(scored: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """One daily-episode statistics record per (target date, station, venue, metric) from a scored state. Pure."""
    rows = []
    prov = (scored.get("provenance") or {}).get("effective_origin")
    for m in scored.get("markets") or []:
        key = f"{m['target_date_utc']}|{m['station_id']}|{m['venue']}|{m['metric']}"
        rows.append({"episode_key": key, "origin": prov, "scored_as_live_edge": bool(scored.get("scored_as_live_edge")),
                     "buckets": m["buckets"], "recorder_qualifying": m["recorder_qualifying"], "recalibrated_qualifying": m["recalibrated_qualifying"],
                     "best_net_edge": m["best_net_edge"], "recalibrated_stake_usd": m["recalibrated_stake_usd"], "outcome": None,
                     "outcome_note": "pending resolution: calibration needs the realised value, which no local record holds"})
    return sorted(rows, key=lambda r: r["episode_key"])


def append_episode_log(path: Any, records: Sequence[Mapping[str, Any]], *, now_ms: int) -> Dict[str, int]:
    """Opt-in, idempotent, append-only daily episode log (one line per episode key and decision day). Never called by the snapshot builder.

    Refuses mainnet / testnet / .git paths, symlinks and a missing parent directory (it never creates directories).
    """
    p = Path(path)
    if any(part in _FORBIDDEN_STATE_PARTS for part in p.parts) or p.is_symlink() or not p.parent.is_dir():
        raise PredictionEdgeInputError("episode log path refused")
    day = time.strftime("%Y-%m-%d", time.gmtime(_ms(now_ms, "now_ms") / 1000))
    seen = set()
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                seen.add((rec.get("episode_key"), rec.get("logged_day_utc")))
            except ValueError:
                continue
    added = skipped = 0
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        for r in records:
            k = (r["episode_key"], day)
            if k in seen:
                skipped += 1
                continue
            fh.write(canonical_json({**dict(r), "logged_day_utc": day, "logged_at_ms": now_ms}) + "\n")
            seen.add(k)
            added += 1
    return {"appended": added, "skipped_duplicates": skipped}


# ---------------------------------------------------------------------------
# Cross-venue Polymarket <-> Kalshi: resolution-rule divergence guard and net-edge scorer
# ---------------------------------------------------------------------------
RULE_FIELDS: Tuple[str, ...] = ("source_authority", "station_id", "metric", "unit", "timezone", "day_definition")


def _norm(v: Any) -> Optional[str]:
    return re.sub(r"\s+", " ", v.strip()).casefold() if isinstance(v, str) and v.strip() else None


def compare_resolution_rules(rules_a: Mapping[str, Any], rules_b: Mapping[str, Any], resolution_ts_a: int, resolution_ts_b: int, *,
                             max_resolution_gap_ms: int = CROSS_VENUE_DEFAULTS["max_resolution_gap_ms"]) -> Dict[str, Any]:
    """Structured divergence check. Anything unattested or unequal is a flag; ANY flag forces ``HOLD_RESOLUTION_RISK``.

    Compared: source authority, station, metric, unit, timezone, day definition (the attested fields), the canonical event interval
    (so ``>= 55`` and ``> 54`` on whole degrees match), and the gap between the two resolution clocks. Rule text is never trusted for an
    equality claim; a missing field is ``RULES_NOT_ATTESTED``, never assumed equal.
    """
    flags: List[str] = []
    ra = rules_a if isinstance(rules_a, Mapping) else {}
    rb = rules_b if isinstance(rules_b, Mapping) else {}
    for f in RULE_FIELDS:
        va, vb = _norm(ra.get(f)), _norm(rb.get(f))
        if va is None or vb is None:
            flags.append(f"RULES_NOT_ATTESTED:{f}")
        elif va != vb:
            flags.append(f"{f.upper()}_MISMATCH")
    interval_a = interval_b = None
    try:
        interval_a = _rule_interval(ra)
        interval_b = _rule_interval(rb)
    except PredictionEdgeInputError:
        flags.append("RULES_NOT_ATTESTED:event_interval")
    if interval_a is not None and interval_b is not None and interval_a != interval_b:
        flags.append("EVENT_INTERVAL_MISMATCH")
    gap = abs(_ms(resolution_ts_a, "resolution_ts_a") - _ms(resolution_ts_b, "resolution_ts_b"))
    if gap > max_resolution_gap_ms:
        flags.append("RESOLUTION_TIME_GAP")
    flags = sorted(set(flags))
    return {"flags": flags, "blocking": bool(flags), "classification": "HOLD_RESOLUTION_RISK" if flags else "RULES_ATTESTED_MATCH",
            "resolution_gap_ms": gap}


def _rule_interval(rules: Mapping[str, Any]) -> Tuple[Optional[Decimal], Optional[Decimal]]:
    if rules.get("interval_lo") is not None or rules.get("interval_hi") is not None:
        lo = None if rules.get("interval_lo") is None else _d(rules["interval_lo"], "interval_lo")
        hi = None if rules.get("interval_hi") is None else _d(rules["interval_hi"], "interval_hi")
        return (lo, hi)
    if rules.get("comparator") is None or rules.get("threshold") is None:
        raise PredictionEdgeInputError("rules carry no event interval")
    return canonical_interval(str(rules["comparator"]), rules["threshold"], rules.get("rounding_step"))


def _coerce_cross_quote(q: Mapping[str, Any], now_ms: int, max_age_ms: int) -> Dict[str, Any]:
    if not isinstance(q, Mapping):
        raise PredictionEdgeInputError("quote must be a mapping")
    venue = _text(q.get("venue"), "venue").lower()
    if venue not in VENUES:
        raise PredictionEdgeInputError("venue must be polymarket or kalshi")
    ts, res = _ms(q.get("ts_ms"), "ts_ms"), _ms(q.get("resolution_ts_ms"), "resolution_ts_ms")
    if ts > now_ms:
        raise PredictionEdgeInputError("future_quote")
    if now_ms - ts > max_age_ms:
        raise PredictionEdgeInputError("stale_quote")
    if res <= now_ms:
        raise PredictionEdgeInputError("expired_event")
    return {"venue": venue, "market_id": _text(q.get("market_id"), "market_id"), "yes_ask": _open_unit(q.get("yes_ask"), "yes_ask"),
            "no_ask": _open_unit(q.get("no_ask"), "no_ask"), "depth_usd": _pos(q.get("depth_usd"), "depth_usd"), "ts_ms": ts, "resolution_ts_ms": res,
            "rules": dict(q.get("rules") or {})}


def score_cross_venue_pair(quote_a: Mapping[str, Any], quote_b: Mapping[str, Any], *, now_ms: int, opportunity_cost_apr_pct: Any = None,
                           cfg: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Net edge of buying the complement basket across Polymarket and Kalshi, after fees and capital-lock cost, behind the divergence guard.

    Both orientations (YES here + NO there, and the reverse) are priced with whole contracts and order-level fees. The basket pays $1 per
    contract only if both venues resolve the event the same way, so the worst case (both legs lose) is always reported beside the best case
    and ``riskless_claimed`` is permanently ``False``. The class is ``ARB_CANDIDATE_RULES_ATTESTED_MATCH`` only when every rule field is
    attested and equal AND the edge clears the resolution buffer, the minimum edge and the R1 opportunity cost.
    """
    c = dict(CROSS_VENUE_DEFAULTS)
    if cfg:
        c.update(cfg)
    now = _ms(now_ms, "now_ms")
    a = _coerce_cross_quote(quote_a, now, int(c["max_quote_age_ms"]))
    b = _coerce_cross_quote(quote_b, now, int(c["max_quote_age_ms"]))
    if a["venue"] == b["venue"]:
        raise PredictionEdgeInputError("a cross-venue pair needs two different venues")
    guard = compare_resolution_rules(a["rules"], b["rules"], a["resolution_ts_ms"], b["resolution_ts_ms"], max_resolution_gap_ms=int(c["max_resolution_gap_ms"]))
    opp = _d(opportunity_cost_apr_pct, "opportunity_cost_apr_pct") if opportunity_cost_apr_pct is not None else ASSUMED_OPPORTUNITY_COST_APR_PCT
    opp_assumed = opportunity_cost_apr_pct is None
    days = Decimal(max(a["resolution_ts_ms"], b["resolution_ts_ms"]) - now) / Decimal(_DAY_MS)       # capital is locked until the later resolution
    legs_best: Optional[Dict[str, Any]] = None
    fee_kw = {"polymarket_taker_fee_bp": c["polymarket_taker_fee_bp"], "polymarket_gas_usd": c["polymarket_gas_usd"]}
    with localcontext(_CTX):
        for yes_q, no_q in ((a, b), (b, a)):
            unit_cost = yes_q["yes_ask"] + no_q["no_ask"]
            n_max = min(yes_q["depth_usd"] / yes_q["yes_ask"], no_q["depth_usd"] / no_q["no_ask"], _d(c["max_basket_usd"]) / unit_cost)
            n = n_max.to_integral_value(rounding=ROUND_FLOOR)
            while n >= 1:
                fees = venue_fee_usd(yes_q["venue"], yes_q["yes_ask"], n, **fee_kw) + venue_fee_usd(no_q["venue"], no_q["no_ask"], n, **fee_kw)
                outlay = n * unit_cost + fees
                if outlay <= _d(c["max_basket_usd"]) or n == 1:
                    break
                n -= 1
            if n < 1:
                cand = {"orientation": f"YES@{yes_q['venue']}+NO@{no_q['venue']}", "contracts": Decimal(0), "net_edge_bp": None}
            else:
                profit = n - outlay
                edge_bp = profit / outlay * _TEN4
                ann = (profit / outlay) * 100 * Decimal(365) / days if days > 0 else None
                cand = {"orientation": f"YES@{yes_q['venue']}+NO@{no_q['venue']}", "contracts": n, "price_sum": _q(unit_cost, 6), "fees_usd": _q(fees, 4),
                        "outlay_usd": _q(outlay, 4), "profit_if_rules_match_usd": _q(profit, 4), "worst_case_loss_usd": _q(outlay, 4),
                        "net_edge_bp": _q(edge_bp, 4), "annualized_pct": None if ann is None else _q(ann, 4),
                        "excess_over_opportunity_cost_apr_pct": None if ann is None else _q(ann - opp, 4)}
            if legs_best is None or (cand["net_edge_bp"] is not None and (legs_best["net_edge_bp"] is None or cand["net_edge_bp"] > legs_best["net_edge_bp"])):
                legs_best = cand
    assert legs_best is not None
    buffer_bp = _d(c["resolution_risk_buffer_bp"], "resolution_risk_buffer_bp")
    if guard["blocking"]:
        cls = "HOLD_RESOLUTION_RISK"
    elif (legs_best["net_edge_bp"] is not None and legs_best["net_edge_bp"] - buffer_bp >= _d(c["min_net_edge_bp"])
          and legs_best["excess_over_opportunity_cost_apr_pct"] is not None and legs_best["excess_over_opportunity_cost_apr_pct"] >= _d(c["min_excess_apr_pct"])):
        cls = "ARB_CANDIDATE_RULES_ATTESTED_MATCH"
    else:
        cls = "NO_EDGE_AFTER_FEES_BUFFER_AND_CAPITAL_LOCK"
    return {"classification": cls, "riskless_claimed": False, "guard": guard, "best": legs_best, "days_to_resolution": _q(days, 4),
            "opportunity_cost_apr_pct": opp, "opportunity_cost_assumed": opp_assumed, "resolution_risk_buffer_bp": buffer_bp,
            "market_a": a["market_id"], "market_b": b["market_id"]}


def opportunity_cost_from_rate_map(doc: Any, now_ms: int, max_age_ms: int = 3_600_000) -> Dict[str, Any]:
    """R1 USD opportunity cost: the best UNLEVERED lend rate in a fresh ``apex.usd_rate_map.v1`` (T-bill benchmark, DeFi lending, yield stable).

    Perp funding carry and basis are directional or levered and never count. Stale, future-dated or malformed -> ``available`` False.
    """
    out: Dict[str, Any] = {"available": False, "apr_pct": None, "source_quote_id": None, "age_ms": None}
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != "apex.usd_rate_map.v1":
            return out
        ts = _ms(doc.get("as_of_ms"), "as_of_ms")
        out["age_ms"] = now_ms - ts
        if ts > now_ms + MAX_FUTURE_SKEW_MS or now_ms - ts > max_age_ms:
            return out
        best: Optional[Tuple[Decimal, str]] = None
        for q in doc.get("rate_quotes") or []:
            if q.get("category") in ("TRADFI_BENCHMARK", "DEFI_LENDING", "YIELD_STABLE") and q.get("effective_lend_carry_apr_pct") is not None:
                v = _d(q["effective_lend_carry_apr_pct"], "effective_lend_carry_apr_pct")
                if best is None or v > best[0]:
                    best = (v, str(q.get("quote_id")))
        if best is not None:
            out.update(available=True, apr_pct=best[0], source_quote_id=best[1])
    except PredictionEdgeInputError:
        return {"available": False, "apr_pct": None, "source_quote_id": None, "age_ms": None}
    return out


def pair_weather_venues(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Which recorded Polymarket and Kalshi weather markets describe the same station, date and metric, and how many buckets are IDENTICAL events.

    Identical means the same canonical interval ``[lo, hi)``. A one-degree offset between the two venues' band edges is a different event
    and is counted as a partial overlap, never as a hedge.
    """
    groups: Dict[Tuple[str, str, str], Dict[str, List[Mapping[str, Any]]]] = {}
    for m in doc.get("markets") or []:
        if isinstance(m, Mapping) and m.get("venue") in VENUES:
            groups.setdefault((str(m.get("station_id")), str(m.get("target_date_utc")), str(m.get("metric"))), {}).setdefault(str(m["venue"]), []).append(m)
    pairs = exact = partial = 0
    classes: Dict[str, int] = {}
    for (_, _, _), by_v in sorted(groups.items()):
        if "polymarket" not in by_v or "kalshi" not in by_v:
            continue
        pairs += 1
        for pm in by_v["polymarket"]:
            for km in by_v["kalshi"]:
                ia = [(None if b.get("lower_bound") is None else _d(b["lower_bound"]), None if b.get("upper_bound") is None else _d(b["upper_bound"]))
                      for b in pm.get("bucket_evaluations") or []]
                ib = [(None if b.get("lower_bound") is None else _d(b["lower_bound"]), None if b.get("upper_bound") is None else _d(b["upper_bound"]))
                      for b in km.get("bucket_evaluations") or []]
                for x in ia:
                    for y in ib:
                        if x == y:
                            exact += 1
                        elif _overlaps(x, y):
                            partial += 1
        classes["HOLD_RESOLUTION_RISK"] = classes.get("HOLD_RESOLUTION_RISK", 0) + 1     # the recorder carries no attested resolution rules
    return {"venue_pair_groups": pairs, "exact_identical_buckets": exact, "partial_overlap_bucket_pairs": partial,
            "classification_counts": classes,
            "rules_attested": False,
            "note": "The recorder does not carry either venue's resolution source, timezone or day definition, so no pair can be ruled riskless."}


def _overlaps(x: Tuple[Optional[Decimal], Optional[Decimal]], y: Tuple[Optional[Decimal], Optional[Decimal]]) -> bool:
    lo = max([v for v in (x[0], y[0]) if v is not None], default=None)
    hi = min([v for v in (x[1], y[1]) if v is not None], default=None)
    return lo is None or hi is None or lo < hi


# ---------------------------------------------------------------------------
# H16: fast public-source latency scorer (pure, causal, official public sources only)
# ---------------------------------------------------------------------------
H16_KINDS: Tuple[str, ...] = ("RUNNING_MAX_GE", "LATEST_GE")


def official_source_guard(obs: Mapping[str, Any]) -> Dict[str, Any]:
    """Hard Line 1: only OFFICIAL, PUBLIC, verifiable observations may drive a decision. Returns ``{ok, code}``; never raises.

    Refused: any visibility other than ``PUBLIC_OFFICIAL``, an unverifiable source, an unknown feed category, a receipt that precedes the
    official publication (acausal clocks), or a non-finite value. Nothing here can be satisfied by non-public information.
    """
    try:
        if not isinstance(obs, Mapping):
            return {"ok": False, "code": "MALFORMED"}
        if obs.get("source_visibility") != H16_ALLOWED_VISIBILITY:
            return {"ok": False, "code": "NON_PUBLIC_SOURCE_REJECTED"}
        if obs.get("is_publicly_verifiable") is not True:
            return {"ok": False, "code": "UNVERIFIABLE_SOURCE_REJECTED"}
        if obs.get("feed_category") not in H16_FEED_CATEGORIES:
            return {"ok": False, "code": "UNKNOWN_FEED_CATEGORY_REJECTED"}
        pub, rcv = _ms(obs.get("published_ts_ms"), "published_ts_ms"), _ms(obs.get("received_ts_ms"), "received_ts_ms")
        if rcv < pub:
            return {"ok": False, "code": "RECEIPT_BEFORE_PUBLICATION_ACAUSAL"}
        _d(obs.get("value"), "value")
        return {"ok": True, "code": "OK"}
    except PredictionEdgeInputError:
        return {"ok": False, "code": "MALFORMED"}


def latency_edge_series(t_ms: np.ndarray, obs_value: np.ndarray, ask_yes: np.ndarray, ask_no: np.ndarray, *, kind: str = "RUNNING_MAX_GE",
                        threshold: float = 60.0, window_end_ms: Optional[int] = None, fee_per_share: float = H16_DEFAULTS["fee_per_share"],
                        min_net_edge: float = H16_DEFAULTS["min_net_edge"], max_quote_age_ms: int = H16_DEFAULTS["max_quote_age_ms"],
                        max_window_ms: int = H16_DEFAULTS["max_window_ms"], revision_haircut: float = H16_DEFAULTS["revision_haircut"]) -> np.ndarray:
    """Row-by-row decision on a merged event timeline. Row i uses ONLY rows 0..i (``t_ms`` is strictly the clock, never shuffled).

    ``obs_value[i]`` is finite only on rows where an official observation was RECEIVED; ``ask_yes`` / ``ask_no`` are finite only on rows where a
    quote was seen (the last seen quote is carried and ages). The public outcome is deterministic only when the official record already decides
    it: ``RUNNING_MAX_GE`` is certain YES once any received reading is >= the threshold (certain NO only after ``window_end_ms``), ``LATEST_GE``
    once the released value is on record. Columns: [p_public, side(+1 YES / -1 NO / 0), net_edge, lag_ms, decision].
    """
    if kind not in H16_KINDS:
        raise PredictionEdgeInputError("kind must be RUNNING_MAX_GE or LATEST_GE")
    t = np.asarray(t_ms, dtype=np.int64)
    n = t.shape[0]
    if not (np.asarray(obs_value).shape == (n,) == np.asarray(ask_yes).shape == np.asarray(ask_no).shape):
        raise PredictionEdgeInputError("timeline arrays must have equal length")
    if n > 1 and np.any(np.diff(t) < 0):
        raise PredictionEdgeInputError("timeline must be non-decreasing")
    ov, ay, an = (np.asarray(a, dtype=np.float64) for a in (obs_value, ask_yes, ask_no))
    out = np.full((n, 5), np.nan)
    out[:, 1] = 0.0
    out[:, 4] = 0.0
    agg = float("nan")
    decided_at: Optional[int] = None
    decided_p = float("nan")
    last_y = last_n = float("nan")
    last_q_t: Optional[int] = None
    for i in range(n):
        if math.isfinite(ov[i]):
            if kind == "RUNNING_MAX_GE":
                agg = ov[i] if not math.isfinite(agg) else max(agg, ov[i])
            else:
                agg = ov[i]
            if decided_at is None and math.isfinite(agg) and agg >= threshold:
                decided_at, decided_p = int(t[i]), 1.0 - revision_haircut          # official reading already on record; haircut for a later revision
            elif kind == "LATEST_GE" and decided_at is None and math.isfinite(agg):
                decided_at, decided_p = int(t[i]), 0.0 + revision_haircut          # an official released value below the strike decides NO
        if math.isfinite(ay[i]) and math.isfinite(an[i]):
            last_y, last_n, last_q_t = ay[i], an[i], int(t[i])
        if kind == "RUNNING_MAX_GE" and decided_at is None and window_end_ms is not None and int(t[i]) >= window_end_ms and math.isfinite(agg):
            decided_at, decided_p = int(t[i]), 0.0 + revision_haircut              # the window has closed and the official max never reached the threshold
        if decided_at is None:
            continue
        out[i, 0] = decided_p
        out[i, 3] = float(int(t[i]) - decided_at)
        if last_q_t is None or int(t[i]) - last_q_t > max_quote_age_ms or int(t[i]) - decided_at > max_window_ms:
            continue
        e_yes = decided_p - (last_y + fee_per_share)
        e_no = (1.0 - decided_p) - (last_n + fee_per_share)
        side, edge = (1.0, e_yes) if e_yes >= e_no else (-1.0, e_no)
        out[i, 1], out[i, 2] = side, edge
        out[i, 4] = 1.0 if edge >= min_net_edge else 0.0
    return out


def leaky_latency_edge_series(t_ms: np.ndarray, obs_value: np.ndarray, ask_yes: np.ndarray, ask_no: np.ndarray, **kw: Any) -> np.ndarray:
    """DELIBERATELY LEAKY negative control: every row also sees the NEXT row's official reading and quote (a one-row look-ahead).
    The causal proof must reject it at a decision boundary; a proof that passes it is vacuous."""
    def nxt(a: np.ndarray) -> np.ndarray:
        a = np.asarray(a, dtype=np.float64)
        return np.concatenate([a[1:], a[-1:]])
    return latency_edge_series(t_ms, nxt(obs_value), nxt(ask_yes), nxt(ask_no), **kw)


def build_latency_timeline(observations: Sequence[Mapping[str, Any]], quotes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Merge validated official observations and quotes into causal arrays. Quotes sort BEFORE observations at an identical millisecond
    (no same-millisecond edge). Rejected observations are counted by reason code and never reach a decision."""
    rows: List[Tuple[int, int, float, float, float]] = []
    rejected: Dict[str, int] = {}
    for o in observations:
        g = official_source_guard(o)
        if not g["ok"]:
            rejected[g["code"]] = rejected.get(g["code"], 0) + 1
            continue
        rows.append((int(o["received_ts_ms"]), 1, float(_d(o["value"])), math.nan, math.nan))
    qrej = 0
    for q in quotes:
        try:
            ts = _ms(q["ts_ms"], "ts_ms")
            rows.append((ts, 0, math.nan, float(_open_unit(q["yes_ask"], "yes_ask")), float(_open_unit(q["no_ask"], "no_ask"))))
        except (PredictionEdgeInputError, KeyError):
            qrej += 1
    rows.sort(key=lambda r: (r[0], r[1]))
    return {"t_ms": np.array([r[0] for r in rows], dtype=np.int64), "obs_value": np.array([r[2] for r in rows]),
            "ask_yes": np.array([r[3] for r in rows]), "ask_no": np.array([r[4] for r in rows]),
            "rejected_observations": dict(sorted(rejected.items())), "rejected_quotes": qrej}


def h16_fixture() -> Dict[str, Any]:
    """Deterministic labelled FIXTURE (not a market): a station running-max episode against a lagging YES ask. Used for the engine and its proof only."""
    base = 1_796_000_000_000
    obs = [{"source_visibility": H16_ALLOWED_VISIBILITY, "is_publicly_verifiable": True, "feed_category": "OFFICIAL_WEATHER_STATION",
            "published_ts_ms": base + dt - 20_000, "received_ts_ms": base + dt, "value": str(v)}
           for dt, v in ((0, "52.0"), (3_600_000, "55.0"), (7_200_000, "58.0"), (10_800_000, "60.9"), (14_400_000, "59.0"))]
    quotes = []
    for k in range(0, 15_400_000, 120_000):
        after = k >= 10_800_000 + 600_000                      # the market takes ten minutes to reprice the official 60.9 print
        yes = "0.97" if after else ("0.62" if k >= 10_800_000 else "0.35")
        quotes.append({"ts_ms": base + k, "yes_ask": yes, "no_ask": str(Decimal("1.00") - Decimal(yes) + Decimal("0.01"))})
    return {"observations": obs, "quotes": quotes, "threshold": 60.0, "kind": "RUNNING_MAX_GE", "window_end_ms": base + 14_400_000, "base_ms": base,
            "bad_observations": [
                {**obs[0], "source_visibility": "PRIVATE_LEAK"}, {**obs[0], "is_publicly_verifiable": False},
                {**obs[0], "feed_category": "PAID_VENDOR_PREVIEW"}, {**obs[0], "received_ts_ms": obs[0]["published_ts_ms"] - 1}]}


def _h16_run(fix: Mapping[str, Any]) -> Tuple[Dict[str, Any], np.ndarray]:
    tl = build_latency_timeline(fix["observations"], fix["quotes"])
    out = latency_edge_series(tl["t_ms"], tl["obs_value"], tl["ask_yes"], tl["ask_no"], kind=fix["kind"], threshold=fix["threshold"], window_end_ms=fix["window_end_ms"])
    return tl, out


def h16_episode_summary(fix: Mapping[str, Any]) -> Dict[str, Any]:
    """Episode statistics for one fixture timeline, exact Decimal on the wire: first official decision, first actionable tick and how long the ask lagged."""
    tl, out = _h16_run(fix)
    dec = np.flatnonzero(out[:, 4] == 1.0)
    determined = np.flatnonzero(np.isfinite(out[:, 0]))
    res: Dict[str, Any] = {"timeline_rows": int(len(tl["t_ms"])), "rejected_observations": tl["rejected_observations"], "rejected_quotes": tl["rejected_quotes"],
                           "decision_rows": int(dec.size), "origin": "SYNTHETIC_FIXTURE", "pnl_claimed": False}
    if determined.size:
        t0 = int(tl["t_ms"][determined[0]])
        res["official_decision_ms_after_start"] = t0 - int(fix["base_ms"])
        if dec.size:
            first = int(dec[0])
            res["first_actionable_lag_ms"] = int(tl["t_ms"][first] - t0)
            res["last_actionable_lag_ms"] = int(tl["t_ms"][int(dec[-1])] - t0)
            res["first_actionable_net_edge"] = _fd(out[first, 2], 6)
            res["first_actionable_side"] = "BUY_YES" if out[first, 1] > 0 else "BUY_NO"
    return res


def _h16_proof() -> Dict[str, Any]:
    fix = h16_fixture()
    tl = build_latency_timeline(fix["observations"], fix["quotes"])
    t = tl["t_ms"]
    kw = dict(kind=fix["kind"], threshold=fix["threshold"], window_end_ms=fix["window_end_ms"])

    def causal(obs_value: np.ndarray, ask_yes: np.ndarray, ask_no: np.ndarray) -> np.ndarray:
        return latency_edge_series(t, obs_value, ask_yes, ask_no, **kw)

    def leaky(obs_value: np.ndarray, ask_yes: np.ndarray, ask_no: np.ndarray) -> np.ndarray:
        return leaky_latency_edge_series(t, obs_value, ask_yes, ask_no, **kw)

    inputs = {"obs_value": tl["obs_value"], "ask_yes": tl["ask_yes"], "ask_no": tl["ask_no"]}
    pf = causal_proof(causal, inputs, event_col=4, cut_frac=0.6, origin="SYNTHETIC_FIXTURE")
    lk = causal_proof(leaky, inputs, event_col=4, cut_frac=0.6, origin="SYNTHETIC_FIXTURE")
    pf["leaky_scorer_detected"] = bool(lk["mismatched_cuts"] > 0)                            # a real prefix-digest mismatch on the leaky scorer
    pf["leaky_scorer_mismatched_cuts"] = lk["mismatched_cuts"]
    pf["causal_and_controls_ok"] = bool(pf["passed"] and pf["negative_control_detected"] and pf["leaky_scorer_detected"])
    return pf


# ---------------------------------------------------------------------------
# Calibration mechanics fixture (synthetic; shows the fitter recovers a known inflation, never reports a real score)
# ---------------------------------------------------------------------------
def calibration_fixture(n: int = 400, true_inflation: float = 1.5, seed: int = 11) -> List[Dict[str, Any]]:
    """Synthetic resolved events drawn from a Normal whose true spread is ``true_inflation`` times the forecast std. A test fixture, not weather."""
    rng = np.random.default_rng(seed)
    rows = []
    for _ in range(n):
        mean = float(np.round(rng.uniform(30, 80), 1))
        std = float(np.round(rng.uniform(1.5, 3.5), 2))
        thr = float(np.round(mean + rng.uniform(-4, 4)))
        truth = mean + rng.normal(0.0, std * true_inflation)
        rows.append({"mean": str(mean), "std": str(std), "comparator": "GE", "threshold": str(thr), "rounding_step": "1", "outcome": int(round(truth) >= thr)})
    return rows


# ---------------------------------------------------------------------------
# Snapshot and verifier
# ---------------------------------------------------------------------------
def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return time.time_ns() // 1_000_000
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (epoch milliseconds)")
    return now_ms


def _audit_baseline(state: Optional[Path]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"available": False, "pillar_id": PILLAR_ID, "maturity_score_0_100": None, "gap_named": None}
    if state is None:
        return out
    doc = _read_strict_json(state / "estate_verticals_gap_audit.json")
    if not isinstance(doc, Mapping):
        return out
    for row in doc.get("pillars") or []:
        if isinstance(row, Mapping) and row.get("pillar_id") == PILLAR_ID:
            try:
                score = Decimal(str(row.get("maturity_score_0_100")))
                out.update(available=True, maturity_score_0_100=score if score.is_finite() else None)
            except Exception:  # noqa: BLE001
                out.update(available=True)
            gap = row.get("highest_impact_next_upgrade")
            out["gap_named"] = str(gap)[:240] if isinstance(gap, str) else None
            break
    return out


def build_prediction_weather_edge_snapshot(*, state_dir: Any = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Build the sealed P11 snapshot. Read-only and fully offline. ``state_dir`` defaults to the repo's ``state`` (or the main checkout's in a
    worktree; ``APEX_STATE_DIR`` overrides). Missing inputs degrade to the engine-and-proof-only form; nothing is ever invented."""
    now = _normalize_now_ms(now_ms)
    state = _discover_dir(state_dir, "APEX_STATE_DIR", "state")
    if state is not None and any(part in _FORBIDDEN_STATE_PARTS for part in state.parts):
        state = None
    weather = _read_strict_json(state / "weather_markets.json") if state is not None else None
    vm = _read_strict_json(state / "venue_measurements.json") if state is not None else None
    rate_map = _read_strict_json(state / "usd_rate_map.json") if state is not None else None
    sidecar = None
    if isinstance(vm, Mapping) and isinstance(vm.get("recorders_provenance"), Mapping):
        v = vm["recorders_provenance"].get("i2_weather_markets")
        sidecar = v if isinstance(v, str) else None
    live: Dict[str, Any]
    if isinstance(weather, Mapping):
        live = score_weather_state(weather, now, sidecar_origin=sidecar)
    else:
        live = {"provenance": _weather_provenance({}, sidecar), "hash_verified": False, "fresh": False, "status": "NO_WEATHER_STATE_FILE", "age_ms": None,
                "markets": [], "totals": {}}
    opp = opportunity_cost_from_rate_map(rate_map, now)
    venues = pair_weather_venues(weather) if isinstance(weather, Mapping) else {
        "venue_pair_groups": 0, "exact_identical_buckets": 0, "partial_overlap_bucket_pairs": 0, "classification_counts": {}, "rules_attested": False,
        "note": "No weather state file was available."}
    # worked cross-venue example on an attested FIXTURE so the guard and the fee schedules are shown end to end (not a market)
    rules = {"source_authority": "fixture-authority", "station_id": "FIXT", "metric": "TMAX", "unit": "F", "timezone": "America/New_York",
             "day_definition": "LOCAL_CALENDAR_DAY", "comparator": "GE", "threshold": "55", "rounding_step": "1"}
    qa = {"venue": "polymarket", "market_id": "fixture-pm", "yes_ask": "0.40", "no_ask": "0.60", "depth_usd": "400", "ts_ms": now - 1_000,
          "resolution_ts_ms": now + 7 * _DAY_MS, "rules": rules}
    qb = {"venue": "kalshi", "market_id": "fixture-ka", "yes_ask": "0.45", "no_ask": "0.52", "depth_usd": "400", "ts_ms": now - 1_000,
          "resolution_ts_ms": now + 7 * _DAY_MS, "rules": {**rules, "comparator": "GT", "threshold": "54"}}
    opp_apr = opp["apr_pct"] if opp["available"] else None
    attested = score_cross_venue_pair(qa, qb, now_ms=now, opportunity_cost_apr_pct=opp_apr)
    diverged = score_cross_venue_pair(qa, {**qb, "rules": {**qb["rules"], "timezone": "UTC", "source_authority": "other-authority"}}, now_ms=now,
                                      opportunity_cost_apr_pct=opp_apr)
    fix = h16_fixture()
    h16_summary = h16_episode_summary(fix)
    h16_proof = _h16_proof()
    calib_fix = calibration_fixture()
    fit = fit_spread_inflation(calib_fix)
    fit_slim = {k: v for k, v in fit.items() if k != "grid"}
    rec = brier_report([{"p": _q(_interval_prob(_d(r["mean"]), _d(r["std"]) * Decimal("1.5"), *canonical_interval(r["comparator"], r["threshold"], r["rounding_step"])), 6),
                         "outcome": r["outcome"]} for r in calib_fix[:200]])
    episodes = build_episode_records(live) if live.get("markets") else []
    totals = live.get("totals") or {}
    headline = (f"Weather state {live['status']} (origin {live['provenance']['effective_origin']}); "
                f"{venues['exact_identical_buckets']} identical cross-venue buckets, every pair held for unattested resolution rules; "
                f"H16 scorer and ensemble calibrator built with causal proofs; no resolved history exists, so no calibration score or P&L is claimed.")
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "pillar_id": PILLAR_ID, "generated_at_ms": now, "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "hard_lines_1_5_clean": True,
        "offline_only": True, "audit_baseline": _audit_baseline(state),
        "inputs": {"state_present": state is not None, "weather_state_present": isinstance(weather, Mapping), "rate_map_present": isinstance(rate_map, Mapping),
                   "logical_root": "state"},
        "calibration": {"status": "NO_RESOLVED_HISTORY_DEFAULTS_ONLY", "defaults": {k: v for k, v in CALIBRATION_DEFAULTS.items()},
                        "kelly_fraction_cap": KELLY_FRACTION_CAP, "default_note": "Defaults are fixed a priori; no resolved weather outcome exists on this PC to fit them.",
                        "mechanics_check": {"origin": "SYNTHETIC_FIXTURE", "true_inflation": Decimal("1.5"), "fit": fit_slim,
                                            "reliability_at_true_inflation": {k: rec[k] for k in ("n", "brier", "climatology_brier", "brier_skill_vs_climatology")},
                                            "note": "Shows the fitter recovers a known spread on simulated events; it is not a weather score."}},
        "weather_live": {"status": live["status"], "provenance": live["provenance"], "hash_verified": live["hash_verified"], "fresh": live["fresh"],
                         "age_ms": live["age_ms"], "scored_as_live_edge": bool(live.get("scored_as_live_edge")), "totals": totals, "markets": live["markets"],
                         "episode_records": episodes,
                         "note": "A state is scored as a live edge only when fresh, hash-verified and its origin is exactly live_public."},
        "cross_venue": {"weather_pairing": venues,
                        "opportunity_cost": {"available": opp["available"], "apr_pct": opp["apr_pct"], "source_quote_id": opp["source_quote_id"], "age_ms": opp["age_ms"],
                                             "assumed_fallback_apr_pct": ASSUMED_OPPORTUNITY_COST_APR_PCT},
                        "fee_schedules": {"kalshi": "0.07 * P * (1 - P) per contract, rounded up to the cent once per order",
                                          "polymarket": "configured taker bp (default 0) plus configured gas (default 0); the recorder's own flat 0.01 per share is kept as the floor when higher"},
                        "worked_example": {"origin": "SYNTHETIC_FIXTURE", "rules_attested_equal": {k: attested[k] for k in ("classification", "riskless_claimed", "days_to_resolution", "best", "guard")},
                                           "rules_diverged": {k: diverged[k] for k in ("classification", "riskless_claimed", "best", "guard")}}},
        "h16": {"policy": {"allowed_visibility": H16_ALLOWED_VISIBILITY, "feed_categories": sorted(H16_FEED_CATEGORIES),
                           "statement": "Official, public, verifiable sources only; receipt must not precede publication; nothing non-public can pass the guard."},
                "fixture_run": h16_summary, "causal_proof": h16_proof,
                "real_data": {"status": "NO_LOCAL_TAPE_ENGINE_BUILT_ONLY", "note": "No recorded official-feed plus market-book history exists on this PC; no edge or latency is claimed from real data."}},
        "summary": {"weather_status": live["status"], "weather_scored_as_live_edge": bool(live.get("scored_as_live_edge")),
                    "weather_markets_scored": int(totals.get("markets", 0)) if totals else 0,
                    "cross_venue_exact_identical_buckets": venues["exact_identical_buckets"], "riskless_pairs_claimed": 0,
                    "h16_causal_proof_passed": bool(h16_proof["causal_and_controls_ok"]), "real_data_edge_claimed": False, "honest_headline": headline},
        "honesty": {"no_pnl_claimed_without_real_series": True, "resolution_rules_never_assumed": True, "kelly_cap": KELLY_FRACTION_CAP,
                    "non_public_sources_rejected": True, "promotion_requires_registration": True},
    }
    _assert_viewer_safe(doc)
    doc["snapshot_sha256"] = compute_snapshot_sha256(doc)
    return doc


def verify_prediction_weather_edge_snapshot(doc: Any) -> bool:
    """True only for an untampered snapshot of this exact schema whose parts agree with its summary. Never raises."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if (doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False or doc.get("viewer_safe") is not True
                or doc.get("hard_lines_1_5_clean") is not True or doc.get("execution_mode") != EXECUTION_MODE):
            return False
        claimed = doc.get("snapshot_sha256")
        if not isinstance(claimed, str) or len(claimed) != 64 or not hmac.compare_digest(claimed, compute_snapshot_sha256(doc)):
            return False
        summ, wl, cv, h16, cal = doc.get("summary"), doc.get("weather_live"), doc.get("cross_venue"), doc.get("h16"), doc.get("calibration")
        if not all(isinstance(x, Mapping) for x in (summ, wl, cv, h16, cal)):
            return False
        if summ.get("riskless_pairs_claimed") != 0 or summ.get("real_data_edge_claimed") is not False:
            return False
        # a live edge claim requires every fail-closed gate to have held
        prov = wl.get("provenance") or {}
        if wl.get("scored_as_live_edge") is True and not (prov.get("is_live_public") is True and prov.get("effective_origin") == LIVE_PUBLIC
                                                         and wl.get("hash_verified") is True and wl.get("fresh") is True):
            return False
        if summ.get("weather_scored_as_live_edge") is not bool(wl.get("scored_as_live_edge")) or summ.get("weather_status") != wl.get("status"):
            return False
        if summ.get("cross_venue_exact_identical_buckets") != (cv.get("weather_pairing") or {}).get("exact_identical_buckets"):
            return False
        ex = cv.get("worked_example") or {}
        for key in ("rules_attested_equal", "rules_diverged"):
            blk = ex.get(key) or {}
            if blk.get("riskless_claimed") is not False:
                return False
        if (ex.get("rules_diverged") or {}).get("classification") != "HOLD_RESOLUTION_RISK":
            return False
        proof = h16.get("causal_proof") or {}
        ok = bool(proof.get("passed") is True and proof.get("negative_control_detected") is True and proof.get("leaky_scorer_detected") is True)
        if proof.get("causal_and_controls_ok") is not ok or summ.get("h16_causal_proof_passed") is not ok:
            return False
        if (h16.get("policy") or {}).get("allowed_visibility") != H16_ALLOWED_VISIBILITY:
            return False
        if Decimal(str(cal.get("kelly_fraction_cap"))) > KELLY_FRACTION_CAP:
            return False
        for m in wl.get("markets") or []:
            if Decimal(str(m.get("recalibrated_stake_usd"))) < _Z:
                return False
        _assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 40-I P11 prediction / weather live-edge engines (read-only, paper/shadow only)")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--now-ms", type=int, default=None)
    ap.add_argument("--full", action="store_true", help="print the whole snapshot instead of the summary")
    args = ap.parse_args(argv)
    doc = build_prediction_weather_edge_snapshot(state_dir=args.state_dir, now_ms=args.now_ms)
    print(canonical_json(doc if args.full else {"summary": doc["summary"], "snapshot_sha256": doc["snapshot_sha256"],
                                                 "verified": verify_prediction_weather_edge_snapshot(doc)}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
