"""APEX Wave 45-B, Pillar P14 (Pure Lane A): Hyperliquid-Tradable Maker-Only (ALO) Residual Book.

Closes the P14 research gap identified by ``apex/estate_verticals_gap_auditor.py``:
  *"Restrict the universe to what is actually tradable on Hyperliquid and run one registered
   residual book with maker-only entries."*

Math spec (pre-declared BEFORE any real-data run; ZERO post-hoc parameter tuning)
---------------------------------------------------------------------------------
1. **Strict Hyperliquid-tradable universe & locked holdout (`>= 2025-01-01` NEVER OPENED):**
   * Reads Hyperliquid's own native daily OHLCV candles (``data/hl/d1/<COIN>.parquet``), daily USD
     volume (``data/hl/stats/daily_usd_volume_by_coin.parquet``), and daily funding
     (``data/hl/stats/funding_rate.parquet``, annualised ``sum_funding / 365.0``).
   * Single pre-holdout read choke point refuses forbidden/sealed path segments
     (``m1_oos``, ``y2026``, ``y2026_ext``, ``mainnet``, ``testnet``, ``.git``) and drops every row
     with timestamp ``> 2024-12-31 23:59:59`` BEFORE building the universe or any array.
   * Rejects spot indices (``@N``), HIP-3 builder dexes (``xyz:``), spot pairs (``/``), malformed
     symbols, and CEX-only names not listed on Hyperliquid. Every candle before a coin's first
     positive HL daily USD volume is masked (zero pre-launch backfilled bars).

2. **Causal rolling factor & PCA neutralization (strictly `<= t`):**
   * At each day ``t``, eligible universe ``U_t`` = top ``40`` most liquid HL core perps by
     trailing 30-day mean HL USD volume with at least ``60`` prior finite return bars (minimum
     ``12`` active coins required, else flat).
   * **Market-Beta model (`BETA`):** Rolling 60-day OLS beta to the core HL market benchmark
     (equal-weight BTC+ETH when present, else equal-weight ``U_t``), shrunk ``0.8 * beta + 0.2 * 1``
     and clamped to ``[0, 3]``.
   * **Rolling Statistical PCA (`PCA_K2`, `PCA_K3`):** Rolling 60-day standardized return window
     ``Z_win``, shrunk correlation matrix ``0.85 * Corr + 0.15 * I``, symmetric eigendecomposition
     ``eigh``, top ``K`` eigenvectors ``V_K``. Residuals are projected via ``I - V_K V_K^T`` and
     weights via orthogonal projection against ``[1, loadings]`` — strictly invariant to eigenvector
     sign flips and bit-deterministic across BLAS backends.

3. **Pre-declared 6-configuration residual book grid (`N_grid = 6`):**
   * ``P14_BETA_RES_MR_3D``: Market-Beta neutral 3-day cumulative residual mean-reversion (daily rebal).
   * ``P14_PCA2_RES_MR_3D``: PCA (K=2) neutral 3-day cumulative residual mean-reversion (daily rebal).
   * ``P14_PCA3_RES_MR_5D``: PCA (K=3) neutral 5-day cumulative residual mean-reversion (2d rebal).
   * ``P14_BETA_RES_MOM_20D``: Market-Beta neutral 20-day (skip 1) residual momentum (3d rebal).
   * ``P14_PCA2_RES_MOM_20D``: PCA (K=2) neutral 20-day (skip 1) residual momentum (3d rebal).
   * ``P14_COMBINED_RES_BOOK``: 50/50 risk-balanced book of ``P14_PCA2_RES_MR_3D`` +
     ``P14_PCA2_RES_MOM_20D`` (re-scaled to 1.0 gross).

4. **Realistic Maker-Only (ALO post-only) execution model (NO optimistic mid fills):**
   * Decision at day ``t`` close places an ALO passive limit for day ``t+1`` (or ``t+2`` in
     ``+1 bar`` delay stress):
       - Buy (``dw > 0``): ``L_buy = min(close[t], open[t+1]) * (1 - 2 bp)``
       - Sell (``dw < 0``): ``L_sell = max(close[t], open[t+1]) * (1 + 2 bp)``
   * **Strict crossing rule:** buy fills ONLY if ``low[t+1] < L_buy`` (strict ``<``); sell fills
     ONLY if ``high[t+1] > L_sell`` (strict ``>``). Penetration >= ``2 bp`` beyond ``L`` grants
     100 % fill; shallower strict cross grants 50 % partial queue fill; uncrossed grants **0 % fill**
     (order expires unfilled and position remains at ``w_prev``).
   * **Endogenous + explicit adverse selection:** Filled increments fill at ``L_fill`` and earn
     ``close[t+1] / L_fill - 1`` (endogenously capturing missed runaway moves and toxic fills),
     minus maker fee (``1.5 bp`` base HL maker as PRIMARY, AND ``0.0 bp`` VIP maker sensitivity
     reported separately) minus ``2.0 bp`` explicit post-fill adverse-selection penalty. Real HL
     daily funding accrues on all held legs (long pays positive rate, short receives).
   * **Taker reference comparison** (``4.5 bp`` fee + ``2/6 bp`` causal slippage) is reported side
     by side so Maker-ALO edge vs adverse-selection drag is transparent.

5. **Validation & honesty bars:**
   * Purged walk-forward (5 chronological folds, 5-day purge/embargo gap), DSR (both grid-only and
     firm-wide importing ``apex.trials.REGISTRY_TRIALS`` read-only), CSCV PBO (8 blocks, 70 splits),
     ``2x`` cost stress, ``+1 bar`` delay stress, 30-draw seeded random-side control, and
     ``prefix_sha256`` causal invariance proofs + deliberate leaky negative controls (full-sample
     OLS beta and full-sample PCA eigenvectors).
   * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``promotion_claim = "NONE"``.
   * Zero ``apex.live`` imports, zero network calls, zero raw floats, viewer-safe, SHA-256 sealed.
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
SCHEMA: str = "apex.p14_hl_maker_residual_book.v1"
WAVE: str = "45-B"
PILLAR_ID: str = "P14"

ORIGIN_REAL: str = "REAL_DATA_PRE_HOLDOUT"
ORIGIN_SYNTHETIC: str = "SYNTHETIC_FALLBACK"

STUDY_START: pd.Timestamp = pd.Timestamp("2023-06-13")
DEV_END: pd.Timestamp = pd.Timestamp("2024-12-31 23:59:59")
HOLDOUT_FROM: str = "2025-01-01"
# Every read is also checked against the sealed DATE windows (apex/holdout_guard.py). The development cut above sits before each
# window, so the check never fires on the registered design; a cut moved into a window raises instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "p14_hl_maker_residual_book"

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
# Pre-declared Hyperliquid maker/taker costs, factor params & pass bars
# ---------------------------------------------------------------------------
MAKER_FEE_BASE_BP: float = 1.5
MAKER_FEE_VIP_BP: float = 0.0
MAKER_ADVERSE_SEL_BP: float = 2.0
ALO_PASSIVE_OFFSET_BP: float = 2.0
ALO_QUEUE_CLEAR_BP: float = 2.0

TAKER_FEE_BP: float = 4.5
SLIP_TOP10_BP: float = 2.0
SLIP_ALT_BP: float = 6.0
COST_STRESS_MULT: float = 2.0
BASELINE_FUNDING_DAILY: float = 0.0003        # HL floor 0.00125%/h * 24 = 3 bp/day

FACTOR_WINDOW_D: int = 60
LIQ_WINDOW_D: int = 30
UNIVERSE_TOP_N: int = 40
TOP_SLIP_RANK: int = 10
MIN_ELIGIBLE_COINS: int = 12
PCA_SHRINKAGE: float = 0.15
BETA_SHRINKAGE: float = 0.20
COIN_WEIGHT_CAP: float = 0.12
GROSS_CAP: float = 1.0
MR_Z_ENTRY: float = 1.0
MOM_QUANTILE: float = 0.25

WF_FOLDS: int = 5
WF_PURGE_EMBARGO_D: int = 5
CSCV_BLOCKS: int = 8
CSCV_EMBARGO_D: int = 2
ANN_DAYS: float = 365.0
FIRM_VAR_SR_DAILY: float = (0.91 ** 2) / ANN_DAYS
EULER_GAMMA: float = 0.5772156649015329

CONTROL_DRAWS: int = 30
CONTROL_SEED: int = 451_401
PROOF_SEED: int = 451_409

MIN_PANEL_DAYS: int = 180
MIN_PANEL_COINS: int = 12

# Pre-declared pass bar (evaluated strictly on PRIMARY maker_base_1_5bp on real data)
BAR_DEV_SHARPE: float = 0.75
BAR_WF_OOS_SHARPE: float = 0.50
BAR_WF_POS_FOLD_RATIO: float = 0.60
BAR_DSR_GRID_MIN: float = 0.75
BAR_PBO_MAX: float = 0.50
BAR_MIN_TRADES: int = 30
BAR_CONTROL_P_MAX: float = 0.05

VERDICT_PASS: str = "PASS_PAPER_CANDIDATE"
VERDICT_FAIL: str = "FAIL_DEVELOPMENT_BAR"
VERDICT_SYNTHETIC: str = "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"

FAMILY_BETA_RES: str = "BETA_RESIDUAL"
FAMILY_PCA_RES: str = "PCA_RESIDUAL"
FAMILY_COMBINED: str = "COMBINED_BOOK"
PROOF_FAMILIES: Tuple[str, ...] = (FAMILY_BETA_RES, FAMILY_PCA_RES, FAMILY_COMBINED)


@dataclass(frozen=True)
class ResidualStrategySpec:
    strategy_id: str
    family: str
    title: str
    factor_model: str       # "BETA", "PCA2", "PCA3", "COMBINED"
    alpha_style: str        # "MR", "MOM", "COMBINED"
    lookback_d: int
    rebal_d: int


GRID_SPECS: Tuple[ResidualStrategySpec, ...] = (
    ResidualStrategySpec("P14_BETA_RES_MR_3D", FAMILY_BETA_RES, "Market-beta neutral 3d residual mean-reversion (ALO maker)", "BETA", "MR", 3, 1),
    ResidualStrategySpec("P14_PCA2_RES_MR_3D", FAMILY_PCA_RES, "PCA-2 neutral 3d residual mean-reversion (ALO maker)", "PCA2", "MR", 3, 1),
    ResidualStrategySpec("P14_PCA3_RES_MR_5D", FAMILY_PCA_RES, "PCA-3 neutral 5d residual mean-reversion (2d rebal, ALO maker)", "PCA3", "MR", 5, 2),
    ResidualStrategySpec("P14_BETA_RES_MOM_20D", FAMILY_BETA_RES, "Market-beta neutral 20d skip-1 residual momentum (3d rebal, ALO maker)", "BETA", "MOM", 20, 3),
    ResidualStrategySpec("P14_PCA2_RES_MOM_20D", FAMILY_PCA_RES, "PCA-2 neutral 20d skip-1 residual momentum (3d rebal, ALO maker)", "PCA2", "MOM", 20, 3),
    ResidualStrategySpec("P14_COMBINED_RES_BOOK", FAMILY_COMBINED, "50/50 PCA-2 residual MR + residual momentum book (ALO maker)", "COMBINED", "COMBINED", 0, 1),
)
GRID_IDS: Tuple[str, ...] = tuple(s.strategy_id for s in GRID_SPECS)

# Curated HL core perp fallback for synthetic offline fixtures + deliberate non-HL screen decoys
HL_CORE_REFERENCE: Tuple[str, ...] = (
    "BTC", "ETH", "SOL", "AVAX", "ARB", "OP", "SUI", "DOGE", "LINK", "AAVE",
    "UNI", "LDO", "ADA", "DOT", "LTC", "BCH", "ATOM", "NEAR", "INJ", "APT",
    "SEI", "TIA", "WIF", "kPEPE",
)
UNIVERSE_SCREEN_DECOYS: Tuple[str, ...] = (
    "1INCH", "ANKR", "BAND", "xyz:AAPL", "@107", "BTC/USDC",
)

_BUILDER_RE = re.compile(r"^[a-z][a-z0-9]{1,9}:[A-Za-z0-9]")
_COIN_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")


class P14LabInputError(ValueError):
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
        raise P14LabInputError("Non-finite Decimal in snapshot")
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
        raise P14LabInputError("Viewer safety violation: external URL in snapshot")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise P14LabInputError("Viewer safety violation: 0x address or hex64 literal in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise P14LabInputError("Viewer safety violation: credential pattern in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise P14LabInputError("Viewer safety violation: OS host path in snapshot")


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return int(time.time() * 1000)
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise P14LabInputError("now_ms must be a non-negative integer")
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
# Hyperliquid-tradable core-perp universe screen
# ---------------------------------------------------------------------------
def classify_hl_symbol(token: Any, hl_universe: Sequence[str] | frozenset[str] | set[str]) -> Tuple[Optional[str], str]:
    """Return ``(canonical_coin, reason_code)``. Strictly accepts core HL perps only."""
    if not isinstance(token, str) or not token.strip():
        return None, "MALFORMED_SYMBOL"
    raw = token.strip()
    if raw.startswith("@") or "@" in raw:
        return None, "SPOT_INDEX_NOT_CORE_PERP"
    if _BUILDER_RE.match(raw) or ":" in raw:
        return None, "BUILDER_DEX_NOT_CORE_PERP"
    if "/" in raw:
        return None, "SPOT_PAIR_NOT_CORE_PERP"
    if not _COIN_RE.match(raw):
        return None, "MALFORMED_SYMBOL"
    uni = hl_universe if isinstance(hl_universe, (set, frozenset)) else frozenset(hl_universe)
    if raw in uni:
        return raw, "ACCEPTED_HL_CORE_PERP"
    if raw.upper() in uni:
        return raw.upper(), "ACCEPTED_HL_CORE_PERP"
    if ("k" + raw.upper()) in uni:
        return "k" + raw.upper(), "ACCEPTED_HL_CORE_PERP"
    return None, "NOT_IN_HL_PERP_UNIVERSE"


def screen_hl_universe(candidates: Sequence[Any], hl_universe: Sequence[str] | frozenset[str] | set[str]) -> Dict[str, Any]:
    """Deterministically screen candidate symbols strictly against the Hyperliquid perp universe."""
    accepted: List[str] = []
    rejected: List[Dict[str, str]] = []
    seen = set()
    for cand in candidates:
        coin, reason = classify_hl_symbol(cand, hl_universe)
        if coin is None:
            rejected.append({"symbol": str(cand)[:40], "reason": reason})
        elif coin not in seen:
            seen.add(coin)
            accepted.append(coin)
    return {
        "accepted": sorted(accepted),
        "accepted_count": len(accepted),
        "rejected": rejected,
        "rejected_count": len(rejected),
    }


# ---------------------------------------------------------------------------
# Panel structure, validation & strictly pre-holdout HL data loader
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HLDailyPanel:
    """Hyperliquid-native daily OHLCV + USD volume + funding panel, strictly <= 2024-12-31."""

    origin: str
    dates: pd.DatetimeIndex
    coins: Tuple[str, ...]
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    usd_vol: np.ndarray
    funding: np.ndarray            # daily funding fraction (long pays positive rate); NaN unknown
    sources: Tuple[str, ...]
    hl_universe_count: int
    rejected_non_core_files: int


def validate_hl_panel(panel: HLDailyPanel) -> None:
    if not isinstance(panel, HLDailyPanel):
        raise P14LabInputError("panel must be an HLDailyPanel")
    c = np.asarray(panel.close)
    if c.ndim != 2 or c.shape[0] < MIN_PANEL_DAYS or c.shape[1] < MIN_PANEL_COINS:
        raise P14LabInputError(f"panel shape {c.shape} below minimum ({MIN_PANEL_DAYS}, {MIN_PANEL_COINS})")
    t_len, n = c.shape
    if len(panel.coins) != n or len(set(panel.coins)) != n or len(panel.dates) != t_len:
        raise P14LabInputError("panel coins/dates do not match array shape")
    for name in ("open", "high", "low", "close", "usd_vol", "funding"):
        arr = np.asarray(getattr(panel, name))
        if arr.shape != (t_len, n):
            raise P14LabInputError(f"panel.{name}: shape mismatch")
        if np.any(np.isinf(arr)):
            raise P14LabInputError(f"panel.{name}: contains Inf (fail closed)")
    for name in ("open", "high", "low", "close"):
        arr = np.asarray(getattr(panel, name))
        if np.any(arr[np.isfinite(arr)] <= 0.0):
            raise P14LabInputError(f"panel.{name}: non-positive price (fail closed)")
    if np.any(panel.usd_vol[np.isfinite(panel.usd_vol)] < 0.0):
        raise P14LabInputError("panel.usd_vol: negative volume (fail closed)")
    if t_len > 1:
        steps = np.diff(panel.dates.values.astype("datetime64[D]").astype(np.int64))
        if not np.all(steps == 1):
            raise P14LabInputError("panel dates must be consecutive UTC daily bars")
    if pd.Timestamp(panel.dates[-1]) > DEV_END:
        raise P14LabInputError("panel extends past DEV_END (locked holdout refused)")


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
        raise P14LabInputError(f"Refused sealed/forbidden path component: {sorted(hit)}")


def resolve_p14_data_dir(data_dir: Any = None, *, offline_only: bool = False) -> Optional[Path]:
    """Worktree-safe local data/ discovery. Explicit missing dir degrades offline (never falls back)."""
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
                raise P14LabInputError(f"Refused sealed/forbidden sub-path: {seg}")
    path = base.joinpath(*rel)
    _assert_allowed_path(path)
    return path


def _read_parquet_pre_holdout(
    base: Path,
    rel: Sequence[str],
    *,
    columns: Optional[Sequence[str]] = None,
    time_col: Optional[str] = None,
) -> Optional[pd.DataFrame]:
    """Single parquet read choke point: refuses sealed parts and drops every row > DEV_END immediately."""
    path = _safe_join(base, rel)
    try:
        if not path.is_file() or path.is_symlink():
            return None
    except OSError:
        return None
    df = pd.read_parquet(path, columns=list(columns) if columns is not None else None)
    if time_col is not None:
        if time_col not in df.columns:
            return None
        t = pd.to_datetime(df[time_col], errors="coerce")
        if getattr(t.dt, "tz", None) is not None:
            t = t.dt.tz_convert("UTC").dt.tz_localize(None)
        keep = t.notna() & (t >= STUDY_START) & (t <= DEV_END)
        out = df.loc[keep].copy()
        out[time_col] = t.loc[keep]
        return HG.guard_read(out, HOLDOUT_GUARD_PURPOSE, path, root=base, index=out[time_col])
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    if df.index.tz is not None:
        df.index = df.index.tz_convert("UTC").tz_localize(None)
    df = df.sort_index()
    df = df.loc[(df.index >= STUDY_START) & (df.index <= DEV_END)]
    df = df.loc[~df.index.duplicated(keep="last")]
    return HG.guard_read(df, HOLDOUT_GUARD_PURPOSE, path, root=base)


def load_real_hl_panel(base: Optional[Path]) -> Optional[HLDailyPanel]:
    """Load strictly pre-holdout Hyperliquid-native daily OHLCV, volume & funding panel."""
    if base is None:
        return None
    d1_dir = base / "hl" / "d1"
    try:
        if not d1_dir.is_dir() or d1_dir.is_symlink():
            return None
        raw_files = sorted(
            e.name for e in os.scandir(d1_dir)
            if e.is_file(follow_symlinks=False) and e.name.endswith(".parquet")
        )
    except OSError:
        return None

    # Screen filenames strictly to core HL perps (reject @N spot indices, builder dexes, pairs)
    core_files: List[Tuple[str, str]] = []
    rejected_non_core = 0
    for fn in raw_files:
        stem = fn[:-len(".parquet")]
        if "@" in stem or ":" in stem or "/" in stem or not _COIN_RE.match(stem):
            rejected_non_core += 1
            continue
        core_files.append((stem, fn))

    if len(core_files) < MIN_PANEL_COINS:
        return None

    sources: List[str] = ["data/hl/d1"]

    # Load HL native daily USD volume and funding stats strictly <= DEV_END (when present)
    vol_df = _read_parquet_pre_holdout(
        base, ("hl", "stats", "daily_usd_volume_by_coin.parquet"),
        columns=("time", "coin", "daily_usd_volume"), time_col="time",
    )
    fund_df = _read_parquet_pre_holdout(
        base, ("hl", "stats", "funding_rate.parquet"),
        columns=("time", "coin", "sum_funding"), time_col="time",
    )
    vol_piv: Optional[pd.DataFrame] = None
    fund_piv: Optional[pd.DataFrame] = None
    if vol_df is not None and len(vol_df):
        vol_df = vol_df[~vol_df["coin"].astype(str).str.contains("[@:/]", regex=True)]
        vol_piv = vol_df.pivot_table(index="time", columns="coin", values="daily_usd_volume", aggfunc="last").sort_index()
        sources.append("data/hl/stats/daily_usd_volume_by_coin")
    if fund_df is not None and len(fund_df):
        fund_df = fund_df[~fund_df["coin"].astype(str).str.contains("[@:/]", regex=True)]
        # HL bulk stats sum_funding is annualised; divide by 365 for daily funding fraction
        fund_piv = (
            fund_df.pivot_table(index="time", columns="coin", values="sum_funding", aggfunc="last").sort_index() / ANN_DAYS
        )
        sources.append("data/hl/stats/funding_rate")

    loaded: Dict[str, pd.DataFrame] = {}
    for coin, fn in core_files:
        df = _read_parquet_pre_holdout(base, ("hl", "d1", fn))
        if df is None or len(df) < FACTOR_WINDOW_D + 10:
            continue
        # Support both HL short columns (o,h,l,c,v) and standard OHLCV column names
        cmap = {}
        for short, full in (("o", "open"), ("h", "high"), ("l", "low"), ("c", "close"), ("v", "volume")):
            if short in df.columns:
                cmap[full] = short
            elif full in df.columns:
                cmap[full] = full
        if not {"open", "high", "low", "close", "volume"} <= set(cmap):
            continue
        frame = pd.DataFrame(
            {k: df[v].astype(np.float64) for k, v in cmap.items()},
            index=df.index.normalize(),
        )
        frame = frame.loc[~frame.index.duplicated(keep="last")].sort_index()
        for col in ("open", "high", "low", "close", "volume"):
            if np.any(np.isinf(frame[col].to_numpy(dtype=np.float64))):
                raise P14LabInputError(f"hl/d1 {coin}.{col}: contains Inf")
        # Require positive volume in pre-holdout (drops 2025-only coins / unlaunched stubs!)
        if vol_piv is not None:
            if coin not in vol_piv.columns:
                continue
            v_ser = vol_piv[coin].reindex(frame.index).fillna(0.0)
            if int((v_ser > 0.0).sum()) < FACTOR_WINDOW_D + 10:
                continue
        else:
            if int((frame["volume"].fillna(0.0) > 0.0).sum()) < FACTOR_WINDOW_D + 10:
                continue
        loaded[coin] = frame

    if len(loaded) < MIN_PANEL_COINS:
        return None

    coins = tuple(sorted(loaded))
    start = max(STUDY_START, min(df.index[0] for df in loaded.values())).normalize()
    end = min(max(df.index[-1] for df in loaded.values()), DEV_END).normalize()
    dates = pd.date_range(start, end, freq="D")
    t_len, n = len(dates), len(coins)
    if t_len < MIN_PANEL_DAYS:
        return None

    o = np.full((t_len, n), np.nan, dtype=np.float64)
    h = np.full((t_len, n), np.nan, dtype=np.float64)
    l = np.full((t_len, n), np.nan, dtype=np.float64)
    c = np.full((t_len, n), np.nan, dtype=np.float64)
    uvol = np.full((t_len, n), np.nan, dtype=np.float64)
    fund = np.full((t_len, n), np.nan, dtype=np.float64)

    for j, coin in enumerate(coins):
        fr = loaded[coin].reindex(dates)
        o[:, j] = fr["open"].to_numpy(dtype=np.float64)
        h[:, j] = fr["high"].to_numpy(dtype=np.float64)
        l[:, j] = fr["low"].to_numpy(dtype=np.float64)
        c[:, j] = fr["close"].to_numpy(dtype=np.float64)
        if vol_piv is not None and coin in vol_piv.columns:
            v_arr = vol_piv[coin].reindex(dates).to_numpy(dtype=np.float64)
        else:
            v_arr = (fr["volume"] * fr["close"]).to_numpy(dtype=np.float64)
        if np.any(np.isinf(v_arr)):
            raise P14LabInputError(f"hl volume {coin}: contains Inf")
        uvol[:, j] = np.where(np.isfinite(v_arr) & (v_arr >= 0.0), v_arr, np.nan)
        # Mask any pre-HL backfilled candle before first positive HL daily USD volume
        started = np.maximum.accumulate(np.where(np.isfinite(uvol[:, j]) & (uvol[:, j] > 0.0), 1, 0)) > 0
        for arr in (o, h, l, c, uvol):
            arr[~started, j] = np.nan

        if fund_piv is not None and coin in fund_piv.columns:
            f_arr = fund_piv[coin].reindex(dates).to_numpy(dtype=np.float64)
            if np.any(np.isinf(f_arr)):
                raise P14LabInputError(f"hl funding {coin}: contains Inf")
            fund[:, j] = f_arr

    # Fail-closed masking of invalid OHLC rows
    bad_px = (
        (np.isfinite(o) & (o <= 0.0))
        | (np.isfinite(h) & (h <= 0.0))
        | (np.isfinite(l) & (l <= 0.0))
        | (np.isfinite(c) & (c <= 0.0))
        | (np.isfinite(h) & np.isfinite(l) & (h < l))
    )
    for arr in (o, h, l, c):
        arr[bad_px] = np.nan

    panel = HLDailyPanel(
        origin=ORIGIN_REAL,
        dates=dates,
        coins=coins,
        open=o,
        high=h,
        low=l,
        close=c,
        usd_vol=uvol,
        funding=fund,
        sources=tuple(sources),
        hl_universe_count=len(coins),
        rejected_non_core_files=int(rejected_non_core),
    )
    validate_hl_panel(panel)
    return panel


def synthetic_hl_panel(seed: int = 4514, n_days: int = 420) -> HLDailyPanel:
    """Deterministic offline HL-tradable daily panel (plumbing/CI only; NEVER real evidence)."""
    rng = np.random.default_rng(seed)
    end = pd.Timestamp("2024-12-31")
    start = end - pd.Timedelta(days=n_days - 1)
    dates = pd.date_range(start, end, freq="D")
    coins = HL_CORE_REFERENCE[:20]
    t_len, n = len(dates), len(coins)

    # 2-factor synthetic return process + mean-reverting idiosyncratic residual
    f1 = rng.normal(0.0008, 0.025, size=t_len)
    f2 = rng.normal(0.0, 0.015, size=t_len)
    b1 = rng.uniform(0.75, 1.35, size=n)
    b2 = rng.normal(0.0, 0.65, size=n)
    b1[0], b1[1] = 1.0, 1.05
    b2[0], b2[1] = 0.0, 0.1

    eps = np.zeros((t_len, n), dtype=np.float64)
    for t in range(1, t_len):
        eps[t] = -0.08 * eps[t - 1] + rng.normal(0.0, 0.020, size=n)
    ret = f1[:, None] * b1[None, :] + f2[:, None] * b2[None, :] + eps
    close = 50.0 * np.exp(np.cumsum(ret, axis=0))
    open_px = np.vstack([close[:1], close[:-1]]) * np.exp(rng.normal(0.0, 0.0005, size=(t_len, n)))
    up_w = np.abs(rng.normal(0.018, 0.010, size=(t_len, n)))
    dn_w = np.abs(rng.normal(0.018, 0.010, size=(t_len, n)))
    high = np.maximum(open_px, close) * (1.0 + up_w)
    low = np.minimum(open_px, close) * np.maximum(1.0 - dn_w, 0.5)
    base_v = np.exp(rng.normal(math.log(6.0e7), 0.9, size=n))
    base_v[0], base_v[1] = 5.0e8, 3.0e8
    usd_vol = base_v[None, :] * np.exp(rng.normal(0.0, 0.35, size=(t_len, n)))
    funding = np.clip(BASELINE_FUNDING_DAILY + 0.015 * ret + rng.normal(0.0, 0.00025, size=(t_len, n)), -0.003, 0.005)

    panel = HLDailyPanel(
        origin=ORIGIN_SYNTHETIC,
        dates=dates,
        coins=coins,
        open=open_px,
        high=high,
        low=low,
        close=close,
        usd_vol=usd_vol,
        funding=funding,
        sources=("synthetic_hl_daily_fixture",),
        hl_universe_count=n,
        rejected_non_core_files=0,
    )
    validate_hl_panel(panel)
    return panel


# ---------------------------------------------------------------------------
# Causal factor neutralization, residual alpha & deliberate leaky controls
# ---------------------------------------------------------------------------
class HLDailyDerived:
    """Causal daily returns, liquidity ranks, and funding arrays (row t uses only rows <= t)."""

    def __init__(self, panel: HLDailyPanel) -> None:
        self.p = panel
        t_len, n = panel.close.shape
        self.fin_ohlc = (
            np.isfinite(panel.open) & np.isfinite(panel.high) & np.isfinite(panel.low) & np.isfinite(panel.close)
        )
        ret = np.full((t_len, n), np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret[1:] = panel.close[1:] / panel.close[:-1] - 1.0
        ret[~np.isfinite(ret)] = np.nan
        self.ret_cc = ret

        ret_oc = np.full((t_len, n), np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_oc[:] = panel.close / panel.open - 1.0
        ret_oc[~np.isfinite(ret_oc)] = np.nan
        self.ret_oc = ret_oc

        # Causal 30d mean HL USD volume & causal top-10 slippage schedule
        adv = pd.DataFrame(panel.usd_vol).rolling(LIQ_WINDOW_D, min_periods=10).mean().to_numpy(dtype=np.float64)
        self.adv30 = adv
        score = np.where(np.isfinite(adv) & self.fin_ohlc, adv, -np.inf)
        k_slip = min(TOP_SLIP_RANK, n)
        top_slip_idx = np.argpartition(-score, kth=k_slip - 1, axis=1)[:, :k_slip]
        top_slip = np.zeros((t_len, n), dtype=bool)
        rows = np.arange(t_len)[:, None]
        top_slip[rows, top_slip_idx] = score[rows, top_slip_idx] > -np.inf
        self.slip_bp = np.where(top_slip, SLIP_TOP10_BP, SLIP_ALT_BP)

        self.funding_eff = np.where(np.isfinite(panel.funding), panel.funding, BASELINE_FUNDING_DAILY)
        self.btc_idx = panel.coins.index("BTC") if "BTC" in panel.coins else None
        self.eth_idx = panel.coins.index("ETH") if "ETH" in panel.coins else None


def _neutralize_and_scale(raw_w: np.ndarray, loadings: np.ndarray) -> np.ndarray:
    """Project ``raw_w`` orthogonal to ``[1, loadings]`` subject to coin cap and gross cap.

    Projection uses ``C (C^T C)^+ C^T`` (invariant to eigenvector sign flips) with alternating
    box/subspace projection followed by uniform scaling so BOTH exact dollar/factor neutrality
    (``|C^T w| < 1e-12``) AND ``|w_i| <= COIN_WEIGHT_CAP`` AND ``sum(|w|) <= GROSS_CAP`` hold.
    """
    m = len(raw_w)
    if m < 4 or float(np.sum(np.abs(raw_w))) <= 1e-12:
        return np.zeros(m, dtype=np.float64)
    ones = np.ones((m, 1), dtype=np.float64)
    c_mat = np.hstack([ones, loadings]) if loadings.ndim == 2 and loadings.shape[1] > 0 else ones
    pinv_ct = np.linalg.pinv(c_mat)

    def _project(v: np.ndarray) -> np.ndarray:
        return v - c_mat @ (pinv_ct @ v)

    w = _project(raw_w)
    gross = float(np.sum(np.abs(w)))
    if gross <= 1e-12:
        return np.zeros(m, dtype=np.float64)
    w = w * (GROSS_CAP / gross)

    for _ in range(16):
        if float(np.max(np.abs(w))) <= COIN_WEIGHT_CAP + 1e-12:
            break
        w = np.clip(w, -COIN_WEIGHT_CAP, COIN_WEIGHT_CAP)
        w = _project(w)
        g = float(np.sum(np.abs(w)))
        if g <= 1e-12:
            return np.zeros(m, dtype=np.float64)
        w = w * min(1.0, GROSS_CAP / g)

    # Final uniform scale preserves exact subspace neutrality while guaranteeing both caps
    g_final = float(np.sum(np.abs(w)))
    max_abs = float(np.max(np.abs(w)))
    if g_final <= 1e-12 or max_abs <= 1e-12:
        return np.zeros(m, dtype=np.float64)
    scale = min(GROSS_CAP / g_final, COIN_WEIGHT_CAP / max_abs)
    return w * scale


def _eligible_universe_at(d: HLDailyDerived, t: int, window: int = FACTOR_WINDOW_D) -> np.ndarray:
    """Indices of up to ``UNIVERSE_TOP_N`` liquid HL coins with complete finite returns over ``[t-window+1..t]``."""
    if t < window:
        return np.zeros(0, dtype=np.int64)
    r_win = d.ret_cc[t - window + 1: t + 1]
    ok = d.fin_ohlc[t] & np.all(np.isfinite(r_win), axis=0) & np.isfinite(d.adv30[t]) & (d.adv30[t] > 0.0)
    cand = np.flatnonzero(ok)
    if len(cand) < MIN_ELIGIBLE_COINS:
        return np.zeros(0, dtype=np.int64)
    if len(cand) > UNIVERSE_TOP_N:
        # Sort deterministically by (-adv30, coin_index)
        order = np.lexsort((cand, -d.adv30[t, cand]))
        cand = np.sort(cand[order[:UNIVERSE_TOP_N]])
    return cand


def _extract_beta_residuals(r_win: np.ndarray, cols: np.ndarray, d: HLDailyDerived, *, full_betas: Optional[np.ndarray] = None) -> Tuple[np.ndarray, np.ndarray]:
    """Return ``(E_std_win, loadings_col)`` for the Market-Beta model."""
    w_len, m = r_win.shape
    btc_pos = int(np.where(cols == d.btc_idx)[0][0]) if (d.btc_idx is not None and d.btc_idx in cols) else -1
    eth_pos = int(np.where(cols == d.eth_idx)[0][0]) if (d.eth_idx is not None and d.eth_idx in cols) else -1
    if btc_pos >= 0 and eth_pos >= 0:
        mkt = 0.5 * (r_win[:, btc_pos] + r_win[:, eth_pos])
    elif btc_pos >= 0:
        mkt = r_win[:, btc_pos]
    else:
        mkt = np.mean(r_win, axis=1)

    if full_betas is not None:
        betas = full_betas[cols].copy()
    else:
        mc = mkt - float(np.mean(mkt))
        var_m = float(np.dot(mc, mc))
        if var_m > 1e-12:
            rc = r_win - np.mean(r_win, axis=0, keepdims=True)
            beta_ols = (mc @ rc) / var_m
        else:
            beta_ols = np.ones(m, dtype=np.float64)
        betas = np.clip((1.0 - BETA_SHRINKAGE) * beta_ols + BETA_SHRINKAGE * 1.0, 0.0, 3.0)

    eps = r_win - mkt[:, None] * betas[None, :]
    eps_mu = np.mean(eps, axis=0, keepdims=True)
    eps_sd = np.std(eps, axis=0, ddof=1, keepdims=True)
    e_std = np.where(eps_sd > 1e-8, (eps - eps_mu) / np.maximum(eps_sd, 1e-8), 0.0)
    return e_std, betas[:, None]


def _extract_pca_residuals(
    r_win: np.ndarray,
    k_factors: int,
    *,
    full_v: Optional[np.ndarray] = None,
    cols: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """Return ``(E_std_win, V_K)`` using sign-flip-invariant orthogonal projection ``I - V_K V_K^T``."""
    w_len, m = r_win.shape
    mu = np.mean(r_win, axis=0, keepdims=True)
    sd = np.std(r_win, axis=0, ddof=1, keepdims=True)
    z = np.where(sd > 1e-8, (r_win - mu) / np.maximum(sd, 1e-8), 0.0)

    k = min(k_factors, max(1, m - 4))
    if full_v is not None and cols is not None:
        vk = full_v[cols, :k]
        # Orthonormalize slice for clean projection
        q, _ = np.linalg.qr(vk)
        vk = q[:, :k]
    else:
        corr = (z.T @ z) / max(w_len - 1, 1)
        corr = 0.5 * (corr + corr.T)
        shrunk = (1.0 - PCA_SHRINKAGE) * corr + PCA_SHRINKAGE * np.eye(m, dtype=np.float64)
        _, evecs = np.linalg.eigh(shrunk)
        vk = evecs[:, -k:]

    p_orth = np.eye(m, dtype=np.float64) - vk @ vk.T
    e_win = z @ p_orth
    return e_win, vk


def _signal_from_residuals(e_win: np.ndarray, loadings: np.ndarray, spec: ResidualStrategySpec) -> np.ndarray:
    """Compute factor- and dollar-neutral weights on day ``t`` from residual window ``e_win``."""
    m = e_win.shape[1]
    if spec.alpha_style == "MR":
        L = spec.lookback_d
        cum = np.sum(e_win[-L:, :], axis=0) / math.sqrt(L)
        raw_score = -cum
        sd = float(np.std(raw_score, ddof=1)) if m > 1 else 0.0
        if sd <= 1e-8:
            return np.zeros(m, dtype=np.float64)
        z = (raw_score - float(np.mean(raw_score))) / sd
        active = np.where(np.abs(z) >= MR_Z_ENTRY, z, 0.0)
        if int(np.sum(active > 0.0)) < 2 or int(np.sum(active < 0.0)) < 2:
            return np.zeros(m, dtype=np.float64)
        return _neutralize_and_scale(active, loadings)

    if spec.alpha_style == "MOM":
        L = spec.lookback_d
        # Skip the most recent 1 day to avoid 1-day microstructure reversal
        sub = e_win[-(L + 1): -1, :]
        mu = np.mean(sub, axis=0)
        sd = np.std(sub, axis=0, ddof=1)
        score = np.where(sd > 1e-8, mu / np.maximum(sd, 1e-8), 0.0)
        q_hi = float(np.quantile(score, 1.0 - MOM_QUANTILE))
        q_lo = float(np.quantile(score, MOM_QUANTILE))
        raw = np.where(score >= q_hi, 1.0, np.where(score <= q_lo, -1.0, 0.0))
        if int(np.sum(raw > 0.0)) < 2 or int(np.sum(raw < 0.0)) < 2:
            return np.zeros(m, dtype=np.float64)
        return _neutralize_and_scale(raw, loadings)

    raise P14LabInputError(f"Unsupported alpha style: {spec.alpha_style}")


def _full_sample_leaky_factors(d: HLDailyDerived) -> Tuple[np.ndarray, np.ndarray]:
    """DELIBERATELY LEAKY full-sample OLS betas & PCA eigenvectors (negative control ONLY)."""
    r0 = np.nan_to_num(d.ret_cc, nan=0.0)
    t_len, n = r0.shape
    if d.btc_idx is not None and d.eth_idx is not None:
        mkt = 0.5 * (r0[:, d.btc_idx] + r0[:, d.eth_idx])
    elif d.btc_idx is not None:
        mkt = r0[:, d.btc_idx]
    else:
        mkt = np.mean(r0, axis=1)
    mc = mkt - float(np.mean(mkt))
    vm = float(np.dot(mc, mc))
    rc = r0 - np.mean(r0, axis=0, keepdims=True)
    betas = np.clip((mc @ rc) / max(vm, 1e-12), 0.0, 3.0) if vm > 1e-12 else np.ones(n)

    sd = np.std(r0, axis=0, ddof=1, keepdims=True)
    z = np.where(sd > 1e-8, rc / np.maximum(sd, 1e-8), 0.0)
    corr = (z.T @ z) / max(t_len - 1, 1)
    corr = 0.5 * (corr + corr.T)
    shrunk = (1.0 - PCA_SHRINKAGE) * corr + PCA_SHRINKAGE * np.eye(n, dtype=np.float64)
    _, evecs = np.linalg.eigh(shrunk)
    v_top = evecs[:, -3:]
    return betas, v_top


def build_all_residual_weights(d: HLDailyDerived, *, leaky: bool = False) -> Dict[str, np.ndarray]:
    """Compute target weights for all 6 pre-registered P14 residual books in a single causal pass."""
    t_len, n = d.p.close.shape
    weights: Dict[str, np.ndarray] = {sid: np.zeros((t_len, n), dtype=np.float64) for sid in GRID_IDS}
    cur: Dict[str, np.ndarray] = {sid: np.zeros(n, dtype=np.float64) for sid in GRID_IDS}

    full_betas: Optional[np.ndarray] = None
    full_v: Optional[np.ndarray] = None
    if leaky:
        full_betas, full_v = _full_sample_leaky_factors(d)

    base_specs = [s for s in GRID_SPECS if s.factor_model != "COMBINED"]

    for t in range(FACTOR_WINDOW_D, t_len):
        cols = _eligible_universe_at(d, t, FACTOR_WINDOW_D)
        if len(cols) < MIN_ELIGIBLE_COINS:
            for sid in GRID_IDS:
                cur[sid] = np.zeros(n, dtype=np.float64)
                weights[sid][t] = cur[sid]
            continue

        r_win = d.ret_cc[t - FACTOR_WINDOW_D + 1: t + 1][:, cols]
        e_beta, load_beta = _extract_beta_residuals(r_win, cols, d, full_betas=full_betas)
        e_pca2, load_pca2 = _extract_pca_residuals(r_win, 2, full_v=full_v, cols=cols)
        e_pca3, load_pca3 = _extract_pca_residuals(r_win, 3, full_v=full_v, cols=cols)

        model_map = {
            "BETA": (e_beta, load_beta),
            "PCA2": (e_pca2, load_pca2),
            "PCA3": (e_pca3, load_pca3),
        }

        for spec in base_specs:
            sid = spec.strategy_id
            if (t - FACTOR_WINDOW_D) % spec.rebal_d == 0:
                ew, ld = model_map[spec.factor_model]
                sub_w = _signal_from_residuals(ew, ld, spec)
                full_w = np.zeros(n, dtype=np.float64)
                full_w[cols] = sub_w
                cur[sid] = full_w
            else:
                # Hold between rebalance days, zeroing any coin whose OHLC went missing
                cur[sid] = np.where(d.fin_ohlc[t], cur[sid], 0.0)
            weights[sid][t] = cur[sid]

        # P14_COMBINED_RES_BOOK = 50/50 PCA2_RES_MR_3D + PCA2_RES_MOM_20D uniformly scaled (preserves neutrality)
        comb = 0.5 * weights["P14_PCA2_RES_MR_3D"][t] + 0.5 * weights["P14_PCA2_RES_MOM_20D"][t]
        g_comb = float(np.sum(np.abs(comb)))
        max_comb = float(np.max(np.abs(comb)))
        if g_comb > 1e-12 and max_comb > 1e-12:
            comb = comb * min(GROSS_CAP / g_comb, COIN_WEIGHT_CAP / max_comb)
        weights["P14_COMBINED_RES_BOOK"][t] = comb

    return weights


# ---------------------------------------------------------------------------
# Realistic ALO Post-Only Maker Execution Engine & Taker Reference Engine
# ---------------------------------------------------------------------------
def simulate_alo_maker_bar(
    dw: float,
    prev_close: float,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    *,
    passive_offset_bp: float = ALO_PASSIVE_OFFSET_BP,
    queue_clear_bp: float = ALO_QUEUE_CLEAR_BP,
    maker_fee_bp: float = MAKER_FEE_BASE_BP,
    adverse_sel_bp: float = MAKER_ADVERSE_SEL_BP,
    cost_mult: float = 1.0,
) -> Dict[str, float]:
    """Single-bar ALO post-only fill evaluation (pure function; directly unit-testable).

    Returns ``{filled_dw, fill_frac, limit_price, entry_bar_pnl, fee_and_adverse_cost}``.
    Strict crossing only: uncrossed limit (including exact touch) yields ``fill_frac == 0.0``.
    """
    if abs(dw) <= 1e-12:
        return {"filled_dw": 0.0, "fill_frac": 0.0, "limit_price": bar_open, "entry_bar_pnl": 0.0, "fee_and_adverse_cost": 0.0}
    if not all(math.isfinite(x) and x > 0.0 for x in (prev_close, bar_open, bar_high, bar_low, bar_close)):
        return {"filled_dw": 0.0, "fill_frac": 0.0, "limit_price": 0.0, "entry_bar_pnl": 0.0, "fee_and_adverse_cost": 0.0}

    off = passive_offset_bp / 1e4
    qclr = queue_clear_bp / 1e4
    if dw > 0.0:
        ref = min(prev_close, bar_open)
        lim = ref * (1.0 - off)
        if bar_low < lim * (1.0 - qclr):
            ff = 1.0
        elif bar_low < lim:
            ff = 0.5
        else:
            ff = 0.0
    else:
        ref = max(prev_close, bar_open)
        lim = ref * (1.0 + off)
        if bar_high > lim * (1.0 + qclr):
            ff = 1.0
        elif bar_high > lim:
            ff = 0.5
        else:
            ff = 0.0

    filled_dw = dw * ff
    pnl = filled_dw * (bar_close / lim - 1.0) if ff > 0.0 else 0.0
    cost = abs(filled_dw) * (cost_mult * (maker_fee_bp + adverse_sel_bp)) / 1e4
    return {
        "filled_dw": float(filled_dw),
        "fill_frac": float(ff),
        "limit_price": float(lim),
        "entry_bar_pnl": float(pnl),
        "fee_and_adverse_cost": float(cost),
    }


def simulate_alo_maker_book(
    w_target: np.ndarray,
    d: HLDailyDerived,
    *,
    maker_fee_bp: float = MAKER_FEE_BASE_BP,
    adverse_sel_bp: float = MAKER_ADVERSE_SEL_BP,
    passive_offset_bp: float = ALO_PASSIVE_OFFSET_BP,
    queue_clear_bp: float = ALO_QUEUE_CLEAR_BP,
    cost_mult: float = 1.0,
    delay_bars: int = 0,
) -> Dict[str, Any]:
    """Portfolio-level ALO post-only maker simulator with strict crossing, partial queue fill,
    adverse-selection diagnostics, real HL daily funding, and fail-closed missing-bar flatten.
    """
    t_len, n = w_target.shape
    shift = 1 + int(delay_bars)
    o, h, l, c = d.p.open, d.p.high, d.p.low, d.p.close
    fin = d.fin_ohlc
    fund_eff = d.funding_eff
    ret_cc0 = np.nan_to_num(d.ret_cc, nan=0.0)
    slip_lag = np.vstack([np.full((1, n), SLIP_ALT_BP), d.slip_bp[:-1]])

    off = passive_offset_bp / 1e4
    qclr = queue_clear_bp / 1e4
    maker_cost_rate = cost_mult * (maker_fee_bp + adverse_sel_bp) / 1e4

    net_d = np.zeros(t_len, dtype=np.float64)
    gross_d = np.zeros(t_len, dtype=np.float64)
    cost_d = np.zeros(t_len, dtype=np.float64)
    fund_d = np.zeros(t_len, dtype=np.float64)
    turn_d = np.zeros(t_len, dtype=np.float64)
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
        ou, hu, lu, cu = o[u], h[u], l[u], c[u]
        rcc = ret_cc0[u]

        # Fail-closed taker flatten if a held coin loses price continuity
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

            full_buy = buy & (lu < lim_buy * (1.0 - qclr))
            part_buy = buy & (~full_buy) & (lu < lim_buy)
            full_sell = sell & (hu > lim_sell * (1.0 + qclr))
            part_sell = sell & (~full_sell) & (hu > lim_sell)
            ff = np.where(full_buy | full_sell, 1.0, np.where(part_buy | part_sell, 0.5, 0.0))

            dw_exec = dw * ff
            w_new = np.where(fu, w_prev + dw_exec, 0.0)

            lim_fill = np.where(buy, lim_buy, np.where(sell, lim_sell, cu))
            with np.errstate(divide="ignore", invalid="ignore"):
                r_fill = np.where(ff > 0.0, cu / lim_fill - 1.0, 0.0)
            r_fill = np.where(np.isfinite(r_fill), r_fill, 0.0)

            gross_bar = float(np.sum(w_prev * rcc + dw_exec * r_fill))
            cost_bar = float(np.sum(np.abs(dw_exec) * maker_cost_rate)) + force_cost
            fund_bar = float(np.sum(w_new * fund_eff[u]))
            turn_bar = float(np.sum(np.abs(dw_exec)))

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

        gross_d[u] = gross_bar
        cost_d[u] = cost_bar
        fund_d[u] = fund_bar
        net_d[u] = gross_bar - cost_bar - fund_bar
        turn_d[u] = turn_bar
        held[u] = w_new
        w_prev = w_new

    fill_rate = (orders_filled_eff / orders_attempted) if orders_attempted > 0 else 0.0
    adv_filled = (filled_signed_sum / filled_signed_cnt * 1e4) if filled_signed_cnt > 0 else None
    adv_missed = (missed_signed_sum / missed_signed_cnt * 1e4) if missed_signed_cnt > 0 else None

    return {
        "net_d": net_d,
        "gross_d": gross_d,
        "cost_d": cost_d,
        "fund_d": fund_d,
        "turnover_d": turn_d,
        "held": held,
        "trades": entries,
        "fill_rate": float(fill_rate),
        "orders_attempted": int(orders_attempted),
        "orders_missed": int(orders_missed),
        "adverse_sel_filled_bp": adv_filled,
        "adverse_sel_missed_bp": adv_missed,
    }


def simulate_taker_reference_book(
    w_target: np.ndarray,
    d: HLDailyDerived,
    *,
    cost_mult: float = 1.0,
    delay_bars: int = 0,
) -> Dict[str, Any]:
    """Taker reference comparison at bar t+1 OPEN (4.5 bp taker + causal 2/6 bp slippage)."""
    t_len, n = w_target.shape
    shift = 1 + int(delay_bars)
    w_req = np.zeros((t_len, n), dtype=np.float64)
    if shift < t_len:
        w_req[shift:] = w_target[: t_len - shift]
    w_held = np.where(d.fin_ohlc, w_req, 0.0)
    w_prev = np.vstack([np.zeros((1, n), dtype=np.float64), w_held[:-1]])
    dw = w_held - w_prev
    ret_cc0 = np.nan_to_num(d.ret_cc, nan=0.0)
    ret_oc0 = np.nan_to_num(d.ret_oc, nan=0.0)
    slip_lag = np.vstack([np.full((1, n), SLIP_ALT_BP), d.slip_bp[:-1]])

    gross_mat = w_prev * ret_cc0 + dw * ret_oc0
    cost_mat = np.abs(dw) * (cost_mult * (TAKER_FEE_BP + slip_lag)) / 1e4
    fund_mat = w_held * d.funding_eff
    net_d = np.sum(gross_mat - cost_mat - fund_mat, axis=1)
    sg, psg = np.sign(w_held), np.sign(w_prev)
    return {
        "net_d": net_d,
        "gross_d": np.sum(gross_mat, axis=1),
        "cost_d": np.sum(cost_mat, axis=1),
        "fund_d": np.sum(fund_mat, axis=1),
        "turnover_d": np.sum(np.abs(dw), axis=1),
        "held": w_held,
        "trades": int(np.sum((sg != 0.0) & (sg != psg))),
        "fill_rate": 1.0,
        "orders_attempted": int(np.sum(np.abs(dw) > 1e-9)),
        "orders_missed": 0,
    }


# ---------------------------------------------------------------------------
# Performance stats, DSR, Purged Walk-Forward, CSCV PBO & Random-Side Control
# ---------------------------------------------------------------------------
def compute_daily_stats(sim: Mapping[str, Any], start_d: int) -> Dict[str, Any]:
    r = sim["net_d"][start_d:]
    n_days = int(len(r))
    if n_days < 2:
        return {
            "n_days": n_days, "total_return": 0.0, "ann_sharpe": 0.0, "ann_vol": 0.0,
            "max_drawdown": 0.0, "profit_factor": 0.0, "trades": int(sim["trades"]),
            "turnover_per_day": 0.0, "mean_gross_exposure": 0.0, "mean_net_exposure": 0.0,
            "net_funding_return": 0.0,
        }
    mu = float(np.mean(r))
    sd = float(np.std(r, ddof=1))
    sharpe = (mu / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
    ann_vol = sd * math.sqrt(ANN_DAYS)
    eq = np.cumprod(1.0 + np.clip(r, -0.999999, None))
    total_ret = float(eq[-1] - 1.0)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    mdd = float(np.max(1.0 - eq / np.maximum(peak, 1e-12)))
    pos_s = float(np.sum(r[r > 0.0]))
    neg_s = float(np.abs(np.sum(r[r < 0.0])))
    pf = (pos_s / neg_s) if neg_s > 1e-12 else (99.0 if pos_s > 0.0 else 0.0)
    held_sl = sim["held"][start_d:]
    mean_gross = float(np.mean(np.sum(np.abs(held_sl), axis=1)))
    mean_net = float(np.mean(np.sum(held_sl, axis=1)))
    turn_day = float(np.mean(sim["turnover_d"][start_d:]))
    net_funding = float(-np.sum(sim["fund_d"][start_d:]))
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
        "mean_net_exposure": mean_net,
        "net_funding_return": net_funding,
    }


def _normal_cdf(x: float) -> float:
    return NormalDist().cdf(x)


def _normal_ppf(p: float) -> float:
    return NormalDist().inv_cdf(min(max(p, 1e-12), 1.0 - 1e-12))


def compute_dsr(daily_r: np.ndarray, n_trials: int, var_sr_daily: float) -> float:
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


def compute_purged_walk_forward(net_d: np.ndarray, dates: pd.DatetimeIndex, start_d: int) -> Dict[str, Any]:
    t_len = len(net_d)
    usable = t_len - start_d
    fold_span = usable // WF_FOLDS
    embargo = min(WF_PURGE_EMBARGO_D, max(2, fold_span // 8))
    folds: List[Dict[str, Any]] = []
    stitched: List[np.ndarray] = []
    srs: List[float] = []

    for k in range(WF_FOLDS):
        raw_a = start_d + k * fold_span
        raw_b = t_len if k == WF_FOLDS - 1 else start_d + (k + 1) * fold_span
        eval_a = raw_a + (embargo if k > 0 else 0)
        eval_b = raw_b
        r = net_d[eval_a:eval_b]
        sd = float(np.std(r, ddof=1)) if len(r) >= 2 else 0.0
        sr = (float(np.mean(r)) / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
        eq = np.cumprod(1.0 + np.clip(r, -0.999999, None)) if len(r) else np.array([1.0])
        folds.append({
            "fold": k + 1,
            "start_date": pd.Timestamp(dates[eval_a]).strftime("%Y-%m-%d"),
            "end_date": pd.Timestamp(dates[eval_b - 1]).strftime("%Y-%m-%d"),
            "n_days": int(len(r)),
            "ann_sharpe": sr,
            "total_return": float(eq[-1] - 1.0),
        })
        srs.append(sr)
        if len(r):
            stitched.append(r)

    all_r = np.concatenate(stitched) if stitched else np.zeros(0, dtype=np.float64)
    st_sd = float(np.std(all_r, ddof=1)) if len(all_r) >= 2 else 0.0
    st_sr = (float(np.mean(all_r)) / st_sd * math.sqrt(ANN_DAYS)) if st_sd > 1e-12 else 0.0
    pos_folds = int(sum(1 for s in srs if s > 0.0))
    return {
        "n_folds": WF_FOLDS,
        "purge_embargo_days": int(embargo),
        "stitched_oos_sharpe": st_sr,
        "median_fold_sharpe": float(np.median(srs)) if srs else 0.0,
        "worst_fold_sharpe": float(np.min(srs)) if srs else 0.0,
        "positive_folds": pos_folds,
        "positive_fold_ratio": float(pos_folds / WF_FOLDS),
        "folds": folds,
    }


def compute_cscv_pbo(daily_matrix: np.ndarray, *, n_blocks: int = CSCV_BLOCKS, embargo_days: int = CSCV_EMBARGO_D) -> Dict[str, Any]:
    t_days, n_strats = daily_matrix.shape
    if n_strats < 2 or t_days < n_blocks * 6:
        return {"pbo": 1.0, "splits": 0, "median_oos_sharpe_of_is_winner": 0.0, "prob_negative_oos": 1.0}
    block_len = t_days // n_blocks
    blocks: List[np.ndarray] = []
    for b in range(n_blocks):
        a = b * block_len
        e = (b + 1) * block_len if b < n_blocks - 1 else t_days
        trim = min(embargo_days, max(0, (e - a - 4) // 2))
        blocks.append(daily_matrix[a + trim: e] if b > 0 else daily_matrix[a: e])

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    overfit = 0
    neg_oos = 0
    winner_oos: List[float] = []
    splits = 0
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
        winner_oos.append(best_oos)
        less = int(np.sum(sr_oos < best_oos))
        equal = int(np.sum(sr_oos == best_oos))
        rank = less + 0.5 * (equal + 1)
        omega = rank / (n_strats + 1.0)
        if omega <= 0.5:
            overfit += 1
        if best_oos <= 0.0:
            neg_oos += 1
        splits += 1

    return {
        "pbo": float(overfit / max(splits, 1)),
        "splits": int(splits),
        "median_oos_sharpe_of_is_winner": float(np.median(winner_oos)) if winner_oos else 0.0,
        "prob_negative_oos": float(neg_oos / max(splits, 1)),
    }


def run_random_side_control(
    w_target: np.ndarray,
    spec: ResidualStrategySpec,
    d: HLDailyDerived,
    actual_sharpe: float,
    start_d: int,
    *,
    draws: int = CONTROL_DRAWS,
    seed: int = CONTROL_SEED,
) -> Dict[str, Any]:
    """Seeded circular time-shift + random-sign control preserving exact neutrality and turnover."""
    rng = np.random.default_rng(seed)
    t_len = w_target.shape[0]
    active_len = max(t_len - start_d, 1)
    min_shift = min(15, max(1, active_len // 10))
    max_shift = max(min_shift + 1, active_len - min_shift)
    sharpes: List[float] = []
    for _ in range(draws):
        shift = int(rng.integers(min_shift, max_shift))
        sign = float(rng.choice(np.array([-1.0, 1.0])))
        w_rand = np.zeros_like(w_target)
        w_rand[start_d:] = sign * np.roll(w_target[start_d:], shift=shift, axis=0)
        sim = simulate_alo_maker_book(w_rand, d)
        r = sim["net_d"][start_d:]
        sd = float(np.std(r, ddof=1)) if len(r) >= 2 else 0.0
        sr = (float(np.mean(r)) / sd * math.sqrt(ANN_DAYS)) if sd > 1e-12 else 0.0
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
def mutate_hl_panel_suffix(panel: HLDailyPanel, cut: int, seed: int = PROOF_SEED) -> HLDailyPanel:
    """Replace all bars >= cut with independent seeded random moves (prefix < cut untouched)."""
    rng = np.random.default_rng(seed)
    t_len, n = panel.close.shape
    o, h, l, c = panel.open.copy(), panel.high.copy(), panel.low.copy(), panel.close.copy()
    v, f = panel.usd_vol.copy(), panel.funding.copy()
    rem = t_len - cut
    if rem > 0:
        shock = rng.normal(0.0, 0.08, size=(rem, n))
        base_c = np.where(np.isfinite(c[cut - 1]), c[cut - 1], 50.0)
        new_c = base_c[None, :] * np.exp(np.cumsum(shock, axis=0))
        new_o = np.vstack([base_c[None, :], new_c[:-1]]) * np.exp(rng.normal(0.0, 0.005, size=(rem, n)))
        sp = np.abs(rng.normal(0.03, 0.02, size=(rem, n)))
        new_h = np.maximum(new_o, new_c) * (1.0 + sp)
        new_l = np.minimum(new_o, new_c) * np.maximum(1.0 - sp, 0.4)
        mask = np.isfinite(c[cut:])
        o[cut:] = np.where(mask, new_o, np.nan)
        h[cut:] = np.where(mask, new_h, np.nan)
        l[cut:] = np.where(mask, new_l, np.nan)
        c[cut:] = np.where(mask, new_c, np.nan)
        v[cut:] = np.where(np.isfinite(v[cut:]), v[cut:] * np.exp(rng.normal(0.0, 0.8, size=(rem, n))), np.nan)
        f[cut:] = np.where(np.isfinite(f[cut:]), rng.normal(0.0, 0.002, size=(rem, n)), np.nan)
    return HLDailyPanel(
        origin=panel.origin,
        dates=panel.dates,
        coins=panel.coins,
        open=o,
        high=h,
        low=l,
        close=c,
        usd_vol=v,
        funding=f,
        sources=panel.sources,
        hl_universe_count=panel.hl_universe_count,
        rejected_non_core_files=panel.rejected_non_core_files,
    )


_LEAKY_CONTROL_KINDS: Dict[str, str] = {
    FAMILY_BETA_RES: "FULL_SAMPLE_FUTURE_OLS_BETA_ESTIMATION",
    FAMILY_PCA_RES: "FULL_SAMPLE_FUTURE_PCA_EIGENVECTORS",
    FAMILY_COMBINED: "FULL_SAMPLE_FUTURE_PCA_COMBINED_BOOK",
}
_FAMILY_REP_ID: Dict[str, str] = {
    FAMILY_BETA_RES: "P14_BETA_RES_MR_3D",
    FAMILY_PCA_RES: "P14_PCA2_RES_MR_3D",
    FAMILY_COMBINED: "P14_COMBINED_RES_BOOK",
}


def prove_p14_causality(
    panel: HLDailyPanel,
    *,
    derived: Optional[HLDailyDerived] = None,
    weights: Optional[Mapping[str, np.ndarray]] = None,
    cut_frac: float = 0.60,
    seed: int = PROOF_SEED,
) -> Dict[str, Any]:
    """Prove prefix_sha256 invariance on suffix mutation AND catch deliberate leaky factor controls."""
    validate_hl_panel(panel)
    t_len = panel.close.shape[0]
    start_d = FACTOR_WINDOW_D + 1
    cut = int(start_d + max(40, min(t_len - start_d - 20, int((t_len - start_d) * cut_frac))))

    d0 = derived if derived is not None else HLDailyDerived(panel)
    w0_all = dict(weights) if weights is not None else build_all_residual_weights(d0, leaky=False)

    mutated = mutate_hl_panel_suffix(panel, cut, seed=seed)
    d1 = HLDailyDerived(mutated)
    w1_all = build_all_residual_weights(d1, leaky=False)

    lw0_all = build_all_residual_weights(d0, leaky=True)
    lw1_all = build_all_residual_weights(d1, leaky=True)

    def _digest_run(w: np.ndarray, sim: Mapping[str, Any]) -> str:
        h = hashlib.sha256()
        h.update(_digest_array(w[:cut]).encode("ascii"))
        h.update(_digest_array(sim["held"][:cut]).encode("ascii"))
        h.update(_digest_array(sim["net_d"][:cut]).encode("ascii"))
        return h.hexdigest()

    per_family: Dict[str, Any] = {}
    for fam in PROOF_FAMILIES:
        sid = _FAMILY_REP_ID[fam]
        s0 = simulate_alo_maker_book(w0_all[sid], d0)
        s1 = simulate_alo_maker_book(w1_all[sid], d1)
        a0, a1 = _digest_run(w0_all[sid], s0), _digest_run(w1_all[sid], s1)

        ls0 = simulate_alo_maker_book(lw0_all[sid], d0)
        ls1 = simulate_alo_maker_book(lw1_all[sid], d1)
        n0, n1 = _digest_run(lw0_all[sid], ls0), _digest_run(lw1_all[sid], ls1)

        active_rows = int(np.sum(np.any(w0_all[sid][start_d:cut] != 0.0, axis=1)))
        held_pre = s0["held"][start_d:cut]
        sg = np.sign(held_pre)
        psg = np.vstack([np.zeros((1, sg.shape[1])), sg[:-1]]) if len(sg) else sg
        prefix_entries = int(np.sum((sg != 0.0) & (sg != psg)))
        vacuous = active_rows == 0 or prefix_entries == 0
        identical = a0 == a1
        caught = n0 != n1
        per_family[fam] = {
            "representative_strategy": sid,
            "passed": bool(identical and caught and not vacuous),
            "prefix_rows": int(cut),
            "total_rows": int(t_len),
            "active_prefix_rows": active_rows,
            "prefix_entries": prefix_entries,
            "prefix_sha256": a0,
            "mutated_prefix_sha256": a1,
            "prefix_identical": bool(identical),
            "vacuous": bool(vacuous),
            "negative_control_kind": _LEAKY_CONTROL_KINDS[fam],
            "negative_control_detected": bool(caught),
            "negative_control_base_sha256": n0,
            "negative_control_mutated_sha256": n1,
        }

    return {
        "cut_row": int(cut),
        "cut_date": pd.Timestamp(panel.dates[cut]).strftime("%Y-%m-%d"),
        "families_tested": len(PROOF_FAMILIES),
        "proofs_passed": int(sum(1 for v in per_family.values() if v["passed"])),
        "negative_controls_caught": int(sum(1 for v in per_family.values() if v["negative_control_detected"])),
        "per_family": per_family,
    }


# ---------------------------------------------------------------------------
# Snapshot builder, verifier & CLI
# ---------------------------------------------------------------------------
_CAVEATS: Tuple[str, ...] = (
    "Strictly pre-holdout Hyperliquid development window (2023-06-13 .. 2024-12-31); post-holdout >= 2025-01-01 is locked and never read.",
    "Universe is strictly restricted to core Hyperliquid perps with observed positive HL daily USD volume; spot indices (@N), builder markets (xyz:) and CEX-only names are rejected.",
    "ALO post-only maker fills require STRICT bar low/high crossing of the passive limit (-/+ 2 bp); uncrossed limits expire unfilled with 0% fill, and shallow crosses get 50% partial queue fill.",
    "Endogenous adverse selection from passive crossing is measured directly (filled vs missed bar returns) AND an explicit 2 bp post-fill adverse-selection penalty is applied.",
    "Both HL base maker (1.5 bp) and VIP maker (0.0 bp) schedules are reported separately alongside a taker reference (4.5 bp + 2/6 bp slippage); pass bars judge the conservative 1.5 bp base schedule.",
    "Real Hyperliquid daily funding (sum_funding / 365) accrues on all held positions (long pays positive rate, short receives).",
    "DSR is reported against BOTH the 6-strategy grid and the firm-wide registry count (REGISTRY_TRIALS + 6); 0 survivors is an honest outcome.",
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
        "mean_net_exposure": _fd(st["mean_net_exposure"]),
        "net_funding_return": _fd(st["net_funding_return"]),
    }


def build_p14_hl_maker_residual_snapshot(
    data_dir: Any = None,
    *,
    now_ms: Optional[int] = None,
    offline_only: bool = False,
) -> Dict[str, Any]:
    """Run the pre-registered P14 Hyperliquid maker-only residual book and return a sealed snapshot."""
    ts_ms = _normalize_now_ms(now_ms)
    base = resolve_p14_data_dir(data_dir, offline_only=offline_only)
    panel = load_real_hl_panel(base) if base is not None else None
    if panel is None:
        panel = synthetic_hl_panel()
    real = panel.origin == ORIGIN_REAL

    d = HLDailyDerived(panel)
    start_d = FACTOR_WINDOW_D + 1
    weights_by_id = build_all_residual_weights(d, leaky=False)

    # Universe screen audit (active HL core perps + deliberate non-HL decoys)
    screen_audit = screen_hl_universe(list(panel.coins) + list(UNIVERSE_SCREEN_DECOYS), panel.coins)

    base_sims: Dict[str, Dict[str, Any]] = {}
    base_stats: Dict[str, Dict[str, Any]] = {}
    daily_cols: List[np.ndarray] = []

    for spec in GRID_SPECS:
        sid = spec.strategy_id
        sim = simulate_alo_maker_book(weights_by_id[sid], d, maker_fee_bp=MAKER_FEE_BASE_BP, cost_mult=1.0, delay_bars=0)
        base_sims[sid] = sim
        base_stats[sid] = compute_daily_stats(sim, start_d)
        daily_cols.append(sim["net_d"][start_d:])

    daily_matrix = np.column_stack(daily_cols)
    daily_srs = [
        (float(np.mean(col)) / float(np.std(col, ddof=1))) if len(col) >= 2 and float(np.std(col, ddof=1)) > 1e-12 else 0.0
        for col in daily_cols
    ]
    grid_var_sr = max(float(np.var(daily_srs, ddof=1)) if len(daily_srs) > 1 else 0.0, FIRM_VAR_SR_DAILY)
    cscv = compute_cscv_pbo(daily_matrix)
    causality = prove_p14_causality(panel, derived=d, weights=weights_by_id)

    strategies_wire: Dict[str, Any] = {}
    summary_table: List[Dict[str, Any]] = []
    survivors = 0

    for idx, spec in enumerate(GRID_SPECS):
        sid = spec.strategy_id
        w = weights_by_id[sid]
        sim_base = base_sims[sid]
        st_base = base_stats[sid]
        dr_base = sim_base["net_d"][start_d:]

        # Separate VIP 0.0 bp maker fee sensitivity
        sim_vip = simulate_alo_maker_book(w, d, maker_fee_bp=MAKER_FEE_VIP_BP, cost_mult=1.0, delay_bars=0)
        st_vip = compute_daily_stats(sim_vip, start_d)

        # 2x cost stress (3.0 bp maker fee + 4.0 bp adverse selection)
        sim_2x = simulate_alo_maker_book(w, d, maker_fee_bp=MAKER_FEE_BASE_BP, cost_mult=COST_STRESS_MULT, delay_bars=0)
        st_2x = compute_daily_stats(sim_2x, start_d)

        # +1 bar delay stress
        sim_d1 = simulate_alo_maker_book(w, d, maker_fee_bp=MAKER_FEE_BASE_BP, cost_mult=1.0, delay_bars=1)
        st_d1 = compute_daily_stats(sim_d1, start_d)

        # Taker comparison baseline (4.5 bp + 2/6 bp slippage, 100% fill at open)
        sim_taker = simulate_taker_reference_book(w, d, cost_mult=1.0, delay_bars=0)
        st_taker = compute_daily_stats(sim_taker, start_d)

        wf = compute_purged_walk_forward(sim_base["net_d"], panel.dates, start_d)
        dsr_grid = compute_dsr(dr_base, len(GRID_SPECS), grid_var_sr)
        dsr_firm = compute_dsr(dr_base, int(REGISTRY_TRIALS) + len(GRID_SPECS), FIRM_VAR_SR_DAILY)
        ctrl = run_random_side_control(w, spec, d, st_base["ann_sharpe"], start_d, seed=CONTROL_SEED + idx * 37)
        fam_proof = causality["per_family"][spec.family]

        checks = {
            "real_data": bool(real),
            "dev_sharpe_ge_bar": bool(st_base["ann_sharpe"] >= BAR_DEV_SHARPE),
            "wf_oos_sharpe_ge_bar": bool(wf["stitched_oos_sharpe"] >= BAR_WF_OOS_SHARPE),
            "wf_positive_fold_ratio_ge_bar": bool(wf["positive_fold_ratio"] >= BAR_WF_POS_FOLD_RATIO),
            "positive_at_2x_cost": bool(st_2x["ann_sharpe"] > 0.0),
            "positive_at_delay_1bar": bool(st_d1["ann_sharpe"] > 0.0),
            "dsr_grid_ge_bar": bool(dsr_grid >= BAR_DSR_GRID_MIN),
            "grid_pbo_le_bar": bool(cscv["pbo"] <= BAR_PBO_MAX),
            "min_trades_met": bool(st_base["trades"] >= BAR_MIN_TRADES),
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

        strategies_wire[sid] = {
            "strategy_id": sid,
            "family": spec.family,
            "title": spec.title,
            "factor_model": spec.factor_model,
            "alpha_style": spec.alpha_style,
            "lookback_d": int(spec.lookback_d),
            "rebal_d": int(spec.rebal_d),
            "maker_base_1_5bp": _wire_stats(st_base),
            "maker_vip_0_0bp": {
                "maker_fee_bp": _fd(MAKER_FEE_VIP_BP),
                "ann_sharpe": _fd(st_vip["ann_sharpe"]),
                "total_return": _fd(st_vip["total_return"]),
                "max_drawdown": _fd(st_vip["max_drawdown"]),
            },
            "taker_reference": {
                "taker_fee_bp": _fd(TAKER_FEE_BP),
                "ann_sharpe": _fd(st_taker["ann_sharpe"]),
                "total_return": _fd(st_taker["total_return"]),
                "max_drawdown": _fd(st_taker["max_drawdown"]),
                "maker_minus_taker_sharpe": _fd(st_base["ann_sharpe"] - st_taker["ann_sharpe"]),
            },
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
            "alo_execution_diagnostics": {
                "passive_offset_bp": _fd(ALO_PASSIVE_OFFSET_BP),
                "queue_clear_bp": _fd(ALO_QUEUE_CLEAR_BP),
                "explicit_adverse_sel_bp": _fd(MAKER_ADVERSE_SEL_BP),
                "fill_rate": _fd(sim_base["fill_rate"]),
                "orders_attempted": int(sim_base["orders_attempted"]),
                "orders_missed": int(sim_base["orders_missed"]),
                "mean_signed_bar_ret_filled_bp": _fd(sim_base["adverse_sel_filled_bp"]),
                "mean_signed_bar_ret_missed_bp": _fd(sim_base["adverse_sel_missed_bp"]),
            },
            "purged_walk_forward": {
                "n_folds": int(wf["n_folds"]),
                "purge_embargo_days": int(wf["purge_embargo_days"]),
                "stitched_oos_sharpe": _fd(wf["stitched_oos_sharpe"]),
                "median_fold_sharpe": _fd(wf["median_fold_sharpe"]),
                "worst_fold_sharpe": _fd(wf["worst_fold_sharpe"]),
                "positive_folds": int(wf["positive_folds"]),
                "positive_fold_ratio": _fd(wf["positive_fold_ratio"]),
                "folds": [
                    {
                        "fold": int(fl["fold"]),
                        "start_date": fl["start_date"],
                        "end_date": fl["end_date"],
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
            "factor_model": spec.factor_model,
            "alpha_style": spec.alpha_style,
            "maker_1_5bp_sharpe": _fd(st_base["ann_sharpe"]),
            "maker_0_0bp_vip_sharpe": _fd(st_vip["ann_sharpe"]),
            "taker_ref_sharpe": _fd(st_taker["ann_sharpe"]),
            "wf_oos_sharpe": _fd(wf["stitched_oos_sharpe"]),
            "sharpe_2x_cost": _fd(st_2x["ann_sharpe"]),
            "sharpe_delay_1bar": _fd(st_d1["ann_sharpe"]),
            "max_drawdown": _fd(st_base["max_drawdown"]),
            "fill_rate": _fd(sim_base["fill_rate"]),
            "dsr_grid": _fd(dsr_grid),
            "dsr_firm_registry": _fd(dsr_firm),
            "trades": int(st_base["trades"]),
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
        "evidence_grade": "REAL_DATA_PRE_HOLDOUT_HL_NATIVE" if real else "SYNTHETIC_PLUMBING_ONLY",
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
            "grid_ids": list(GRID_IDS),
            "factor_window_days": int(FACTOR_WINDOW_D),
            "universe_top_n": int(UNIVERSE_TOP_N),
            "min_eligible_coins": int(MIN_ELIGIBLE_COINS),
            "cost_model": {
                "maker_fee_base_bp": _fd(MAKER_FEE_BASE_BP),
                "maker_fee_vip_bp": _fd(MAKER_FEE_VIP_BP),
                "maker_adverse_sel_bp": _fd(MAKER_ADVERSE_SEL_BP),
                "alo_passive_offset_bp": _fd(ALO_PASSIVE_OFFSET_BP),
                "alo_queue_clear_bp": _fd(ALO_QUEUE_CLEAR_BP),
                "taker_fee_bp": _fd(TAKER_FEE_BP),
                "slip_top10_bp": _fd(SLIP_TOP10_BP),
                "slip_alt_bp": _fd(SLIP_ALT_BP),
                "cost_stress_mult": _fd(COST_STRESS_MULT),
                "baseline_funding_daily": _fd(BASELINE_FUNDING_DAILY),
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
        "hl_universe_restriction": {
            "hl_core_perps_in_panel": len(panel.coins),
            "non_core_lake_files_excluded": int(panel.rejected_non_core_files),
            "decoy_screen_rejected_count": int(screen_audit["rejected_count"]),
            "decoy_screen_rejections": list(screen_audit["rejected"]),
            "sample_coins": list(panel.coins[:25]),
        },
        "data_provenance": {
            "sources": list(panel.sources),
            "coins_count": len(panel.coins),
            "daily_bars": int(panel.close.shape[0]),
            "eval_daily_bars": int(daily_matrix.shape[0]),
            "first_date": pd.Timestamp(panel.dates[0]).strftime("%Y-%m-%d"),
            "last_date": pd.Timestamp(panel.dates[-1]).strftime("%Y-%m-%d"),
            "eval_start_date": pd.Timestamp(panel.dates[start_d]).strftime("%Y-%m-%d"),
            "holdout_locked_from": HOLDOUT_FROM,
        },
        "grid_pbo_cscv": {
            "blocks": int(CSCV_BLOCKS),
            "embargo_days": int(CSCV_EMBARGO_D),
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


def verify_p14_snapshot(doc: Mapping[str, Any]) -> bool:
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
        raise P14LabInputError(f"Refused unsafe --out path: {out_path}")
    if p.is_symlink():
        raise P14LabInputError("Refused symlink --out target")
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    p.write_text(text, encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX P14 Hyperliquid-Tradable Maker-Only Residual Book (Pure Lane A)")
    ap.add_argument("--data-dir", default=None, help="Optional local data/ directory override")
    ap.add_argument("--offline-only", action="store_true", help="Force deterministic synthetic offline fixture")
    ap.add_argument("--json", action="store_true", help="Emit sealed JSON snapshot to stdout")
    ap.add_argument("--out", default=None, help="Optional safe output JSON file path")
    args = ap.parse_args(argv)

    doc = build_p14_hl_maker_residual_snapshot(data_dir=args.data_dir, offline_only=args.offline_only)
    if not verify_p14_snapshot(doc):
        raise SystemExit("ERROR: P14 snapshot failed self-verification")
    if args.out:
        _safe_write_out(args.out, doc)
    if args.json:
        print(json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        prov = doc["data_provenance"]
        print(
            f"[P14 HL Maker Residual Book] origin={doc['data_origin']} coins={prov['coins_count']} "
            f"span={prov['first_date']}..{prov['last_date']} "
            f"survivors={doc['survivors_count']}/{doc['grid_size']} "
            f"pbo={doc['grid_pbo_cscv']['pbo']} verdict={doc['overall_verdict']}"
        )
        for row in doc["summary_table"]:
            print(
                f"  {row['strategy_id']:22s} "
                f"M1.5={row['maker_1_5bp_sharpe']:>9s} M0.0={row['maker_0_0bp_vip_sharpe']:>9s} "
                f"TKR={row['taker_ref_sharpe']:>9s} WF={row['wf_oos_sharpe']:>9s} "
                f"2x={row['sharpe_2x_cost']:>9s} +1b={row['sharpe_delay_1bar']:>9s} "
                f"fill={row['fill_rate']:>8s} DSR={row['dsr_grid']:>8s} -> {row['verdict']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
