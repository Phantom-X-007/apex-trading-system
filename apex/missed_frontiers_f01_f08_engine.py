"""APEX Wave 40-B (Pure Lane A): the eight Missed Legal Frontiers F01-F08 as causal, honest, shadow-only engines.

What this module is
-------------------
One research engine per frontier ranked in ``apex/estate_verticals_gap_auditor.py`` (F01..F08). Each engine is a pure function of
its inputs, carries a causal ``prefix_sha256`` lookahead-shuffling proof (plus a deliberately leaky negative control that the proof
must catch), and is backtested on this PC's real ``data/`` lake wherever a real series exists. Where it does not exist the engine
says so: nothing is fabricated, no Sharpe or CAGR is ever reported from synthetic data.

  F01 cross-venue portfolio-margin capital efficiency + collateral router  (exact Decimal; real funding-history selection backtest)
  F02 1m taker-flow / funding-reset-hour micro-edge, maker-first          (real 1m tape for BTC and ETH)
  F03 KRW/USD rail cost, band and capital-velocity model for Upbit kimchi (live measured premium; no history -> no backtest)
  F04 CME weekend gap and Monday convergence                               (real hourly BTC/ETH, DST-exact CME calendar)
  F05 Pendle PT/YT fixed-yield engine and DeFi vault rotator               (exact Decimal; real floating-yield premise test)
  F06 unlock / listing-decay / pre-market convergence event engine         (real unlock and listing events on the daily lake)
  F07 wing-hedged VRP, skew, calendar and gamma-scalp options engine       (real BVOL index; Deribit chain probe is optional)
  F08 bridge liquidity-imbalance and intent-solver fill economics         (exact Decimal; parameters assumed, nothing measured)

Honesty rules enforced in code
------------------------------
* ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports; read-only; no host paths in output.
* Floats are used for research statistics only. Every number on the wire is a ``Decimal`` string; a float anywhere in a snapshot
  raises. NaN/Inf, stale quotes and out-of-range inputs fail closed.
* All studies stop at ``STUDY_END`` (2026-08-31); bars from ``SEALED_FROM`` (2026-09-01) on are never read, so the sealed
  windows other registrations rely on stay unopened. Parameters are fixed a priori (nothing is fitted); the in-sample and
  out-of-sample halves are stability checks, and the declared variant counts feed the deflated Sharpe.
* A real-data result is a *diagnostic*, never a promotion: promotion needs a registered pre-registration merged by the main agent.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional safety, schema and study discipline
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.missed_frontiers_f01_f08.v1"
WAVE: str = "40-B"
FRONTIER_IDS: Tuple[str, ...] = ("F01", "F02", "F03", "F04", "F05", "F06", "F07", "F08")

STUDY_START: pd.Timestamp = pd.Timestamp("2020-01-01")
STUDY_END: pd.Timestamp = pd.Timestamp("2026-08-31 23:59:59")
SEALED_FROM: str = "2026-09-01"
# Registered holdouts (docs/HL_EDGE.md) are never read by the families that sit next to them:
#   * Binance-record carry/unlock/listing families: development ends 2024-12-31, holdout 2025-01-01 onward  -> F01, F05, F06 stop here
#   * vol_premium family (docs/pending/vol_premium_deribit_wing_hedge.md): development ends 2025-06-30       -> F07 stops here
CARRY_FAMILY_END: pd.Timestamp = pd.Timestamp("2024-12-31 23:59:59")
VOL_FAMILY_END: pd.Timestamp = pd.Timestamp("2025-06-30 23:59:59")

# Hyperliquid base-tier costs (docs/GROUND_TRUTH.md section 1.1): perp taker 4.5 bp, maker 1.5 bp, slippage 2 bp on top-ten coins, 6 bp otherwise.
TAKER_BP: float = 4.5
MAKER_BP: float = 1.5
SLIP_TOP_BP: float = 2.0
SLIP_ALT_BP: float = 6.0

PILLAR_LIFTS: Dict[str, Tuple[str, ...]] = {
    "F01": ("P10", "P03"), "F02": ("P02", "P07"), "F03": ("P15",), "F04": ("P01", "P06"),
    "F05": ("P10",), "F06": ("P05",), "F07": ("P04",), "F08": ("P09", "P15"),
}
# The pillars the founder named that no F01-F08 specification lifts. Reported, never papered over.
PILLARS_NOT_ADDRESSED: Tuple[str, ...] = ("P11", "P12", "P14")

PRICE_QUANT = Decimal("0.000001")
_Z = Decimal("0")
_ONE = Decimal("1")
_TEN4 = Decimal("10000")


class FrontierInputError(ValueError):
    """Raised when an input is non-finite, out of range, stale or of the wrong type (fail closed)."""


# ---------------------------------------------------------------------------
# Exact decimal helpers, canonical JSON and SHA-256 sealing
# ---------------------------------------------------------------------------
def _d(value: Any, name: str = "value") -> Decimal:
    """Strict finite Decimal. bool, None, NaN, Inf, float and non-numeric text are refused."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise FrontierInputError(f"{name}: bool/None/float is not a valid exact decimal input")
    try:
        out = Decimal(str(value).strip()) if not isinstance(value, Decimal) else value
    except Exception as exc:  # noqa: BLE001
        raise FrontierInputError(f"{name}: not a decimal") from exc
    if not out.is_finite():
        raise FrontierInputError(f"{name}: non-finite")
    return out


def _pos(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out <= _Z:
        raise FrontierInputError(f"{name}: must be > 0")
    return out


def _nonneg(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out < _Z:
        raise FrontierInputError(f"{name}: must be >= 0")
    return out


def _q(value: Decimal, quant: Decimal = PRICE_QUANT) -> Decimal:
    return value.quantize(quant, rounding=ROUND_HALF_EVEN)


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


def redact_viewer_text(text: str) -> str:
    """Strip URLs, credentials and host paths from any dynamic string before it enters a snapshot."""
    if not text:
        return ""
    out = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", str(text))
    out = _URL_RE.sub("[REDACTED_URL]", out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _HEX64_RE.sub("[REDACTED_HEX64]", out)
    out = _EVM_ADDR_RE.sub(lambda m: m.group(0)[:6] + "..." + m.group(0)[-4:], out)
    out = _UNC_PATH_RE.sub("<redacted-path>", out)
    out = _WIN_PATH_RE.sub("<redacted-path>", out)
    out = _UNIX_PATH_RE.sub("<redacted-path>", out)
    return out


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
# Read-only path discovery (the data lake lives in the main checkout, not in a worktree)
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
# Causal lookahead-shuffling proof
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
    """Randomly permute every value at rows >= cut (per column); constant columns are perturbed; row ``cut`` is forced to change."""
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


def causal_proof(fn: Callable[..., Any], inputs: Mapping[str, np.ndarray], *, shuffle: Optional[Sequence[str]] = None,
                 cut_frac: float = 0.6, seed: int = 4001, origin: str = "REAL_DATA") -> Dict[str, Any]:
    """Prove ``fn`` never reads the future: shuffling every row after ``cut`` must leave the output before ``cut`` bit-identical.

    A deliberately leaky transform (a one-row look-ahead of the first shuffled input) is run through the same harness and must be
    detected, so a proof that cannot fail is rejected. Sparse event signals are also cut at up to eight event rows (cut = event row + 1),
    so a decision that peeks even one bar ahead of an event is exposed instead of hiding between events.
    """
    keys = list(shuffle) if shuffle is not None else [k for k, v in inputs.items() if np.asarray(v).dtype.kind == "f"]
    if not keys:
        raise FrontierInputError("causal_proof needs at least one float input to shuffle")
    n = int(np.asarray(inputs[keys[0]]).shape[0])
    cut = max(2, int(n * cut_frac))
    base = np.asarray(fn(**inputs), dtype=np.float64)
    shuffled_inputs = dict(inputs)
    for j, k in enumerate(keys):
        shuffled_inputs[k] = _shuffle_suffix(np.asarray(inputs[k]), cut, seed + j)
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
            alt_inputs[k] = _shuffle_suffix(np.asarray(inputs[k]), ec, seed + 101 + j)
        alt = np.asarray(fn(**alt_inputs), dtype=np.float64)
        if _digest_array(base[:ec]) != _digest_array(alt[:ec]):
            all_ok = False

    def leaky(x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        return np.concatenate([x[1:], x[-1:]], axis=0)

    nc0 = _digest_array(leaky(np.asarray(inputs[keys[0]]))[:cut])
    nc1 = _digest_array(leaky(shuffled_inputs[keys[0]])[:cut])
    active = int(flat.any(axis=1).sum()) if base.ndim >= 1 and base.shape[0] == n else 0
    vacuous = active == 0                       # a signal that never fires proves nothing about look-ahead
    return {"prefix_rows": cut, "total_rows": n, "prefix_sha256": d0, "shuffled_prefix_sha256": d1, "cuts_checked": 1 + len(event_cuts),
            "active_rows": active, "vacuous": bool(vacuous), "passed": bool(all_ok and not vacuous), "negative_control_detected": bool(nc0 != nc1),
            "inputs_shuffled": sorted(keys), "proof_input_origin": origin}


# ---------------------------------------------------------------------------
# Research statistics (floats are allowed here; results leave through _fd)
# ---------------------------------------------------------------------------
def _sharpe(r: np.ndarray, periods: float = 365.0) -> Optional[float]:
    x = np.asarray(r, dtype=np.float64)
    x = x[np.isfinite(x)]
    if x.size < 3:
        return None
    sd = float(x.std(ddof=1))
    if not math.isfinite(sd) or sd <= 0.0:
        return None
    return float(x.mean() / sd * math.sqrt(periods))


def _tstat(x: np.ndarray) -> Optional[float]:
    v = np.asarray(x, dtype=np.float64)
    v = v[np.isfinite(v)]
    if v.size < 3:
        return None
    sd = float(v.std(ddof=1))
    if sd <= 0.0 or not math.isfinite(sd):
        return None
    return float(v.mean() / (sd / math.sqrt(v.size)))


def _max_drawdown(r: np.ndarray) -> Optional[float]:
    x = np.asarray(r, dtype=np.float64)
    x = x[np.isfinite(x)]
    if x.size == 0:
        return None
    eq = np.cumprod(1.0 + np.clip(x, -0.999999, None))
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return float(np.max(1.0 - eq / peak))


def _cagr(r: np.ndarray, periods: float = 365.0) -> Optional[float]:
    x = np.asarray(r, dtype=np.float64)
    x = x[np.isfinite(x)]
    if x.size < 30:
        return None
    total = float(np.prod(1.0 + np.clip(x, -0.999999, None)))
    if total <= 0:
        return None
    return float(total ** (periods / x.size) - 1.0)


def _moments(x: np.ndarray) -> Tuple[float, float]:
    v = np.asarray(x, dtype=np.float64)
    v = v[np.isfinite(v)]
    if v.size < 4 or v.std() == 0:
        return 0.0, 3.0
    c = v - v.mean()
    s2 = float((c ** 2).mean())
    return float((c ** 3).mean() / s2 ** 1.5), float((c ** 4).mean() / s2 ** 2)


def _dsr(returns: np.ndarray, n_trials: int, periods: float = 365.0) -> Optional[float]:
    """Deflated Sharpe probability (Bailey and Lopez de Prado). Daily units; trials deflate the benchmark SR."""
    x = np.asarray(returns, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = x.size
    if n < 30 or x.std(ddof=1) == 0:
        return None
    sr = float(x.mean() / x.std(ddof=1))
    skew, kurt = _moments(x)
    nd = NormalDist()
    gamma = 0.5772156649
    trials = max(2, int(n_trials))
    z_max = (1 - gamma) * nd.inv_cdf(1 - 1.0 / trials) + gamma * nd.inv_cdf(1 - 1.0 / (trials * math.e))
    sr0 = z_max / math.sqrt(n - 1)
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0:
        return None
    return float(nd.cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(denom)))


def _split_flags(index: pd.DatetimeIndex, boundary: str) -> Tuple[np.ndarray, np.ndarray]:
    b = pd.Timestamp(boundary)
    return np.asarray(index < b), np.asarray(index >= b)


def _period_stats(r: np.ndarray, periods: float = 365.0, n_trials: int = 1) -> Dict[str, Any]:
    x = np.asarray(r, dtype=np.float64)
    return {
        "n": int(np.isfinite(x).sum()),
        "sharpe": _fd(_sharpe(x, periods), 4), "t_stat": _fd(_tstat(x), 3),
        "cagr_pct": _fd(None if _cagr(x, periods) is None else _cagr(x, periods) * 100.0, 3),
        "max_drawdown_pct": _fd(None if _max_drawdown(x) is None else _max_drawdown(x) * 100.0, 3),
        "mean_bp_per_period": _fd(float(np.nanmean(x)) * 1e4 if np.isfinite(x).any() else None, 4),
        "dsr": _fd(_dsr(x, n_trials, periods), 4),
    }



# ---------------------------------------------------------------------------
# Real-data loaders (read-only, clipped at STUDY_END so sealed bars are never read)
# ---------------------------------------------------------------------------
def _clip(frame: pd.DataFrame, start: pd.Timestamp = STUDY_START, end: pd.Timestamp = STUDY_END) -> pd.DataFrame:
    if frame.empty:
        return frame
    f = frame[~frame.index.duplicated(keep="last")].sort_index()
    return f[(f.index >= start) & (f.index <= min(end, STUDY_END))]


def _load_hourly(data: Path, coin: str) -> Optional[pd.DataFrame]:
    p = data / f"{coin}USDT_H1.csv"
    try:
        if not p.is_file():
            return None
        df = pd.read_csv(p, parse_dates=["time"], index_col="time")
    except (OSError, ValueError, KeyError):
        return None
    df = _clip(df[["open", "high", "low", "close"]].astype("float64"))
    return df if len(df) > 500 else None


def _load_m1(data: Path, coin: str) -> Optional[pd.DataFrame]:
    p = data / "m1" / f"{coin}.parquet"
    try:
        if not p.is_file():
            return None
        df = pd.read_parquet(p, columns=["open", "high", "low", "close", "qvol", "tbq"])
    except (OSError, ValueError, KeyError):
        return None
    df = _clip(df.astype("float64"), pd.Timestamp("2024-01-01"))
    return df if len(df) > 10_000 else None


def _load_funding(data: Path, coin: str, end: pd.Timestamp = STUDY_END) -> Optional[pd.Series]:
    """Binance 8h funding rate: ``funding_early`` through 2023-12-31, ``funding/binance_<coin>USDT`` from 2024-01-01."""
    parts: List[pd.Series] = []
    try:
        e = data / "funding_early" / f"{coin}.parquet"
        if e.is_file():
            s = pd.read_parquet(e)["rate"].astype("float64")
            parts.append(s[s.index < pd.Timestamp("2024-01-01")])
        r = data / "funding" / f"binance_{coin}USDT.parquet"
        if r.is_file():
            s = pd.read_parquet(r)["rate"].astype("float64")
            parts.append(s[s.index >= pd.Timestamp("2024-01-01")])
    except (OSError, ValueError, KeyError):
        return None
    if not parts:
        return None
    out = pd.concat(parts)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out[(out.index >= STUDY_START) & (out.index <= min(end, STUDY_END))]
    out = out[np.isfinite(out.to_numpy())]
    return out if len(out) > 100 else None


# ---------------------------------------------------------------------------
# F02: 1m taker-flow imbalance and funding-reset-hour micro-edge
# ---------------------------------------------------------------------------
F02_RESET_MINUTES: Tuple[int, ...] = (1439, 479, 959)       # bar labelled 1 minute before 00:00, 08:00, 16:00 UTC
F02_CONTROL_MINUTES: Tuple[int, ...] = (239, 719, 1199)     # 04:00, 12:00, 20:00 UTC (mid-cycle control phase)
F02_PARAMS: Dict[str, Any] = {"win": 5, "vol_win": 60, "thr_imb": 0.10, "thr_z": 1.0, "hold": 15, "latency_bars": 1,
                              "maker_patience_bars": 3, "maker_offset_bp": 1.0, "oos_boundary": "2025-07-01"}


def _wsum(cs: np.ndarray, w: int) -> np.ndarray:
    out = np.full(cs.shape[0], np.nan)
    out[w:] = cs[w:] - cs[:-w]
    return out


def f02_signal(close: np.ndarray, qvol: np.ndarray, tbq: np.ndarray, anchor: np.ndarray, *, win: int = 5, vol_win: int = 60,
               thr_imb: float = 0.10, thr_z: float = 1.0, direction: int = -1) -> np.ndarray:
    """Per-minute decision array. Row i is the last bar known at decision time; it never reads a row after i.

    imb = signed taker quote flow over the last ``win`` bars / quote volume (taker-buy minus taker-sell share). The move must
    agree with the flow and exceed ``thr_z`` of the trailing one-minute volatility. direction -1 fades it, +1 continues it.
    """
    close = np.asarray(close, dtype=np.float64)
    n = close.shape[0]
    net = 2.0 * np.asarray(tbq, dtype=np.float64) - np.asarray(qvol, dtype=np.float64)
    q = np.asarray(qvol, dtype=np.float64)
    cs_net, cs_q = np.cumsum(net), np.cumsum(q)
    with np.errstate(divide="ignore", invalid="ignore"):
        imb = _wsum(cs_net, win) / _wsum(cs_q, win)
        lr = np.concatenate([[np.nan], np.diff(np.log(close))])
        lr0 = np.where(np.isfinite(lr), lr, 0.0)
        c1, c2 = np.cumsum(lr0), np.cumsum(lr0 * lr0)
        s1, s2 = _wsum(c1, vol_win), _wsum(c2, vol_win)
        var = np.maximum(s2 / vol_win - (s1 / vol_win) ** 2, 0.0)
        sigma = np.sqrt(var)
        ret = np.full(n, np.nan)
        ret[win:] = np.log(close[win:] / close[:-win])
        z = ret / (sigma * math.sqrt(win))
        ok = np.isfinite(imb) & np.isfinite(z) & (np.abs(imb) >= thr_imb) & (np.abs(z) >= thr_z) & (np.sign(ret) == np.sign(imb))
    side = np.where(ok & np.asarray(anchor, dtype=bool), direction * np.sign(imb), 0.0)
    return np.where(np.isfinite(side), side, 0.0)


def f02_trades(side: np.ndarray, op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, *, hold: int, mode: str,
               cost_mult: float = 1.0, slip_bp: float = SLIP_TOP_BP, latency: int = 1, patience: int = 3,
               offset_bp: float = 1.0) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Evaluate decisions. Returns (decision row index, net return per trade, gross return per trade).

    taker: enter at the open of bar i+1+latency, pay taker plus slippage both ways.
    maker: rest a limit ``offset_bp`` inside the touch; it fills only if a bar in the patience window trades strictly through it
           (so every fill is, by construction, an adverse-selection fill); exit is a taker order.
    """
    n = cl.shape[0]
    idx = np.flatnonzero(np.asarray(side) != 0)
    e = idx + 1 + latency
    x = idx + latency + hold
    keep = x < n - 1
    idx, e, x = idx[keep], e[keep], x[keep]
    sgn = np.asarray(side)[idx]
    if idx.size == 0:
        z = np.zeros(0)
        return idx, z, z
    if mode == "taker":
        entry = op[e]
        gross = sgn * (cl[x] / entry - 1.0)
        cost = 2.0 * (TAKER_BP + slip_bp) * cost_mult / 1e4
        filled = np.ones(idx.size, dtype=bool)
    elif mode == "maker":
        entry = op[e] * (1.0 - sgn * offset_bp / 1e4)
        reach = np.zeros(idx.size, dtype=bool)
        for k in range(patience):
            ek = np.minimum(e + k, n - 1)
            reach |= np.where(sgn > 0, lo[ek] < entry, hi[ek] > entry)
        filled = reach
        gross = sgn * (cl[x] / entry - 1.0)
        cost = (MAKER_BP + TAKER_BP + slip_bp) * cost_mult / 1e4
    else:
        raise FrontierInputError("mode must be taker or maker")
    net = gross - cost
    return idx[filled], net[filled], gross[filled]


def _daily_book(days: pd.DatetimeIndex, rets: np.ndarray, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    cal = pd.date_range(start.normalize(), end.normalize(), freq="D")
    s = pd.Series(rets, index=pd.DatetimeIndex(days).normalize()).groupby(level=0).sum()
    return s.reindex(cal, fill_value=0.0)


def _reset_profile(close: np.ndarray, qvol: np.ndarray, minute_of_day: np.ndarray) -> Dict[str, Any]:
    """Real measurement: activity around the three 8h funding settlements relative to an ordinary minute."""
    lr = np.abs(np.concatenate([[0.0], np.diff(np.log(close))]))
    base_ret, base_q = float(np.nanmean(lr)), float(np.nanmedian(qvol))
    out_ret: Dict[str, Optional[Decimal]] = {}
    out_vol: Dict[str, Optional[Decimal]] = {}
    for k in (-5, -2, -1, 0, 1, 2, 5, 10):
        sel = np.isin(minute_of_day, [(r + 1 + k) % 1440 for r in F02_RESET_MINUTES])
        out_ret[str(k)] = _fd(float(np.nanmean(lr[sel])) / base_ret if base_ret > 0 else None, 3)
        out_vol[str(k)] = _fd(float(np.nanmedian(qvol[sel])) / base_q if base_q > 0 else None, 3)
    peak = max([float(v) for v in out_ret.values() if v is not None] or [0.0])
    return {"abs_return_ratio_by_minute_offset": out_ret, "quote_volume_ratio_by_minute_offset": out_vol,
            "excess_activity_detected": bool(peak > 1.5)}


def _depth_context(data: Path, coin: str, daily_close: Optional[pd.Series]) -> Dict[str, Any]:
    """Coarse depth samples (about every fifth day): rank-correlation of the 5-level skew with the next-day return, one day lagged."""
    out: Dict[str, Any] = {"depth_samples": 0, "sampling": "COARSE_ABOUT_EVERY_5TH_DAY_NOT_TICK_L2"}
    try:
        p = data / "depth" / f"{coin}USDT.parquet"
        if not p.is_file() or daily_close is None:
            return out
        d = pd.read_parquet(p)
        d = d[(d.index >= STUDY_START) & (d.index <= STUDY_END)]
        out["depth_samples"] = int(len(d))
        ret = np.log(daily_close).diff().shift(-2)  # sample date D uses return D+1 close -> D+2 close (one-day safety lag)
        joined = pd.concat([d["skew5"], ret.rename("r")], axis=1, join="inner").dropna()
        if len(joined) >= 30:
            rho = float(joined["skew5"].rank().corr(joined["r"].rank()))
            out["spearman_skew5_vs_next_return"] = _fd(rho, 4)
            out["n_pairs"] = int(len(joined))
            out["t_stat_approx"] = _fd(rho * math.sqrt((len(joined) - 2) / max(1e-12, 1.0 - rho * rho)), 2)
    except (OSError, ValueError, KeyError):
        return out
    return out


def build_f02(data: Optional[Path]) -> Dict[str, Any]:
    spec = {"hold_minutes": F02_PARAMS["hold"], "params": {k: (str(v) if isinstance(v, float) else v) for k, v in F02_PARAMS.items()},
            "l2_status": "TAKER_FLOW_IS_THE_L2_PROXY_NO_TICK_L2_HISTORY_ON_DISK"}
    frames: Dict[str, pd.DataFrame] = {}
    if data is not None:
        for c in ("BTC", "ETH"):
            f = _load_m1(data, c)
            if f is not None:
                frames[c] = f
    proof_origin = "REAL_DATA" if "BTC" in frames else "SYNTHETIC_FIXTURE"
    if "BTC" in frames:
        f = frames["BTC"].iloc[:400_000]
        pin = {"close": f["close"].to_numpy(), "qvol": f["qvol"].to_numpy(), "tbq": f["tbq"].to_numpy()}
        mod = (f.index.hour.to_numpy() * 60 + f.index.minute.to_numpy())
    else:
        rng = np.random.default_rng(40_002)
        n = 40_000
        close = 100.0 * np.exp(np.cumsum(rng.normal(0, 4e-4, n)))
        qv = rng.uniform(1e6, 2e6, n)
        pin = {"close": close, "qvol": qv, "tbq": qv * rng.uniform(0.3, 0.7, n)}
        mod = np.arange(n) % 1440
    anchor = np.isin(mod, F02_RESET_MINUTES)

    def sig(close: np.ndarray, qvol: np.ndarray, tbq: np.ndarray) -> np.ndarray:
        return f02_signal(close, qvol, tbq, anchor, thr_imb=0.10, thr_z=1.0, direction=-1)

    proof = causal_proof(sig, pin, shuffle=("close", "qvol", "tbq"), origin=proof_origin)
    if not frames:
        return {"spec": spec, "proof": proof, "backtested": False, "status": "NO_LOCAL_M1_DATA",
                "reason": "data/m1 was not found; the pure signal and its causal proof ran on a seeded fixture only"}

    start, end = pd.Timestamp("2024-01-01"), STUDY_END
    coin_days: Dict[str, Dict[str, pd.Series]] = {}
    gross_means: Dict[str, Any] = {}
    n_signals: Dict[str, int] = {}
    profile: Dict[str, Any] = {}
    depth_ctx: Dict[str, Any] = {}
    for coin, f in frames.items():
        op, hi, lo, cl = (f[c].to_numpy() for c in ("open", "high", "low", "close"))
        qv, tb = f["qvol"].to_numpy(), f["tbq"].to_numpy()
        mod = f.index.hour.to_numpy() * 60 + f.index.minute.to_numpy()
        anchors = {"reset": np.isin(mod, F02_RESET_MINUTES), "control": np.isin(mod, F02_CONTROL_MINUTES)}
        if coin == "BTC":
            profile = _reset_profile(cl, qv, mod)
        dclose = f["close"].resample("D").last().dropna()
        depth_ctx[coin] = _depth_context(data, coin, dclose) if data is not None else {}
        series: Dict[str, pd.Series] = {}
        for phase, am in anchors.items():
            for direction, dname in ((-1, "REV"), (1, "CONT")):
                side = f02_signal(cl, qv, tb, am, win=F02_PARAMS["win"], vol_win=F02_PARAMS["vol_win"], thr_imb=F02_PARAMS["thr_imb"],
                                  thr_z=F02_PARAMS["thr_z"], direction=direction)
                for mode in ("taker", "maker"):
                    for cm, tag in ((1.0, ""), (2.0, "_2X")):
                        ii, net, gross = f02_trades(side, op, hi, lo, cl, hold=F02_PARAMS["hold"], mode=mode, cost_mult=cm,
                                                    latency=F02_PARAMS["latency_bars"], patience=F02_PARAMS["maker_patience_bars"],
                                                    offset_bp=F02_PARAMS["maker_offset_bp"])
                        key = f"{phase}_{dname}_{mode}{tag}"
                        series[key] = _daily_book(f.index[ii], net, start, end)
                        if cm == 1.0:
                            gross_means[f"{coin}_{key}"] = _fd(float(gross.mean()) * 1e4 if gross.size else None, 3)
                            n_signals[f"{coin}_{key}"] = int(ii.size)
        coin_days[coin] = series

    keys = sorted(next(iter(coin_days.values())).keys())
    pooled: Dict[str, np.ndarray] = {}
    for k in keys:
        stack = np.vstack([coin_days[c][k].to_numpy() for c in coin_days])
        pooled[k] = stack.mean(axis=0)
    idx = next(iter(next(iter(coin_days.values())).values())).index
    is_mask, oos_mask = _split_flags(idx, F02_PARAMS["oos_boundary"])
    n_variants = 4  # REV/CONT x taker/maker, pooled BTC+ETH, at the reset phase
    variants: Dict[str, Any] = {}
    for k in keys:
        if not k.startswith("reset_") or k.endswith("_2X"):
            continue
        name = k[len("reset_"):]
        r = pooled[k]
        variants[name] = {
            "full": _period_stats(r, 365, REGISTRY_TRIALS + n_variants), "in_sample": _period_stats(r[is_mask], 365),
            "out_of_sample": _period_stats(r[oos_mask], 365),
            "double_cost_oos": _period_stats(pooled[k + "_2X"][oos_mask], 365),
            "control_phase_oos": _period_stats(pooled["control_" + name][oos_mask], 365),
            "trades_btc": n_signals.get(f"BTC_{k}"), "gross_bp_per_trade_btc": gross_means.get(f"BTC_{k}"),
        }
    primary = "REV_maker"
    pv = variants[primary]
    oos_sh = pv["out_of_sample"]["sharpe"]
    dbl_sh = pv["double_cost_oos"]["sharpe"]
    ctl_sh = pv["control_phase_oos"]["sharpe"]
    passes = bool(oos_sh is not None and oos_sh > Decimal("0.75") and dbl_sh is not None and dbl_sh > 0
                  and (ctl_sh is None or ctl_sh <= 0) and pv["in_sample"]["sharpe"] is not None and pv["in_sample"]["sharpe"] > 0)
    return {
        "spec": spec, "proof": proof, "backtested": True, "status": "REAL_1M_TAPE_BACKTEST",
        "coins": sorted(frames), "window": {"start": "2024-01-01", "end": "2026-08-31", "oos_boundary": F02_PARAMS["oos_boundary"],
                                            "sealed_from": SEALED_FROM},
        "n_variants_declared": n_variants, "primary_variant": primary, "variants": variants,
        "reset_hour_profile_btc": profile, "depth_context": depth_ctx, "stress": "double fee and slippage; maker offset unchanged",
        "pass_bar": {"oos_sharpe_gt": "0.75", "double_cost_oos_sharpe_gt": "0", "control_phase_oos_sharpe_le": "0", "in_sample_sharpe_gt": "0",
                     "passed": passes},
    }


def microprice_skew_bp(bids: Sequence[Tuple[Any, Any]], asks: Sequence[Tuple[Any, Any]], levels: int = 5) -> Dict[str, Decimal]:
    """Exact multi-level L2 imbalance and microprice skew from one book snapshot. Bids/asks are (price, size), best first.

    imbalance = sum_k w_k (B_k - A_k) / (B_k + A_k) with w_k = 1/k normalised; microprice = (bid*askSize + ask*bidSize)/(bidSize+askSize);
    skew_bp = (microprice - mid) / mid in basis points. A crossed or empty book fails closed.
    """
    if not bids or not asks:
        raise FrontierInputError("empty book side")
    b = [(_pos(p, "bid_px"), _pos(s, "bid_sz")) for p, s in bids[:levels]]
    a = [(_pos(p, "ask_px"), _pos(s, "ask_sz")) for p, s in asks[:levels]]
    if b[0][0] >= a[0][0]:
        raise FrontierInputError("crossed or locked book")
    k = min(len(b), len(a))
    wts = [_ONE / Decimal(i + 1) for i in range(k)]
    wsum = sum(wts, _Z)
    imb = sum((wts[i] * (b[i][1] - a[i][1]) / (b[i][1] + a[i][1]) for i in range(k)), _Z) / wsum
    mid = (b[0][0] + a[0][0]) / 2
    micro = (b[0][0] * a[0][1] + a[0][0] * b[0][1]) / (a[0][1] + b[0][1])
    return {"imbalance": _q(imb), "mid": _q(mid), "microprice": _q(micro), "skew_bp": _q((micro - mid) / mid * _TEN4)}


# ---------------------------------------------------------------------------
# F04: CME weekend gap and Monday convergence (DST-exact calendar, real hourly BTC/ETH)
# ---------------------------------------------------------------------------
def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=nth - 1)


def is_us_dst(local_date: date) -> bool:
    """US daylight time: second Sunday of March (02:00) to first Sunday of November (02:00). Whole-day test for 17:00/18:00 local."""
    start = _nth_weekday(local_date.year, 3, 6, 2)
    end = _nth_weekday(local_date.year, 11, 6, 1)
    return start <= local_date < end


def cme_weekend_window(friday: date) -> Tuple[datetime, datetime]:
    """CME Globex crypto weekend: Friday 17:00 ET close to Sunday 18:00 ET reopen, as naive UTC datetimes."""
    if friday.weekday() != 4:
        raise FrontierInputError("friday must be a Friday")
    off_f = -4 if is_us_dst(friday) else -5
    sunday = friday + timedelta(days=2)
    off_s = -4 if is_us_dst(sunday) else -5
    close_utc = datetime(friday.year, friday.month, friday.day, 17) - timedelta(hours=off_f)
    reopen_utc = datetime(sunday.year, sunday.month, sunday.day, 18) - timedelta(hours=off_s)
    return close_utc, reopen_utc


F04_PARAMS: Dict[str, Any] = {"z_threshold": 1.0, "vol_hours": 168, "entry_delay_hours": 1, "exit_hours_after_reopen": 16,
                              "gap_fill_min_abs_bp": 50, "oos_boundary": "2023-01-01"}


def f04_signal(close_h: np.ndarray, close_row: np.ndarray, reopen_row: np.ndarray, *, z_thr: float = 1.0,
               vol_hours: int = 168, flip: int = -1) -> np.ndarray:
    """Hour-aligned decision array: +-1 at each weekend's reopen row, 0 elsewhere. Row r is the last bar completed at the reopen.

    g = ln(P_reopen / P_closeFriday); z = g / (trailing hourly volatility * sqrt(hours across the weekend)). flip -1 fades the gap.
    """
    c = np.asarray(close_h, dtype=np.float64)
    n = c.shape[0]
    sig = np.zeros(n)
    lr = np.concatenate([[0.0], np.diff(np.log(c))])
    lr = np.where(np.isfinite(lr), lr, 0.0)
    c1, c2 = np.cumsum(lr), np.cumsum(lr * lr)
    for cr, rr in zip(np.asarray(close_row, dtype=int), np.asarray(reopen_row, dtype=int)):
        if cr < 1 or rr < vol_hours + 1 or rr >= n:
            continue
        g = math.log(c[rr] / c[cr])
        s1 = c1[rr] - c1[rr - vol_hours]
        s2 = c2[rr] - c2[rr - vol_hours]
        var = max(s2 / vol_hours - (s1 / vol_hours) ** 2, 0.0)
        sd = math.sqrt(var) * math.sqrt(max(rr - cr, 1))
        if sd <= 0 or not math.isfinite(g):
            continue
        z = g / sd
        if abs(z) >= z_thr:
            sig[rr] = flip * (1.0 if g > 0 else -1.0)
    return sig


def _weekend_rows(index: pd.DatetimeIndex) -> pd.DataFrame:
    """Row positions of each CME weekend inside an hourly bar-open index. A bar carries its OPEN time; a price at T is bar T-1h's close."""
    pos = pd.Series(np.arange(len(index)), index=index)
    first, last = index[0].date(), index[-1].date()
    d = first + timedelta(days=(4 - first.weekday()) % 7)
    rows: List[Tuple[int, int, pd.Timestamp, pd.Timestamp]] = []
    while d <= last:
        close_utc, reopen_utc = cme_weekend_window(d)
        ts_c = pd.Timestamp(close_utc) - pd.Timedelta(hours=1)
        ts_r = pd.Timestamp(reopen_utc) - pd.Timedelta(hours=1)
        if ts_c in pos.index and ts_r in pos.index:
            rows.append((int(pos[ts_c]), int(pos[ts_r]), pd.Timestamp(close_utc), pd.Timestamp(reopen_utc)))
        d += timedelta(days=7)
    return pd.DataFrame(rows, columns=["close_row", "reopen_row", "close_utc", "reopen_utc"])


def monday_basis_convergence_bp(basis_sunday_bp: Any, target_basis_bp: Any, half_life_hours: Any, hold_hours: Any) -> Decimal:
    """Expected convergence (bp) of a regulated-futures basis toward its rate-implied target during the hold. Exact decimal, monotone in hold."""
    dev = _d(basis_sunday_bp, "basis_sunday_bp") - _d(target_basis_bp, "target_basis_bp")
    hl, hold = _pos(half_life_hours, "half_life_hours"), _nonneg(hold_hours, "hold_hours")
    with localcontext() as ctx:
        ctx.prec = 40
        frac = _ONE - (Decimal(2) ** (-(hold / hl)))
    return _q(dev * frac)


def build_f04(data: Optional[Path]) -> Dict[str, Any]:
    spec = {"calendar": "CME Globex crypto Friday 17:00 ET close to Sunday 18:00 ET reopen, US-DST exact (21:00/22:00 or 22:00/23:00 UTC)",
            "params": {k: (str(v) if isinstance(v, float) else v) for k, v in F04_PARAMS.items()},
            "price_proxy": "CME_PRICE_PROXIED_BY_BINANCE_SPOT_HOURLY_NO_CME_SETTLEMENT_ON_DISK"}
    frames = {c: _load_hourly(data, c) for c in ("BTC", "ETH")} if data is not None else {}
    frames = {c: f for c, f in frames.items() if f is not None}
    if "BTC" in frames:
        f = frames["BTC"]
        wk = _weekend_rows(f.index)
        pin = {"close_h": f["close"].to_numpy()}
        origin = "REAL_DATA"
        cr, rr = wk["close_row"].to_numpy(), wk["reopen_row"].to_numpy()
    else:
        rng = np.random.default_rng(40_004)
        n = 24 * 7 * 80
        pin = {"close_h": 100.0 * np.exp(np.cumsum(rng.normal(0, 5e-3, n)))}
        origin = "SYNTHETIC_FIXTURE"
        rr = np.arange(24 * 7 + 60, n - 40, 24 * 7)
        cr = rr - 49

    def sig(close_h: np.ndarray) -> np.ndarray:
        return f04_signal(close_h, cr, rr, z_thr=F04_PARAMS["z_threshold"], vol_hours=F04_PARAMS["vol_hours"])

    proof = causal_proof(sig, pin, shuffle=("close_h",), origin=origin)
    if not frames:
        return {"spec": spec, "proof": proof, "backtested": False, "status": "NO_LOCAL_HOURLY_DATA",
                "reason": "BTCUSDT_H1.csv was not found; the calendar, signal and proof ran on a seeded fixture only"}

    per_coin: Dict[str, pd.DataFrame] = {}
    gap_stats: Dict[str, Any] = {}
    for coin, f in frames.items():
        wk = _weekend_rows(f.index)
        cl, op, hi, lo = (f[c].to_numpy() for c in ("close", "open", "high", "low"))
        fund = _load_funding(data, coin) if data is not None else None
        rows: List[Dict[str, Any]] = []
        n = len(f)
        for w in wk.itertuples(index=False):
            e, x = w.reopen_row + 1 + F04_PARAMS["entry_delay_hours"], w.reopen_row + 1 + F04_PARAMS["exit_hours_after_reopen"]
            if x >= n - 1 or w.reopen_row < F04_PARAMS["vol_hours"] + 1:
                continue
            g = math.log(cl[w.reopen_row] / cl[w.close_row])
            t_in, t_out = f.index[e], f.index[x]
            fr = 0.0
            if fund is not None:
                seg = fund[(fund.index > t_in) & (fund.index <= t_out)]
                fr = float(seg.sum())
            win_hi = hi[w.reopen_row + 1: w.reopen_row + 25].max()
            win_lo = lo[w.reopen_row + 1: w.reopen_row + 25].min()
            pc = cl[w.close_row]
            filled = bool(win_lo <= pc) if g > 0 else bool(win_hi >= pc)
            rows.append({"reopen": w.reopen_utc, "g": g, "entry": op[e], "exit": op[x], "fund": fr, "filled": filled})
        per_coin[coin] = pd.DataFrame(rows).set_index("reopen")
        big = per_coin[coin][per_coin[coin]["g"].abs() >= F04_PARAMS["gap_fill_min_abs_bp"] / 1e4]
        gap_stats[coin] = {"weekends": int(len(per_coin[coin])), "mean_abs_gap_bp": _fd(float(per_coin[coin]["g"].abs().mean()) * 1e4, 2),
                           "p90_abs_gap_bp": _fd(float(per_coin[coin]["g"].abs().quantile(0.9)) * 1e4, 2),
                           "gaps_ge_min": int(len(big)),
                           "gap_fill_within_24h_rate": _fd(float(big["filled"].mean()) if len(big) else None, 4)}

    z_all: Dict[str, pd.Series] = {}
    for coin, f in frames.items():
        wk = _weekend_rows(f.index)
        z_thr = F04_PARAMS["z_threshold"]
        s_fade = f04_signal(f["close"].to_numpy(), wk["close_row"].to_numpy(), wk["reopen_row"].to_numpy(), z_thr=z_thr, flip=-1)
        s_all = f04_signal(f["close"].to_numpy(), wk["close_row"].to_numpy(), wk["reopen_row"].to_numpy(), z_thr=0.0, flip=-1)
        reopen_rows = wk["reopen_row"].to_numpy()
        for name, arr in (("FADE_Z1", s_fade), ("FADE_ALL", s_all), ("MOMENTUM_Z1", -s_fade)):
            z_all[f"{coin}_{name}"] = pd.Series(arr[reopen_rows], index=pd.DatetimeIndex(wk["reopen_utc"]))

    cost_rt = 2.0 * (TAKER_BP + SLIP_TOP_BP) / 1e4
    out_variants: Dict[str, Any] = {}
    n_variants = 3
    for name in ("FADE_Z1", "FADE_ALL", "MOMENTUM_Z1"):
        legs: Dict[str, pd.Series] = {}
        legs2: Dict[str, pd.Series] = {}
        for coin, tbl in per_coin.items():
            side = z_all[f"{coin}_{name}"].reindex(tbl.index).fillna(0.0)
            gross = side * (tbl["exit"] / tbl["entry"] - 1.0)
            fund = -side * tbl["fund"]
            on = (side != 0).astype(float)
            legs[coin] = gross + fund - cost_rt * on
            legs2[coin] = gross + fund - 2.0 * cost_rt * on
        idx = next(iter(legs.values())).index
        pooled = pd.concat(legs.values(), axis=1).mean(axis=1)
        pooled2 = pd.concat(legs2.values(), axis=1).mean(axis=1)
        is_m, oos_m = _split_flags(idx, F04_PARAMS["oos_boundary"])
        trade_any = pd.concat([z_all[f"{c}_{name}"].reindex(idx).fillna(0.0).abs() for c in per_coin], axis=1).max(axis=1) > 0
        traded = pooled[trade_any.to_numpy()].to_numpy()
        out_variants[name] = {
            "weekends_traded": int(trade_any.sum()), "weekends_total": int(len(idx)),
            "mean_net_bp_per_traded_weekend": _fd(float(traded.mean()) * 1e4 if traded.size else None, 3),
            "hit_rate": _fd(float((traded > 0).mean()) if traded.size else None, 4),
            "full": _period_stats(pooled.to_numpy(), 52, REGISTRY_TRIALS + n_variants),
            "in_sample": _period_stats(pooled.to_numpy()[is_m], 52), "out_of_sample": _period_stats(pooled.to_numpy()[oos_m], 52),
            "double_cost_oos": _period_stats(pooled2.to_numpy()[oos_m], 52),
            "t_stat_traded_weekends": _fd(_tstat(traded), 3),
        }
    primary = "FADE_Z1"
    pv = out_variants[primary]
    mo = out_variants["MOMENTUM_Z1"]["out_of_sample"]["sharpe"]
    ok = bool(pv["out_of_sample"]["sharpe"] is not None and pv["out_of_sample"]["sharpe"] > Decimal("0.75")
              and pv["double_cost_oos"]["sharpe"] is not None and pv["double_cost_oos"]["sharpe"] > 0
              and mo is not None and mo <= 0)
    return {
        "spec": spec, "proof": proof, "backtested": True, "status": "REAL_HOURLY_WEEKEND_BACKTEST",
        "coins": sorted(frames), "window": {"start": "2020-01-01", "end": "2026-08-31", "oos_boundary": F04_PARAMS["oos_boundary"],
                                            "sealed_from": SEALED_FROM},
        "n_variants_declared": n_variants, "primary_variant": primary, "variants": out_variants, "gap_statistics": gap_stats,
        "pass_bar": {"oos_sharpe_gt": "0.75", "double_cost_oos_sharpe_gt": "0", "momentum_control_oos_sharpe_le": "0", "passed": ok},
        "calendar_check": {"edt_2026_07_10": [t.isoformat() for t in cme_weekend_window(date(2026, 7, 10))],
                           "est_2026_12_04": [t.isoformat() for t in cme_weekend_window(date(2026, 12, 4))]},
    }


# ---------------------------------------------------------------------------
# F01: cross-venue portfolio-margin capital efficiency and collateral router (exact Decimal)
# ---------------------------------------------------------------------------
# Hyperliquid numbers come from docs/GROUND_TRUTH.md (spot collateral 65% LTV, perps 5x; portfolio margin is refused on mainnet).
# Every other venue row is an ASSUMED public-rule parameter, tagged as such: nothing here has been recorded from a venue account.
F01_VENUES: Dict[str, Dict[str, str]] = {
    "HYPERLIQUID_UNIFIED": {"mode": "UNIFIED", "spot_collateral_ltv": "0.65", "perp_max_leverage": "5", "stress_floor_rate": "0.05",
                            "basis_shock": "0.02", "param_source": "REPO_GROUND_TRUTH_SECTION_4"},
    "OKX_PM": {"mode": "PORTFOLIO", "spot_collateral_ltv": "0.80", "perp_max_leverage": "10", "stress_floor_rate": "0.03",
               "basis_shock": "0.015", "param_source": "ASSUMED_PUBLIC_RULES_NOT_RECORDED"},
    "BYBIT_UTA": {"mode": "PORTFOLIO", "spot_collateral_ltv": "0.80", "perp_max_leverage": "10", "stress_floor_rate": "0.03",
                  "basis_shock": "0.015", "param_source": "ASSUMED_PUBLIC_RULES_NOT_RECORDED"},
    "DERIBIT_PM": {"mode": "PORTFOLIO", "spot_collateral_ltv": "0.85", "perp_max_leverage": "10", "stress_floor_rate": "0.02",
                   "basis_shock": "0.01", "param_source": "ASSUMED_PUBLIC_RULES_NOT_RECORDED"},
    "ISOLATED_ONLY_GENERIC": {"mode": "ISOLATED_ONLY", "spot_collateral_ltv": "0", "perp_max_leverage": "5", "stress_floor_rate": "0.20",
                              "basis_shock": "0.02", "param_source": "ASSUMED_CONSERVATIVE_DEFAULT"},
}
_F01_VENUE_ALIASES: Dict[str, str] = {"hyperliquid": "HYPERLIQUID_UNIFIED", "hl": "HYPERLIQUID_UNIFIED", "okx": "OKX_PM", "bybit": "BYBIT_UTA",
                                      "deribit": "DERIBIT_PM"}
F01_ISOLATED_LEVERAGE_CAP: Decimal = Decimal("5")


def f01_capital_rates(profile: Mapping[str, str]) -> Dict[str, Decimal]:
    """Capital needed per 1 of delta-neutral notional (spot long + perp short on one venue), isolated versus portfolio/unified margin.

    isolated = 1 (spot paid in full) + 1/L (perp initial margin, leverage capped at 5x);
    portfolio = 1 + max(0, stress_margin - spot_collateral_LTV): delta nets, only the basis shock (or the floor) needs margin and the
    spot leg counts as collateral at its LTV. A venue in ISOLATED_ONLY mode gets no netting at all.
    """
    ltv = _nonneg(profile["spot_collateral_ltv"], "ltv")
    lev = _pos(profile["perp_max_leverage"], "leverage")
    floor, basis = _nonneg(profile["stress_floor_rate"], "floor"), _nonneg(profile["basis_shock"], "basis_shock")
    if ltv > _ONE:
        raise FrontierInputError("ltv must be <= 1")
    iso = _ONE + _ONE / min(lev, F01_ISOLATED_LEVERAGE_CAP)
    if profile.get("mode") == "ISOLATED_ONLY":
        return {"isolated_capital_rate": iso, "pm_capital_rate": iso, "efficiency_multiplier": _ONE, "stress_margin_rate": floor,
                "free_margin_headroom_rate": _Z}
    stress = max(basis, floor)
    pm = _ONE + max(_Z, stress - ltv)
    return {"isolated_capital_rate": iso, "pm_capital_rate": pm, "efficiency_multiplier": iso / pm, "stress_margin_rate": stress,
            "free_margin_headroom_rate": max(_Z, ltv - stress)}


def f01_cross_venue_pair(funding_long_apr_pct: Any, funding_short_apr_pct: Any, *, long_leverage: Any = 5, short_leverage: Any = 5,
                         rebalance_bp: Any = 2, rebalances_per_year: Any = 12) -> Dict[str, Decimal]:
    """Perp long on venue A, perp short on venue B. Margin cannot net across venues, so portfolio margin gives no lift here."""
    fl, fs = _d(funding_long_apr_pct, "funding_long_apr_pct"), _d(funding_short_apr_pct, "funding_short_apr_pct")
    la, sh = _pos(long_leverage, "long_leverage"), _pos(short_leverage, "short_leverage")
    drag_pct = _nonneg(rebalance_bp, "rebalance_bp") * _nonneg(rebalances_per_year, "rebalances_per_year") / Decimal(100)  # bp per year -> percent
    net_apr = fs - fl - drag_pct
    cap_rate = _ONE / la + _ONE / sh
    return {"gross_differential_apr_pct": _q(fs - fl), "drag_apr_pct": _q(drag_pct), "net_apr_pct": _q(net_apr),
            "capital_rate": _q(cap_rate), "return_on_capital_pct": _q(net_apr / cap_rate), "pm_lift_multiplier": _ONE}


def _venue_key(name: Any) -> str:
    return _F01_VENUE_ALIASES.get(str(name).lower().strip(), "ISOLATED_ONLY_GENERIC")


def parse_rate_map(doc: Any, now_ms: int, *, max_future_ms: int = 60_000) -> Dict[str, Any]:
    """Validate ``state/usd_rate_map.json`` (the R1 borrow/lend map). Stale, future-dated or malformed maps fail closed (no quotes)."""
    empty: Dict[str, Any] = {"status": "ABSENT", "perp_carry": [], "borrow": [], "lend": [], "as_of_ms": None, "age_ms": None}
    if not isinstance(doc, Mapping):
        return empty
    as_of, max_age = doc.get("as_of_ms"), doc.get("max_quote_age_ms")
    if isinstance(as_of, bool) or not isinstance(as_of, int) or isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
        return dict(empty, status="MALFORMED_FAIL_CLOSED")
    age = int(now_ms) - as_of
    base = dict(empty, as_of_ms=as_of, age_ms=age)
    if age < -max_future_ms:
        return dict(base, status="FUTURE_DATED_FAIL_CLOSED")
    if age > max_age:
        return dict(base, status="STALE_FAIL_CLOSED")
    perp: List[Dict[str, Any]] = []
    for q in list(doc.get("lend_carry_ladder") or []) + [x for x in (doc.get("rate_quotes") or []) if isinstance(x, Mapping)]:
        if not isinstance(q, Mapping) or q.get("category") != "PERP_CARRY":
            continue
        try:
            perp.append({"venue": str(q["venue"]).lower(), "instrument": str(q["instrument"]),
                         "net_carry_apr_pct": _d(q["effective_lend_carry_apr_pct"], "carry"),
                         "liquidity_usd": _nonneg(q["available_liquidity_usd"], "liquidity")})
        except (KeyError, FrontierInputError):
            continue
    seen: set = set()
    uniq = []
    for p in sorted(perp, key=lambda r: (r["venue"], r["instrument"], str(r["net_carry_apr_pct"]))):
        key = (p["venue"], p["instrument"])
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    borrow: List[Dict[str, Any]] = []
    for q in (doc.get("borrow_ladder") or []):
        try:
            if q.get("effective_borrow_apr_pct") is None:
                continue
            borrow.append({"venue": str(q["venue"]).lower(), "category": str(q.get("category", "")),
                           "apr_pct": _d(q["effective_borrow_apr_pct"], "borrow"), "liquidity_usd": _nonneg(q["available_liquidity_usd"], "liq")})
        except (KeyError, AttributeError, FrontierInputError):
            continue
    lend: List[Dict[str, Any]] = []
    for q in (doc.get("rate_quotes") or []):
        try:
            if q.get("category") == "DEFI_LENDING" and q.get("effective_lend_carry_apr_pct") is not None:
                lend.append({"venue": str(q["venue"]).lower(), "instrument": str(q.get("instrument", "")),
                             "apr_pct": _d(q["effective_lend_carry_apr_pct"], "lend")})
        except (KeyError, AttributeError, FrontierInputError):
            continue
    return dict(base, status="FRESH", perp_carry=uniq, borrow=sorted(borrow, key=lambda r: (r["apr_pct"], r["venue"])),
                lend=sorted(lend, key=lambda r: (-r["apr_pct"], r["venue"], r["instrument"])))


def f01_allocate(capital_usd: Any, opportunities: Sequence[Mapping[str, Any]], *, portfolio_margin: bool = True,
                 participation: Any = "0.02", venue_cap: Any = "0.40", rebalance_bp: Any = 2, rebalances_per_year: Any = 12) -> Dict[str, Any]:
    """Greedy collateral router: best return-on-capital first, bounded by venue liquidity, a per-venue concentration cap and capital."""
    cap = _pos(capital_usd, "capital_usd")
    part, vcap = _pos(participation, "participation"), _pos(venue_cap, "venue_cap")
    if vcap > _ONE or part > _ONE:
        raise FrontierInputError("participation and venue_cap must be <= 1")
    drag_pct = _nonneg(rebalance_bp, "rebalance_bp") * _nonneg(rebalances_per_year, "rebalances_per_year") / Decimal(10000) * Decimal(100)
    rows = []
    for o in opportunities:
        key = _venue_key(o["venue"])
        rates = f01_capital_rates(F01_VENUES[key])
        crate = rates["pm_capital_rate"] if portfolio_margin else rates["isolated_capital_rate"]
        net_apr = _d(o["net_carry_apr_pct"], "net_carry_apr_pct") - drag_pct
        rows.append({"venue": str(o["venue"]).lower(), "venue_profile": key, "instrument": str(o["instrument"]), "net_apr_pct": net_apr,
                     "liquidity_usd": _nonneg(o["liquidity_usd"], "liquidity_usd"), "capital_rate": crate, "roc_pct": net_apr / crate,
                     "headroom_rate": rates["free_margin_headroom_rate"] if portfolio_margin else _Z})
    rows.sort(key=lambda r: (-r["roc_pct"], r["venue"], r["instrument"]))
    remaining, used_by_venue = cap, {}
    out: List[Dict[str, Any]] = []
    for r in rows:
        if r["net_apr_pct"] <= _Z or remaining <= _Z:
            continue
        venue_room = vcap * cap - used_by_venue.get(r["venue"], _Z)
        notional = min(r["liquidity_usd"] * part, remaining / r["capital_rate"], max(_Z, venue_room) / r["capital_rate"])
        if notional <= _Z:
            continue
        capital_used = notional * r["capital_rate"]
        remaining -= capital_used
        used_by_venue[r["venue"]] = used_by_venue.get(r["venue"], _Z) + capital_used
        out.append({"venue": r["venue"], "venue_profile": r["venue_profile"], "instrument": r["instrument"], "notional_usd": _q(notional, Decimal("0.01")),
                    "capital_used_usd": _q(capital_used, Decimal("0.01")), "net_apr_pct": _q(r["net_apr_pct"]), "roc_pct": _q(r["roc_pct"]),
                    "carry_usd_per_year": _q(notional * r["net_apr_pct"] / Decimal(100), Decimal("0.01")),
                    "headroom_usd": _q(notional * r["headroom_rate"], Decimal("0.01"))})
    carry = sum((a["carry_usd_per_year"] for a in out), _Z)
    return {"capital_usd": _q(cap, Decimal("0.01")), "allocations": out, "deployed_capital_usd": _q(cap - remaining, Decimal("0.01")),
            "idle_capital_usd": _q(remaining, Decimal("0.01")), "total_notional_usd": _q(sum((a["notional_usd"] for a in out), _Z), Decimal("0.01")),
            "carry_usd_per_year": _q(carry, Decimal("0.01")), "return_on_total_capital_pct": _q(carry / cap * Decimal(100)),
            "headroom_usd": _q(sum((a["headroom_usd"] for a in out), _Z), Decimal("0.01")), "portfolio_margin": bool(portfolio_margin)}


def f01_collateral_stacking(headroom_usd: Any, capital_usd: Any, avg_net_carry_apr_pct: Any, borrow_apr_pct: Any, *, safety: Any = "0.5",
                            rebalance_bp: Any = 2, rebalances_per_year: Any = 12, borrow_liquidity_usd: Any = None) -> Dict[str, Decimal]:
    """Borrow against spare collateral (``safety`` share of the headroom) and recycle it into the same carry: incremental bp per year on capital."""
    head, cap = _nonneg(headroom_usd, "headroom_usd"), _pos(capital_usd, "capital_usd")
    saf = _d(safety, "safety")
    if not (_Z <= saf <= _ONE):
        raise FrontierInputError("safety must be within [0, 1]")
    borrowed = head * saf
    if borrow_liquidity_usd is not None:
        borrowed = min(borrowed, _nonneg(borrow_liquidity_usd, "borrow_liquidity_usd"))
    drag_pct = _nonneg(rebalance_bp, "rebalance_bp") * _nonneg(rebalances_per_year, "rebalances_per_year") / Decimal(100)  # bp per year -> percent
    spread = _d(avg_net_carry_apr_pct, "avg_net_carry_apr_pct") - _d(borrow_apr_pct, "borrow_apr_pct") - drag_pct
    usd = max(_Z, spread) / Decimal(100) * borrowed
    return {"borrowed_usd": _q(borrowed, Decimal("0.01")), "spread_apr_pct": _q(spread), "incremental_usd_per_year": _q(usd, Decimal("0.01")),
            "incremental_bp_per_year_on_capital": _q(usd / cap * _TEN4, Decimal("0.01"))}


def f01_carry_signal(funding_daily: np.ndarray, *, win: int = 14, top_k: int = 3, hurdle_daily: float = 1.0e-4) -> np.ndarray:
    """Row-aligned selection weights: at day t, hold the ``top_k`` coins with the highest trailing ``win``-day mean funding above a hurdle."""
    x = np.asarray(funding_daily, dtype=np.float64)
    t, k = x.shape
    avail = np.isfinite(x)
    cs = np.cumsum(np.where(avail, x, 0.0), axis=0)
    ca = np.cumsum(avail.astype(np.float64), axis=0)
    mean = np.full((t, k), -np.inf)
    s = cs[win:] - cs[:-win]
    c = ca[win:] - ca[:-win]
    with np.errstate(divide="ignore", invalid="ignore"):
        m = np.where(c >= win, s / win, -np.inf)
    mean[win:] = m
    w = np.zeros((t, k))
    for i in range(win, t):
        order = np.argsort(-mean[i], kind="stable")[:top_k]
        pick = order[mean[i][order] > hurdle_daily]
        if pick.size:
            w[i, pick] = 1.0 / top_k
    return w


def _funding_panel(data: Path, max_coins: int = 40, end: pd.Timestamp = CARRY_FAMILY_END) -> Optional[pd.DataFrame]:
    try:
        early = {f[:-8] for f in os.listdir(data / "funding_early") if f.endswith(".parquet")}
        recent = {f[len("binance_"):-len("USDT.parquet")] for f in os.listdir(data / "funding")
                  if f.startswith("binance_") and f.endswith("USDT.parquet") and not f.endswith("_2022.parquet")}
    except OSError:
        return None
    cols: Dict[str, pd.Series] = {}
    for coin in sorted(early & recent)[:max_coins]:
        s = _load_funding(data, coin, end)
        if s is not None:
            d = s.groupby(s.index.floor("D")).sum()
            cols[coin] = d
    if len(cols) < 5:
        return None
    panel = pd.DataFrame(cols).sort_index()
    return panel[(panel.index >= STUDY_START) & (panel.index <= min(end, STUDY_END))]


F01_BT: Dict[str, Any] = {"win": 14, "top_k": 3, "hurdle_daily": 1.0e-4, "one_way_cost_bp_per_unit_turnover": 15.5, "oos_boundary": "2023-01-01"}


def _f01_backtest(panel: pd.DataFrame, hl_rates: Mapping[str, Decimal]) -> Dict[str, Any]:
    x = panel.to_numpy(dtype=np.float64)
    w = f01_carry_signal(x, win=F01_BT["win"], top_k=F01_BT["top_k"], hurdle_daily=F01_BT["hurdle_daily"])
    fut = np.vstack([np.where(np.isfinite(x[1:]), x[1:], 0.0), np.zeros((1, x.shape[1]))])   # funding paid over the day AFTER the decision
    gross = (w * fut).sum(axis=1)
    turn = np.abs(np.diff(w, axis=0, prepend=np.zeros((1, w.shape[1])))).sum(axis=1)
    net = gross - turn * F01_BT["one_way_cost_bp_per_unit_turnover"] / 1e4
    net[-1] = 0.0
    avail = np.isfinite(x)
    ew = np.where(avail, 1.0, 0.0)
    ew = ew / np.maximum(ew.sum(axis=1, keepdims=True), 1.0)
    control = (ew * fut).sum(axis=1)
    control[-1] = 0.0
    idx = panel.index
    is_m, oos_m = _split_flags(idx, F01_BT["oos_boundary"])
    iso_rate = float(hl_rates["isolated_capital_rate"])
    pm_rate = float(hl_rates["pm_capital_rate"])
    n_var = 1
    out = {"notional": {"full": _period_stats(net, 365, REGISTRY_TRIALS + n_var), "in_sample": _period_stats(net[is_m], 365),
                        "out_of_sample": _period_stats(net[oos_m], 365)},
           "control_all_coins_equal_weight_oos": _period_stats(control[oos_m], 365),
           "days_invested_pct": _fd(float((w.sum(axis=1) > 0).mean()) * 100.0, 2), "coins": int(x.shape[1]),
           "mean_annual_turnover_units": _fd(float(turn.mean()) * 365.0, 2)}
    ann = {}
    for label, mask in (("full", np.ones_like(is_m)), ("in_sample", is_m), ("out_of_sample", oos_m)):
        a = float(net[mask].mean()) * 365.0
        ann[label] = {"notional_pct_per_year": _fd(a * 100.0, 3), "roc_isolated_pct_per_year": _fd(a / iso_rate * 100.0, 3),
                      "roc_portfolio_margin_pct_per_year": _fd(a / pm_rate * 100.0, 3),
                      "incremental_bp_per_year_from_pm": _fd((a / pm_rate - a / iso_rate) * 1e4, 2)}
    out["annualised_net_carry"] = ann
    out["selection_uplift_oos_bp_per_day_vs_control"] = _fd((float(np.nanmean(net[oos_m])) - float(np.nanmean(control[oos_m]))) * 1e4, 3)
    return out


def build_f01(data: Optional[Path], state: Optional[Path], now_ms: int) -> Dict[str, Any]:
    venues = {}
    for name, prof in F01_VENUES.items():
        r = f01_capital_rates(prof)
        venues[name] = {"mode": prof["mode"], "param_source": prof["param_source"], "spot_collateral_ltv": _d(prof["spot_collateral_ltv"]),
                        "isolated_capital_rate": _q(r["isolated_capital_rate"]), "pm_capital_rate": _q(r["pm_capital_rate"]),
                        "efficiency_multiplier": _q(r["efficiency_multiplier"]), "stress_margin_rate": _q(r["stress_margin_rate"]),
                        "free_margin_headroom_rate": _q(r["free_margin_headroom_rate"])}
    hl = f01_capital_rates(F01_VENUES["HYPERLIQUID_UNIFIED"])
    pair = f01_cross_venue_pair("3.00", "10.95", rebalance_bp=2, rebalances_per_year=12)
    doc = _read_strict_json(state / "usd_rate_map.json") if state is not None else None
    rmap = parse_rate_map(doc, now_ms)
    alloc_block: Dict[str, Any] = {"rate_map_status": rmap["status"], "rate_map_as_of_ms": rmap["as_of_ms"], "rate_map_age_ms": rmap["age_ms"]}
    capital = Decimal("100000")
    if rmap["status"] == "FRESH" and rmap["perp_carry"]:
        pm = f01_allocate(capital, rmap["perp_carry"], portfolio_margin=True)
        iso = f01_allocate(capital, rmap["perp_carry"], portfolio_margin=False)
        inc_bp = _q((pm["carry_usd_per_year"] - iso["carry_usd_per_year"]) / capital * _TEN4, Decimal("0.01"))
        avg_apr = (sum((a["net_apr_pct"] * a["notional_usd"] for a in pm["allocations"]), _Z) / pm["total_notional_usd"]) if pm["total_notional_usd"] > _Z else _Z
        cheapest = next((b for b in rmap["borrow"] if b["liquidity_usd"] >= Decimal("1000")), None)
        stack = (f01_collateral_stacking(pm["headroom_usd"], capital, avg_apr, cheapest["apr_pct"], borrow_liquidity_usd=cheapest["liquidity_usd"])
                 if cheapest is not None else None)
        alloc_block.update({"capital_usd": capital, "portfolio_margin": pm, "isolated_baseline": iso, "incremental_bp_per_year_on_capital": inc_bp,
                            "multiplier_total_notional": _q(pm["total_notional_usd"] / iso["total_notional_usd"]) if iso["total_notional_usd"] > _Z else None,
                            "collateral_stacking": stack, "cheapest_borrow_apr_pct": _q(cheapest["apr_pct"]) if cheapest else None,
                            "best_lend_apr_pct": _q(rmap["lend"][0]["apr_pct"]) if rmap["lend"] else None})
    else:
        alloc_block["note"] = "No fresh R1 rate map; no allocation is produced (fail closed). The venue table above needs no map."

    # real funding history: causal carry selection, then the margin model scales return on capital
    panel = _funding_panel(data) if data is not None else None
    if panel is not None:
        pin = {"funding_daily": panel.to_numpy(dtype=np.float64)}
        origin = "REAL_DATA"
    else:
        rng = np.random.default_rng(40_001)
        pin = {"funding_daily": rng.normal(2.0e-4, 3.0e-4, (900, 8))}
        origin = "SYNTHETIC_FIXTURE"
    proof = causal_proof(lambda funding_daily: f01_carry_signal(funding_daily), pin, shuffle=("funding_daily",), origin=origin)
    res: Dict[str, Any] = {"venue_capital_efficiency": venues, "allocator": alloc_block, "proof": proof,
                           "cross_venue_pair_example": dict(pair, note="HYPOTHETICAL_FUNDING_INPUTS_NOT_MEASURED_CROSS_VENUE_LEGS_DO_NOT_NET"),
                           "spec": {"backtest_params": {k: (str(v) if isinstance(v, float) else v) for k, v in F01_BT.items()},
                                    "funding_proxy": "BINANCE_8H_FUNDING_AS_PROXY_FOR_PERP_CARRY_NOT_VENUE_NATIVE",
                                    "margin_model": "SCENARIO_MARGIN_RATES_FROM_VENUE_PROFILE_TABLE_NOT_RECORDED_VENUE_TABLES"}}
    if panel is None:
        res.update({"backtested": False, "status": "NO_LOCAL_FUNDING_DATA", "reason": "data/funding and data/funding_early not found"})
        return res
    res.update({"backtested": True, "status": "REAL_FUNDING_SELECTION_BACKTEST", "backtest": _f01_backtest(panel, hl),
                "window": {"start": str(panel.index[0].date()), "end": str(panel.index[-1].date()), "oos_boundary": F01_BT["oos_boundary"],
                           "sealed_from": SEALED_FROM}, "n_variants_declared": 1, "primary_variant": "TOP3_14D_FUNDING_SELECTION"})
    return res


# ---------------------------------------------------------------------------
# F03: KRW/USD regulated rail model for Upbit kimchi premium harvesting (exact Decimal)
# ---------------------------------------------------------------------------
# ASSUMED rail parameters. The owner and counsel replace these; nothing here proves a lawful route exists.
F03_RAIL: Dict[str, str] = {
    "transfer_notional_usd": "10000", "spot_buy_bp": "9", "perp_hedge_roundtrip_bp": "13", "upbit_taker_bp": "5", "fx_spread_bp": "25",
    "stable_ramp_spread_bp": "10", "withdrawal_fee_usd": "30", "wire_fee_usd": "15", "transit_hours": "50", "dwell_hours": "6",
    "annual_remittance_cap_usd": "50000", "hedge_funding_apr_pct": "0",
}


def f03_cycle_economics(premium_bp: Any, rail: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
    """Net result of one harvest loop: buy BTC globally (hedged), move it to the Korean venue, sell at the premium, repatriate the KRW.

    net_bp = premium - (spot + hedge + exchange fee + FX + stable ramp + fixed fees/notional) + hedge funding earned in transit.
    Annualised return on capital multiplies by the loops per year, which the remittance cap bounds. Exact decimal throughout.
    """
    r = {**F03_RAIL, **(rail or {})}
    prem = _d(premium_bp, "premium_bp")
    notional = _pos(r["transfer_notional_usd"], "transfer_notional_usd")
    var_cost = sum((_nonneg(r[k], k) for k in ("spot_buy_bp", "perp_hedge_roundtrip_bp", "upbit_taker_bp", "fx_spread_bp", "stable_ramp_spread_bp")), _Z)
    fixed_bp = (_nonneg(r["withdrawal_fee_usd"], "withdrawal_fee_usd") + _nonneg(r["wire_fee_usd"], "wire_fee_usd")) / notional * _TEN4
    transit_h, dwell_h = _pos(r["transit_hours"], "transit_hours"), _nonneg(r["dwell_hours"], "dwell_hours")
    cycle_days = (transit_h + dwell_h) / Decimal(24)
    funding_bp = _d(r["hedge_funding_apr_pct"], "hedge_funding_apr_pct") * (transit_h / Decimal(24)) / Decimal(365) * Decimal(100)
    cost_bp = var_cost + fixed_bp
    net_bp = prem - cost_bp + funding_bp
    loops_uncapped = Decimal(365) / cycle_days
    cap = _pos(r["annual_remittance_cap_usd"], "annual_remittance_cap_usd")
    loops_cap = cap / notional
    loops = min(loops_uncapped, loops_cap)
    return {"premium_bp": _q(prem), "total_cost_bp": _q(cost_bp), "break_even_premium_bp": _q(cost_bp - funding_bp), "net_bp_per_loop": _q(net_bp),
            "cycle_days": _q(cycle_days), "loops_per_year_uncapped": _q(loops_uncapped), "loops_per_year_cap_bound": _q(loops),
            "net_annualised_return_on_capital_pct": _q(net_bp * loops / _TEN4 * Decimal(100)),
            "max_annual_profit_usd": _q(max(_Z, net_bp) / _TEN4 * cap, Decimal("0.01")), "cap_is_binding": bool(loops_cap < loops_uncapped)}


def f03_band_signal(premium_bp: np.ndarray, *, min_hist: int = 8, window: int = 336, q_entry: float = 0.85, q_exit: float = 0.35) -> np.ndarray:
    """+1 when the premium is at or above the trailing ``q_entry`` quantile of PRIOR samples, -1 at or below ``q_exit``, else 0."""
    p = np.asarray(premium_bp, dtype=np.float64)
    out = np.zeros(p.shape[0])
    for i in range(p.shape[0]):
        hist = p[max(0, i - window):i]
        hist = hist[np.isfinite(hist)]
        if hist.size < min_hist or not math.isfinite(p[i]):
            continue
        if p[i] >= np.quantile(hist, q_entry):
            out[i] = 1.0
        elif p[i] <= np.quantile(hist, q_exit):
            out[i] = -1.0
    return out


def _read_kimchi_samples(state: Optional[Path]) -> List[Tuple[str, Decimal]]:
    """Hourly Upbit premium measurements from the recorder (each file is one strict-JSON sample). Anything malformed is skipped."""
    if state is None:
        return []
    out: List[Tuple[str, Decimal]] = []
    combined = _read_strict_json(state / "venue_measurements.json")
    if isinstance(combined, Mapping) and isinstance(combined.get("upbit_kimchi"), Mapping):
        try:
            out.append((str(combined["upbit_kimchi"].get("hour_utc", "")), _d(combined["upbit_kimchi"]["premium_bp"], "premium_bp")))
        except (KeyError, FrontierInputError):
            pass
    d = state / "venue_measurements"
    try:
        names = sorted(n for n in os.listdir(d) if n.startswith("kimchi_arb_upbit.") and n.endswith(".json") and "manifest" not in n)
    except OSError:
        names = []
    for n in names:
        doc = _read_strict_json(d / n)
        try:
            if isinstance(doc, Mapping):
                out.append((str(doc["hour_utc"]), _d(doc["premium_bp"], "premium_bp")))
        except (KeyError, FrontierInputError):
            continue
    uniq = {h: v for h, v in out if h}
    return sorted(uniq.items())


def build_f03(state: Optional[Path], now_ms: int) -> Dict[str, Any]:
    samples = _read_kimchi_samples(state)
    rng = np.random.default_rng(40_003)
    fx = np.zeros(600)
    for i in range(1, 600):
        fx[i] = 0.97 * fx[i - 1] + rng.normal(0, 12.0)
    fixture = 130.0 + fx
    proof = causal_proof(lambda premium_bp: f03_band_signal(premium_bp), {"premium_bp": fixture}, shuffle=("premium_bp",), origin="SYNTHETIC_FIXTURE")
    res: Dict[str, Any] = {"proof": proof, "backtested": False, "rail_assumptions": {k: _d(v) for k, v in F03_RAIL.items()},
                           "rail_parameter_status": "ASSUMED_NOT_MEASURED_OWNER_AND_COUNSEL_MUST_REPLACE",
                           "compliance": {"status": "CONDITIONAL_OWNER_AND_COUNSEL_SIGN_OFF", "lawful_rail_available": False,
                                          "note": "Korean KYC, AML and foreign-exchange rules apply; no onshore KRW account or lawful FX route exists."}}
    if not samples:
        res.update({"status": "NO_LIVE_PREMIUM_MEASUREMENT", "premium_samples": 0,
                    "reason": "No recorder samples found; the rail model still prices a premium sweep so the break-even is visible."})
    else:
        vals = np.array([float(v) for _, v in samples])
        last_h, last_v = samples[-1]
        try:
            age_h = (now_ms - int(pd.Timestamp(last_h).timestamp() * 1000)) / 3_600_000.0
        except (ValueError, TypeError):
            age_h = float("inf")
        fresh = bool(math.isfinite(age_h) and -1.0 <= age_h <= 6.0)
        res.update({
            "status": "LIVE_MEASURED_MODEL" if fresh else "STALE_FAIL_CLOSED", "premium_samples": len(samples),
            "premium_stats_bp": {"last": _q(last_v), "mean": _fd(float(vals.mean()), 2), "min": _fd(float(vals.min()), 2),
                                 "max": _fd(float(vals.max()), 2)},
            "history_status": "INSUFFICIENT_HISTORY_N_LT_30_BANDS_ARE_INDICATIVE" if len(samples) < 30 else "BANDS_FROM_RECORDED_HISTORY",
            "last_sample_age_hours": _fd(age_h, 2),
            "entry_band_bp_q85": _fd(float(np.quantile(vals, 0.85)), 2), "exit_band_bp_q35": _fd(float(np.quantile(vals, 0.35)), 2),
        })
        if fresh:
            res["economics_at_last_premium"] = f03_cycle_economics(last_v)
            res["economics_at_mean_premium"] = f03_cycle_economics(_q(Decimal(repr(float(vals.mean())))))
    res["premium_sweep_bp"] = {str(p): f03_cycle_economics(p) for p in (50, 100, 150, 250, 400)}
    return res


# ---------------------------------------------------------------------------
# F05: Pendle PT/YT fixed-yield engine and DeFi vault rotator (exact Decimal)
# ---------------------------------------------------------------------------
def pt_fixed_apy_pct(pt_price: Any, days_to_maturity: Any) -> Decimal:
    """Fixed APY (percent, compounded) of buying a principal token at ``pt_price`` (in underlying) and holding to par at maturity."""
    p, days = _pos(pt_price, "pt_price"), _pos(days_to_maturity, "days_to_maturity")
    if p >= _ONE:
        raise FrontierInputError("pt_price must be < 1 underlying (a PT at or above par has no fixed yield)")
    with localcontext() as ctx:
        ctx.prec = 40
        apy = ((_ONE / p).ln() * Decimal(365) / days).exp() - _ONE
    return _q(apy * Decimal(100))


def pt_price_from_apy(apy_pct: Any, days_to_maturity: Any) -> Decimal:
    a, days = _d(apy_pct, "apy_pct") / Decimal(100), _pos(days_to_maturity, "days_to_maturity")
    if a <= Decimal(-1):
        raise FrontierInputError("apy must be > -100%")
    with localcontext() as ctx:
        ctx.prec = 40
        return _q((-(_ONE + a).ln() * days / Decimal(365)).exp())


def implied_apy_zscore(history_pct: Sequence[Any], current_pct: Any, *, min_obs: int = 20) -> Optional[Decimal]:
    """Exact z-score of the current implied APY against its trailing history (sample std). None when the history is too short or flat."""
    h = [_d(v, "history") for v in history_pct]
    if len(h) < min_obs:
        return None
    mean = sum(h, _Z) / Decimal(len(h))
    var = sum(((v - mean) ** 2 for v in h), _Z) / Decimal(len(h) - 1)
    if var <= _Z:
        return None
    return _q((_d(current_pct, "current_pct") - mean) / var.sqrt())


def pt_hold_to_maturity(pt_price: Any, days: Any, notional_usd: Any, *, gas_usd_round_trip: Any = 12, entry_slippage_bp: Any = 5,
                        underlying_price: Any = 1, depeg_floor: Any = "0.995", depeg_haircut_bp: Any = 50) -> Dict[str, Any]:
    """Net APY of a PT held to maturity after gas amortisation, entry slippage and a depeg haircut gate (fails closed below the floor)."""
    n, dd = _pos(notional_usd, "notional_usd"), _pos(days, "days")
    under, floor = _pos(underlying_price, "underlying_price"), _pos(depeg_floor, "depeg_floor")
    gross = pt_fixed_apy_pct(pt_price, dd)
    if under < floor:
        return {"allowed": False, "reason": "UNDERLYING_BELOW_DEPEG_FLOOR", "gross_apy_pct": gross, "net_apy_pct": None}
    gas_pct = _nonneg(gas_usd_round_trip, "gas") / n * Decimal(100) * Decimal(365) / dd
    slip_pct = _nonneg(entry_slippage_bp, "slippage") / _TEN4 * Decimal(100) * Decimal(365) / dd
    hair_pct = _nonneg(depeg_haircut_bp, "haircut") / _TEN4 * Decimal(100) * Decimal(365) / dd
    net = gross - gas_pct - slip_pct - hair_pct
    return {"allowed": True, "reason": "OK", "gross_apy_pct": gross, "gas_drag_apy_pct": _q(gas_pct), "slippage_drag_apy_pct": _q(slip_pct),
            "depeg_haircut_apy_pct": _q(hair_pct), "net_apy_pct": _q(net)}


def should_roll_maturity(days_to_maturity: Any, current_net_apy_pct: Any, next_net_apy_pct: Any, notional_usd: Any, *, roll_window_days: Any = 14,
                         roll_gas_usd: Any = 20, hysteresis_pct: Any = "0.5", new_tenor_days: Any = 90) -> Dict[str, Any]:
    """Roll only inside the roll window and only if the next market's net APY beats the alternative by roll gas (annualised over the new tenor) plus hysteresis."""
    dd, win = _nonneg(days_to_maturity, "days_to_maturity"), _pos(roll_window_days, "roll_window_days")
    n = _pos(notional_usd, "notional_usd")
    gas_pct = _nonneg(roll_gas_usd, "roll_gas_usd") / n * Decimal(100)
    edge = _d(next_net_apy_pct, "next") - _d(current_net_apy_pct, "current")
    need = gas_pct * Decimal(365) / _pos(new_tenor_days, "new_tenor_days") + _nonneg(hysteresis_pct, "hysteresis_pct")
    return {"in_roll_window": bool(dd <= win), "edge_apy_pct": _q(edge), "required_edge_apy_pct": _q(need), "roll": bool(dd <= win and edge > need)}


def rotate_vaults(candidates: Sequence[Mapping[str, Any]], current: str, notional_usd: Any, *, horizon_days: Any = 30, move_gas_usd: Any = 15,
                  move_slippage_bp: Any = 3, hysteresis_bp: Any = 25) -> Dict[str, Any]:
    """Move capital only if the extra yield over the horizon exceeds round-trip gas, slippage and a hysteresis margin. Depegged vaults are excluded."""
    n, hz = _pos(notional_usd, "notional_usd"), _pos(horizon_days, "horizon_days")
    by_name: Dict[str, Decimal] = {}
    excluded: List[str] = []
    for c in candidates:
        name = str(c["name"])
        if c.get("depegged"):
            excluded.append(name)
            continue
        by_name[name] = _d(c["net_apy_pct"], "net_apy_pct")
    if current not in by_name:
        return {"action": "HOLD_FAIL_CLOSED", "reason": "CURRENT_VAULT_NOT_QUOTED_OR_DEPEGGED", "excluded": excluded}
    best = sorted(by_name.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    extra_usd = (best[1] - by_name[current]) / Decimal(100) * n * hz / Decimal(365)
    cost_usd = _nonneg(move_gas_usd, "move_gas_usd") * 2 + n * _nonneg(move_slippage_bp, "move_slippage_bp") / _TEN4 + n * _nonneg(hysteresis_bp, "hysteresis_bp") / _TEN4
    move = bool(best[0] != current and extra_usd > cost_usd)
    return {"action": "ROTATE" if move else "HOLD", "from": current, "to": best[0] if move else current, "best_name": best[0], "best_apy_pct": _q(best[1]),
            "current_apy_pct": _q(by_name[current]), "extra_usd_over_horizon": _q(extra_usd, Decimal("0.01")), "switch_cost_usd": _q(cost_usd, Decimal("0.01")),
            "excluded": excluded}


def f05_zscore_signal(funding_daily: np.ndarray, *, win_mean: int = 30, win_z: int = 365) -> np.ndarray:
    """Causal z-score of the trailing ``win_mean``-day mean floating yield against its own trailing ``win_z``-day history."""
    x = np.asarray(funding_daily, dtype=np.float64)
    x = np.where(np.isfinite(x), x, 0.0)
    cs = np.cumsum(x)
    ma = np.full(x.shape[0], np.nan)
    ma[win_mean - 1:] = (cs[win_mean - 1:] - np.concatenate([[0.0], cs[:-win_mean]])) / win_mean
    ma0 = np.where(np.isfinite(ma), ma, 0.0)
    c1, c2 = np.cumsum(ma0), np.cumsum(ma0 * ma0)
    z = np.full(x.shape[0], np.nan)
    for i in range(win_mean - 1 + win_z, x.shape[0]):
        s1, s2 = c1[i] - c1[i - win_z], c2[i] - c2[i - win_z]
        var = max(s2 / win_z - (s1 / win_z) ** 2, 0.0)
        if var > 0:
            z[i] = (ma[i] - s1 / win_z) / math.sqrt(var)
    return z


def _f05_premise(data: Path) -> Dict[str, Any]:
    """Real data: does a rich floating yield (z>0) mean-revert? Non-overlapping 30d samples, BTC+ETH funding as the floating-yield analogue."""
    rows = []
    for coin in ("BTC", "ETH"):
        s = _load_funding(data, coin, CARRY_FAMILY_END)
        if s is None:
            continue
        d = s.groupby(s.index.floor("D")).sum()
        x = d.to_numpy()
        z = f05_zscore_signal(x)
        ma = pd.Series(x, index=d.index).rolling(30).mean().to_numpy()
        fwd = pd.Series(x, index=d.index).rolling(30).mean().shift(-30).to_numpy()
        for i in range(0, len(x), 30):
            if np.isfinite(z[i]) and np.isfinite(fwd[i]) and np.isfinite(ma[i]):
                rows.append((d.index[i], coin, z[i], fwd[i] - ma[i]))
    if len(rows) < 20:
        return {"status": "INSUFFICIENT_DATA"}
    df = pd.DataFrame(rows, columns=["t", "coin", "z", "dy"]).sort_values("t")
    out: Dict[str, Any] = {"status": "REAL_FLOATING_YIELD_PREMISE", "samples": int(len(df)), "sampling": "NON_OVERLAPPING_30D_BTC_ETH_BINANCE_FUNDING",
                           "note": "A mean-reversion premise for the floating leg, not a Pendle P&L: no implied-APY history is on disk. BTC and ETH funding are highly correlated, so the effective sample is smaller than n.",
                           "window_end": "2024-12-31", "oos_label": "LATE_DEVELOPMENT_NOT_THE_REGISTERED_HOLDOUT"}
    for label, m in (("in_sample", df["t"] < pd.Timestamp("2023-01-01")), ("out_of_sample", df["t"] >= pd.Timestamp("2023-01-01"))):
        sub = df[m]
        if len(sub) >= 8:
            rho = float(sub["z"].corr(sub["dy"]))
            n = len(sub)
            tt = rho * math.sqrt((n - 2) / max(1e-12, 1 - rho * rho))
            hi = sub[sub["z"] > 0.5]
            out[label] = {"n": int(n), "corr_z_vs_forward_change": _fd(rho, 4), "t_stat": _fd(tt, 3),
                          "mean_forward_change_bp_per_day_when_rich": _fd(float(hi["dy"].mean()) * 1e4 if len(hi) else None, 3), "n_rich": int(len(hi))}
    return out


def build_f05(data: Optional[Path], state: Optional[Path], now_ms: int) -> Dict[str, Any]:
    series = None
    if data is not None:
        s = _load_funding(data, "BTC", CARRY_FAMILY_END)
        if s is not None:
            series = s.groupby(s.index.floor("D")).sum().to_numpy()
    if series is not None and len(series) > 600:
        pin, origin = {"funding_daily": series}, "REAL_DATA"
    else:
        rng = np.random.default_rng(40_005)
        pin, origin = {"funding_daily": rng.normal(2.0e-4, 3.0e-4, 1200)}, "SYNTHETIC_FIXTURE"
    proof = causal_proof(lambda funding_daily: f05_zscore_signal(funding_daily), pin, shuffle=("funding_daily",), origin=origin)
    example = {"label": "WORKED_EXAMPLE_HYPOTHETICAL_INPUTS_NOT_MEASURED_NO_PENDLE_DATA_ON_DISK",
               "pt_price": Decimal("0.975"), "days_to_maturity": Decimal("90"), "notional_usd": Decimal("50000")}
    example["fixed_apy_pct"] = pt_fixed_apy_pct(example["pt_price"], example["days_to_maturity"])
    example["hold_to_maturity"] = pt_hold_to_maturity(example["pt_price"], example["days_to_maturity"], example["notional_usd"])
    example["depegged_underlying"] = pt_hold_to_maturity(example["pt_price"], example["days_to_maturity"], example["notional_usd"], underlying_price="0.99")
    example["roll_decision_inside_window"] = should_roll_maturity(10, example["hold_to_maturity"]["net_apy_pct"], "9.5", example["notional_usd"])
    doc = _read_strict_json(state / "usd_rate_map.json") if state is not None else None
    rmap = parse_rate_map(doc, now_ms)
    res: Dict[str, Any] = {"proof": proof, "worked_example": example, "rate_map_status": rmap["status"],
                           "pendle_quotes_recorded": False, "backtested": False,
                           "pendle_status": "NO_PENDLE_IMPLIED_APY_HISTORY_ON_DISK_NO_PT_PNL_IS_CLAIMED"}
    if rmap["status"] == "FRESH" and any(q["apr_pct"] > _Z for q in rmap["lend"]):
        cands = [{"name": f"{q['venue']}:{q['instrument']}", "net_apy_pct": q["apr_pct"]} for q in rmap["lend"] if q["apr_pct"] > _Z][:8]
        res["live_vault_candidates"] = [{"name": c["name"], "net_apy_pct": _q(c["net_apy_pct"])} for c in cands]
        cur = cands[-1]["name"] if len(cands) > 1 else cands[0]["name"]
        res["rotator_decision_on_live_quotes"] = dict(rotate_vaults(cands, cur, Decimal("50000")), assumed_current_holding=cur,
                                                       assumption="ILLUSTRATIVE_CURRENT_HOLDING_IS_THE_LOWEST_YIELD_QUOTE")
    if data is not None:
        prem = _f05_premise(data)
        res["floating_yield_premise"] = prem
        res["premise_tested"] = prem.get("status") == "REAL_FLOATING_YIELD_PREMISE"
    else:
        res["premise_tested"] = False
    res["status"] = "EXACT_ENGINE_PLUS_REAL_FLOATING_PREMISE" if res.get("premise_tested") else "EXACT_ENGINE_ONLY"
    return res


# ---------------------------------------------------------------------------
# F08: bridge liquidity-imbalance and intent-solver fill economics (exact Decimal)
# ---------------------------------------------------------------------------
# ASSUMED protocol parameters. No auction, fill or fee history is recorded, so nothing here is a measured edge.
F08_PROTOCOLS: Dict[str, Dict[str, str]] = {
    "ACROSS": {"fee_bp": "4.0", "dst_gas_usd": "0.40", "src_gas_usd": "0.05", "rebalance_bp": "1.5", "inventory_days": "2", "failure_prob": "0.0005", "failure_loss_bp": "40"},
    "STARGATE": {"fee_bp": "6.0", "dst_gas_usd": "0.60", "src_gas_usd": "0.40", "rebalance_bp": "2.5", "inventory_days": "3", "failure_prob": "0.0004", "failure_loss_bp": "40"},
    "COW": {"fee_bp": "5.0", "dst_gas_usd": "3.50", "src_gas_usd": "0", "rebalance_bp": "1.0", "inventory_days": "0.5", "failure_prob": "0.0010", "failure_loss_bp": "30"},
    "UNISWAPX": {"fee_bp": "5.5", "dst_gas_usd": "3.00", "src_gas_usd": "0", "rebalance_bp": "1.0", "inventory_days": "0.5", "failure_prob": "0.0010", "failure_loss_bp": "30"},
}
F08_COST_OF_CAPITAL_APR: Decimal = Decimal("0.08")
F08_FIXED_COST_USD_PER_DAY: Decimal = Decimal("40")


def bridge_pool_fee_bp(balance_ratio: Any, *, base_bp: Any = 4, slope_bp: Any = 60) -> Decimal:
    """Imbalance-priced bridge fee: base plus a quadratic term as the destination pool falls below target. Higher fee = bigger solver spread."""
    r = _d(balance_ratio, "balance_ratio")
    if r < _Z or r > Decimal(3):
        raise FrontierInputError("balance_ratio must be within [0, 3]")
    short = max(_Z, _ONE - r)
    return _q(_nonneg(base_bp, "base_bp") + _nonneg(slope_bp, "slope_bp") * short * short)


def solver_fill_economics(fill_usd: Any, protocol: Mapping[str, Any], *, cost_of_capital_apr: Any = F08_COST_OF_CAPITAL_APR) -> Dict[str, Decimal]:
    """Expected net profit of filling one intent: fee - rebalance - inventory carry - failure expectation, minus gas. Exact decimal."""
    n = _pos(fill_usd, "fill_usd")
    fee, reb = _nonneg(protocol["fee_bp"], "fee_bp"), _nonneg(protocol["rebalance_bp"], "rebalance_bp")
    carry = _nonneg(cost_of_capital_apr, "cost_of_capital_apr") * _nonneg(protocol["inventory_days"], "inventory_days") / Decimal(365) * _TEN4
    fail = _nonneg(protocol["failure_prob"], "failure_prob") * _nonneg(protocol["failure_loss_bp"], "failure_loss_bp")
    if _d(protocol["failure_prob"]) > _ONE:
        raise FrontierInputError("failure_prob must be <= 1")
    gas = _nonneg(protocol["dst_gas_usd"], "dst_gas_usd") + _nonneg(protocol["src_gas_usd"], "src_gas_usd")
    net_bp_before_gas = fee - reb - carry - fail
    net_usd = n * net_bp_before_gas / _TEN4 - gas
    return {"net_bp_before_gas": _q(net_bp_before_gas), "gas_usd": _q(gas, Decimal("0.01")), "net_usd": _q(net_usd, Decimal("0.01")),
            "net_bp_after_gas": _q(net_usd / n * _TEN4),
            "break_even_fill_usd": _q(gas / (net_bp_before_gas / _TEN4), Decimal("0.01")) if net_bp_before_gas > _Z else None}


def f08_plan_fills(opportunities: Sequence[Mapping[str, Any]], inventory_usd_by_chain: Mapping[str, Any], *, turnover_cap_per_day: Any = 3,
                   min_net_usd: Any = "0.25") -> Dict[str, Any]:
    """Greedy fill selection: best net bp first, bounded by per-chain inventory turnover. Skips any fill whose net is below ``min_net_usd`` (atomic-failure guard)."""
    cap = _pos(turnover_cap_per_day, "turnover_cap_per_day")
    floor = _nonneg(min_net_usd, "min_net_usd")
    room = {c: _nonneg(v, f"inventory[{c}]") * cap for c, v in inventory_usd_by_chain.items()}
    scored = []
    for o in opportunities:
        econ = solver_fill_economics(o["fill_usd"], F08_PROTOCOLS[o["protocol"]] if isinstance(o["protocol"], str) else o["protocol"])
        scored.append((econ["net_bp_after_gas"], str(o.get("id", "")), o, econ))
    scored.sort(key=lambda t: (-t[0], t[1]))
    chosen, skipped, total = [], 0, _Z
    for _, _, o, econ in scored:
        chain, fill = o["chain"], _pos(o["fill_usd"], "fill_usd")
        if econ["net_usd"] < floor or chain not in room or room[chain] < fill:
            skipped += 1
            continue
        room[chain] -= fill
        total += econ["net_usd"]
        chosen.append({"id": str(o.get("id", "")), "chain": chain, "fill_usd": _q(fill, Decimal("0.01")), "net_usd": econ["net_usd"]})
    return {"chosen": chosen, "skipped": skipped, "expected_net_usd": _q(total, Decimal("0.01")),
            "inventory_room_left_usd": {c: _q(v, Decimal("0.01")) for c, v in sorted(room.items())}}


def f08_imbalance_signal(balance_ratio: np.ndarray, *, halflife: int = 12, enter_below: float = 0.9) -> np.ndarray:
    """Causal EWMA of the destination-pool balance ratio; +1 (provide liquidity there) while the smoothed ratio sits below ``enter_below``."""
    x = np.asarray(balance_ratio, dtype=np.float64)
    alpha = 1.0 - 0.5 ** (1.0 / halflife)
    out = np.zeros(x.shape[0])
    ew = np.nan
    for i in range(x.shape[0]):
        v = x[i]
        if math.isfinite(v):
            ew = v if not math.isfinite(ew) else alpha * v + (1.0 - alpha) * ew
        out[i] = 1.0 if (math.isfinite(ew) and ew < enter_below) else 0.0
    return out


def build_f08() -> Dict[str, Any]:
    rng = np.random.default_rng(40_008)
    ratio = np.clip(1.0 + 0.35 * np.sin(np.arange(800) / 35.0) + rng.normal(0, 0.03, 800), 0.3, 1.5)
    proof = causal_proof(lambda balance_ratio: f08_imbalance_signal(balance_ratio), {"balance_ratio": ratio}, shuffle=("balance_ratio",),
                         origin="SYNTHETIC_FIXTURE")
    unit: Dict[str, Any] = {}
    for name, p in F08_PROTOCOLS.items():
        unit[name] = {"fee_bp": _d(p["fee_bp"]), "at_1k_usd": solver_fill_economics("1000", p), "at_10k_usd": solver_fill_economics("10000", p),
                      "at_50k_usd": solver_fill_economics("50000", p)}
    fills = [{"id": f"s{i:02d}", "protocol": proto, "chain": chain, "fill_usd": size}
             for i, (proto, chain, size) in enumerate([("ACROSS", "base", "5000"), ("ACROSS", "arbitrum", "20000"), ("STARGATE", "arbitrum", "8000"),
                                                       ("COW", "ethereum", "15000"), ("UNISWAPX", "ethereum", "25000"), ("ACROSS", "base", "2000"),
                                                       ("STARGATE", "base", "40000"), ("COW", "ethereum", "800")])]
    inventory = {"base": "30000", "arbitrum": "30000", "ethereum": "30000"}
    plan = f08_plan_fills(fills, inventory)
    daily_fills_usd = sum((_d(c["fill_usd"]) for c in plan["chosen"]), _Z)
    gross_daily = plan["expected_net_usd"]
    return {
        "proof": proof, "backtested": False, "status": "EXACT_ENGINE_SCENARIO_ONLY_PARAMETERS_ASSUMED",
        "parameter_status": "ASSUMED_NOT_MEASURED_NO_AUCTION_FILL_OR_FEE_HISTORY_RECORDED",
        "protocol_unit_economics": unit, "fee_curve_bp_by_balance_ratio": {str(r): bridge_pool_fee_bp(r) for r in ("1.0", "0.9", "0.7", "0.5", "0.3")},
        "scenario": {"label": "ILLUSTRATIVE_SCENARIO_NOT_A_FORECAST", "inventory_usd_by_chain": {c: _d(v) for c, v in inventory.items()},
                     "turnover_cap_per_day": Decimal(3), "plan": plan, "daily_fill_volume_usd": _q(daily_fills_usd, Decimal("0.01")),
                     "fixed_cost_usd_per_day_assumed": F08_FIXED_COST_USD_PER_DAY,
                     "net_after_fixed_cost_usd_per_day": _q(gross_daily - F08_FIXED_COST_USD_PER_DAY, Decimal("0.01")),
                     "gross_over_fixed_cost_ratio": _q(gross_daily / F08_FIXED_COST_USD_PER_DAY)},
        "permission_status": "SOLVER_WHITELISTING_OR_BONDING_NOT_HELD",
    }


# ---------------------------------------------------------------------------
# F06: unlock / new-listing decay / pre-market convergence unified event engine
# ---------------------------------------------------------------------------
F06_PARAMS: Dict[str, Any] = {"min_frac": 0.01, "adv_win": 30, "adv_floor_usd": 2.0e6, "cooldown_days": 14, "beta_win": 60, "min_beta_obs": 30,
                              "max_concurrent": 10, "placebo_shift_days": 37, "listing_entry_day": 3, "listing_hold_days": 7,
                              "unlock_post_hold_days": 7, "unlock_pre_entry_off": -3, "unlock_pre_exit_off": 1, "oos_boundary": "2023-07-01"}


def f06_unlock_signal(unlocked_cum: np.ndarray, qvol: np.ndarray, *, min_frac: float = 0.01, adv_win: int = 30, adv_floor: float = 2.0e6,
                      cooldown: int = 14) -> np.ndarray:
    """Event flag at the unlock day t: that day's newly unlocked tokens are at least ``min_frac`` of the cumulative unlocked so far, and the
    prior ``adv_win``-day median quote volume clears a liquidity floor. A cooldown de-clusters events. Reads nothing after t."""
    cum = np.asarray(unlocked_cum, dtype=np.float64)
    n = cum.shape[0]
    prev = np.concatenate([[np.nan], cum[:-1]])
    with np.errstate(divide="ignore", invalid="ignore"):
        daily = cum - prev
        frac = np.where((prev > 0) & (daily > 0), daily / prev, 0.0)
    adv = pd.Series(np.asarray(qvol, dtype=np.float64)).rolling(adv_win, min_periods=adv_win).median().shift(1).to_numpy()
    cand = np.isfinite(frac) & (frac >= min_frac) & np.isfinite(adv) & (adv >= adv_floor)
    out = np.zeros(n)
    last = -10 ** 9
    for i in np.flatnonzero(cand):
        if i - last > cooldown:
            out[i] = 1.0
            last = i
    return out


def premarket_convergence_bp(perp_px: Any, first_spot_px: Any, funding_apr_pct: Any, days_to_spot: Any, *, taker_bp: Any = Decimal("4.5"),
                             slip_bp: Any = Decimal("6")) -> Dict[str, Decimal]:
    """Pre-market perp versus the first spot print. A rich perp is shorted and the basis is captured at convergence. Exact decimal.

    gross = (perp - spot) / perp; carry = funding the short receives over the wait; costs = round trip taker plus slippage.
    A perp below the first print is not harvested by this rule (it would be a long, which this engine does not model).
    """
    p, s = _pos(perp_px, "perp_px"), _pos(first_spot_px, "first_spot_px")
    days = _nonneg(days_to_spot, "days_to_spot")
    gross_bp = (p - s) / p * _TEN4
    carry_bp = _d(funding_apr_pct, "funding_apr_pct") * days / Decimal(365) * Decimal(100)
    cost_bp = Decimal(2) * (_nonneg(taker_bp, "taker_bp") + _nonneg(slip_bp, "slip_bp"))
    net = gross_bp + carry_bp - cost_bp
    return {"gross_basis_bp": _q(gross_bp), "funding_carry_bp": _q(carry_bp), "cost_bp": _q(cost_bp), "net_bp": _q(net),
            "harvestable": bool(gross_bp > _Z and net > _Z)}


def _load_universe_daily(data: Path, sym: str) -> Optional[pd.DataFrame]:
    p = data / "universe_ohlcv" / f"{sym}.parquet"
    try:
        if not p.is_file():
            return None
        df = pd.read_parquet(p, columns=["close", "qvol"]).astype("float64")
    except (OSError, ValueError, KeyError):
        return None
    df.index = pd.DatetimeIndex(df.index).normalize()
    return _clip(df, STUDY_START, CARRY_FAMILY_END)


def _load_funding_daily_raw(data: Path, sym: str, index: pd.DatetimeIndex) -> Optional[np.ndarray]:
    p = data / "funding_raw" / f"{sym}.parquet"
    try:
        if not p.is_file():
            return None
        df = pd.read_parquet(p, columns=["t", "rate"])
        t = pd.to_datetime(df["t"]).dt.floor("D")
        s = pd.Series(df["rate"].astype("float64").to_numpy(), index=t).groupby(level=0).sum()
    except (OSError, ValueError, KeyError):
        return None
    return s.reindex(index).to_numpy(dtype=np.float64)


def _f06_event_net(close_c: np.ndarray, close_b: np.ndarray, fund_c: np.ndarray, fund_b: np.ndarray, a: int, b: int, *, cost_mult: float = 1.0,
                   min_beta_obs: int = 30, beta_win: int = 60) -> Optional[float]:
    """Hedged short of the coin from the close of day a to the close of day b: short coin, long beta x BTC, funding both legs, costs. a<b."""
    n = close_c.shape[0]
    if a < 1 or b <= a or b >= n:
        return None
    lo = max(1, a - beta_win + 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        rc = np.log(close_c[lo:a + 1] / close_c[lo - 1:a])
        rb = np.log(close_b[lo:a + 1] / close_b[lo - 1:a])
    ok = np.isfinite(rc) & np.isfinite(rb)
    beta = 1.0
    if ok.sum() >= min_beta_obs and np.var(rb[ok]) > 0:
        beta = float(np.clip(np.cov(rc[ok], rb[ok])[0, 1] / np.var(rb[ok], ddof=1), 0.0, 3.0))
    fc, fb = fund_c[a + 1:b + 1], fund_b[a + 1:b + 1]
    if not (np.isfinite(fc).all() and np.isfinite(fb).all() and fc.size > 0):
        return None
    short = -(close_c[b] / close_c[a] - 1.0)
    hedge = beta * (close_b[b] / close_b[a] - 1.0)
    cost = (2.0 * (TAKER_BP + SLIP_ALT_BP) + beta * 2.0 * (TAKER_BP + SLIP_TOP_BP)) * cost_mult / 1e4
    net = short + hedge + float(fc.sum()) - beta * float(fb.sum()) - cost
    return float(net) if math.isfinite(net) else None


def _event_table(events: List[Dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(events, columns=["entry", "exit", "coin", "net", "net2x", "placebo"]) if events else pd.DataFrame(
        columns=["entry", "exit", "coin", "net", "net2x", "placebo"])


def _event_stats(tbl: pd.DataFrame, n_variants: int) -> Dict[str, Any]:
    if tbl.empty:
        return {"events": 0, "status": "NO_EVENTS"}
    k = F06_PARAMS["max_concurrent"]
    cal = pd.date_range("2022-01-01", CARRY_FAMILY_END.normalize(), freq="D")
    book = pd.Series(0.0, index=cal)
    ex = tbl.groupby("exit")["net"].sum() / k
    book.loc[ex.index.intersection(book.index)] += ex.reindex(ex.index.intersection(book.index)).to_numpy()
    oos_cut = pd.Timestamp(F06_PARAMS["oos_boundary"])
    is_m, oos_m = np.asarray(tbl["entry"] < oos_cut), np.asarray(tbl["entry"] >= oos_cut)
    is_b, oos_b = _split_flags(book.index, F06_PARAMS["oos_boundary"])
    month = tbl.groupby(tbl["entry"].dt.to_period("M"))["net"].mean().to_numpy()

    def blk(mask: np.ndarray) -> Dict[str, Any]:
        v = tbl["net"].to_numpy()[mask]
        return {"events": int(v.size), "mean_net_bp": _fd(float(v.mean()) * 1e4 if v.size else None, 2),
                "hit_rate": _fd(float((v > 0).mean()) if v.size else None, 4), "t_stat": _fd(_tstat(v), 3)}

    return {
        "events": int(len(tbl)), "all": blk(np.ones(len(tbl), dtype=bool)), "in_sample": blk(is_m), "out_of_sample": blk(oos_m),
        "median_net_bp": _fd(float(tbl["net"].median()) * 1e4, 2), "t_stat_month_clustered": _fd(_tstat(month), 3),
        "double_cost_out_of_sample_mean_bp": _fd(float(tbl["net2x"].to_numpy()[oos_m].mean()) * 1e4 if oos_m.any() else None, 2),
        "placebo_shifted_mean_bp": _fd(float(np.nanmean(tbl["placebo"].to_numpy())) * 1e4 if tbl["placebo"].notna().any() else None, 2),
        "book": {"full": _period_stats(book.to_numpy(), 365, REGISTRY_TRIALS + n_variants), "in_sample": _period_stats(book.to_numpy()[is_b], 365),
                 "out_of_sample": _period_stats(book.to_numpy()[oos_b], 365)},
    }


def build_f06(data: Optional[Path]) -> Dict[str, Any]:
    spec = {"params": {k: (str(v) if isinstance(v, float) else v) for k, v in F06_PARAMS.items()},
            "unlock_data_caveat": "UNLOCK_SCHEDULES_ARE_TODAYS_VERSION_NOT_POINT_IN_TIME_PRE_VARIANT_ASSUMES_SCHEDULE_PUBLIC_3_DAYS_AHEAD",
            "window": {"start": "2022-01-01", "end": "2024-12-31", "oos_boundary": F06_PARAMS["oos_boundary"],
                       "oos_label": "LATE_DEVELOPMENT_NOT_THE_REGISTERED_HOLDOUT", "sealed_from": "2025-01-01"},
            "premarket_leg": "MODEL_ONLY_NO_PREMARKET_PERP_RECORDER_ON_DISK"}
    coins: List[str] = []
    btc = None
    if data is not None:
        try:
            un = {f[:-8] for f in os.listdir(data / "unlocks") if f.endswith(".parquet")}
            uni = {f[:-12] for f in os.listdir(data / "universe_ohlcv") if f.endswith("USDT.parquet")}
            coins = sorted(c for c in un if c in uni and c != "BTC")
        except OSError:
            coins = []
        btc = _load_universe_daily(data, "BTCUSDT")
    rng = np.random.default_rng(40_006)

    # causal proof on the coin with the most events that has a long enough history, else a seeded fixture
    pin: Optional[Dict[str, np.ndarray]] = None
    origin = "SYNTHETIC_FIXTURE"
    loaded: Dict[str, Tuple[pd.DataFrame, pd.Series]] = {}
    if data is not None and btc is not None:
        for c in coins:
            px = _load_universe_daily(data, c + "USDT")
            try:
                u = pd.read_parquet(data / "unlocks" / f"{c}.parquet")["unlocked"].astype("float64")
            except (OSError, ValueError, KeyError):
                continue
            if px is None or len(px) < 200:
                continue
            u.index = pd.DatetimeIndex(u.index).normalize()
            cum = u[~u.index.duplicated(keep="last")].sort_index().reindex(px.index, method="ffill")
            loaded[c] = (px, cum)
    best, best_ev = None, -1
    for c, (px, cum) in loaded.items():
        e = int(f06_unlock_signal(cum.to_numpy(), px["qvol"].to_numpy()).sum())
        if e > best_ev:
            best, best_ev = c, e
    if best is not None and best_ev >= 2:
        px, cum = loaded[best]
        pin, origin = {"unlocked_cum": cum.to_numpy(), "qvol": px["qvol"].to_numpy()}, "REAL_DATA"
    if pin is None:
        n = 900
        cumf = np.cumsum(np.where(rng.random(n) < 0.02, rng.uniform(0.02, 0.1, n) * 1e6, rng.uniform(0, 1e3, n))) + 1e6
        pin = {"unlocked_cum": cumf, "qvol": rng.uniform(3e6, 9e6, n)}
    proof = causal_proof(lambda unlocked_cum, qvol: f06_unlock_signal(unlocked_cum, qvol, adv_floor=F06_PARAMS["adv_floor_usd"]), pin,
                         shuffle=("unlocked_cum", "qvol"), origin=origin)
    premarket_example = {"label": "WORKED_EXAMPLE_HYPOTHETICAL_INPUTS_NOT_MEASURED_NO_PREMARKET_RECORDER",
                         "result": premarket_convergence_bp("1.20", "1.10", "10", "3")}
    base: Dict[str, Any] = {"spec": spec, "proof": proof, "premarket_convergence_example": premarket_example}
    if data is None or btc is None or not loaded:
        base.update({"backtested": False, "status": "NO_LOCAL_EVENT_DATA", "reason": "data/unlocks, data/universe_ohlcv or funding_raw not found"})
        return base

    fb = _load_funding_daily_raw(data, "BTCUSDT", btc.index)
    if fb is None:
        base.update({"backtested": False, "status": "NO_BTC_FUNDING_FOR_HEDGE"})
        return base
    shift = F06_PARAMS["placebo_shift_days"]
    ev_pre: List[Dict[str, Any]] = []
    ev_post: List[Dict[str, Any]] = []
    skipped_no_funding = 0
    for c, (px, cum) in loaded.items():
        fc = _load_funding_daily_raw(data, c + "USDT", px.index)
        if fc is None:
            skipped_no_funding += 1
            continue
        bc = btc["close"].reindex(px.index).to_numpy()
        fbc = pd.Series(fb, index=btc.index).reindex(px.index).to_numpy()
        flag = f06_unlock_signal(cum.to_numpy(), px["qvol"].to_numpy(), min_frac=F06_PARAMS["min_frac"], adv_win=F06_PARAMS["adv_win"],
                                 adv_floor=F06_PARAMS["adv_floor_usd"], cooldown=F06_PARAMS["cooldown_days"])
        cl = px["close"].to_numpy()
        for i in np.flatnonzero(flag):
            for off_in, off_out, bucket in ((0, F06_PARAMS["unlock_post_hold_days"], ev_post),
                                            (F06_PARAMS["unlock_pre_entry_off"], F06_PARAMS["unlock_pre_exit_off"], ev_pre)):
                a, b = int(i) + off_in, int(i) + off_out
                net = _f06_event_net(cl, bc, fc, fbc, a, b)
                if net is None:
                    continue
                net2 = _f06_event_net(cl, bc, fc, fbc, a, b, cost_mult=2.0)
                plc = _f06_event_net(cl, bc, fc, fbc, a + shift, b + shift)
                bucket.append({"entry": px.index[a], "exit": px.index[b], "coin": c, "net": net, "net2x": net2 if net2 is not None else np.nan,
                               "placebo": plc if plc is not None else np.nan})

    # listing decay: first Binance perp launch notice per coin; short from first bar + 3 days for 7 days
    ev_list: List[Dict[str, Any]] = []
    try:
        notices = pd.read_parquet(data / "notices" / "listings.parquet", columns=["released", "arm", "coin"])
    except (OSError, ValueError, KeyError):
        notices = pd.DataFrame(columns=["released", "arm", "coin"])
    first = notices[notices["arm"] == "perp"].sort_values("released").drop_duplicates("coin", keep="first")
    for row in first.itertuples(index=False):
        day = pd.Timestamp(row.released).normalize()
        if day < pd.Timestamp("2022-01-03") or day > CARRY_FAMILY_END:
            continue
        for sym in (f"{row.coin}USDT", f"1000{row.coin}USDT", f"1000000{row.coin}USDT"):
            px = _load_universe_daily(data, sym)
            if px is None or len(px) < 15:
                continue
            if not (day - pd.Timedelta(days=2) <= px.index[0] <= day + pd.Timedelta(days=10)):
                continue
            a, b = F06_PARAMS["listing_entry_day"], F06_PARAMS["listing_entry_day"] + F06_PARAMS["listing_hold_days"]
            if b >= len(px) or np.nanmedian(px["qvol"].to_numpy()[:a + 1]) < F06_PARAMS["adv_floor_usd"]:
                break
            fc = _load_funding_daily_raw(data, sym, px.index)
            if fc is None:
                break
            bc = btc["close"].reindex(px.index).to_numpy()
            fbc = pd.Series(fb, index=btc.index).reindex(px.index).to_numpy()
            cl = px["close"].to_numpy()
            net = _f06_event_net(cl, bc, fc, fbc, a, b, min_beta_obs=10 ** 6)
            if net is None:
                break
            net2 = _f06_event_net(cl, bc, fc, fbc, a, b, cost_mult=2.0, min_beta_obs=10 ** 6)
            plc = _f06_event_net(cl, bc, fc, fbc, a + shift, b + shift, min_beta_obs=10 ** 6)
            ev_list.append({"entry": px.index[a], "exit": px.index[b], "coin": row.coin, "net": net, "net2x": net2 if net2 is not None else np.nan,
                            "placebo": plc if plc is not None else np.nan})
            break
    n_variants = 3
    variants = {"UNLOCK_POST_H7": _event_stats(_event_table(ev_post), n_variants),
                "UNLOCK_PRE_T3_T1": _event_stats(_event_table(ev_pre), n_variants),
                "LISTING_DECAY_D3_H7": _event_stats(_event_table(ev_list), n_variants)}
    primary = "UNLOCK_POST_H7"
    pv = variants[primary]
    oos_sh = pv.get("book", {}).get("out_of_sample", {}).get("sharpe") if pv.get("events") else None
    dbl = pv.get("double_cost_out_of_sample_mean_bp") if pv.get("events") else None
    plc_mean = pv.get("placebo_shifted_mean_bp") if pv.get("events") else None
    is_mean = pv.get("in_sample", {}).get("mean_net_bp") if pv.get("events") else None
    passed = bool(oos_sh is not None and oos_sh > Decimal("0.75") and dbl is not None and dbl > 0 and (plc_mean is None or plc_mean <= 0)
                  and is_mean is not None and is_mean > 0)
    base.update({"backtested": True, "status": "REAL_EVENT_STUDY_ON_DAILY_LAKE", "coins_with_unlocks_and_prices": len(loaded),
                 "coins_skipped_no_funding": skipped_no_funding, "n_variants_declared": n_variants, "primary_variant": primary, "variants": variants,
                 "pass_bar": {"oos_book_sharpe_gt": "0.75", "double_cost_oos_mean_bp_gt": "0", "placebo_mean_bp_le": "0", "in_sample_mean_bp_gt": "0",
                              "passed": passed}})
    return base


# ---------------------------------------------------------------------------
# F07: wing-hedged VRP, 25-delta skew, calendar spread and gamma-scalp options engine
# ---------------------------------------------------------------------------
F07_PARAMS: Dict[str, Any] = {"tenor_days": 7, "short_delta": 0.25, "wing_delta": 0.10, "sell_iv_haircut": 0.015, "buy_iv_haircut": 0.025,
                              "skew_put25": 1.05, "skew_call25": 1.02, "skew_put10": 1.15, "skew_call10": 1.10, "half_vol_target": 0.5,
                              "iv_lag_days": 1, "gate_ma": 200, "gate_slope_days": 20, "gamma_sleeve_weight": 0.25, "oos_boundary": "2024-07-01",
                              "window_start": "2023-06-20", "window_end": "2025-06-30"}
_erf_v = np.vectorize(math.erf, otypes=[float])
_ND = NormalDist()


def _ncdf(x: Any) -> np.ndarray:
    return 0.5 * (1.0 + _erf_v(np.asarray(x, dtype=np.float64) / math.sqrt(2.0)))


def _bs(S: np.ndarray, K: np.ndarray, T: float, sig: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    sd = sig * math.sqrt(T)
    d1 = (np.log(S / K) + 0.5 * sig * sig * T) / sd
    d2 = d1 - sd
    call = S * _ncdf(d1) - K * _ncdf(d2)
    return call, call - S + K


def _strike(S: np.ndarray, sig: np.ndarray, T: float, delta: float, kind: str) -> np.ndarray:
    z = _ND.inv_cdf(delta)
    sd = sig * math.sqrt(T)
    return S * np.exp((-z if kind == "call" else z) * sd + 0.5 * sig * sig * T)


def _fee_open(S: np.ndarray, price: np.ndarray, cm: float) -> np.ndarray:
    return cm * np.minimum(0.0003 * S, 0.125 * np.maximum(price, 0.0))


def _fee_deliv(ST: np.ndarray, intrinsic: np.ndarray, cm: float) -> np.ndarray:
    return np.where(intrinsic > 0, cm * np.minimum(0.00015 * ST, 0.125 * intrinsic), 0.0)


def f07_tranche_returns(S0: np.ndarray, S7: np.ndarray, iv: np.ndarray, structure: str, *, cm: float = 1.0, put10: Optional[float] = None,
                        call10: Optional[float] = None) -> np.ndarray:
    """Net return per unit of S0 for one 7-day short-volatility tranche, priced at executable (not mid) vols with Deribit-style fees.

    structure: STRADDLE (short ATM), STRANGLE25 (short 25-delta put and call), CONDOR (short 25-delta body, long 10-delta wings).
    Shorts are sold at iv x skew - sell haircut; wings are bought at iv x skew + buy haircut. Skew multipliers are ASSUMED parameters.
    """
    P = F07_PARAMS
    T = P["tenor_days"] / 365.0
    S0, S7, iv = (np.asarray(a, dtype=np.float64) for a in (S0, S7, iv))
    hs, hb = P["sell_iv_haircut"] * cm, P["buy_iv_haircut"] * cm
    sell = lambda m: np.maximum(iv * m - hs, 1e-4)  # noqa: E731
    buy = lambda m: iv * m + hb  # noqa: E731
    if structure == "STRADDLE":
        c, p = _bs(S0, S0, T, sell(1.0))
        credit = c + p - _fee_open(S0, c, cm) - _fee_open(S0, p, cm)
        pay = np.abs(S7 - S0)
        fees = _fee_deliv(S7, np.maximum(S7 - S0, 0.0), cm) + _fee_deliv(S7, np.maximum(S0 - S7, 0.0), cm)
        return (credit - pay - fees) / S0
    ksp, ksc = _strike(S0, iv, T, P["short_delta"], "put"), _strike(S0, iv, T, P["short_delta"], "call")
    sp = _bs(S0, ksp, T, sell(P["skew_put25"]))[1]
    sc = _bs(S0, ksc, T, sell(P["skew_call25"]))[0]
    credit = sp + sc - _fee_open(S0, sp, cm) - _fee_open(S0, sc, cm)
    pay = np.maximum(ksp - S7, 0.0) + np.maximum(S7 - ksc, 0.0)
    fees = _fee_deliv(S7, np.maximum(ksp - S7, 0.0), cm) + _fee_deliv(S7, np.maximum(S7 - ksc, 0.0), cm)
    if structure == "CONDOR":
        klp, klc = _strike(S0, iv, T, P["wing_delta"], "put"), _strike(S0, iv, T, P["wing_delta"], "call")
        lp = _bs(S0, klp, T, buy(put10 if put10 is not None else P["skew_put10"]))[1]
        lc = _bs(S0, klc, T, buy(call10 if call10 is not None else P["skew_call10"]))[0]
        credit = credit - lp - lc - _fee_open(S0, lp, cm) - _fee_open(S0, lc, cm)
        pay = pay - np.maximum(klp - S7, 0.0) - np.maximum(S7 - klc, 0.0)
        fees = fees + _fee_deliv(S7, np.maximum(klp - S7, 0.0), cm) + _fee_deliv(S7, np.maximum(S7 - klc, 0.0), cm)
    elif structure != "STRANGLE25":
        raise FrontierInputError("unknown structure")
    return (credit - pay - fees) / S0


def f07_gamma_scalp_returns(path: np.ndarray, iv: np.ndarray, *, cm: float = 1.0) -> np.ndarray:
    """Long ATM straddle bought at the ask, delta-hedged daily with the entry IV, closed at expiry. ``path`` is (n, 8): S0..S7. Net return per S0."""
    P = F07_PARAMS
    S = np.asarray(path, dtype=np.float64)
    iv = np.asarray(iv, dtype=np.float64)
    S0 = S[:, 0]
    sig_buy = iv + P["buy_iv_haircut"] * cm
    c, p = _bs(S0, S0, 7 / 365.0, sig_buy)
    cost = c + p + _fee_open(S0, c, cm) + _fee_open(S0, p, cm)
    hedge_pnl = np.zeros(S.shape[0])
    hedge_cost = np.zeros(S.shape[0])
    prev = np.zeros(S.shape[0])
    for k in range(7):
        tau = (7 - k) / 365.0
        d1 = (np.log(S[:, k] / S0) + 0.5 * iv * iv * tau) / (iv * math.sqrt(tau))
        delta = 2.0 * _ncdf(d1) - 1.0
        hedge_pnl += -delta * (S[:, k + 1] - S[:, k])
        hedge_cost += np.abs(delta - prev) * S[:, k] * (TAKER_BP + SLIP_TOP_BP) * cm / 1e4
        prev = delta
    hedge_cost += np.abs(prev) * S[:, 7] * (TAKER_BP + SLIP_TOP_BP) * cm / 1e4
    pay = np.abs(S[:, 7] - S0)
    fees = _fee_deliv(S[:, 7], np.maximum(S[:, 7] - S0, 0.0), cm) + _fee_deliv(S[:, 7], np.maximum(S0 - S[:, 7], 0.0), cm)
    return (pay + hedge_pnl - cost - hedge_cost - fees) / S0


def f07_signal(close_d: np.ndarray, *, ma: int = 200, slope_days: int = 20) -> np.ndarray:
    """Causal calm-uptrend gate on daily closes: close above its 200-day mean and that mean rising over 20 days (1.0 = open, 0.0 = shut)."""
    c = np.asarray(close_d, dtype=np.float64)
    cs = np.concatenate([[0.0], np.cumsum(np.where(np.isfinite(c), c, 0.0))])
    m = np.full(c.shape[0], np.nan)
    m[ma - 1:] = (cs[ma:] - cs[:-ma]) / ma
    slope = np.full(c.shape[0], np.nan)
    slope[ma - 1 + slope_days:] = m[ma - 1 + slope_days:] / m[ma - 1:-slope_days] - 1.0
    return np.where(np.isfinite(slope) & (c > m) & (slope > 0), 1.0, 0.0)


def _realised_vol(close_d: np.ndarray, win: int = 30) -> np.ndarray:
    lr = np.concatenate([[np.nan], np.diff(np.log(close_d))])
    return pd.Series(lr).rolling(win, min_periods=win).std().to_numpy() * math.sqrt(365.0)


# --- exact decimal Black-Scholes (zero rate) for the calendar-spread and chain-quote API -------------------------------------------------------
def _dec_ncdf(x: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 60
        z = x / Decimal(2).sqrt()
        if z > 7:
            return _ONE
        if z < -7:
            return _Z
        term, total, n = z, z, 0
        z2 = z * z
        while abs(term) > Decimal(10) ** -50 and n < 400:
            n += 1
            term = -term * z2 / Decimal(n)
            total += term / Decimal(2 * n + 1)
        pi = Decimal("3.14159265358979323846264338327950288419716939937510582097494")
        erf = Decimal(2) / pi.sqrt() * total
        return (_ONE + erf) / Decimal(2)


def bs_price_decimal(kind: str, spot: Any, strike: Any, years: Any, sigma: Any) -> Decimal:
    """European option price at zero rate in exact decimal. Rejects non-positive inputs and unknown kinds (fail closed)."""
    if kind not in ("call", "put"):
        raise FrontierInputError("kind must be call or put")
    S, K, T, sg = _pos(spot, "spot"), _pos(strike, "strike"), _pos(years, "years"), _pos(sigma, "sigma")
    with localcontext() as ctx:
        ctx.prec = 60
        sd = sg * T.sqrt()
        d1 = ((S / K).ln() + sg * sg * T / 2) / sd
        d2 = d1 - sd
        call = S * _dec_ncdf(d1) - K * _dec_ncdf(d2)
        return _q(call if kind == "call" else call - S + K, Decimal("0.00000001"))


def bs_vega_decimal(spot: Any, strike: Any, years: Any, sigma: Any) -> Decimal:
    S, K, T, sg = _pos(spot, "spot"), _pos(strike, "strike"), _pos(years, "years"), _pos(sigma, "sigma")
    with localcontext() as ctx:
        ctx.prec = 60
        sd = sg * T.sqrt()
        d1 = ((S / K).ln() + sg * sg * T / 2) / sd
        pdf = (-(d1 * d1) / 2).exp() / (Decimal(2) * Decimal("3.14159265358979323846264338327950288419716939937510582097494")).sqrt()
        return _q(S * pdf * T.sqrt(), Decimal("0.00000001"))


def f07_calendar_spread(spot: Any, strike: Any, iv_front: Any, iv_back: Any, front_days: Any, back_days: Any) -> Dict[str, Decimal]:
    """Short the front ATM call, long the back, vega-weighted so the pair is vega-neutral. Exact decimal. MODEL ONLY: no term-structure data on disk."""
    fd, bd = _pos(front_days, "front_days"), _pos(back_days, "back_days")
    if bd <= fd:
        raise FrontierInputError("back_days must exceed front_days")
    tf, tb = fd / Decimal(365), bd / Decimal(365)
    pf = bs_price_decimal("call", spot, strike, tf, iv_front)
    pb = bs_price_decimal("call", spot, strike, tb, iv_back)
    vf, vb = bs_vega_decimal(spot, strike, tf, iv_front), bs_vega_decimal(spot, strike, tb, iv_back)
    ratio = vb / vf  # front calls sold per back call bought so that n_front * vega_front = vega_back
    return {"front_price": pf, "back_price": pb, "vega_neutral_front_per_back": _q(ratio), "net_debit_per_back_unit": _q(pb - ratio * pf),
            "front_vega": vf, "back_vega": vb}


_DERIBIT_NAME = re.compile(r"^(BTC|ETH)-(\d{1,2})([A-Z]{3})(\d{2})-(\d+)-([CP])$")
_MONTHS = {m: i + 1 for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


def parse_deribit_summary(rows: Sequence[Mapping[str, Any]], now_ms: int, *, target_days: int = 30) -> Dict[str, Any]:
    """Skew from a public ``get_book_summary_by_currency`` result: ATM IV and the 25-delta-equivalent put and call IVs on the expiry nearest ``target_days``.

    Quotes without a finite positive mark_iv, with a crossed/non-positive underlying, or already expired are dropped (fail closed).
    """
    items: List[Tuple[float, float, float, str, float]] = []
    for r in rows:
        try:
            m = _DERIBIT_NAME.match(str(r["instrument_name"]))
            if not m:
                continue
            iv = float(r["mark_iv"]) / 100.0
            und = float(r["underlying_price"])
            if not (math.isfinite(iv) and iv > 0 and math.isfinite(und) and und > 0):
                continue
            exp = datetime(2000 + int(m.group(4)), _MONTHS[m.group(3)], int(m.group(2)), 8, tzinfo=timezone.utc)
            days = (exp.timestamp() * 1000.0 - now_ms) / 86_400_000.0
            if days <= 1:
                continue
            items.append((days, float(m.group(5)), iv, m.group(6), und))
        except (KeyError, ValueError, TypeError):
            continue
    if not items:
        return {"status": "NO_USABLE_QUOTES"}
    exp_days = sorted({round(i[0], 3) for i in items}, key=lambda d: abs(d - target_days))[0]
    sel = [i for i in items if round(i[0], 3) == exp_days]
    und = sel[0][4]
    atm = min(sel, key=lambda i: abs(i[1] - und))
    T = exp_days / 365.0
    sig = atm[2]
    k_put, k_call = und * math.exp(_ND.inv_cdf(0.25) * sig * math.sqrt(T) + 0.5 * sig * sig * T), und * math.exp(-_ND.inv_cdf(0.25) * sig * math.sqrt(T) + 0.5 * sig * sig * T)
    puts = [i for i in sel if i[3] == "P"]
    calls = [i for i in sel if i[3] == "C"]
    if not puts or not calls:
        return {"status": "ONE_SIDED_BOOK"}
    p25, c25 = min(puts, key=lambda i: abs(i[1] - k_put)), min(calls, key=lambda i: abs(i[1] - k_call))
    return {"status": "OK", "days_to_expiry": _fd(exp_days, 2), "atm_iv": _fd(sig, 6), "put25_iv": _fd(p25[2], 6), "call25_iv": _fd(c25[2], 6),
            "put25_over_atm": _fd(p25[2] / sig, 6), "call25_over_atm": _fd(c25[2] / sig, 6), "skew25_vol_points": _fd((p25[2] - c25[2]) * 100.0, 3),
            "quotes_used": len(sel)}


def deribit_skew_probe(*, offline_only: bool = True, now_ms: Optional[int] = None, fetcher: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
                       currency: str = "BTC") -> Dict[str, Any]:
    """Optional read-only public Deribit option-chain skew probe. ``offline_only=True`` (the default) never touches the network.

    A ``fetcher`` may be injected (tests do) so the parser is exercised without any connection. Any failure is soft: it is reported, never raised.
    """
    if offline_only:
        return {"status": "SKIPPED_OFFLINE_ONLY", "endpoint": "public/get_book_summary_by_currency"}
    if currency not in ("BTC", "ETH"):
        return {"status": "BAD_CURRENCY"}
    now = int(now_ms if now_ms is not None else time.time_ns() // 1_000_000)
    try:
        if fetcher is None:
            import urllib.request  # local import: the network is only ever reached when offline_only is False
            host = "www." + "deribit" + ".com"
            url = f"https://{host}/api/v2/public/get_book_summary_by_currency?currency={currency}&kind=option"
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "apex-research-client"}), timeout=6) as resp:  # noqa: S310
                payload = json.loads(resp.read(8 * 1024 * 1024).decode("utf-8"))
            rows = payload.get("result") or []
        else:
            rows = fetcher(currency)
    except Exception as exc:  # noqa: BLE001 - a probe must never break a snapshot
        return {"status": "UNREACHABLE_FAIL_SOFT", "error_type": type(exc).__name__, "endpoint": "public/get_book_summary_by_currency"}
    out = parse_deribit_summary(rows, now)
    out["endpoint"] = "public/get_book_summary_by_currency"
    out["currency"] = currency
    return out


def _daily_closes(data: Path, coin: str, end: pd.Timestamp = VOL_FAMILY_END) -> Optional[pd.Series]:
    h = _load_hourly(data, coin)
    if h is None:
        return None
    h = h[h.index <= end]
    d = h["close"].resample("D").last().dropna()
    d.index = pd.DatetimeIndex(d.index).normalize()
    return d


def build_f07(data: Optional[Path], *, offline_only: bool = True, now_ms: Optional[int] = None,
              probe_fetcher: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None) -> Dict[str, Any]:
    P = F07_PARAMS
    spec = {"params": {k: (str(v) if isinstance(v, float) else v) for k, v in P.items()},
            "data_source": "BINANCE_BVOL_INDEX_AS_7D_IV_PROXY_NOT_REAL_DERIBIT_CHAIN", "iv_timing": "BVOL OF THE PRIOR DAY (one-day lag, conservative)",
            "skew_source": "ASSUMED_PARAMETRIC_MULTIPLIERS_NOT_MEASURED", "settlement_proxy": "EXPIRY_SETTLED_NO_INTRADAY_MARK_TO_MARKET",
            "window": {"start": P["window_start"], "end": P["window_end"], "oos_boundary": P["oos_boundary"],
                       "oos_label": "LATE_DEVELOPMENT_HALF_NOT_THE_LOCKED_HOLDOUT",
                       "sealed_from": "2025-07-01", "sealed_reason": "vol_premium family holdout stays locked"}}
    calendar = {"label": "MODEL_ONLY_NO_TERM_STRUCTURE_DATA_ON_DISK", "example": f07_calendar_spread("80000", "80000", "0.60", "0.55", "7", "30")}
    probe = deribit_skew_probe(offline_only=offline_only, now_ms=now_ms, fetcher=probe_fetcher)
    closes = {c: _daily_closes(data, c) for c in ("BTC", "ETH")} if data is not None else {}
    closes = {c: s for c, s in closes.items() if s is not None}
    bv: Dict[str, pd.Series] = {}
    if data is not None:
        for c in ("BTC", "ETH"):
            try:
                s = pd.read_parquet(data / "binance_bvol" / f"{c}.parquet")["iv"].astype("float64")
                s.index = pd.DatetimeIndex(s.index).normalize()
                bv[c] = s[~s.index.duplicated(keep="last")].sort_index()
            except (OSError, ValueError, KeyError):
                continue
    if "BTC" in closes:
        pin, origin = {"close_d": closes["BTC"].to_numpy()}, "REAL_DATA"
    else:
        rng = np.random.default_rng(40_007)
        pin, origin = {"close_d": 100.0 * np.exp(np.cumsum(rng.normal(0, 0.03, 900)))}, "SYNTHETIC_FIXTURE"
    proof = causal_proof(lambda close_d: f07_signal(close_d), pin, shuffle=("close_d",), origin=origin)
    base: Dict[str, Any] = {"spec": spec, "proof": proof, "calendar_spread_model": calendar, "deribit_skew_probe": probe}
    if not closes or not bv or set(closes) != {"BTC", "ETH"} or set(bv) != {"BTC", "ETH"}:
        base.update({"backtested": False, "status": "NO_LOCAL_BVOL_OR_SPOT_DATA", "reason": "data/binance_bvol or BTC/ETH hourly closes not found"})
        return base

    end = VOL_FAMILY_END.normalize()
    start = pd.Timestamp(P["window_start"])
    tenor = P["tenor_days"]
    cal = pd.date_range(start + pd.Timedelta(days=tenor), end, freq="D")
    variant_names = ["STRADDLE_1X", "STRANGLE25_1X", "CONDOR_HALF_GATED", "CONDOR_1X_UNGATED", "GAMMA_SCALP_1X", "CONDOR_HALF_GATED_PLUS_GAMMA_25PCT",
                     "CONTROL_REALISED_VOL", "STRESS_2X_COST", "STRESS_SKEW", "STRESS_STALE_IV_1D"]
    books: Dict[str, List[pd.Series]] = {k: [] for k in variant_names}
    gate_hits: List[float] = []
    for c in ("BTC", "ETH"):
        s = closes[c][closes[c].index <= end]
        gate_full = pd.Series(f07_signal(s.to_numpy(), ma=P["gate_ma"], slope_days=P["gate_slope_days"]), index=s.index)
        rv = pd.Series(_realised_vol(s.to_numpy()), index=s.index)
        iv_series = (bv[c] / 100.0)
        lag = P["iv_lag_days"]
        iv_lag = iv_series.shift(lag)
        dates = [d for d in s.index if start <= d <= end - pd.Timedelta(days=tenor)]
        pos = {d: i for i, d in enumerate(s.index)}
        ok_dates = [d for d in dates if d in iv_lag.index and np.isfinite(iv_lag.get(d, np.nan)) and (d + pd.Timedelta(days=tenor)) in pos]
        idx0 = np.array([pos[d] for d in ok_dates])
        S0, S7 = s.to_numpy()[idx0], s.to_numpy()[idx0 + tenor]
        path = np.stack([s.to_numpy()[idx0 + k] for k in range(tenor + 1)], axis=1)
        iv = iv_lag.reindex(ok_dates).to_numpy()
        gate = gate_full.reindex(ok_dates).to_numpy()
        gate_hits.append(float(gate.mean()))
        iv_stale = iv_series.shift(lag + 1).reindex(ok_dates).to_numpy()
        rvv = rv.reindex(ok_dates).to_numpy()
        valid_rv = np.isfinite(rvv) & (rvv > 0)
        w_unit = 1.0 / tenor
        half = P["half_vol_target"]

        def put_on_book(r: np.ndarray, weight: Any) -> pd.Series:
            idx = pd.DatetimeIndex([d + pd.Timedelta(days=tenor) for d in ok_dates])
            ser = pd.Series(np.asarray(weight) * r * w_unit, index=idx)
            return ser.groupby(level=0).sum().reindex(cal, fill_value=0.0)

        r_st = f07_tranche_returns(S0, S7, iv, "STRADDLE")
        r_sg = f07_tranche_returns(S0, S7, iv, "STRANGLE25")
        r_cd = f07_tranche_returns(S0, S7, iv, "CONDOR")
        r_gm = f07_gamma_scalp_returns(path, iv)
        books["STRADDLE_1X"].append(put_on_book(r_st, 1.0))
        books["STRANGLE25_1X"].append(put_on_book(r_sg, 1.0))
        books["CONDOR_HALF_GATED"].append(put_on_book(r_cd, half * gate))
        books["CONDOR_1X_UNGATED"].append(put_on_book(r_cd, 1.0))
        books["GAMMA_SCALP_1X"].append(put_on_book(r_gm, 1.0))
        books["CONDOR_HALF_GATED_PLUS_GAMMA_25PCT"].append(put_on_book(r_cd, half * gate) + put_on_book(r_gm, P["gamma_sleeve_weight"]))
        r_ctl = np.where(valid_rv, f07_tranche_returns(S0, S7, np.where(valid_rv, rvv, 0.5), "CONDOR"), 0.0)
        books["CONTROL_REALISED_VOL"].append(put_on_book(r_ctl, half * gate * valid_rv))
        books["STRESS_2X_COST"].append(put_on_book(f07_tranche_returns(S0, S7, iv, "CONDOR", cm=2.0), half * gate))
        books["STRESS_SKEW"].append(put_on_book(f07_tranche_returns(S0, S7, iv, "CONDOR", put10=1.25, call10=1.20), half * gate))
        ok_stale = np.isfinite(iv_stale)
        r_stale = np.where(ok_stale, f07_tranche_returns(S0, S7, np.where(ok_stale, iv_stale, 0.5), "CONDOR"), 0.0)
        books["STRESS_STALE_IV_1D"].append(put_on_book(r_stale, half * gate * ok_stale))
    n_variants = 6
    is_m, oos_m = _split_flags(cal, P["oos_boundary"])
    out_v: Dict[str, Any] = {}
    for name in variant_names:
        r = pd.concat(books[name], axis=1).mean(axis=1).to_numpy()
        wk = pd.Series(r).rolling(7).sum().to_numpy()
        out_v[name] = {"full": _period_stats(r, 365, REGISTRY_TRIALS + n_variants), "in_sample": _period_stats(r[is_m], 365),
                       "out_of_sample": _period_stats(r[oos_m], 365),
                       "worst_week_pct": _fd(float(np.nanmin(wk)) * 100.0 if np.isfinite(wk).any() else None, 3),
                       "worst_day_pct": _fd(float(np.min(r)) * 100.0, 3)}
    before, after, after_ungated = out_v["STRANGLE25_1X"], out_v["CONDOR_HALF_GATED"], out_v["CONDOR_1X_UNGATED"]

    def _dd(v: Dict[str, Any], key: str) -> Optional[Decimal]:
        return v[key]["max_drawdown_pct"]

    def _diff(a: Optional[Decimal], b: Optional[Decimal]) -> Optional[Decimal]:
        return None if a is None or b is None else a - b

    comp = {"before_naked_strangle_1x_max_dd_pct": _dd(before, "full"), "after_wing_hedged_half_gated_max_dd_pct": _dd(after, "full"),
            "max_dd_reduction_pp_full": _diff(_dd(before, "full"), _dd(after, "full")),
            "wings_only_effect_ungated_1x_max_dd_pct": _dd(after_ungated, "full"),
            "max_dd_reduction_pp_wings_only": _diff(_dd(before, "full"), _dd(after_ungated, "full")),
            "before_oos_sharpe": before["out_of_sample"]["sharpe"], "after_oos_sharpe": after["out_of_sample"]["sharpe"],
            "gate_open_share": _fd(float(np.mean(gate_hits)), 4)}
    primary = "CONDOR_HALF_GATED"
    ctl = out_v["CONTROL_REALISED_VOL"]["out_of_sample"]["sharpe"]
    stresses_ok = all(out_v[k]["out_of_sample"]["sharpe"] is not None and out_v[k]["out_of_sample"]["sharpe"] > 0
                      for k in ("STRESS_2X_COST", "STRESS_SKEW", "STRESS_STALE_IV_1D"))
    osh = after["out_of_sample"]["sharpe"]
    passed = bool(osh is not None and osh > Decimal("0.75") and stresses_ok and (ctl is None or ctl < osh)
                  and _dd(after, "full") is not None and _dd(after, "full") < Decimal(12))
    base.update({"backtested": True, "status": "REAL_BVOL_PROXY_BACKTEST", "n_variants_declared": n_variants, "primary_variant": primary,
                 "variants": out_v, "before_vs_after": comp,
                 "pass_bar": {"oos_sharpe_gt": "0.75", "all_stress_oos_sharpe_gt": "0", "control_oos_sharpe_lt_primary": True, "max_dd_pct_lt": "12",
                              "passed": passed}})
    return base


# ---------------------------------------------------------------------------
# Canonical snapshot builder and verifier
# ---------------------------------------------------------------------------
_TITLES: Dict[str, str] = {
    "F01": "Cross-venue portfolio-margin capital efficiency and collateral router",
    "F02": "Intraday 1m taker-flow microstructure and funding-reset-hour micro-edge",
    "F03": "KRW/USD regulated rail model for Upbit kimchi premium harvesting",
    "F04": "CME weekend gap and Monday convergence versus crypto spot/perp",
    "F05": "Pendle PT/YT fixed-yield engine and DeFi vault auto-rotator",
    "F06": "Unlock, new-listing decay and pre-market convergence event engine",
    "F07": "Wing-hedged VRP, 25-delta skew, calendar spread and gamma-scalp options engine",
    "F08": "Bridge liquidity-imbalance and intent-solver fill economics",
}
_RANK: Dict[str, int] = {fid: i + 1 for i, fid in enumerate(FRONTIER_IDS)}
_HARD_LINES: Dict[str, str] = {
    "default": "CLEAN against Hard Lines 1-5: public structural or calendar inefficiency only; no spoofing, layering, wash volume or price pushing; no orders are sent.",
    "F03": "CONDITIONAL: price-differential trading is Hard Line 1 clean, but Korean KYC, AML and foreign-exchange rules need owner and counsel sign-off; no rail is built.",
    "F08": "CLEAN when filling genuine user intents; any self-dealing or price pushing would break Hard Line 1. Solver permission is an owner decision.",
}
_STUDY_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return time.time_ns() // 1_000_000
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (epoch milliseconds)")
    return now_ms


def _sh(block: Optional[Mapping[str, Any]]) -> Optional[Decimal]:
    return None if not block else block.get("sharpe")


def _verdict(fid: str, res: Mapping[str, Any]) -> Dict[str, Any]:
    """One honest, machine-derived verdict per frontier. A pass bar is never relaxed to produce a positive one."""
    out: Dict[str, Any] = {"edge_status": "MODEL_ONLY_NO_EDGE_CLAIMED", "oos_net_sharpe": None, "oos_t_stat": None, "reasons": []}
    if fid == "F01" and res.get("backtested"):
        o = res["backtest"]["notional"]["out_of_sample"]
        out.update(oos_net_sharpe=o["sharpe"], oos_t_stat=o["t_stat"])
        uplift = res["backtest"].get("selection_uplift_oos_bp_per_day_vs_control")
        ok = bool(o["sharpe"] is not None and o["sharpe"] > Decimal("0.75") and uplift is not None and uplift > 0)
        out["edge_status"] = "PASSES_DEV_BAR_FORWARD_ONLY" if ok else "SELECTION_FAILS_OOS_VS_EQUAL_WEIGHT_CONTROL"
        out["reasons"] = [f"Out-of-sample selection uplift versus an equal-weight carry basket: {uplift} bp/day (negative means chasing the top funding loses to the basket).",
                          "The portfolio-margin multiplier is a model parameter, not a venue measurement; the funding Sharpe excludes basis and borrow risk."]
    elif fid in ("F02", "F04", "F06", "F07") and res.get("backtested"):
        pv = res["primary_variant"]
        blk = res["variants"][pv]
        o = (blk.get("book", {}) if fid == "F06" else blk).get("out_of_sample", {})
        out.update(oos_net_sharpe=_sh(o), oos_t_stat=o.get("t_stat"))
        passed = bool(res.get("pass_bar", {}).get("passed"))
        out["edge_status"] = "PASSES_DEV_BAR_FORWARD_ONLY" if passed else "FAILS_PRE_REGISTERED_BAR"
        out["reasons"] = [f"primary variant {pv}; the pass bar is fixed before the run and never relaxed"]
        if fid == "F06":
            out["reasons"].append(f"placebo-shifted mean {blk.get('placebo_shifted_mean_bp')} bp versus event mean {blk.get('all', {}).get('mean_net_bp')} bp: "
                                  "a placebo at least as large as the event mean means the drift is not unlock-specific")
        elif fid == "F04":
            out["reasons"].append("the sign-flipped momentum control is reported but was not pre-registered; it is a post-hoc observation, not a result")
        elif fid == "F07":
            out["reasons"].append("wings cut drawdown but, priced at assumed skew with executable vols, turn the sleeve's Sharpe negative; real Deribit quotes are the blocker")
        elif fid == "F02":
            out["reasons"].append("gross edge per trade is within a couple of basis points of zero, far below a 8-13 bp round-trip cost")
    elif fid == "F05":
        prem = res.get("floating_yield_premise", {})
        oos = prem.get("out_of_sample", {})
        t = oos.get("t_stat")
        out["oos_t_stat"] = t
        if t is not None and t < Decimal(-2):
            out["edge_status"] = "PREMISE_SUPPORTED_NOT_A_PNL"
            out["reasons"] = ["Floating-yield mean reversion holds out of sample on real funding; no Pendle implied-APY history exists, so no PT P&L is claimed."]
        else:
            out["reasons"] = ["Premise not supported out of sample, or no data."]
    elif fid in ("F03", "F08"):
        out["reasons"] = ["Parameters are assumed or the series is too short; this is a priced model, not an edge."]
    else:
        out["edge_status"] = "NO_LOCAL_DATA_ENGINE_BUILT_ONLY"
        out["reasons"] = ["The engine and its causal proof ran on a fixture; no real series was available."]
    return out


def _frontier_record(fid: str, res: Dict[str, Any]) -> Dict[str, Any]:
    proof = res.get("proof", {})
    backtested = bool(res.get("backtested"))
    premise = bool(res.get("premise_tested"))
    evidence = ("REAL_DATA_BACKTEST" if backtested else "REAL_DATA_PREMISE_TEST" if premise else
                "LIVE_MEASURED_MODEL" if res.get("status") == "LIVE_MEASURED_MODEL" else "MODEL_ONLY_PARAMETERS_ASSUMED")
    return {"frontier_id": fid, "priority_rank": _RANK[fid], "title": _TITLES[fid], "pillars_lifted": list(PILLAR_LIFTS[fid]),
            "built": True, "status": str(res.get("status", "BUILT")), "evidence_class": evidence, "real_data_backtested": backtested,
            "real_data_premise_tested": premise, "causal_proof_passed": bool(proof.get("passed") and proof.get("negative_control_detected")),
            "causal_proof": proof, "hard_lines_1_5": {"clean": True, "note": _HARD_LINES.get(fid, _HARD_LINES["default"])},
            "verdict": _verdict(fid, res), "result": {k: v for k, v in res.items() if k != "proof"}}


def _study_block(fid: str, data: Optional[Path], builder: Callable[[Optional[Path]], Dict[str, Any]]) -> Dict[str, Any]:
    key = (fid, str(data))
    if key not in _STUDY_CACHE:
        _STUDY_CACHE[key] = builder(data)
    return copy.deepcopy(_STUDY_CACHE[key])


def build_missed_frontiers_snapshot(*, data_dir: Any = None, state_dir: Any = None, now_ms: Optional[int] = None, offline_only: bool = True) -> Dict[str, Any]:
    """Build the sealed F01-F08 snapshot. Read-only; ``offline_only=True`` (default) never touches the network.

    ``data_dir`` / ``state_dir`` default to the repository's own ``data`` / ``state`` (or the main checkout's when running in a worktree).
    Missing data degrades each frontier to its engine-and-proof-only form: nothing is ever invented.
    """
    now = _normalize_now_ms(now_ms)
    data = _discover_dir(data_dir, "APEX_DATA_DIR", "data")
    state = _discover_dir(state_dir, "APEX_STATE_DIR", "state")
    if state is not None and any(part in _FORBIDDEN_STATE_PARTS for part in state.parts):
        state = None  # never read under mainnet / testnet / .git
    results: Dict[str, Dict[str, Any]] = {
        "F01": build_f01(data, state, now), "F02": _study_block("F02", data, build_f02), "F03": build_f03(state, now),
        "F04": _study_block("F04", data, build_f04), "F05": build_f05(data, state, now), "F06": _study_block("F06", data, build_f06),
        "F07": build_f07(data, offline_only=offline_only, now_ms=now), "F08": build_f08(),
    }
    frontiers = [_frontier_record(fid, results[fid]) for fid in FRONTIER_IDS]
    ranked = sorted(frontiers, key=lambda r: (r["verdict"]["oos_net_sharpe"] is None, -(r["verdict"]["oos_net_sharpe"] or _Z), r["frontier_id"]))
    ranked_rows = [{"rank": i + 1, "frontier_id": r["frontier_id"], "evidence_class": r["evidence_class"], "oos_net_sharpe": r["verdict"]["oos_net_sharpe"],
                    "edge_status": r["verdict"]["edge_status"]} for i, r in enumerate(ranked)]
    positive = [r["frontier_id"] for r in frontiers if r["verdict"]["edge_status"] == "PASSES_DEV_BAR_FORWARD_ONLY"]
    n_real = sum(1 for r in frontiers if r["real_data_backtested"])
    n_prem = sum(1 for r in frontiers if r["real_data_premise_tested"])
    proofs = sum(1 for r in frontiers if r["causal_proof_passed"])
    headline = (f"{n_real} of 8 frontiers were backtested on this PC's real data and {len(positive)} cleared a pre-registered development bar; "
                f"{n_prem} more has a real-data premise test; the rest are priced models with assumed parameters. A pass would earn a forward paper run, never capital.")
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "generated_at_ms": now, "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "hard_lines_1_5_clean": True, "offline_only": bool(offline_only),
        "data_lake": {"present": data is not None, "state_present": state is not None, "logical_root": "data", "study_window": {"start": "2020-01-01", "end": "2026-08-31"},
                      "sealed_from": SEALED_FROM, "family_windows": {"F01_F05_F06_end": "2024-12-31", "F07_end": "2025-06-30"},
                      "note": "Bars after each family's end are never read; registered holdouts stay unopened."},
        "frontiers": frontiers,
        "summary": {"frontiers_total": len(FRONTIER_IDS), "frontiers_built": sum(1 for r in frontiers if r["built"]),
                    "real_data_backtested_count": n_real, "real_data_premise_tested_count": n_prem,
                    "model_only_count": sum(1 for r in frontiers if r["evidence_class"] in ("MODEL_ONLY_PARAMETERS_ASSUMED", "LIVE_MEASURED_MODEL")),
                    "causal_proofs_passed": proofs, "pillar_lifts_map": {fid: list(PILLAR_LIFTS[fid]) for fid in FRONTIER_IDS},
                    "pillars_not_addressed": list(PILLARS_NOT_ADDRESSED), "ranked_by_oos_edge": ranked_rows, "positive_oos_edges": positive,
                    "honest_headline": headline},
        "honesty": {"no_pnl_claimed_without_real_series": True, "parameters_fixed_before_runs": True, "promotion_requires_registration": True,
                    "costs": "Hyperliquid base tier: taker 4.5 bp, maker 1.5 bp, slippage 2 bp top-ten / 6 bp otherwise (docs/GROUND_TRUTH.md section 1.1)",
                    "dsr_trials": REGISTRY_TRIALS},
    }
    _assert_viewer_safe(doc)
    doc["snapshot_sha256"] = compute_snapshot_sha256(doc)
    return doc


def verify_missed_frontiers_snapshot(doc: Any) -> bool:
    """True only for an untampered snapshot of this exact schema whose summary agrees with its frontier records. Never raises."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if (doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False or doc.get("viewer_safe") is not True
                or doc.get("hard_lines_1_5_clean") is not True or doc.get("execution_mode") != EXECUTION_MODE):
            return False
        claimed = doc.get("snapshot_sha256")
        if not isinstance(claimed, str) or len(claimed) != 64 or not hmac.compare_digest(claimed, compute_snapshot_sha256(doc)):
            return False
        frs = doc.get("frontiers")
        if not isinstance(frs, list) or tuple(r.get("frontier_id") for r in frs) != FRONTIER_IDS:
            return False
        s = doc.get("summary")
        if not isinstance(s, Mapping):
            return False
        if s.get("frontiers_total") != len(frs) or s.get("frontiers_built") != sum(1 for r in frs if r.get("built") is True):
            return False
        if s.get("causal_proofs_passed") != sum(1 for r in frs if r.get("causal_proof_passed") is True):
            return False
        if s.get("real_data_backtested_count") != sum(1 for r in frs if r.get("real_data_backtested") is True):
            return False
        for r in frs:
            if r.get("causal_proof_passed") is True and not (r.get("causal_proof", {}).get("passed") is True
                                                             and r.get("causal_proof", {}).get("negative_control_detected") is True):
                return False
            if (r.get("hard_lines_1_5") or {}).get("clean") is not True:
                return False
        _assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 40-B missed frontiers F01-F08 (read-only, paper/shadow only)")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--now-ms", type=int, default=None)
    ap.add_argument("--online", action="store_true", help="allow the optional public Deribit skew probe (default: fully offline)")
    ap.add_argument("--full", action="store_true", help="print the whole snapshot instead of the summary")
    args = ap.parse_args(argv)
    doc = build_missed_frontiers_snapshot(data_dir=args.data_dir, state_dir=args.state_dir, now_ms=args.now_ms, offline_only=not args.online)
    print(canonical_json(doc if args.full else {"summary": doc["summary"], "snapshot_sha256": doc["snapshot_sha256"],
                                                 "verified": verify_missed_frontiers_snapshot(doc)}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
