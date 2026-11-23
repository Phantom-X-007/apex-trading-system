"""APEX Wave 13 Engine #4 — Live Real-Data $200k Multi-Vol Full-System Paper Marathon Runner.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6)
================================================================================

1. Purpose & Constitutional Safety Boundaries
   Runs four side-by-side virtual `$200,000.00` paper-shadow portfolios directly
   over Hyperliquid real daily market data (`data/hl/d1`, `data/hl/funding_recent`,
   `data/hl/premium_m`) or pure-Python dict fixtures in offline tests:
     - `EXECUTION_MODE      = "PAPER_SHADOW_ONLY"`
     - `LIVE_ORDER_CAPABLE  = False`
     - `live_orders_sent    = 0` (hard invariant on every tick and journal entry)
     - `CANDIDATE_STATUS    = "UNREGISTERED_RESEARCH_CANDIDATE"`
     - `FEE_SCHEDULE_VERIFIED = False` (Hyperliquid base tier per GROUND_TRUTH §1.1)
   Fail-closed guards:
     - Refuses `live=True` (or any non-`False` value) everywhere with `PermissionError`.
     - Refuses any `state_dir` pointing to or beneath `state/mainnet` (including
       `..` traversal, case variations, or resolved symlink paths) with `PermissionError`.
     - Zero network I/O, zero signing, zero secret reads (never reads `token*`,
       `*.key`, `.env*`, `viewers.json`, `remote.json`, `alerts.json`, `run.ps1`,
       or `state/mainnet/*`).
     - Strict RFC-8259 JSON (`allow_nan=False`) on every serialized artifact.

2. Time & Causality Conventions (`docs/GROUND_TRUTH.md` §2)
   - All timestamps are UTC. Daily candles in `data/hl/d1/<COIN>.parquet` are
     open-labelled (`00:00 UTC`); bar `D` closes at `D + 1 day`.
   - Mandatory closed-bar rule on BOTH parquet and prebuilt/synthetic snapshots:
     any still-forming bar with `bar_open + 1 day > as_of_utc` is dropped or
     rejected (never checkpointed); when `as_of_utc` is omitted in live/tick/CLI
     mode, it defaults to the current UTC boundary and enforces `<= 48h`
     freshness (`MAX_DATA_AGE_H = 48.0`, `GROUND_TRUTH.md` §2).
   - Hourly funding rates (`data/hl/funding_recent/<COIN>.parquet` merged with
     `data/hl/live/funding/<COIN>.parquet`, column `rate`) are concatenated at
     raw timestamp granularity and deduplicated (`keep='last'` on exact
     timestamps via stable sort) BEFORE daily aggregation, so partial live
     files never wipe archived hours. Each hourly settlement stamped `T` covers
     the 1h interval just ended `(T - 1h, T]` (`GROUND_TRUTH.md` §2), assigned
     to UTC day `(T - 1ns).floor('D')` so `00:00:00 UTC` belongs to the day
     just completed:
       * Realized settlement sum: `F_{t, i} = sum_{h in day t} rate_{h, i}`
       * Annualized signal rate:  `f_ann_{t, i} = mean_{h in day t}(rate_{h, i}) * 24 * 365`
   - Minute perp premium (`data/hl/premium_m/<COIN>.parquet` merged with
     `data/hl/live/premium/<COIN>.parquet`, column `p`) is likewise merged and
     deduplicated at raw timestamp granularity (`keep='last'`) BEFORE taking
     the daily arithmetic mean of finite prints per UTC day `floor('D')`.
   - Strict causal step at bar index `t`:
       * Existing positions `q_{t-1, i}` are marked to market and accrue funding
         across the UNION of `held_coins | active_entry_coins` (`-q_{t-1, i} *
         C_{t, i} * F_{t, i}`: long pays positive rate, short receives positive
         rate). Any held coin that exits the Top-40 entry universe gets target
         weight `0.0` while its risk-reducing exit remains 100% eligible.
       * All alpha signals, volatility/ADV estimates, large-cap rankings, regime
         features, and target weights `w_{t, i}` are computed EXCLUSIVELY from
         bars `0 .. t` (NEVER reading any index `> t`).
       * Rebalancing executes at close of bar `t` with realistic non-mid adverse
         fills capped by `max_participation_rate * ADV` (carrying any unfilled
         remainder cleanly into bar `t + 1`).

3. Five Orthogonal Causal Alpha Sleeves (Unit-Gross Normalized)
   For every active coin `i` at bar `t` with causal trailing daily vol `sigma_{t, i}`
   (computed strictly from returns `<= t`, floored at `0.005`, capped at `0.25`):
     (1) `carry_funding_xs` — Cross-sectional annualized funding carry:
         EMA_3 of `f_ann_{tau, i}`, demeaned cross-sectionally across funded coins,
         short high positive funding / long negative funding, vol-normalized.
     (2) `trend_breakout_mtf` — Multi-horizon vol-scaled momentum & Donchian
         breakout over horizons {5, 14, 30} days and 14-day high/low channel.
     (3) `basis_premium_reversion` — Perp premium dislocation reversion using
         trailing 20-day z-score of daily `premium_m` with deadband `0.35`.
     (4) `vol_compression_breakout` — Volatility-squeeze directional breakout:
         short (5d) vs long (25d) realized vol ratio coupled with 3-day breakout
         direction and range-expansion trigger.
     (5) `tail_crash_overlay` — Causal crash / vol-spike defensive beta hedge:
         activates only when market 5d/30d vol jump > 1.35x or 1d/3d market drop
         exceeds crash threshold; deploys short high-beta / core convexity hedge.

4. Central Book Netting & Four Multi-Vol Paper Tiers (`$200,000.00` each)
   Sleeves combine centrally with risk budgets `alpha_k`:
     `w_net_{t, i} = sum_k alpha_k * s^{(k)}_{t, i}`
     `G_pre = sum_k sum_i |alpha_k * s^{(k)}_{t, i}|`, `G_post = sum_i |w_net_{t, i}|`
     `netting_efficiency = 1 - G_post / G_pre`
   Ex-ante portfolio annualized vol `sigma_port_ann` uses shrunk trailing 20-day
   covariance (`lambda_diag = 0.25`, strictly bars `<= t`), yielding unit-risk
   weights `u_{t, i} = w_net_{t, i} / max(sigma_port_ann, 0.05)`.
   Each tier scales `u_{t, i}` to its effective target annualized vol under hard
   per-coin, gross leverage, drawdown-brake, and liquidation margin-buffer caps:
     - `prime_10v_lp`         : target 10% vol, gross <= 2.0x, coin <= 5%,  DD brake -6%  / halt -12%
     - `prime_35v_prop`       : target 35% vol, gross <= 4.5x, coin <= 10%, DD brake -15% / halt -28%
     - `prime_50v_maxprop`    : target 50% vol, gross <= 6.5x, coin <= 12%, DD brake -22% / halt -38%
     - `prime_dynamic_ratchet`: base 35% vol, ratchets up to 50% in calm trend/carry,
                                clamps down to 10% in vol shock / contagion / DD <= -12%,
                                hard brake (flatten) at DD <= -20%.

5. No-Mid-Fill Execution & Exact Decimal (`ROUND_HALF_UP`) Conservation
   - Large-cap tier (causal trailing top-10 by USD ADV): `2.0 bp` half-spread;
     all other coins: `6.0 bp` half-spread (`GROUND_TRUTH.md` §1.1).
   - Almgren-Chriss temporary impact:
     `impact_bp = eta * sigma_daily * sqrt(notional / max(ADV, ADV_floor)) * 1e4`
   - Execution price moves strictly away from mark `p_t` and rounds away from mid
     onto Hyperliquid's 5-significant-figure tick grid (never mid fill!).
   - Effective fee rate: `(1 - maker_share) * 4.5 bp + maker_share * 1.5 bp`
     (default `maker_share = 0.0` => 4.5 bp taker fee; `fee_schedule_verified = False`).
   - Exact `Decimal` (`ROUND_HALF_UP`, `1e-8` USD precision) accounting identity:
     `E_t = E_{t-1} + price_alpha_t + funding_carry_t + fees_t + slippage_t`
     holds with `|residual| == 0` on every tick and cumulatively.

6. Durable Persistence & Tamper-Evident SHA-256 Hash Chain
   - Exclusive OS file lock (`.marathon.lock`) + contained-regular-path guard
     rejecting symlinks, NTFS reparse points, and `state/mainnet` traversal on
     every artifact and parquet path.
   - Append-only fsync'd SHA-256 hash-chained journal (`marathon_journal.jsonl`)
     is the single authoritative commit record (written FIRST with exact byte
     truncation rollback on failure); checkpoint (`marathon_state.json`) is
     written atomically AFTER journal commit and reconciled against the journal
     tail on restart; summary (`marathon_summary.json`) is written LAST as a
     regenerable projection whose failure never rolls back committed state.
================================================================================
"""
from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
import stat
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

from apex import fsutil

# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
FEE_SCHEDULE_VERIFIED: bool = False
SCHEMA_VERSION: str = "1.0"
GENESIS_HASH: str = "0" * 64

DEFAULT_INITIAL_EQUITY_USD: Decimal = Decimal("200000.00")
DEFAULT_MARATHON_STATE_DIR: Path = Path("state") / "paper" / "live_marathon"
STATE_FILENAME: str = "marathon_state.json"
JOURNAL_FILENAME: str = "marathon_journal.jsonl"
SUMMARY_FILENAME: str = "marathon_summary.json"
LOCK_FILENAME: str = ".marathon.lock"

MAX_DATA_AGE_H: float = 48.0
DEFAULT_MAX_PARTICIPATION_RATE: float = 0.05

DAYS_PER_YEAR: float = 365.0
SQRT_DAYS_PER_YEAR: float = math.sqrt(DAYS_PER_YEAR)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")
_USD_QUANT = Decimal("0.00000001")       # 1e-8 USD exact accounting precision
_QTY_QUANT = Decimal("0.0000000001")     # 1e-10 base-unit precision
_CENTS_QUANT = Decimal("0.01")

_REPO_ROOT: Path = Path(__file__).resolve().parents[2]

# Fallback large-cap set used only as a tie-breaker when fewer than 10 coins have ADV > 0.
CANONICAL_LARGE_CAP_COINS: frozenset[str] = frozenset(
    {"BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "AVAX", "SUI", "HYPE", "LINK"}
)

SLEEVE_NAMES: Tuple[str, ...] = (
    "carry_funding_xs",
    "trend_breakout_mtf",
    "basis_premium_reversion",
    "vol_compression_breakout",
    "tail_crash_overlay",
)

DEFAULT_SLEEVE_BUDGETS: Dict[str, float] = {
    "carry_funding_xs": 0.28,
    "trend_breakout_mtf": 0.28,
    "basis_premium_reversion": 0.16,
    "vol_compression_breakout": 0.16,
    "tail_crash_overlay": 0.12,
}

# Hyperliquid hourly funding cap is 4%/h (GROUND_TRUTH.md §1.1) => max 96%/day across 24 prints.
_HL_MAX_HOURLY_FUNDING_ABS: float = 0.04
_HL_MAX_DAILY_FUNDING_ABS: float = 0.96

# Forbidden filenames / suffixes never touched by any loader.
_FORBIDDEN_SECRET_NAMES: frozenset[str] = frozenset(
    {"viewers.json", "remote.json", "alerts.json", "run.ps1", "mainnet.env", "testnet.env"}
)
_FORBIDDEN_SECRET_SUFFIXES: frozenset[str] = frozenset({".key", ".pem", ".env", ".p12", ".pfx"})


# ---------------------------------------------------------------------------
# Fail-Closed Guards, Decimal Helpers & Strict JSON Helpers
# ---------------------------------------------------------------------------


def _refuse_live(live: Any, context: str = "LivePaperMarathonRunner") -> None:
    """Fail-closed guard: strictly refuse any attempt to enable live execution."""
    if live is not False:
        raise PermissionError(
            f"fail-closed: {context} is strictly {EXECUTION_MODE} "
            f"(live_order_capable=False); live={live!r} is forbidden"
        )


def _has_state_mainnet_segment(parts: Sequence[str]) -> bool:
    norm = [str(p).strip().lower() for p in parts if str(p).strip()]
    for idx in range(len(norm) - 1):
        if norm[idx] == "state" and norm[idx + 1] == "mainnet":
            return True
    return False


def _is_symlink_or_reparse(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows NTFS reparse point (junction/symlink)."""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(st, "st_file_attributes", 0) & reparse_attr:
        return True
    return False


def _assert_not_state_mainnet(path: Path, raw_label: Optional[str] = None) -> None:
    resolved = path.expanduser().resolve(strict=False)
    mainnet_root = (_REPO_ROOT / "state" / "mainnet").resolve(strict=False)
    raw_text = raw_label if raw_label is not None else str(path)
    raw_posix = raw_text.replace("\\", "/")
    raw_parts = tuple(seg for seg in raw_posix.split("/") if seg)
    lexical_parts = tuple(
        seg for seg in posixpath.normpath(raw_posix).split("/") if seg and seg != "."
    )
    if (
        _has_state_mainnet_segment(raw_parts)
        or _has_state_mainnet_segment(lexical_parts)
        or _has_state_mainnet_segment(Path(raw_text).parts)
        or _has_state_mainnet_segment(resolved.parts)
        or resolved == mainnet_root
        or mainnet_root in resolved.parents
    ):
        raise PermissionError(
            f"fail-closed: LivePaperMarathonRunner strictly refuses path under state/mainnet "
            f"(got {raw_label or str(path)!r} -> {str(resolved)!r})"
        )


def validate_marathon_state_dir(state_dir: Union[str, Path]) -> Path:
    """Canonicalize `state_dir` and strictly refuse symlinks/reparse points or `state/mainnet`."""
    if state_dir is None or isinstance(state_dir, bool):
        raise ValueError("state_dir must be a valid non-empty filesystem path")
    raw_str = str(state_dir).strip()
    if not raw_str:
        raise ValueError("state_dir must not be empty")

    raw_path = Path(raw_str).expanduser()
    _assert_not_state_mainnet(raw_path, raw_label=raw_str)
    if _is_symlink_or_reparse(raw_path):
        raise PermissionError(
            f"fail-closed: LivePaperMarathonRunner refuses symlink/reparse state_dir ({raw_str!r})"
        )
    resolved = raw_path.resolve(strict=False)
    _assert_not_state_mainnet(resolved, raw_label=raw_str)
    return resolved


def _assert_contained_regular_path(
    base_dir: Union[str, Path],
    target_path: Union[str, Path],
    *,
    allow_missing: bool = True,
    allow_dir: bool = False,
) -> Path:
    """Verify `target_path` is strictly contained in `base_dir`, not a symlink/reparse point,
    not under `state/mainnet`, and (when present) a regular file (or directory if `allow_dir=True`).
    """
    if base_dir is None or isinstance(base_dir, bool):
        raise ValueError("base_dir must be a valid filesystem path")
    if target_path is None or isinstance(target_path, bool):
        raise ValueError("target_path must be a valid filesystem path")

    base_raw = Path(base_dir).expanduser()
    if _is_symlink_or_reparse(base_raw):
        raise PermissionError(
            f"fail-closed: base directory is a symlink/reparse point ({str(base_raw)!r})"
        )
    base_resolved = base_raw.resolve(strict=False)
    _assert_not_state_mainnet(base_resolved)

    target_raw = Path(target_path).expanduser()
    raw_target_str = str(target_path)
    _assert_not_state_mainnet(target_raw, raw_label=raw_target_str)
    if not target_raw.is_absolute():
        target_cand = base_raw / target_raw
    else:
        target_cand = target_raw

    # Check target itself immediately (catches symlinks, dangling symlinks, and NTFS junctions)
    if _is_symlink_or_reparse(target_cand):
        raise PermissionError(
            f"fail-closed: symlink or reparse point refused at {str(target_cand)!r}"
        )

    # Check every ancestor between base_dir and target_cand for intermediate symlinks/junctions
    for root_anchor in (base_raw, base_resolved):
        try:
            rel_parts = target_cand.relative_to(root_anchor).parts
        except ValueError:
            rel_parts = ()
        if rel_parts:
            cur = root_anchor
            for part in rel_parts:
                if part == "..":
                    raise PermissionError(
                        f"fail-closed: path traversal '..' refused in {raw_target_str!r}"
                    )
                cur = cur / part
                if _is_symlink_or_reparse(cur):
                    raise PermissionError(
                        f"fail-closed: symlink or reparse point ancestor refused at {str(cur)!r}"
                    )

    resolved_target = target_cand.resolve(strict=False)
    _assert_not_state_mainnet(resolved_target, raw_label=raw_target_str)

    try:
        rel_resolved = resolved_target.relative_to(base_resolved)
    except ValueError as exc:
        raise PermissionError(
            f"fail-closed: path {raw_target_str!r} resolves outside {str(base_resolved)!r} "
            f"(resolved={str(resolved_target)!r})"
        ) from exc

    if not allow_dir and (resolved_target == base_resolved or not rel_resolved.parts):
        raise PermissionError(
            f"fail-closed: expected child file strictly inside {str(base_resolved)!r} "
            f"(got {raw_target_str!r})"
        )

    try:
        st = os.lstat(target_cand)
    except FileNotFoundError:
        if not allow_missing:
            raise
        return resolved_target

    if stat.S_ISLNK(st.st_mode):
        raise PermissionError(f"fail-closed: symlink refused at {str(target_cand)!r}")
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(st, "st_file_attributes", 0) & reparse_attr:
        raise PermissionError(f"fail-closed: reparse point refused at {str(target_cand)!r}")
    if allow_dir:
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise PermissionError(
                f"fail-closed: non-regular filesystem entry refused at {str(target_cand)!r}"
            )
    else:
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(
                f"fail-closed: expected regular file at {str(target_cand)!r}"
            )
    return resolved_target


@contextlib.contextmanager
def _marathon_state_lock(state_dir: Path) -> Iterator[None]:
    """Acquire an exclusive OS file lock inside `state_dir` before mutating persistence."""
    resolved_dir = validate_marathon_state_dir(state_dir)
    resolved_dir.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_dir / LOCK_FILENAME
    _assert_contained_regular_path(resolved_dir, lock_path, allow_missing=True)
    with open(lock_path, "a+b") as lock_fh:
        if lock_fh.tell() == 0:
            lock_fh.write(b"0")
            lock_fh.flush()
        lock_fh.seek(0)
        if os.name == "nt":
            import msvcrt  # noqa: PLC0415

            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                lock_fh.seek(0)
                if os.name == "nt":
                    import msvcrt  # noqa: PLC0415

                    msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl  # noqa: PLC0415

                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _utc_now() -> datetime:
    """Explicit UTC wall-clock helper (used ONLY in I/O and tick entrypoints, never pure math)."""
    return datetime.now(timezone.utc)


def _read_strict_json_with_bak(base_dir: Path, path: Path) -> Dict[str, Any]:
    """Read a strict RFC-8259 JSON object from `path` (falling back to `.bak`), verifying containment."""
    _assert_contained_regular_path(base_dir, path, allow_missing=False)
    bak_path = path.with_name(path.name + fsutil.BAK)
    _assert_contained_regular_path(base_dir, bak_path, allow_missing=True)

    main_err: Optional[Exception] = None
    try:
        raw = path.read_bytes()
        doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite_const)
        if not isinstance(doc, dict):
            raise ValueError(f"expected JSON object in {path}")
        return doc
    except (OSError, ValueError, TypeError) as exc:
        main_err = exc

    if bak_path.exists():
        _assert_contained_regular_path(base_dir, bak_path, allow_missing=False)
        raw_bak = bak_path.read_bytes()
        doc_bak = json.loads(raw_bak.decode("utf-8"), parse_constant=_reject_non_finite_const)
        if not isinstance(doc_bak, dict):
            raise ValueError(f"expected JSON object in {bak_path}")
        return doc_bak

    raise ValueError(f"corrupt or unreadable JSON file at {path}: {main_err}") from main_err


def _is_forbidden_secret_path(path: Path) -> bool:
    name = path.name.lower()
    if name in _FORBIDDEN_SECRET_NAMES:
        return True
    if name.startswith("token") or name.startswith(".env") or ".env." in name:
        return True
    if path.suffix.lower() in _FORBIDDEN_SECRET_SUFFIXES:
        return True
    if _has_state_mainnet_segment(path.parts):
        return True
    return False


def _to_decimal(value: Any, name: str = "value") -> Decimal:
    """Parse a finite numeric value into exact Decimal; rejects bool, None, NaN, Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name}: expected finite number, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name}: non-finite float {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name}: empty numeric string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name}: invalid decimal string {value!r}") from exc
    else:
        # Handle numpy scalar types without importing numpy at module top level.
        try:
            fval = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name}: unsupported numeric type {type(value).__name__}") from exc
        if not math.isfinite(fval):
            raise ValueError(f"{name}: non-finite numeric value {value!r}")
        dec = Decimal(str(fval))
    if not dec.is_finite():
        raise ValueError(f"{name}: non-finite decimal {dec!r}")
    return dec


def _q_usd(val: Decimal) -> Decimal:
    q = val.quantize(_USD_QUANT, rounding=ROUND_HALF_UP)
    return _ZERO if q == _ZERO else q


def _q_qty(val: Decimal) -> Decimal:
    q = val.quantize(_QTY_QUANT, rounding=ROUND_HALF_UP)
    return _ZERO if q == _ZERO else q


def _dec_str(val: Decimal) -> str:
    q = _q_usd(val)
    return format(q, "f")


def _dec_qty_str(val: Decimal) -> str:
    q = _q_qty(val)
    return format(q, "f")


def _dec_float(val: Decimal, digits: Optional[int] = None) -> float:
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"non-finite float from decimal {val!r}")
    if digits is not None:
        fval = round(fval, digits)
    return 0.0 if fval == 0.0 else fval


def _clean_float(val: Any, digits: Optional[int] = None) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"expected finite number, got {val!r}")
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"non-finite float: {val!r}")
    if digits is not None:
        fval = round(fval, digits)
    return 0.0 if fval == 0.0 else fval


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert structures to strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return _dec_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float in JSON payload: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    # Support numpy scalars cleanly without top-level numpy dependency
    type_name = type(obj).__module__
    if type_name.startswith("numpy"):
        if hasattr(obj, "item"):
            return _sanitize_json(obj.item())
    raise TypeError(f"unsupported non-JSON value type: {type(obj).__name__}")


def _canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic canonical UTF-8 JSON bytes with strict allow_nan=False."""
    clean = _sanitize_json(obj)
    return json.dumps(clean, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _reject_non_finite_const(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token!r}")


def _hl_tick_decimal(mid_px: Decimal) -> Decimal:
    """Hyperliquid 5-significant-figure tick size in exact Decimal (`GROUND_TRUTH.md` §1.1)."""
    if not mid_px.is_finite() or mid_px <= _ZERO:
        raise ValueError(f"mid_px must be finite and > 0, got {mid_px!r}")
    exp = mid_px.adjusted() - 4
    return _ONE.scaleb(exp)


def _round_exec_px_away_from_mid(mid_px: Decimal, raw_exec_px: Decimal, side: str) -> Decimal:
    """Round execution price onto HL 5-sig-fig tick grid strictly away from mid (no mid fills)."""
    tick = _hl_tick_decimal(mid_px)
    if side == "buy":
        ticks = (raw_exec_px / tick).to_integral_value(rounding=ROUND_CEILING)
        px = ticks * tick
        if px <= mid_px:
            px = ((mid_px / tick).to_integral_value(rounding=ROUND_FLOOR) + _ONE) * tick
        return px
    if side == "sell":
        ticks = (raw_exec_px / tick).to_integral_value(rounding=ROUND_FLOOR)
        px = ticks * tick
        if px >= mid_px:
            px = ((mid_px / tick).to_integral_value(rounding=ROUND_CEILING) - _ONE) * tick
        if px <= _ZERO:
            px = tick if tick < mid_px else (mid_px / Decimal("2"))
        return px
    raise ValueError(f"invalid side {side!r}; expected 'buy' or 'sell'")


def _parse_utc_date_str(raw: Any, name: str = "date") -> str:
    """Validate and normalize a UTC date label to `YYYY-MM-DD` (fail-closed on bad timestamps)."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{name}: UNKNOWN_TIMESTAMP ({raw!r})")
    if isinstance(raw, datetime):
        dt = raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%d")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{name}: UNKNOWN_TIMESTAMP (empty string)")
        # Handle YYYY-MM-DD or full ISO8601
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime.strptime(text, "%Y-%m-%d")
            return dt.strftime("%Y-%m-%d")
        norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.fromisoformat(norm)
        dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return dt_utc.strftime("%Y-%m-%d")
    # Support pandas.Timestamp / datetime.date without top-level import
    if hasattr(raw, "strftime") and hasattr(raw, "year") and hasattr(raw, "month") and hasattr(raw, "day"):
        return f"{int(raw.year):04d}-{int(raw.month):02d}-{int(raw.day):02d}"
    raise ValueError(f"{name}: UNKNOWN_TIMESTAMP (unsupported type {type(raw).__name__})")


def _parse_utc_datetime(raw: Any, name: str = "as_of_utc") -> datetime:
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{name}: UNKNOWN_TIMESTAMP ({raw!r})")
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{name}: UNKNOWN_TIMESTAMP (empty)")
        norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.fromisoformat(norm)
        return dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    raise ValueError(f"{name}: UNKNOWN_TIMESTAMP (unsupported type {type(raw).__name__})")


# ---------------------------------------------------------------------------
# Tier Specifications & Execution Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarathonTierSpec:
    """Configuration for one parallel virtual paper portfolio tier."""

    tier_id: str
    label: str
    initial_equity_usd: Decimal = DEFAULT_INITIAL_EQUITY_USD
    target_vol_ann: float = 0.35
    min_vol_ann: float = 0.35
    max_vol_ann: float = 0.35
    max_gross: float = 4.5
    per_coin_cap: float = 0.10
    dd_brake_start: float = -0.15
    dd_halt: float = -0.28
    is_dynamic_ratchet: bool = False
    shock_vol_clamp_ann: float = 0.10
    shock_max_gross: float = 2.0
    shock_per_coin_cap: float = 0.05

    def __post_init__(self) -> None:
        if not isinstance(self.tier_id, str) or not self.tier_id.strip():
            raise ValueError("tier_id must be a non-empty string")
        eq = _to_decimal(self.initial_equity_usd, f"{self.tier_id}.initial_equity_usd")
        if eq <= _ZERO:
            raise ValueError(f"{self.tier_id}: initial_equity_usd must be > 0")
        object.__setattr__(self, "initial_equity_usd", _q_usd(eq))
        for fname in ("target_vol_ann", "min_vol_ann", "max_vol_ann", "max_gross", "per_coin_cap"):
            val = float(getattr(self, fname))
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"{self.tier_id}.{fname} must be finite and > 0, got {val!r}")
        if not (self.min_vol_ann <= self.target_vol_ann <= self.max_vol_ann):
            raise ValueError(
                f"{self.tier_id}: must satisfy min_vol_ann <= target_vol_ann <= max_vol_ann"
            )
        if not (-1.0 < self.dd_halt < self.dd_brake_start < 0.0):
            raise ValueError(
                f"{self.tier_id}: must satisfy -1.0 < dd_halt ({self.dd_halt}) < "
                f"dd_brake_start ({self.dd_brake_start}) < 0.0"
            )

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "dd_brake_start": self.dd_brake_start,
                "dd_halt": self.dd_halt,
                "initial_equity_usd": _dec_float(self.initial_equity_usd, 2),
                "is_dynamic_ratchet": bool(self.is_dynamic_ratchet),
                "label": self.label,
                "max_gross": self.max_gross,
                "max_vol_ann": self.max_vol_ann,
                "min_vol_ann": self.min_vol_ann,
                "per_coin_cap": self.per_coin_cap,
                "shock_max_gross": self.shock_max_gross,
                "shock_per_coin_cap": self.shock_per_coin_cap,
                "shock_vol_clamp_ann": self.shock_vol_clamp_ann,
                "target_vol_ann": self.target_vol_ann,
                "tier_id": self.tier_id,
            }
        )


DEFAULT_MARATHON_TIERS: Tuple[MarathonTierSpec, ...] = (
    MarathonTierSpec(
        tier_id="prime_10v_lp",
        label="Prime 10% Vol LP Benchmark",
        initial_equity_usd=DEFAULT_INITIAL_EQUITY_USD,
        target_vol_ann=0.10,
        min_vol_ann=0.10,
        max_vol_ann=0.10,
        max_gross=2.0,
        per_coin_cap=0.05,
        dd_brake_start=-0.06,
        dd_halt=-0.12,
        is_dynamic_ratchet=False,
    ),
    MarathonTierSpec(
        tier_id="prime_35v_prop",
        label="Prime 35% Vol Prop Sweet Spot",
        initial_equity_usd=DEFAULT_INITIAL_EQUITY_USD,
        target_vol_ann=0.35,
        min_vol_ann=0.35,
        max_vol_ann=0.35,
        max_gross=4.5,
        per_coin_cap=0.10,
        dd_brake_start=-0.15,
        dd_halt=-0.28,
        is_dynamic_ratchet=False,
    ),
    MarathonTierSpec(
        tier_id="prime_50v_maxprop",
        label="Prime 50% Vol Max Prop Half-Kelly",
        initial_equity_usd=DEFAULT_INITIAL_EQUITY_USD,
        target_vol_ann=0.50,
        min_vol_ann=0.50,
        max_vol_ann=0.50,
        max_gross=6.5,
        per_coin_cap=0.12,
        dd_brake_start=-0.22,
        dd_halt=-0.38,
        is_dynamic_ratchet=False,
    ),
    MarathonTierSpec(
        tier_id="prime_dynamic_ratchet",
        label="Prime Dynamic Regime-Vol Ratchet",
        initial_equity_usd=DEFAULT_INITIAL_EQUITY_USD,
        target_vol_ann=0.35,
        min_vol_ann=0.10,
        max_vol_ann=0.50,
        max_gross=6.0,
        per_coin_cap=0.12,
        dd_brake_start=-0.12,
        dd_halt=-0.20,
        is_dynamic_ratchet=True,
        shock_vol_clamp_ann=0.10,
        shock_max_gross=2.0,
        shock_per_coin_cap=0.05,
    ),
)

DEFAULT_MARATHON_TIERS_BY_ID: Dict[str, MarathonTierSpec] = {
    t.tier_id: t for t in DEFAULT_MARATHON_TIERS
}


@dataclass(frozen=True)
class MarathonExecutionConfig:
    """Execution realism, fee/funding, and margin-buffer parameters."""

    # Half-spread crossing (GROUND_TRUTH.md §1.1 — NEVER mid fills)
    large_cap_half_spread_bp: float = 2.0
    alt_half_spread_bp: float = 6.0

    # Hyperliquid base tier fees (unverified schedule per GROUND_TRUTH.md §1.1)
    taker_fee_bp: float = 4.5
    maker_fee_bp: float = 1.5
    maker_share: float = 0.0  # 0.0 => 100% taker (4.5 bp), matching testnet observation
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    # Almgren-Chriss temporary size impact & single-bar ADV participation cap
    ac_impact_coeff: float = 0.15
    adv_floor_usd: float = 250_000.0
    max_impact_bp: float = 80.0
    max_participation_rate: float = DEFAULT_MAX_PARTICIPATION_RATE
    cost_multiplier: float = 1.0

    # Order / venue rules (GROUND_TRUTH.md §1.1, §4)
    min_order_usd: float = 10.0
    max_open_slippage_bp: float = 100.0
    perp_leverage: float = 10.0
    maintenance_margin_rate: float = 0.05
    max_margin_utilization: float = 0.80
    min_margin_buffer: float = 0.35

    # Signal warm-up & covariance shrinkage
    min_warmup_bars: int = 5
    vol_window_bars: int = 20
    cov_diag_shrinkage: float = 0.25

    # Absolute fail-closed safety flags
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    live: bool = False

    def __post_init__(self) -> None:
        _refuse_live(self.live, context="MarathonExecutionConfig")
        if self.execution_mode != EXECUTION_MODE:
            raise PermissionError(
                f"fail-closed: execution_mode must be {EXECUTION_MODE!r}, got {self.execution_mode!r}"
            )
        if self.live_order_capable is not False:
            raise PermissionError("fail-closed: live_order_capable must always be False")
        for fname in (
            "large_cap_half_spread_bp",
            "alt_half_spread_bp",
            "adv_floor_usd",
            "max_impact_bp",
            "cost_multiplier",
            "max_open_slippage_bp",
            "perp_leverage",
        ):
            val = float(getattr(self, fname))
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"{fname} must be finite and > 0, got {val!r}")
        for fname in ("taker_fee_bp", "maker_fee_bp", "ac_impact_coeff", "min_order_usd"):
            val = float(getattr(self, fname))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{fname} must be finite and >= 0, got {val!r}")
        if not (0.0 <= float(self.maker_share) <= 1.0):
            raise ValueError(f"maker_share must be in [0, 1], got {self.maker_share!r}")
        mpr = float(self.max_participation_rate)
        if not math.isfinite(mpr) or not (0.0 < mpr <= 1.0):
            raise ValueError(
                f"max_participation_rate must be finite and in (0, 1], got {self.max_participation_rate!r}"
            )
        if not (0.0 < float(self.maintenance_margin_rate) < 0.5):
            raise ValueError("maintenance_margin_rate must be in (0, 0.5)")
        if not (0.0 < float(self.max_margin_utilization) <= 1.0):
            raise ValueError("max_margin_utilization must be in (0, 1]")
        if not (0.0 <= float(self.min_margin_buffer) < 1.0):
            raise ValueError("min_margin_buffer must be in [0, 1)")
        if self.min_warmup_bars < 2 or self.vol_window_bars < 3:
            raise ValueError("min_warmup_bars must be >= 2 and vol_window_bars >= 3")
        if not (0.0 <= float(self.cov_diag_shrinkage) <= 1.0):
            raise ValueError("cov_diag_shrinkage must be in [0, 1]")

    @property
    def effective_fee_bp(self) -> float:
        base = (1.0 - self.maker_share) * self.taker_fee_bp + self.maker_share * self.maker_fee_bp
        return base * self.cost_multiplier

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "ac_impact_coeff": self.ac_impact_coeff,
                "adv_floor_usd": self.adv_floor_usd,
                "alt_half_spread_bp": self.alt_half_spread_bp,
                "cost_multiplier": self.cost_multiplier,
                "cov_diag_shrinkage": self.cov_diag_shrinkage,
                "effective_fee_bp": self.effective_fee_bp,
                "execution_mode": EXECUTION_MODE,
                "fee_schedule_verified": bool(self.fee_schedule_verified),
                "large_cap_half_spread_bp": self.large_cap_half_spread_bp,
                "live": False,
                "live_order_capable": False,
                "maintenance_margin_rate": self.maintenance_margin_rate,
                "maker_fee_bp": self.maker_fee_bp,
                "maker_share": self.maker_share,
                "max_impact_bp": self.max_impact_bp,
                "max_margin_utilization": self.max_margin_utilization,
                "max_open_slippage_bp": self.max_open_slippage_bp,
                "max_participation_rate": self.max_participation_rate,
                "min_margin_buffer": self.min_margin_buffer,
                "min_order_usd": self.min_order_usd,
                "min_warmup_bars": int(self.min_warmup_bars),
                "perp_leverage": self.perp_leverage,
                "taker_fee_bp": self.taker_fee_bp,
                "vol_window_bars": int(self.vol_window_bars),
            }
        )


# ---------------------------------------------------------------------------
# Read-Only Market Snapshot Schema & Loader (`data/hl/*` + Dict Fixtures)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HLMarketSnapshot:
    """Strictly validated, read-only daily market panel for causal marathon simulation."""

    dates: Tuple[str, ...]
    coins: Tuple[str, ...]
    # Map: coin -> {date_str: {"o": float, "h": float, "l": float, "c": float, "v": float}}
    ohlcv: Dict[str, Dict[str, Dict[str, float]]]
    # Map: coin -> {date_str: summed_daily_funding_rate}
    funding_sum: Dict[str, Dict[str, float]]
    # Map: coin -> {date_str: observed_hourly_funding_mean_rate}
    funding_hourly_mean: Dict[str, Dict[str, float]]
    # Map: coin -> {date_str: daily_mean_premium}
    premium: Dict[str, Dict[str, float]]
    available: bool = True
    data_source: str = "real_hl_parquet"
    reason: str = "ok"
    hl_shadow_meta: Dict[str, Any] = field(default_factory=dict)
    warnings: Tuple[str, ...] = ()

    @property
    def n_bars(self) -> int:
        return len(self.dates)

    @property
    def n_coins(self) -> int:
        return len(self.coins)


def _validate_ohlcv_bar(raw: Mapping[str, Any], coin: str, date_str: str) -> Optional[Dict[str, float]]:
    """Validate a single OHLCV bar; returns None on non-finite/invalid data (fail-closed)."""
    try:
        o = float(raw["o"])
        h = float(raw["h"])
        l = float(raw["l"])
        c = float(raw["c"])
        v = float(raw.get("v", 0.0))
    except (KeyError, TypeError, ValueError):
        return None
    if not (
        math.isfinite(o)
        and math.isfinite(h)
        and math.isfinite(l)
        and math.isfinite(c)
        and math.isfinite(v)
    ):
        return None
    if o <= 0.0 or h <= 0.0 or l <= 0.0 or c <= 0.0 or v < 0.0 or h < l:
        return None
    return {"o": o, "h": h, "l": l, "c": c, "v": v}


def _bar_close_utc(date_str: str) -> datetime:
    """UTC close boundary (`bar_open + 1 day`) for an open-labelled daily UTC bar."""
    d_norm = _parse_utc_date_str(date_str, "bar_date")
    return datetime.strptime(d_norm, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)


def _check_bar_closed_and_fresh(
    bar_date: str,
    as_of_dt: datetime,
    *,
    enforce_freshness: bool = False,
    max_data_age_h: float = MAX_DATA_AGE_H,
) -> float:
    """Validate that `bar_date` is closed (`bar_open + 1d <= as_of_dt`) and optionally fresh.

    Returns `data_age_h = (as_of_dt - bar_close).total_seconds() / 3600.0`.
    Raises `ValueError` on forming bar (`bar_close > as_of_dt`) or stale bar (`age > max_data_age_h`).
    """
    bar_close = _bar_close_utc(bar_date)
    if bar_close > as_of_dt:
        raise ValueError(
            f"fail-closed: cannot checkpoint forming daily bar {bar_date!r} "
            f"(bar_close={bar_close.isoformat()} > as_of_utc={as_of_dt.isoformat()})"
        )
    data_age_h = (as_of_dt - bar_close).total_seconds() / 3600.0
    if enforce_freshness:
        if not math.isfinite(max_data_age_h) or max_data_age_h <= 0.0:
            raise ValueError(f"max_data_age_h must be finite and > 0, got {max_data_age_h!r}")
        if data_age_h > float(max_data_age_h):
            raise ValueError(
                f"fail-closed: stale daily bar {bar_date!r} "
                f"(data_age_h={data_age_h:.2f} > max_data_age_h={float(max_data_age_h):.2f})"
            )
    return data_age_h


def _filter_snapshot_as_of(
    snapshot: HLMarketSnapshot,
    as_of_dt: datetime,
    coins: Optional[Sequence[str]] = None,
    max_bars: Optional[int] = None,
) -> HLMarketSnapshot:
    """Enforce mandatory closed-bar (`bar_open + 1d <= as_of_dt`) filter on ANY HLMarketSnapshot."""
    if max_bars is not None and (isinstance(max_bars, bool) or int(max_bars) <= 0):
        raise ValueError(f"max_bars must be a positive int, got {max_bars!r}")
    if not snapshot.available or snapshot.n_bars == 0:
        return snapshot

    warnings: List[str] = list(snapshot.warnings)
    coin_filter = {str(c).strip().upper() for c in coins if str(c).strip()} if coins is not None else None

    closed_dates: List[str] = []
    dropped_forming: List[str] = []
    for raw_d in snapshot.dates:
        d_str = _parse_utc_date_str(raw_d, "snapshot.date")
        if _bar_close_utc(d_str) <= as_of_dt:
            closed_dates.append(d_str)
        else:
            dropped_forming.append(d_str)

    if dropped_forming:
        warnings.append(
            f"closed_bar_guard: dropped {len(dropped_forming)} forming bar(s) > as_of_utc "
            f"{as_of_dt.isoformat()}: {dropped_forming}"
        )

    sorted_dates = sorted(set(closed_dates))
    if max_bars is not None:
        sorted_dates = sorted_dates[-int(max_bars) :]
    keep_dates = set(sorted_dates)

    ohlcv: Dict[str, Dict[str, Dict[str, float]]] = {}
    funding_sum: Dict[str, Dict[str, float]] = {}
    funding_hourly_mean: Dict[str, Dict[str, float]] = {}
    premium: Dict[str, Dict[str, float]] = {}

    all_coin_keys = sorted(
        set(snapshot.coins)
        | set(snapshot.ohlcv.keys())
        | set(snapshot.funding_sum.keys())
        | set(snapshot.funding_hourly_mean.keys())
    )
    for coin in all_coin_keys:
        c_up = str(coin).strip().upper()
        in_entry_universe = (coin_filter is None) or (c_up in coin_filter)
        c_bars_raw = snapshot.ohlcv.get(coin) or {}
        c_bars = {d: dict(v) for d, v in c_bars_raw.items() if d in keep_dates} if in_entry_universe else {}
        c_f_sum = {
            d: float(v) for d, v in (snapshot.funding_sum.get(coin) or {}).items() if d in keep_dates
        }
        c_f_mean = {
            d: float(v)
            for d, v in (snapshot.funding_hourly_mean.get(coin) or {}).items()
            if d in keep_dates
        }
        if not c_bars:
            if c_f_sum or c_f_mean:
                funding_sum[c_up] = c_f_sum
                funding_hourly_mean[c_up] = c_f_mean
            continue
        ohlcv[c_up] = c_bars
        funding_sum[c_up] = c_f_sum
        funding_hourly_mean[c_up] = c_f_mean
        premium[c_up] = {
            d: float(v) for d, v in (snapshot.premium.get(coin) or {}).items() if d in keep_dates
        }

    # Recompute exact date union present across remaining coins and trim funding maps
    # to the retained dates without ever dropping funding-only coins (Finding M1).
    present_dates = sorted({d for c_bars in ohlcv.values() for d in c_bars.keys()})
    present_set = set(present_dates)
    for c_key in list(set(funding_sum.keys()) | set(funding_hourly_mean.keys())):
        f_s = {d: v for d, v in funding_sum.get(c_key, {}).items() if d in present_set}
        f_m = {d: v for d, v in funding_hourly_mean.get(c_key, {}).items() if d in present_set}
        if f_s or f_m or c_key in ohlcv:
            funding_sum[c_key] = f_s
            funding_hourly_mean[c_key] = f_m
        else:
            funding_sum.pop(c_key, None)
            funding_hourly_mean.pop(c_key, None)
    sorted_coins = tuple(sorted(ohlcv.keys()))
    if not present_dates or not sorted_coins:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source=snapshot.data_source,
            reason="no_valid_closed_bars",
            hl_shadow_meta=dict(snapshot.hl_shadow_meta),
            warnings=tuple(warnings),
        )
    return HLMarketSnapshot(
        dates=tuple(present_dates),
        coins=sorted_coins,
        ohlcv=ohlcv,
        funding_sum=funding_sum,
        funding_hourly_mean=funding_hourly_mean,
        premium=premium,
        available=True,
        data_source=snapshot.data_source,
        reason=snapshot.reason,
        hl_shadow_meta=dict(snapshot.hl_shadow_meta),
        warnings=tuple(warnings),
    )


def _parse_synthetic_bars_snapshot(
    synthetic_bars: Union[HLMarketSnapshot, Mapping[str, Any]],
    coins: Optional[Sequence[str]] = None,
    max_bars: Optional[int] = None,
    as_of_dt: Optional[datetime] = None,
) -> HLMarketSnapshot:
    """Build an `HLMarketSnapshot` from pure-Python dict fixtures (zero disk I/O, zero pandas)."""
    effective_as_of = as_of_dt if as_of_dt is not None else _utc_now()
    if isinstance(synthetic_bars, HLMarketSnapshot):
        return _filter_snapshot_as_of(
            snapshot=synthetic_bars,
            as_of_dt=effective_as_of,
            coins=coins,
            max_bars=max_bars,
        )
    if not isinstance(synthetic_bars, Mapping):
        raise TypeError(f"synthetic_bars must be Mapping or HLMarketSnapshot, got {type(synthetic_bars).__name__}")

    # Support either {"bars": {coin: [...]}, "funding": ..., "premium": ...} or {coin: [...]}
    if "bars" in synthetic_bars and isinstance(synthetic_bars["bars"], Mapping):
        bars_map: Mapping[str, Any] = synthetic_bars["bars"]
        ext_funding = synthetic_bars.get("funding") or {}
        ext_premium = synthetic_bars.get("premium") or {}
    else:
        bars_map = synthetic_bars
        ext_funding = {}
        ext_premium = {}

    coin_filter = {str(c).strip().upper() for c in coins} if coins is not None else None
    ohlcv: Dict[str, Dict[str, Dict[str, float]]] = {}
    funding_sum: Dict[str, Dict[str, float]] = {}
    funding_hourly_mean: Dict[str, Dict[str, float]] = {}
    premium: Dict[str, Dict[str, float]] = {}
    all_dates: set[str] = set()
    warnings: List[str] = []

    for raw_coin in sorted(bars_map.keys(), key=lambda x: str(x)):
        coin = str(raw_coin).strip().upper()
        if not coin:
            continue
        if coin_filter is not None and coin not in coin_filter:
            continue
        rows = bars_map[raw_coin]
        coin_bars: Dict[str, Dict[str, float]] = {}
        coin_f_sum: Dict[str, float] = {}
        coin_f_mean: Dict[str, float] = {}
        coin_prem: Dict[str, float] = {}

        if isinstance(rows, Mapping):
            iter_items = sorted(rows.items(), key=lambda kv: str(kv[0]))
            row_list = [dict(v, date=k) if isinstance(v, Mapping) else {} for k, v in iter_items]
        elif isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
            row_list = list(rows)
        else:
            warnings.append(f"synthetic:{coin}: unsupported bar container")
            continue

        for row in row_list:
            if not isinstance(row, Mapping):
                continue
            raw_date = row.get("date", row.get("ts", row.get("ts_utc")))
            try:
                d_str = _parse_utc_date_str(raw_date, f"{coin}.date")
            except ValueError:
                warnings.append(f"synthetic:{coin}: dropped row with invalid date {raw_date!r}")
                continue
            if _bar_close_utc(d_str) > effective_as_of:
                warnings.append(f"synthetic:{coin}:{d_str}: dropped forming bar > as_of_utc")
                continue
            bar = _validate_ohlcv_bar(row, coin, d_str)
            if bar is None:
                warnings.append(f"synthetic:{coin}:{d_str}: dropped invalid/non-finite OHLCV")
                continue
            coin_bars[d_str] = bar
            all_dates.add(d_str)

            # Optional inline funding rate (daily sum or hourly rate)
            if "funding_rate" in row and row["funding_rate"] is not None:
                f_val = float(row["funding_rate"])
                if math.isfinite(f_val):
                    clamped = max(-_HL_MAX_DAILY_FUNDING_ABS, min(_HL_MAX_DAILY_FUNDING_ABS, f_val))
                    coin_f_sum[d_str] = clamped
                    coin_f_mean[d_str] = clamped / 24.0
            elif "funding_hourly" in row and row["funding_hourly"] is not None:
                fh = float(row["funding_hourly"])
                if math.isfinite(fh):
                    clamped_h = max(-_HL_MAX_HOURLY_FUNDING_ABS, min(_HL_MAX_HOURLY_FUNDING_ABS, fh))
                    coin_f_sum[d_str] = clamped_h * 24.0
                    coin_f_mean[d_str] = clamped_h

            # Optional inline premium
            if "premium" in row and row["premium"] is not None:
                p_val = float(row["premium"])
                if math.isfinite(p_val):
                    coin_prem[d_str] = p_val

        # External funding/premium maps override or supplement inline values
        if isinstance(ext_funding, Mapping) and raw_coin in ext_funding and isinstance(ext_funding[raw_coin], Mapping):
            for dk, fv in ext_funding[raw_coin].items():
                try:
                    d_str = _parse_utc_date_str(dk, f"{coin}.funding.date")
                    f_val = float(fv)
                except (ValueError, TypeError):
                    continue
                if math.isfinite(f_val):
                    if _bar_close_utc(d_str) > effective_as_of:
                        continue
                    clamped = max(-_HL_MAX_DAILY_FUNDING_ABS, min(_HL_MAX_DAILY_FUNDING_ABS, f_val))
                    coin_f_sum[d_str] = clamped
                    coin_f_mean[d_str] = clamped / 24.0

        if isinstance(ext_premium, Mapping) and raw_coin in ext_premium and isinstance(ext_premium[raw_coin], Mapping):
            for dk, pv in ext_premium[raw_coin].items():
                try:
                    d_str = _parse_utc_date_str(dk, f"{coin}.premium.date")
                    p_val = float(pv)
                except (ValueError, TypeError):
                    continue
                if math.isfinite(p_val):
                    if _bar_close_utc(d_str) > effective_as_of:
                        continue
                    coin_prem[d_str] = p_val

        if coin_bars:
            ohlcv[coin] = coin_bars
            funding_sum[coin] = coin_f_sum
            funding_hourly_mean[coin] = coin_f_mean
            premium[coin] = coin_prem
        elif coin_f_sum:
            funding_sum[coin] = coin_f_sum
            funding_hourly_mean[coin] = coin_f_mean

    # Preserve external funding entries for held/delisted coins even when outside `coins` entry universe
    if isinstance(ext_funding, Mapping):
        for raw_fc in sorted(ext_funding.keys(), key=lambda x: str(x)):
            coin = str(raw_fc).strip().upper()
            if not coin or coin in funding_sum:
                continue
            fmap = ext_funding[raw_fc]
            if not isinstance(fmap, Mapping):
                continue
            extra_f_sum: Dict[str, float] = {}
            extra_f_mean: Dict[str, float] = {}
            for dk, fv in fmap.items():
                try:
                    d_str = _parse_utc_date_str(dk, f"{coin}.funding.date")
                    f_val = float(fv)
                except (ValueError, TypeError):
                    continue
                if math.isfinite(f_val) and _bar_close_utc(d_str) <= effective_as_of:
                    clamped = max(-_HL_MAX_DAILY_FUNDING_ABS, min(_HL_MAX_DAILY_FUNDING_ABS, f_val))
                    extra_f_sum[d_str] = clamped
                    extra_f_mean[d_str] = clamped / 24.0
            if extra_f_sum:
                funding_sum[coin] = extra_f_sum
                funding_hourly_mean[coin] = extra_f_mean

    sorted_dates = sorted(all_dates)
    if max_bars is not None:
        if isinstance(max_bars, bool) or int(max_bars) <= 0:
            raise ValueError(f"max_bars must be a positive int, got {max_bars!r}")
        sorted_dates = sorted_dates[-int(max_bars):]
        keep_set = set(sorted_dates)
        for c in list(ohlcv.keys()):
            ohlcv[c] = {d: v for d, v in ohlcv[c].items() if d in keep_set}
            premium[c] = {d: v for d, v in premium.get(c, {}).items() if d in keep_set}
            if not ohlcv[c]:
                ohlcv.pop(c, None)
                premium.pop(c, None)
        # Finding M1: Preserve funding_sum & funding_hourly_mean for ALL retained dates
        # independently of whether a coin has an OHLCV candle on those dates.
        for c in list(set(funding_sum.keys()) | set(funding_hourly_mean.keys())):
            f_s = {d: v for d, v in funding_sum.get(c, {}).items() if d in keep_set}
            f_m = {d: v for d, v in funding_hourly_mean.get(c, {}).items() if d in keep_set}
            if f_s or f_m or c in ohlcv:
                funding_sum[c] = f_s
                funding_hourly_mean[c] = f_m
            else:
                funding_sum.pop(c, None)
                funding_hourly_mean.pop(c, None)

    sorted_coins = tuple(sorted(ohlcv.keys()))
    if not sorted_dates or not sorted_coins:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source="synthetic_dict",
            reason="no_valid_bars",
            warnings=tuple(warnings),
        )
    return HLMarketSnapshot(
        dates=tuple(sorted_dates),
        coins=sorted_coins,
        ohlcv=ohlcv,
        funding_sum=funding_sum,
        funding_hourly_mean=funding_hourly_mean,
        premium=premium,
        available=True,
        data_source="synthetic_dict",
        reason="ok",
        warnings=tuple(warnings),
    )


def _read_hl_shadow_metadata_readonly(root: Path) -> Dict[str, Any]:
    """Optional read-only inspection of `state/fund/hl_shadow/*targets*.json` (never required)."""
    shadow_dir = root / "state" / "fund" / "hl_shadow"
    if _is_symlink_or_reparse(shadow_dir):
        _assert_contained_regular_path(root, shadow_dir, allow_missing=True, allow_dir=True)
    if not shadow_dir.exists():
        return {"present": False, "files": {}}
    _assert_contained_regular_path(root, shadow_dir, allow_missing=False, allow_dir=True)
    if not shadow_dir.is_dir():
        return {"present": False, "files": {}}
    files_info: Dict[str, Any] = {}
    for p in sorted(shadow_dir.glob("*targets*.json")):
        if _is_forbidden_secret_path(p):
            continue
        _assert_contained_regular_path(root, p, allow_missing=False, allow_dir=False)
        try:
            raw = p.read_text(encoding="utf-8")
            doc = json.loads(raw, parse_constant=_reject_non_finite_const)
            if not isinstance(doc, Mapping):
                continue
            as_of = doc.get("as_of")
            perps = doc.get("binance_sleeve_perps")
            coin_count = len(perps) if isinstance(perps, Mapping) else 0
            files_info[p.name] = {
                "as_of": str(as_of) if as_of is not None else None,
                "coin_count": int(coin_count),
            }
        except (OSError, ValueError, TypeError):
            continue
    return {"present": len(files_info) > 0, "files": files_info}


def load_real_hl_market_snapshot(
    root: Union[str, Path] = Path("."),
    coins: Optional[Sequence[str]] = None,
    max_bars: Optional[int] = None,
    as_of_utc: Optional[Union[str, datetime]] = None,
    synthetic_bars: Optional[Union[HLMarketSnapshot, Mapping[str, Any]]] = None,
    include_hl_shadow: bool = True,
    max_coins: Optional[int] = None,
    held_coins: Optional[Sequence[str]] = None,
) -> HLMarketSnapshot:
    """Strictly read-only loader for real PC `data/hl` parquets with pure-dict fallback.

    Reads (strictly read-only, lazy pandas/pyarrow):
      - `data/hl/d1/<COIN>.parquet` (+ `data/hl/live/d1/<COIN>.parquet`): DatetimeIndex + `['o','h','l','c','v']`
      - `data/hl/funding_recent/<COIN>.parquet` (+ `data/hl/live/funding/<COIN>.parquet`): raw hourly `['rate']`
      - `data/hl/premium_m/<COIN>.parquet` (+ `data/hl/live/premium/<COIN>.parquet`): raw minute `['p']`
      - Optional `state/fund/hl_shadow/*targets*.json` (read-only metadata if present)

    Never mutates disk, never performs network calls, and never opens secrets or
    `state/mainnet`. Always enforces the closed-bar rule (`bar_open + 1 day <= as_of_utc`,
    defaulting `as_of_utc` to current UTC when omitted) and refuses symlinks/reparse points.
    """
    as_of_dt = _parse_utc_datetime(as_of_utc, "as_of_utc") if as_of_utc is not None else _utc_now()

    if synthetic_bars is not None:
        return _parse_synthetic_bars_snapshot(
            synthetic_bars=synthetic_bars,
            coins=coins,
            max_bars=max_bars,
            as_of_dt=as_of_dt,
        )

    if max_bars is not None and (isinstance(max_bars, bool) or int(max_bars) <= 0):
        raise ValueError(f"max_bars must be a positive int, got {max_bars!r}")
    if max_coins is not None and (isinstance(max_coins, bool) or int(max_coins) <= 0):
        raise ValueError(f"max_coins must be a positive int, got {max_coins!r}")

    root_raw = Path(root).expanduser()
    if _is_symlink_or_reparse(root_raw):
        raise PermissionError(f"fail-closed: refusing symlink/reparse root ({root_raw})")
    root_path = root_raw.resolve(strict=False)
    _assert_not_state_mainnet(root_path, raw_label=str(root))

    hl_dir = root_path / "data" / "hl"
    d1_dir = hl_dir / "d1"
    live_d1_dir = hl_dir / "live" / "d1"
    funding_dir = hl_dir / "funding_recent"
    live_funding_dir = hl_dir / "live" / "funding"
    premium_dir = hl_dir / "premium_m"
    live_premium_dir = hl_dir / "live" / "premium"

    if hl_dir.exists() or _is_symlink_or_reparse(hl_dir):
        _assert_contained_regular_path(root_path, hl_dir, allow_missing=False, allow_dir=True)

    hl_shadow_meta = _read_hl_shadow_metadata_readonly(root_path) if include_hl_shadow else {}

    for cand_dir in (d1_dir, live_d1_dir):
        if cand_dir.exists() or _is_symlink_or_reparse(cand_dir):
            _assert_contained_regular_path(root_path, cand_dir, allow_missing=False, allow_dir=True)

    has_d1 = d1_dir.is_dir()
    has_live_d1 = live_d1_dir.is_dir()
    if not has_d1 and not has_live_d1:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source="real_hl_parquet",
            reason="missing_d1_directory",
            hl_shadow_meta=hl_shadow_meta,
            warnings=(f"no d1 directory at {d1_dir}",),
        )

    # Collect per-coin source paths from both archived `data/hl/d1` and live `data/hl/live/d1`
    wanted_filter = (
        {str(c).strip().upper() for c in coins if str(c).strip()}
        if coins is not None
        else None
    )
    coin_sources: Dict[str, List[Path]] = {}
    for src_dir in (d1_dir, live_d1_dir):
        if not src_dir.is_dir():
            continue
        for p in sorted(src_dir.glob("*.parquet")):
            c_key = p.stem.upper()
            if wanted_filter is not None and c_key not in wanted_filter:
                continue
            if _is_forbidden_secret_path(p):
                continue
            _assert_contained_regular_path(root_path, p, allow_missing=False, allow_dir=False)
            coin_sources.setdefault(c_key, []).append(p)

    coin_keys = sorted(coin_sources.keys())
    if max_coins is not None:
        coin_keys = coin_keys[: int(max_coins)]

    if not coin_keys:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source="real_hl_parquet",
            reason="no_d1_parquet_files",
            hl_shadow_meta=hl_shadow_meta,
            warnings=(f"zero .parquet files found in {d1_dir}",),
        )

    # Lazy import of pandas/pyarrow only when reading real parquet files.
    try:
        import pandas as pd  # noqa: PLC0415
    except ImportError as exc:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source="real_hl_parquet",
            reason=f"pandas_unavailable:{exc}",
            hl_shadow_meta=hl_shadow_meta,
            warnings=(f"pandas required to read parquet files: {exc}",),
        )

    def _to_utc_index(idx: Any) -> Any:
        dt_idx = pd.to_datetime(idx, utc=True, errors="coerce")
        if hasattr(dt_idx, "as_unit"):
            try:
                dt_idx = dt_idx.as_unit("ns")
            except (ValueError, TypeError):
                pass
        return dt_idx

    # Validate optional funding/premium directories up front if they exist or are symlinks
    for opt_dir in (funding_dir, live_funding_dir, premium_dir, live_premium_dir):
        if opt_dir.exists() or _is_symlink_or_reparse(opt_dir):
            _assert_contained_regular_path(root_path, opt_dir, allow_missing=False, allow_dir=True)

    # Finding M1: Discover funding parquet files independently of daily candle files AND
    # independently of the `coins` entry-universe filter so held funding-only coins settle
    # funding accurately while staying strictly out of `ohlcv` and entry `coins`.
    held_filter = (
        {str(c).strip().upper() for c in held_coins if str(c).strip()}
        if held_coins is not None
        else None
    )
    funding_allowed: Optional[set[str]] = None
    if wanted_filter is not None and held_filter is not None:
        funding_allowed = wanted_filter | held_filter
    funding_sources: Dict[str, List[Path]] = {}
    for f_dir in (funding_dir, live_funding_dir):
        if not f_dir.is_dir():
            continue
        for p_f in sorted(f_dir.glob("*.parquet")):
            c_key = p_f.stem.upper()
            if funding_allowed is not None and c_key not in funding_allowed:
                continue
            if _is_forbidden_secret_path(p_f):
                continue
            _assert_contained_regular_path(root_path, p_f, allow_missing=False, allow_dir=False)
            funding_sources.setdefault(c_key, []).append(p_f)

    ohlcv: Dict[str, Dict[str, Dict[str, float]]] = {}
    funding_sum: Dict[str, Dict[str, float]] = {}
    funding_hourly_mean: Dict[str, Dict[str, float]] = {}
    premium: Dict[str, Dict[str, float]] = {}
    all_dates: set[str] = set()
    warnings: List[str] = []

    as_of_pd = pd.Timestamp(as_of_dt)

    def _load_coin_funding(coin_id: str, fund_paths: Sequence[Path]) -> Tuple[Dict[str, float], Dict[str, float]]:
        c_f_sum: Dict[str, float] = {}
        c_f_mean: Dict[str, float] = {}
        raw_parts: List[Any] = []
        for p_fund in fund_paths:
            if not (p_fund.exists() or _is_symlink_or_reparse(p_fund)):
                continue
            if _is_forbidden_secret_path(p_fund):
                continue
            _assert_contained_regular_path(root_path, p_fund, allow_missing=False, allow_dir=False)
            try:
                fdf = pd.read_parquet(p_fund)
                if fdf is not None and not fdf.empty and "rate" in fdf.columns:
                    f_idx = _to_utc_index(fdf.index)
                    f_mask = ~f_idx.isna()
                    fdf = fdf.loc[f_mask].copy()
                    fdf.index = f_idx[f_mask]
                    fdf = fdf.sort_index(kind="mergesort")
                    fdf = fdf[~fdf.index.duplicated(keep="last")]
                    fdf = fdf.loc[fdf.index <= as_of_pd]
                    rates = pd.to_numeric(fdf["rate"], errors="coerce")
                    rates = rates.replace([float("inf"), float("-inf")], float("nan")).dropna()
                    if not rates.empty:
                        rates = rates.clip(
                            lower=-_HL_MAX_HOURLY_FUNDING_ABS,
                            upper=_HL_MAX_HOURLY_FUNDING_ABS,
                        )
                        raw_parts.append(rates)
            except Exception as exc:
                warnings.append(f"funding:{coin_id}: read error ({exc})")

        if raw_parts:
            merged_rates = raw_parts[0] if len(raw_parts) == 1 else pd.concat(raw_parts)
            # Stable sort preserves archive-before-live order on equal timestamps so live wins
            merged_rates = merged_rates.sort_index(kind="mergesort")
            merged_rates = merged_rates[~merged_rates.index.duplicated(keep="last")]
            if not merged_rates.empty:
                day_keys = (merged_rates.index - pd.Timedelta(nanoseconds=1)).floor("D")
                grouped_sum = merged_rates.groupby(day_keys).sum()
                grouped_mean = merged_rates.groupby(day_keys).mean()
                for ts_day, f_sum_val in grouped_sum.items():
                    if (ts_day + pd.Timedelta(days=1)) > as_of_pd:
                        continue
                    d_str = ts_day.strftime("%Y-%m-%d")
                    f_sum_f = float(f_sum_val)
                    f_mean_f = float(grouped_mean.loc[ts_day])
                    if math.isfinite(f_sum_f) and math.isfinite(f_mean_f):
                        c_f_sum[d_str] = max(
                            -_HL_MAX_DAILY_FUNDING_ABS, min(_HL_MAX_DAILY_FUNDING_ABS, f_sum_f)
                        )
                        c_f_mean[d_str] = f_mean_f
        return c_f_sum, c_f_mean

    for coin in coin_keys:
        src_paths = coin_sources[coin]
        stem_hint = src_paths[0].stem
        coin_bars: Dict[str, Dict[str, float]] = {}
        prev_close: Optional[float] = None
        for p_d1 in src_paths:
            _assert_contained_regular_path(root_path, p_d1, allow_missing=False, allow_dir=False)
            try:
                df = pd.read_parquet(p_d1)
            except Exception as exc:
                warnings.append(f"d1:{coin}: read error ({exc})")
                continue

            min_cols = {"h", "l", "c", "v"}
            if df is None or df.empty or not min_cols.issubset(set(df.columns)):
                warnings.append(f"d1:{coin}: missing required columns {sorted(min_cols)}")
                continue

            dt_idx = _to_utc_index(df.index)
            valid_ts_mask = ~dt_idx.isna()
            df = df.loc[valid_ts_mask].copy()
            df.index = dt_idx[valid_ts_mask]
            df = df.sort_index(kind="mergesort")
            df = df[~df.index.duplicated(keep="last")]

            # Mandatory closed-bar rule (GROUND_TRUTH.md §2): daily bar labelled D closes at D + 1 day.
            df = df.loc[(df.index + pd.Timedelta(days=1)) <= as_of_pd]
            if df.empty:
                continue

            has_open = "o" in df.columns
            cols = ["o", "h", "l", "c", "v"] if has_open else ["h", "l", "c", "v"]
            for ts, row in df[cols].iterrows():
                d_str = ts.strftime("%Y-%m-%d")
                c_raw = row["c"]
                o_raw = row["o"] if has_open else (prev_close if prev_close is not None else c_raw)
                bar = _validate_ohlcv_bar(
                    {"o": o_raw, "h": row["h"], "l": row["l"], "c": c_raw, "v": row["v"]},
                    coin,
                    d_str,
                )
                if bar is not None:
                    coin_bars[d_str] = bar
                    prev_close = bar["c"]
                    all_dates.add(d_str)

        if coin_bars:
            ohlcv[coin] = coin_bars

        # Merge raw timestamped observations from archive (`funding_recent`) + live (`live/funding`)
        # BEFORE daily aggregation (keep="last" on exact timestamps via stable sort).
        coin_f_sum, coin_f_mean = _load_coin_funding(coin, funding_sources.get(coin, ()))

        if coin_bars or coin_f_sum or coin_f_mean:
            funding_sum[coin] = coin_f_sum
            funding_hourly_mean[coin] = coin_f_mean
        if not coin_bars:
            continue

        # Merge raw timestamped observations from archive (`premium_m`) + live (`live/premium`)
        # BEFORE daily aggregation (keep="last" on exact timestamps via stable sort).
        coin_prem: Dict[str, float] = {}
        raw_prem_parts: List[Any] = []
        for pr_dir in (premium_dir, live_premium_dir):
            if not pr_dir.is_dir():
                continue
            p_prem = pr_dir / f"{stem_hint}.parquet"
            if not (p_prem.exists() or _is_symlink_or_reparse(p_prem)):
                p_prem = pr_dir / f"{coin}.parquet"
            if not (p_prem.exists() or _is_symlink_or_reparse(p_prem)):
                continue
            if _is_forbidden_secret_path(p_prem):
                continue
            _assert_contained_regular_path(root_path, p_prem, allow_missing=False, allow_dir=False)
            try:
                pdf = pd.read_parquet(p_prem)
                if pdf is not None and not pdf.empty and "p" in pdf.columns:
                    pr_idx = _to_utc_index(pdf.index)
                    pr_mask = ~pr_idx.isna()
                    pdf = pdf.loc[pr_mask].copy()
                    pdf.index = pr_idx[pr_mask]
                    pdf = pdf.sort_index(kind="mergesort")
                    pdf = pdf[~pdf.index.duplicated(keep="last")]
                    pdf = pdf.loc[pdf.index <= as_of_pd]
                    p_series = pd.to_numeric(pdf["p"], errors="coerce")
                    p_series = p_series.replace([float("inf"), float("-inf")], float("nan")).dropna()
                    if not p_series.empty:
                        raw_prem_parts.append(p_series)
            except Exception as exc:
                warnings.append(f"premium:{coin}: read error ({exc})")

        if raw_prem_parts:
            merged_prem = (
                raw_prem_parts[0]
                if len(raw_prem_parts) == 1
                else pd.concat(raw_prem_parts)
            )
            merged_prem = merged_prem.sort_index(kind="mergesort")
            merged_prem = merged_prem[~merged_prem.index.duplicated(keep="last")]
            if not merged_prem.empty:
                day_keys = merged_prem.index.floor("D")
                grouped_prem = merged_prem.groupby(day_keys).mean()
                for ts_day, p_val in grouped_prem.items():
                    if (ts_day + pd.Timedelta(days=1)) > as_of_pd:
                        continue
                    pf = float(p_val)
                    if math.isfinite(pf):
                        coin_prem[ts_day.strftime("%Y-%m-%d")] = pf

        premium[coin] = coin_prem

    # Load funding-only coins (present in funding_recent / live/funding but absent from d1)
    # into funding_sum / funding_hourly_mean ONLY — never into `ohlcv` or entry `coins`!
    d1_coin_set = set(coin_keys)
    for f_coin in sorted(funding_sources.keys()):
        if f_coin in d1_coin_set:
            continue
        f_sum_only, f_mean_only = _load_coin_funding(f_coin, funding_sources[f_coin])
        if f_sum_only or f_mean_only:
            funding_sum[f_coin] = f_sum_only
            funding_hourly_mean[f_coin] = f_mean_only

    sorted_dates = sorted(all_dates)
    if max_bars is not None:
        sorted_dates = sorted_dates[-int(max_bars):]
        keep_set = set(sorted_dates)
        for c in list(ohlcv.keys()):
            ohlcv[c] = {d: v for d, v in ohlcv[c].items() if d in keep_set}
            premium[c] = {d: v for d, v in premium.get(c, {}).items() if d in keep_set}
            if not ohlcv[c]:
                ohlcv.pop(c, None)
                premium.pop(c, None)
        # Finding M1: Preserve funding_sum & funding_hourly_mean for ALL retained dates
        # independently of whether a coin still has an OHLCV candle on those dates.
        for c in list(set(funding_sum.keys()) | set(funding_hourly_mean.keys())):
            f_s = {d: v for d, v in funding_sum.get(c, {}).items() if d in keep_set}
            f_m = {d: v for d, v in funding_hourly_mean.get(c, {}).items() if d in keep_set}
            if f_s or f_m or c in ohlcv:
                funding_sum[c] = f_s
                funding_hourly_mean[c] = f_m
            else:
                funding_sum.pop(c, None)
                funding_hourly_mean.pop(c, None)

    sorted_coins = tuple(sorted(ohlcv.keys()))
    if not sorted_dates or not sorted_coins:
        return HLMarketSnapshot(
            dates=(),
            coins=(),
            ohlcv={},
            funding_sum={},
            funding_hourly_mean={},
            premium={},
            available=False,
            data_source="real_hl_parquet",
            reason="no_valid_closed_bars",
            hl_shadow_meta=hl_shadow_meta,
            warnings=tuple(warnings),
        )

    return HLMarketSnapshot(
        dates=tuple(sorted_dates),
        coins=sorted_coins,
        ohlcv=ohlcv,
        funding_sum=funding_sum,
        funding_hourly_mean=funding_hourly_mean,
        premium=premium,
        available=True,
        data_source="real_hl_parquet",
        reason="ok",
        hl_shadow_meta=hl_shadow_meta,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# Pure Causal Math Helpers (Zero I/O, Zero Wall-Clock, Bit-Deterministic)
# ---------------------------------------------------------------------------


def _sample_std(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean_v = sum(values) / n
    var = sum((x - mean_v) ** 2 for x in values) / (n - 1)
    return math.sqrt(max(0.0, var))


def _normalize_unit_gross(raw: Mapping[str, float], max_gross: float = 1.0) -> Dict[str, float]:
    """Normalize a coin weight dict so sum(|w|) == max_gross (or 0 if all zero)."""
    gross = sum(abs(v) for v in raw.values() if math.isfinite(v))
    if gross <= 1e-12 or max_gross <= 0.0:
        return {}
    scale = max_gross / gross
    return {
        c: float(raw[c] * scale)
        for c in sorted(raw.keys())
        if math.isfinite(raw[c]) and abs(raw[c] * scale) > 1e-12
    }


def _clip_float(val: float, lo: float, hi: float) -> float:
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _deadband(val: float, band: float) -> float:
    if abs(val) <= band:
        return 0.0
    return val - band if val > 0.0 else val + band


def compute_causal_marathon_signals(
    snapshot: HLMarketSnapshot,
    bar_idx: int,
    exec_config: Optional[MarathonExecutionConfig] = None,
    sleeve_budgets: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Pure causal 5-sleeve alpha signal + central book netting at bar index `bar_idx`.

    STRICT CAUSALITY INVARIANT:
    Reads ONLY `snapshot.dates[0 : bar_idx + 1]`. Mutating or shuffling any bar
    at index `> bar_idx` leaves EVERY output field bit-for-bit identical.
    """
    cfg = exec_config or MarathonExecutionConfig()
    budgets = dict(DEFAULT_SLEEVE_BUDGETS if sleeve_budgets is None else sleeve_budgets)

    if not snapshot.available or snapshot.n_bars == 0:
        raise ValueError("cannot compute signals on empty/unavailable HLMarketSnapshot")
    if bar_idx < 0 or bar_idx >= snapshot.n_bars:
        raise IndexError(f"bar_idx={bar_idx} out of range for snapshot with {snapshot.n_bars} bars")

    prefix_dates = snapshot.dates[: bar_idx + 1]
    bar_date = prefix_dates[-1]

    # Collect strictly causal per-coin history up to bar_idx
    active_coins: List[str] = []
    coin_closes: Dict[str, List[float]] = {}
    coin_highs: Dict[str, List[float]] = {}
    coin_lows: Dict[str, List[float]] = {}
    coin_returns: Dict[str, List[float]] = {}
    coin_ret_by_date: Dict[str, Dict[str, float]] = {}
    coin_vols_daily: Dict[str, float] = {}
    coin_adv_usd: Dict[str, float] = {}

    for coin in snapshot.coins:
        c_bars = snapshot.ohlcv.get(coin)
        if not c_bars or bar_date not in c_bars:
            continue
        active_coins.append(coin)

        closes: List[float] = []
        highs: List[float] = []
        lows: List[float] = []
        dollar_vols: List[float] = []
        rets: List[float] = []
        ret_map: Dict[str, float] = {}
        prev_c: Optional[float] = None

        # Only look back up to 60 bars for O(1) bounded causal history
        hist_dates = prefix_dates[max(0, len(prefix_dates) - 60) :]
        for d in hist_dates:
            b = c_bars.get(d)
            if b is None:
                prev_c = None
                continue
            c_px = b["c"]
            closes.append(c_px)
            highs.append(b["h"])
            lows.append(b["l"])
            dollar_vols.append(c_px * b["v"])
            if prev_c is not None and prev_c > 0.0:
                r = (c_px / prev_c) - 1.0
                if math.isfinite(r):
                    rets.append(r)
                    ret_map[d] = r
            prev_c = c_px

        coin_closes[coin] = closes
        coin_highs[coin] = highs
        coin_lows[coin] = lows
        coin_returns[coin] = rets
        coin_ret_by_date[coin] = ret_map

        vol_slice = rets[-cfg.vol_window_bars :]
        raw_vol = _sample_std(vol_slice) if len(vol_slice) >= 3 else 0.03
        coin_vols_daily[coin] = _clip_float(raw_vol, 0.005, 0.25)

        adv_slice = dollar_vols[-cfg.vol_window_bars :]
        coin_adv_usd[coin] = (sum(adv_slice) / len(adv_slice)) if adv_slice else 0.0

    # Preserve all coins with a valid bar on bar_date so held positions that exit the Top-40
    # entry universe are STILL marked to market, accrue funding, and liquidate cleanly (Finding #8).
    all_bar_coins: List[str] = list(active_coins)

    # Strictly causal liquid top-40 entry universe filter when > 40 coins are present
    ranked_by_adv = sorted(active_coins, key=lambda c: (-coin_adv_usd[c], c))
    if len(active_coins) > 40:
        liquid_top = [c for c in ranked_by_adv if coin_adv_usd[c] > 0.0][:40]
        if len(liquid_top) >= 10:
            active_coins = sorted(liquid_top)
            ranked_by_adv = sorted(active_coins, key=lambda c: (-coin_adv_usd[c], c))
    positive_adv = [c for c in ranked_by_adv if coin_adv_usd[c] > 0.0]
    if len(positive_adv) >= 10:
        large_cap_coins = sorted(positive_adv[:10])
    elif positive_adv:
        # Top half by ADV (up to 10) intersected/supplemented by canonical large-caps when small universe
        large_set = set(positive_adv[: min(10, max(1, len(positive_adv) // 3))])
        large_set.update(c for c in active_coins if c in CANONICAL_LARGE_CAP_COINS)
        large_cap_coins = sorted(large_set)
    else:
        large_cap_coins = sorted(c for c in active_coins if c in CANONICAL_LARGE_CAP_COINS)

    # Strictly causal market regime metrics (computed over prefix_dates <= bar_idx)
    mkt_window_dates = prefix_dates[max(0, len(prefix_dates) - 35) :]
    mkt_daily_rets: List[float] = []
    for d in mkt_window_dates:
        day_rs = [coin_ret_by_date[c][d] for c in active_coins if d in coin_ret_by_date[c]]
        if day_rs:
            # Equal-weighted cross-sectional market return, anchored with BTC if present
            ew_r = sum(day_rs) / len(day_rs)
            if "BTC" in coin_ret_by_date and d in coin_ret_by_date["BTC"]:
                mkt_r = 0.5 * coin_ret_by_date["BTC"][d] + 0.5 * ew_r
            else:
                mkt_r = ew_r
            mkt_daily_rets.append(mkt_r)

    mkt_ret_1d = mkt_daily_rets[-1] if mkt_daily_rets else 0.0
    if len(mkt_daily_rets) >= 3:
        prod3 = 1.0
        for r in mkt_daily_rets[-3:]:
            prod3 *= max(0.01, 1.0 + r)
        mkt_ret_3d = prod3 - 1.0
    else:
        mkt_ret_3d = mkt_ret_1d

    mkt_vol_short_d = _sample_std(mkt_daily_rets[-5:]) if len(mkt_daily_rets) >= 3 else 0.02
    mkt_vol_long_d = _sample_std(mkt_daily_rets[-30:]) if len(mkt_daily_rets) >= 5 else max(mkt_vol_short_d, 0.02)
    mkt_vol_short_ann = mkt_vol_short_d * SQRT_DAYS_PER_YEAR
    mkt_vol_long_ann = max(0.10, mkt_vol_long_d * SQRT_DAYS_PER_YEAR)
    vol_ratio = mkt_vol_short_ann / mkt_vol_long_ann

    # Contagion breadth: fraction of active coins down > 5% on bar_date
    today_rets = [coin_ret_by_date[c][bar_date] for c in active_coins if bar_date in coin_ret_by_date[c]]
    crash_breadth = (
        sum(1 for r in today_rets if r <= -0.05) / len(today_rets) if today_rets else 0.0
    )

    # Trend clarity (10d directional efficiency ratio)
    if len(mkt_daily_rets) >= 5:
        recent10 = mkt_daily_rets[-10:]
        net_move = abs(sum(recent10))
        path_len = sum(abs(r) for r in recent10)
        trend_clarity = _clip_float(net_move / max(path_len, 1e-9), 0.0, 1.0)
    else:
        trend_clarity = 0.0

    # Crash intensity kappa in [0, 1] for tail_crash_overlay
    mkt_dd_shock = min(0.0, mkt_ret_1d) + 0.5 * min(0.0, mkt_ret_3d)
    vol_jump_signal = (vol_ratio - 1.35) / 0.90
    dd_jump_signal = (-mkt_dd_shock - 0.03) / 0.07
    breadth_jump_signal = (crash_breadth - 0.45) / 0.35
    crash_intensity = _clip_float(max(vol_jump_signal, dd_jump_signal, breadth_jump_signal), 0.0, 1.0)

    # --- Sleeve 1: carry_funding_xs ---
    raw_s1: Dict[str, float] = {}
    ann_funding_ema: Dict[str, float] = {}
    for coin in active_coins:
        f_map = snapshot.funding_hourly_mean.get(coin)
        if not f_map:
            continue
        f_vals: List[float] = []
        for d in prefix_dates[max(0, len(prefix_dates) - 7) :]:
            if d in f_map:
                f_vals.append(f_map[d] * 24.0 * DAYS_PER_YEAR)
        if not f_vals:
            continue
        ema = f_vals[0]
        alpha_f = 0.50  # 3-day EMA smoothing
        for fv in f_vals[1:]:
            ema = alpha_f * fv + (1.0 - alpha_f) * ema
        ann_funding_ema[coin] = ema

    carry_clarity = 0.0
    if ann_funding_ema:
        mean_f = sum(ann_funding_ema.values()) / len(ann_funding_ema)
        spread_f = _sample_std(list(ann_funding_ema.values())) if len(ann_funding_ema) >= 2 else abs(mean_f)
        carry_clarity = _clip_float(spread_f / 0.25, 0.0, 1.0)
        for coin in sorted(ann_funding_ema.keys()):
            f_ann = ann_funding_ema[coin]
            xs_demeaned = f_ann - mean_f if len(ann_funding_ema) >= 2 else f_ann
            # Level tilt outside HL resting band (10.95%/yr floor)
            level_tilt = 0.0
            if f_ann > 0.15:
                level_tilt = (f_ann - 0.15) * 0.35
            elif f_ann < -0.05:
                level_tilt = (f_ann + 0.05) * 0.35
            # Short high positive funding / long negative funding
            combined_carry = -(xs_demeaned + level_tilt)
            vol_ann = max(coin_vols_daily[coin] * SQRT_DAYS_PER_YEAR, 0.20)
            score = _clip_float(combined_carry / vol_ann, -2.5, 2.5)
            if abs(score) > 1e-6:
                raw_s1[coin] = score

    sleeve1 = _normalize_unit_gross(raw_s1, 1.0)

    # --- Sleeve 2: trend_breakout_mtf ---
    raw_s2: Dict[str, float] = {}
    for coin in active_coins:
        closes = coin_closes[coin]
        highs = coin_highs[coin]
        lows = coin_lows[coin]
        if len(closes) < cfg.min_warmup_bars:
            continue
        sig_d = coin_vols_daily[coin]
        c_now = closes[-1]
        mom_parts: List[Tuple[float, float]] = []
        for h_days, w_h in ((5, 0.40), (14, 0.35), (30, 0.25)):
            if len(closes) > h_days:
                c_prev = closes[-1 - h_days]
                if c_prev > 0.0:
                    ret_h = (c_now / c_prev) - 1.0
                    z_h = math.tanh(ret_h / max(sig_d * math.sqrt(h_days) * 1.5, 1e-4))
                    mom_parts.append((w_h, z_h))
        if not mom_parts:
            # Short warm-up fallback using longest available span >= min_warmup_bars - 1
            span = len(closes) - 1
            c_prev = closes[0]
            if span >= 2 and c_prev > 0.0:
                ret_h = (c_now / c_prev) - 1.0
                z_h = math.tanh(ret_h / max(sig_d * math.sqrt(span) * 1.5, 1e-4))
                mom_parts.append((1.0, z_h))
        if not mom_parts:
            continue
        w_sum = sum(w for w, _ in mom_parts)
        mom_score = sum(w * z for w, z in mom_parts) / w_sum

        # 14-day Donchian channel breakout position in [-1, 1]
        win_n = min(14, len(highs))
        hi_max = max(highs[-win_n:])
        lo_min = min(lows[-win_n:])
        rng = hi_max - lo_min
        if rng > 1e-12:
            breakout = 2.0 * ((c_now - lo_min) / rng) - 1.0
        else:
            breakout = 0.0

        vol_ann = max(sig_d * SQRT_DAYS_PER_YEAR, 0.25)
        score = ((mom_score + 0.35 * breakout) / 1.35) / vol_ann
        if abs(score) > 1e-6:
            raw_s2[coin] = score

    sleeve2 = _normalize_unit_gross(raw_s2, 1.0)

    # --- Sleeve 3: basis_premium_reversion ---
    raw_s3: Dict[str, float] = {}
    for coin in active_coins:
        p_map = snapshot.premium.get(coin)
        if not p_map or bar_date not in p_map:
            continue
        p_hist: List[float] = []
        for d in prefix_dates[max(0, len(prefix_dates) - 20) :]:
            if d in p_map:
                p_hist.append(p_map[d])
        if len(p_hist) < 3:
            continue
        p_now = p_hist[-1]
        p_mean = sum(p_hist) / len(p_hist)
        p_std = max(_sample_std(p_hist), 0.0005)
        z_prem = (p_now - p_mean) / p_std
        z_db = _deadband(z_prem, 0.35)
        if abs(z_db) > 1e-6:
            vol_ann = max(coin_vols_daily[coin] * SQRT_DAYS_PER_YEAR, 0.25)
            # Revert extreme positive premium (short) / extreme negative discount (long)
            raw_s3[coin] = -math.tanh(z_db / 2.0) / vol_ann

    sleeve3 = _normalize_unit_gross(raw_s3, 1.0)

    # --- Sleeve 4: vol_compression_breakout ---
    raw_s4: Dict[str, float] = {}
    for coin in active_coins:
        closes = coin_closes[coin]
        highs = coin_highs[coin]
        lows = coin_lows[coin]
        rets = coin_returns[coin]
        if len(closes) < max(cfg.min_warmup_bars, 6) or len(rets) < 5:
            continue
        vol_short = max(_sample_std(rets[-5:]), 0.003)
        vol_long = max(_sample_std(rets[-25:]) if len(rets) >= 8 else coin_vols_daily[coin], 0.005)
        squeeze_ratio = vol_short / vol_long
        compression = _clip_float((1.05 - squeeze_ratio) / 0.55, 0.0, 1.0)
        if compression <= 1e-6:
            continue
        c_now = closes[-1]
        c_3 = closes[-4]
        if c_3 <= 0.0:
            continue
        ret_3 = (c_now / c_3) - 1.0
        direction = math.tanh(ret_3 / max(vol_short * math.sqrt(3.0), 0.01))
        # Range expansion check on current bar vs prior 5 bars
        ranges = [(highs[k] - lows[k]) / max(closes[k], 1e-12) for k in range(max(0, len(closes) - 6), len(closes))]
        prior_rng = (sum(ranges[:-1]) / len(ranges[:-1])) if len(ranges) > 1 else ranges[-1]
        expansion = _clip_float((ranges[-1] / max(prior_rng, 1e-6)) - 1.0, 0.0, 1.0)
        vol_ann = max(coin_vols_daily[coin] * SQRT_DAYS_PER_YEAR, 0.25)
        score = (compression * direction * (1.0 + 0.5 * expansion)) / vol_ann
        if abs(score) > 1e-6:
            raw_s4[coin] = score

    sleeve4 = _normalize_unit_gross(raw_s4, 1.0)

    # --- Sleeve 5: tail_crash_overlay ---
    raw_s5: Dict[str, float] = {}
    if crash_intensity > 0.05 and len(active_coins) > 0:
        for coin in active_coins:
            if len(coin_closes[coin]) < cfg.min_warmup_bars:
                continue
            # Defensive short beta hedge weighted toward higher-vol coins & liquid cores
            beta_weight = coin_vols_daily[coin] * (1.25 if coin in CANONICAL_LARGE_CAP_COINS else 1.0)
            raw_s5[coin] = -beta_weight
    sleeve5 = _normalize_unit_gross(raw_s5, crash_intensity) if raw_s5 else {}

    sleeve_weights: Dict[str, Dict[str, float]] = {
        "carry_funding_xs": sleeve1,
        "trend_breakout_mtf": sleeve2,
        "basis_premium_reversion": sleeve3,
        "vol_compression_breakout": sleeve4,
        "tail_crash_overlay": sleeve5,
    }

    # --- Central Book Netting (saves opposite-side turnover across sleeves) ---
    # Renormalize non-tail budgets over active non-tail sleeves so missing optional feeds
    # (e.g. premium_m absent) degrade gracefully without under-allocating active sleeves.
    non_tail_names = ("carry_funding_xs", "trend_breakout_mtf", "basis_premium_reversion", "vol_compression_breakout")
    active_non_tail = [s for s in non_tail_names if sleeve_weights[s]]
    non_tail_target_sum = sum(budgets.get(s, 0.0) for s in non_tail_names)
    eff_budgets: Dict[str, float] = {}
    if active_non_tail:
        active_sum = sum(budgets.get(s, 0.0) for s in active_non_tail)
        scale_nt = (non_tail_target_sum / active_sum) if active_sum > 0.0 else (non_tail_target_sum / len(active_non_tail))
        for s in non_tail_names:
            eff_budgets[s] = (budgets.get(s, 0.0) * scale_nt) if s in active_non_tail else 0.0
    else:
        for s in non_tail_names:
            eff_budgets[s] = 0.0
    eff_budgets["tail_crash_overlay"] = budgets.get("tail_crash_overlay", 0.12) if sleeve5 else 0.0

    pre_net_gross = 0.0
    netted_raw: Dict[str, float] = {}
    for s_name in SLEEVE_NAMES:
        b_w = eff_budgets[s_name]
        if b_w <= 0.0:
            continue
        for coin, w_val in sleeve_weights[s_name].items():
            contrib = b_w * w_val
            pre_net_gross += abs(contrib)
            netted_raw[coin] = netted_raw.get(coin, 0.0) + contrib

    netted_weights = {
        c: float(netted_raw[c])
        for c in sorted(netted_raw.keys())
        if abs(netted_raw[c]) > 1e-12
    }
    post_net_gross = sum(abs(v) for v in netted_weights.values())
    netting_efficiency_pct = (
        ((1.0 - (post_net_gross / pre_net_gross)) * 100.0)
        if pre_net_gross > 1e-12
        else 0.0
    )

    # Strictly causal ex-ante portfolio annualized volatility (shrunk 20d covariance)
    portfolio_vol_ann = 0.0
    unit_vol_weights: Dict[str, float] = {}
    if netted_weights:
        eval_dates = prefix_dates[max(0, len(prefix_dates) - cfg.vol_window_bars) :]
        port_rets: List[float] = []
        for d in eval_dates:
            pr = 0.0
            any_r = False
            for coin, w_val in netted_weights.items():
                r_d = coin_ret_by_date.get(coin, {}).get(d)
                if r_d is not None:
                    pr += w_val * r_d
                    any_r = True
            if any_r:
                port_rets.append(pr)
        sample_var = (_sample_std(port_rets) ** 2) if len(port_rets) >= 3 else 0.0
        diag_var = sum((w_val * coin_vols_daily[c]) ** 2 for c, w_val in netted_weights.items())
        if len(port_rets) >= 3:
            lam = cfg.cov_diag_shrinkage
            shrunk_var = (1.0 - lam) * sample_var + lam * diag_var
        else:
            shrunk_var = diag_var
        shrunk_vol_ann = math.sqrt(max(0.0, shrunk_var)) * SQRT_DAYS_PER_YEAR
        # Correlated crypto floor prevents accidental 3x over-leverage when cross-coin correlation spikes
        gross_w = max(post_net_gross, 1e-9)
        w_avg_coin_vol_ann = (
            sum(abs(w_val) * coin_vols_daily[c] * SQRT_DAYS_PER_YEAR for c, w_val in netted_weights.items())
            / gross_w
        )
        corr_floor_ann = 0.35 * gross_w * w_avg_coin_vol_ann
        portfolio_vol_ann = max(0.08, shrunk_vol_ann, corr_floor_ann)
        unit_vol_weights = {
            c: float(w_val / portfolio_vol_ann)
            for c, w_val in sorted(netted_weights.items())
        }

    return {
        "active_coins": tuple(active_coins),
        "all_bar_coins": tuple(all_bar_coins),
        "all_coin_adv_usd": {c: float(coin_adv_usd[c]) for c in all_bar_coins},
        "all_coin_vols_daily": {c: float(coin_vols_daily[c]) for c in all_bar_coins},
        "bar_date": bar_date,
        "bar_idx": int(bar_idx),
        "coin_adv_usd": {c: float(coin_adv_usd[c]) for c in active_coins},
        "coin_vols_daily": {c: float(coin_vols_daily[c]) for c in active_coins},
        "effective_sleeve_budgets": eff_budgets,
        "large_cap_coins": tuple(large_cap_coins),
        "netted_weights": netted_weights,
        "netting_efficiency_pct": float(max(0.0, netting_efficiency_pct)),
        "portfolio_vol_ann": float(portfolio_vol_ann),
        "post_net_gross": float(post_net_gross),
        "pre_net_gross": float(pre_net_gross),
        "regime_signals": {
            "carry_clarity": float(carry_clarity),
            "crash_breadth": float(crash_breadth),
            "crash_intensity": float(crash_intensity),
            "mkt_ret_1d": float(mkt_ret_1d),
            "mkt_ret_3d": float(mkt_ret_3d),
            "mkt_vol_long_ann": float(mkt_vol_long_ann),
            "mkt_vol_short_ann": float(mkt_vol_short_ann),
            "trend_clarity": float(trend_clarity),
            "vol_ratio": float(vol_ratio),
        },
        "sleeve_weights": sleeve_weights,
        "unit_vol_weights": unit_vol_weights,
    }


def compute_tier_target_weights(
    tier_spec: MarathonTierSpec,
    unit_vol_weights: Mapping[str, float],
    regime_signals: Mapping[str, float],
    current_drawdown: float,
    dd_halted: bool,
    exec_config: Optional[MarathonExecutionConfig] = None,
) -> Dict[str, Any]:
    """Scale causal unit-vol netted weights to a tier's vol/leverage/DD/margin limits.

    Pure function — depends ONLY on causal inputs at bar `t`.
    """
    cfg = exec_config or MarathonExecutionConfig()
    if not math.isfinite(current_drawdown):
        raise ValueError(f"current_drawdown must be finite, got {current_drawdown!r}")

    risk_clips: List[Dict[str, Any]] = []
    halted = bool(dd_halted)

    # Hard drawdown brake check (sticky halt; reductions never blocked)
    if current_drawdown <= tier_spec.dd_halt:
        halted = True
        risk_clips.append(
            {
                "reason": "dd_hard_halt",
                "tier_id": tier_spec.tier_id,
                "current_drawdown": float(current_drawdown),
                "dd_halt": float(tier_spec.dd_halt),
            }
        )

    if halted:
        return {
            "dd_halted": True,
            "dd_scale": 0.0,
            "effective_max_gross": 0.0,
            "effective_per_coin_cap": 0.0,
            "effective_target_vol_ann": 0.0,
            "regime_label": "DD_HARD_HALT",
            "risk_clips": risk_clips,
            "target_weights": {},
        }

    # Determine tier effective vol target, max_gross, per_coin_cap
    eff_max_gross = float(tier_spec.max_gross)
    eff_per_coin_cap = float(tier_spec.per_coin_cap)
    dd_scale = 1.0

    if tier_spec.is_dynamic_ratchet:
        vol_ratio = float(regime_signals.get("vol_ratio", 1.0))
        vol_short = float(regime_signals.get("mkt_vol_short_ann", 0.35))
        mkt_1d = float(regime_signals.get("mkt_ret_1d", 0.0))
        mkt_3d = float(regime_signals.get("mkt_ret_3d", 0.0))
        breadth = float(regime_signals.get("crash_breadth", 0.0))
        trend_cl = float(regime_signals.get("trend_clarity", 0.0))
        carry_cl = float(regime_signals.get("carry_clarity", 0.0))

        is_vol_shock = vol_ratio >= 1.60 or vol_short >= 0.85
        is_contagion = mkt_1d <= -0.06 or mkt_3d <= -0.11 or breadth >= 0.55
        is_dd_clamp = current_drawdown <= tier_spec.dd_brake_start  # <= -0.12

        if is_dd_clamp or is_vol_shock or is_contagion:
            # Clamp straight down to 0.10 vol (and further linearly if DD approaches -0.20)
            if is_dd_clamp:
                frac_to_halt = _clip_float(
                    (current_drawdown - tier_spec.dd_halt)
                    / max(tier_spec.dd_brake_start - tier_spec.dd_halt, 1e-9),
                    0.20,
                    1.0,
                )
                eff_vol = tier_spec.shock_vol_clamp_ann * frac_to_halt
                dd_scale = frac_to_halt
                regime_label = "DRAWDOWN_CLAMP"
            elif is_contagion:
                eff_vol = tier_spec.shock_vol_clamp_ann
                regime_label = "CONTAGION_CLAMP"
            else:
                eff_vol = tier_spec.shock_vol_clamp_ann
                regime_label = "VOL_SHOCK_CLAMP"
            eff_max_gross = min(eff_max_gross, float(tier_spec.shock_max_gross))
            eff_per_coin_cap = min(eff_per_coin_cap, float(tier_spec.shock_per_coin_cap))
            risk_clips.append(
                {
                    "reason": f"dynamic_ratchet_{regime_label.lower()}",
                    "effective_target_vol_ann": float(eff_vol),
                    "vol_ratio": vol_ratio,
                    "mkt_ret_1d": mkt_1d,
                    "current_drawdown": float(current_drawdown),
                }
            )
        elif vol_ratio >= 1.25 or vol_short >= 0.60 or current_drawdown <= -0.07:
            # Defensive intermediate step-down between 0.35 and 0.10
            stress = max(
                _clip_float((vol_ratio - 1.25) / 0.35, 0.0, 1.0),
                _clip_float((vol_short - 0.60) / 0.25, 0.0, 1.0),
                _clip_float((-current_drawdown - 0.07) / 0.05, 0.0, 1.0),
            )
            eff_vol = tier_spec.target_vol_ann - stress * (
                tier_spec.target_vol_ann - tier_spec.min_vol_ann
            )
            eff_max_gross = tier_spec.shock_max_gross + (1.0 - stress) * (
                tier_spec.max_gross - tier_spec.shock_max_gross
            )
            eff_per_coin_cap = tier_spec.shock_per_coin_cap + (1.0 - stress) * (
                tier_spec.per_coin_cap - tier_spec.shock_per_coin_cap
            )
            regime_label = "ELEVATED_VOL_DEFENSE"
        elif (
            vol_short <= 0.50
            and vol_ratio <= 1.15
            and current_drawdown > -0.04
            and (trend_cl >= 0.25 or carry_cl >= 0.15)
        ):
            # Calm low-vol trending / healthy carry regime: ratchet cleanly up toward 0.50
            clarity = _clip_float(max(trend_cl / 0.50, carry_cl / 0.40), 0.35, 1.0)
            eff_vol = tier_spec.target_vol_ann + clarity * (
                tier_spec.max_vol_ann - tier_spec.target_vol_ann
            )
            regime_label = "CALM_TREND_CARRY_RATCHET"
        else:
            eff_vol = tier_spec.target_vol_ann
            regime_label = "BASE_NEUTRAL"
    else:
        # Static target-vol tier with smooth linear drawdown brake between dd_brake_start and dd_halt
        if current_drawdown < tier_spec.dd_brake_start:
            dd_scale = _clip_float(
                (current_drawdown - tier_spec.dd_halt)
                / max(tier_spec.dd_brake_start - tier_spec.dd_halt, 1e-9),
                0.15,
                1.0,
            )
            regime_label = "DD_BRAKE_ACTIVE"
            risk_clips.append(
                {
                    "reason": "dd_brake_throttle",
                    "dd_scale": float(dd_scale),
                    "current_drawdown": float(current_drawdown),
                }
            )
        else:
            regime_label = "STATIC_TARGET_VOL"
        eff_vol = tier_spec.target_vol_ann * dd_scale
        eff_max_gross = tier_spec.max_gross * dd_scale

    if not unit_vol_weights or eff_vol <= 0.0:
        return {
            "dd_halted": False,
            "dd_scale": float(dd_scale),
            "effective_max_gross": float(eff_max_gross),
            "effective_per_coin_cap": float(eff_per_coin_cap),
            "effective_target_vol_ann": float(eff_vol),
            "regime_label": regime_label,
            "risk_clips": risk_clips,
            "target_weights": {},
        }

    # 1. Scale unit-vol portfolio to tier's effective target vol
    scaled: Dict[str, float] = {
        c: float(w * eff_vol) for c, w in sorted(unit_vol_weights.items())
    }

    # 2. Enforce strict per-coin cap
    clipped_coins = 0
    for c in list(scaled.keys()):
        if abs(scaled[c]) > eff_per_coin_cap:
            scaled[c] = eff_per_coin_cap if scaled[c] > 0.0 else -eff_per_coin_cap
            clipped_coins += 1
    if clipped_coins > 0:
        risk_clips.append(
            {
                "reason": "per_coin_cap",
                "clipped_coins": clipped_coins,
                "cap": float(eff_per_coin_cap),
            }
        )

    # 3. Enforce strict gross leverage cap
    gross = sum(abs(v) for v in scaled.values())
    if gross > eff_max_gross and gross > 1e-12:
        g_scale = eff_max_gross / gross
        scaled = {c: float(v * g_scale) for c, v in scaled.items()}
        risk_clips.append(
            {
                "reason": "max_gross_cap",
                "pre_gross": float(gross),
                "post_gross": float(eff_max_gross),
            }
        )
        gross = eff_max_gross

    # 4. Enforce liquidation margin-buffer guard
    #    - Initial margin utilization: gross / perp_leverage <= max_margin_utilization (0.80)
    #    - Maintenance margin buffer:  1 - gross * mmr >= min_margin_buffer (and gross * mmr <= 0.45)
    max_gross_im = cfg.perp_leverage * cfg.max_margin_utilization
    max_gross_mm = min(0.45, 1.0 - cfg.min_margin_buffer) / cfg.maintenance_margin_rate
    # Causal 1-day stress move buffer (2.5-sigma daily market shock cannot breach maintenance margin)
    mkt_daily_vol = max(float(regime_signals.get("mkt_vol_short_ann", 0.35)) / SQRT_DAYS_PER_YEAR, 0.015)
    stress_move = min(0.25, max(0.06, 2.5 * mkt_daily_vol))
    # Require: 1 - gross * stress_move >= gross * mmr + min_margin_buffer * 0.5
    max_gross_stress = (1.0 - 0.5 * cfg.min_margin_buffer) / (stress_move + cfg.maintenance_margin_rate)
    margin_gross_limit = min(max_gross_im, max_gross_mm, max_gross_stress)

    if gross > margin_gross_limit and gross > 1e-12:
        m_scale = margin_gross_limit / gross
        scaled = {c: float(v * m_scale) for c, v in scaled.items()}
        risk_clips.append(
            {
                "reason": "liquidation_margin_buffer_guard",
                "pre_gross": float(gross),
                "post_gross": float(margin_gross_limit),
                "stress_move": float(stress_move),
            }
        )

    clean_weights = {c: float(v) for c, v in sorted(scaled.items()) if abs(v) > 1e-10}
    return {
        "dd_halted": False,
        "dd_scale": float(dd_scale),
        "effective_max_gross": float(eff_max_gross),
        "effective_per_coin_cap": float(eff_per_coin_cap),
        "effective_target_vol_ann": float(eff_vol),
        "regime_label": regime_label,
        "risk_clips": risk_clips,
        "target_weights": clean_weights,
    }


# ---------------------------------------------------------------------------
# Internal Mutable Tier Book State (Exact Decimal Accounting)
# ---------------------------------------------------------------------------


@dataclass
class _TierBookState:
    spec: MarathonTierSpec
    nav_usd: Decimal
    cash_usd: Decimal
    peak_nav_usd: Decimal
    max_drawdown: float = 0.0
    dd_halted: bool = False
    halt_reason: str = ""
    positions_qty: Dict[str, Decimal] = field(default_factory=dict)
    last_prices: Dict[str, Decimal] = field(default_factory=dict)
    cum_price_alpha_usd: Decimal = _ZERO
    cum_funding_carry_usd: Decimal = _ZERO
    cum_fees_usd: Decimal = _ZERO
    cum_slippage_usd: Decimal = _ZERO
    cum_net_pnl_usd: Decimal = _ZERO
    cum_traded_notional_usd: Decimal = _ZERO
    cum_internalized_usd: Decimal = _ZERO
    cum_unfilled_notional_usd: Decimal = _ZERO
    fills_count: int = 0
    partial_fills_count: int = 0
    rejected_orders_count: int = 0
    risk_clips_count: int = 0
    daily_returns: List[float] = field(default_factory=list)
    gross_history: List[float] = field(default_factory=list)
    netting_eff_history: List[float] = field(default_factory=list)
    active_regime: str = "WARMUP"
    effective_target_vol_ann: float = 0.0
    last_gross_leverage: float = 0.0
    last_net_exposure: float = 0.0
    nav_provisional: bool = False
    unresolved_funding_settlements: List[Dict[str, Any]] = field(default_factory=list)

    def clone(self) -> "_TierBookState":
        return _TierBookState(
            spec=self.spec,
            nav_usd=self.nav_usd,
            cash_usd=self.cash_usd,
            peak_nav_usd=self.peak_nav_usd,
            max_drawdown=self.max_drawdown,
            dd_halted=self.dd_halted,
            halt_reason=self.halt_reason,
            positions_qty=dict(self.positions_qty),
            last_prices=dict(self.last_prices),
            cum_price_alpha_usd=self.cum_price_alpha_usd,
            cum_funding_carry_usd=self.cum_funding_carry_usd,
            cum_fees_usd=self.cum_fees_usd,
            cum_slippage_usd=self.cum_slippage_usd,
            cum_net_pnl_usd=self.cum_net_pnl_usd,
            cum_traded_notional_usd=self.cum_traded_notional_usd,
            cum_internalized_usd=self.cum_internalized_usd,
            cum_unfilled_notional_usd=self.cum_unfilled_notional_usd,
            fills_count=self.fills_count,
            partial_fills_count=self.partial_fills_count,
            rejected_orders_count=self.rejected_orders_count,
            risk_clips_count=self.risk_clips_count,
            daily_returns=list(self.daily_returns),
            gross_history=list(self.gross_history),
            netting_eff_history=list(self.netting_eff_history),
            active_regime=self.active_regime,
            effective_target_vol_ann=self.effective_target_vol_ann,
            last_gross_leverage=self.last_gross_leverage,
            last_net_exposure=self.last_net_exposure,
            nav_provisional=bool(self.nav_provisional),
            unresolved_funding_settlements=[dict(x) for x in self.unresolved_funding_settlements],
        )

    def to_journal_snapshot_dict(self) -> Dict[str, Any]:
        """O(1) exact Decimal post-bar state snapshot stored in the authoritative journal."""
        return _sanitize_json(
            {
                "active_regime": self.active_regime,
                "cash_usd_dec": _dec_str(self.cash_usd),
                "cum_fees_usd_dec": _dec_str(self.cum_fees_usd),
                "cum_funding_carry_usd_dec": _dec_str(self.cum_funding_carry_usd),
                "cum_internalized_usd_dec": _dec_str(self.cum_internalized_usd),
                "cum_net_pnl_usd_dec": _dec_str(self.cum_net_pnl_usd),
                "cum_price_alpha_usd_dec": _dec_str(self.cum_price_alpha_usd),
                "cum_slippage_usd_dec": _dec_str(self.cum_slippage_usd),
                "cum_traded_notional_usd_dec": _dec_str(self.cum_traded_notional_usd),
                "cum_unfilled_notional_usd_dec": _dec_str(self.cum_unfilled_notional_usd),
                "dd_halted": bool(self.dd_halted),
                "effective_target_vol_ann": float(self.effective_target_vol_ann),
                "fills_count": int(self.fills_count),
                "halt_reason": self.halt_reason,
                "last_gross_leverage": float(self.last_gross_leverage),
                "last_net_exposure": float(self.last_net_exposure),
                "last_prices_dec": {c: _dec_str(p) for c, p in sorted(self.last_prices.items())},
                "max_drawdown": float(self.max_drawdown),
                "nav_provisional": bool(self.nav_provisional),
                "nav_usd_dec": _dec_str(self.nav_usd),
                "partial_fills_count": int(self.partial_fills_count),
                "peak_nav_usd_dec": _dec_str(self.peak_nav_usd),
                "positions_qty_dec": {
                    c: _dec_qty_str(q) for c, q in sorted(self.positions_qty.items()) if q != _ZERO
                },
                "rejected_orders_count": int(self.rejected_orders_count),
                "risk_clips_count": int(self.risk_clips_count),
                "unresolved_funding_settlements": [dict(x) for x in self.unresolved_funding_settlements],
            }
        )

    def to_state_dict(self) -> Dict[str, Any]:
        snap = self.to_journal_snapshot_dict()
        snap["daily_returns"] = [float(r) for r in self.daily_returns]
        snap["gross_history"] = [float(g) for g in self.gross_history]
        snap["netting_eff_history"] = [float(x) for x in self.netting_eff_history]
        snap["spec"] = self.spec.to_dict()
        return _sanitize_json(snap)

    @classmethod
    def from_state_dict(cls, spec: MarathonTierSpec, doc: Mapping[str, Any]) -> "_TierBookState":
        nav = _q_usd(_to_decimal(doc["nav_usd_dec"], f"{spec.tier_id}.nav_usd_dec"))
        cash = _q_usd(_to_decimal(doc["cash_usd_dec"], f"{spec.tier_id}.cash_usd_dec"))
        peak = _q_usd(_to_decimal(doc["peak_nav_usd_dec"], f"{spec.tier_id}.peak_nav_usd_dec"))
        pos = {
            str(c): _q_qty(_to_decimal(q, f"{spec.tier_id}.pos.{c}"))
            for c, q in (doc.get("positions_qty_dec") or {}).items()
        }
        pos = {c: q for c, q in pos.items() if q != _ZERO}
        prices = {
            str(c): _q_usd(_to_decimal(p, f"{spec.tier_id}.px.{c}"))
            for c, p in (doc.get("last_prices_dec") or {}).items()
        }
        return cls(
            spec=spec,
            nav_usd=nav,
            cash_usd=cash,
            peak_nav_usd=peak,
            max_drawdown=_clean_float(doc.get("max_drawdown", 0.0)),
            dd_halted=bool(doc.get("dd_halted", False)),
            halt_reason=str(doc.get("halt_reason", "")),
            positions_qty=pos,
            last_prices=prices,
            cum_price_alpha_usd=_q_usd(_to_decimal(doc.get("cum_price_alpha_usd_dec", "0"), "cum_price_alpha")),
            cum_funding_carry_usd=_q_usd(_to_decimal(doc.get("cum_funding_carry_usd_dec", "0"), "cum_funding")),
            cum_fees_usd=_q_usd(_to_decimal(doc.get("cum_fees_usd_dec", "0"), "cum_fees")),
            cum_slippage_usd=_q_usd(_to_decimal(doc.get("cum_slippage_usd_dec", "0"), "cum_slippage")),
            cum_net_pnl_usd=_q_usd(_to_decimal(doc.get("cum_net_pnl_usd_dec", "0"), "cum_net_pnl")),
            cum_traded_notional_usd=_q_usd(
                _to_decimal(doc.get("cum_traded_notional_usd_dec", "0"), "cum_traded_notional")
            ),
            cum_internalized_usd=_q_usd(
                _to_decimal(doc.get("cum_internalized_usd_dec", "0"), "cum_internalized")
            ),
            cum_unfilled_notional_usd=_q_usd(
                _to_decimal(doc.get("cum_unfilled_notional_usd_dec", "0"), "cum_unfilled_notional")
            ),
            fills_count=int(doc.get("fills_count", 0)),
            partial_fills_count=int(doc.get("partial_fills_count", 0)),
            rejected_orders_count=int(doc.get("rejected_orders_count", 0)),
            risk_clips_count=int(doc.get("risk_clips_count", 0)),
            daily_returns=[_clean_float(r) for r in (doc.get("daily_returns") or ())],
            gross_history=[_clean_float(g) for g in (doc.get("gross_history") or ())],
            netting_eff_history=[_clean_float(x) for x in (doc.get("netting_eff_history") or ())],
            active_regime=str(doc.get("active_regime", "WARMUP")),
            effective_target_vol_ann=_clean_float(doc.get("effective_target_vol_ann", 0.0)),
            last_gross_leverage=_clean_float(doc.get("last_gross_leverage", 0.0)),
            last_net_exposure=_clean_float(doc.get("last_net_exposure", 0.0)),
            nav_provisional=bool(doc.get("nav_provisional", False)),
            unresolved_funding_settlements=[
                dict(item)
                for item in (doc.get("unresolved_funding_settlements") or ())
                if isinstance(item, Mapping)
            ],
        )


# ---------------------------------------------------------------------------
# Performance & Summary Metrics
# ---------------------------------------------------------------------------


def _compute_tier_metrics(book: _TierBookState) -> Dict[str, Any]:
    init_eq = book.spec.initial_equity_usd
    cur_nav = book.nav_usd
    total_ret_dec = (cur_nav - init_eq) / init_eq if init_eq > _ZERO else _ZERO
    total_ret_pct = _dec_float(total_ret_dec * Decimal("100"), 4)

    n_rets = len(book.daily_returns)
    if n_rets >= 1 and cur_nav > _ZERO and init_eq > _ZERO:
        ratio = float(cur_nav / init_eq)
        log_cagr = (DAYS_PER_YEAR / float(n_rets)) * math.log(max(ratio, 1e-12))
        # Guard against float overflow on tiny samples (strict allow_nan=False)
        cagr_pct = math.expm1(_clip_float(log_cagr, -20.0, 10.0)) * 100.0
    elif cur_nav <= _ZERO:
        cagr_pct = -100.0
    else:
        cagr_pct = 0.0

    if n_rets >= 2:
        mean_r = sum(book.daily_returns) / n_rets
        std_r = _sample_std(book.daily_returns)
        realized_vol_ann_pct = std_r * SQRT_DAYS_PER_YEAR * 100.0
        sharpe = (mean_r / std_r) * SQRT_DAYS_PER_YEAR if std_r > 1e-12 else 0.0
    else:
        realized_vol_ann_pct = 0.0
        sharpe = 0.0

    cur_dd = (
        float((cur_nav / book.peak_nav_usd) - _ONE)
        if book.peak_nav_usd > _ZERO
        else 0.0
    )

    # Exact cumulative Decimal equity conservation check
    reconstructed_nav = _q_usd(
        init_eq
        + book.cum_price_alpha_usd
        + book.cum_funding_carry_usd
        + book.cum_fees_usd
        + book.cum_slippage_usd
    )
    residual_dec = _q_usd(cur_nav - reconstructed_nav)
    conservation_ok = abs(residual_dec) <= Decimal("0.000001")

    avg_gross = (sum(book.gross_history) / len(book.gross_history)) if book.gross_history else 0.0
    avg_netting_eff = (
        sum(book.netting_eff_history) / len(book.netting_eff_history)
        if book.netting_eff_history
        else 0.0
    )

    return _sanitize_json(
        {
            "active_regime": book.active_regime,
            "annualized_sample_warning": n_rets < 30,
            "avg_gross_leverage": round(avg_gross, 4),
            "avg_netting_efficiency_pct": round(avg_netting_eff, 4),
            "cagr_pct": round(cagr_pct, 4),
            "cash_usd": _dec_float(book.cash_usd, 6),
            "cum_fees_usd": _dec_float(book.cum_fees_usd, 6),
            "cum_funding_carry_usd": _dec_float(book.cum_funding_carry_usd, 6),
            "cum_internalized_usd": _dec_float(book.cum_internalized_usd, 4),
            "cum_net_pnl_usd": _dec_float(book.cum_net_pnl_usd, 6),
            "cum_price_alpha_usd": _dec_float(book.cum_price_alpha_usd, 6),
            "cum_slippage_usd": _dec_float(book.cum_slippage_usd, 6),
            "cum_traded_notional_usd": _dec_float(book.cum_traded_notional_usd, 4),
            "cum_unfilled_notional_usd": _dec_float(book.cum_unfilled_notional_usd, 4),
            "current_drawdown_pct": round(cur_dd * 100.0, 4),
            "current_gross_leverage": round(book.last_gross_leverage, 4),
            "current_nav_usd": _dec_float(cur_nav, 6),
            "current_nav_usd_dec": _dec_str(cur_nav),
            "current_net_exposure": round(book.last_net_exposure, 4),
            "dd_halted": bool(book.dd_halted),
            "effective_target_vol_ann": round(book.effective_target_vol_ann, 4),
            "equity_conservation_ok": bool(conservation_ok),
            "equity_conservation_residual_usd": _dec_float(residual_dec, 8),
            "fills_count": int(book.fills_count),
            "halt_reason": book.halt_reason,
            "initial_nav_usd": _dec_float(init_eq, 2),
            "label": book.spec.label,
            "max_drawdown_pct": round(book.max_drawdown * 100.0, 4),
            "nav_provisional": bool(book.nav_provisional),
            "open_positions_count": len(book.positions_qty),
            "partial_fills_count": int(book.partial_fills_count),
            "peak_nav_usd": _dec_float(book.peak_nav_usd, 6),
            "realized_vol_ann_pct": round(realized_vol_ann_pct, 4),
            "rejected_orders_count": int(book.rejected_orders_count),
            "return_days": int(n_rets),
            "risk_clips_count": int(book.risk_clips_count),
            "sharpe": round(sharpe, 4),
            "target_vol_ann": float(book.spec.target_vol_ann),
            "tier_id": book.spec.tier_id,
            "total_return_pct": total_ret_pct,
            "unresolved_funding_settlements_count": len(book.unresolved_funding_settlements),
        }
    )


# ---------------------------------------------------------------------------
# Hash-Chain Journal Verification (Standalone & Runner-Level)
# ---------------------------------------------------------------------------


def _verify_journal_chain_only(
    resolved_dir: Path,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Verify ONLY the append-only SHA-256 hash-chained journal file (no state cross-check)."""
    journal_path = resolved_dir / JOURNAL_FILENAME
    _assert_contained_regular_path(resolved_dir, journal_path, allow_missing=True)

    errors: List[str] = []
    entries = 0
    expected_prev = GENESIS_HASH
    head_hash = GENESIS_HASH
    records: List[Dict[str, Any]] = []

    if not journal_path.exists():
        return (
            {
                "entries": 0,
                "errors": errors,
                "genesis_hash": GENESIS_HASH,
                "head_hash": GENESIS_HASH,
                "journal_path": str(journal_path),
                "valid": True,
            },
            records,
        )

    try:
        raw_lines = journal_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return (
            {
                "entries": 0,
                "errors": [f"failed to read journal file: {exc}"],
                "genesis_hash": GENESIS_HASH,
                "head_hash": GENESIS_HASH,
                "journal_path": str(journal_path),
                "valid": False,
            },
            records,
        )

    for line_no, raw_line in enumerate(raw_lines, start=1):
        if not raw_line.strip():
            errors.append(f"line {line_no}: unexpected blank line in append-only journal")
            continue
        try:
            rec = json.loads(raw_line, parse_constant=_reject_non_finite_const)
        except (ValueError, TypeError) as exc:
            errors.append(f"line {line_no}: corrupt or non-RFC8259 JSON ({exc})")
            continue
        if not isinstance(rec, dict):
            errors.append(f"line {line_no}: journal entry is not a JSON object")
            continue

        entries += 1
        seq = rec.get("seq")
        if seq != entries or isinstance(seq, bool):
            errors.append(f"line {line_no}: expected seq={entries}, got {seq!r}")

        if rec.get("execution_mode") != EXECUTION_MODE:
            errors.append(
                f"line {line_no}: invalid execution_mode {rec.get('execution_mode')!r} (expected {EXECUTION_MODE!r})"
            )
        if rec.get("live_order_capable") is not False:
            errors.append(f"line {line_no}: live_order_capable must be False, got {rec.get('live_order_capable')!r}")
        if rec.get("live_orders_sent") != 0 or isinstance(rec.get("live_orders_sent"), bool):
            errors.append(f"line {line_no}: live_orders_sent must be 0, got {rec.get('live_orders_sent')!r}")

        prev_h = rec.get("prev_hash")
        if prev_h != expected_prev:
            errors.append(f"line {line_no}: prev_hash mismatch (expected {expected_prev}, got {prev_h!r})")

        recorded_hash = rec.get("entry_hash")
        if not isinstance(recorded_hash, str) or len(recorded_hash) != 64:
            errors.append(f"line {line_no}: missing or malformed entry_hash {recorded_hash!r}")
            expected_prev = str(recorded_hash or "")
            head_hash = expected_prev
            continue

        unsigned = {k: v for k, v in rec.items() if k != "entry_hash"}
        try:
            recomputed = hashlib.sha256(_canonical_json_bytes(unsigned)).hexdigest()
        except (ValueError, TypeError) as exc:
            errors.append(f"line {line_no}: canonical hash recomputation failed ({exc})")
            recomputed = ""

        if recomputed != recorded_hash:
            errors.append(
                f"line {line_no}: SHA-256 entry_hash tamper detected (expected {recomputed}, recorded {recorded_hash})"
            )

        expected_prev = recorded_hash
        head_hash = recorded_hash
        records.append(rec)

    return (
        {
            "entries": entries,
            "errors": errors,
            "genesis_hash": GENESIS_HASH,
            "head_hash": head_hash,
            "journal_path": str(journal_path),
            "valid": len(errors) == 0,
        },
        records,
    )


def verify_marathon_journal(
    state_dir: Union[str, Path] = DEFAULT_MARATHON_STATE_DIR,
) -> Dict[str, Any]:
    """Verify SHA-256 hash chain, sequence contiguity, strict JSON, and paper-only contract."""
    resolved_dir = validate_marathon_state_dir(state_dir)
    journal_path = resolved_dir / JOURNAL_FILENAME
    state_path = resolved_dir / STATE_FILENAME
    state_bak = state_path.with_name(state_path.name + fsutil.BAK)

    _assert_contained_regular_path(resolved_dir, journal_path, allow_missing=True)
    _assert_contained_regular_path(resolved_dir, state_path, allow_missing=True)
    _assert_contained_regular_path(resolved_dir, state_bak, allow_missing=True)

    chain_info, _records = _verify_journal_chain_only(resolved_dir)
    errors: List[str] = list(chain_info["errors"])
    entries = int(chain_info["entries"])
    head_hash = str(chain_info["head_hash"])

    state_head_matches = True
    if not journal_path.exists():
        if state_path.exists():
            try:
                st = _read_strict_json_with_bak(resolved_dir, state_path)
                if int(st.get("tick_count", 0)) != 0 or st.get("last_journal_hash") != GENESIS_HASH:
                    state_matches = False
                    errors.append(
                        f"journal missing at {journal_path} while state reports tick_count={st.get('tick_count')}"
                    )
                else:
                    state_matches = True
            except PermissionError:
                raise
            except Exception as exc:
                state_matches = False
                errors.append(f"failed to read state file while checking missing journal: {exc}")
            state_head_matches = state_matches
        return _sanitize_json(
            {
                "entries": 0,
                "errors": errors,
                "genesis_hash": GENESIS_HASH,
                "head_hash": GENESIS_HASH,
                "journal_path": str(journal_path),
                "state_head_matches": state_head_matches,
                "valid": len(errors) == 0,
            }
        )

    if state_path.exists():
        try:
            st = _read_strict_json_with_bak(resolved_dir, state_path)
            if st.get("last_journal_hash") != head_hash or int(st.get("tick_count", -1)) != entries:
                state_head_matches = False
                errors.append(
                    f"state/journal head mismatch: state(ticks={st.get('tick_count')}, "
                    f"hash={st.get('last_journal_hash')}) vs journal(ticks={entries}, hash={head_hash})"
                )
        except PermissionError:
            raise
        except Exception as exc:
            state_head_matches = False
            errors.append(f"failed to cross-check state file: {exc}")
    elif entries > 0:
        state_head_matches = False
        errors.append(
            f"state checkpoint missing at {state_path} while journal has {entries} committed entries"
        )

    return _sanitize_json(
        {
            "entries": entries,
            "errors": errors,
            "genesis_hash": GENESIS_HASH,
            "head_hash": head_hash,
            "journal_path": str(journal_path),
            "state_head_matches": state_head_matches,
            "valid": len(errors) == 0,
        }
    )


# ---------------------------------------------------------------------------
# Stateful Multi-Vol Paper Marathon Runner
# ---------------------------------------------------------------------------


class LivePaperMarathonRunner:
    """Fail-closed, deterministic 4-tier `$200k` Multi-Vol Live Paper Marathon Runner."""

    def __init__(
        self,
        state_dir: Union[str, Path] = DEFAULT_MARATHON_STATE_DIR,
        tiers: Sequence[MarathonTierSpec] = DEFAULT_MARATHON_TIERS,
        exec_config: Optional[MarathonExecutionConfig] = None,
        live: bool = False,
    ) -> None:
        _refuse_live(live, context="LivePaperMarathonRunner")
        self.state_dir: Path = validate_marathon_state_dir(state_dir)
        self.state_path: Path = self.state_dir / STATE_FILENAME
        self.journal_path: Path = self.state_dir / JOURNAL_FILENAME
        self.summary_path: Path = self.state_dir / SUMMARY_FILENAME
        self._assert_child_artifact_paths()

        self.exec_config: MarathonExecutionConfig = exec_config or MarathonExecutionConfig(live=False)
        if not tiers:
            raise ValueError("tiers must contain at least one MarathonTierSpec")
        tier_ids = [t.tier_id for t in tiers]
        if len(set(tier_ids)) != len(tier_ids):
            raise ValueError(f"duplicate tier_id in tiers: {tier_ids}")
        self.tiers: Tuple[MarathonTierSpec, ...] = tuple(tiers)
        self._tier_order: Tuple[str, ...] = tuple(tier_ids)

        self._tick_count: int = 0
        self._last_bar_date: Optional[str] = None
        self._last_journal_hash: str = GENESIS_HASH
        self._data_source: str = "uninitialized"
        self._universe_coins_count: int = 0
        self._hl_shadow_meta: Dict[str, Any] = {}
        self._books: Dict[str, _TierBookState] = {
            t.tier_id: _TierBookState(
                spec=t,
                nav_usd=t.initial_equity_usd,
                cash_usd=t.initial_equity_usd,
                peak_nav_usd=t.initial_equity_usd,
            )
            for t in self.tiers
        }

        if self.state_path.exists() or self.journal_path.exists():
            self._load_existing_state()

    def _assert_child_artifact_paths(self) -> None:
        """Verify all child persistence artifacts & backups are contained regular paths."""
        validate_marathon_state_dir(self.state_dir)
        for p in (
            self.journal_path,
            self.state_path,
            self.state_path.with_name(self.state_path.name + fsutil.BAK),
            self.summary_path,
            self.summary_path.with_name(self.summary_path.name + fsutil.BAK),
            self.state_dir / LOCK_FILENAME,
        ):
            _assert_contained_regular_path(self.state_dir, p, allow_missing=True)

    @property
    def tick_count(self) -> int:
        return self._tick_count

    @property
    def last_bar_date(self) -> Optional[str]:
        return self._last_bar_date

    @property
    def last_journal_hash(self) -> str:
        return self._last_journal_hash

    def _reconcile_from_journal_records(self, records: Sequence[Mapping[str, Any]]) -> None:
        """Rebuild exact in-memory runner state from validated authoritative journal records."""
        if not records:
            return
        last_rec = records[-1]
        self._tick_count = int(last_rec["seq"])
        self._last_bar_date = str(last_rec["bar_date"])
        self._last_journal_hash = str(last_rec["entry_hash"])
        self._data_source = str(last_rec.get("data_source", "unknown"))
        self._universe_coins_count = int(last_rec.get("universe_active_coins", 0))
        self._hl_shadow_meta = {}

        tiers_last = last_rec.get("tiers")
        if not isinstance(tiers_last, Mapping):
            raise RuntimeError("fail-closed: authoritative journal tail missing 'tiers' mapping")

        for spec in self.tiers:
            tid = spec.tier_id
            if tid not in tiers_last or not isinstance(tiers_last[tid], Mapping):
                raise RuntimeError(
                    f"fail-closed: authoritative journal tail missing tier {tid!r}"
                )
            t_last = tiers_last[tid]
            book_snap = t_last.get("book_state_dec")
            if not isinstance(book_snap, Mapping):
                raise RuntimeError(
                    f"fail-closed: authoritative journal entry seq={self._tick_count} "
                    f"for tier {tid!r} missing 'book_state_dec' required for checkpoint reconciliation"
                )
            daily_returns: List[float] = []
            gross_history: List[float] = []
            netting_eff_history: List[float] = []
            for rec in records:
                t_rec = (rec.get("tiers") or {}).get(tid)
                if not isinstance(t_rec, Mapping):
                    raise RuntimeError(
                        f"fail-closed: authoritative journal entry seq={rec.get('seq')} missing tier {tid!r}"
                    )
                daily_returns.append(
                    _clean_float(t_rec.get("day_return_exact", t_rec.get("day_return", 0.0)))
                )
                gross_history.append(
                    _clean_float(t_rec.get("gross_leverage_exact", t_rec.get("gross_leverage", 0.0)))
                )
                netting_map = rec.get("netting") or {}
                netting_eff_history.append(
                    _clean_float(
                        netting_map.get(
                            "netting_efficiency_pct_exact",
                            netting_map.get("netting_efficiency_pct", 0.0),
                        )
                    )
                )
            merged_doc = dict(book_snap)
            merged_doc["daily_returns"] = daily_returns
            merged_doc["gross_history"] = gross_history
            merged_doc["netting_eff_history"] = netting_eff_history
            self._books[tid] = _TierBookState.from_state_dict(spec, merged_doc)

    def _load_existing_state(self) -> None:
        """Load checkpoint reconciled against the authoritative journal; fail closed on tamper."""
        self._assert_child_artifact_paths()
        chain_only, parsed_records = _verify_journal_chain_only(self.state_dir)
        if not chain_only["valid"]:
            raise RuntimeError(
                f"fail-closed: journal integrity failure on reload at {self.state_dir}: {chain_only['errors']}"
            )

        journal_entries = int(chain_only["entries"])
        journal_head = str(chain_only["head_hash"])

        doc: Optional[Dict[str, Any]] = None
        if self.state_path.exists():
            doc = _read_strict_json_with_bak(self.state_dir, self.state_path)
            if not isinstance(doc, Mapping):
                raise ValueError(f"corrupt state file at {self.state_path}: expected JSON object")
            if doc.get("execution_mode") != EXECUTION_MODE:
                raise PermissionError(
                    f"fail-closed: persisted state execution_mode={doc.get('execution_mode')!r} != {EXECUTION_MODE!r}"
                )
            if doc.get("live_order_capable") is not False:
                raise PermissionError("fail-closed: persisted state live_order_capable must be False")
            if doc.get("live_orders_sent") != 0:
                raise PermissionError("fail-closed: persisted state live_orders_sent must be 0")

        if journal_entries == 0:
            if doc is None:
                return
            if int(doc.get("tick_count", 0)) != 0 or doc.get("last_journal_hash") != GENESIS_HASH:
                raise RuntimeError(
                    f"fail-closed: journal integrity failure on reload at {self.state_dir}: "
                    f"journal missing while state reports tick_count={doc.get('tick_count')}"
                )
            self._tick_count = 0
            self._last_bar_date = doc.get("last_bar_date")
            self._last_journal_hash = GENESIS_HASH
            return

        # Authoritative journal has >= 1 committed entries.
        # Fast path: checkpoint matches authoritative journal head exactly.
        if (
            doc is not None
            and int(doc.get("tick_count", -1)) == journal_entries
            and str(doc.get("last_journal_hash", "")) == journal_head
        ):
            self._tick_count = int(doc["tick_count"])
            self._last_bar_date = doc.get("last_bar_date")
            self._last_journal_hash = str(doc["last_journal_hash"])
            self._data_source = str(doc.get("data_source", "unknown"))
            self._universe_coins_count = int(doc.get("universe_coins_count", 0))
            self._hl_shadow_meta = dict(doc.get("hl_shadow_meta") or {})

            books_doc = doc.get("books")
            if not isinstance(books_doc, Mapping):
                raise ValueError("corrupt state file: missing 'books' mapping")
            for spec in self.tiers:
                if spec.tier_id not in books_doc:
                    raise ValueError(f"corrupt state file: missing tier {spec.tier_id!r}")
                self._books[spec.tier_id] = _TierBookState.from_state_dict(spec, books_doc[spec.tier_id])
            return

        # Reconcile path: checkpoint is missing or a verified prefix of the authoritative journal
        # (e.g., crash after journal commit before checkpoint rename completed).
        is_verified_prefix = False
        if doc is None:
            is_verified_prefix = True
        else:
            st_ticks = int(doc.get("tick_count", -1))
            st_hash = str(doc.get("last_journal_hash", ""))
            if st_ticks == 0 and st_hash == GENESIS_HASH:
                is_verified_prefix = True
            elif 0 < st_ticks < journal_entries and parsed_records[st_ticks - 1]["entry_hash"] == st_hash:
                is_verified_prefix = True

        if not is_verified_prefix:
            raise RuntimeError(
                f"fail-closed: journal integrity failure on reload at {self.state_dir}: "
                f"checkpoint diverged from authoritative journal "
                f"(state ticks={doc.get('tick_count') if doc else None}, "
                f"hash={doc.get('last_journal_hash') if doc else None}; "
                f"journal entries={journal_entries}, head={journal_head})"
            )

        with _marathon_state_lock(self.state_dir):
            self._reconcile_from_journal_records(parsed_records)
            if doc is not None:
                if int(doc.get("universe_coins_count", 0)) > self._universe_coins_count:
                    self._universe_coins_count = int(doc.get("universe_coins_count", 0))
                if isinstance(doc.get("hl_shadow_meta"), Mapping):
                    self._hl_shadow_meta = dict(doc["hl_shadow_meta"])
            self._write_checkpoint_durable()
            try:
                self._write_summary_projection()
            except OSError:
                pass

    def _snapshot_memory(self) -> Dict[str, Any]:
        return {
            "tick_count": self._tick_count,
            "last_bar_date": self._last_bar_date,
            "last_journal_hash": self._last_journal_hash,
            "data_source": self._data_source,
            "universe_coins_count": self._universe_coins_count,
            "hl_shadow_meta": dict(self._hl_shadow_meta),
            "books": {tid: b.clone() for tid, b in self._books.items()},
        }

    def _restore_memory(self, snap: Mapping[str, Any]) -> None:
        self._tick_count = int(snap["tick_count"])
        self._last_bar_date = snap["last_bar_date"]
        self._last_journal_hash = str(snap["last_journal_hash"])
        self._data_source = str(snap["data_source"])
        self._universe_coins_count = int(snap["universe_coins_count"])
        self._hl_shadow_meta = dict(snap["hl_shadow_meta"])
        self._books = dict(snap["books"])

    def _assert_journal_aligned_for_append(self) -> None:
        self._assert_child_artifact_paths()
        if not self.journal_path.exists():
            if self._tick_count != 0 or self._last_journal_hash != GENESIS_HASH:
                raise RuntimeError(
                    f"fail-closed: journal missing at {self.journal_path} while checkpoint "
                    f"reports tick_count={self._tick_count}"
                )
            return
        chain_only, _records = _verify_journal_chain_only(self.state_dir)
        if (
            not chain_only["valid"]
            or chain_only["entries"] != self._tick_count
            or chain_only["head_hash"] != self._last_journal_hash
        ):
            raise RuntimeError(
                f"fail-closed: journal/state head mismatch before append "
                f"(state ticks={self._tick_count}, hash={self._last_journal_hash}; "
                f"journal entries={chain_only['entries']}, head={chain_only['head_hash']}, "
                f"errors={chain_only['errors']})"
            )

    def _serialize_state_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "books": {tid: self._books[tid].to_state_dict() for tid in self._tier_order},
                "candidate_status": CANDIDATE_STATUS,
                "data_source": self._data_source,
                "exec_config": self.exec_config.to_dict(),
                "execution_mode": EXECUTION_MODE,
                "fee_schedule_verified": bool(self.exec_config.fee_schedule_verified),
                "hl_shadow_meta": self._hl_shadow_meta,
                "last_bar_date": self._last_bar_date,
                "last_journal_hash": self._last_journal_hash,
                "live_order_capable": False,
                "live_orders_sent": 0,
                "schema_version": SCHEMA_VERSION,
                "tick_count": int(self._tick_count),
                "tier_order": list(self._tier_order),
                "universe_coins_count": int(self._universe_coins_count),
            }
        )

    def build_summary(
        self,
        status: str = "OK",
        chain_override: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a strictly RFC-8259 JSON-safe terminal summary of all 4 `$200k` books."""
        chain = dict(chain_override) if chain_override is not None else verify_marathon_journal(self.state_dir)
        tiers_summary = {tid: _compute_tier_metrics(self._books[tid]) for tid in self._tier_order}
        return _sanitize_json(
            {
                "candidate_status": CANDIDATE_STATUS,
                "chain_integrity": chain,
                "data_source": self._data_source,
                "exec_config": self.exec_config.to_dict(),
                "execution_mode": EXECUTION_MODE,
                "fee_schedule_verified": bool(self.exec_config.fee_schedule_verified),
                "hl_shadow_meta": self._hl_shadow_meta,
                "last_bar_date": self._last_bar_date,
                "live_order_capable": False,
                "live_orders_sent": 0,
                "schema_version": SCHEMA_VERSION,
                "state_dir": str(self.state_dir),
                "status": status,
                "tick_count": int(self._tick_count),
                "tier_order": list(self._tier_order),
                "tiers": tiers_summary,
                "universe_coins_count": int(self._universe_coins_count),
            }
        )

    def _append_journal_atomic(self, journal_record: Mapping[str, Any]) -> None:
        """Authoritative commit step 1: append + flush + fsync journal FIRST.

        On any write/flush/fsync failure, truncates the journal back to its exact
        pre-append byte offset (or removes a newly created file) before re-raising.
        """
        self._assert_child_artifact_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _assert_contained_regular_path(self.state_dir, self.journal_path, allow_missing=True)

        line_bytes = _canonical_json_bytes(journal_record) + b"\n"
        pre_exists = self.journal_path.exists()
        pre_size = self.journal_path.stat().st_size if pre_exists else 0

        try:
            with open(self.journal_path, "ab") as fh:
                fh.write(line_bytes)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            try:
                if pre_exists:
                    with open(self.journal_path, "r+b") as tfh:
                        tfh.truncate(pre_size)
                        tfh.flush()
                        os.fsync(tfh.fileno())
                elif self.journal_path.exists():
                    self.journal_path.unlink()
            except OSError:
                pass
            raise

    def _write_checkpoint_durable(self, pre_serialized_state_bytes: Optional[bytes] = None) -> None:
        """Commit step 2: write `marathon_state.json` atomically AFTER journal commit."""
        self._assert_child_artifact_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        state_bak = self.state_path.with_name(self.state_path.name + fsutil.BAK)
        _assert_contained_regular_path(self.state_dir, self.state_path, allow_missing=True)
        _assert_contained_regular_path(self.state_dir, state_bak, allow_missing=True)

        state_bytes = (
            pre_serialized_state_bytes
            if pre_serialized_state_bytes is not None
            else json.dumps(
                self._serialize_state_dict(),
                sort_keys=True,
                indent=2,
                allow_nan=False,
            ).encode("utf-8")
        )
        fsutil.write_durable(self.state_path, state_bytes, backup=True)

    def _write_summary_projection(self) -> None:
        """Commit step 3: write `marathon_summary.json` LAST as a regenerable projection.

        A failure here MUST NOT roll back already-committed journal, checkpoint, or in-memory state.
        """
        self._assert_child_artifact_paths()
        summary_bak = self.summary_path.with_name(self.summary_path.name + fsutil.BAK)
        _assert_contained_regular_path(self.state_dir, self.summary_path, allow_missing=True)
        _assert_contained_regular_path(self.state_dir, summary_bak, allow_missing=True)

        post_chain = {
            "entries": int(self._tick_count),
            "errors": [],
            "genesis_hash": GENESIS_HASH,
            "head_hash": self._last_journal_hash,
            "journal_path": str(self.journal_path),
            "state_head_matches": True,
            "valid": True,
        }
        summary_bytes = json.dumps(
            self.build_summary(status="OK", chain_override=post_chain),
            sort_keys=True,
            indent=2,
            allow_nan=False,
        ).encode("utf-8")
        fsutil.write_durable(self.summary_path, summary_bytes, backup=True)

    def _persist_checkpoint_journal_summary(self, journal_record: Mapping[str, Any]) -> None:
        """Persist journal FIRST (authoritative commit), checkpoint SECOND, summary LAST."""
        state_bytes = json.dumps(
            self._serialize_state_dict(),
            sort_keys=True,
            indent=2,
            allow_nan=False,
        ).encode("utf-8")
        self._append_journal_atomic(journal_record)
        self._write_checkpoint_durable(pre_serialized_state_bytes=state_bytes)
        self._write_summary_projection()

    def _step_single_tier(
        self,
        book: _TierBookState,
        snapshot: HLMarketSnapshot,
        bar_date: str,
        signals: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Advance one virtual `$200k` tier across `bar_date` with exact Decimal accounting."""
        cfg = self.exec_config
        start_nav = book.nav_usd
        large_cap_set = set(signals["large_cap_coins"])
        coin_vols = signals.get("all_coin_vols_daily") or signals["coin_vols_daily"]
        coin_adv = signals.get("all_coin_adv_usd") or signals["coin_adv_usd"]
        active_coins_set = set(signals["active_coins"])
        held_coins_set = {c for c, q in book.positions_qty.items() if q != _ZERO}

        # Collect exact Decimal closing prices across the UNION of `held_coins | active_entry_coins`
        # so positions that exited the Top-40 entry universe are ALWAYS marked to market,
        # accrue funding, and remain eligible for risk-reducing liquidation (Finding #8).
        prices_dec: Dict[str, Decimal] = {}
        for coin in sorted(active_coins_set | held_coins_set):
            bar = snapshot.ohlcv.get(coin, {}).get(bar_date)
            if bar is not None:
                prices_dec[coin] = _q_usd(_to_decimal(bar["c"], f"{coin}.{bar_date}.c"))

        # 1. Mark-to-market price alpha + funding carry on prior held positions q_{t-1}.
        # Finding M1: Process funding settlements INDEPENDENTLY for every held coin even
        # when its daily OHLCV candle is missing on `bar_date`! Use explicit close mark
        # if available, else fall back to last known mark price (booking exact Decimal
        # funding cashflow so conservation holds and flagging `nav_provisional = True`),
        # or record an explicit unresolved funding settlement when no mark exists at all.
        price_alpha = _ZERO
        funding_carry = _ZERO
        bar_nav_provisional = False
        missing_candle_held_coins: List[str] = []
        provisional_funding_settlements: List[Dict[str, Any]] = []
        bar_unresolved_funding: List[Dict[str, Any]] = []
        for coin in sorted(book.positions_qty.keys()):
            qty = book.positions_qty[coin]
            if qty == _ZERO:
                continue
            cur_px = prices_dec.get(coin)
            prev_px = book.last_prices.get(coin)

            # 1a. MTM price alpha (only when both prior and current marks exist)
            if cur_px is not None and prev_px is not None:
                coin_alpha = _q_usd(qty * (cur_px - prev_px))
                price_alpha = _q_usd(price_alpha + coin_alpha)
            elif cur_px is None:
                missing_candle_held_coins.append(coin)
                bar_nav_provisional = True

            # 1b. Funding settlement (independent of daily candle presence):
            # long pays positive rate, short receives positive rate (`GROUND_TRUTH.md` §1.1)
            f_sum_raw = snapshot.funding_sum.get(coin, {}).get(bar_date)
            if (
                f_sum_raw is not None
                and not isinstance(f_sum_raw, bool)
                and math.isfinite(f_sum_raw)
                and f_sum_raw != 0.0
            ):
                f_dec = _to_decimal(f_sum_raw, f"{coin}.{bar_date}.funding")
                if cur_px is not None and cur_px > _ZERO:
                    coin_fund = _q_usd(-(qty * cur_px * f_dec))
                    funding_carry = _q_usd(funding_carry + coin_fund)
                elif prev_px is not None and prev_px > _ZERO:
                    coin_fund = _q_usd(-(qty * prev_px * f_dec))
                    funding_carry = _q_usd(funding_carry + coin_fund)
                    bar_nav_provisional = True
                    provisional_funding_settlements.append(
                        {
                            "bar_date": bar_date,
                            "coin": coin,
                            "funding_rate": float(f_sum_raw),
                            "funding_usd": _dec_float(coin_fund, 6),
                            "mark_px_used": _dec_float(prev_px, 8),
                            "mark_source": "last_known_mark",
                            "qty": _dec_float(qty, 8),
                        }
                    )
                else:
                    bar_nav_provisional = True
                    bar_unresolved_funding.append(
                        {
                            "bar_date": bar_date,
                            "coin": coin,
                            "funding_rate": float(f_sum_raw),
                            "qty": _dec_float(qty, 8),
                            "reason": "missing_mark_price_and_daily_candle",
                        }
                    )

        pre_trade_nav = _q_usd(start_nav + price_alpha + funding_carry)

        # Update peak & pre-trade drawdown
        peak_post = max(book.peak_nav_usd, pre_trade_nav)
        if pre_trade_nav <= _ZERO:
            cur_dd = -1.0
        elif peak_post > _ZERO:
            cur_dd = float((pre_trade_nav / peak_post) - _ONE)
        else:
            cur_dd = 0.0

        # 2. Compute strictly causal tier target weights for bar t -> t+1
        if pre_trade_nav <= _ZERO:
            tier_alloc = {
                "dd_halted": True,
                "dd_scale": 0.0,
                "effective_max_gross": 0.0,
                "effective_per_coin_cap": 0.0,
                "effective_target_vol_ann": 0.0,
                "regime_label": "EQUITY_DEPLETED_HALT",
                "risk_clips": [{"reason": "equity_depleted"}],
                "target_weights": {},
            }
            book.halt_reason = "EQUITY_DEPLETED"
        else:
            tier_alloc = compute_tier_target_weights(
                tier_spec=book.spec,
                unit_vol_weights=signals["unit_vol_weights"],
                regime_signals=signals["regime_signals"],
                current_drawdown=cur_dd,
                dd_halted=book.dd_halted,
                exec_config=cfg,
            )
            if tier_alloc["dd_halted"] and not book.halt_reason:
                book.halt_reason = "DD_HARD_HALT"

        # Restrict non-zero targets strictly to the active entry universe; exited held coins get 0.0
        target_weights: Dict[str, float] = {
            c: float(w)
            for c, w in sorted(tier_alloc["target_weights"].items())
            if c in active_coins_set
        }
        risk_clips: List[Dict[str, Any]] = list(tier_alloc["risk_clips"])

        # 3. Execute realistic non-mid fills (half-spread + Almgren-Chriss impact + HL 4.5bp taker fee
        #    + ADV participation cap carrying unfilled delta cleanly into the next bar)
        fills: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        fees_usd = _ZERO
        slippage_usd = _ZERO
        traded_notional = _ZERO
        unfilled_notional_usd = _ZERO
        partial_fills_count = 0
        working_pos = dict(book.positions_qty)
        eff_fee_bp_dec = _to_decimal(cfg.effective_fee_bp, "effective_fee_bp")
        min_order_dec = _to_decimal(cfg.min_order_usd, "min_order_usd")
        max_part_dec = _to_decimal(cfg.max_participation_rate, "max_participation_rate")

        trade_coins = sorted(set(working_pos.keys()) | set(target_weights.keys()))
        for coin in trade_coins:
            cur_qty = working_pos.get(coin, _ZERO)
            in_entry_universe = coin in active_coins_set
            tgt_w = float(target_weights.get(coin, 0.0)) if in_entry_universe else 0.0

            # Never block risk-reducing exits on universe membership; only require a valid quote bar
            if coin not in prices_dec:
                if abs(tgt_w) > 0.0 or cur_qty != _ZERO:
                    rejected.append({"coin": coin, "reason": "missing_price_bar"})
                continue

            mid_px = prices_dec[coin]
            if pre_trade_nav <= _ZERO or not in_entry_universe:
                tgt_qty = _ZERO
            else:
                tgt_notional = _q_usd(pre_trade_nav * _to_decimal(tgt_w, f"{coin}.tgt_w"))
                tgt_qty = _q_qty(tgt_notional / mid_px) if tgt_notional != _ZERO else _ZERO

            delta_qty = _q_qty(tgt_qty - cur_qty)
            if delta_qty == _ZERO:
                continue

            mark_notional = _q_usd(abs(delta_qty) * mid_px)
            is_full_close = tgt_qty == _ZERO and cur_qty != _ZERO
            is_reduction = abs(tgt_qty) < abs(cur_qty) and (
                (cur_qty > _ZERO and delta_qty < _ZERO) or (cur_qty < _ZERO and delta_qty > _ZERO)
            )

            # Enforce Hyperliquid $10 minimum order (reduce-only full closes exempt per GROUND_TRUTH §1.1)
            if mark_notional < min_order_dec and not is_full_close:
                rejected.append(
                    {
                        "coin": coin,
                        "mark_notional_usd": _dec_float(mark_notional, 4),
                        "reason": "below_min_order_usd",
                    }
                )
                continue

            # Causal trailing ADV for participation budget (never inflated by adv_floor_usd!)
            raw_adv_val = coin_adv.get(coin)
            if raw_adv_val is None:
                bar_now = snapshot.ohlcv.get(coin, {}).get(bar_date)
                raw_adv_usd = float(bar_now["c"] * bar_now["v"]) if bar_now is not None else 0.0
            else:
                raw_adv_usd = float(raw_adv_val)
            if not math.isfinite(raw_adv_usd) or raw_adv_usd < 0.0:
                raw_adv_usd = 0.0

            # Cap executable single-bar notional by ADV participation budget (Finding #22);
            # exempt tiny dust risk-reduction closes (<= min_order_usd) so dust never strands.
            cap_notional_dec = _q_usd(_to_decimal(raw_adv_usd, f"{coin}.adv_usd") * max_part_dec)
            is_dust_reduction = (is_full_close or is_reduction) and mark_notional <= min_order_dec

            if is_dust_reduction or mark_notional <= cap_notional_dec:
                exec_delta_qty = delta_qty
                unfilled_qty = _ZERO
                unfilled_notional = _ZERO
                is_partial = False
            else:
                if cap_notional_dec <= _ZERO:
                    unfilled_notional_usd = _q_usd(unfilled_notional_usd + mark_notional)
                    rejected.append(
                        {
                            "coin": coin,
                            "mark_notional_usd": _dec_float(mark_notional, 4),
                            "participation_cap_usd": 0.0,
                            "reason": "zero_adv_no_liquidity",
                        }
                    )
                    continue
                max_fill_qty = _q_qty(cap_notional_dec / mid_px)
                max_fill_notional = _q_usd(max_fill_qty * mid_px)
                if max_fill_qty <= _ZERO or (
                    (not is_full_close) and (not is_reduction) and max_fill_notional < min_order_dec
                ):
                    unfilled_notional_usd = _q_usd(unfilled_notional_usd + mark_notional)
                    rejected.append(
                        {
                            "coin": coin,
                            "mark_notional_usd": _dec_float(mark_notional, 4),
                            "participation_cap_usd": _dec_float(cap_notional_dec, 4),
                            "reason": "below_min_order_after_participation_cap",
                        }
                    )
                    continue
                sign = _ONE if delta_qty > _ZERO else -_ONE
                exec_delta_qty = _q_qty(sign * min(abs(delta_qty), max_fill_qty))
                unfilled_qty = _q_qty(delta_qty - exec_delta_qty)
                unfilled_notional = _q_usd(abs(unfilled_qty) * mid_px)
                is_partial = unfilled_qty != _ZERO

            exec_mark_notional = _q_usd(abs(exec_delta_qty) * mid_px)
            side = "buy" if exec_delta_qty > _ZERO else "sell"

            # Half-spread (2 bp large caps, 6 bp alts) * cost_multiplier
            base_half_spread_bp = (
                cfg.large_cap_half_spread_bp if coin in large_cap_set else cfg.alt_half_spread_bp
            )
            half_spread_bp = base_half_spread_bp * cfg.cost_multiplier

            # Almgren-Chriss temporary impact using strictly causal sigma_t, ADV_t, and executed notional
            sig_d = float(coin_vols.get(coin, 0.03))
            adv_u = max(raw_adv_usd, cfg.adv_floor_usd)
            raw_impact_bp = (
                cfg.ac_impact_coeff
                * sig_d
                * math.sqrt(max(0.0, float(exec_mark_notional)) / adv_u)
                * 10000.0
                * cfg.cost_multiplier
            )
            impact_bp = min(cfg.max_impact_bp * cfg.cost_multiplier, raw_impact_bp)
            total_slip_bp = half_spread_bp + impact_bp

            # Opening orders exceeding price band are rejected; reductions are NEVER blocked
            if (not is_reduction) and (not is_full_close) and total_slip_bp > cfg.max_open_slippage_bp:
                rejected.append(
                    {
                        "coin": coin,
                        "reason": "exceeds_max_open_slippage_bp",
                        "slippage_bp": round(total_slip_bp, 4),
                    }
                )
                continue

            slip_frac = _to_decimal(total_slip_bp, "total_slip_bp") / _TEN_THOUSAND
            raw_exec_px = mid_px * (_ONE + slip_frac) if side == "buy" else mid_px * (_ONE - slip_frac)
            exec_px = _round_exec_px_away_from_mid(mid_px, raw_exec_px, side)

            # Exact Decimal slippage cost (always <= 0) and fee cost (always <= 0)
            fill_slip = _q_usd(-(exec_delta_qty * (exec_px - mid_px)))
            exec_notional = _q_usd(abs(exec_delta_qty) * exec_px)
            fill_fee = _q_usd(-(exec_notional * eff_fee_bp_dec / _TEN_THOUSAND))

            slippage_usd = _q_usd(slippage_usd + fill_slip)
            fees_usd = _q_usd(fees_usd + fill_fee)
            traded_notional = _q_usd(traded_notional + exec_notional)
            if is_partial:
                partial_fills_count += 1
                unfilled_notional_usd = _q_usd(unfilled_notional_usd + unfilled_notional)

            new_qty = _q_qty(cur_qty + exec_delta_qty)
            if new_qty == _ZERO:
                working_pos.pop(coin, None)
            else:
                working_pos[coin] = new_qty

            fills.append(
                {
                    "coin": coin,
                    "delta_qty": _dec_float(exec_delta_qty, 8),
                    "exec_px": _dec_float(exec_px, 8),
                    "fee_usd": _dec_float(fill_fee, 6),
                    "half_spread_bp": round(half_spread_bp, 4),
                    "impact_bp": round(impact_bp, 4),
                    "mid_px": _dec_float(mid_px, 8),
                    "notional_usd": _dec_float(exec_notional, 4),
                    "partial_fill": bool(is_partial),
                    "participation_cap_usd": _dec_float(cap_notional_dec, 4),
                    "requested_delta_qty": _dec_float(delta_qty, 8),
                    "side": side,
                    "slippage_usd": _dec_float(fill_slip, 6),
                    "unfilled_notional_usd": _dec_float(unfilled_notional, 4),
                    "unfilled_qty": _dec_float(unfilled_qty, 8),
                }
            )

        # 4. Exact Decimal Equity Conservation Identity
        net_pnl = _q_usd(price_alpha + funding_carry + fees_usd + slippage_usd)
        end_nav = _q_usd(start_nav + net_pnl)

        # Bankruptcy clamp if extreme adverse fill pushes NAV below zero
        if end_nav < _ZERO:
            # Record exact liquidation adjustment in slippage so conservation identity remains exact
            adj = _q_usd(_ZERO - end_nav)
            slippage_usd = _q_usd(slippage_usd + adj)
            net_pnl = _q_usd(price_alpha + funding_carry + fees_usd + slippage_usd)
            end_nav = _q_usd(start_nav + net_pnl)
            working_pos.clear()
            tier_alloc["dd_halted"] = True
            book.halt_reason = "EQUITY_DEPLETED"

        residual_dec = _q_usd(end_nav - (start_nav + price_alpha + funding_carry + fees_usd + slippage_usd))

        # Update post-trade marks, peak, drawdown, exposure
        updated_prices = dict(book.last_prices)
        updated_prices.update(prices_dec)

        post_gross_usd = _ZERO
        post_net_usd = _ZERO
        post_weights: Dict[str, float] = {}
        for coin, qty in sorted(working_pos.items()):
            px = updated_prices.get(coin, _ZERO)
            usd = _q_usd(qty * px)
            post_gross_usd += abs(usd)
            post_net_usd += usd
            if end_nav > _ZERO:
                post_weights[coin] = _dec_float(usd / end_nav, 6)

        post_gross_lev = float(post_gross_usd / end_nav) if end_nav > _ZERO else 0.0
        post_net_exp = float(post_net_usd / end_nav) if end_nav > _ZERO else 0.0

        peak_final = max(book.peak_nav_usd, end_nav)
        dd_final = float((end_nav / peak_final) - _ONE) if peak_final > _ZERO else 0.0
        day_ret = float((end_nav / start_nav) - _ONE) if start_nav > _ZERO else 0.0

        # Estimate internalized USD saved by central netting for this tier
        pre_g = float(signals["pre_net_gross"])
        post_g = float(signals["post_net_gross"])
        if post_g > 1e-12 and pre_g > post_g and end_nav > _ZERO:
            internalized_ratio = (pre_g - post_g) / post_g
            internalized_usd = _q_usd(post_gross_usd * _to_decimal(internalized_ratio, "int_ratio"))
        else:
            internalized_usd = _ZERO

        # Commit updated state onto book
        book.nav_usd = end_nav
        book.cash_usd = end_nav
        book.peak_nav_usd = peak_final
        book.max_drawdown = min(book.max_drawdown, dd_final)
        book.dd_halted = bool(tier_alloc["dd_halted"])
        book.positions_qty = working_pos
        book.last_prices = updated_prices
        book.cum_price_alpha_usd = _q_usd(book.cum_price_alpha_usd + price_alpha)
        book.cum_funding_carry_usd = _q_usd(book.cum_funding_carry_usd + funding_carry)
        book.cum_fees_usd = _q_usd(book.cum_fees_usd + fees_usd)
        book.cum_slippage_usd = _q_usd(book.cum_slippage_usd + slippage_usd)
        book.cum_net_pnl_usd = _q_usd(book.cum_net_pnl_usd + net_pnl)
        book.cum_traded_notional_usd = _q_usd(book.cum_traded_notional_usd + traded_notional)
        book.cum_internalized_usd = _q_usd(book.cum_internalized_usd + internalized_usd)
        book.cum_unfilled_notional_usd = _q_usd(book.cum_unfilled_notional_usd + unfilled_notional_usd)
        book.fills_count += len(fills)
        book.partial_fills_count += int(partial_fills_count)
        book.rejected_orders_count += len(rejected)
        book.risk_clips_count += len(risk_clips)
        book.daily_returns.append(day_ret)
        book.gross_history.append(post_gross_lev)
        book.netting_eff_history.append(float(signals["netting_efficiency_pct"]))
        book.active_regime = str(tier_alloc["regime_label"])
        book.effective_target_vol_ann = float(tier_alloc["effective_target_vol_ann"])
        book.last_gross_leverage = post_gross_lev
        book.last_net_exposure = post_net_exp
        if bar_unresolved_funding:
            book.unresolved_funding_settlements.extend(bar_unresolved_funding)
        book.nav_provisional = bool(bar_nav_provisional or len(book.unresolved_funding_settlements) > 0)

        return _sanitize_json(
            {
                "active_regime": book.active_regime,
                "book_state_dec": book.to_journal_snapshot_dict(),
                "cash_usd": _dec_float(end_nav, 6),
                "day_return": round(day_ret, 8),
                "day_return_exact": float(day_ret),
                "dd_halted": bool(book.dd_halted),
                "drawdown": round(dd_final, 8),
                "effective_target_vol_ann": round(book.effective_target_vol_ann, 6),
                "end_nav_usd": _dec_float(end_nav, 6),
                "end_nav_usd_dec": _dec_str(end_nav),
                "equity_conservation_residual_usd": _dec_float(residual_dec, 8),
                "fees_usd": _dec_float(fees_usd, 6),
                "fills": fills,
                "fills_count": len(fills),
                "funding_carry_usd": _dec_float(funding_carry, 6),
                "gross_leverage": round(post_gross_lev, 6),
                "gross_leverage_exact": float(post_gross_lev),
                "internalized_usd": _dec_float(internalized_usd, 4),
                "missing_candle_held_coins": missing_candle_held_coins,
                "nav_provisional": bool(book.nav_provisional),
                "net_exposure": round(post_net_exp, 6),
                "net_pnl_usd": _dec_float(net_pnl, 6),
                "partial_fills_count": int(partial_fills_count),
                "peak_nav_usd": _dec_float(peak_final, 6),
                "positions_qty": {c: _dec_float(q, 8) for c, q in sorted(working_pos.items())},
                "positions_weight": post_weights,
                "price_alpha_usd": _dec_float(price_alpha, 6),
                "provisional_funding_settlements": provisional_funding_settlements,
                "rejected_orders": rejected,
                "risk_clips": risk_clips,
                "slippage_usd": _dec_float(slippage_usd, 6),
                "start_nav_usd": _dec_float(start_nav, 6),
                "target_weights": target_weights,
                "tier_id": book.spec.tier_id,
                "traded_notional_usd": _dec_float(traded_notional, 4),
                "unfilled_notional_usd": _dec_float(unfilled_notional_usd, 4),
                "unresolved_funding_settlements": bar_unresolved_funding,
            }
        )

    def process_bar(
        self,
        snapshot: HLMarketSnapshot,
        bar_idx: int,
        skip_if_processed: bool = True,
        live: bool = False,
        as_of_utc: Optional[Union[str, datetime]] = None,
        enforce_freshness: bool = False,
        max_data_age_h: float = MAX_DATA_AGE_H,
    ) -> Dict[str, Any]:
        """Process one closed UTC daily bar across all 4 parallel `$200k` books durably."""
        _refuse_live(live, context="LivePaperMarathonRunner.process_bar")
        if not snapshot.available or snapshot.n_bars == 0:
            raise ValueError("fail-closed: cannot process bar on unavailable/empty market snapshot")
        if bar_idx < 0 or bar_idx >= snapshot.n_bars:
            raise IndexError(f"bar_idx={bar_idx} out of range [0, {snapshot.n_bars - 1}]")

        bar_date = _parse_utc_date_str(snapshot.dates[bar_idx], "bar_date")
        effective_as_of = (
            _parse_utc_datetime(as_of_utc, "as_of_utc") if as_of_utc is not None else _utc_now()
        )

        # Mandatory closed-bar check (bar_open + 1d <= as_of_utc) & optional 48h freshness check
        # MUST run BEFORE duplicate skip or any persistence mutation (Finding #7).
        _check_bar_closed_and_fresh(
            bar_date=bar_date,
            as_of_dt=effective_as_of,
            enforce_freshness=enforce_freshness,
            max_data_age_h=max_data_age_h,
        )

        # Strict monotonic timestamp check (fail-closed on out-of-order / past dates)
        if self._last_bar_date is not None:
            if bar_date < self._last_bar_date:
                raise ValueError(
                    f"fail-closed: non-monotonic bar_date {bar_date!r} < last_bar_date {self._last_bar_date!r}"
                )
            if bar_date == self._last_bar_date:
                if skip_if_processed:
                    return _sanitize_json(
                        {
                            "bar_date": bar_date,
                            "execution_mode": EXECUTION_MODE,
                            "live_order_capable": False,
                            "live_orders_sent": 0,
                            "seq": self._tick_count,
                            "skipped_duplicate": True,
                        }
                    )
                raise ValueError(f"duplicate bar_date {bar_date!r} already processed")

        with _marathon_state_lock(self.state_dir):
            self._assert_journal_aligned_for_append()
            mem_snap = self._snapshot_memory()
            journal_committed = False
            try:
                signals = compute_causal_marathon_signals(
                    snapshot=snapshot,
                    bar_idx=bar_idx,
                    exec_config=self.exec_config,
                )

                tier_results: Dict[str, Any] = {}
                for tid in self._tier_order:
                    tier_results[tid] = self._step_single_tier(
                        book=self._books[tid],
                        snapshot=snapshot,
                        bar_date=bar_date,
                        signals=signals,
                    )

                next_seq = self._tick_count + 1
                prev_hash = self._last_journal_hash

                unsigned_record: Dict[str, Any] = {
                    "bar_date": bar_date,
                    "candidate_status": CANDIDATE_STATUS,
                    "data_source": snapshot.data_source,
                    "execution_mode": EXECUTION_MODE,
                    "live_order_capable": False,
                    "live_orders_sent": 0,
                    "netting": {
                        "netting_efficiency_pct": round(float(signals["netting_efficiency_pct"]), 4),
                        "netting_efficiency_pct_exact": float(signals["netting_efficiency_pct"]),
                        "portfolio_vol_ann": round(float(signals["portfolio_vol_ann"]), 6),
                        "post_net_gross": round(float(signals["post_net_gross"]), 6),
                        "pre_net_gross": round(float(signals["pre_net_gross"]), 6),
                    },
                    "prev_hash": prev_hash,
                    "regime_signals": signals["regime_signals"],
                    "schema_version": SCHEMA_VERSION,
                    "seq": next_seq,
                    "sleeve_weights": signals["sleeve_weights"],
                    "tiers": tier_results,
                    "universe_active_coins": len(signals["active_coins"]),
                }
                entry_hash = hashlib.sha256(_canonical_json_bytes(unsigned_record)).hexdigest()
                signed_record = dict(unsigned_record)
                signed_record["entry_hash"] = entry_hash

                self._tick_count = next_seq
                self._last_bar_date = bar_date
                self._last_journal_hash = entry_hash
                self._data_source = snapshot.data_source
                self._universe_coins_count = snapshot.n_coins
                self._hl_shadow_meta = dict(snapshot.hl_shadow_meta)

                # Pre-serialize checkpoint bytes before touching disk so JSON errors never commit
                state_bytes = json.dumps(
                    self._serialize_state_dict(),
                    sort_keys=True,
                    indent=2,
                    allow_nan=False,
                ).encode("utf-8")

                # 1. Authoritative commit: append + flush + fsync journal FIRST
                self._append_journal_atomic(signed_record)
                journal_committed = True

                # 2. Write durable checkpoint AFTER authoritative journal commit
                self._write_checkpoint_durable(pre_serialized_state_bytes=state_bytes)

                # 3. Write regenerable summary projection LAST (never rolls back committed state)
                self._write_summary_projection()
                return _sanitize_json(signed_record)
            except BaseException:
                if not journal_committed:
                    self._restore_memory(mem_snap)
                raise

    def verify_journal(self) -> Dict[str, Any]:
        return verify_marathon_journal(self.state_dir)


# ---------------------------------------------------------------------------
# Public Top-Level Functions (`run_marathon_backfill`, `run_marathon_tick`, `load_marathon_summary`)
# ---------------------------------------------------------------------------


def run_marathon_backfill(
    root: Union[str, Path] = Path("."),
    state_dir: Union[str, Path] = DEFAULT_MARATHON_STATE_DIR,
    backfill_days: Optional[int] = 60,
    coins: Optional[Sequence[str]] = None,
    snapshot: Optional[HLMarketSnapshot] = None,
    synthetic_bars: Optional[Mapping[str, Any]] = None,
    tiers: Sequence[MarathonTierSpec] = DEFAULT_MARATHON_TIERS,
    exec_config: Optional[MarathonExecutionConfig] = None,
    as_of_utc: Optional[Union[str, datetime]] = None,
    enforce_freshness: bool = False,
    max_data_age_h: float = MAX_DATA_AGE_H,
    live: bool = False,
) -> Dict[str, Any]:
    """Run causal multi-day paper marathon backfill across all 4 `$200k` tiers."""
    _refuse_live(live, context="run_marathon_backfill")
    resolved_dir = validate_marathon_state_dir(state_dir)

    if backfill_days is not None and (isinstance(backfill_days, bool) or int(backfill_days) <= 0):
        raise ValueError(f"backfill_days must be None or positive int, got {backfill_days!r}")

    effective_as_of = (
        _parse_utc_datetime(as_of_utc, "as_of_utc") if as_of_utc is not None else _utc_now()
    )

    runner = LivePaperMarathonRunner(
        state_dir=resolved_dir,
        tiers=tiers,
        exec_config=exec_config,
        live=False,
    )
    held_symbols = sorted(
        {
            c
            for bk in runner._books.values()
            for c, qty in bk.positions_qty.items()
            if qty != Decimal("0")
        }
    )

    if snapshot is not None:
        snap = _filter_snapshot_as_of(snapshot, as_of_dt=effective_as_of, coins=coins)
    else:
        snap = load_real_hl_market_snapshot(
            root=root,
            coins=coins,
            max_bars=None,
            as_of_utc=effective_as_of,
            synthetic_bars=synthetic_bars,
            held_coins=held_symbols if held_symbols else None,
        )

    if not snap.available or snap.n_bars == 0:
        summary = runner.build_summary(status="NO_MARKET_DATA_FAIL_CLOSED")
        summary["data_reason"] = snap.reason
        summary["warnings"] = list(snap.warnings)
        summary["ticks_processed"] = 0
        summary["tick_results"] = []
        return _sanitize_json(summary)

    if enforce_freshness:
        latest_age_h = (effective_as_of - _bar_close_utc(snap.dates[-1])).total_seconds() / 3600.0
        if latest_age_h > float(max_data_age_h):
            summary = runner.build_summary(status="STALE_MARKET_DATA_FAIL_CLOSED")
            summary["data_reason"] = "stale_market_data"
            summary["data_age_h"] = round(latest_age_h, 4)
            summary["max_data_age_h"] = float(max_data_age_h)
            summary["warnings"] = list(snap.warnings)
            summary["ticks_processed"] = 0
            summary["tick_results"] = []
            return _sanitize_json(summary)

    if runner.last_bar_date is not None and snap.dates[-1] < runner.last_bar_date:
        raise ValueError(
            f"fail-closed: non-monotonic backfill snapshot latest date {snap.dates[-1]!r} "
            f"< persisted last_bar_date {runner.last_bar_date!r}"
        )

    start_idx = 0 if backfill_days is None else max(0, snap.n_bars - int(backfill_days))
    processed_records: List[Dict[str, Any]] = []
    for idx in range(start_idx, snap.n_bars):
        bar_date = snap.dates[idx]
        if runner.last_bar_date is not None and bar_date <= runner.last_bar_date:
            continue
        rec = runner.process_bar(
            snap,
            bar_idx=idx,
            skip_if_processed=True,
            live=False,
            as_of_utc=effective_as_of,
            enforce_freshness=False,
        )
        if not rec.get("skipped_duplicate"):
            processed_records.append(rec)

    summary = runner.build_summary(status="OK")
    summary["ticks_processed"] = len(processed_records)
    summary["tick_results"] = processed_records
    summary["warnings"] = list(snap.warnings)
    return _sanitize_json(summary)


def run_marathon_tick(
    root: Union[str, Path] = Path("."),
    state_dir: Union[str, Path] = DEFAULT_MARATHON_STATE_DIR,
    coins: Optional[Sequence[str]] = None,
    snapshot: Optional[HLMarketSnapshot] = None,
    synthetic_bars: Optional[Mapping[str, Any]] = None,
    bar_idx: Optional[int] = None,
    tiers: Sequence[MarathonTierSpec] = DEFAULT_MARATHON_TIERS,
    exec_config: Optional[MarathonExecutionConfig] = None,
    as_of_utc: Optional[Union[str, datetime]] = None,
    enforce_freshness: Optional[bool] = None,
    max_data_age_h: float = MAX_DATA_AGE_H,
    live: bool = False,
) -> Dict[str, Any]:
    """Execute one causal paper marathon tick (strictly closed bar + optional 48h freshness check)."""
    _refuse_live(live, context="run_marathon_tick")
    resolved_dir = validate_marathon_state_dir(state_dir)

    effective_as_of = (
        _parse_utc_datetime(as_of_utc, "as_of_utc") if as_of_utc is not None else _utc_now()
    )
    eff_freshness = (
        bool(enforce_freshness)
        if enforce_freshness is not None
        else (as_of_utc is not None or (snapshot is None and synthetic_bars is None))
    )

    runner = LivePaperMarathonRunner(
        state_dir=resolved_dir,
        tiers=tiers,
        exec_config=exec_config,
        live=False,
    )
    held_symbols = sorted(
        {
            c
            for bk in runner._books.values()
            for c, qty in bk.positions_qty.items()
            if qty != Decimal("0")
        }
    )

    requested_bar_date: Optional[str] = None
    if snapshot is not None:
        if bar_idx is not None and snapshot.available and snapshot.n_bars > 0:
            if int(bar_idx) < 0 or int(bar_idx) >= snapshot.n_bars:
                raise IndexError(f"bar_idx={bar_idx} out of range [0, {snapshot.n_bars - 1}]")
            requested_bar_date = _parse_utc_date_str(snapshot.dates[int(bar_idx)], "bar_date")
            # Reject explicit targeting of a forming bar immediately instead of shifting index
            _check_bar_closed_and_fresh(
                bar_date=requested_bar_date,
                as_of_dt=effective_as_of,
                enforce_freshness=False,
            )
        snap = _filter_snapshot_as_of(snapshot, as_of_dt=effective_as_of, coins=coins)
    else:
        snap = load_real_hl_market_snapshot(
            root=root,
            coins=coins,
            max_bars=None,
            as_of_utc=effective_as_of,
            synthetic_bars=synthetic_bars,
            held_coins=held_symbols if held_symbols else None,
        )

    if not snap.available or snap.n_bars == 0:
        summary = runner.build_summary(status="NO_MARKET_DATA_FAIL_CLOSED")
        summary["data_reason"] = snap.reason
        summary["warnings"] = list(snap.warnings)
        summary["tick_result"] = None
        summary["ticks_processed"] = 0
        return _sanitize_json(summary)

    if requested_bar_date is not None:
        target_idx = snap.dates.index(requested_bar_date)
    else:
        target_idx = (snap.n_bars - 1) if bar_idx is None else int(bar_idx)

    if target_idx < 0 or target_idx >= snap.n_bars:
        raise IndexError(f"bar_idx={target_idx} out of range [0, {snap.n_bars - 1}]")

    target_bar_date = snap.dates[target_idx]
    data_age_h = (effective_as_of - _bar_close_utc(target_bar_date)).total_seconds() / 3600.0
    if eff_freshness and data_age_h > float(max_data_age_h):
        summary = runner.build_summary(status="STALE_MARKET_DATA_FAIL_CLOSED")
        summary["data_reason"] = "stale_market_data"
        summary["data_age_h"] = round(data_age_h, 4)
        summary["max_data_age_h"] = float(max_data_age_h)
        summary["warnings"] = list(snap.warnings)
        summary["tick_result"] = None
        summary["ticks_processed"] = 0
        return _sanitize_json(summary)

    rec = runner.process_bar(
        snap,
        bar_idx=target_idx,
        skip_if_processed=True,
        live=False,
        as_of_utc=effective_as_of,
        enforce_freshness=eff_freshness,
        max_data_age_h=max_data_age_h,
    )
    summary = runner.build_summary(status="OK")
    summary["tick_result"] = rec
    summary["ticks_processed"] = 0 if rec.get("skipped_duplicate") else 1
    summary["warnings"] = list(snap.warnings)
    return _sanitize_json(summary)


def load_marathon_summary(
    state_dir: Union[str, Path] = DEFAULT_MARATHON_STATE_DIR,
) -> Dict[str, Any]:
    """Load terminal-ready summary from `state_dir` with live journal integrity verification."""
    resolved_dir = validate_marathon_state_dir(state_dir)
    summary_path = resolved_dir / SUMMARY_FILENAME
    summary_bak = summary_path.with_name(summary_path.name + fsutil.BAK)
    state_path = resolved_dir / STATE_FILENAME
    journal_path = resolved_dir / JOURNAL_FILENAME

    _assert_contained_regular_path(resolved_dir, summary_path, allow_missing=True)
    _assert_contained_regular_path(resolved_dir, summary_bak, allow_missing=True)
    _assert_contained_regular_path(resolved_dir, state_path, allow_missing=True)
    _assert_contained_regular_path(resolved_dir, journal_path, allow_missing=True)

    chain = verify_marathon_journal(resolved_dir)
    chain_only, _records = _verify_journal_chain_only(resolved_dir)

    if summary_path.exists():
        try:
            doc = _read_strict_json_with_bak(resolved_dir, summary_path)
            if not isinstance(doc, dict):
                raise ValueError(f"corrupt summary file at {summary_path}")
            if doc.get("execution_mode") != EXECUTION_MODE or doc.get("live_order_capable") is not False:
                raise PermissionError("fail-closed: summary violates PAPER_SHADOW_ONLY contract")
            # If summary lags behind a valid authoritative journal, regenerate from reconciled runner
            if not (chain_only["valid"] and int(doc.get("tick_count", -1)) != int(chain_only["entries"])):
                doc["chain_integrity"] = chain
                return _sanitize_json(doc)
        except PermissionError:
            raise
        except Exception:
            if not (state_path.exists() or journal_path.exists()):
                raise

    if state_path.exists() or journal_path.exists():
        runner = LivePaperMarathonRunner(state_dir=resolved_dir, live=False)
        return runner.build_summary(status="OK")

    return _sanitize_json(
        {
            "candidate_status": CANDIDATE_STATUS,
            "chain_integrity": chain,
            "data_source": "none",
            "execution_mode": EXECUTION_MODE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "last_bar_date": None,
            "live_order_capable": False,
            "live_orders_sent": 0,
            "schema_version": SCHEMA_VERSION,
            "state_dir": str(resolved_dir),
            "status": "UNINITIALIZED",
            "tick_count": 0,
            "tier_order": [t.tier_id for t in DEFAULT_MARATHON_TIERS],
            "tiers": {},
            "universe_coins_count": 0,
        }
    )


# ---------------------------------------------------------------------------
# Crisp Terminal Table Formatter & CLI Entrypoint
# ---------------------------------------------------------------------------


def format_marathon_summary_table(summary: Mapping[str, Any]) -> str:
    """Format a crisp terminal-ready summary table of all 4 `$200k` multi-vol books."""
    chain = summary.get("chain_integrity") or {}
    chain_valid = bool(chain.get("valid", False))
    chain_entries = int(chain.get("entries", 0))
    head_short = str(chain.get("head_hash", GENESIS_HASH))[:12]

    lines: List[str] = [
        "=" * 124,
        (
            f"APEX LIVE REAL-DATA $200K MULTI-VOL PAPER MARATHON  |  "
            f"MODE: {summary.get('execution_mode', EXECUTION_MODE)}  |  "
            f"LIVE ORDERS: {int(summary.get('live_orders_sent', 0))}  |  "
            f"STATUS: {summary.get('status', 'UNKNOWN')}"
        ),
        (
            f"Last Bar: {summary.get('last_bar_date') or 'N/A'}  |  "
            f"Ticks: {int(summary.get('tick_count', 0))}  |  "
            f"Coins: {int(summary.get('universe_coins_count', 0))}  |  "
            f"Source: {summary.get('data_source', 'none')}  |  "
            f"Chain: {'VALID' if chain_valid else 'INVALID'} ({chain_entries} entries, head={head_short})"
        ),
        "-" * 124,
        (
            f"{'Tier':<22} {'NAV ($)':>12} {'Ret%':>8} {'CAGR%':>9} {'Sharpe':>7} "
            f"{'MaxDD%':>8} {'Gross':>6} {'Vol%':>7} {'Fees($)':>10} {'Fund($)':>10} {'Regime':<18}"
        ),
        "-" * 124,
    ]

    tiers_map = summary.get("tiers") or {}
    tier_order = summary.get("tier_order") or sorted(tiers_map.keys())
    if not tiers_map:
        lines.append("  (No tier state initialized yet — run --backfill-days or --tick with valid data/hl bars)")
    else:
        for tid in tier_order:
            t = tiers_map.get(tid)
            if not isinstance(t, Mapping):
                continue
            lines.append(
                f"{str(tid):<22} "
                f"{float(t.get('current_nav_usd', 0.0)):>12,.2f} "
                f"{float(t.get('total_return_pct', 0.0)):>+8.2f} "
                f"{float(t.get('cagr_pct', 0.0)):>+9.2f} "
                f"{float(t.get('sharpe', 0.0)):>7.2f} "
                f"{float(t.get('max_drawdown_pct', 0.0)):>8.2f} "
                f"{float(t.get('current_gross_leverage', 0.0)):>5.2f}x "
                f"{float(t.get('realized_vol_ann_pct', 0.0)):>7.2f} "
                f"{float(t.get('cum_fees_usd', 0.0)):>+10.2f} "
                f"{float(t.get('cum_funding_carry_usd', 0.0)):>+10.2f} "
                f"{str(t.get('active_regime', ''))[:18]:<18}"
            )
    lines.append("=" * 124)
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.fund.live_paper_marathon_runner",
        description="APEX Wave 13 Live Real-Data $200k Multi-Vol Paper Marathon Runner (PAPER_SHADOW_ONLY).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root containing data/hl.")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_MARATHON_STATE_DIR,
        help="Durable paper state directory (strictly refuses state/mainnet).",
    )
    parser.add_argument("--tick", action="store_true", help="Run a single tick on the latest closed bar.")
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=None,
        help="Run causal paper marathon backfill over the last N daily bars (e.g., 60).",
    )
    parser.add_argument(
        "--coins",
        type=str,
        default=None,
        help="Optional comma-separated subset of coins (e.g., BTC,ETH,SOL,HYPE).",
    )
    parser.add_argument(
        "--as-of-utc",
        type=str,
        default=None,
        help="Optional explicit UTC cutoff timestamp (ISO-8601); defaults to current UTC.",
    )
    parser.add_argument("--verify", action="store_true", help="Verify SHA-256 hash-chained journal integrity.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit strict JSON summary to stdout.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Forbidden safety flag; always raises PermissionError (fail-closed).",
    )
    args = parser.parse_args(argv)

    _refuse_live(bool(args.live), context="CLI")
    validate_marathon_state_dir(args.state_dir)

    coin_list = (
        [c.strip().upper() for c in args.coins.split(",") if c.strip()]
        if args.coins
        else None
    )

    if args.backfill_days is not None:
        summary = run_marathon_backfill(
            root=args.root,
            state_dir=args.state_dir,
            backfill_days=args.backfill_days,
            coins=coin_list,
            as_of_utc=args.as_of_utc,
            live=False,
        )
        # Drop bulky per-tick list from CLI JSON printout while preserving full summary
        summary_out = {k: v for k, v in summary.items() if k != "tick_results"}
    elif args.tick:
        summary = run_marathon_tick(
            root=args.root,
            state_dir=args.state_dir,
            coins=coin_list,
            as_of_utc=args.as_of_utc,
            enforce_freshness=True,
            live=False,
        )
        summary_out = {k: v for k, v in summary.items() if k != "tick_result"}
    else:
        summary_out = load_marathon_summary(state_dir=args.state_dir)

    if args.verify:
        chain = verify_marathon_journal(args.state_dir)
        summary_out["chain_integrity"] = chain
        if not chain["valid"]:
            if args.as_json:
                print(json.dumps(_sanitize_json(summary_out), indent=2, sort_keys=True, allow_nan=False))
            else:
                print(format_marathon_summary_table(summary_out))
                print(f"JOURNAL INTEGRITY FAILED: {chain['errors']}")
            return 1

    if args.as_json:
        print(json.dumps(_sanitize_json(summary_out), indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_marathon_summary_table(summary_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CANONICAL_LARGE_CAP_COINS",
    "CANDIDATE_STATUS",
    "DEFAULT_INITIAL_EQUITY_USD",
    "DEFAULT_MARATHON_STATE_DIR",
    "DEFAULT_MARATHON_TIERS",
    "DEFAULT_MARATHON_TIERS_BY_ID",
    "DEFAULT_MAX_PARTICIPATION_RATE",
    "DEFAULT_SLEEVE_BUDGETS",
    "EXECUTION_MODE",
    "FEE_SCHEDULE_VERIFIED",
    "GENESIS_HASH",
    "HLMarketSnapshot",
    "JOURNAL_FILENAME",
    "LIVE_ORDER_CAPABLE",
    "LOCK_FILENAME",
    "LivePaperMarathonRunner",
    "MAX_DATA_AGE_H",
    "MarathonExecutionConfig",
    "MarathonTierSpec",
    "SCHEMA_VERSION",
    "SLEEVE_NAMES",
    "STATE_FILENAME",
    "SUMMARY_FILENAME",
    "_assert_contained_regular_path",
    "compute_causal_marathon_signals",
    "compute_tier_target_weights",
    "format_marathon_summary_table",
    "load_marathon_summary",
    "load_real_hl_market_snapshot",
    "main",
    "run_marathon_backfill",
    "run_marathon_tick",
    "validate_marathon_state_dir",
    "verify_marathon_journal",
]
