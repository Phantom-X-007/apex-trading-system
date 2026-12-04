"""APEX Wave 40-I, Pillar P14 (Pure Lane A): Hyperliquid-tradable Kalman / Ornstein-Uhlenbeck stat-arb engine.

What this module is
-------------------
The 16-pillar audit (``state/estate_verticals_gap_audit.json``) scored P14 (cross-sectional stat-arb, Kalman ecosystem pairs) at 54 % and
named one exact gap: *restrict the universe to what is actually tradable on Hyperliquid*. This engine closes that gap and measures what is
left once it is closed:

  1. **HL-tradable universe filter.** A pair is accepted only when BOTH legs are core Hyperliquid perps (the verified universe is read from
     this PC's ``data/hl/d1`` lake; a curated reference list is the offline fallback). CEX-only coins, builder-dex (``xyz:``) markets, spot
     indices (``@N``) and malformed pairs are rejected with a reason code. Nothing is silently mapped.
  2. **Online causal Kalman hedge ratio.** ``y_t = alpha_t + beta_t * x_t + eps_t`` on centred log prices, random-walk state, Joseph-form
     covariance, strictly lagged adaptive observation variance. ``beta_t`` and the innovation ``e_t`` are produced bar by bar from data up to
     and including bar t only (proved with a lookahead-shuffling ``prefix_sha256`` test and a deliberately leaky negative control).
  3. **Online Ornstein-Uhlenbeck half-life gate.** A rolling causal AR(1) of the innovation gives ``HL = -ln 2 / ln(phi)``. Entry needs
     ``min_hl <= HL <= max_hl`` AND a passing innovation-variance ratio (a cointegration-breakdown guard whose baseline freezes during stress).
  4. **Realistic Hyperliquid execution.** Taker 4.5 bp / maker 1.5 bp per leg, rank-based slippage (2 bp on the ten largest by trailing
     volume, 6 bp otherwise), real hourly funding of BOTH legs (long pays a positive rate, short receives), entry gated on the expected
     reversion paying three round trips, a one-bar-late stress, a strict 2x cost stress (taker 9 bp = the 3.0 / 9.0 standard schedule) and a
     random-side control through the same entries and exits.
  5. **Real-data development backtest** on Hyperliquid's own daily candles, volume and funding, strictly inside the registered HL
     development window (2023-06-13 .. 2025-06-30). Bars from 2025-07-01 on are never read.

Honesty rules enforced in code
------------------------------
* ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports; read-only; no host paths in the output.
* Floats are research statistics only. Every number on the wire is a ``Decimal`` string; a float anywhere in a snapshot raises.
  NaN, Inf, missing, stale or out-of-range inputs fail closed (a held position with a missing price or funding print is flattened).
* Pairs are fixed by ecosystem tie before any return statistic was computed (only listing dates were looked at, to know which names exist).
  Parameters are fixed a priori and never fitted; the in-sample / out-of-sample halves are stability checks, and the declared pair count
  joins the registry's trial count in the deflated Sharpe.
* A real-data result is a diagnostic, never a promotion. The registry already records that ``pairs_arb`` (cluster 245), ``xa_pairs`` and
  ``xa_pairs_gated`` (254, 255), ``pca_statarb`` (76) and ``hl_statarb`` failed after cost; this study is reported as measured whichever way
  it falls, and a pass would earn a forward paper run, never capital.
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
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import holdout_guard as HG
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional safety, schema and study discipline
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.hl_tradable_kalman_statarb.v1"
WAVE: str = "40-I"
PILLAR_ID: str = "P14"

# Registered Hyperliquid-native split (docs/HL_EDGE.md, clusters on HL bulk data): development 2023-06-13 .. 2025-06-30,
# holdout 2025-07-01 onward. Nothing from the holdout is ever loaded into memory by this module.
STUDY_START: pd.Timestamp = pd.Timestamp("2023-06-13")
DEV_END: pd.Timestamp = pd.Timestamp("2025-06-30")
SEALED_FROM: str = "2025-07-01"
# Every read is also checked against the sealed DATE windows (apex/holdout_guard.py). The development cut above sits before each
# window, so the check never fires on the registered design; a cut moved into a window raises instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "hl_tradable_kalman_statarb"
OOS_BOUNDARY: pd.Timestamp = pd.Timestamp("2024-07-01")   # chronological stability split inside the development window
MIN_STATS_DAYS: int = 250                                  # fewer days than this: trades are counted, no Sharpe is claimed

# Hyperliquid base tier (docs/GROUND_TRUTH.md section 1.1): perp taker 4.5 bp, maker 1.5 bp, slippage 2 bp on the ten largest by
# trailing volume and 6 bp otherwise. The 2x stress uses taker 9 bp (the 3.0 / 9.0 standard schedule) and twice the slippage.
TAKER_BP: float = 4.5
MAKER_BP: float = 1.5
STRESS_TAKER_BP: float = 9.0
STRESS_MAKER_BP: float = 3.0
SLIP_TOP_BP: float = 2.0
SLIP_ALT_BP: float = 6.0
TOP_RANK: int = 10

KALMAN_PARAMS: Dict[str, float] = {
    "q_alpha": 1.0e-6, "q_beta": 1.0e-5, "r_init": 4.0e-3, "lam_r": 0.02, "r_min": 1.0e-5, "r_max": 0.25,
    "p0_alpha": 0.05, "p0_beta": 0.5, "warmup": 60, "max_gap": 3,
}
SIGNAL_PARAMS: Dict[str, float] = {
    "entry_z": 2.0, "exit_z": 0.5, "stop_z": 4.0, "max_hold": 30, "cooldown": 5,
    "hl_window": 60, "min_hl": 2.0, "max_hl": 30.0,
    "max_vr": 3.0, "vr_stress_z": 2.5, "lam_base": 0.01,
    "beta_lo": 0.25, "beta_hi": 4.0, "hurdle": 3.0,
}
VOL_WINDOW: int = 60            # trailing window for the equal-risk basket weights
RANK_WINDOW: int = 30           # trailing volume window for the slippage rank
N_CONTROLS: int = 30            # random-side control draws (HL_EDGE convention)
PAIR_SEED: int = 4040

# Pass bar, fixed before the run and never relaxed (HL_EDGE: Sharpe above 0.75 net, positive one bar late and at double cost,
# above the random-side control; a chronological half must also hold at 0.5).
BAR_FULL_DEV_SHARPE: float = 0.75
BAR_OOS_SHARPE: float = 0.5
BAR_MIN_TRADES: int = 30

_Z = Decimal("0")
_ONE = Decimal("1")
_TEN4 = Decimal("10000")


class StatArbInputError(ValueError):
    """Raised when an input is non-finite, out of range, stale or of the wrong type (fail closed)."""


# ---------------------------------------------------------------------------
# Exact decimal helpers, canonical JSON and SHA-256 sealing
# ---------------------------------------------------------------------------
def _d(value: Any, name: str = "value") -> Decimal:
    """Strict finite Decimal. bool, None, NaN, Inf, float and non-numeric text are refused."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise StatArbInputError(f"{name}: bool/None/float is not a valid exact decimal input")
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except Exception as exc:  # noqa: BLE001
        raise StatArbInputError(f"{name}: not a decimal") from exc
    if not out.is_finite():
        raise StatArbInputError(f"{name}: non-finite")
    return out


def _nonneg(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out < _Z:
        raise StatArbInputError(f"{name}: must be >= 0")
    return out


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
# Hyperliquid-tradable universe filter (the exact gap the audit named)
# ---------------------------------------------------------------------------
# Curated reference of core Hyperliquid perp names (HL naming: ``k``-prefixed 1000x contracts). It is the OFFLINE FALLBACK only: when the
# local ``data/hl/d1`` lake is present the lake's own file list (minus delisted names) is authoritative.
HL_PERP_STATIC_REFERENCE: frozenset = frozenset({
    "BTC", "ETH", "SOL", "AVAX", "SUI", "ARB", "OP", "UNI", "AAVE", "LDO", "LINK", "DOGE", "kPEPE", "HYPE", "TAO", "NEAR", "INJ", "SEI",
    "APT", "ATOM", "ADA", "DOT", "BNB", "XRP", "LTC", "WLD", "TIA", "JUP", "WIF", "kBONK", "ENA", "PENDLE", "FET", "RENDER", "ONDO",
    "kFLOKI", "kSHIB", "CRV", "SNX", "COMP", "TRX", "FIL", "ICP", "HBAR", "ALGO", "STX", "IMX", "SAND", "AXS", "GALA", "JTO", "PYTH",
    "W", "ZRO", "RUNE", "ETC", "XLM", "SUSHI", "CAKE", "KAS", "NEO",
})

# Ecosystem pairs fixed by economic tie (leg order is Y / X). Chosen before any return statistic was computed.
CANDIDATE_PAIRS: Tuple[Tuple[str, str, str], ...] = (
    ("BTC", "ETH", "L1_MAJORS"), ("SOL", "AVAX", "L1_ROTATION"), ("SOL", "SUI", "L1_ROTATION"), ("HYPE", "SOL", "L1_ROTATION"),
    ("ARB", "OP", "ETH_L2"), ("UNI", "AAVE", "ETH_DEFI"), ("LDO", "ETH", "ETH_DEFI"), ("LINK", "ETH", "ETH_DEFI"),
    ("DOGE", "PEPE", "MEME"), ("TAO", "NEAR", "AI"), ("INJ", "SEI", "COSMOS_L1"),
)
# Deliberate negative examples: names that exist on CEXs (or on HL builder dexes) but are not core Hyperliquid perps.
SCREEN_DECOYS: Tuple[Tuple[str, str, str], ...] = (
    ("ETH", "1INCH", "CEX_ONLY_DECOY"), ("SOL", "ANKR", "CEX_ONLY_DECOY"), ("LDO", "BAND", "CEX_ONLY_DECOY"),
    ("BTC", "xyz:AAPL", "BUILDER_DEX_DECOY"),
)

_SUFFIX_RE = re.compile(r"(?:[-_/:]?(?:USDT|USDC|USD|PERP))+$", re.IGNORECASE)
_COIN_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")
_K1000_RE = re.compile(r"^1000([A-Z0-9]{1,12})$")


_BUILDER_RE = re.compile(r"^[a-z][a-z0-9]{1,9}:[A-Za-z0-9]")


def _clean_coin_token(token: Any) -> Optional[str]:
    """Normalise a venue symbol to a bare coin token. Returns None for malformed input.

    Spot-index (``@107``) and builder-dex (``xyz:AAPL``, a lowercase dex prefix) markers are returned untouched so the screen can refuse
    them by reason; ccxt-style quotes (``BTC/USDC:USDC``, ``ETHUSDT``, ``btc-perp``) are stripped to the bare coin.
    """
    if not isinstance(token, str):
        return None
    t = token.strip()
    if not t:
        return None
    if t.startswith("@") or _BUILDER_RE.match(t):
        return t
    t = _SUFFIX_RE.sub("", t)
    return t if _COIN_RE.match(t) else None


def resolve_hl_coin(token: Any, universe: Any) -> Optional[str]:
    """Map a venue symbol to Hyperliquid's own perp name if (and only if) it is in ``universe``; otherwise None.

    ``1000PEPEUSDT`` / ``PEPE`` -> ``kPEPE``; ``BTCUSDT`` / ``btc-perp`` -> ``BTC``. Builder (``xyz:``) and spot-index (``@N``) markers
    are never resolved. No fuzzy matching: a name either is a core HL perp or it is rejected.
    """
    t = _clean_coin_token(token)
    if t is None or "@" in t or ":" in t:
        return None
    uni = universe if isinstance(universe, (set, frozenset, dict)) else frozenset(universe)
    cands = [t, t.upper(), "k" + t.upper()]
    m = _K1000_RE.match(t.upper())
    if m:
        cands.append("k" + m.group(1))
    for c in cands:
        if c in uni:
            return c
    return None


def _split_pair(pair: Any) -> Optional[Tuple[str, str]]:
    if isinstance(pair, str):
        parts = [p for p in re.split(r"[/\\|]", pair.strip()) if p]
        return (parts[0], parts[1]) if len(parts) == 2 else None
    if isinstance(pair, (tuple, list)) and len(pair) >= 2 and all(isinstance(p, str) for p in pair[:2]):
        return pair[0], pair[1]
    return None


def screen_pairs(pairs: Sequence[Any], universe: Any) -> Dict[str, Any]:
    """Keep only pairs whose BOTH legs are core Hyperliquid perps. Every rejection carries a reason code; order is deterministic."""
    uni = universe if isinstance(universe, (set, frozenset, dict)) else frozenset(universe)
    accepted: List[Dict[str, str]] = []
    rejected: List[Dict[str, str]] = []
    seen = set()
    for item in pairs:
        eco = str(item[2]) if isinstance(item, (tuple, list)) and len(item) >= 3 else "UNSPECIFIED"
        legs = _split_pair(item)
        label = "/".join(legs) if legs else str(item)[:40]
        if legs is None:
            rejected.append({"pair": label, "reason": "MALFORMED_PAIR"})
            continue
        ya, xa = legs
        ct_y, ct_x = _clean_coin_token(ya), _clean_coin_token(xa)
        if ct_y is None or ct_x is None:
            rejected.append({"pair": label, "reason": "MALFORMED_PAIR"})
            continue
        if any(("@" in c) or (":" in c) for c in (ct_y, ct_x)):
            rejected.append({"pair": label, "reason": "BUILDER_DEX_OR_SPOT_INDEX_NOT_CORE_PERP"})
            continue
        ry, rx = resolve_hl_coin(ya, uni), resolve_hl_coin(xa, uni)
        if ry is None or rx is None:
            missing = [c for c, r in ((ct_y, ry), (ct_x, rx)) if r is None]
            rejected.append({"pair": label, "reason": "LEG_NOT_IN_HL_PERP_UNIVERSE", "missing_legs": ",".join(sorted(missing))})
            continue
        if ry == rx:
            rejected.append({"pair": label, "reason": "SAME_LEG"})
            continue
        key = (ry, rx)
        if key in seen:
            rejected.append({"pair": f"{ry}/{rx}", "reason": "DUPLICATE_PAIR"})
            continue
        seen.add(key)
        accepted.append({"pair": f"{ry}/{rx}", "y": ry, "x": rx, "ecosystem": eco})
    return {"accepted": accepted, "rejected": rejected}


def is_hl_tradable_pair(y: Any, x: Any, universe: Any) -> bool:
    """True only when both legs resolve to distinct core Hyperliquid perps in ``universe``."""
    return len(screen_pairs([(y, x)], universe)["accepted"]) == 1


_LAKE_UNIVERSE_CACHE: Dict[str, Dict[str, Any]] = {}


def load_hl_universe(data: Optional[Path]) -> Dict[str, Any]:
    """The verified core-perp universe. Lake-backed when ``data/hl/d1`` exists (file list minus delisted names), else the static reference.

    Only the DATE column of each candle file is read here (never a price, volume or funding value) to tell a still-listed perp from a
    delisted one; the lake's newest date defines "today" for that test.
    """
    d1 = (data / "hl" / "d1") if data is not None else None
    if d1 is None or not d1.is_dir():
        return {"coins": HL_PERP_STATIC_REFERENCE, "source": "STATIC_REFERENCE", "verified_against_lake": False, "lake_perp_count": 0,
                "delisted_excluded": []}
    key = str(d1)
    if key in _LAKE_UNIVERSE_CACHE:
        return copy.deepcopy(_LAKE_UNIVERSE_CACHE[key])
    last: Dict[str, pd.Timestamp] = {}
    for p in sorted(d1.glob("*.parquet")):
        name = p.stem
        if "@" in name or ":" in name or "/" in name:
            continue
        try:
            idx = pd.DatetimeIndex(pd.read_parquet(p, columns=[]).index)       # index only: dates, never a price, volume or funding value
            if len(idx):
                last[name] = pd.Timestamp(idx.max())
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not last:
        return {"coins": HL_PERP_STATIC_REFERENCE, "source": "STATIC_REFERENCE", "verified_against_lake": False, "lake_perp_count": 0,
                "delisted_excluded": []}
    lake_last = max(last.values())
    listed = {c for c, t in last.items() if (lake_last - t) <= pd.Timedelta(days=30)}
    gone = sorted(set(last) - listed)
    out = {"coins": frozenset(listed), "source": "HL_D1_LAKE", "verified_against_lake": True, "lake_perp_count": len(listed),
           "delisted_excluded": gone[:20]}
    _LAKE_UNIVERSE_CACHE[key] = out
    return copy.deepcopy(out)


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
    """Randomly permute every value at rows >= cut; a constant tail is perturbed; row ``cut`` is forced to change."""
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
                 seed: int = 4001, origin: str = "REAL_DATA") -> Dict[str, Any]:
    """Prove ``fn`` never reads the future: shuffling every row after ``cut`` in every input leaves the output before ``cut`` bit-identical.

    A deliberately leaky one-row look-ahead is pushed through the same harness and must be detected, so a proof that cannot fail is
    rejected. When ``event_col`` names a position column, the proof is also cut at up to eight position-change rows (cut = row + 1), so a
    decision that peeks even one bar ahead of an entry or exit is exposed. A signal that never trades proves nothing and fails as vacuous.
    """
    keys = [k for k, v in inputs.items() if np.asarray(v).dtype.kind == "f"]
    if not keys:
        raise StatArbInputError("causal_proof needs at least one float input to shuffle")
    n = int(np.asarray(inputs[keys[0]]).shape[0])
    cut = max(2, int(n * cut_frac))
    base = np.asarray(fn(**inputs), dtype=np.float64)

    def _shuffled(c: int, s: int) -> np.ndarray:
        alt = dict(inputs)
        for j, k in enumerate(keys):
            alt[k] = _shuffle_suffix(np.asarray(inputs[k]), c, s + j)
        return np.asarray(fn(**alt), dtype=np.float64)

    after = _shuffled(cut, seed)
    d0, d1 = _digest_array(base[:cut]), _digest_array(after[:cut])
    all_ok = d0 == d1
    mismatched = int(d0 != d1)
    event_cuts: List[int] = []
    active = 0
    if event_col is not None and base.ndim == 2:
        pos = np.nan_to_num(base[:, event_col])
        change = np.flatnonzero(np.diff(pos) != 0) + 1
        active = int(change.size)
        mid = change[(change > n * 0.2) & (change < n * 0.8)]
        if mid.size:
            event_cuts = sorted({int(mid[i]) + 1 for i in np.linspace(0, mid.size - 1, min(8, mid.size)).astype(int)})
    for ec in event_cuts:
        alt = _shuffled(ec, seed + 101)
        if _digest_array(base[:ec]) != _digest_array(alt[:ec]):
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
            "mismatched_cuts": mismatched, "position_changes": active, "vacuous": bool(vacuous), "passed": bool(all_ok and not vacuous),
            "negative_control_detected": bool(nc0 != nc1), "inputs_shuffled": sorted(keys), "proof_input_origin": origin}


# ---------------------------------------------------------------------------
# Research statistics (floats are allowed here; results leave through _fd)
# ---------------------------------------------------------------------------
def _sharpe(r: np.ndarray, periods: float = 365.0) -> Optional[float]:
    x = np.asarray(r, dtype=np.float64)
    x = x[np.isfinite(x)]
    if x.size < 3:
        return None
    sd = float(x.std(ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return None
    return float(x.mean() / sd * math.sqrt(periods))


def _tstat(x: np.ndarray) -> Optional[float]:
    v = np.asarray(x, dtype=np.float64)
    v = v[np.isfinite(v)]
    if v.size < 3:
        return None
    sd = float(v.std(ddof=1))
    if sd <= 1e-15 or not math.isfinite(sd):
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
    """Deflated Sharpe probability (Bailey and Lopez de Prado). Daily units; the firm-wide trial count deflates the benchmark Sharpe."""
    x = np.asarray(returns, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = x.size
    if n < 30 or x.std(ddof=1) <= 1e-15:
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


def _period_stats(r: np.ndarray, n_trials: int = 1, periods: float = 365.0) -> Dict[str, Any]:
    x = np.asarray(r, dtype=np.float64)
    cg, dd = _cagr(x, periods), _max_drawdown(x)
    return {
        "n": int(np.isfinite(x).sum()),
        "sharpe": _fd(_sharpe(x, periods), 4), "t_stat": _fd(_tstat(x), 3),
        "cagr_pct": _fd(None if cg is None else cg * 100.0, 3),
        "max_drawdown_pct": _fd(None if dd is None else dd * 100.0, 3),
        "mean_bp_per_day": _fd(float(np.nanmean(x)) * 1e4 if np.isfinite(x).any() else None, 4),
        "dsr": _fd(_dsr(x, n_trials, periods), 4),
    }


# ---------------------------------------------------------------------------
# Online causal Kalman hedge ratio, OU half-life, innovation variance ratio
# ---------------------------------------------------------------------------
def kalman_hedge_filter(log_y: np.ndarray, log_x: np.ndarray, *, q_alpha: float = KALMAN_PARAMS["q_alpha"],
                        q_beta: float = KALMAN_PARAMS["q_beta"], r_init: float = KALMAN_PARAMS["r_init"],
                        lam_r: float = KALMAN_PARAMS["lam_r"], r_min: float = KALMAN_PARAMS["r_min"],
                        r_max: float = KALMAN_PARAMS["r_max"], p0_alpha: float = KALMAN_PARAMS["p0_alpha"],
                        p0_beta: float = KALMAN_PARAMS["p0_beta"], warmup: int = int(KALMAN_PARAMS["warmup"]),
                        max_gap: int = int(KALMAN_PARAMS["max_gap"])) -> Dict[str, np.ndarray]:
    """Strictly causal 2-state Kalman filter ``y_t = alpha_t + beta_t x_t + eps_t`` on log prices centred on their first valid bar.

    Row t of every output depends only on rows 0..t of the inputs. The innovation ``e_t`` and its variance ``S_t`` use the PRIOR state
    (predict before update); the observation variance is updated AFTER ``z_t`` is emitted, so bar t's z-score never contains bar t's own
    volatility. A non-finite bar is skipped (state carried, output NaN, nothing updated); more than ``max_gap`` consecutive bad bars reset
    the filter. The first ``warmup`` valid bars after a (re)start emit NaN.
    """
    y = np.asarray(log_y, dtype=np.float64)
    x = np.asarray(log_x, dtype=np.float64)
    if y.shape != x.shape or y.ndim != 1:
        raise StatArbInputError("log_y and log_x must be 1-D arrays of equal length")
    for nm, v in (("q_alpha", q_alpha), ("q_beta", q_beta), ("r_init", r_init), ("r_min", r_min), ("r_max", r_max), ("p0_alpha", p0_alpha),
                  ("p0_beta", p0_beta)):
        if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
            raise StatArbInputError(f"{nm}: must be a finite positive number")
    if not (0.0 < lam_r < 1.0):
        raise StatArbInputError("lam_r must be in (0, 1)")
    n = y.shape[0]
    nan = np.full(n, np.nan)
    alpha_p, beta_p, beta_q, e_arr, s_arr, z_arr = nan.copy(), nan.copy(), nan.copy(), nan.copy(), nan.copy(), nan.copy()

    def fresh() -> Tuple[float, float, float, float, float, float]:
        return 0.0, 1.0, p0_alpha, 0.0, p0_beta, r_init       # alpha, beta, P00, P01, P11, R

    a, b, p00, p01, p11, rr = fresh()
    ref_y = ref_x = float("nan")
    seen, gap = 0, 0
    for t in range(n):
        yt, xt = y[t], x[t]
        if not (math.isfinite(yt) and math.isfinite(xt)):
            gap += 1
            if gap > max_gap:
                a, b, p00, p01, p11, rr = fresh()
                ref_y = ref_x = float("nan")
                seen = 0
            continue
        gap = 0
        if not math.isfinite(ref_x):
            ref_y, ref_x = yt, xt
        yc, xc = yt - ref_y, xt - ref_x
        p00 += q_alpha                                            # predict: P = P + Q (random-walk state)
        p11 += q_beta
        e = yc - (a + b * xc)                                     # innovation from the PRIOR state
        hph = p00 + 2.0 * xc * p01 + xc * xc * p11
        s = hph + rr
        seen += 1
        alpha_p[t], beta_p[t] = a, b
        if seen > warmup:
            e_arr[t], s_arr[t], z_arr[t] = e, s, e / math.sqrt(s)
        k0 = (p00 + xc * p01) / s
        k1 = (p01 + xc * p11) / s
        a, b = a + k0 * e, b + k1 * e                             # posterior state
        # Joseph form: P = (I - K H) P (I - K H)^T + R K K^T, with H = [1, xc]
        m00, m01 = 1.0 - k0, -k0 * xc
        m10, m11 = -k1, 1.0 - k1 * xc
        n00 = m00 * (m00 * p00 + m01 * p01) + m01 * (m00 * p01 + m01 * p11) + rr * k0 * k0
        n01 = m10 * (m00 * p00 + m01 * p01) + m11 * (m00 * p01 + m01 * p11) + rr * k1 * k0
        n11 = m10 * (m10 * p00 + m11 * p01) + m11 * (m10 * p01 + m11 * p11) + rr * k1 * k1
        p00, p01, p11 = max(n00, 1e-12), n01, max(n11, 1e-12)
        if seen > warmup:
            beta_q[t] = b
        # lagged adaptive observation variance (used from the NEXT bar only)
        rr = min(max((1.0 - lam_r) * rr + lam_r * max(e * e - 0.5 * hph, r_min), r_min), r_max)
    return {"alpha_prior": alpha_p, "beta_prior": beta_p, "beta_post": beta_q, "e": e_arr, "S": s_arr, "z": z_arr}


def rolling_ou_half_life(e: np.ndarray, window: int = int(SIGNAL_PARAMS["hl_window"])) -> np.ndarray:
    """Causal rolling AR(1) half-life in bars: ``e_k = c + phi e_{k-1} + zeta``, ``HL = -ln 2 / ln(phi)`` for ``0 < phi < 1``.

    Row t uses only ``e[t-window+1 .. t]``. ``phi <= 0`` -> 0.0 (reverts faster than a bar: untradable noise); ``phi >= 1`` -> NaN (not
    mean-reverting); fewer than 80 % finite pairs -> NaN.
    """
    arr = np.asarray(e, dtype=np.float64)
    n = arr.shape[0]
    out = np.full(n, np.nan)
    if window < 10:
        raise StatArbInputError("hl_window must be at least 10 bars")
    for t in range(window, n):
        w = arr[t - window + 1:t + 1]
        lag, cur = w[:-1], w[1:]
        ok = np.isfinite(lag) & np.isfinite(cur)
        if ok.sum() < int(0.8 * (window - 1)):
            continue
        lg, cu = lag[ok], cur[ok]
        lg0 = lg - lg.mean()
        den = float(np.dot(lg0, lg0))
        if den <= 1e-18:
            continue
        phi = float(np.dot(lg0, cu - cu.mean()) / den)
        if phi <= 0.0:
            out[t] = 0.0
        elif phi < 1.0:
            out[t] = -math.log(2.0) / math.log(phi)
    return out


def innovation_variance_ratio(s: np.ndarray, z: np.ndarray, *, lam_base: float = SIGNAL_PARAMS["lam_base"],
                              stress_z: float = SIGNAL_PARAMS["vr_stress_z"], stress_vr: float = SIGNAL_PARAMS["max_vr"]) -> np.ndarray:
    """Causal cointegration-breakdown ratio ``VR_t = S_t / S_base,t-1``. The slow baseline is frozen while stressed, so a sudden hack,
    depeg or regime break cannot hide itself by dragging its own baseline upward."""
    sa = np.asarray(s, dtype=np.float64)
    za = np.asarray(z, dtype=np.float64)
    n = sa.shape[0]
    vr = np.full(n, np.nan)
    base = float("nan")
    for t in range(n):
        st = sa[t]
        if not math.isfinite(st) or st <= 0:
            continue
        if not math.isfinite(base):
            base = st
            vr[t] = 1.0
            continue
        vr[t] = st / base
        stressed = (math.isfinite(za[t]) and abs(za[t]) >= stress_z) or vr[t] >= stress_vr
        if not stressed:
            base = (1.0 - lam_base) * base + lam_base * st
    return vr


# ---------------------------------------------------------------------------
# Position state machine (pure function of the causal signal arrays)
# ---------------------------------------------------------------------------
def pair_positions(z: np.ndarray, e: np.ndarray, s: np.ndarray, beta: np.ndarray, hl: np.ndarray, vr: np.ndarray,
                   slip_y_bp: np.ndarray, slip_x_bp: np.ndarray, *, fee_bp: float = TAKER_BP,
                   params: Optional[Mapping[str, float]] = None) -> np.ndarray:
    """Target side (-1 short spread / 0 flat / +1 long spread) decided at each bar's CLOSE from data up to that bar.

    Enter long spread at ``z <= -entry_z`` (short at ``z >= +entry_z``) only when the OU half-life is inside ``[min_hl, max_hl]``, the
    innovation variance ratio passes, ``beta`` is inside its bounds and the expected reversion pays ``hurdle`` round trips. Exit when
    ``|z|`` falls back inside ``exit_z`` (or crosses), on the stop ``|z| >= stop_z``, a variance-ratio breakdown, a beta excursion, a
    non-finite input, or ``max_hold`` bars. A stop or breakdown starts a ``cooldown``. One position per pair, never flips in one bar.
    """
    p = dict(SIGNAL_PARAMS)
    if params:
        p.update(params)
    n = len(z)
    pos = np.zeros(n, dtype=np.int8)
    side, held, cool = 0, 0, 0
    for t in range(n):
        zt, bt = z[t], beta[t]
        fin = math.isfinite(zt) and math.isfinite(bt) and math.isfinite(e[t]) and math.isfinite(s[t])
        blocked = cool > 0                                      # a stop or breakdown blocks exactly ``cooldown`` following bars
        if blocked:
            cool -= 1
        if side != 0:
            held += 1
            sz = side * zt if fin else float("nan")
            broken = (not fin) or (math.isfinite(vr[t]) and vr[t] > p["max_vr"]) or not (p["beta_lo"] <= bt <= p["beta_hi"])
            stopped = fin and sz <= -p["stop_z"]
            if broken or stopped or (fin and sz >= -p["exit_z"]) or held >= p["max_hold"]:
                if broken or stopped:
                    cool = int(p["cooldown"])
                side, held = 0, 0
        elif fin and not blocked:
            hl_ok = math.isfinite(hl[t]) and p["min_hl"] <= hl[t] <= p["max_hl"]
            vr_ok = math.isfinite(vr[t]) and vr[t] <= p["max_vr"]
            b_ok = p["beta_lo"] <= bt <= p["beta_hi"]
            if hl_ok and vr_ok and b_ok and p["entry_z"] <= abs(zt) < p["stop_z"]:
                ny, nx = 1.0 / (1.0 + bt), bt / (1.0 + bt)
                sy = slip_y_bp[t] if math.isfinite(slip_y_bp[t]) else SLIP_ALT_BP
                sx = slip_x_bp[t] if math.isfinite(slip_x_bp[t]) else SLIP_ALT_BP
                rt_cost_bp = 2.0 * (fee_bp + ny * sy + nx * sx)               # per $1 of gross notional, both legs, in and out
                rev_bp = max(0.0, abs(e[t]) - p["exit_z"] * math.sqrt(s[t])) / (1.0 + bt) * 1e4
                if rev_bp >= p["hurdle"] * rt_cost_bp:
                    side, held = (-1 if zt > 0 else 1), 0
        pos[t] = side
    return pos


def extract_trades(pos: np.ndarray) -> List[Tuple[int, int, int]]:
    """``[(entry_bar, exit_bar, side)]``: decision bars at which the position opened / closed. An open position is closed at the last bar."""
    trades: List[Tuple[int, int, int]] = []
    n = len(pos)
    cur, a = 0, -1
    for t in range(n):
        v = int(pos[t])
        if cur == 0 and v != 0:
            cur, a = v, t
        elif cur != 0 and v == 0:
            trades.append((a, t, cur))
            cur, a = 0, -1
    if cur != 0 and n - 1 > a:
        trades.append((a, n - 1, cur))
    return trades


def signal_stack(log_y: np.ndarray, log_x: np.ndarray) -> np.ndarray:
    """The full decision pipeline as one pure function (the object of the causal proof). Columns: z, beta_post, half_life, vr, position."""
    kf = kalman_hedge_filter(log_y, log_x)
    hl = rolling_ou_half_life(kf["e"])
    vr = innovation_variance_ratio(kf["S"], kf["z"])
    slip = np.full(len(kf["z"]), 0.5 * (SLIP_TOP_BP + SLIP_ALT_BP))
    pos = pair_positions(kf["z"], kf["e"], kf["S"], kf["beta_post"], hl, vr, slip, slip)
    return np.column_stack([kf["z"], kf["beta_post"], hl, vr, pos.astype(np.float64)])


def leaky_signal_stack(log_y: np.ndarray, log_x: np.ndarray) -> np.ndarray:
    """DELIBERATELY LEAKY negative control: the z-score uses the full-sample mean and standard deviation of the innovation, i.e. the future.
    The causal proof must reject it; a proof that passes it is vacuous."""
    kf = kalman_hedge_filter(log_y, log_x)
    e = kf["e"]
    fin = np.isfinite(e)
    z = np.full_like(e, np.nan)
    if fin.sum() > 3 and np.nanstd(e) > 0:
        z[fin] = (e[fin] - np.nanmean(e)) / np.nanstd(e)
    hl = rolling_ou_half_life(e)
    vr = innovation_variance_ratio(kf["S"], z)
    slip = np.full(len(z), 0.5 * (SLIP_TOP_BP + SLIP_ALT_BP))
    pos = pair_positions(z, e, kf["S"], kf["beta_post"], hl, vr, slip, slip)
    return np.column_stack([z, kf["beta_post"], hl, vr, pos.astype(np.float64)])


# ---------------------------------------------------------------------------
# Exact Decimal cost model (the wire contract for costs)
# ---------------------------------------------------------------------------
def decimal_round_trip_cost_bp(fee_in_bp: Any, fee_out_bp: Any, slip_y_bp: Any, slip_x_bp: Any, beta: Any) -> Decimal:
    """Round-trip cost of one pair trade in bp of GROSS notional: both legs pay a fee and slippage on entry and on exit.

    Leg notionals per $1 gross are ``1 / (1 + beta)`` (Y) and ``beta / (1 + beta)`` (X). Exact ``Decimal``; every input is validated.
    """
    fi, fo = _nonneg(fee_in_bp, "fee_in_bp"), _nonneg(fee_out_bp, "fee_out_bp")
    sy, sx = _nonneg(slip_y_bp, "slip_y_bp"), _nonneg(slip_x_bp, "slip_x_bp")
    b = _d(beta, "beta")
    if b <= _Z:
        raise StatArbInputError("beta: must be > 0")
    ny, nx = _ONE / (_ONE + b), b / (_ONE + b)
    return (fi + fo) + 2 * (ny * sy + nx * sx)


def decimal_funding_carry_bp_per_day(rate_long_leg_per_day: Any, rate_short_leg_per_day: Any, beta: Any) -> Decimal:
    """Net funding carry of a LONG-spread position (long Y, short beta*X) in bp of gross notional per day.

    A long pays a positive rate and a short receives it (docs/GROUND_TRUTH.md section 1.1), so the carry is
    ``(-rate_Y * nY + rate_X * nX)`` with ``nY = 1/(1+beta)`` and ``nX = beta/(1+beta)``. Rates are per-day fractions.
    """
    ry, rx = _d(rate_long_leg_per_day, "rate_long_leg_per_day"), _d(rate_short_leg_per_day, "rate_short_leg_per_day")
    b = _d(beta, "beta")
    if b <= _Z:
        raise StatArbInputError("beta: must be > 0")
    ny, nx = _ONE / (_ONE + b), b / (_ONE + b)
    return (-ry * ny + rx * nx) * _TEN4


# ---------------------------------------------------------------------------
# P&L engine (exact share-based accounting on daily bars)
# ---------------------------------------------------------------------------
def simulate_pair_returns(trades: Sequence[Tuple[int, int, int]], beta: np.ndarray, py: np.ndarray, px: np.ndarray, fy: np.ndarray,
                          fx: np.ndarray, slip_y_bp: np.ndarray, slip_x_bp: np.ndarray, *, fee_in_bp: float = TAKER_BP,
                          fee_out_bp: float = TAKER_BP, slip_mult_in: float = 1.0, slip_mult_out: float = 1.0, delay: int = 0,
                          sides: Optional[Sequence[int]] = None) -> Tuple[np.ndarray, Dict[str, int]]:
    """Daily net returns per $1 of gross notional for a list of trades decided at bar closes.

    A trade decided at bar ``a`` fills at that bar's close (``delay`` adds bars of latency), earns the following days' price moves and the
    funding of both legs (long pays a positive rate, short receives), and pays fee plus slippage on both legs on entry and on exit. Weights
    are fixed at entry (share counts do not rebalance). A held position whose next price or funding print is missing is flattened at the
    last good close (fail closed). Returns are booked on the day earned.
    """
    n = len(py)
    ret = np.zeros(n)
    stats = {"trades": 0, "forced_exits": 0, "dropped_after_delay": 0}
    for i, (a0, b0, sd0) in enumerate(trades):
        sd = int(sides[i]) if sides is not None else int(sd0)
        a, b = a0 + delay, b0 + delay
        if a >= n - 1:
            stats["dropped_after_delay"] += 1
            continue
        b = min(b, n - 1)
        bt = beta[a0]
        if not (math.isfinite(bt) and bt > 0 and math.isfinite(py[a]) and math.isfinite(px[a]) and py[a] > 0 and px[a] > 0):
            stats["forced_exits"] += 1
            continue
        ny, nx = 1.0 / (1.0 + bt), bt / (1.0 + bt)
        sy_sh, sx_sh = sd * ny / py[a], -sd * nx / px[a]
        sl_y = slip_y_bp[a] if math.isfinite(slip_y_bp[a]) else SLIP_ALT_BP
        sl_x = slip_x_bp[a] if math.isfinite(slip_x_bp[a]) else SLIP_ALT_BP
        ret[a] -= (ny * (fee_in_bp + slip_mult_in * sl_y) + nx * (fee_in_bp + slip_mult_in * sl_x)) / 1e4
        end = a
        forced = False
        for u in range(a + 1, b + 1):
            if not (math.isfinite(py[u]) and math.isfinite(px[u]) and math.isfinite(fy[u]) and math.isfinite(fx[u])):
                forced = True
                break
            dy, dx = py[u] - py[u - 1], px[u] - px[u - 1]
            fund = sy_sh * py[u - 1] * fy[u] + sx_sh * px[u - 1] * fx[u]
            ret[u] += sy_sh * dy + sx_sh * dx - fund
            end = u
        if forced:
            stats["forced_exits"] += 1
        sl_y = slip_y_bp[end] if math.isfinite(slip_y_bp[end]) else SLIP_ALT_BP
        sl_x = slip_x_bp[end] if math.isfinite(slip_x_bp[end]) else SLIP_ALT_BP
        ret[end] -= (abs(sy_sh) * py[end] * (fee_out_bp + slip_mult_out * sl_y) + abs(sx_sh) * px[end] * (fee_out_bp + slip_mult_out * sl_x)) / 1e4
        stats["trades"] += 1
    return ret, stats


# ---------------------------------------------------------------------------
# Real-data loaders (read-only, clipped at DEV_END so the sealed holdout never enters memory)
# ---------------------------------------------------------------------------
_PANEL_CACHE: Dict[str, Dict[str, Any]] = {}


def _clip_series(s: pd.Series) -> pd.Series:
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[(s.index >= STUDY_START) & (s.index <= DEV_END)]


def _pivot_clipped(path: Path, value: str) -> Optional[pd.DataFrame]:
    try:
        d = pd.read_parquet(path, columns=["time", "coin", value])
    except (OSError, ValueError, KeyError):
        return None
    d["time"] = pd.to_datetime(d["time"])
    d = d[(d["time"] >= STUDY_START) & (d["time"] <= DEV_END)]
    if d.empty:
        return None
    return d.pivot_table(index="time", columns="coin", values=value, aggfunc="last").sort_index()


def load_hl_dev_panel(data: Path, coins: Sequence[str]) -> Optional[Dict[str, Any]]:
    """Hyperliquid's own daily closes, USD volume and funding for ``coins`` inside the development window only.

    * A candle before the coin traded on Hyperliquid (first positive daily volume) is masked, not a tradable price.
    * Funding is the bulk record's annualised rate divided by 365 (per day, per unit notional).
    * The slippage rank is the trailing-30-day mean USD volume rank among ALL core perps in the lake, lagged one day.
    """
    key = f"{data}|{','.join(sorted(coins))}"
    if key in _PANEL_CACHE:
        return _PANEL_CACHE[key]
    stats_dir = data / "hl" / "stats"
    vol = _pivot_clipped(stats_dir / "daily_usd_volume_by_coin.parquet", "daily_usd_volume")
    fund = _pivot_clipped(stats_dir / "funding_rate.parquet", "sum_funding")
    if vol is None or fund is None:
        return None
    idx = pd.date_range(STUDY_START, DEV_END, freq="D")
    vol = vol.reindex(idx)
    fund = (fund.reindex(idx)) / 365.0
    closes: Dict[str, pd.Series] = {}
    for c in coins:
        p = data / "hl" / "d1" / f"{c}.parquet"
        try:
            if p.is_file() and c in vol.columns:
                closes[c] = HG.guard_read(_clip_series(pd.read_parquet(p, columns=["c"])["c"].astype("float64")), HOLDOUT_GUARD_PURPOSE,
                                          p, root=data).reindex(idx)
        except (OSError, ValueError, KeyError):
            continue
    if not closes:
        return None
    P = pd.DataFrame(closes)
    traded = (vol[list(P.columns)].fillna(0) > 0).cummax()
    P = P.where(traded)
    perps = [c for c in vol.columns if "@" not in str(c) and ":" not in str(c) and "/" not in str(c)]
    adv = vol[perps].fillna(0.0).rolling(RANK_WINDOW, min_periods=10).mean().shift(1)
    rk = adv.rank(axis=1, ascending=False)
    top = (rk <= TOP_RANK)
    top_mask = top.reindex(columns=P.columns).fillna(False).astype(bool).to_numpy()
    slip = pd.DataFrame(np.where(top_mask, SLIP_TOP_BP, SLIP_ALT_BP), index=idx, columns=P.columns)
    out = {"index": idx, "P": P, "F": fund.reindex(columns=P.columns), "SLIP": slip}
    _PANEL_CACHE[key] = out
    return out


# ---------------------------------------------------------------------------
# The study: pair-by-pair, equal-risk basket, stress variants, controls and proof
# ---------------------------------------------------------------------------
def _pair_signal_arrays(panel: Mapping[str, Any], y: str, x: str) -> Optional[Dict[str, np.ndarray]]:
    P, F, SL = panel["P"], panel["F"], panel["SLIP"]
    if y not in P.columns or x not in P.columns:
        return None
    py, px = P[y].to_numpy(dtype=np.float64), P[x].to_numpy(dtype=np.float64)
    if int(np.isfinite(py).sum()) < 120 or int(np.isfinite(px).sum()) < 120:
        return None
    with np.errstate(divide="ignore", invalid="ignore"):
        ly = np.where(py > 0, np.log(py), np.nan)
        lx = np.where(px > 0, np.log(px), np.nan)
    kf = kalman_hedge_filter(ly, lx)
    hl = rolling_ou_half_life(kf["e"])
    vr = innovation_variance_ratio(kf["S"], kf["z"])
    sly, slx = SL[y].to_numpy(dtype=np.float64), SL[x].to_numpy(dtype=np.float64)
    pos = pair_positions(kf["z"], kf["e"], kf["S"], kf["beta_post"], hl, vr, sly, slx)
    return {"py": py, "px": px, "ly": ly, "lx": lx, "fy": F[y].to_numpy(dtype=np.float64), "fx": F[x].to_numpy(dtype=np.float64),
            "sly": sly, "slx": slx, "z": kf["z"], "e": kf["e"], "S": kf["S"], "beta": kf["beta_post"], "hl": hl, "vr": vr, "pos": pos}


def _variant_returns(sig: Mapping[str, np.ndarray], trades: Sequence[Tuple[int, int, int]], variant: str,
                     sides: Optional[Sequence[int]] = None) -> Tuple[np.ndarray, Dict[str, int]]:
    cfg = {
        "primary": dict(fee_in_bp=TAKER_BP, fee_out_bp=TAKER_BP),
        "double_cost": dict(fee_in_bp=STRESS_TAKER_BP, fee_out_bp=STRESS_TAKER_BP, slip_mult_in=2.0, slip_mult_out=2.0),
        "late_1bar": dict(fee_in_bp=TAKER_BP, fee_out_bp=TAKER_BP, delay=1),
        "maker_entry_upper_bound": dict(fee_in_bp=MAKER_BP, fee_out_bp=TAKER_BP, slip_mult_in=0.0),
        "before_cost": dict(fee_in_bp=0.0, fee_out_bp=0.0, slip_mult_in=0.0, slip_mult_out=0.0),   # funding still charged: isolates the signal
    }[variant]
    return simulate_pair_returns(trades, sig["beta"], sig["py"], sig["px"], sig["fy"], sig["fx"], sig["sly"], sig["slx"], sides=sides, **cfg)


def _unit_spread_vol(sig: Mapping[str, np.ndarray]) -> np.ndarray:
    """Trailing (lagged one bar) volatility of the pair's unit-gross spread return; side-independent, used for the equal-risk weights."""
    py, px, beta = sig["py"], sig["px"], sig["beta"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ry = np.concatenate([[np.nan], py[1:] / py[:-1] - 1.0])
        rx = np.concatenate([[np.nan], px[1:] / px[:-1] - 1.0])
    b_prev = np.concatenate([[np.nan], beta[:-1]])
    ur = (1.0 / (1.0 + b_prev)) * ry - (b_prev / (1.0 + b_prev)) * rx
    sd = pd.Series(ur).rolling(VOL_WINDOW, min_periods=VOL_WINDOW // 2).std().shift(1)
    return sd.to_numpy(dtype=np.float64)


def _basket_series(pair_rets: Mapping[str, np.ndarray], vols: Mapping[str, np.ndarray], n: int) -> Tuple[np.ndarray, np.ndarray]:
    """Equal-risk basket: capital in each pair proportional to 1 / trailing spread vol (known one bar earlier); weights sum to one over
    pairs with a usable vol. Returns (basket_returns, active_pair_count)."""
    names = sorted(pair_rets)
    inv = np.full((n, len(names)), np.nan)
    for j, nm in enumerate(names):
        v = vols[nm]
        with np.errstate(divide="ignore", invalid="ignore"):
            inv[:, j] = np.where(np.isfinite(v) & (v > 0), 1.0 / v, np.nan)
    tot = np.nansum(inv, axis=1)
    w = np.where(tot[:, None] > 0, np.nan_to_num(inv) / np.where(tot[:, None] > 0, tot[:, None], 1.0), 0.0)
    rets = np.column_stack([pair_rets[nm] for nm in names]) if names else np.zeros((n, 0))
    return (w * rets).sum(axis=1), (w > 0).sum(axis=1)


def _split_stats(idx: pd.DatetimeIndex, r: np.ndarray, start_i: int, n_trials: int) -> Dict[str, Any]:
    r = np.asarray(r, dtype=np.float64)
    live = np.zeros(len(r), dtype=bool)
    live[start_i:] = True
    oos = np.asarray(idx >= OOS_BOUNDARY)
    out = {"full_dev": _period_stats(r[live], n_trials), "in_sample": _period_stats(r[live & ~oos], n_trials),
           "out_of_sample": _period_stats(r[live & oos], n_trials)}
    return out


def _sh(block: Optional[Mapping[str, Any]]) -> Optional[Decimal]:
    return None if not block else block.get("sharpe")


def _pair_result(spec: Mapping[str, str], sig: Mapping[str, np.ndarray], idx: pd.DatetimeIndex, n_trials: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    trades = extract_trades(sig["pos"])
    first_valid = int(np.argmax(np.isfinite(sig["z"]))) if np.isfinite(sig["z"]).any() else len(idx)
    variants: Dict[str, np.ndarray] = {}
    vstats: Dict[str, Dict[str, int]] = {}
    for v in ("primary", "double_cost", "late_1bar", "maker_entry_upper_bound", "before_cost"):
        variants[v], vstats[v] = _variant_returns(sig, trades, v)
    days_live = max(0, len(idx) - first_valid)
    enough = days_live >= MIN_STATS_DAYS
    zv, hlv, vrv, bv = sig["z"], sig["hl"], sig["vr"], sig["beta"]
    with np.errstate(invalid="ignore"):
        f_z = np.isfinite(zv) & (np.abs(zv) >= SIGNAL_PARAMS["entry_z"]) & (np.abs(zv) < SIGNAL_PARAMS["stop_z"])
        f_hl = f_z & np.isfinite(hlv) & (hlv >= SIGNAL_PARAMS["min_hl"]) & (hlv <= SIGNAL_PARAMS["max_hl"])
        f_vr = f_hl & np.isfinite(vrv) & (vrv <= SIGNAL_PARAMS["max_vr"])
        f_b = f_vr & np.isfinite(bv) & (bv >= SIGNAL_PARAMS["beta_lo"]) & (bv <= SIGNAL_PARAMS["beta_hi"])
    funnel = {"bars_with_signal": int(np.isfinite(zv).sum()), "z_in_entry_band": int(f_z.sum()), "and_half_life_ok": int(f_hl.sum()),
              "and_variance_ratio_ok": int(f_vr.sum()), "and_beta_in_bounds": int(f_b.sum()), "entries": len(trades),
              "note": "bar counts (a run of consecutive bars counts each bar); entries also need the cost gate and an empty book"}
    res: Dict[str, Any] = {
        "pair": spec["pair"], "y": spec["y"], "x": spec["x"], "ecosystem": spec["ecosystem"],
        "status": "BACKTESTED" if enough else "INSUFFICIENT_HISTORY_COUNTS_ONLY",
        "first_signal_date": (idx[first_valid].strftime("%Y-%m-%d") if first_valid < len(idx) else None), "days_with_signal": int(days_live),
        "trades": len(trades), "oos_trades": int(sum(1 for a, _, _ in trades if idx[a] >= OOS_BOUNDARY)),
        "avg_hold_days": _fd(float(np.mean([b - a for a, b, _ in trades])) if trades else None, 3),
        "forced_exits": int(vstats["primary"]["forced_exits"]), "entry_funnel": funnel,
        "gate_open_pct": _fd(float(np.mean(((sig["hl"] >= SIGNAL_PARAMS["min_hl"]) & (sig["hl"] <= SIGNAL_PARAMS["max_hl"]) &
                                            (sig["vr"] <= SIGNAL_PARAMS["max_vr"]))[first_valid:])) * 100.0 if days_live else None, 2),
        "median_half_life_days": _fd(float(np.nanmedian(sig["hl"][first_valid:])) if days_live and np.isfinite(sig["hl"][first_valid:]).any() else None, 3),
        "median_beta": _fd(float(np.nanmedian(sig["beta"][first_valid:])) if days_live and np.isfinite(sig["beta"][first_valid:]).any() else None, 4),
    }
    if enough:
        res.update(_split_stats(idx, variants["primary"], first_valid, n_trials))
        res["double_cost_sharpe"] = _sh(_period_stats(variants["double_cost"][first_valid:], n_trials))
        res["late_1bar_sharpe"] = _sh(_period_stats(variants["late_1bar"][first_valid:], n_trials))
        res["maker_entry_upper_bound_sharpe"] = _sh(_period_stats(variants["maker_entry_upper_bound"][first_valid:], n_trials))
        res["before_cost_sharpe"] = _sh(_period_stats(variants["before_cost"][first_valid:], n_trials))
    return res, {"trades": trades, "variants": variants, "first_valid": first_valid}


def _control_returns(sig: Mapping[str, np.ndarray], trades: Sequence[Tuple[int, int, int]], seed: int, draws: int) -> List[np.ndarray]:
    """Random-side control: the SAME entries and exits, each trade's side drawn at random (HL_EDGE convention); one return series per draw."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(draws):
        sides = rng.choice(np.array([-1, 1]), size=len(trades)) if trades else np.zeros(0, dtype=int)
        out.append(_variant_returns(sig, trades, "primary", sides=sides)[0])
    return out


def run_study(panel: Mapping[str, Any], pairs: Sequence[Mapping[str, str]], *, n_trials: Optional[int] = None) -> Dict[str, Any]:
    """Full development study on a loaded HL panel. Pure given the panel; nothing outside ``[STUDY_START, DEV_END]`` can be in it."""
    idx: pd.DatetimeIndex = panel["index"]
    n_trials = int(n_trials if n_trials is not None else REGISTRY_TRIALS + len(pairs))
    pair_blocks: List[Dict[str, Any]] = []
    sigs: Dict[str, Dict[str, np.ndarray]] = {}
    internals: Dict[str, Dict[str, Any]] = {}
    skipped: List[Dict[str, str]] = []
    for spec in pairs:
        sig = _pair_signal_arrays(panel, spec["y"], spec["x"])
        if sig is None:
            skipped.append({"pair": spec["pair"], "reason": "NO_HL_HISTORY_IN_DEVELOPMENT_WINDOW"})
            continue
        block, internal = _pair_result(spec, sig, idx, n_trials)
        pair_blocks.append(block)
        sigs[spec["pair"]] = sig
        internals[spec["pair"]] = internal
    n = len(idx)
    names = sorted(sigs)
    vols = {nm: _unit_spread_vol(sigs[nm]) for nm in names}
    basket: Dict[str, Any] = {"pairs_in_basket": len(names)}
    if names:
        series: Dict[str, np.ndarray] = {}
        active = np.zeros(n, dtype=int)
        for v in ("primary", "double_cost", "late_1bar", "maker_entry_upper_bound", "before_cost"):
            series[v], act = _basket_series({nm: internals[nm]["variants"][v] for nm in names}, vols, n)
            if v == "primary":
                active = act
        live_i = int(np.argmax(active > 0)) if (active > 0).any() else n
        stats = _split_stats(idx, series["primary"], live_i, n_trials)
        controls = []
        draws = _control_draws(sigs, internals, names)
        for d in range(N_CONTROLS):
            cs, _ = _basket_series({nm: draws[nm][d] for nm in names}, vols, n)
            controls.append(_sharpe(cs[live_i:]))
        cfin = np.array([c for c in controls if c is not None], dtype=np.float64)
        total_trades = int(sum(len(internals[nm]["trades"]) for nm in names))
        oos_trades = int(sum(1 for nm in names for a, _, _ in internals[nm]["trades"] if idx[a] >= OOS_BOUNDARY))
        holds = [b - a for nm in names for a, b, _ in internals[nm]["trades"]]
        basket.update(stats)
        basket.update({
            "first_day": idx[live_i].strftime("%Y-%m-%d") if live_i < n else None, "days": int(n - live_i), "total_trades": total_trades,
            "oos_trades": oos_trades, "avg_hold_days": _fd(float(np.mean(holds)) if holds else None, 3),
            "mean_active_pairs": _fd(float(active[live_i:].mean()) if live_i < n else None, 3),
            "mean_pairs_in_position_pct": _fd(float(np.mean([np.mean(sigs[nm]["pos"][live_i:] != 0) for nm in names])) * 100.0, 2),
            "double_cost_sharpe": _sh(_period_stats(series["double_cost"][live_i:], n_trials)),
            "late_1bar_sharpe": _sh(_period_stats(series["late_1bar"][live_i:], n_trials)),
            "maker_entry_upper_bound_sharpe": _sh(_period_stats(series["maker_entry_upper_bound"][live_i:], n_trials)),
            "before_cost_sharpe": _sh(_period_stats(series["before_cost"][live_i:], n_trials)),
            "random_side_control": {"draws": int(cfin.size), "mean_sharpe": _fd(float(cfin.mean()) if cfin.size else None, 4),
                                    "p95_sharpe": _fd(float(np.percentile(cfin, 95)) if cfin.size else None, 4)},
        })
        for pb in pair_blocks:
            nm = pb["pair"]
            cs_p = [_sharpe(draws[nm][d][internals[nm]["first_valid"]:]) for d in range(N_CONTROLS)]
            cs_p = np.array([c for c in cs_p if c is not None], dtype=np.float64)
            pb["random_side_control_mean_sharpe"] = _fd(float(cs_p.mean()) if cs_p.size else None, 4)
    verdict = _verdict(basket)
    return {"pairs": pair_blocks, "skipped_pairs": skipped, "basket": basket, "verdict": verdict, "trial_count": n_trials}


def _control_draws(sigs: Mapping[str, Mapping[str, np.ndarray]], internals: Mapping[str, Mapping[str, Any]], names: Sequence[str]) -> Dict[str, List[np.ndarray]]:
    return {nm: _control_returns(sigs[nm], internals[nm]["trades"], PAIR_SEED + 17 * j, N_CONTROLS) for j, nm in enumerate(names)}


def _verdict(basket: Mapping[str, Any]) -> Dict[str, Any]:
    """One machine-derived verdict. The bar is fixed before the run and never relaxed to produce a positive one."""
    if not basket.get("full_dev"):
        return {"edge_status": "NO_BACKTEST", "pass_bar": {"passed": False, "checks": {}}, "reasons": ["No pair had history in the window."]}
    fd, oo = basket["full_dev"], basket["out_of_sample"]
    ctrl = basket["random_side_control"]["mean_sharpe"]
    checks = {
        "full_dev_net_sharpe_ge_0_75": bool(_sh(fd) is not None and _sh(fd) >= Decimal(str(BAR_FULL_DEV_SHARPE))),
        "oos_net_sharpe_ge_0_5": bool(_sh(oo) is not None and _sh(oo) >= Decimal(str(BAR_OOS_SHARPE))),
        "one_bar_late_sharpe_positive": bool(basket["late_1bar_sharpe"] is not None and basket["late_1bar_sharpe"] > _Z),
        "double_cost_sharpe_positive": bool(basket["double_cost_sharpe"] is not None and basket["double_cost_sharpe"] > _Z),
        "beats_random_side_control": bool(_sh(fd) is not None and ctrl is not None and _sh(fd) > ctrl),
        "trades_ge_30": bool(basket["total_trades"] >= BAR_MIN_TRADES),
    }
    passed = all(checks.values())
    reasons: List[str] = []
    if passed:
        reasons.append("The development bar is cleared; this earns a registered forward paper run, never capital.")
    else:
        failed = sorted(k for k, v in checks.items() if not v)
        reasons.append("Failed pre-registered checks: " + ", ".join(failed) + ".")
        reasons.append("The registry already records pairs_arb (245), xa_pairs / xa_pairs_gated (254, 255), pca_statarb (76) and hl_statarb "
                       "failing after cost; this result is reported as measured and no threshold was moved.")
    mk = basket.get("maker_entry_upper_bound_sharpe")
    reasons.append("The maker-entry variant is an optimistic upper bound: daily bars cannot model queue position or adverse selection"
                   + (f" (measured upper bound Sharpe {mk})." if mk is not None else "."))
    return {"edge_status": "PASSES_DEV_BAR_FORWARD_ONLY" if passed else "FAILS_PRE_REGISTERED_BAR",
            "pass_bar": {"passed": passed, "checks": checks, "full_dev_sharpe_bar": _fd(BAR_FULL_DEV_SHARPE, 2), "oos_sharpe_bar": _fd(BAR_OOS_SHARPE, 2),
                         "min_trades": BAR_MIN_TRADES},
            "reasons": reasons}


# ---------------------------------------------------------------------------
# Synthetic fixture (engine and proof only: NEVER used to report a Sharpe or a return)
# ---------------------------------------------------------------------------
def synthetic_cointegrated_pair(n: int = 520, seed: int = 7, beta: float = 1.3, phi: float = 0.92, sigma: float = 0.02) -> Tuple[np.ndarray, np.ndarray]:
    """Log prices with a known hedge ratio and an AR(1) (OU) spread. Deterministic. A test fixture, not a market."""
    rng = np.random.default_rng(seed)
    x = np.cumsum(rng.normal(0.0, 0.025, n)) + 4.0
    spread = np.zeros(n)
    for t in range(1, n):
        spread[t] = phi * spread[t - 1] + rng.normal(0.0, sigma)
    return 0.3 + beta * x + spread, x


def _proof_block(study_inputs: Optional[Tuple[np.ndarray, np.ndarray]], origin: str) -> Dict[str, Any]:
    if study_inputs is None:
        ly, lx = synthetic_cointegrated_pair()
        origin = "SYNTHETIC_FIXTURE"
    else:
        ly, lx = study_inputs
    pf = causal_proof(signal_stack, {"log_y": ly, "log_x": lx}, event_col=4, origin=origin)
    leaky = causal_proof(leaky_signal_stack, {"log_y": ly, "log_x": lx}, event_col=4, origin=origin)
    pf["leaky_pipeline_detected"] = bool(leaky["mismatched_cuts"] > 0)         # a real prefix-digest mismatch on the leaky pipeline
    pf["leaky_pipeline_mismatched_cuts"] = leaky["mismatched_cuts"]
    pf["causal_and_controls_ok"] = bool(pf["passed"] and pf["negative_control_detected"] and pf["leaky_pipeline_detected"])
    return pf


# ---------------------------------------------------------------------------
# Snapshot and verifier
# ---------------------------------------------------------------------------
_STUDY_CACHE: Dict[str, Dict[str, Any]] = {}


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return time.time_ns() // 1_000_000
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (epoch milliseconds)")
    return now_ms


def _audit_baseline(state: Optional[Path]) -> Dict[str, Any]:
    """The audit's own P14 row (read-only), so the snapshot states what gap it answers. Missing or malformed -> unavailable."""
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


def build_hl_kalman_statarb_snapshot(*, data_dir: Any = None, state_dir: Any = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Build the sealed P14 snapshot. Read-only and fully offline.

    ``data_dir`` / ``state_dir`` default to the repository's own ``data`` / ``state``, or the main checkout's when running inside a git
    worktree (``APEX_DATA_DIR`` / ``APEX_STATE_DIR`` override). Missing data degrades to the engine-and-proof-only form: no return or
    Sharpe is ever produced from synthetic data.
    """
    now = _normalize_now_ms(now_ms)
    data = _discover_dir(data_dir, "APEX_DATA_DIR", "data")
    state = _discover_dir(state_dir, "APEX_STATE_DIR", "state")
    if state is not None and any(part in _FORBIDDEN_STATE_PARTS for part in state.parts):
        state = None
    uni = load_hl_universe(data)
    candidates = list(CANDIDATE_PAIRS) + list(SCREEN_DECOYS)
    screen = screen_pairs(candidates, uni["coins"])
    real_pairs = [p for p in screen["accepted"]]
    study: Dict[str, Any] = {"status": "NO_LOCAL_DATA_ENGINE_BUILT_ONLY", "backtested": False}
    proof_inputs: Optional[Tuple[np.ndarray, np.ndarray]] = None
    verdict: Dict[str, Any] = {"edge_status": "NO_LOCAL_DATA_ENGINE_BUILT_ONLY", "pass_bar": {"passed": False, "checks": {}},
                               "reasons": ["No Hyperliquid daily lake was available; the engine and its causal proof ran on a fixture only."]}
    if data is not None and uni["verified_against_lake"] and real_pairs:
        coins = sorted({c for p in real_pairs for c in (p["y"], p["x"])})
        ck = f"{data}|{','.join(coins)}"
        if ck not in _STUDY_CACHE:
            panel = load_hl_dev_panel(data, coins)
            if panel is not None:
                res = run_study(panel, real_pairs)
                best = max(res["pairs"], key=lambda r: (r["trades"], r["pair"]), default=None)
                pi = None
                if best is not None:
                    sg = _pair_signal_arrays(panel, best["y"], best["x"])
                    if sg is not None:
                        pi = (sg["ly"], sg["lx"])
                _STUDY_CACHE[ck] = {"res": res, "proof_inputs": pi}
            else:
                _STUDY_CACHE[ck] = {"res": None, "proof_inputs": None}
        cached = copy.deepcopy(_STUDY_CACHE[ck])
        if cached["res"] is not None:
            study = {"status": "REAL_DATA_DEVELOPMENT_BACKTEST", "backtested": True, **{k: v for k, v in cached["res"].items() if k != "verdict"}}
            verdict = cached["res"]["verdict"]
            proof_inputs = cached["proof_inputs"]
    proof = _proof_block(proof_inputs, "REAL_DATA")
    backtested = bool(study.get("backtested"))
    basket = study.get("basket", {}) if backtested else {}
    n_trades = int(basket.get("total_trades", 0)) if backtested else 0
    headline = (f"{len(screen['accepted'])} of {len(candidates)} candidate pairs have both legs on Hyperliquid; "
                + (f"the equal-risk basket of {basket.get('pairs_in_basket', 0)} pairs made {n_trades} trades on HL's own daily bars "
                   f"({STUDY_START.date()} to {DEV_END.date()}) and its verdict is {verdict['edge_status']}."
                   if backtested else "no local Hyperliquid lake was available, so nothing was backtested.")
                + " A pass would earn a forward paper run, never capital.")
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "pillar_id": PILLAR_ID, "generated_at_ms": now, "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "hard_lines_1_5_clean": True,
        "offline_only": True,
        "data_lake": {"present": data is not None, "state_present": state is not None, "logical_root": "data",
                      "study_window": {"start": STUDY_START.strftime("%Y-%m-%d"), "end": DEV_END.strftime("%Y-%m-%d")}, "sealed_from": SEALED_FROM,
                      "oos_boundary": OOS_BOUNDARY.strftime("%Y-%m-%d"),
                      "note": "Hyperliquid's own daily candles, USD volume and funding; bars from the sealed date on are never read."},
        "audit_baseline": _audit_baseline(state),
        "universe": {"source": uni["source"], "verified_against_lake": uni["verified_against_lake"], "perp_count": len(uni["coins"]),
                     "delisted_excluded": list(uni["delisted_excluded"]), "survivor_bias": True,
                     "survivor_bias_note": "The universe is who is listed on Hyperliquid today; pairs are ecosystem ties fixed before any return was computed."},
        "pair_screen": {"candidates_total": len(candidates), "accepted": screen["accepted"], "rejected": screen["rejected"],
                        "accepted_count": len(screen["accepted"]), "rejected_count": len(screen["rejected"])},
        "model": {"filter": "2-state Kalman on centred log prices, random-walk state, Joseph-form covariance, lagged adaptive observation variance",
                  "kalman_params": {k: _fd(v, 8) for k, v in KALMAN_PARAMS.items()},
                  "signal_params": {k: _fd(v, 6) for k, v in SIGNAL_PARAMS.items()},
                  "decision": "at the bar close from data up to and including that bar; the position earns the next bar's return and funding",
                  "sizing": "per $1 of gross notional; Y leg 1/(1+beta), X leg beta/(1+beta); weights fixed at entry; equal-risk basket by inverse trailing spread vol"},
        "costs": {"taker_bp": _fd(TAKER_BP, 2), "maker_bp": _fd(MAKER_BP, 2), "stress_taker_bp": _fd(STRESS_TAKER_BP, 2),
                  "stress_maker_bp": _fd(STRESS_MAKER_BP, 2), "slippage_top10_bp": _fd(SLIP_TOP_BP, 2), "slippage_other_bp": _fd(SLIP_ALT_BP, 2),
                  "funding": "both legs, hourly settlement summed per day from the HL bulk record; long pays a positive rate, short receives",
                  "maker_entry_variant": "optimistic upper bound: a daily bar cannot model queue position, fill probability or adverse selection"},
        "study": study, "verdict": verdict, "causal_proof": proof,
        "summary": {"candidates_total": len(candidates), "pairs_accepted": len(screen["accepted"]), "pairs_rejected": len(screen["rejected"]),
                    "real_data_backtested": backtested, "total_trades": n_trades, "causal_proof_passed": bool(proof["causal_and_controls_ok"]),
                    "edge_status": verdict["edge_status"], "honest_headline": headline},
        "honesty": {"no_pnl_claimed_without_real_series": True, "parameters_fixed_before_runs": True, "promotion_requires_registration": True,
                    "sealed_window_unread": True, "dsr_trials": REGISTRY_TRIALS + len(CANDIDATE_PAIRS),
                    "registered_prior_art": "pairs_arb (245), xa_pairs and xa_pairs_gated (254, 255), pca_statarb (76) and hl_statarb failed after cost"},
    }
    _assert_viewer_safe(doc)
    doc["snapshot_sha256"] = compute_snapshot_sha256(doc)
    return doc


def verify_hl_kalman_statarb_snapshot(doc: Any) -> bool:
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
        screen, uni, summ = doc.get("pair_screen"), doc.get("universe"), doc.get("summary")
        if not (isinstance(screen, Mapping) and isinstance(uni, Mapping) and isinstance(summ, Mapping)):
            return False
        acc, rej = screen.get("accepted"), screen.get("rejected")
        if not (isinstance(acc, list) and isinstance(rej, list)):
            return False
        if screen.get("accepted_count") != len(acc) or screen.get("rejected_count") != len(rej) or screen.get("candidates_total") != len(acc) + len(rej):
            return False
        if summ.get("pairs_accepted") != len(acc) or summ.get("pairs_rejected") != len(rej):
            return False
        if any((not isinstance(r, Mapping)) or not r.get("reason") for r in rej):
            return False
        if uni.get("source") not in ("HL_D1_LAKE", "STATIC_REFERENCE"):
            return False
        study = doc.get("study")
        if not isinstance(study, Mapping):
            return False
        if summ.get("real_data_backtested") is not bool(study.get("backtested")):
            return False
        if study.get("backtested") is True:
            if uni.get("verified_against_lake") is not True:
                return False
            window = (doc.get("data_lake") or {}).get("study_window") or {}
            if window.get("end") != DEV_END.strftime("%Y-%m-%d"):
                return False
            for p in study.get("pairs") or []:
                if not any(a.get("pair") == p.get("pair") for a in acc):
                    return False                                        # a pair that was never HL-tradable can never carry a result
            bk = study.get("basket") or {}
            if summ.get("total_trades") != int(bk.get("total_trades", 0)):
                return False
        proof = doc.get("causal_proof")
        if not isinstance(proof, Mapping):
            return False
        ok = bool(proof.get("passed") is True and proof.get("negative_control_detected") is True and proof.get("leaky_pipeline_detected") is True)
        if proof.get("causal_and_controls_ok") is not ok or summ.get("causal_proof_passed") is not ok:
            return False
        verdict = doc.get("verdict")
        if not isinstance(verdict, Mapping) or summ.get("edge_status") != verdict.get("edge_status"):
            return False
        if verdict.get("edge_status") == "PASSES_DEV_BAR_FORWARD_ONLY" and not (verdict.get("pass_bar") or {}).get("passed"):
            return False
        _assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 40-I P14 HL-tradable Kalman/OU stat-arb (read-only, paper/shadow only)")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--now-ms", type=int, default=None)
    ap.add_argument("--full", action="store_true", help="print the whole snapshot instead of the summary")
    args = ap.parse_args(argv)
    doc = build_hl_kalman_statarb_snapshot(data_dir=args.data_dir, state_dir=args.state_dir, now_ms=args.now_ms)
    print(canonical_json(doc if args.full else {"summary": doc["summary"], "snapshot_sha256": doc["snapshot_sha256"],
                                                 "verified": verify_hl_kalman_statarb_snapshot(doc)}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
