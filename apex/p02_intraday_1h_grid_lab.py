"""APEX Wave 45-B, Pillar P02 (Pure Lane A): Pre-Registered 1h Multi-Coin Intraday Grid Lab.

Closes the P02 research gap identified by ``apex/estate_verticals_gap_auditor.py``:
  *"The 30-coin, up-to-57-month 1h lake is the largest unmined asset on the PC: no single registered,
   fee-aware, purged walk-forward verdict covers every momentum, breakout and micro-mean-reversion
   family across it."*

Math spec (pre-declared BEFORE any real-data run; ZERO post-hoc parameter tuning)
---------------------------------------------------------------------------------
1. **Data lake & strict locked holdout (`>= 2025-01-01` NEVER OPENED):**
   * Primary local lake: ``data/archive/futures_um/<SYM>/1h/<SYM>-1h-YYYY-MM.zip`` (30-coin Binance
     USD-M 1h archive, up to 57 months on disk; fallback layout ``data/h1_fresh/<COIN>.parquet`` for
     compact test fixtures). Every read passes one choke point that refuses forbidden/sealed path
     parts (``m1_oos``, ``y2026``, ``y2026_ext``, ``mainnet``, ``testnet``, ``.git``), skips any
     monthly archive with ``YYYY-MM >= 2025-01`` without opening it, and drops every row after
     ``2024-12-31 23:59:59`` before any computation.
   * Funding overlay: ``data/funding/hyperliquid_<COIN>.parquet`` (real hourly Hyperliquid
     settlements in 2024) prioritized over Binance ``binance_<COIN>USDT_2022.parquet`` /
     ``binance_<COIN>USDT.parquet`` / ``funding_early/<COIN>.parquet``, bucketed via
     ``(ts.round("min") - 1s).floor("h")`` so the settlement at bar close ``t+1h`` is charged to
     bar ``t`` (never at the entry instant; ``docs/GROUND_TRUTH.md`` §2). Days with no funding print
     default conservatively to Hyperliquid's baseline hourly floor ``0.0000125`` (``0.00125 %/h``).

2. **Clock & realistic execution (NO mid-price fills):**
   * Bar ``t`` is labelled by its UTC open time ``[t, t+1h)`` and becomes observable ONLY at its
     close ``t+1h``. Decisions ``w_target[t]`` use strictly bars ``<= t`` and execute on bar ``t+1``
     (or ``t+2`` under the ``+1 bar`` delay stress).
   * **Taker execution (`TAKER`):** Incremental order ``dw = w_target[t] - w_held[t]`` executes at
     bar ``t+1`` OPEN ``open[t+1]`` (zero credit for close-to-open gaps) paying Hyperliquid base
     taker fee ``4.5 bp`` plus causal volume-rank slippage (``2.0 bp`` for the trailing-30d top-10
     liquid coins, ``6.0 bp`` otherwise; ``docs/GROUND_TRUTH.md`` §1.1).
   * **Conservative Maker ALO execution (`MAKER_ALO`):** Passive limit placed at
     ``L_buy = min(close[t], open[t+1]) * (1 - 2 bp)`` for buys or
     ``L_sell = max(close[t], open[t+1]) * (1 + 2 bp)`` for sells. Filled ONLY when bar ``t+1``
     strictly crosses ``L`` (``low[t+1] < L_buy`` or ``high[t+1] > L_sell``), with 100 % queue fill
     only on ``>= 1 bp`` penetration beyond ``L``, 50 % partial queue fill on shallow strict cross,
     and 0 % fill when uncrossed (unfilled inventory stays at ``w_held[t]``). Filled legs earn
     ``close[t+1] / L_fill - 1`` (endogenously capturing bar adverse selection) minus ``1.5 bp``
     base HL maker fee (with ``0.0 bp`` VIP sensitivity reported separately) minus ``2.0 bp``
     explicit post-fill adverse-selection toxicity penalty.

3. **Pre-declared 3-family 8-strategy fixed grid (`N_grid = 8`):**
   * Family 1 — Cross-Sectional & Time-Series 1h Momentum: ``P02_MOM_24H``, ``P02_MOM_72H`` (taker).
   * Family 2 — Volatility-Normalized Donchian / Range Breakout: ``P02_BRK_48H``, ``P02_BRK_120H``
     (taker, trailing half-horizon opposite-channel exit).
   * Family 3 — Short-Horizon Intraday Micro-Mean-Reversion: ``P02_REV_6H_TAKER``,
     ``P02_REV_6H_MAKER``, ``P02_REV_12H_TAKER``, ``P02_REV_12H_MAKER`` (dollar-neutral, tested both
     taker and conservative ALO maker).
   * Sizing: inverse causal EWMA hourly volatility (72h span), coin cap ``15 %``, gross cap ``1.0``.

4. **Statistical validation & honesty bars:**
   * Hourly returns are compounded to UTC daily returns (annualized ``sqrt(365)``) so intraday
     autocorrelation cannot inflate Sharpe ratios.
   * Purged walk-forward (6 chronological folds, ``168h`` = 7-day purge/embargo gap), grid-level
     and firm-wide Deflated Sharpe Ratio (DSR importing ``apex.trials.REGISTRY_TRIALS`` read-only),
     Combinatorially Symmetric Cross-Validation PBO (8 blocks, all 70 splits), ``2x`` cost stress,
     ``+1 bar`` delay stress, 30-draw seeded random-side control, and per-family ``prefix_sha256``
     causal invariance proof + deliberate leaky negative control that MUST be caught.
   * Verdict is ``PASS_PAPER_CANDIDATE`` ONLY if EVERY pre-declared bar clears on real pre-holdout
     data; otherwise ``FAIL_DEVELOPMENT_BAR`` (or ``SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE`` offline).
     0 survivors is an honest, money-saving result. ``promotion_claim`` is always ``"NONE"``.

Safety posture:
  * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  * Zero ``apex.live`` imports, zero network calls, zero raw floats on the wire, viewer-safe
    (no ``0x`` addresses, no URLs, no OS host paths), canonical SHA-256 sealed.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import math
import os
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from itertools import combinations
from pathlib import Path
from statistics import NormalDist
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import holdout_guard as HG
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional safety flags, schema & holdout discipline
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROMOTION_CLAIM: str = "NONE"
SCHEMA: str = "apex.p02_intraday_1h_grid_lab.v1"
WAVE: str = "45-B"
PILLAR_ID: str = "P02"

ORIGIN_REAL: str = "REAL_DATA_PRE_HOLDOUT"
ORIGIN_SYNTHETIC: str = "SYNTHETIC_FALLBACK"

DEV_END: pd.Timestamp = pd.Timestamp("2024-12-31 23:59:59")
HOLDOUT_FROM: str = "2025-01-01"
HOLDOUT_CUTOFF_YM: str = "2025-01"
# Every read is also checked against the sealed DATE windows (apex/holdout_guard.py). The development cut above sits before each
# window, so the check never fires on the registered design; a cut moved into a window raises instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "p02_intraday_1h_grid_lab"

FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({
    "m1_oos",
    "y2026",
    "y2026_ext",
    "mainnet",
    "testnet",
    ".git",
})
FORBIDDEN_OUT_TOKENS: frozenset[str] = frozenset({
    "mainnet",
    "testnet",
    ".git",
    "hl_edge.md",
    "trials.py",
    "pending",
    "test_evidence_laned.py",
})

# ---------------------------------------------------------------------------
# Pre-declared Hyperliquid execution costs, grid & pass bars (NEVER tuned post-hoc)
# ---------------------------------------------------------------------------
TAKER_FEE_BP: float = 4.5
MAKER_FEE_BP: float = 1.5
MAKER_VIP_FEE_BP: float = 0.0
SLIP_TOP10_BP: float = 2.0
SLIP_ALT_BP: float = 6.0
MAKER_PASSIVE_OFFSET_BP: float = 2.0
MAKER_QUEUE_CLEAR_BP: float = 1.0
MAKER_ADVERSE_SEL_BP: float = 2.0
COST_STRESS_MULT: float = 2.0
BASELINE_FUNDING_HOURLY: float = 0.0000125   # HL 0.00125%/h floor (10.95%/yr)

TOP_LIQUID_RANK: int = 10
VOL_RANK_WINDOW_H: int = 720                 # 30 days
MIN_HISTORY_H: int = 240                     # 10 days warmup per coin
EWMA_VOL_SPAN_H: int = 72
EWMA_VOL_MIN_OBS: int = 48
COIN_WEIGHT_CAP: float = 0.15
GROSS_CAP: float = 1.0

MOM_Z_ENTRY: float = 0.75
REV_Z_ENTRY: float = 1.50

WF_FOLDS: int = 6
WF_PURGE_EMBARGO_H: int = 168                # 7 days purge + embargo between folds
CSCV_BLOCKS: int = 8                         # C(8, 4) = 70 splits
CSCV_EMBARGO_DAYS: int = 2
ANN_DAYS: float = 365.0
FIRM_VAR_SR_DAILY: float = (0.91 ** 2) / ANN_DAYS
EULER_GAMMA: float = 0.5772156649015329

CONTROL_DRAWS: int = 30
CONTROL_SEED: int = 450_201
PROOF_SEED: int = 450_209

MIN_COINS: int = 6
MIN_PANEL_HOURS: int = 2160                  # >= 90 days of hourly bars

# Pre-declared pass bar (every item required on real pre-holdout data)
BAR_DEV_SHARPE: float = 0.75
BAR_WF_OOS_SHARPE: float = 0.50
BAR_WF_POS_FOLD_RATIO: float = 0.60
BAR_DSR_GRID_MIN: float = 0.75
BAR_PBO_MAX: float = 0.50
BAR_MIN_TRADES: int = 50
BAR_CONTROL_P_MAX: float = 0.05

VERDICT_PASS: str = "PASS_PAPER_CANDIDATE"
VERDICT_FAIL: str = "FAIL_DEVELOPMENT_BAR"
VERDICT_SYNTHETIC: str = "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"

FAMILY_MOMENTUM: str = "MOMENTUM"
FAMILY_BREAKOUT: str = "BREAKOUT"
FAMILY_MICRO_MR: str = "MICRO_MR"
FAMILIES: Tuple[str, ...] = (FAMILY_MOMENTUM, FAMILY_BREAKOUT, FAMILY_MICRO_MR)


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    family: str
    title: str
    horizon_h: int
    aux_h: int                # rebalance_h for MOM/MR; exit_channel_h for BREAKOUT
    execution_mode: str       # "TAKER" or "MAKER_ALO"
    z_threshold: float


GRID_SPECS: Tuple[StrategySpec, ...] = (
    StrategySpec("P02_MOM_24H", FAMILY_MOMENTUM, "24h TS+XS volatility-normalized momentum (4h rebal, taker)", 24, 4, "TAKER", MOM_Z_ENTRY),
    StrategySpec("P02_MOM_72H", FAMILY_MOMENTUM, "72h TS+XS volatility-normalized momentum (12h rebal, taker)", 72, 12, "TAKER", MOM_Z_ENTRY),
    StrategySpec("P02_BRK_48H", FAMILY_BREAKOUT, "48h vol-normalized Donchian breakout / 24h trailing exit (taker)", 48, 24, "TAKER", 0.0),
    StrategySpec("P02_BRK_120H", FAMILY_BREAKOUT, "120h vol-normalized Donchian breakout / 60h trailing exit (taker)", 120, 60, "TAKER", 0.0),
    StrategySpec("P02_REV_6H_TAKER", FAMILY_MICRO_MR, "6h dollar-neutral micro-mean-reversion (3h rebal, taker)", 6, 3, "TAKER", REV_Z_ENTRY),
    StrategySpec("P02_REV_6H_MAKER", FAMILY_MICRO_MR, "6h dollar-neutral micro-mean-reversion (3h rebal, conservative ALO maker)", 6, 3, "MAKER_ALO", REV_Z_ENTRY),
    StrategySpec("P02_REV_12H_TAKER", FAMILY_MICRO_MR, "12h dollar-neutral micro-mean-reversion (6h rebal, taker)", 12, 6, "TAKER", REV_Z_ENTRY),
    StrategySpec("P02_REV_12H_MAKER", FAMILY_MICRO_MR, "12h dollar-neutral micro-mean-reversion (6h rebal, conservative ALO maker)", 12, 6, "MAKER_ALO", REV_Z_ENTRY),
)
GRID_IDS: Tuple[str, ...] = tuple(s.strategy_id for s in GRID_SPECS)

SYNTHETIC_COINS: Tuple[str, ...] = (
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT", "LTC", "ARB", "OP", "NEAR",
)

_ARCHIVE_COLS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore",
]
_ZIP_YM_RE = re.compile(r"(\d{4}-\d{2})$")


class P02LabInputError(ValueError):
    """Fail-closed exception on sealed paths, malformed inputs, NaN/Inf, or empty panels."""


# ---------------------------------------------------------------------------
# Exact Decimal wire formatting, viewer safety & canonical SHA-256 sealing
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


def _fd(value: Any, places: int = 6) -> Optional[Decimal]:
    """Convert a finite numeric value to a quantized Decimal; non-finite -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return Decimal(repr(f)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _decimal_str(value: Decimal) -> str:
    if not value.is_finite():
        raise P02LabInputError("Non-finite Decimal in snapshot")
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
        raise TypeError("Raw floats are forbidden in wire JSON; convert to Decimal first")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic strict ASCII JSON (sorted keys, zero raw floats, allow_nan=False)."""
    return json.dumps(
        _to_json_clean(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def _assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise P02LabInputError("Viewer safety violation: external URL in snapshot")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise P02LabInputError("Viewer safety violation: 0x address or hex64 literal in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise P02LabInputError("Viewer safety violation: credential pattern in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise P02LabInputError("Viewer safety violation: OS host path in snapshot")


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return int(time.time() * 1000)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise P02LabInputError("now_ms must be a non-negative integer")
    return now_ms


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest_array(arr: Any) -> str:
    a = np.asarray(arr, dtype=np.float64)
    fin = np.isfinite(a)
    z = np.where(fin, a, 0.0)
    z = np.where(z == 0.0, 0.0, z)
    h = hashlib.sha256()
    h.update(str(a.shape).encode("ascii"))
    h.update(fin.astype(np.uint8).tobytes())
    h.update(np.ascontiguousarray(z, dtype="<f8").tobytes())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Panel data structure & fail-closed validation
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HourlyPanel:
    """Strictly pre-holdout 1h OHLCV + funding panel, shape (T, N)."""

    origin: str
    times: pd.DatetimeIndex
    coins: Tuple[str, ...]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    qvol: np.ndarray
    funding: np.ndarray              # realized hourly funding (charged to bar ending at settlement); NaN unknown
    funding_observed_mask: np.ndarray  # True on days with at least one observed funding print for that coin
    sources: Tuple[str, ...]
    layout: str
    coins_with_real_funding: int
    coins_with_hl_funding: int


def validate_hourly_panel(panel: HourlyPanel) -> None:
    if not isinstance(panel, HourlyPanel):
        raise P02LabInputError("panel must be an HourlyPanel")
    c = np.asarray(panel.close)
    if c.ndim != 2 or c.shape[0] < MIN_PANEL_HOURS or c.shape[1] < MIN_COINS:
        raise P02LabInputError(
            f"panel must have shape >= ({MIN_PANEL_HOURS}, {MIN_COINS}), got {c.shape}"
        )
    t_len, n = c.shape
    if len(panel.coins) != n or len(set(panel.coins)) != n or len(panel.times) != t_len:
        raise P02LabInputError("panel coins/times do not match array shape")
    for name in ("open", "high", "low", "close", "qvol", "funding"):
        arr = np.asarray(getattr(panel, name))
        if arr.shape != (t_len, n):
            raise P02LabInputError(f"panel.{name}: shape mismatch")
        if np.any(np.isinf(arr)):
            raise P02LabInputError(f"panel.{name}: contains Inf (fail closed)")
    for name in ("open", "high", "low", "close"):
        arr = np.asarray(getattr(panel, name))
        if np.any(arr[np.isfinite(arr)] <= 0.0):
            raise P02LabInputError(f"panel.{name}: non-positive price (fail closed)")
    if np.any(panel.qvol[np.isfinite(panel.qvol)] < 0.0):
        raise P02LabInputError("panel.qvol: negative volume (fail closed)")
    if int(np.sum(np.any(np.isfinite(c), axis=0))) < MIN_COINS:
        raise P02LabInputError(f"panel needs at least {MIN_COINS} coins with finite prices")
    if t_len > 1:
        steps = np.diff(panel.times.values.astype("datetime64[h]").astype(np.int64))
        if not np.all(steps == 1):
            raise P02LabInputError("panel times must be consecutive 1-hour bars")
    if pd.Timestamp(panel.times[-1]) > DEV_END:
        raise P02LabInputError("panel extends past DEV_END (locked holdout refused)")


# ---------------------------------------------------------------------------
# Worktree-safe data discovery & single pre-holdout read choke point
# ---------------------------------------------------------------------------
def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _main_checkout_of(root: Path) -> Optional[Path]:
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


def _assert_allowed_path(path: Path) -> None:
    hit = {part.lower() for part in path.parts} & FORBIDDEN_PATH_PARTS
    if hit:
        raise P02LabInputError(f"Refused sealed/forbidden path component: {sorted(hit)}")


def resolve_p02_data_dir(data_dir: Any = None, *, offline_only: bool = False) -> Optional[Path]:
    """Worktree-safe local data/ discovery. Explicit missing path degrades offline (never falls back)."""
    if offline_only:
        return None
    if data_dir is not None:
        if isinstance(data_dir, str) and not data_dir.strip():
            return None
        p = Path(data_dir)
        _assert_allowed_path(p)
        try:
            return p if p.is_dir() and not p.is_symlink() else None
        except OSError:
            return None
    candidates: List[Path] = []
    env_val = os.environ.get("APEX_DATA_DIR")
    if env_val and env_val.strip():
        p_env = Path(env_val.strip())
        _assert_allowed_path(p_env)
        candidates.append(p_env)
    root = _repo_root()
    candidates.append(root / "data")
    main_co = _main_checkout_of(root)
    if main_co is not None:
        candidates.append(main_co / "data")
    for cand in candidates:
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def _safe_join(base: Path, rel: Sequence[str]) -> Path:
    for seg in rel:
        for part in str(seg).replace("\\", "/").split("/"):
            if part.lower() in FORBIDDEN_PATH_PARTS or part == "..":
                raise P02LabInputError(f"Refused sealed/forbidden sub-path: {seg}")
    path = base.joinpath(*rel)
    _assert_allowed_path(path)
    return path


def _read_parquet_pre_holdout(
    base: Path,
    rel: Sequence[str],
    *,
    columns: Optional[Sequence[str]] = None,
) -> Optional[pd.DataFrame]:
    """Single parquet read choke point: refuses sealed parts and drops rows > DEV_END immediately."""
    path = _safe_join(base, rel)
    try:
        if not path.is_file() or path.is_symlink():
            return None
    except OSError:
        return None
    df = pd.read_parquet(path, columns=list(columns) if columns is not None else None)
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    if df.index.tz is not None:
        df.index = df.index.tz_convert("UTC").tz_localize(None)
    df = df.sort_index()
    df = df.loc[df.index <= DEV_END]
    df = df.loc[~df.index.duplicated(keep="last")]
    if len(df) and df.index.max() > DEV_END:  # pragma: no cover - defensive
        raise P02LabInputError("holdout row survived parquet choke point")
    return HG.guard_read(df, HOLDOUT_GUARD_PURPOSE, path, root=base)


def _read_archive_zip_pre_holdout(base: Path, rel: Sequence[str]) -> Optional[pd.DataFrame]:
    """Single 1h archive zip choke point: skips YYYY-MM >= 2025-01 untouched and clips rows <= DEV_END."""
    path = _safe_join(base, rel)
    m = _ZIP_YM_RE.search(path.stem)
    if m and m.group(1) >= HOLDOUT_CUTOFF_YM:
        return None
    try:
        if not path.is_file() or path.is_symlink():
            return None
    except OSError:
        return None
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        if not names:
            return None
        raw = zf.read(names[0])
    if not raw:
        return None
    bare = raw[:1].isdigit()
    df = pd.read_csv(
        io.BytesIO(raw),
        header=None if bare else 0,
        names=_ARCHIVE_COLS if bare else None,
        usecols=["open_time", "open", "high", "low", "close", "volume", "quote_volume"],
    )
    if df.empty:
        return None
    t = pd.to_numeric(df["open_time"], errors="coerce")
    t = t.where(t < 1e14, t / 1000.0)
    idx = pd.to_datetime(t, unit="ms", errors="coerce")
    valid = idx.notna()
    df = df.loc[valid].copy()
    df.index = pd.DatetimeIndex(idx.loc[valid])
    df.index.name = None
    out = pd.DataFrame(
        {
            "open": pd.to_numeric(df["open"], errors="coerce").astype(np.float64),
            "high": pd.to_numeric(df["high"], errors="coerce").astype(np.float64),
            "low": pd.to_numeric(df["low"], errors="coerce").astype(np.float64),
            "close": pd.to_numeric(df["close"], errors="coerce").astype(np.float64),
            "qvol": pd.to_numeric(df["quote_volume"], errors="coerce").astype(np.float64),
        },
        index=df.index,
    )
    out = out.sort_index()
    out = out.loc[out.index <= DEV_END]
    out = out.loc[~out.index.duplicated(keep="last")]
    return HG.guard_read(out, HOLDOUT_GUARD_PURPOSE, path, root=base)


def _load_coin_hourly_funding(base: Path, coin: str) -> Tuple[Optional[pd.Series], bool]:
    """Load pre-holdout hourly funding for ``coin``: HL hourly preferred, then Binance fallback."""
    hl_df = _read_parquet_pre_holdout(base, ("funding", f"hyperliquid_{coin}.parquet"), columns=("rate",))
    bn_frames: List[pd.Series] = []
    for rel in (
        ("funding_early", f"{coin}.parquet"),
        ("funding", f"binance_{coin}USDT_2022.parquet"),
        ("funding", f"binance_{coin}USDT.parquet"),
    ):
        bdf = _read_parquet_pre_holdout(base, rel, columns=("rate",))
        if bdf is not None and len(bdf) and "rate" in bdf.columns:
            bn_frames.append(bdf["rate"].astype(np.float64))

    def _bucket_hourly(s: pd.Series) -> pd.Series:
        arr = s.to_numpy(dtype=np.float64)
        if np.any(np.isinf(arr)):
            raise P02LabInputError(f"funding {coin}: contains Inf (fail closed)")
        s = s.dropna()
        if not len(s):
            return pd.Series(dtype=np.float64)
        rounded = s.index.round("min")
        # Settlement at bar close T belongs to bar [T-1h, T) whose open label is (T - 1s).floor("h")
        bucket = (rounded - pd.Timedelta(seconds=1)).floor("h")
        grouped = pd.Series(s.to_numpy(dtype=np.float64), index=bucket).groupby(level=0).sum()
        return grouped.loc[grouped.index <= DEV_END].sort_index()

    has_hl = False
    hl_series = pd.Series(dtype=np.float64)
    if hl_df is not None and len(hl_df) and "rate" in hl_df.columns:
        hl_series = _bucket_hourly(hl_df["rate"].astype(np.float64))
        has_hl = len(hl_series) > 0

    bn_series = pd.Series(dtype=np.float64)
    if bn_frames:
        bn_raw = pd.concat(bn_frames).sort_index()
        bn_raw = bn_raw.loc[~bn_raw.index.duplicated(keep="last")]
        bn_series = _bucket_hourly(bn_raw)

    if len(hl_series) == 0 and len(bn_series) == 0:
        return None, False
    if len(hl_series) == 0:
        return bn_series, False
    if len(bn_series) == 0:
        return hl_series, True
    # Use HL hourly settlements on every UTC day where HL has settlements; Binance on earlier days.
    hl_days = set(hl_series.index.floor("D"))
    bn_only = bn_series.loc[~bn_series.index.floor("D").isin(hl_days)]
    combined = pd.concat([bn_only, hl_series]).sort_index()
    combined = combined.loc[~combined.index.duplicated(keep="last")]
    return combined, has_hl


def load_real_hourly_panel(base: Optional[Path]) -> Optional[HourlyPanel]:
    """Load strictly pre-holdout 1h panel from ``archive/futures_um`` (fallback: ``h1_fresh``)."""
    if base is None:
        return None
    arch_dir = base / "archive" / "futures_um"
    series: Dict[str, pd.DataFrame] = {}
    layout = ""
    sources: List[str] = []

    if arch_dir.is_dir() and not arch_dir.is_symlink():
        layout = "archive/futures_um"
        sources.append("data/archive/futures_um")
        try:
            coin_dirs = sorted(
                e.name for e in os.scandir(arch_dir) if e.is_dir(follow_symlinks=False) and e.name.endswith("USDT")
            )
        except OSError:
            coin_dirs = []
        for sym in coin_dirs:
            coin = sym[:-4]
            h1_dir = arch_dir / sym / "1h"
            if not h1_dir.is_dir() or h1_dir.is_symlink():
                continue
            zips = sorted(
                f.name for f in os.scandir(h1_dir)
                if f.is_file(follow_symlinks=False) and f.name.endswith(".zip")
            )
            frames: List[pd.DataFrame] = []
            for zname in zips:
                m = _ZIP_YM_RE.search(zname[:-4])
                if m and m.group(1) >= HOLDOUT_CUTOFF_YM:
                    continue
                part = _read_archive_zip_pre_holdout(base, ("archive", "futures_um", sym, "1h", zname))
                if part is not None and len(part):
                    frames.append(part)
            if not frames:
                continue
            df = pd.concat(frames).sort_index()
            df = df.loc[~df.index.duplicated(keep="last")]
            df = df.loc[df.index <= DEV_END]
            if len(df) >= MIN_HISTORY_H + 48:
                for col in ("open", "high", "low", "close", "qvol"):
                    if np.any(np.isinf(df[col].to_numpy(dtype=np.float64))):
                        raise P02LabInputError(f"archive/futures_um {coin}.{col}: contains Inf")
                series[coin] = df
    else:
        h1_fresh = base / "h1_fresh"
        if h1_fresh.is_dir() and not h1_fresh.is_symlink():
            layout = "h1_fresh"
            sources.append("data/h1_fresh")
            try:
                pfiles = sorted(
                    e.name for e in os.scandir(h1_fresh)
                    if e.is_file(follow_symlinks=False) and e.name.endswith(".parquet")
                )
            except OSError:
                pfiles = []
            for fn in pfiles:
                coin = fn[:-len(".parquet")]
                df = _read_parquet_pre_holdout(base, ("h1_fresh", fn))
                if df is None or not {"open", "high", "low", "close"} <= set(df.columns):
                    continue
                if len(df) < MIN_HISTORY_H + 48:
                    continue
                qvol_col = df["quote_volume"] if "quote_volume" in df.columns else (
                    df["volume"] * df["close"] if "volume" in df.columns else pd.Series(1.0e7, index=df.index)
                )
                clean = pd.DataFrame(
                    {
                        "open": df["open"].astype(np.float64),
                        "high": df["high"].astype(np.float64),
                        "low": df["low"].astype(np.float64),
                        "close": df["close"].astype(np.float64),
                        "qvol": qvol_col.astype(np.float64),
                    },
                    index=df.index,
                )
                for col in ("open", "high", "low", "close", "qvol"):
                    if np.any(np.isinf(clean[col].to_numpy(dtype=np.float64))):
                        raise P02LabInputError(f"h1_fresh {coin}.{col}: contains Inf")
                series[coin] = clean

    if len(series) < MIN_COINS:
        return None

    coins = tuple(sorted(series))
    start = min(df.index[0] for df in series.values()).floor("h")
    end = min(max(df.index[-1] for df in series.values()), DEV_END).floor("h")
    times = pd.date_range(start, end, freq="h")
    t_len, n = len(times), len(coins)
    if t_len < MIN_PANEL_HOURS:
        return None

    o = np.full((t_len, n), np.nan, dtype=np.float64)
    h = np.full((t_len, n), np.nan, dtype=np.float64)
    l = np.full((t_len, n), np.nan, dtype=np.float64)
    c = np.full((t_len, n), np.nan, dtype=np.float64)
    q = np.full((t_len, n), np.nan, dtype=np.float64)
    f = np.full((t_len, n), np.nan, dtype=np.float64)
    f_obs = np.zeros((t_len, n), dtype=bool)

    for j, coin in enumerate(coins):
        frame = series[coin].reindex(times)
        o[:, j] = frame["open"].to_numpy(dtype=np.float64)
        h[:, j] = frame["high"].to_numpy(dtype=np.float64)
        l[:, j] = frame["low"].to_numpy(dtype=np.float64)
        c[:, j] = frame["close"].to_numpy(dtype=np.float64)
        q[:, j] = frame["qvol"].to_numpy(dtype=np.float64)

    # Mask any malformed OHLC or non-positive prices fail-closed
    bad_px = (
        (np.isfinite(o) & (o <= 0.0))
        | (np.isfinite(h) & (h <= 0.0))
        | (np.isfinite(l) & (l <= 0.0))
        | (np.isfinite(c) & (c <= 0.0))
        | (np.isfinite(h) & np.isfinite(l) & (h < l))
    )
    for arr in (o, h, l, c):
        arr[bad_px] = np.nan
    q[np.isfinite(q) & (q < 0.0)] = np.nan

    coins_with_real_funding = 0
    coins_with_hl_funding = 0
    day_index = times.floor("D")
    for j, coin in enumerate(coins):
        fs, has_hl = _load_coin_hourly_funding(base, coin)
        if fs is not None and len(fs):
            reidx = fs.reindex(times).to_numpy(dtype=np.float64)
            obs_days = set(fs.index.floor("D"))
            in_obs_day = np.asarray(day_index.isin(obs_days), dtype=bool)
            # On days where real settlements exist (e.g. Binance 8h or HL 1h), non-settlement hours are 0.0
            f[:, j] = np.where(np.isfinite(reidx), reidx, np.where(in_obs_day, 0.0, np.nan))
            f_obs[:, j] = in_obs_day
            if bool(in_obs_day.any()):
                coins_with_real_funding += 1
            if has_hl:
                coins_with_hl_funding += 1

    if coins_with_real_funding > 0:
        sources.append("data/funding")

    panel = HourlyPanel(
        origin=ORIGIN_REAL,
        times=times,
        coins=coins,
        open=o,
        high=h,
        low=l,
        close=c,
        qvol=q,
        funding=f,
        funding_observed_mask=f_obs,
        sources=tuple(sources),
        layout=layout,
        coins_with_real_funding=coins_with_real_funding,
        coins_with_hl_funding=coins_with_hl_funding,
    )
    validate_hourly_panel(panel)
    return panel


def synthetic_hourly_panel(seed: int = 4502, n_days: int = 210) -> HourlyPanel:
    """Deterministic offline 1h fixture (plumbing/CI only; NEVER real trading evidence)."""
    rng = np.random.default_rng(seed)
    end = pd.Timestamp("2024-12-31 23:00:00")
    start = end - pd.Timedelta(hours=n_days * 24 - 1)
    times = pd.date_range(start, end, freq="h")
    t_len = len(times)
    coins = SYNTHETIC_COINS
    n = len(coins)

    regime = np.zeros(t_len, dtype=np.int64)
    for t in range(1, t_len):
        regime[t] = regime[t - 1] if rng.random() < 0.992 else 1 - regime[t - 1]
    mkt_vol = np.where(regime == 0, 0.0045, 0.0110)
    mkt = np.zeros(t_len, dtype=np.float64)
    for t in range(1, t_len):
        mkt[t] = 0.05 * mkt[t - 1] + rng.normal(0.0, 1.0) * mkt_vol[t]

    betas = rng.uniform(0.75, 1.35, size=n)
    idio = np.zeros((t_len, n), dtype=np.float64)
    for t in range(1, t_len):
        idio[t] = -0.06 * idio[t - 1] + rng.normal(0.0, 0.0065, size=n)
    ret = betas[None, :] * mkt[:, None] + idio
    close = 100.0 * np.exp(np.cumsum(ret, axis=0))
    open_px = np.vstack([close[:1], close[:-1]]) * np.exp(rng.normal(0.0, 0.0002, size=(t_len, n)))
    up_wick = np.abs(rng.normal(0.0035, 0.0025, size=(t_len, n)))
    dn_wick = np.abs(rng.normal(0.0035, 0.0025, size=(t_len, n)))
    high = np.maximum(open_px, close) * (1.0 + up_wick)
    low = np.minimum(open_px, close) * np.maximum(1.0 - dn_wick, 0.5)
    base_vol = np.exp(rng.normal(math.log(2.5e7), 0.75, size=n))
    qvol = base_vol[None, :] * np.exp(rng.normal(0.0, 0.35, size=(t_len, n)))
    funding = np.clip(
        BASELINE_FUNDING_HOURLY + 0.005 * ret + rng.normal(0.0, 0.000015, size=(t_len, n)),
        -0.001,
        0.001,
    )
    panel = HourlyPanel(
        origin=ORIGIN_SYNTHETIC,
        times=times,
        coins=coins,
        open=open_px,
        high=high,
        low=low,
        close=close,
        qvol=qvol,
        funding=funding,
        funding_observed_mask=np.ones((t_len, n), dtype=bool),
        sources=("synthetic_1h_fixture",),
        layout="synthetic_fixture",
        coins_with_real_funding=n,
        coins_with_hl_funding=n,
    )
    validate_hourly_panel(panel)
    return panel


# ---------------------------------------------------------------------------
# Causal derived primitives (row t uses strictly rows <= t)
# ---------------------------------------------------------------------------
def _rolling_nanmean(x: np.ndarray, window: int, min_count: int) -> np.ndarray:
    t_len, n = x.shape
    out = np.full((t_len, n), np.nan, dtype=np.float64)
    if t_len < min_count:
        return out
    fin = np.isfinite(x)
    cs = np.vstack([np.zeros((1, n)), np.cumsum(np.where(fin, x, 0.0), axis=0)])
    cm = np.vstack([np.zeros((1, n)), np.cumsum(fin.astype(np.float64), axis=0)])
    # Prefix rows < window use expanding count up to window
    for t in range(min_count - 1, min(window - 1, t_len)):
        m = cm[t + 1]
        out[t] = np.where(m >= min_count, cs[t + 1] / np.maximum(m, 1.0), np.nan)
    if t_len >= window:
        s = cs[window:] - cs[:-window]
        m = cm[window:] - cm[:-window]
        out[window - 1:] = np.where(m >= min_count, s / np.maximum(m, 1.0), np.nan)
    return out


def _ewma_vol_hourly(ret: np.ndarray, span: int = EWMA_VOL_SPAN_H, min_obs: int = EWMA_VOL_MIN_OBS) -> np.ndarray:
    t_len, n = ret.shape
    lam = 1.0 - 2.0 / (span + 1.0)
    m2 = np.zeros(n, dtype=np.float64)
    cnt = np.zeros(n, dtype=np.int64)
    out = np.full((t_len, n), np.nan, dtype=np.float64)
    for t in range(t_len):
        r = ret[t]
        ok = np.isfinite(r)
        first = ok & (cnt == 0)
        upd = ok & (cnt > 0)
        sq = np.where(ok, r * r, 0.0)
        m2 = np.where(first, sq, np.where(upd, lam * m2 + (1.0 - lam) * sq, m2))
        cnt = cnt + ok
        out[t] = np.where(cnt >= min_obs, np.sqrt(np.maximum(m2, 0.0)), np.nan)
    return out


class HourlyDerived:
    """Strictly causal hourly feature pack; every value at row t depends ONLY on rows <= t."""

    def __init__(self, panel: HourlyPanel) -> None:
        self.p = panel
        t_len, n = panel.close.shape
        c = panel.close
        self.fin_ohlc = np.isfinite(panel.open) & np.isfinite(panel.high) & np.isfinite(panel.low) & np.isfinite(c)
        self.n_hist = np.cumsum(self.fin_ohlc, axis=0)

        ret_cc = np.full((t_len, n), np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_cc[1:] = c[1:] / c[:-1] - 1.0
        ret_cc[~np.isfinite(ret_cc)] = np.nan
        self.ret_cc = ret_cc

        ret_oc = np.full((t_len, n), np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_oc[:] = c / panel.open - 1.0
        ret_oc[~np.isfinite(ret_oc)] = np.nan
        self.ret_oc = ret_oc

        self.vol = _ewma_vol_hourly(ret_cc, EWMA_VOL_SPAN_H, EWMA_VOL_MIN_OBS)
        self.eligible = self.fin_ohlc & (self.n_hist >= MIN_HISTORY_H) & np.isfinite(self.vol) & (self.vol > 1e-8)

        # Causal slippage schedule: top 10 by trailing 30d mean quote volume -> 2 bp, else 6 bp
        adv = _rolling_nanmean(panel.qvol, VOL_RANK_WINDOW_H, min_count=48)
        score = np.where(np.isfinite(adv) & self.fin_ohlc, adv, -np.inf)
        k = min(TOP_LIQUID_RANK, n)
        top_idx = np.argpartition(-score, kth=k - 1, axis=1)[:, :k]
        top_mask = np.zeros((t_len, n), dtype=bool)
        rows = np.arange(t_len)[:, None]
        top_mask[rows, top_idx] = score[rows, top_idx] > -np.inf
        self.slip_bp = np.where(top_mask, SLIP_TOP10_BP, SLIP_ALT_BP)

        # Effective funding array: observed real funding where available, else HL baseline floor
        self.funding_eff = np.where(np.isfinite(panel.funding), panel.funding, BASELINE_FUNDING_HOURLY)

        # Precompute day grouping for hourly -> UTC daily return compounding
        days = panel.times.floor("D")
        self.unique_days, self.day_codes = np.unique(days.values, return_inverse=True)
        self.n_days = len(self.unique_days)


def _normalize_vol_weights(raw_side: np.ndarray, vol: np.ndarray, eligible: np.ndarray, *, dollar_neutral: bool) -> np.ndarray:
    """Inverse-volatility sizing with coin cap and gross cap (row-wise purely causal)."""
    t_len, n = raw_side.shape
    inv_v = np.where(eligible & (raw_side != 0.0) & np.isfinite(vol) & (vol > 1e-8), 1.0 / np.maximum(vol, 1e-8), 0.0)
    w = raw_side * inv_v
    if dollar_neutral:
        pos = np.where(w > 0.0, w, 0.0)
        neg = np.where(w < 0.0, -w, 0.0)
        sp = pos.sum(axis=1, keepdims=True)
        sn = neg.sum(axis=1, keepdims=True)
        both = (sp > 0.0) & (sn > 0.0)
        pos_n = np.where(both, pos / np.maximum(sp, 1e-12) * (0.5 * GROSS_CAP), 0.0)
        neg_n = np.where(both, neg / np.maximum(sn, 1e-12) * (0.5 * GROSS_CAP), 0.0)
        pos_n = np.minimum(pos_n, COIN_WEIGHT_CAP)
        neg_n = np.minimum(neg_n, COIN_WEIGHT_CAP)
        # Re-balance sides after capping so long gross == short gross
        sp2 = pos_n.sum(axis=1, keepdims=True)
        sn2 = neg_n.sum(axis=1, keepdims=True)
        side_gross = np.minimum(sp2, sn2)
        pos_f = np.where(side_gross > 0.0, pos_n * (side_gross / np.maximum(sp2, 1e-12)), 0.0)
        neg_f = np.where(side_gross > 0.0, neg_n * (side_gross / np.maximum(sn2, 1e-12)), 0.0)
        return pos_f - neg_f

    gross = np.sum(np.abs(w), axis=1, keepdims=True)
    w = np.where(gross > 0.0, w / np.maximum(gross, 1e-12) * GROSS_CAP, 0.0)
    w = np.clip(w, -COIN_WEIGHT_CAP, COIN_WEIGHT_CAP)
    gross2 = np.sum(np.abs(w), axis=1, keepdims=True)
    scale = np.where(gross2 > GROSS_CAP, GROSS_CAP / np.maximum(gross2, 1e-12), 1.0)
    return w * scale


# ---------------------------------------------------------------------------
# Pure causal signal generators (3 families) + deliberate leaky negative controls
# ---------------------------------------------------------------------------
def build_momentum_weights(d: HourlyDerived, spec: StrategySpec, *, leaky: bool = False) -> np.ndarray:
    """Family 1: Combined TS + XS volatility-normalized 1h momentum."""
    c = d.p.close
    t_len, n = c.shape
    h = spec.horizon_h
    rebal = spec.aux_h
    ret_h = np.full((t_len, n), np.nan, dtype=np.float64)
    if t_len > h:
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_h[h:] = c[h:] / c[:-h] - 1.0
    ret_h[~np.isfinite(ret_h)] = np.nan

    if leaky:
        # DELIBERATELY LEAKY: standardizes by full-sample mean/std across all future bars
        mu_full = np.nanmean(ret_h, axis=0, keepdims=True)
        sd_full = np.nanstd(ret_h, axis=0, keepdims=True)
        z_ts = (ret_h - mu_full) / np.maximum(sd_full, 1e-8)
    else:
        z_ts = ret_h / np.maximum(d.vol * math.sqrt(h), 1e-8)

    z_ts = np.where(d.eligible & np.isfinite(z_ts), z_ts, np.nan)
    xs_med = np.full((t_len, 1), np.nan, dtype=np.float64)
    xs_std = np.full((t_len, 1), np.nan, dtype=np.float64)
    row_ok = np.sum(np.isfinite(z_ts), axis=1) >= 2
    if np.any(row_ok):
        sub = z_ts[row_ok]
        xs_med[row_ok] = np.nanmedian(sub, axis=1, keepdims=True)
        xs_std[row_ok] = np.nanstd(sub, axis=1, keepdims=True)
    z_xs = np.where(np.isfinite(z_ts) & np.isfinite(xs_std) & (xs_std > 1e-8), (z_ts - xs_med) / np.maximum(xs_std, 1e-8), np.nan)
    score = 0.5 * z_ts + 0.5 * z_xs
    agree = np.isfinite(score) & (np.sign(z_ts) == np.sign(z_xs)) & (np.abs(score) >= spec.z_threshold)
    raw_side = np.where(agree, np.sign(score), 0.0)
    w_rebal = _normalize_vol_weights(raw_side, d.vol, d.eligible, dollar_neutral=False)

    # Hold target weights between rebalance hours; drop ineligible coins immediately
    w = np.zeros((t_len, n), dtype=np.float64)
    cur = np.zeros(n, dtype=np.float64)
    for t in range(t_len):
        if t % rebal == 0:
            cur = w_rebal[t].copy()
        else:
            cur = np.where(d.eligible[t], cur, 0.0)
        w[t] = cur
    return w


def build_breakout_weights(d: HourlyDerived, spec: StrategySpec, *, leaky: bool = False) -> np.ndarray:
    """Family 2: Causal volatility-normalized Donchian breakout with trailing half-horizon exit."""
    t_len, n = d.p.close.shape
    entry_h = spec.horizon_h
    exit_h = spec.aux_h
    df_hi = pd.DataFrame(d.p.high)
    df_lo = pd.DataFrame(d.p.low)

    if leaky:
        # DELIBERATELY LEAKY: uses centered future high/low channel [t - entry_h//2 .. t + entry_h//2]
        hi_ch = df_hi.rolling(entry_h, min_periods=entry_h, center=True).max().to_numpy(dtype=np.float64)
        lo_ch = df_lo.rolling(entry_h, min_periods=entry_h, center=True).min().to_numpy(dtype=np.float64)
        ex_hi = df_hi.rolling(exit_h, min_periods=exit_h, center=True).max().to_numpy(dtype=np.float64)
        ex_lo = df_lo.rolling(exit_h, min_periods=exit_h, center=True).min().to_numpy(dtype=np.float64)
    else:
        # Strictly prior N bars [t-N .. t-1] via shift(1)
        hi_ch = df_hi.rolling(entry_h, min_periods=entry_h).max().shift(1).to_numpy(dtype=np.float64)
        lo_ch = df_lo.rolling(entry_h, min_periods=entry_h).min().shift(1).to_numpy(dtype=np.float64)
        ex_hi = df_hi.rolling(exit_h, min_periods=exit_h).max().shift(1).to_numpy(dtype=np.float64)
        ex_lo = df_lo.rolling(exit_h, min_periods=exit_h).min().shift(1).to_numpy(dtype=np.float64)

    c = d.p.close
    elig = d.eligible
    sides = np.zeros((t_len, n), dtype=np.float64)
    cur = np.zeros(n, dtype=np.int8)
    for t in range(t_len):
        ct = c[t]
        el = elig[t]
        hc, lc = hi_ch[t], lo_ch[t]
        eh, elw = ex_hi[t], ex_lo[t]
        valid = el & np.isfinite(hc) & np.isfinite(lc) & np.isfinite(eh) & np.isfinite(elw) & (hc > lc)

        # Exit existing positions when trailing channel breaks or coin ineligible
        drop_long = (cur == 1) & ((~valid) | (ct < elw))
        drop_short = (cur == -1) & ((~valid) | (ct > eh))
        cur = np.where(drop_long | drop_short, 0, cur)

        # Enter new breakouts from flat
        if leaky:
            # In centered window, price hits channel edge -> compare to mid +/- 0.35*width so leaky signal fires
            mid = 0.5 * (hc + lc)
            half_w = 0.5 * (hc - lc)
            ent_long = (cur == 0) & valid & (ct > mid + 0.35 * half_w)
            ent_short = (cur == 0) & valid & (ct < mid - 0.35 * half_w)
        else:
            ent_long = (cur == 0) & valid & (ct > hc)
            ent_short = (cur == 0) & valid & (ct < lc)
        cur = np.where(ent_long, 1, np.where(ent_short, -1, cur))
        sides[t] = cur.astype(np.float64)

    if leaky:
        # Also apply full-sample volatility sizing so future suffix shocks leak into prefix weights
        full_sd = np.nanstd(d.ret_cc, axis=0, keepdims=True)
        vol_use = np.broadcast_to(np.where(np.isfinite(full_sd) & (full_sd > 1e-8), full_sd, 0.01), d.vol.shape)
        return _normalize_vol_weights(sides, vol_use, elig, dollar_neutral=False)
    return _normalize_vol_weights(sides, d.vol, elig, dollar_neutral=False)


def build_micro_mr_weights(d: HourlyDerived, spec: StrategySpec, *, leaky: bool = False) -> np.ndarray:
    """Family 3: Short-horizon dollar-neutral intraday micro-mean-reversion."""
    c = d.p.close
    t_len, n = c.shape
    h = spec.horizon_h
    rebal = spec.aux_h
    ret_h = np.full((t_len, n), np.nan, dtype=np.float64)
    if t_len > h:
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_h[h:] = c[h:] / c[:-h] - 1.0
    ret_h[~np.isfinite(ret_h)] = np.nan
    ret_h = np.where(d.eligible & np.isfinite(ret_h), ret_h, np.nan)
    xs_med = np.full((t_len, 1), np.nan, dtype=np.float64)
    row_ok = np.sum(np.isfinite(ret_h), axis=1) >= 2
    if np.any(row_ok):
        xs_med[row_ok] = np.nanmedian(ret_h[row_ok], axis=1, keepdims=True)
    dev = ret_h - xs_med

    if leaky:
        # DELIBERATELY LEAKY: uses full-sample mean/std of dev across all future bars
        mu_f = np.nanmean(dev, axis=0, keepdims=True)
        sd_f = np.nanstd(dev, axis=0, keepdims=True)
        z_mr = -(dev - mu_f) / np.maximum(sd_f, 1e-8)
    else:
        z_mr = -dev / np.maximum(d.vol * math.sqrt(h), 1e-8)

    raw_side = np.where(
        d.eligible & np.isfinite(z_mr) & (z_mr >= spec.z_threshold),
        1.0,
        np.where(d.eligible & np.isfinite(z_mr) & (z_mr <= -spec.z_threshold), -1.0, 0.0),
    )
    w_rebal = _normalize_vol_weights(raw_side, d.vol, d.eligible, dollar_neutral=True)

    w = np.zeros((t_len, n), dtype=np.float64)
    cur = np.zeros(n, dtype=np.float64)
    for t in range(t_len):
        if t % rebal == 0:
            cur = w_rebal[t].copy()
        else:
            cur = np.where(d.eligible[t], cur, 0.0)
        w[t] = cur
    return w


def build_strategy_weights(d: HourlyDerived, spec: StrategySpec, *, leaky: bool = False) -> np.ndarray:
    if spec.family == FAMILY_MOMENTUM:
        return build_momentum_weights(d, spec, leaky=leaky)
    if spec.family == FAMILY_BREAKOUT:
        return build_breakout_weights(d, spec, leaky=leaky)
    if spec.family == FAMILY_MICRO_MR:
        return build_micro_mr_weights(d, spec, leaky=leaky)
    raise P02LabInputError(f"Unknown strategy family: {spec.family}")


# ---------------------------------------------------------------------------
# Realistic execution engines: TAKER (open fill + fee + slip) & MAKER_ALO (strict cross)
# ---------------------------------------------------------------------------
def simulate_taker_1h(
    w_target: np.ndarray,
    d: HourlyDerived,
    *,
    cost_mult: float = 1.0,
    delay_bars: int = 0,
    taker_fee_bp: float = TAKER_FEE_BP,
) -> Dict[str, Any]:
    """Taker execution at bar t+1+delay OPEN (no mid fills, no close-to-open gap credit)."""
    t_len, n = w_target.shape
    shift = 1 + int(delay_bars)
    w_req = np.zeros((t_len, n), dtype=np.float64)
    if shift < t_len:
        w_req[shift:] = w_target[: t_len - shift]

    # Fail closed if bar u OHLC is missing: flatten position
    fin = d.fin_ohlc
    w_held = np.where(fin, w_req, 0.0)
    w_prev = np.vstack([np.zeros((1, n), dtype=np.float64), w_held[:-1]])
    dw = w_held - w_prev

    ret_cc0 = np.nan_to_num(d.ret_cc, nan=0.0)
    ret_oc0 = np.nan_to_num(d.ret_oc, nan=0.0)

    # Carried weight earns close[u]/close[u-1]-1; newly traded increment earns close[u]/open[u]-1
    gross_ret_mat = w_prev * ret_cc0 + dw * ret_oc0
    # Slippage rank is strictly from bar u-1 (known before bar u open)
    slip_lag = np.vstack([np.full((1, n), SLIP_ALT_BP), d.slip_bp[:-1]])
    cost_mat = np.abs(dw) * (cost_mult * (taker_fee_bp + slip_lag)) / 1e4
    fund_mat = w_held * d.funding_eff

    net_h = np.sum(gross_ret_mat - cost_mat - fund_mat, axis=1)
    gross_h = np.sum(gross_ret_mat, axis=1)
    cost_h = np.sum(cost_mat, axis=1)
    fund_h = np.sum(fund_mat, axis=1)
    turnover_h = np.sum(np.abs(dw), axis=1)

    sg = np.sign(w_held)
    psg = np.sign(w_prev)
    entries = int(np.sum((sg != 0.0) & (sg != psg)))
    order_fills = int(np.sum(np.abs(dw) > 1e-6))

    return {
        "net_h": net_h,
        "gross_h": gross_h,
        "cost_h": cost_h,
        "fund_h": fund_h,
        "turnover_h": turnover_h,
        "held": w_held,
        "trades": entries,
        "order_fills": order_fills,
        "fill_rate": 1.0,
        "orders_attempted": order_fills,
        "orders_missed": 0,
        "adverse_sel_filled_bp": None,
        "adverse_sel_missed_bp": None,
    }


def simulate_maker_alo_1h(
    w_target: np.ndarray,
    d: HourlyDerived,
    *,
    maker_fee_bp: float = MAKER_FEE_BP,
    adverse_sel_bp: float = MAKER_ADVERSE_SEL_BP,
    passive_offset_bp: float = MAKER_PASSIVE_OFFSET_BP,
    queue_clear_bp: float = MAKER_QUEUE_CLEAR_BP,
    cost_mult: float = 1.0,
    delay_bars: int = 0,
) -> Dict[str, Any]:
    """Conservative ALO post-only maker fill simulator on 1h bars.

    Limit rests at ``min(close[u-1], open[u]) * (1 - offset)`` for buys and
    ``max(close[u-1], open[u]) * (1 + offset)`` for sells. Filled ONLY when ``low[u] < L_buy``
    (strict ``<``) or ``high[u] > L_sell`` (strict ``>``). Penetration >= ``queue_clear_bp`` gives
    100% fill; shallower strict cross gives 50% queue fill; uncrossed gives 0% fill (position stays
    at ``w_prev``). Missing bar triggers fail-closed taker flatten.
    """
    t_len, n = w_target.shape
    shift = 1 + int(delay_bars)
    o = d.p.open
    h = d.p.high
    l = d.p.low
    c = d.p.close
    fin = d.fin_ohlc
    fund_eff = d.funding_eff
    ret_cc0 = np.nan_to_num(d.ret_cc, nan=0.0)
    slip_lag = np.vstack([np.full((1, n), SLIP_ALT_BP), d.slip_bp[:-1]])

    off = passive_offset_bp / 1e4
    qclr = queue_clear_bp / 1e4
    maker_cost_rate = cost_mult * (maker_fee_bp + adverse_sel_bp) / 1e4

    net_h = np.zeros(t_len, dtype=np.float64)
    gross_h = np.zeros(t_len, dtype=np.float64)
    cost_h = np.zeros(t_len, dtype=np.float64)
    fund_h = np.zeros(t_len, dtype=np.float64)
    turnover_h = np.zeros(t_len, dtype=np.float64)
    held = np.zeros((t_len, n), dtype=np.float64)

    w_prev = np.zeros(n, dtype=np.float64)
    entries = 0
    orders_attempted = 0
    orders_filled_eff = 0.0
    orders_missed = 0
    filled_signed_sum = 0.0
    filled_signed_cnt = 0
    missed_signed_sum = 0.0
    missed_signed_cnt = 0

    for u in range(1, t_len):
        w_req = w_target[u - shift] if u >= shift else np.zeros(n, dtype=np.float64)
        fu = fin[u]
        prev_c = c[u - 1]
        ou = o[u]
        hu = h[u]
        lu = l[u]
        cu = c[u]
        rcc = ret_cc0[u]

        # Handle fail-closed flatten on missing OHLC
        missing_held = (~fu) & (w_prev != 0.0)
        force_cost = 0.0
        if np.any(missing_held):
            force_cost = float(np.sum(np.abs(w_prev[missing_held]) * (cost_mult * (TAKER_FEE_BP + slip_lag[u, missing_held])) / 1e4))
            w_prev = np.where(missing_held, 0.0, w_prev)

        dw = np.where(fu, w_req - w_prev, 0.0)
        want = np.abs(dw) > 1e-9
        if np.any(want):
            buy = want & (dw > 0.0)
            sell = want & (dw < 0.0)
            prev_c_safe = np.where(np.isfinite(prev_c) & (prev_c > 0.0), prev_c, ou)
            ref_buy = np.minimum(prev_c_safe, ou)
            ref_sell = np.maximum(prev_c_safe, ou)
            lim_buy = ref_buy * (1.0 - off)
            lim_sell = ref_sell * (1.0 + off)

            ff = np.zeros(n, dtype=np.float64)
            # Strict crossing only (touch without strict cross = 0 fill)
            full_buy = buy & (lu < lim_buy * (1.0 - qclr))
            part_buy = buy & (~full_buy) & (lu < lim_buy)
            full_sell = sell & (hu > lim_sell * (1.0 + qclr))
            part_sell = sell & (~full_sell) & (hu > lim_sell)
            ff = np.where(full_buy | full_sell, 1.0, np.where(part_buy | part_sell, 0.5, 0.0))

            dw_exec = dw * ff
            w_new = np.where(fu, w_prev + dw_exec, 0.0)

            # Price P&L: carried w_prev earns close/prev_close - 1; filled dw_exec fills at L_fill
            lim_fill = np.where(buy, lim_buy, np.where(sell, lim_sell, cu))
            with np.errstate(divide="ignore", invalid="ignore"):
                r_fill = np.where(ff > 0.0, cu / lim_fill - 1.0, 0.0)
            r_fill = np.where(np.isfinite(r_fill), r_fill, 0.0)

            gross_bar = float(np.sum(w_prev * rcc + dw_exec * r_fill))
            cost_bar = float(np.sum(np.abs(dw_exec) * maker_cost_rate)) + force_cost
            fund_bar = float(np.sum(w_new * fund_eff[u]))
            turn_bar = float(np.sum(np.abs(dw_exec)))

            # Diagnostics: signed next-bar return conditioned on filled vs missed orders
            signed_r = np.sign(dw) * rcc
            filled_m = want & (ff > 0.0)
            missed_m = want & (ff == 0.0)
            n_want = int(np.sum(want))
            n_miss = int(np.sum(missed_m))
            orders_attempted += n_want
            orders_missed += n_miss
            orders_filled_eff += float(np.sum(ff[want]))
            if np.any(filled_m):
                filled_signed_sum += float(np.sum(signed_r[filled_m]))
                filled_signed_cnt += int(np.sum(filled_m))
            if n_miss > 0:
                missed_signed_sum += float(np.sum(signed_r[missed_m]))
                missed_signed_cnt += n_miss
        else:
            w_new = np.where(fu, w_prev, 0.0)
            gross_bar = float(np.sum(w_prev * rcc))
            cost_bar = force_cost
            fund_bar = float(np.sum(w_new * fund_eff[u]))
            turn_bar = 0.0

        sg = np.sign(w_new)
        psg = np.sign(w_prev)
        entries += int(np.sum((sg != 0.0) & (sg != psg)))

        gross_h[u] = gross_bar
        cost_h[u] = cost_bar
        fund_h[u] = fund_bar
        net_h[u] = gross_bar - cost_bar - fund_bar
        turnover_h[u] = turn_bar
        held[u] = w_new
        w_prev = w_new

    fill_rate = (orders_filled_eff / orders_attempted) if orders_attempted > 0 else 0.0
    adv_filled = (filled_signed_sum / filled_signed_cnt * 1e4) if filled_signed_cnt > 0 else None
    adv_missed = (missed_signed_sum / missed_signed_cnt * 1e4) if missed_signed_cnt > 0 else None

    return {
        "net_h": net_h,
        "gross_h": gross_h,
        "cost_h": cost_h,
        "fund_h": fund_h,
        "turnover_h": turnover_h,
        "held": held,
        "trades": entries,
        "order_fills": int(round(orders_filled_eff)),
        "fill_rate": float(fill_rate),
        "orders_attempted": int(orders_attempted),
        "orders_missed": int(orders_missed),
        "adverse_sel_filled_bp": adv_filled,
        "adverse_sel_missed_bp": adv_missed,
    }


def run_strategy_sim(
    w_target: np.ndarray,
    spec: StrategySpec,
    d: HourlyDerived,
    *,
    cost_mult: float = 1.0,
    delay_bars: int = 0,
    maker_fee_bp: float = MAKER_FEE_BP,
) -> Dict[str, Any]:
    if spec.execution_mode == "MAKER_ALO":
        return simulate_maker_alo_1h(
            w_target,
            d,
            maker_fee_bp=maker_fee_bp,
            cost_mult=cost_mult,
            delay_bars=delay_bars,
        )
    return simulate_taker_1h(w_target, d, cost_mult=cost_mult, delay_bars=delay_bars)


# ---------------------------------------------------------------------------
# Daily aggregation, Sharpe, DSR, Purged Walk-Forward, CSCV PBO & Controls
# ---------------------------------------------------------------------------
def hourly_to_daily_returns(net_h: np.ndarray, d: HourlyDerived, start_h: int = 0, end_h: Optional[int] = None) -> np.ndarray:
    """Compound hourly returns into UTC daily returns over [start_h, end_h)."""
    stop = len(net_h) if end_h is None else int(end_h)
    sl = net_h[start_h:stop]
    if len(sl) == 0:
        return np.zeros(0, dtype=np.float64)
    codes = d.day_codes[start_h:stop]
    uniq, inv = np.unique(codes, return_inverse=True)
    log_r = np.log1p(np.clip(sl, -0.999999, None))
    daily_log = np.bincount(inv, weights=log_r, minlength=len(uniq))
    return np.expm1(daily_log)


def compute_return_stats(daily_r: np.ndarray, sim: Mapping[str, Any], start_h: int) -> Dict[str, Any]:
    n_days = int(len(daily_r))
    if n_days < 2:
        return {
            "n_days": n_days, "total_return": 0.0, "ann_sharpe": 0.0, "ann_vol": 0.0,
            "max_drawdown": 0.0, "profit_factor": 0.0, "trades": int(sim["trades"]),
            "turnover_per_day": 0.0, "mean_gross_exposure": 0.0,
        }
    mu = float(np.mean(daily_r))
    sd = float(np.std(daily_r, ddof=1))
    sharpe = (mu / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
    ann_vol = sd * math.sqrt(ANN_DAYS)
    eq = np.cumprod(1.0 + np.clip(daily_r, -0.999999, None))
    total_ret = float(eq[-1] - 1.0)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    mdd = float(np.max(1.0 - eq / np.maximum(peak, 1e-12)))
    pos_sum = float(np.sum(daily_r[daily_r > 0.0]))
    neg_sum = float(np.abs(np.sum(daily_r[daily_r < 0.0])))
    pf = (pos_sum / neg_sum) if neg_sum > 1e-12 else (99.0 if pos_sum > 0.0 else 0.0)
    turn_day = float(np.sum(sim["turnover_h"][start_h:]) / max(n_days, 1))
    mean_gross = float(np.mean(np.sum(np.abs(sim["held"][start_h:]), axis=1))) if start_h < len(sim["held"]) else 0.0
    return {
        "n_days": n_days,
        "total_return": total_ret,
        "ann_sharpe": sharpe,
        "ann_vol": ann_vol,
        "max_drawdown": mdd,
        "profit_factor": pf,
        "trades": int(sim["trades"]),
        "turnover_per_day": turn_day,
        "mean_gross_exposure": mean_gross,
    }


def _normal_cdf(x: float) -> float:
    return NormalDist().cdf(x)


def _normal_ppf(p: float) -> float:
    return NormalDist().inv_cdf(min(max(p, 1e-12), 1.0 - 1e-12))


def compute_dsr(daily_r: np.ndarray, n_trials: int, var_sr_daily: float) -> float:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio on daily returns."""
    n = int(len(daily_r))
    if n < 10:
        return 0.0
    sd = float(np.std(daily_r, ddof=1))
    if sd <= 1e-12:
        return 0.0
    mu = float(np.mean(daily_r))
    sr = mu / sd
    xc = daily_r - mu
    m2 = float(np.mean(xc ** 2))
    if m2 <= 1e-18:
        return 0.0
    g3 = float(np.mean(xc ** 3) / (m2 ** 1.5))
    g4 = float(np.mean(xc ** 4) / (m2 ** 2))
    if n_trials <= 1 or var_sr_daily <= 0.0:
        sr_bench = 0.0
    else:
        z1 = _normal_ppf(1.0 - 1.0 / n_trials)
        z2 = _normal_ppf(1.0 - 1.0 / (n_trials * math.e))
        sr_bench = math.sqrt(var_sr_daily) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    denom = math.sqrt(max(1.0 - g3 * sr + 0.25 * (g4 - 1.0) * (sr ** 2), 1e-12))
    return float(_normal_cdf((sr - sr_bench) * math.sqrt(n - 1) / denom))


def compute_purged_walk_forward(net_h: np.ndarray, d: HourlyDerived, start_h: int) -> Dict[str, Any]:
    """Chronological K-fold purged walk-forward with explicit purge+embargo gap between folds."""
    t_len = len(net_h)
    usable = t_len - start_h
    fold_span = usable // WF_FOLDS
    embargo = min(WF_PURGE_EMBARGO_H, max(24, fold_span // 6))
    folds: List[Dict[str, Any]] = []
    stitched_daily: List[np.ndarray] = []
    fold_sharpes: List[float] = []

    for k in range(WF_FOLDS):
        raw_a = start_h + k * fold_span
        raw_b = t_len if k == WF_FOLDS - 1 else start_h + (k + 1) * fold_span
        # Purge/embargo at fold start (for k > 0) so zero rolling-window state overlaps previous fold
        eval_a = raw_a + (embargo if k > 0 else 0)
        eval_b = raw_b
        dr = hourly_to_daily_returns(net_h, d, eval_a, eval_b)
        sd = float(np.std(dr, ddof=1)) if len(dr) >= 2 else 0.0
        sr = (float(np.mean(dr)) / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
        eq = np.cumprod(1.0 + np.clip(dr, -0.999999, None)) if len(dr) else np.array([1.0])
        folds.append({
            "fold": k + 1,
            "start_utc": pd.Timestamp(d.p.times[eval_a]).strftime("%Y-%m-%d"),
            "end_utc": pd.Timestamp(d.p.times[eval_b - 1]).strftime("%Y-%m-%d"),
            "n_days": int(len(dr)),
            "ann_sharpe": sr,
            "total_return": float(eq[-1] - 1.0),
        })
        fold_sharpes.append(sr)
        if len(dr):
            stitched_daily.append(dr)

    all_dr = np.concatenate(stitched_daily) if stitched_daily else np.zeros(0, dtype=np.float64)
    st_sd = float(np.std(all_dr, ddof=1)) if len(all_dr) >= 2 else 0.0
    st_sr = (float(np.mean(all_dr)) / st_sd * math.sqrt(ANN_DAYS)) if st_sd > 1e-12 else 0.0
    pos_folds = int(sum(1 for s in fold_sharpes if s > 0.0))
    return {
        "n_folds": WF_FOLDS,
        "purge_embargo_hours": int(embargo),
        "stitched_oos_sharpe": st_sr,
        "median_fold_sharpe": float(np.median(fold_sharpes)) if fold_sharpes else 0.0,
        "worst_fold_sharpe": float(np.min(fold_sharpes)) if fold_sharpes else 0.0,
        "positive_folds": pos_folds,
        "positive_fold_ratio": float(pos_folds / WF_FOLDS),
        "folds": folds,
    }


def compute_cscv_pbo(daily_matrix: np.ndarray, *, n_blocks: int = CSCV_BLOCKS, embargo_days: int = CSCV_EMBARGO_DAYS) -> Dict[str, Any]:
    """Bailey et al. (2015) Combinatorially Symmetric Cross-Validation PBO across grid columns."""
    t_days, n_strats = daily_matrix.shape
    if n_strats < 2 or t_days < n_blocks * 6:
        return {
            "pbo": 1.0,
            "splits": 0,
            "median_oos_sharpe_of_is_winner": 0.0,
            "prob_negative_oos": 1.0,
        }
    block_len = t_days // n_blocks
    blocks: List[np.ndarray] = []
    for b in range(n_blocks):
        a = b * block_len
        e = (b + 1) * block_len if b < n_blocks - 1 else t_days
        # Trim embargo days at block edges to prevent cross-block serial leakage
        trim = min(embargo_days, max(0, (e - a - 4) // 2))
        blocks.append(daily_matrix[a + trim: e] if b > 0 else daily_matrix[a: e])

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    overfit_count = 0
    neg_oos_count = 0
    winner_oos_srs: List[float] = []
    total_splits = 0

    for is_comb in combinations(range(n_blocks), half):
        oos_comb = tuple(sorted(all_idx - set(is_comb)))
        m_is = np.vstack([blocks[i] for i in is_comb])
        m_oos = np.vstack([blocks[i] for i in oos_comb])

        sd_is = np.std(m_is, axis=0, ddof=1)
        sr_is = np.where(sd_is > 1e-12, np.mean(m_is, axis=0) / np.maximum(sd_is, 1e-12) * math.sqrt(ANN_DAYS), -1e9)
        sd_oos = np.std(m_oos, axis=0, ddof=1)
        sr_oos = np.where(sd_oos > 1e-12, np.mean(m_oos, axis=0) / np.maximum(sd_oos, 1e-12) * math.sqrt(ANN_DAYS), 0.0)

        best_idx = int(np.argmax(sr_is))
        best_oos = float(sr_oos[best_idx])
        winner_oos_srs.append(best_oos)
        # Rank in 1..N (1 = worst, N = best) using mid-rank on ties
        less = int(np.sum(sr_oos < best_oos))
        equal = int(np.sum(sr_oos == best_oos))
        rank = less + 0.5 * (equal + 1)
        omega = rank / (n_strats + 1.0)
        if omega <= 0.5:
            overfit_count += 1
        if best_oos <= 0.0:
            neg_oos_count += 1
        total_splits += 1

    return {
        "pbo": float(overfit_count / max(total_splits, 1)),
        "splits": int(total_splits),
        "median_oos_sharpe_of_is_winner": float(np.median(winner_oos_srs)) if winner_oos_srs else 0.0,
        "prob_negative_oos": float(neg_oos_count / max(total_splits, 1)),
    }


def _flip_contiguous_runs(w_target: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Flip the sign (+/-1) of each contiguous constant-sign run per coin, preserving exact turnover and timing."""
    t_len, n = w_target.shape
    sg = np.sign(w_target)
    prev_sg = np.vstack([np.zeros((1, n), dtype=np.float64), sg[:-1]])
    starts = (sg != 0.0) & (sg != prev_sg)
    run_id = np.cumsum(starts, axis=0)
    # Assign an independent +/-1 flip per (run_id, coin)
    max_runs = int(np.max(run_id)) + 1
    flips = rng.choice(np.array([-1.0, 1.0]), size=(max_runs, n))
    col_idx = np.arange(n)[None, :]
    sign_mat = np.where(sg != 0.0, flips[run_id, col_idx], 1.0)
    return w_target * sign_mat


def run_random_side_control(
    w_target: np.ndarray,
    spec: StrategySpec,
    d: HourlyDerived,
    actual_sharpe: float,
    start_h: int,
    *,
    draws: int = CONTROL_DRAWS,
    seed: int = CONTROL_SEED,
) -> Dict[str, Any]:
    """Seeded random-side control flipping each contiguous trade run (+/-1) with exact timing and turnover."""
    rng = np.random.default_rng(seed)
    sharpes: List[float] = []
    for _ in range(draws):
        w_rand = _flip_contiguous_runs(w_target, rng)
        sim = run_strategy_sim(w_rand, spec, d)
        dr = hourly_to_daily_returns(sim["net_h"], d, start_h)
        sd = float(np.std(dr, ddof=1)) if len(dr) >= 2 else 0.0
        sr = (float(np.mean(dr)) / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
        sharpes.append(sr)
    arr = np.asarray(sharpes, dtype=np.float64)
    p_val = float((1 + int(np.sum(arr >= actual_sharpe))) / (draws + 1))
    return {
        "draws": int(draws),
        "mean_sharpe": float(np.mean(arr)),
        "max_sharpe": float(np.max(arr)),
        "p_value": p_val,
        "mean_le_zero": bool(float(np.mean(arr)) <= 0.0),
    }


# ---------------------------------------------------------------------------
# Causal prefix_sha256 invariance proof + deliberate leaky negative controls
# ---------------------------------------------------------------------------
def mutate_hourly_panel_suffix(panel: HourlyPanel, cut: int, seed: int = PROOF_SEED) -> HourlyPanel:
    """Replace every bar >= cut with independent seeded random moves (prefix < cut untouched)."""
    rng = np.random.default_rng(seed)
    t_len, n = panel.close.shape
    o = panel.open.copy()
    h = panel.high.copy()
    l = panel.low.copy()
    c = panel.close.copy()
    q = panel.qvol.copy()
    f = panel.funding.copy()

    rem = t_len - cut
    if rem > 0:
        shock = rng.normal(0.0, 0.035, size=(rem, n))
        base_c = np.where(np.isfinite(c[cut - 1]), c[cut - 1], 100.0)
        new_c = base_c[None, :] * np.exp(np.cumsum(shock, axis=0))
        new_o = np.vstack([base_c[None, :], new_c[:-1]]) * np.exp(rng.normal(0.0, 0.002, size=(rem, n)))
        sp = np.abs(rng.normal(0.015, 0.01, size=(rem, n)))
        new_h = np.maximum(new_o, new_c) * (1.0 + sp)
        new_l = np.minimum(new_o, new_c) * np.maximum(1.0 - sp, 0.5)
        mask = np.isfinite(c[cut:])
        o[cut:] = np.where(mask, new_o, np.nan)
        h[cut:] = np.where(mask, new_h, np.nan)
        l[cut:] = np.where(mask, new_l, np.nan)
        c[cut:] = np.where(mask, new_c, np.nan)
        q[cut:] = np.where(np.isfinite(q[cut:]), q[cut:] * np.exp(rng.normal(0.0, 0.6, size=(rem, n))), np.nan)
        f[cut:] = np.where(np.isfinite(f[cut:]), rng.normal(0.0, 0.0005, size=(rem, n)), np.nan)

    return HourlyPanel(
        origin=panel.origin,
        times=panel.times,
        coins=panel.coins,
        open=o,
        high=h,
        low=l,
        close=c,
        qvol=q,
        funding=f,
        funding_observed_mask=panel.funding_observed_mask.copy(),
        sources=panel.sources,
        layout=panel.layout,
        coins_with_real_funding=panel.coins_with_real_funding,
        coins_with_hl_funding=panel.coins_with_hl_funding,
    )


_LEAKY_CONTROL_DESCRIPTIONS: Dict[str, str] = {
    FAMILY_MOMENTUM: "FULL_SAMPLE_FUTURE_MEAN_STD_STANDARDIZATION",
    FAMILY_BREAKOUT: "CENTERED_FUTURE_HIGH_LOW_CHANNEL",
    FAMILY_MICRO_MR: "FULL_SAMPLE_FUTURE_DEVIATION_STANDARDIZATION",
}

_FAMILY_REPRESENTATIVE_SPEC: Dict[str, StrategySpec] = {
    FAMILY_MOMENTUM: GRID_SPECS[0],   # P02_MOM_24H
    FAMILY_BREAKOUT: GRID_SPECS[2],   # P02_BRK_48H
    FAMILY_MICRO_MR: GRID_SPECS[5],   # P02_REV_6H_MAKER
}


def prove_p02_causality(
    panel: HourlyPanel,
    *,
    derived: Optional[HourlyDerived] = None,
    cut_frac: float = 0.60,
    seed: int = PROOF_SEED,
) -> Dict[str, Any]:
    """Prove bit-identical prefix_sha256 on suffix mutation AND catch a deliberate leaky control per family."""
    validate_hourly_panel(panel)
    t_len = panel.close.shape[0]
    start_h = MIN_HISTORY_H + 120
    cut = int(start_h + max(240, min(t_len - start_h - 120, int((t_len - start_h) * cut_frac))))
    d0 = derived if derived is not None else HourlyDerived(panel)
    mutated = mutate_hourly_panel_suffix(panel, cut, seed=seed)
    d1 = HourlyDerived(mutated)

    def _digest_run(w: np.ndarray, sim: Mapping[str, Any]) -> str:
        h = hashlib.sha256()
        h.update(_digest_array(w[:cut]).encode("ascii"))
        h.update(_digest_array(sim["held"][:cut]).encode("ascii"))
        h.update(_digest_array(sim["net_h"][:cut]).encode("ascii"))
        return h.hexdigest()

    family_proofs: Dict[str, Any] = {}
    for fam in FAMILIES:
        spec = _FAMILY_REPRESENTATIVE_SPEC[fam]
        w0 = build_strategy_weights(d0, spec, leaky=False)
        w1 = build_strategy_weights(d1, spec, leaky=False)
        s0 = run_strategy_sim(w0, spec, d0)
        s1 = run_strategy_sim(w1, spec, d1)
        a0, a1 = _digest_run(w0, s0), _digest_run(w1, s1)

        lw0 = build_strategy_weights(d0, spec, leaky=True)
        lw1 = build_strategy_weights(d1, spec, leaky=True)
        ls0 = run_strategy_sim(lw0, spec, d0)
        ls1 = run_strategy_sim(lw1, spec, d1)
        n0, n1 = _digest_run(lw0, ls0), _digest_run(lw1, ls1)

        active_rows = int(np.sum(np.any(w0[start_h:cut] != 0.0, axis=1)))
        held_pre = s0["held"][start_h:cut]
        sg = np.sign(held_pre)
        psg = np.vstack([np.zeros((1, sg.shape[1])), sg[:-1]]) if len(sg) else sg
        prefix_entries = int(np.sum((sg != 0.0) & (sg != psg)))
        vacuous = active_rows == 0 or prefix_entries == 0
        caught = n0 != n1
        identical = a0 == a1
        family_proofs[fam] = {
            "representative_strategy": spec.strategy_id,
            "passed": bool(identical and caught and not vacuous),
            "prefix_rows": int(cut),
            "total_rows": int(t_len),
            "active_prefix_rows": active_rows,
            "prefix_entries": prefix_entries,
            "prefix_sha256": a0,
            "mutated_prefix_sha256": a1,
            "prefix_identical": bool(identical),
            "vacuous": bool(vacuous),
            "negative_control_kind": _LEAKY_CONTROL_DESCRIPTIONS[fam],
            "negative_control_detected": bool(caught),
            "negative_control_base_sha256": n0,
            "negative_control_mutated_sha256": n1,
        }

    return {
        "cut_row": int(cut),
        "cut_utc": pd.Timestamp(panel.times[cut]).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "families_tested": len(FAMILIES),
        "proofs_passed": int(sum(1 for v in family_proofs.values() if v["passed"])),
        "negative_controls_caught": int(sum(1 for v in family_proofs.values() if v["negative_control_detected"])),
        "per_family": family_proofs,
    }


# ---------------------------------------------------------------------------
# Snapshot builder, verifier & CLI
# ---------------------------------------------------------------------------
_CAVEATS: Tuple[str, ...] = (
    "Strictly pre-holdout development evaluation (<= 2024-12-31 23:00 UTC); post-holdout >= 2025-01-01 is locked and never read.",
    "The 30-coin archive/futures_um lake is a 2026 listing set (HYPE starts 2025-05 so 29 coins are active pre-holdout); delisted names are absent.",
    "Hourly returns are compounded into UTC daily returns (sqrt(365) annualization) so intraday serial correlation cannot inflate Sharpe.",
    "No mid-price fills: taker entries execute at bar t+1 OPEN paying 4.5 bp taker fee plus causal top-10 (2 bp) / alt (6 bp) slippage.",
    "Maker ALO micro-mean-reversion fills ONLY on strict bar low/high crossing of passive limit (-/+ 2 bp) with queue-depth partial fill and 2 bp explicit adverse-selection penalty.",
    "Funding uses real Hyperliquid hourly rates in 2024 and Binance historical settlements in 2022-2023 (HL baseline 0.00125%/h where unobserved).",
    "DSR is reported against BOTH the 8-strategy grid and the firm-wide registry count (REGISTRY_TRIALS + 8); 0 survivors is an honest outcome.",
    "PAPER_SHADOW_ONLY: passing development bars earns at most a candidate flag for a pre-registered holdout look, never live capital.",
)


def _wire_stats(st: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "n_days": int(st["n_days"]),
        "total_return": _fd(st["total_return"]),
        "ann_sharpe": _fd(st["ann_sharpe"]),
        "ann_vol": _fd(st["ann_vol"]),
        "max_drawdown": _fd(st["max_drawdown"]),
        "profit_factor": _fd(st["profit_factor"]),
        "trades": int(st["trades"]),
        "turnover_per_day": _fd(st["turnover_per_day"]),
        "mean_gross_exposure": _fd(st["mean_gross_exposure"]),
    }


def build_p02_intraday_1h_grid_snapshot(
    data_dir: Any = None,
    *,
    now_ms: Optional[int] = None,
    offline_only: bool = False,
) -> Dict[str, Any]:
    """Run the pre-registered P02 1h intraday grid and return a sealed viewer-safe snapshot."""
    ts_ms = _normalize_now_ms(now_ms)
    base = resolve_p02_data_dir(data_dir, offline_only=offline_only)
    panel = load_real_hourly_panel(base) if base is not None else None
    if panel is None:
        panel = synthetic_hourly_panel()
    real = panel.origin == ORIGIN_REAL

    d = HourlyDerived(panel)
    start_h = MIN_HISTORY_H + 120   # clean warmup past max Donchian channel (120h) + coin history (240h)

    weights_by_id: Dict[str, np.ndarray] = {}
    base_sims: Dict[str, Dict[str, Any]] = {}
    daily_by_id: Dict[str, np.ndarray] = {}
    stats_by_id: Dict[str, Dict[str, Any]] = {}

    for spec in GRID_SPECS:
        w = build_strategy_weights(d, spec, leaky=False)
        sim = run_strategy_sim(w, spec, d, cost_mult=1.0, delay_bars=0)
        dr = hourly_to_daily_returns(sim["net_h"], d, start_h)
        weights_by_id[spec.strategy_id] = w
        base_sims[spec.strategy_id] = sim
        daily_by_id[spec.strategy_id] = dr
        stats_by_id[spec.strategy_id] = compute_return_stats(dr, sim, start_h)

    # Cross-trial daily Sharpe variance across the pre-declared grid (floored at FIRM_VAR_SR_DAILY)
    daily_srs = [
        (float(np.mean(dr)) / float(np.std(dr, ddof=1))) if len(dr) >= 2 and float(np.std(dr, ddof=1)) > 1e-12 else 0.0
        for dr in daily_by_id.values()
    ]
    grid_var_sr = max(float(np.var(daily_srs, ddof=1)) if len(daily_srs) > 1 else 0.0, FIRM_VAR_SR_DAILY)

    # CSCV PBO across all 8 pre-declared grid variants
    daily_matrix = np.column_stack([daily_by_id[sid] for sid in GRID_IDS])
    cscv = compute_cscv_pbo(daily_matrix)

    # Causal prefix_sha256 proofs + leaky negative controls for all 3 families
    causality = prove_p02_causality(panel, derived=d)

    strategies_wire: Dict[str, Any] = {}
    summary_table: List[Dict[str, Any]] = []
    survivors = 0

    for idx, spec in enumerate(GRID_SPECS):
        sid = spec.strategy_id
        w = weights_by_id[sid]
        sim_1x = base_sims[sid]
        dr_1x = daily_by_id[sid]
        st_1x = stats_by_id[sid]

        sim_2x = run_strategy_sim(w, spec, d, cost_mult=COST_STRESS_MULT, delay_bars=0)
        st_2x = compute_return_stats(hourly_to_daily_returns(sim_2x["net_h"], d, start_h), sim_2x, start_h)

        sim_d1 = run_strategy_sim(w, spec, d, cost_mult=1.0, delay_bars=1)
        st_d1 = compute_return_stats(hourly_to_daily_returns(sim_d1["net_h"], d, start_h), sim_d1, start_h)

        vip_wire: Optional[Dict[str, Any]] = None
        if spec.execution_mode == "MAKER_ALO":
            sim_vip = run_strategy_sim(w, spec, d, cost_mult=1.0, delay_bars=0, maker_fee_bp=MAKER_VIP_FEE_BP)
            st_vip = compute_return_stats(hourly_to_daily_returns(sim_vip["net_h"], d, start_h), sim_vip, start_h)
            vip_wire = {
                "maker_fee_bp": _fd(MAKER_VIP_FEE_BP),
                "ann_sharpe": _fd(st_vip["ann_sharpe"]),
                "total_return": _fd(st_vip["total_return"]),
                "max_drawdown": _fd(st_vip["max_drawdown"]),
            }

        wf = compute_purged_walk_forward(sim_1x["net_h"], d, start_h)
        dsr_grid = compute_dsr(dr_1x, len(GRID_SPECS), grid_var_sr)
        dsr_firm = compute_dsr(dr_1x, int(REGISTRY_TRIALS) + len(GRID_SPECS), FIRM_VAR_SR_DAILY)
        ctrl = run_random_side_control(w, spec, d, st_1x["ann_sharpe"], start_h, seed=CONTROL_SEED + idx * 31)
        fam_proof = causality["per_family"][spec.family]

        checks = {
            "real_data": bool(real),
            "dev_sharpe_ge_bar": bool(st_1x["ann_sharpe"] >= BAR_DEV_SHARPE),
            "wf_oos_sharpe_ge_bar": bool(wf["stitched_oos_sharpe"] >= BAR_WF_OOS_SHARPE),
            "wf_positive_fold_ratio_ge_bar": bool(wf["positive_fold_ratio"] >= BAR_WF_POS_FOLD_RATIO),
            "positive_at_2x_cost": bool(st_2x["ann_sharpe"] > 0.0),
            "positive_at_delay_1bar": bool(st_d1["ann_sharpe"] > 0.0),
            "dsr_grid_ge_bar": bool(dsr_grid >= BAR_DSR_GRID_MIN),
            "grid_pbo_le_bar": bool(cscv["pbo"] <= BAR_PBO_MAX),
            "min_trades_met": bool(st_1x["trades"] >= BAR_MIN_TRADES),
            "beats_random_side_control": bool(ctrl["p_value"] <= BAR_CONTROL_P_MAX),
            "causal_proof_passed": bool(fam_proof["passed"]),
        }
        failed = [k for k, v in checks.items() if not v]
        passed_all = len(failed) == 0
        if not real:
            verdict = VERDICT_SYNTHETIC
        elif passed_all:
            verdict = VERDICT_PASS
            survivors += 1
        else:
            verdict = VERDICT_FAIL

        exec_diag: Dict[str, Any] = {
            "mode": spec.execution_mode,
            "fill_rate": _fd(sim_1x["fill_rate"]),
            "orders_attempted": int(sim_1x["orders_attempted"]),
            "orders_missed": int(sim_1x["orders_missed"]),
            "adverse_selection_filled_bp": _fd(sim_1x["adverse_sel_filled_bp"]),
            "adverse_selection_missed_bp": _fd(sim_1x["adverse_sel_missed_bp"]),
        }
        if vip_wire is not None:
            exec_diag["vip_0bp_sensitivity"] = vip_wire

        strategies_wire[sid] = {
            "strategy_id": sid,
            "family": spec.family,
            "title": spec.title,
            "horizon_h": int(spec.horizon_h),
            "aux_h": int(spec.aux_h),
            "execution_mode": spec.execution_mode,
            "metrics_1x": _wire_stats(st_1x),
            "stress": {
                "cost_2x": {
                    "ann_sharpe": _fd(st_2x["ann_sharpe"]),
                    "total_return": _fd(st_2x["total_return"]),
                    "max_drawdown": _fd(st_2x["max_drawdown"]),
                },
                "delay_1bar": {
                    "ann_sharpe": _fd(st_d1["ann_sharpe"]),
                    "total_return": _fd(st_d1["total_return"]),
                    "max_drawdown": _fd(st_d1["max_drawdown"]),
                },
            },
            "execution_diagnostics": exec_diag,
            "purged_walk_forward": {
                "n_folds": int(wf["n_folds"]),
                "purge_embargo_hours": int(wf["purge_embargo_hours"]),
                "stitched_oos_sharpe": _fd(wf["stitched_oos_sharpe"]),
                "median_fold_sharpe": _fd(wf["median_fold_sharpe"]),
                "worst_fold_sharpe": _fd(wf["worst_fold_sharpe"]),
                "positive_folds": int(wf["positive_folds"]),
                "positive_fold_ratio": _fd(wf["positive_fold_ratio"]),
                "folds": [
                    {
                        "fold": int(fl["fold"]),
                        "start_utc": fl["start_utc"],
                        "end_utc": fl["end_utc"],
                        "n_days": int(fl["n_days"]),
                        "ann_sharpe": _fd(fl["ann_sharpe"]),
                        "total_return": _fd(fl["total_return"]),
                    }
                    for fl in wf["folds"]
                ],
            },
            "dsr": {
                "grid_trials": len(GRID_SPECS),
                "dsr_grid": _fd(dsr_grid),
                "firm_registry_trials": int(REGISTRY_TRIALS) + len(GRID_SPECS),
                "dsr_firm_registry": _fd(dsr_firm),
            },
            "random_side_control": {
                "draws": int(ctrl["draws"]),
                "mean_sharpe": _fd(ctrl["mean_sharpe"]),
                "max_sharpe": _fd(ctrl["max_sharpe"]),
                "p_value": _fd(ctrl["p_value"]),
                "mean_le_zero": bool(ctrl["mean_le_zero"]),
            },
            "pass_bar": checks,
            "failed_checks": failed,
            "verdict": verdict,
        }

        summary_table.append({
            "strategy_id": sid,
            "family": spec.family,
            "execution_mode": spec.execution_mode,
            "ann_sharpe_1x": _fd(st_1x["ann_sharpe"]),
            "wf_oos_sharpe": _fd(wf["stitched_oos_sharpe"]),
            "sharpe_2x_cost": _fd(st_2x["ann_sharpe"]),
            "sharpe_delay_1bar": _fd(st_d1["ann_sharpe"]),
            "max_drawdown": _fd(st_1x["max_drawdown"]),
            "dsr_grid": _fd(dsr_grid),
            "dsr_firm_registry": _fd(dsr_firm),
            "fill_rate": _fd(sim_1x["fill_rate"]),
            "trades": int(st_1x["trades"]),
            "control_p_value": _fd(ctrl["p_value"]),
            "verdict": verdict,
        })

    doc: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "pillar_id": PILLAR_ID,
        "generated_at_ms": ts_ms,
        "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "data_origin": panel.origin,
        "evidence_grade": "REAL_DATA_PRE_HOLDOUT_PURGED_WF" if real else "SYNTHETIC_PLUMBING_ONLY",
        "grid_size": len(GRID_SPECS),
        "survivors_count": int(survivors),
        "overall_verdict": (
            VERDICT_SYNTHETIC if not real else (VERDICT_PASS if survivors > 0 else VERDICT_FAIL)
        ),
        "constitutional": {
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "promotion_claim": PROMOTION_CLAIM,
            "holdout_locked_from": HOLDOUT_FROM,
            "dev_end": "2024-12-31",
            "holdout_opened": False,
            "registry_trials": int(REGISTRY_TRIALS),
            "registry_files_modified": False,
        },
        "pre_registration": {
            "registered_before_first_run": True,
            "parameters_tuned_post_hoc": False,
            "families": list(FAMILIES),
            "grid_ids": list(GRID_IDS),
            "cost_model": {
                "taker_fee_bp": _fd(TAKER_FEE_BP),
                "maker_fee_bp": _fd(MAKER_FEE_BP),
                "maker_vip_fee_bp": _fd(MAKER_VIP_FEE_BP),
                "slip_top10_bp": _fd(SLIP_TOP10_BP),
                "slip_alt_bp": _fd(SLIP_ALT_BP),
                "maker_passive_offset_bp": _fd(MAKER_PASSIVE_OFFSET_BP),
                "maker_queue_clear_bp": _fd(MAKER_QUEUE_CLEAR_BP),
                "maker_adverse_sel_bp": _fd(MAKER_ADVERSE_SEL_BP),
                "cost_stress_mult": _fd(COST_STRESS_MULT),
                "baseline_funding_hourly": _fd(BASELINE_FUNDING_HOURLY, places=7),
            },
            "pass_bar": {
                "min_dev_sharpe": _fd(BAR_DEV_SHARPE),
                "min_wf_oos_sharpe": _fd(BAR_WF_OOS_SHARPE),
                "min_wf_positive_fold_ratio": _fd(BAR_WF_POS_FOLD_RATIO),
                "min_dsr_grid": _fd(BAR_DSR_GRID_MIN),
                "max_grid_pbo": _fd(BAR_PBO_MAX),
                "min_trades": int(BAR_MIN_TRADES),
                "max_control_p_value": _fd(BAR_CONTROL_P_MAX),
                "require_positive_2x_cost": True,
                "require_positive_delay_1bar": True,
                "require_causal_proof_and_leaky_control": True,
            },
        },
        "data_provenance": {
            "layout": panel.layout,
            "sources": list(panel.sources),
            "coins_count": len(panel.coins),
            "coins": list(panel.coins),
            "coins_with_real_funding": int(panel.coins_with_real_funding),
            "coins_with_hl_hourly_funding": int(panel.coins_with_hl_funding),
            "hourly_bars": int(panel.close.shape[0]),
            "eval_hourly_bars": int(panel.close.shape[0] - start_h),
            "eval_daily_bars": int(daily_matrix.shape[0]),
            "first_bar_utc": pd.Timestamp(panel.times[0]).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_bar_utc": pd.Timestamp(panel.times[-1]).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "eval_start_utc": pd.Timestamp(panel.times[start_h]).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "holdout_locked_from": HOLDOUT_FROM,
        },
        "grid_pbo_cscv": {
            "blocks": int(CSCV_BLOCKS),
            "embargo_days": int(CSCV_EMBARGO_DAYS),
            "splits": int(cscv["splits"]),
            "pbo": _fd(cscv["pbo"]),
            "median_oos_sharpe_of_is_winner": _fd(cscv["median_oos_sharpe_of_is_winner"]),
            "prob_negative_oos": _fd(cscv["prob_negative_oos"]),
        },
        "causality": causality,
        "summary_table": summary_table,
        "strategies": strategies_wire,
        "caveats": list(_CAVEATS),
    }
    _assert_viewer_safe(doc)
    clean = _to_json_clean(doc)
    clean["snapshot_sha256"] = compute_snapshot_sha256(clean)
    return clean


def verify_p02_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify schema, constitutional posture, zero raw floats, viewer safety and SHA-256 seal."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    if doc.get("pillar_id") != PILLAR_ID or doc.get("promotion_claim") != PROMOTION_CLAIM:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    if doc.get("execution_mode") != EXECUTION_MODE or doc.get("grid_size") != len(GRID_SPECS):
        return False
    if _contains_raw_float(doc):
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        _assert_viewer_safe(doc)
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def _safe_write_out(out_path: str, payload: Mapping[str, Any]) -> None:
    p = Path(out_path)
    parts_low = {part.lower() for part in p.parts}
    if ".." in p.parts or (parts_low & FORBIDDEN_OUT_TOKENS) or p.name.lower() in FORBIDDEN_OUT_TOKENS:
        raise P02LabInputError(f"Refused unsafe --out path: {out_path}")
    if p.is_symlink():
        raise P02LabInputError("Refused symlink --out target")
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    p.write_text(text, encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX P02 Pre-Registered 1h Intraday Grid Lab (Pure Lane A)")
    ap.add_argument("--data-dir", default=None, help="Optional local data/ directory override")
    ap.add_argument("--offline-only", action="store_true", help="Force deterministic synthetic offline fixture")
    ap.add_argument("--json", action="store_true", help="Emit sealed JSON snapshot to stdout")
    ap.add_argument("--out", default=None, help="Optional safe output JSON file path (e.g. state/p02_intraday_1h_grid.json)")
    args = ap.parse_args(argv)

    doc = build_p02_intraday_1h_grid_snapshot(data_dir=args.data_dir, offline_only=args.offline_only)
    if not verify_p02_snapshot(doc):
        raise SystemExit("ERROR: P02 snapshot failed self-verification")
    if args.out:
        _safe_write_out(args.out, doc)
    if args.json:
        print(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        prov = doc["data_provenance"]
        print(
            f"[P02 1h Grid Lab] origin={doc['data_origin']} coins={prov['coins_count']} "
            f"span={prov['first_bar_utc'][:10]}..{prov['last_bar_utc'][:10]} "
            f"survivors={doc['survivors_count']}/{doc['grid_size']} "
            f"pbo={doc['grid_pbo_cscv']['pbo']} verdict={doc['overall_verdict']}"
        )
        for row in doc["summary_table"]:
            print(
                f"  {row['strategy_id']:18s} {row['execution_mode']:9s} "
                f"SR={row['ann_sharpe_1x']:>9s} WF={row['wf_oos_sharpe']:>9s} "
                f"2x={row['sharpe_2x_cost']:>9s} +1b={row['sharpe_delay_1bar']:>9s} "
                f"DSR={row['dsr_grid']:>8s} fills={row['fill_rate']:>8s} "
                f"trades={row['trades']:5d} -> {row['verdict']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
