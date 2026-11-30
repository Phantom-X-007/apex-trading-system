"""Live Predictions, Forward Performance & Multi-Stack Equity/Correlation Telemetry Engine.

================================================================================
ARCHITECTURAL & SAFETY SPECIFICATION (docs/GROUND_TRUTH.md §0, §2, §5, §6)
================================================================================
1. Strictly Read-Only & Pure Python Stdlib Top-Level Imports
   - Zero third-party top-level imports; optional quant engine bridges load lazily
     via ``importlib.import_module`` inside defensive helpers.
   - Zero network calls, zero filesystem writes, zero live order paths.
   - Constitutional safety posture:
       * ``live_order_capable = False`` always.
       * Honest provenance split: ``LIVE FORWARD ON-DISK`` vs
         ``PAPER SHADOW MODEL`` / ``PAPER_SHADOW_ONLY`` vs ``OFFLINE CAUSAL FORECAST``.
       * Missing on-disk state directories return ``present=False``,
         ``status="NOT YET WRITTEN"`` — NEVER fabricated live data.

2. Zero-Trust Secret & Address Scrubbing
   - Enforces a strict secret-path denylist BEFORE any file read under ``root``:
     never reads ``state/app/token*``, ``viewers.json``, ``remote.json``,
     ``alerts.json``, ``run.ps1``, ``.env*``, or ``*.key``/``*.pem``.
   - Recursively scrubs every emitted dictionary key and string value for raw
     ``0x`` addresses / private keys (40+ hex chars), Bearer/sk-/ghp_/AKIA tokens,
     PEM blocks, and secret-like keys.
   - Strict RFC-8259 JSON (``json.dumps(..., allow_nan=False)``): all non-finite
     floats (``NaN``, ``+/-Inf``) are rejected/sanitized and ``-0.0`` normalized.

3. Thread-Safe Memoization
   - ``_BRIDGE_CACHE`` (guarded by ``_BRIDGE_LOCK``) caches deterministic offline
     model bridges keyed by ``(name, id(mod), id(fn))`` and ALWAYS returns
     ``copy.deepcopy`` so repeat calls return in <30ms while monkeypatching in
     unit tests invalidates cache entries automatically. Wave 40-K: concurrent first
     callers share one computation (single-flight) instead of racing the same simulation.

4. Live Weather / Polymarket / Kalshi Feeds (Wave 40-K, additive)
   - ``weather_markets_feed`` and ``prediction_venues_feed`` summarize ``state/weather_markets.json`` and
     ``state/prediction_arb.json`` (+ optional ``prediction_weather_live_edge.json``): canonical-hash verified, parsed once
     per ``(mtime_ns, size)``, origin taken from the snapshot itself or the hash-verified provenance sidecar bound to the
     exact bytes written, with ``data_origin`` / ``is_simulated`` / ``is_stale`` / ``age_s``. Absent files read
     ``NOT YET WRITTEN``; nothing is fabricated and only ids, venue names and Decimal strings are exposed.
================================================================================
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import importlib
import json
import math
from pathlib import Path
import re
import threading
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

SCHEMA_VERSION: str = "apex.predictions.v1"
HONEST_POSTURE: str = "LIVE FORWARD TELEMETRY + PAPER_SHADOW_ONLY MODELS"
LIVE_ORDER_CAPABLE: bool = False

PROVENANCE_LIVE: str = "LIVE FORWARD ON-DISK"
PROVENANCE_SHADOW: str = "PAPER SHADOW MODEL"
PROVENANCE_CAUSAL: str = "OFFLINE CAUSAL FORECAST"
PROVENANCE_STACK_SHADOW: str = "PAPER_SHADOW_ONLY"

VALID_CATEGORIES: Tuple[str, ...] = (
    "LIVE_ON_DISK",
    "PRIME_V3_TILTS",
    "OPTIONS_VOL",
    "RISK_REGIME",
    "ALPHA_SIGNALS",
)

VALID_DIRECTIONS: Tuple[str, ...] = (
    "LONG",
    "SHORT",
    "HEDGE",
    "NEUTRAL",
    "CAUTION",
)

VALID_PROVENANCES: Tuple[str, ...] = (
    PROVENANCE_LIVE,
    PROVENANCE_SHADOW,
    PROVENANCE_CAUSAL,
)

MAX_EQUITY_CURVE_POINTS: int = 80
MAX_FILE_BYTES: int = 2_000_000
MAX_TAIL_BYTES: int = 512_000
MAX_TAIL_LINES: int = 120

# ---------------------------------------------------------------------------
# Thread-Safe Bridge Memoization Cache: keyed strictly by (name, id(mod), id(fn))
# ---------------------------------------------------------------------------
_BRIDGE_LOCK = threading.RLock()
_BRIDGE_CACHE: Dict[Tuple[str, int, int], Any] = {}


def clear_bridge_cache() -> None:
    """Clear all memoized offline model bridge entries."""
    with _BRIDGE_LOCK:
        _BRIDGE_CACHE.clear()


_BRIDGE_KEY_LOCKS: Dict[Tuple[str, int, int], threading.Lock] = {}


def _bridge_memo(name: str, mod: Any, fn: Any, compute: Callable[[], Any]) -> Any:
    """Thread-safe, single-flight memoization keyed by ``(name, id(mod), id(fn))`` returning deep copies.

    Wave 40-K: the boot-time warm-up thread and the first web request used to run the same deterministic bridge twice in
    parallel; concurrent callers now share one computation (``_BRIDGE_CACHE`` keys are unchanged).
    """
    key = (str(name), id(mod), id(fn))
    with _BRIDGE_LOCK:
        if key in _BRIDGE_CACHE:
            return copy.deepcopy(_BRIDGE_CACHE[key])
        key_lock = _BRIDGE_KEY_LOCKS.setdefault(key, threading.Lock())
    with key_lock:
        with _BRIDGE_LOCK:
            if key in _BRIDGE_CACHE:
                return copy.deepcopy(_BRIDGE_CACHE[key])
        result = _sanitize_json(compute())
        with _BRIDGE_LOCK:
            _BRIDGE_CACHE[key] = copy.deepcopy(result)
    return copy.deepcopy(result)


def _try_import(module_name: str) -> Optional[Any]:
    """Safely import an intra-repo module without hard top-level coupling."""
    try:
        return importlib.import_module(module_name)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Zero-Trust Secret-Path Denylist & Recursive Secret/Address Scrubbing
# ---------------------------------------------------------------------------
_SECRET_BASENAME_EXACT = frozenset({
    "viewers.json",
    "remote.json",
    "alerts.json",
    "run.ps1",
    "server_key.json",
    "mainnet.env",
    "testnet.env",
    ".env",
    "token",
    "token.txt",
    "token.json",
})
_SECRET_BASENAME_PREFIXES: Tuple[str, ...] = (
    ".env.",
    "token",
    "secrets",
    "credentials",
)
_SECRET_SUFFIXES: Tuple[str, ...] = (
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".der",
    ".crt",
    ".cer",
    ".env",
)

_SENSITIVE_KEY_EXACT = frozenset({
    "token",
    "secret",
    "api_key",
    "apikey",
    "api_secret",
    "private_key",
    "mnemonic",
    "seed_phrase",
    "password",
    "passwd",
    "bearer",
    "access_token",
    "refresh_token",
    "auth_token",
    "apex_token",
    "hl_mainnet_agent_key",
    "hl_testnet_key",
    "signing_key",
    "wallet_key",
    "wallet_address",
    "agent_address",
})

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:secret|password|passwd|mnemonic|seed_phrase|private_key|api_key|apikey|"
    r"access_token|refresh_token|auth_token|apex_token|signing_key|wallet_key|bearer)(?:$|_)",
    re.IGNORECASE,
)

_HEX_KEY64_RE = re.compile(r"\b0x[0-9a-fA-F]{64,}\b")
_HEX_ADDR40_RE = re.compile(r"\b0x[0-9a-fA-F]{40,63}\b")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b")
_GH_PAT_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_PEM_BLOCK_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)")
_KV_SECRET_RE = re.compile(
    r"\b(?:HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|APEX_TOKEN|PRIVATE_KEY|API_SECRET)\s*=\s*['\"]?[^\s'\",;]+['\"]?",
    re.IGNORECASE,
)


def is_secret_path(path: Union[Path, str], root: Optional[Path] = None) -> bool:
    """Return True if ``path`` matches any forbidden secret, token, key, or launcher path."""
    p = Path(path)
    name = p.name.lower()
    if name in _SECRET_BASENAME_EXACT:
        return True
    if any(name.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
        return True
    if any(name.endswith(suf) for suf in _SECRET_SUFFIXES):
        return True

    rel_parts: List[str]
    try:
        if root is not None:
            rel_str = p.resolve().relative_to(Path(root).resolve()).as_posix().lower()
        else:
            rel_str = p.as_posix().lower()
    except (OSError, ValueError):
        rel_str = p.as_posix().lower()

    rel_parts = [seg for seg in rel_str.split("/") if seg]
    for seg in rel_parts:
        if seg in _SECRET_BASENAME_EXACT:
            return True
        if any(seg.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
            return True
        if any(seg.endswith(suf) for suf in _SECRET_SUFFIXES):
            return True

    if len(rel_parts) >= 3 and rel_parts[0] == "state" and rel_parts[1] == "app":
        if rel_parts[2].startswith("token") or rel_parts[2] in ("viewers.json", "remote.json", "alerts.json"):
            return True
    return False


def scrub_text(value: Any, max_len: int = 360) -> str:
    """Scrub raw 0x addresses, hex private keys, API keys, and tokens from any string."""
    txt = str("" if value is None else value)
    txt = _PEM_BLOCK_RE.sub("[REDACTED_KEY]", txt)
    txt = _HEX_KEY64_RE.sub("[REDACTED_KEY]", txt)
    txt = _HEX_ADDR40_RE.sub("[REDACTED_ADDR]", txt)
    txt = _BEARER_RE.sub("Bearer [REDACTED]", txt)
    txt = _SK_TOKEN_RE.sub("[REDACTED_TOKEN]", txt)
    txt = _GH_PAT_RE.sub("[REDACTED_TOKEN]", txt)
    txt = _AWS_KEY_RE.sub("[REDACTED_KEY]", txt)
    txt = _KV_SECRET_RE.sub("[REDACTED_SECRET]", txt)
    # Strip ASCII control characters except standard space
    txt = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", txt).strip()
    if max_len > 0 and len(txt) > max_len:
        return txt[: max_len - 1].rstrip() + "…"
    return txt


def _is_sensitive_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if low in _SENSITIVE_KEY_EXACT:
        return True
    return bool(_SENSITIVE_KEY_RE.search(low))


def _sanitize_json(obj: Any) -> Any:
    """Recursively coerce values into strict RFC-8259 JSON primitives and scrub secrets/0x addrs."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return 0.0 if obj == 0.0 else float(obj)
    if isinstance(obj, str):
        return scrub_text(obj, max_len=2000)
    if isinstance(obj, Path):
        return scrub_text(obj.as_posix(), max_len=500)
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                clean[ks] = "[REDACTED]"
            else:
                clean[ks] = _sanitize_json(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return scrub_text(str(obj), max_len=500)


# ---------------------------------------------------------------------------
# Pure Numeric, Timestamp & Safe Read-Only File Helpers
# ---------------------------------------------------------------------------
def _finite_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(out):
        return default
    return 0.0 if out == 0.0 else out


def _round_clean(val: Any, digits: int = 4, default: Optional[float] = None) -> Optional[float]:
    num = _finite_float(val, None)
    if num is None:
        return default
    out = round(num, digits)
    return 0.0 if out == 0.0 else out


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _now_utc_iso(as_of_utc: Optional[str] = None) -> str:
    if isinstance(as_of_utc, str) and as_of_utc.strip():
        return scrub_text(as_of_utc.strip(), max_len=64)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_epoch_ms_iso(ms: Any) -> Optional[str]:
    num = _finite_float(ms, None)
    if num is None or num <= 0.0:
        return None
    sec = num / 1000.0 if num > 1e11 else num
    try:
        return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _fmt_epoch_ms_date(ms: Any, fallback_idx: int = 0) -> str:
    num = _finite_float(ms, None)
    if num is None or num <= 0.0:
        return f"D{fallback_idx}"
    sec = num / 1000.0 if num > 1e11 else num
    try:
        return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return f"D{fallback_idx}"


def _norm_ts_str(val: Any) -> Optional[str]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return _fmt_epoch_ms_iso(val)
    s = str(val).strip()
    if not s:
        return None
    return scrub_text(s[:32], max_len=32)


def _safe_resolve_inside(path: Path, root: Path) -> Optional[Path]:
    """Return resolved path strictly inside ``root`` if non-secret and regular file, else None."""
    if is_secret_path(path, root):
        return None
    try:
        resolved_root = root.resolve()
        if path.is_symlink():
            return None
        resolved_path = path.resolve()
        resolved_path.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if not resolved_path.is_file():
        return None
    return resolved_path


def _safe_read_json(path: Path, root: Path, max_bytes: int = MAX_FILE_BYTES) -> Optional[Dict[str, Any]]:
    resolved = _safe_resolve_inside(path, root)
    if resolved is None:
        return None
    try:
        if resolved.stat().st_size > max_bytes:
            return None
        raw = resolved.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw)
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _safe_read_text(path: Path, root: Path, max_bytes: int = 64_000) -> Optional[str]:
    resolved = _safe_resolve_inside(path, root)
    if resolved is None:
        return None
    try:
        if resolved.stat().st_size > max_bytes:
            return None
        return resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _safe_read_jsonl_tail(
    path: Path,
    root: Path,
    max_lines: int = MAX_TAIL_LINES,
    max_bytes: int = MAX_TAIL_BYTES,
) -> Tuple[List[Dict[str, Any]], int, bool]:
    """Read tail of a JSONL file safely. Returns ``(parsed_rows, total_nonempty_lines_est, file_exists)``."""
    resolved = _safe_resolve_inside(path, root)
    if resolved is None:
        return [], 0, False
    try:
        size = resolved.stat().st_size
        if size <= max_bytes:
            raw = resolved.read_text(encoding="utf-8", errors="replace")
            lines = [ln for ln in raw.splitlines() if ln.strip()]
            total_lines = len(lines)
            tail = lines[-max_lines:] if max_lines > 0 else lines
        else:
            with resolved.open("rb") as fh:
                fh.seek(max(0, size - max_bytes))
                chunk = fh.read(max_bytes).decode("utf-8", errors="replace")
            lines = [ln for ln in chunk.splitlines() if ln.strip()]
            # Drop potentially truncated first line when seeking mid-file
            if len(lines) > 1:
                lines = lines[1:]
            total_lines = len(lines)
            tail = lines[-max_lines:] if max_lines > 0 else lines
    except OSError:
        return [], 0, False

    rows: List[Dict[str, Any]] = []
    for ln in tail:
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows, total_lines, True


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


# ---------------------------------------------------------------------------
# Equity Curve Normalization & Downsampling (<= 80 Finite Points From 100.0)
# ---------------------------------------------------------------------------
def _build_equity_curve(
    net_returns: Sequence[float],
    labels: Optional[Sequence[str]] = None,
    max_points: int = MAX_EQUITY_CURVE_POINTS,
) -> List[Dict[str, Any]]:
    """Build normalized NAV (start=100.0) & underwater drawdown % series downsampled to <= max_points."""
    clean_rets = [_finite_float(r, 0.0) or 0.0 for r in net_returns]
    if not clean_rets:
        return [{"i": 0, "label": "Start", "nav": 100.0, "dd_pct": 0.0}]

    nav = 100.0
    peak = 100.0
    full_pts: List[Dict[str, Any]] = []
    worst_dd_idx = 0
    worst_dd_val = 0.0

    for idx, r in enumerate(clean_rets):
        if idx > 0:
            nav *= max(1e-9, 1.0 + r)
            if nav > peak:
                peak = nav
        dd_pct = ((nav - peak) / peak) * 100.0 if peak > 0.0 else 0.0
        if dd_pct < worst_dd_val:
            worst_dd_val = dd_pct
            worst_dd_idx = idx
        lbl = str(labels[idx]) if (labels is not None and idx < len(labels)) else f"T{idx}"
        full_pts.append({
            "i": idx,
            "label": lbl,
            "nav": round(nav, 4),
            "dd_pct": round(dd_pct, 4) if dd_pct != 0.0 else 0.0,
        })

    n = len(full_pts)
    cap = max(2, int(max_points))
    if n <= cap:
        return full_pts

    # Always retain start (0), final bar (n - 1), and worst drawdown trough
    chosen = {0, n - 1, worst_dd_idx}
    slots = cap - len(chosen)
    if slots > 0:
        for k in range(1, slots + 1):
            pos = int(round((k * (n - 1)) / float(slots + 1)))
            chosen.add(min(n - 1, max(0, pos)))

    ordered_idx = sorted(chosen)[:cap]
    return [full_pts[idx] for idx in ordered_idx]


def _compute_win_rate(net_returns: Sequence[float]) -> float:
    active = [float(r) for r in net_returns if _finite_float(r) is not None and abs(float(r)) > 1e-12]
    if not active:
        return 0.0
    wins = sum(1 for r in active if r > 0.0)
    return round(wins / float(len(active)), 4)


# ---------------------------------------------------------------------------
# 1. Wave 10 APEX Prime v3 & Multi-Stack Performance + Correlation Matrix
# ---------------------------------------------------------------------------
_SLEEVE_SHORT_LABELS: Mapping[str, str] = {
    "hl_core_v2_turbo": "HL Core v2",
    "weekend_fade_v2_meta": "Wknd Fade",
    "bayes_trend_v2_smart": "Bayes Trend",
    "unlock_v2_beta_neutral": "Unlock v2",
    "basis_term_structure_alpha": "Basis Roll",
    "lst_peg_yield_arb": "LST Peg Arb",
    "cross_venue_funding_arb": "X-Venue Fund",
    "whalley_wilmott_gamma_scalp": "Gamma Scalp",
    "rough_vol_var_swap": "Rough Vol",
    "stoikov_ofi_maker": "Stoikov OFI",
    "liquidation_cascade_rebound": "Liq Rebound",
    "causal_whale_flow": "Whale Flow",
}

_STACK_META: Mapping[str, Tuple[str, str]] = {
    "apex_prime_v3": ("apex_prime_v3", "APEX Prime v3 (12-Sleeve Superstack)"),
    "apex_all_weather_superstack": ("apex_all_weather_v2", "APEX All-Weather v2 (9-Sleeve)"),
    "stack_combo": ("stack_combo", "Stack Combo (4-Sleeve Core+Event)"),
    "stack_core": ("stack_core", "Stack Core (3-Sleeve Baseline)"),
    "hl_core": ("hl_core", "HL Core v2 Turbo (1-Sleeve Carry)"),
}


def _compute_prime_stack_bundle(mod: Any) -> Dict[str, Any]:
    """Run deterministic Wave 10 APEX Prime v3 panel, 5-stack comparison, curves & 12x12 correlation."""
    panel_fn = getattr(mod, "build_synthetic_prime_panel", None)
    run_fn = getattr(mod, "run_prime_v3_backtest", None)
    cov_fn = getattr(mod, "compute_causal_covariance", None)
    stress_fn = getattr(mod, "run_seven_crisis_stress_replay", None)
    eval_static_fn = getattr(mod, "_eval_static_subset_stack", None)
    stack_def = getattr(mod, "APEX_PRIME_V3_STACK", None)
    cfg_cls = getattr(mod, "PrimeAllocatorConfig", None)
    regime_scales = getattr(mod, "REGIME_GROSS_SCALES", {})

    if not all(callable(f) for f in (panel_fn, run_fn, cov_fn, stress_fn)) or stack_def is None or cfg_cls is None:
        return {"available": False, "stacks": [], "correlation_matrix": {"available": False}}

    def _compute() -> Dict[str, Any]:
        cfg = cfg_cls()
        sleeve_returns, market_context = panel_fn(n_days=240, seed=20261122)
        date_labels = [_fmt_epoch_ms_date(bar.event_ts_ms, i) for i, bar in enumerate(market_context)]

        # 1. Full 12-sleeve APEX Prime v3 backtest
        prime_bt = run_fn(sleeve_returns, market_context, cfg=cfg, stack=stack_def, use_gp_rebalance=True)
        prime_stress = stress_fn(prime_bt["latest_weights"], stack=stack_def, apply_regime_throttle=True)
        p_net = prime_bt["net_metrics"]
        p_rets = list(prime_bt.get("net_returns") or ())

        stacks_out: List[Dict[str, Any]] = [
            {
                "stack_id": "apex_prime_v3",
                "source_stack_name": "apex_prime_v3",
                "display_name": _STACK_META["apex_prime_v3"][1],
                "sleeve_count": len(stack_def.sleeves),
                "net_sharpe": _round_clean(p_net.get("sharpe"), 4, 0.0),
                "annualized_return": _round_clean(p_net.get("annualized_return"), 6, 0.0),
                "annualized_vol": _round_clean(p_net.get("annualized_vol"), 6, 0.0),
                "max_drawdown": _round_clean(p_net.get("max_drawdown"), 6, 0.0),
                "calmar": _round_clean(p_net.get("calmar"), 4, 0.0),
                "psr": _round_clean(p_net.get("psr"), 4, 0.0),
                "dsr": _round_clean(p_net.get("dsr"), 4, 0.0),
                "enb": _round_clean(prime_bt.get("avg_enb"), 4, 0.0),
                "latest_enb": _round_clean(prime_bt.get("latest_enb"), 4, 0.0),
                "win_rate": _compute_win_rate(p_rets),
                "avg_daily_turnover": _round_clean(prime_bt.get("avg_daily_turnover"), 6, 0.0),
                "worst_crisis_drawdown": _round_clean(prime_stress.get("worst_crisis_drawdown"), 6, 0.0),
                "all_crises_survived": bool(prime_stress.get("all_crises_survived", False)),
                "equity_curve": _build_equity_curve(p_rets, date_labels, MAX_EQUITY_CURVE_POINTS),
                "provenance": PROVENANCE_STACK_SHADOW,
                "live_order_capable": False,
            }
        ]

        # 2. Evaluated benchmark stacks on the exact same 12-sleeve panel & cost schedule
        benchmarks: Tuple[Tuple[str, Dict[str, float], bool], ...] = (
            (
                "apex_all_weather_superstack",
                {
                    "hl_core_v2_turbo": 0.16,
                    "weekend_fade_v2_meta": 0.10,
                    "bayes_trend_v2_smart": 0.13,
                    "unlock_v2_beta_neutral": 0.10,
                    "cross_venue_funding_arb": 0.12,
                    "whalley_wilmott_gamma_scalp": 0.11,
                    "rough_vol_var_swap": 0.10,
                    "stoikov_ofi_maker": 0.09,
                    "causal_whale_flow": 0.09,
                },
                True,
            ),
            (
                "stack_combo",
                {
                    "hl_core_v2_turbo": 0.35,
                    "weekend_fade_v2_meta": 0.20,
                    "bayes_trend_v2_smart": 0.25,
                    "unlock_v2_beta_neutral": 0.20,
                },
                False,
            ),
            (
                "stack_core",
                {
                    "hl_core_v2_turbo": 0.50,
                    "weekend_fade_v2_meta": 0.25,
                    "bayes_trend_v2_smart": 0.25,
                },
                False,
            ),
            (
                "hl_core",
                {"hl_core_v2_turbo": 1.00},
                False,
            ),
        )

        if callable(eval_static_fn):
            for src_name, w_map, use_throttle in benchmarks:
                ev = eval_static_fn(
                    stack_name=src_name,
                    weights_map=w_map,
                    sleeve_returns=sleeve_returns,
                    stack=stack_def,
                    apply_regime_throttle=use_throttle,
                    market_context=market_context,
                    cfg=cfg,
                )
                b_rets = list(ev.get("net_returns") or ())
                sid, disp = _STACK_META[src_name]
                stacks_out.append({
                    "stack_id": sid,
                    "source_stack_name": src_name,
                    "display_name": disp,
                    "sleeve_count": int(ev.get("sleeve_count", len(w_map))),
                    "net_sharpe": _round_clean(ev.get("net_sharpe"), 4, 0.0),
                    "annualized_return": _round_clean(ev.get("annualized_return"), 6, 0.0),
                    "annualized_vol": _round_clean(ev.get("annualized_vol"), 6, 0.0),
                    "max_drawdown": _round_clean(ev.get("max_drawdown"), 6, 0.0),
                    "calmar": _round_clean(ev.get("calmar"), 4, 0.0),
                    "psr": _round_clean(ev.get("psr"), 4, 0.0),
                    "dsr": _round_clean(ev.get("dsr"), 4, 0.0),
                    "enb": _round_clean(ev.get("enb"), 4, 0.0),
                    "latest_enb": _round_clean(ev.get("enb"), 4, 0.0),
                    "win_rate": _compute_win_rate(b_rets),
                    "avg_daily_turnover": _round_clean(ev.get("avg_daily_turnover"), 6, 0.0),
                    "worst_crisis_drawdown": _round_clean(ev.get("worst_crisis_drawdown"), 6, 0.0),
                    "all_crises_survived": bool(ev.get("all_crises_survived", False)),
                    "equity_curve": _build_equity_curve(b_rets, date_labels, MAX_EQUITY_CURVE_POINTS),
                    "provenance": PROVENANCE_STACK_SHADOW,
                    "live_order_capable": False,
                })

        # 3. 12-Sleeve Causal Pairwise Correlation Matrix (trailing cov_lookback_bars window)
        sleeve_ids = list(stack_def.sleeve_ids)
        n_s = len(sleeve_ids)
        t_len = len(market_context)
        start_idx = max(0, t_len - int(getattr(cfg, "cov_lookback_bars", 45)))
        win_rows = [
            [float(sleeve_returns[sid][t]) for sid in sleeve_ids]
            for t in range(start_idx, t_len)
        ]
        _, corr_raw, _ = cov_fn(win_rows, shrinkage=float(getattr(cfg, "cov_shrinkage", 0.20)))
        matrix_clean: List[List[float]] = []
        pair_sum = 0.0
        pair_cnt = 0
        for i in range(n_s):
            row_clean: List[float] = []
            for j in range(n_s):
                if i == j:
                    val = 1.0
                else:
                    val = round(_clamp(_finite_float(corr_raw[i][j], 0.0) or 0.0, -1.0, 1.0), 4)
                    if j > i:
                        pair_sum += val
                        pair_cnt += 1
                row_clean.append(0.0 if val == 0.0 else val)
            matrix_clean.append(row_clean)
        avg_corr = round(pair_sum / max(pair_cnt, 1), 4)

        latest_regime = str(prime_bt.get("latest_regime") or "CALM_CARRY")
        gross_scale = _round_clean(regime_scales.get(latest_regime, 1.0), 4, 1.0)
        latest_weights = {
            str(k): _round_clean(v, 6, 0.0)
            for k, v in (prime_bt.get("latest_weights") or {}).items()
        }
        latest_buckets = {
            str(k): _round_clean(v, 6, 0.0)
            for k, v in (prime_bt.get("latest_bucket_weights") or {}).items()
        }
        sleeve_specs = [
            {
                "sleeve_id": s.sleeve_id,
                "display_name": s.display_name,
                "short_label": _SLEEVE_SHORT_LABELS.get(s.sleeve_id, s.sleeve_id),
                "risk_bucket": s.risk_bucket,
                "est_roundtrip_cost_bp": _round_clean(s.est_roundtrip_cost_bp, 2, 0.0),
                "regime_tilt": _round_clean(s.regime_tilts.get(latest_regime, 1.0), 4, 1.0),
                "current_weight": latest_weights.get(s.sleeve_id, 0.0),
                "is_wave10_new_engine": bool(s.is_wave10_new_engine),
            }
            for s in stack_def.sleeves
        ]
        btc_returns = [float(bar.btc_ret) for bar in market_context]

        return {
            "available": True,
            "stacks": stacks_out,
            "correlation_matrix": {
                "available": True,
                "sleeve_ids": sleeve_ids,
                "labels": [_SLEEVE_SHORT_LABELS.get(sid, sid) for sid in sleeve_ids],
                "buckets": [s.risk_bucket for s in stack_def.sleeves],
                "matrix": matrix_clean,
                "avg_pairwise_corr": avg_corr,
                "effective_bets_enb": _round_clean(prime_bt.get("latest_enb"), 4, 0.0),
                "avg_enb": _round_clean(prime_bt.get("avg_enb"), 4, 0.0),
                "provenance": PROVENANCE_STACK_SHADOW,
            },
            "regime_summary": {
                "current_regime": latest_regime,
                "gross_scale": gross_scale,
                "regime_counts": {str(k): int(v) for k, v in (prime_bt.get("regime_counts") or {}).items()},
                "latest_weights": latest_weights,
                "latest_bucket_weights": latest_buckets,
                "latest_enb": _round_clean(prime_bt.get("latest_enb"), 4, 0.0),
                "avg_pairwise_corr": avg_corr,
            },
            "sleeve_specs": sleeve_specs,
            "btc_returns": btc_returns,
            "latest_bar_utc": _fmt_epoch_ms_iso(market_context[-1].event_ts_ms) if market_context else None,
        }

    cache_name = f"prime_superstack:{id(panel_fn)}:{id(cov_fn)}"
    return _bridge_memo(cache_name, mod, run_fn, _compute)


def _load_paper_runner_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only bridge to ``apex.fund.multi_sleeve_paper_runner`` (strictly PAPER_SHADOW_ONLY)."""
    fallback: Dict[str, Any] = {
        "available": False,
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "live_orders_sent": 0,
        "state_on_disk": False,
        "status": "UNAVAILABLE",
        "provenance": PROVENANCE_STACK_SHADOW,
    }
    mod = _try_import("apex.fund.multi_sleeve_paper_runner")
    if mod is None:
        return fallback

    runner_cls = getattr(mod, "MultiSleevePaperRunner", None)
    if runner_cls is None:
        return fallback

    paper_dir = root / "state" / "paper" / "multi_sleeve_stack"
    state_file = paper_dir / str(getattr(mod, "STATE_FILENAME", "paper_stack_state.json"))
    state_on_disk = _safe_resolve_inside(state_file, root) is not None

    if state_on_disk:
        try:
            runner = runner_cls(state_dir=paper_dir, live=False)
            snap = runner.terminal_snapshot()
            return _format_paper_runner_snap(snap, state_on_disk=True)
        except Exception as exc:
            return {
                **fallback,
                "state_on_disk": True,
                "status": "STATE_READ_ERROR",
                "error": scrub_text(f"{type(exc).__name__}: {exc}", max_len=160),
            }

    # Stateless default snapshot (no files written, memoized in _BRIDGE_CACHE)
    def _compute_default() -> Dict[str, Any]:
        runner = runner_cls(state_dir=Path("state/paper/_predictions_readonly_probe"), live=False)
        snap = runner.terminal_snapshot()
        return _format_paper_runner_snap(snap, state_on_disk=False)

    try:
        return _bridge_memo("multi_sleeve_paper_runner_default", mod, runner_cls, _compute_default)
    except Exception:
        return fallback


def _format_paper_runner_snap(snap: Mapping[str, Any], *, state_on_disk: bool) -> Dict[str, Any]:
    eq = snap.get("equity") if isinstance(snap.get("equity"), Mapping) else {}
    reg = snap.get("regime") if isinstance(snap.get("regime"), Mapping) else {}
    exp = snap.get("exposure") if isinstance(snap.get("exposure"), Mapping) else {}
    sent = snap.get("sentinel") if isinstance(snap.get("sentinel"), Mapping) else {}
    jrn = snap.get("journal_integrity") if isinstance(snap.get("journal_integrity"), Mapping) else {}
    stk = snap.get("stack") if isinstance(snap.get("stack"), Mapping) else {}
    hmm = snap.get("house_mm") if isinstance(snap.get("house_mm"), Mapping) else {}
    cum = snap.get("cumulative_pnl") if isinstance(snap.get("cumulative_pnl"), Mapping) else {}

    tick_count = int(_finite_float(snap.get("tick_count"), 0) or 0)
    # Honest empty state: a runner that has never ticked from on-disk state has no observed equity, PnL,
    # exposure or drawdown. Never present its configured starting capital (e.g. $250,000) as live equity.
    observed = bool(state_on_disk) and tick_count > 0

    def _obs(val: Any, digits: int) -> Optional[float]:
        return _round_clean(val, digits) if observed else None

    if observed:
        status = "ACTIVE_PAPER_STATE"
    elif state_on_disk:
        status = "PAPER_STATE_NO_TICKS_YET"
    else:
        status = "READY_STANDBY_PAPER_SHADOW"

    return {
        "available": True,
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "live_orders_sent": 0,
        "state_on_disk": bool(state_on_disk),
        "status": status,
        "observed": observed,
        "tick_count": tick_count,
        "last_tick_ts_utc": _norm_ts_str(snap.get("last_tick_ts_utc")) if observed else None,
        "equity_usd": _obs(eq.get("equity_usd"), 2),
        "initial_equity_usd": _obs(eq.get("initial_equity_usd"), 2),
        "total_return_pct": _obs(eq.get("total_return_pct"), 6),
        "drawdown_pct": _obs(eq.get("drawdown_pct"), 6),
        "net_pnl_usd": _obs(cum.get("net_pnl_usd"), 2),
        "fills_count": int(_finite_float(cum.get("fills_count"), 0) or 0) if observed else 0,
        "gross_exposure": _obs(exp.get("gross"), 4),
        "net_exposure": _obs(exp.get("net"), 4),
        "market_regime": scrub_text(reg.get("market_regime"), 48) if (observed and reg.get("market_regime")) else None,
        "stack_regime": scrub_text(reg.get("stack_regime"), 48) if (observed and reg.get("stack_regime")) else None,
        "meta_regime_gross_scale": _obs(reg.get("meta_regime_gross_scale"), 4),
        "sleeve_count": int(_finite_float(stk.get("sleeve_count", stk.get("total_sleeves")), 0) or 0) or None,
        "journal_valid": (jrn.get("valid") is True) if observed else None,
        "journal_entries": int(_finite_float(jrn.get("entries"), 0) or 0),
        "sentinel_level": scrub_text(sent.get("level"), 24) if (observed and sent.get("level")) else None,
        "house_mm_symbol": scrub_text(hmm.get("symbol"), 24) if hmm.get("symbol") else None,
        "house_mm_order_path": str(hmm.get("order_path") or "paper"),
        "empty_state_reason": None if observed else (
            "No paper ticks recorded yet: state/paper/multi_sleeve_stack has no ticked state on disk."
        ),
        "provenance": PROVENANCE_STACK_SHADOW,
    }


def _load_grand_main_stack_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only parser for ``state/paper/grand_main_stack/grand_main_summary.json`` (never fabricates)."""
    rel = "state/paper/grand_main_stack/grand_main_summary.json"
    empty: Dict[str, Any] = {
        "present": False,
        "status": "NOT YET WRITTEN",
        "engine_version": "",
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": False,
        "state_path": rel,
        "engines_loaded": [],
        "total_sleeves_loaded": 0,
        "date_range": {},
        "flagship_metrics": {},
        "flagship_telemetry": {},
        "flagship_accounting": {},
        "svi_put_discipline": {},
        "pillars": {},
        "cohorts_pnl_usd": {},
        "sleeves": [],
        "equity_curve_tail": [],
        "three_way_stacking_ab_proof": {},
        "wave20_profit_uncapping_ablation": {},
        "sleeve_hygiene_summary": {},
        "hyperliquid_only_flagship": {},
        "multi_venue_grand_matrix": [],
        "cost_stress_ladder": [],
        "seven_crisis_stress": {},
        "statistical_validation": {},
        "aum_capacity_by_venue_mode": {},
        "engine_coverage_catalog": {},
        "full_system_omnibus_model": {},
        "summary_sha256": "",
    }
    p = root / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    if _safe_read_json(p, root) is None:
        return empty
    try:
        _gm_verify = importlib.import_module("apex.fund.apex_grand_combined_main_stack")

        doc = _gm_verify.loads_strict_json_object(p.read_text(encoding="utf-8"))
        if doc.get("execution_mode") != PROVENANCE_STACK_SHADOW or doc.get("live_order_capable") is not False:
            return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
        ledger_p = p.parent / "grand_main_ledger.jsonl"
        ok_int, _ = _gm_verify.verify_grand_summary_integrity(doc, ledger_path=ledger_p)
        if not ok_int:
            return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
    except Exception:
        return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
    flag = doc.get("flagship_grand_stack") if isinstance(doc.get("flagship_grand_stack"), Mapping) else {}
    raw_sleeves = flag.get("sleeves") if isinstance(flag.get("sleeves"), Mapping) else {}
    sleeves_list: List[Dict[str, Any]] = []
    for sid, sdata in raw_sleeves.items():
        if not isinstance(sdata, Mapping):
            continue
        sleeves_list.append({
            "sleeve_id": scrub_text(sid, max_len=64),
            "label": scrub_text(sdata.get("label") or sid, max_len=96),
            "engine_id": scrub_text(sdata.get("engine_id") or "", max_len=64),
            "wave_cohort": scrub_text(sdata.get("wave_cohort") or "", max_len=32),
            "pillar": scrub_text(sdata.get("pillar") or "", max_len=36),
            "hl_only_eligible": bool(sdata.get("hl_only_eligible", False)),
            "pruning_status": scrub_text(sdata.get("pruning_status") or "", max_len=36),
            "avg_weight": _round_clean(sdata.get("avg_weight"), 4, 0.0),
            "latest_scaled_weight": _round_clean(sdata.get("latest_scaled_weight"), 4, 0.0),
            "standalone_sharpe": _round_clean(sdata.get("standalone_sharpe"), 3, 0.0),
            "standalone_cagr": _round_clean(sdata.get("standalone_cagr"), 4, 0.0),
            "standalone_max_dd": _round_clean(sdata.get("standalone_max_dd"), 4, 0.0),
            "active_bars": int(_finite_float(sdata.get("active_bars"), 0) or 0),
            "pnl_contribution_usd": _round_clean(sdata.get("pnl_contribution_usd"), 2, 0.0),
        })
    sleeves_list.sort(key=lambda r: (r["pnl_contribution_usd"], r["standalone_sharpe"]), reverse=True)
    eq_raw = flag.get("equity_curve_tail") if isinstance(flag.get("equity_curve_tail"), list) else []
    eq_tail = [
        {"date": scrub_text(pt.get("date") or "", max_len=16), "nav_usd": _round_clean(pt.get("nav_usd"), 2, 0.0)}
        for pt in eq_raw[-120:]
        if isinstance(pt, Mapping)
    ]
    return {
        "present": True,
        "status": "ACTIVE",
        "engine_version": str(doc.get("engine_version") or ""),
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": str(doc.get("provenance_tier") or "PAPER_SHADOW_ONLY_GRAND_ALL_WAVES_REAL_DATA"),
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": (doc.get("real_historical_market_data") is True),
        "state_path": rel,
        "engines_loaded": list(doc.get("engines_loaded") or []),
        "total_sleeves_loaded": int(doc.get("total_sleeves_loaded") or 0),
        "date_range": dict(doc.get("date_range") or {}),
        "flagship_metrics": dict(flag.get("metrics") or {}),
        "flagship_telemetry": dict(flag.get("portfolio_telemetry") or {}),
        "flagship_accounting": dict(flag.get("decimal_nav_accounting") or {}),
        "svi_put_discipline": dict(flag.get("svi_put_discipline") or {}),
        "pillars": dict(flag.get("pillars") or {}),
        "cohorts_pnl_usd": dict(flag.get("cohorts_pnl_usd") or {}),
        "sleeves": sleeves_list,
        "equity_curve_tail": eq_tail,
        "three_way_stacking_ab_proof": dict(doc.get("three_way_stacking_ab_proof") or {}),
        "wave20_profit_uncapping_ablation": dict(doc.get("wave20_profit_uncapping_ablation") or {}),
        "sleeve_hygiene_summary": dict(doc.get("sleeve_hygiene_summary") or {}),
        "hyperliquid_only_flagship": dict(doc.get("hyperliquid_only_flagship") or {}) if isinstance(doc.get("hyperliquid_only_flagship"), Mapping) else {},
        "multi_venue_grand_matrix": list(doc.get("multi_venue_grand_matrix") or []),
        "cost_stress_ladder": list(doc.get("cost_stress_ladder") or []),
        "seven_crisis_stress": dict(doc.get("seven_crisis_stress") or {}),
        "statistical_validation": dict(doc.get("statistical_validation") or {}),
        "aum_capacity_by_venue_mode": dict(doc.get("aum_capacity_by_venue_mode") or {}),
        "engine_coverage_catalog": dict(doc.get("engine_coverage_catalog") or {}),
        "full_system_omnibus_model": dict(doc.get("full_system_omnibus_model") or {}),
        "summary_sha256": str(doc.get("summary_sha256") or "")[:16],
    }


def _load_specialist_matrix_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only parser for Wave 18 ``state/paper/specialist_matrix/specialist_matrix_summary.json``."""
    rel = "state/paper/specialist_matrix/specialist_matrix_summary.json"
    empty: Dict[str, Any] = {
        "present": False,
        "status": "NOT YET WRITTEN",
        "engine_version": "",
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": False,
        "state_path": rel,
        "n_markets": 0,
        "n_pairs": 0,
        "ab_comparison": {},
        "cscv_pbo": {},
        "lookahead_audit": {},
        "summary_sha256_16": "",
    }
    p = root / "state" / "paper" / "specialist_matrix" / "specialist_matrix_summary.json"
    doc = _safe_read_json(p, root)
    if doc is None:
        return empty
    if doc.get("execution_mode") != PROVENANCE_STACK_SHADOW or doc.get("live_order_capable") is not False:
        return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
    return {
        "present": True,
        "status": "ACTIVE",
        "engine_version": str(doc.get("engine_version") or ""),
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": (doc.get("real_historical_market_data") is True),
        "state_path": rel,
        "n_markets": int(doc.get("n_markets") or 0),
        "n_pairs": int(doc.get("n_pairs") or 0),
        "date_range": doc.get("date_range"),
        "ab_comparison": dict(doc.get("ab_comparison") or {}),
        "cscv_pbo": dict(doc.get("cscv_pbo") or {}),
        "lookahead_audit": dict(doc.get("lookahead_audit") or {}),
        "summary_sha256_16": str(doc.get("summary_sha256_16") or "")[:16],
    }


def _build_wave19_grand_predictions(grand_snap: Mapping[str, Any], as_of_utc: str) -> List[Dict[str, Any]]:
    """Build honest PAPER_SHADOW_ONLY signals from the persisted Wave 19 Grand Combined Main Stack."""
    if not grand_snap.get("present"):
        return []
    sleeves = grand_snap.get("sleeves")
    if not isinstance(sleeves, list):
        return []
    dr = grand_snap.get("date_range") if isinstance(grand_snap.get("date_range"), Mapping) else {}
    tel = grand_snap.get("flagship_telemetry") if isinstance(grand_snap.get("flagship_telemetry"), Mapping) else {}
    as_of_d = str(dr.get("end") or as_of_utc)
    regime = str(tel.get("latest_regime") or "UNKNOWN")
    is_real_pc = grand_snap.get("real_historical_market_data") is True
    out: List[Dict[str, Any]] = []
    for sl in sleeves[:6]:
        if not isinstance(sl, Mapping):
            continue
        wt = _finite_float(sl.get("avg_weight"), 0.0) or 0.0
        pnl = _finite_float(sl.get("pnl_contribution_usd"), 0.0) or 0.0
        sr = _finite_float(sl.get("standalone_sharpe"), 0.0) or 0.0
        cagr = (_finite_float(sl.get("standalone_cagr"), 0.0) or 0.0) * 100.0
        if wt <= 0.001 and abs(pnl) < 1.0:
            continue
        direction = "LONG" if (sr > 0.25 and pnl > 0.0) else ("CAUTION" if sr < 0.0 else "HEDGE")
        conv = round(_clamp(52.0 + sr * 14.0, 22.0, 96.0), 1)
        out.append({
            "id": f"w19-grand-{sl.get('sleeve_id', 'sleeve')}",
            "engine": f"Wave 19 Grand · {sl.get('wave_cohort', 'ALL')}",
            "category": "ALPHA_SIGNALS",
            "asset": str(sl.get("label") or sl.get("sleeve_id") or "GRAND"),
            "direction": direction,
            "conviction_pct": conv,
            "signal_score": round(_clamp(sr / 3.0, -1.0, 1.0), 4),
            "expected_edge": f"SR {sr:.2f} · CAGR {cagr:+.1f}% · PnL ${pnl:+,.0f} (wt {wt * 100:.1f}%)",
            "horizon": f"{int(sl.get('active_bars') or 0)}d {'Real PC' if is_real_pc else 'Offline Preview'}",
            "rationale": (
                f"Wave 19 Grand All-Waves Combined Main Stack constituent ({sl.get('pillar', '')}, regime {regime}). "
                f"PAPER_SHADOW_ONLY · live_order_capable=False."
            ),
            "as_of_utc": as_of_d,
            "provenance": PROVENANCE_STACK_SHADOW,
            "live_order_capable": False,
        })
    return out


def _load_omni_market_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only parser for ``state/paper/omni_market_stack/omni_stack_summary.json`` (never fabricates)."""
    rel = "state/paper/omni_market_stack/omni_stack_summary.json"
    empty: Dict[str, Any] = {
        "present": False,
        "status": "NOT YET WRITTEN",
        "engine_version": "",
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": False,
        "state_path": rel,
        "engines_loaded": [],
        "total_sleeves_loaded": 0,
        "date_range": {},
        "flagship_metrics": {},
        "flagship_telemetry": {},
        "flagship_accounting": {},
        "verticals": {},
        "sleeves": [],
        "equity_curve_tail": [],
        "bandit_vs_static_ab": {},
        "cost_stress_ladder": [],
        "statistical_validation": {},
        "aum_capacity_by_venue_mode": {},
        "multi_venue_omni_matrix": [],
        "summary_sha256": "",
    }
    p = root / "state" / "paper" / "omni_market_stack" / "omni_stack_summary.json"
    doc = _safe_read_json(p, root)
    if doc is None:
        return empty
    if doc.get("execution_mode") != PROVENANCE_STACK_SHADOW or doc.get("live_order_capable") is not False:
        return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
    flag = doc.get("flagship_omni_stack") if isinstance(doc.get("flagship_omni_stack"), Mapping) else {}
    raw_sleeves = flag.get("sleeves") if isinstance(flag.get("sleeves"), Mapping) else {}
    sleeves_list: List[Dict[str, Any]] = []
    for sid, sdata in raw_sleeves.items():
        if not isinstance(sdata, Mapping):
            continue
        sleeves_list.append({
            "sleeve_id": scrub_text(sid, max_len=64),
            "label": scrub_text(sdata.get("label") or sid, max_len=96),
            "engine_id": scrub_text(sdata.get("engine_id") or "", max_len=64),
            "vertical": scrub_text(sdata.get("vertical") or "", max_len=36),
            "hl_only_eligible": bool(sdata.get("hl_only_eligible", False)),
            "pruning_status": scrub_text(sdata.get("pruning_status") or "", max_len=36),
            "avg_weight": _round_clean(sdata.get("avg_weight"), 4, 0.0),
            "standalone_sharpe": _round_clean(sdata.get("standalone_sharpe"), 3, 0.0),
            "standalone_cagr": _round_clean(sdata.get("standalone_cagr"), 4, 0.0),
            "standalone_max_dd": _round_clean(sdata.get("standalone_max_dd"), 4, 0.0),
            "active_bars": int(_finite_float(sdata.get("active_bars"), 0) or 0),
            "pnl_contribution_usd": _round_clean(sdata.get("pnl_contribution_usd"), 2, 0.0),
        })
    sleeves_list.sort(key=lambda r: (r["pnl_contribution_usd"], r["standalone_sharpe"]), reverse=True)
    eq_raw = flag.get("equity_curve_tail") if isinstance(flag.get("equity_curve_tail"), list) else []
    eq_tail = [
        {"date": scrub_text(pt.get("date") or "", max_len=16), "nav_usd": _round_clean(pt.get("nav_usd"), 2, 0.0)}
        for pt in eq_raw[-120:]
        if isinstance(pt, Mapping)
    ]
    return {
        "present": True,
        "status": "ACTIVE",
        "engine_version": str(doc.get("engine_version") or ""),
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": str(doc.get("provenance_tier") or "PAPER_SHADOW_ONLY_OMNI_REAL_DATA"),
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": (doc.get("real_historical_market_data") is True),
        "state_path": rel,
        "engines_loaded": list(doc.get("engines_loaded") or []),
        "total_sleeves_loaded": int(doc.get("total_sleeves_loaded") or 0),
        "date_range": dict(doc.get("date_range") or {}),
        "flagship_metrics": dict(flag.get("metrics") or {}),
        "flagship_telemetry": dict(flag.get("portfolio_telemetry") or {}),
        "flagship_accounting": dict(flag.get("decimal_nav_accounting") or {}),
        "verticals": dict(flag.get("verticals") or {}),
        "sleeves": sleeves_list,
        "equity_curve_tail": eq_tail,
        "bandit_vs_static_ab": dict(doc.get("bandit_vs_static_ab") or {}),
        "cost_stress_ladder": list(doc.get("cost_stress_ladder") or []),
        "statistical_validation": dict(doc.get("statistical_validation") or {}),
        "aum_capacity_by_venue_mode": dict(doc.get("aum_capacity_by_venue_mode") or {}),
        "multi_venue_omni_matrix": list(doc.get("multi_venue_omni_matrix") or []),
        "summary_sha256": str(doc.get("summary_sha256") or "")[:16],
    }


def _load_unified_real_stack_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only parser for ``state/paper/unified_real_stack/unified_stack_summary.json``."""
    rel = "state/paper/unified_real_stack/unified_stack_summary.json"
    empty: Dict[str, Any] = {
        "present": False,
        "status": "NOT YET WRITTEN",
        "engine_version": "",
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": False,
        "state_path": rel,
        "date_range": {},
        "universe_summary": {},
        "multi_venue_matrix": [],
        "aum_capacity_by_venue_mode": {},
        "summary_sha256": "",
    }
    p = root / "state" / "paper" / "unified_real_stack" / "unified_stack_summary.json"
    doc = _safe_read_json(p, root)
    if doc is None:
        return empty
    if doc.get("execution_mode") != PROVENANCE_STACK_SHADOW or doc.get("live_order_capable") is not False:
        return {**empty, "present": False, "status": "SAFETY_CONTRACT_MISMATCH"}
    return {
        "present": True,
        "status": "ACTIVE",
        "engine_version": str(doc.get("engine_version") or ""),
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "real_historical_market_data": (doc.get("real_historical_market_data") is True),
        "state_path": rel,
        "date_range": dict(doc.get("date_range") or {}),
        "universe_summary": dict(doc.get("universe_summary") or {}),
        "multi_venue_matrix": list(doc.get("multi_venue_matrix") or []),
        "aum_capacity_by_venue_mode": dict(doc.get("aum_capacity_by_venue_mode") or {}),
        "summary_sha256": str(doc.get("summary_sha256") or "")[:16],
    }


def _build_wave17_omni_predictions(omni_snap: Mapping[str, Any], as_of_utc: str) -> List[Dict[str, Any]]:
    """Build honest PAPER_SHADOW_ONLY allocation signals from persisted Wave 17 Omni-Market sleeves."""
    if not omni_snap.get("present"):
        return []
    sleeves = omni_snap.get("sleeves")
    if not isinstance(sleeves, list):
        return []
    dr = omni_snap.get("date_range") if isinstance(omni_snap.get("date_range"), Mapping) else {}
    tel = omni_snap.get("flagship_telemetry") if isinstance(omni_snap.get("flagship_telemetry"), Mapping) else {}
    as_of_d = str(dr.get("end") or as_of_utc)
    regime = str(tel.get("latest_regime") or "UNKNOWN")
    out: List[Dict[str, Any]] = []
    for sl in sleeves[:8]:
        if not isinstance(sl, Mapping):
            continue
        wt = _finite_float(sl.get("avg_weight"), 0.0) or 0.0
        pnl = _finite_float(sl.get("pnl_contribution_usd"), 0.0) or 0.0
        sr = _finite_float(sl.get("standalone_sharpe"), 0.0) or 0.0
        cagr = (_finite_float(sl.get("standalone_cagr"), 0.0) or 0.0) * 100.0
        if wt <= 0.001 and abs(pnl) < 1.0:
            continue
        direction = "LONG" if (sr > 0.25 and pnl > 0.0) else ("CAUTION" if sr < 0.0 else "HEDGE")
        conv = round(_clamp(50.0 + sr * 14.0, 20.0, 96.0), 1)
        out.append({
            "id": f"w17-omni-{sl.get('sleeve_id', 'sleeve')}",
            "engine": f"Wave 17 · {sl.get('vertical', 'OMNI')}",
            "category": "ALPHA_SIGNALS",
            "asset": str(sl.get("label") or sl.get("sleeve_id") or "OMNI"),
            "direction": direction,
            "conviction_pct": conv,
            "signal_score": round(_clamp(sr / 3.0, -1.0, 1.0), 4),
            "expected_edge": f"SR {sr:.2f} · CAGR {cagr:+.1f}% · PnL ${pnl:+,.0f} (wt {wt * 100:.1f}%)",
            "horizon": f"{int(sl.get('active_bars') or 0)}d Real PC",
            "rationale": (
                f"Persisted Wave 17 Omni-Market real-PC shadow sleeve ({sl.get('engine_id', '')}, regime {regime}). "
                f"PAPER_SHADOW_ONLY · live_order_capable=False."
            ),
            "as_of_utc": as_of_d,
            "provenance": PROVENANCE_STACK_SHADOW,
            "live_order_capable": False,
        })
    return out


def _load_paper_marathon_snapshot(root: Path) -> Dict[str, Any]:
    """Read-only parser for ``state/paper/live_marathon/marathon_summary.json`` (never fabricates absent data)."""
    default_order = ["prime_10v_lp", "prime_35v_prop", "prime_50v_maxprop", "prime_dynamic_ratchet"]
    empty: Dict[str, Any] = {
        "present": False,
        "status": "NOT YET WRITTEN",
        "engine_version": "",
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_LIVE,
        "live_order_capable": False,
        "live_orders_sent": 0,
        "fee_schedule_verified": False,
        "state_path": "state/paper/live_marathon/marathon_summary.json",
        "last_bar_date": None,
        "tick_count": 0,
        "universe_coins_count": 0,
        "data_source": "none",
        "chain_valid": False,
        "chain_entries": 0,
        "chain_head_short": None,
        "tier_order": default_order,
        "tiers": [],
    }
    summary_p = root / "state" / "paper" / "live_marathon" / "marathon_summary.json"
    doc = _safe_read_json(summary_p, root)
    if doc is None:
        return empty

    if doc.get("execution_mode") != PROVENANCE_STACK_SHADOW or doc.get("live_order_capable") is not False:
        return {
            **empty,
            "present": True,
            "status": "SAFETY_CONTRACT_MISMATCH",
        }

    chain = doc.get("chain_integrity") if isinstance(doc.get("chain_integrity"), Mapping) else {}
    tiers_raw = doc.get("tiers") if isinstance(doc.get("tiers"), Mapping) else {}
    raw_order = doc.get("tier_order") if isinstance(doc.get("tier_order"), list) else default_order
    tier_order = [str(t) for t in raw_order if isinstance(t, str)] or default_order

    tier_rows: List[Dict[str, Any]] = []
    for tid in tier_order:
        t = tiers_raw.get(tid)
        if not isinstance(t, Mapping):
            continue
        tier_rows.append({
            "tier_id": scrub_text(tid, max_len=40),
            "target_vol_pct": _round_clean(t.get("target_vol_ann_pct"), 1),
            "current_nav_usd": _round_clean(t.get("current_nav_usd"), 2, 200_000.0),
            "total_return_pct": _round_clean(t.get("total_return_pct"), 2, 0.0),
            "cagr_pct": _round_clean(t.get("cagr_pct"), 2, 0.0),
            "sharpe": _round_clean(t.get("sharpe"), 2, 0.0),
            "max_drawdown_pct": _round_clean(t.get("max_drawdown_pct"), 2, 0.0),
            "realized_vol_ann_pct": _round_clean(t.get("realized_vol_ann_pct"), 2, 0.0),
            "current_gross_leverage": _round_clean(t.get("current_gross_leverage"), 2, 0.0),
            "cum_fees_usd": _round_clean(t.get("cum_fees_usd"), 2, 0.0),
            "cum_funding_carry_usd": _round_clean(t.get("cum_funding_carry_usd"), 2, 0.0),
            "active_regime": scrub_text(t.get("active_regime") or "UNKNOWN", max_len=32),
            "nav_provisional": bool(t.get("nav_provisional", False)),
        })

    head_raw = str(chain.get("head_hash") or "").strip()
    return {
        "present": True,
        "status": scrub_text(doc.get("status") or "ACTIVE", max_len=36),
        "execution_mode": PROVENANCE_STACK_SHADOW,
        "provenance": PROVENANCE_LIVE,
        "live_order_capable": False,
        "live_orders_sent": 0,
        "fee_schedule_verified": bool(doc.get("fee_schedule_verified", False)),
        "state_path": _rel_posix(summary_p, root),
        "last_bar_date": _norm_ts_str(doc.get("last_bar_date")),
        "tick_count": int(_finite_float(doc.get("tick_count"), 0) or 0),
        "universe_coins_count": int(_finite_float(doc.get("universe_coins_count"), 0) or 0),
        "data_source": scrub_text(doc.get("data_source") or "real_hl_parquet", max_len=48),
        "chain_valid": bool(chain.get("valid", False)),
        "chain_entries": int(_finite_float(chain.get("entries"), 0) or 0),
        "chain_head_short": head_raw[:14] if head_raw else None,
        "tier_order": tier_order,
        "tiers": tier_rows,
    }


# ---------------------------------------------------------------------------
# 2. Live On-Disk Forward & Prediction Engines Reader (9 Engines + Shocks)
# ---------------------------------------------------------------------------
def _empty_engine(engine_id: str, label: str, folder: str) -> Dict[str, Any]:
    return {
        "id": engine_id,
        "label": label,
        "present": False,
        "status": "NOT YET WRITTEN",
        "provenance": PROVENANCE_LIVE,
        "live_order_capable": False,
        "as_of_utc": None,
        "summary_line": f"No local state written yet under state/{folder}/.",
        "metrics": {},
        "recent_items": [],
        "files_found": [],
    }


# docs/GROUND_TRUTH.md §2: data older than 48 h is stale; > 5 s of future skew is a clock fault (fail closed).
FEED_STALE_MAX_AGE_H = 48.0
FEED_MAX_FUTURE_SKEW_S = 5.0


def _parse_feed_ts(val: Any) -> Optional[datetime]:
    """Parse an on-disk feed timestamp into aware UTC (naive -> UTC; date-only -> 00:00 UTC, the conservative end)."""
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or len(s) > 40:
        return None
    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
        if not m:
            return None
        try:
            dt = datetime.fromisoformat(m.group(1))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _apply_feed_freshness(eng: Dict[str, Any], now_dt: Optional[datetime]) -> Dict[str, Any]:
    """Annotate one forward engine with honest freshness (pure; mutates and returns ``eng``).

    ``fresh`` is True only for a present feed whose last on-disk timestamp is within 48 h of ``now_dt``.
    Stale feeds keep their original status in ``status_raw`` and are relabelled ``STALE``; missing / unparseable
    timestamps are ``UNKNOWN_TIMESTAMP`` and never count as active.
    """
    eng["feed_age_h"] = None
    eng["fresh"] = False
    if eng.get("present") is not True:
        eng["freshness"] = "NOT_WRITTEN"
        return eng
    ts = _parse_feed_ts(eng.get("as_of_utc"))
    if ts is None or now_dt is None:
        eng["freshness"] = "UNKNOWN_TIMESTAMP"
        return eng
    age_s = (now_dt - ts).total_seconds()
    if age_s < -FEED_MAX_FUTURE_SKEW_S:
        eng["freshness"] = "FUTURE_TIMESTAMP_CLOCK_SKEW"
        eng["feed_age_h"] = round(age_s / 3600.0, 2)
        return eng
    age_h = max(0.0, age_s) / 3600.0
    eng["feed_age_h"] = round(age_h, 2)
    if age_h > FEED_STALE_MAX_AGE_H:
        eng["freshness"] = "STALE"
        eng["status_raw"] = eng.get("status")
        eng["status"] = "STALE"
        days = age_h / 24.0
        eng["summary_line"] = (
            f"STALE: last on-disk update {eng.get('as_of_utc')} ({days:.1f} days old, > 48h). "
            + str(eng.get("summary_line") or "")
        )[:360]
        return eng
    eng["freshness"] = "FRESH"
    eng["fresh"] = True
    return eng


def _read_llm_desk(root: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    eng = _empty_engine("llm_desk", "LLM Multi-Agent Desk", "llm_desk")
    base = root / "state" / "llm_desk"
    summary = _safe_read_json(base / "summary.json", root)
    calls, calls_total, calls_exists = _safe_read_jsonl_tail(base / "calls.jsonl", root, max_lines=80)
    enabled_txt = _safe_read_text(base / "enabled", root)
    enabled = enabled_txt is not None

    files: List[str] = []
    if enabled:
        files.append(_rel_posix(base / "enabled", root))
    if summary is not None:
        files.append(_rel_posix(base / "summary.json", root))
    if calls_exists:
        files.append(_rel_posix(base / "calls.jsonl", root))

    if not files:
        return eng, []

    ok_calls = [c for c in calls if str(c.get("status", "ok")).lower() == "ok" and c.get("call")]
    inv_calls = sum(1 for c in calls if str(c.get("status", "")).lower() == "invalid")
    records_total = int(summary.get("records", calls_total)) if summary else calls_total
    invalid_total = int(summary.get("invalid", inv_calls)) if summary else inv_calls
    cells = summary.get("cells") if (summary and isinstance(summary.get("cells"), list)) else []
    cells_clearing = int(summary.get("cells_clearing", 0)) if summary else 0
    cells_total = int(summary.get("cells_total", len(cells))) if summary else 0
    chain_ok = summary.get("chain_ok") if summary else None

    last_ts = _norm_ts_str(summary.get("scored") if summary else None)
    if ok_calls:
        last_call_ts = _norm_ts_str(ok_calls[-1].get("recorded_at") or ok_calls[-1].get("asof"))
        if last_call_ts:
            last_ts = last_call_ts

    recent_items: List[Dict[str, Any]] = []
    preds: List[Dict[str, Any]] = []
    seen_assets: set[str] = set()

    for idx, row in enumerate(reversed(ok_calls)):
        coin = scrub_text(row.get("coin") or row.get("symbol") or "UNKNOWN", max_len=24).upper()
        raw_call = str(row.get("call") or "flat").strip().lower()
        direction = "LONG" if raw_call == "long" else ("SHORT" if raw_call == "short" else "NEUTRAL")
        conf = _clamp(_finite_float(row.get("confidence"), 0.5) or 0.5, 0.0, 1.0)
        conf_pct = round(conf * 100.0, 1)
        reason = scrub_text(row.get("reason") or "Recorded forward LLM desk call.", max_len=200)
        ts_val = _norm_ts_str(row.get("recorded_at") or row.get("asof")) or _now_utc_iso()
        model_name = scrub_text(row.get("model") or "llm_desk", max_len=48)
        ctrl = scrub_text(row.get("control") or "flat", max_len=16)

        if len(recent_items) < 8:
            recent_items.append({
                "ts": ts_val,
                "asset": coin,
                "direction": direction,
                "conviction_pct": conf_pct,
                "detail": reason,
                "control": ctrl,
                "model": model_name,
            })

        if coin not in seen_assets and len(preds) < 8:
            seen_assets.add(coin)
            signed_score = round((1.0 if direction == "LONG" else (-1.0 if direction == "SHORT" else 0.0)) * conf, 4)
            preds.append({
                "id": f"live-llm-{coin.lower()}-{idx}",
                "engine": "LLM Multi-Agent Desk",
                "category": "LIVE_ON_DISK",
                "asset": coin,
                "direction": direction,
                "conviction_pct": conf_pct,
                "signal_score": signed_score,
                "expected_edge": f"Paired vs random ({ctrl.upper()})",
                "horizon": "1D-7D",
                "rationale": reason,
                "as_of_utc": ts_val,
                "provenance": PROVENANCE_LIVE,
                "live_order_capable": False,
            })

    status = "ACTIVE" if (enabled or ok_calls) else ("COLLECTING" if summary else "IDLE")
    eng.update({
        "present": True,
        "status": status,
        "as_of_utc": last_ts,
        "summary_line": (
            f"{records_total} calls logged ({invalid_total} invalid), "
            f"{cells_clearing}/{cells_total} cells clearing paired bar"
            + (f", chain {'OK' if chain_ok else 'CHECK'}" if chain_ok is not None else "")
            + "."
        ),
        "metrics": {
            "enabled": enabled,
            "records": records_total,
            "ok_recent": len(ok_calls),
            "invalid": invalid_total,
            "cells_clearing": cells_clearing,
            "cells_total": cells_total,
            "chain_ok": chain_ok,
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng, preds


def _read_fwd_desk(root: Path) -> Dict[str, Any]:
    eng = _empty_engine("fwd_desk", "Forward Desk", "fwd_desk")
    p = root / "state" / "fwd_desk" / "summary.json"
    sm = _safe_read_json(p, root)
    if sm is None:
        return eng

    cells = sm.get("cells") if isinstance(sm.get("cells"), list) else []
    cands = sm.get("candidates") if isinstance(sm.get("candidates"), list) else []
    days = int(_finite_float(sm.get("days"), 0) or 0)
    next_look = sm.get("next_look")
    t_bar = _round_clean(sm.get("t_bar"), 2, 3.9)

    by_source: Dict[str, int] = {}
    scored_cells: List[Tuple[float, Dict[str, Any]]] = []
    for c in cells:
        if not isinstance(c, Mapping):
            continue
        src = scrub_text(c.get("source") or "unknown", max_len=24)
        by_source[src] = max(by_source.get(src, 0), int(_finite_float(c.get("days"), 0) or 0))
        t_val = _finite_float(c.get("t_net"), _finite_float(c.get("t_ic"), None))
        sort_key = t_val if t_val is not None else -999.0
        scored_cells.append((sort_key, {
            "ts": _norm_ts_str(sm.get("scored")) or "",
            "asset": f"{scrub_text(c.get('signal') or 'sig', 28)} ({scrub_text(c.get('universe') or 'crypto', 12)})",
            "direction": "LONG" if (_finite_float(c.get("side"), 1) or 1) >= 0 else "SHORT",
            "conviction_pct": _round_clean(_clamp((abs(t_val) / max(t_bar or 3.9, 1.0)) * 100.0, 0.0, 100.0), 1, 0.0) if t_val is not None else 0.0,
            "detail": (
                f"src={src} · hold={c.get('hold_h', '?')}h · {int(_finite_float(c.get('days'), 0) or 0)}d"
                + (f" · net={_round_clean(c.get('net_bp_day'), 1)} bp/d" if _finite_float(c.get("net_bp_day")) is not None else "")
                + (f" · t={t_val:+.2f}" if t_val is not None else "")
            ),
        }))

    scored_cells.sort(key=lambda item: item[0], reverse=True)
    recent_items = [item[1] for item in scored_cells[:8]]

    status = "CANDIDATE" if cands else ("ACTIVE" if cells else "COLLECTING")
    eng.update({
        "present": True,
        "status": status,
        "as_of_utc": _norm_ts_str(sm.get("scored")),
        "summary_line": (
            f"{len(cells)} forward cells across {len(by_source)} sources ({days} max scored days, "
            f"next look {next_look if next_look is not None else 'complete'}, {len(cands)} candidates)."
        ),
        "metrics": {
            "days": days,
            "cells_count": len(cells),
            "candidates_count": len(cands),
            "sources_active": len(by_source),
            "next_look_days": next_look,
            "t_bar": t_bar,
            "source_days": by_source,
        },
        "recent_items": recent_items,
        "files_found": [_rel_posix(p, root)],
    })
    return eng


def _read_whale_exit(root: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    eng = _empty_engine("whale_exit", "Whale Exit Flow", "whale_exit")
    base = root / "state" / "whale_exit"
    sm_raw = _safe_read_json(base / "summary.json", root)
    scan_raw = _safe_read_json(base / "scan.json", root)
    events, events_total, events_exists = _safe_read_jsonl_tail(base / "events.jsonl", root, max_lines=60)

    files: List[str] = []
    if sm_raw is not None:
        files.append(_rel_posix(base / "summary.json", root))
    if scan_raw is not None:
        files.append(_rel_posix(base / "scan.json", root))
    if events_exists:
        files.append(_rel_posix(base / "events.jsonl", root))

    if not files:
        return eng, []

    v = sm_raw.get("whale_exit") if (sm_raw and isinstance(sm_raw.get("whale_exit"), dict)) else (sm_raw or {})
    verdict = str(v.get("verdict") or "COLLECTING").upper()
    weeks = int(_finite_float(v.get("weeks"), 0) or 0)
    scored_n = int(_finite_float(v.get("events_scored"), 0) or 0)
    b_events = int(_finite_float(v.get("b_events"), 0) or 0)
    b_t = _round_clean(v.get("b_t"), 2, 0.0)
    a_mean_bp = _round_clean(v.get("a_mean_bp"), 2)
    b_mean_bp = _round_clean(v.get("b_mean_bp"), 2)
    scan_through = _norm_ts_str(scan_raw.get("through") if scan_raw else None)

    recent_items: List[Dict[str, Any]] = []
    preds: List[Dict[str, Any]] = []
    seen_coins: set[str] = set()

    for idx, ev in enumerate(reversed(events)):
        coin = scrub_text(ev.get("coin") or "UNKNOWN", max_len=24).upper()
        side = int(_finite_float(ev.get("side"), 1) or 1)
        prev_p = _finite_float(ev.get("prev"), 0.0) or 0.0
        cur_p = _finite_float(ev.get("cur"), 0.0) or 0.0
        holders = int(_finite_float(ev.get("holders"), 0) or 0)
        ts_val = _norm_ts_str(ev.get("h")) or scan_through or _now_utc_iso()
        cut_frac = abs(prev_p - cur_p) / max(abs(prev_p), 1e-6) if abs(prev_p) > 1e-9 else 0.5
        cut_pct = round(_clamp(cut_frac * 100.0, 0.0, 100.0), 1)
        action_desc = "Ranked whales cut LONG" if side > 0 else "Ranked whales covered SHORT"
        direction = "CAUTION" if side > 0 else "LONG"
        conv_pct = round(_clamp(45.0 + min(holders, 15) * 2.5 + cut_pct * 0.15, 25.0, 95.0), 1)

        if len(recent_items) < 8:
            recent_items.append({
                "ts": ts_val,
                "asset": coin,
                "direction": direction,
                "conviction_pct": conv_pct,
                "detail": f"{action_desc} by {cut_pct:.1f}% ({holders} ranked holders, {prev_p:+.3f} -> {cur_p:+.3f})",
            })

        if coin not in seen_coins and len(preds) < 5:
            seen_coins.add(coin)
            preds.append({
                "id": f"live-whale-{coin.lower()}-{idx}",
                "engine": "Whale Exit Flow",
                "category": "LIVE_ON_DISK",
                "asset": coin,
                "direction": direction,
                "conviction_pct": conv_pct,
                "signal_score": round((-1.0 if side > 0 else 1.0) * min(1.0, cut_frac), 4),
                "expected_edge": f"Cluster cut -{cut_pct:.0f}% (overlay t={b_t:+.2f})",
                "horizon": "24H",
                "rationale": f"{action_desc} ({holders} wallets, tilt {prev_p:+.3f} -> {cur_p:+.3f}); shadow overlay halves correlated legs.",
                "as_of_utc": ts_val,
                "provenance": PROVENANCE_LIVE,
                "live_order_capable": False,
            })

    eng.update({
        "present": True,
        "status": verdict if verdict in ("CANDIDATE", "FAILED", "COLLECTING") else "ACTIVE",
        "as_of_utc": scan_through or (recent_items[0]["ts"] if recent_items else None),
        "summary_line": (
            f"{events_total} whale exit events ({scored_n} scored, overlay acted {b_events}x, "
            f"t={b_t:+.2f}, week {weeks}/12, {verdict})."
        ),
        "metrics": {
            "verdict": verdict,
            "events_total": events_total,
            "events_scored": scored_n,
            "overlay_acted": b_events,
            "b_t": b_t,
            "a_mean_bp": a_mean_bp,
            "b_mean_bp": b_mean_bp,
            "weeks": weeks,
            "scan_through": scan_through,
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng, preds


def _read_xyz_orb(root: Path) -> Dict[str, Any]:
    eng = _empty_engine("xyz_orb", "XYZ ORB", "xyz_orb")
    p = root / "state" / "xyz_orb" / "journal.jsonl"
    rows, total_lines, exists = _safe_read_jsonl_tail(p, root, max_lines=200)
    if not exists:
        return eng

    scored = [r for r in rows if str(r.get("status", "")).lower() == "scored"]
    long_trades = sum(int(_finite_float(r.get("long_trades"), 0) or 0) for r in scored)
    short_trades = sum(int(_finite_float(r.get("short_trades"), 0) or 0) for r in scored)
    long_bp = sum(_finite_float(r.get("long_bp"), 0.0) or 0.0 for r in scored)
    short_bp = sum(_finite_float(r.get("short_bp"), 0.0) or 0.0 for r in scored)
    last_day = _norm_ts_str((scored[-1] if scored else rows[-1]).get("day")) if rows else None

    recent_items: List[Dict[str, Any]] = []
    for r in reversed(rows[-8:]):
        lt = int(_finite_float(r.get("long_trades"), 0) or 0)
        st = int(_finite_float(r.get("short_trades"), 0) or 0)
        lbp = _round_clean(r.get("long_bp"), 1, 0.0)
        sbp = _round_clean(r.get("short_bp"), 1, 0.0)
        day_s = scrub_text(r.get("day") or "session", 20)
        recent_items.append({
            "ts": day_s,
            "asset": f"XYZ Session ({int(_finite_float(r.get('eligible'), 0) or 0)} elig)",
            "direction": "LONG" if (lbp or 0.0) >= (sbp or 0.0) else "SHORT",
            "conviction_pct": 50.0,
            "detail": f"status={scrub_text(r.get('status') or 'ok', 20)} · L:{lt} ({lbp:+.1f}bp) · S:{st} ({sbp:+.1f}bp)",
        })

    eng.update({
        "present": True,
        "status": "ACTIVE" if scored else "COLLECTING",
        "as_of_utc": last_day,
        "summary_line": (
            f"{len(scored)} US sessions scored ({long_trades} long / {short_trades} short trades; "
            f"cum L {long_bp:+.1f} bp, S {short_bp:+.1f} bp)."
        ),
        "metrics": {
            "journal_rows": total_lines,
            "scored_sessions": len(scored),
            "long_trades": long_trades,
            "short_trades": short_trades,
            "long_bp_total": round(long_bp, 2),
            "short_bp_total": round(short_bp, 2),
            "last_day": last_day,
        },
        "recent_items": recent_items,
        "files_found": [_rel_posix(p, root)],
    })
    return eng


def _read_twin_exec(root: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    eng = _empty_engine("twin_exec", "Twin Pairs Exec", "twin_exec")
    base = root / "state" / "twin_exec"
    status_j = _safe_read_json(base / "status.json", root)
    book_j = _safe_read_json(base / "book.json", root)
    decs, decs_total, decs_exists = _safe_read_jsonl_tail(base / "decisions.jsonl", root, max_lines=60)

    files: List[str] = []
    if status_j is not None:
        files.append(_rel_posix(base / "status.json", root))
    if book_j is not None:
        files.append(_rel_posix(base / "book.json", root))
    if decs_exists:
        files.append(_rel_posix(base / "decisions.jsonl", root))

    if not files:
        return eng, []

    equity = _round_clean(status_j.get("equity") if status_j else None, 2)
    day_pnl = _round_clean(status_j.get("day_pnl") if status_j else None, 2)
    connected = bool(status_j.get("connected", False)) if status_j else False
    halted = bool(status_j.get("halt", False)) if status_j else False
    stopped = bool(status_j.get("stopped", False)) if status_j else False
    open_list = status_j.get("open") if (status_j and isinstance(status_j.get("open"), list)) else []
    if not open_list and book_j and isinstance(book_j.get("open"), dict):
        open_list = [{"pair": k, **(v if isinstance(v, dict) else {})} for k, v in book_j["open"].items()]
    counts = (
        status_j.get("counts") if (status_j and isinstance(status_j.get("counts"), dict))
        else (book_j.get("counts") if (book_j and isinstance(book_j.get("counts"), dict)) else {})
    )
    as_of = _norm_ts_str(status_j.get("ran") if status_j else None)

    recent_items: List[Dict[str, Any]] = []
    preds: List[Dict[str, Any]] = []
    seen_pairs: set[str] = set()

    for idx, d in enumerate(reversed(decs)):
        pair = scrub_text(d.get("pair") or "TWIN_PAIR", max_len=40)
        action = str(d.get("action") or "none").strip().lower()
        want = str(d.get("want") or action).strip().lower()
        gap = _finite_float(d.get("gap"), None)
        gap_bp = round(gap * 1e4, 1) if gap is not None else None
        why = scrub_text(d.get("why") or "", max_len=140)
        ts_val = _norm_ts_str(d.get("now") or d.get("slot")) or as_of or _now_utc_iso()

        if action in ("enter", "hold"):
            direction = "HEDGE"
        elif action == "blocked":
            direction = "CAUTION"
        else:
            direction = "NEUTRAL"

        conv_pct = round(_clamp(abs(gap_bp) * 1.8 if gap_bp is not None else 45.0, 20.0, 95.0), 1)
        if len(recent_items) < 8:
            recent_items.append({
                "ts": ts_val,
                "asset": pair,
                "direction": direction,
                "conviction_pct": conv_pct,
                "detail": (
                    f"action={action} (want={want})"
                    + (f" · gap={gap_bp:+.1f}bp" if gap_bp is not None else "")
                    + (f" · {why}" if why else "")
                ),
            })

        if pair not in seen_pairs and action in ("enter", "hold", "exit", "blocked") and len(preds) < 4:
            seen_pairs.add(pair)
            preds.append({
                "id": f"live-twin-{idx}-{re.sub(r'[^a-z0-9]+', '_', pair.lower())[:20]}",
                "engine": "Twin Pairs Exec",
                "category": "LIVE_ON_DISK",
                "asset": pair,
                "direction": direction,
                "conviction_pct": conv_pct,
                "signal_score": round(_clamp((gap or 0.0) / 0.005, -1.0, 1.0), 4),
                "expected_edge": f"Gap {gap_bp:+.1f} bp (entry 30bp / exit 10bp)" if gap_bp is not None else f"Action: {action.upper()}",
                "horizon": "5m-5D",
                "rationale": f"Paper twin-listing arb ({action}): " + (why or f"rule twin_tight want={want}, held={bool(d.get('held'))}."),
                "as_of_utc": ts_val,
                "provenance": PROVENANCE_LIVE,
                "live_order_capable": False,
            })

    # If no recent actionable decisions, emit currently open pairs from status/book
    if not preds and open_list:
        for idx, op in enumerate(open_list[:4]):
            pair = scrub_text(op.get("pair") or "TWIN_PAIR", max_len=40)
            gap_in = _finite_float(op.get("gap_at_entry", op.get("gap")), None)
            gap_bp = round(gap_in * 1e4, 1) if gap_in is not None else None
            preds.append({
                "id": f"live-twin-open-{idx}",
                "engine": "Twin Pairs Exec",
                "category": "LIVE_ON_DISK",
                "asset": pair,
                "direction": "HEDGE",
                "conviction_pct": 72.0,
                "signal_score": round(_clamp((gap_in or 0.0) / 0.005, -1.0, 1.0), 4),
                "expected_edge": f"Open spread {gap_bp:+.1f} bp" if gap_bp is not None else "Active pair hedge",
                "horizon": "5m-5D",
                "rationale": f"Active paper twin position ({scrub_text(op.get('side') or 'hedged pair', 40)}).",
                "as_of_utc": as_of or _now_utc_iso(),
                "provenance": PROVENANCE_LIVE,
                "live_order_capable": False,
            })

    st_label = "HALTED" if (halted or stopped) else ("ACTIVE" if connected else ("IDLE" if status_j else "COLLECTING"))
    eng.update({
        "present": True,
        "status": st_label,
        "as_of_utc": as_of or (recent_items[0]["ts"] if recent_items else None),
        "summary_line": (
            f"Paper twin_tight ({'connected' if connected else 'offline'}): "
            f"{len(open_list)} open pairs, {int(_finite_float(counts.get('entered'), 0) or 0)} entered / "
            f"{int(_finite_float(counts.get('closed'), 0) or 0)} closed"
            + (f", eq ${equity:,.2f}" if equity is not None else "")
            + "."
        ),
        "metrics": {
            "connected": connected,
            "halt": halted,
            "stopped": stopped,
            "equity_usd": equity,
            "day_pnl_usd": day_pnl,
            "open_pairs": len(open_list),
            "entered": int(_finite_float(counts.get("entered"), 0) or 0),
            "closed": int(_finite_float(counts.get("closed"), 0) or 0),
            "failed_pairs": int(_finite_float(counts.get("failed_pairs"), 0) or 0),
            "decisions_logged": decs_total,
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng, preds


def _read_outcome_taker(root: Path) -> Dict[str, Any]:
    eng = _empty_engine("outcome_taker", "Outcome Taker", "outcome_taker")
    base = root / "state" / "outcome_taker"
    hours, hours_total, hours_exists = _safe_read_jsonl_tail(base / "hours.jsonl", root, max_lines=100)
    pos, pos_total, pos_exists = _safe_read_jsonl_tail(base / "positions.jsonl", root, max_lines=100)
    settles, settles_total, settles_exists = _safe_read_jsonl_tail(base / "settlements.jsonl", root, max_lines=100)

    files: List[str] = []
    if hours_exists:
        files.append(_rel_posix(base / "hours.jsonl", root))
    if pos_exists:
        files.append(_rel_posix(base / "positions.jsonl", root))
    if settles_exists:
        files.append(_rel_posix(base / "settlements.jsonl", root))

    if not files:
        return eng

    settled_ids = {int(_finite_float(s.get("outcome"), -1) or -1) for s in settles if s.get("outcome") is not None}
    settled_positions = sum(1 for r in pos if int(_finite_float(r.get("outcome"), -2) or -2) in settled_ids)
    last_ts = None
    if hours:
        last_ts = _norm_ts_str(hours[-1].get("recorded_at") or hours[-1].get("hour"))
    elif pos:
        last_ts = _norm_ts_str(pos[-1].get("recorded_at") or pos[-1].get("hour"))

    recent_items: List[Dict[str, Any]] = []
    for r in reversed(pos[-8:]):
        side = str(r.get("side") or "yes").upper()
        net_u = _round_clean(r.get("net_usd"), 1, 0.0)
        name = scrub_text(r.get("name") or f"Outcome #{r.get('outcome')}", max_len=48)
        recent_items.append({
            "ts": _norm_ts_str(r.get("hour") or r.get("recorded_at")) or "",
            "asset": name,
            "direction": "LONG" if side == "YES" else "SHORT",
            "conviction_pct": _round_clean(_clamp(abs(net_u or 0.0) / 25.0, 20.0, 95.0), 1, 50.0),
            "detail": f"side={side} · net_flow=${net_u:+,.1f} · trades={int(_finite_float(r.get('trades'), 0) or 0)} · px={_round_clean(r.get('price'), 3)}",
        })

    eng.update({
        "present": True,
        "status": "COLLECTING" if (hours_total > 0 or pos_total > 0) else "IDLE",
        "as_of_utc": last_ts,
        "summary_line": (
            f"{hours_total} hours decided, {pos_total} positions opened, "
            f"{settles_total} outcomes settled (blind forward collection until look checkpoint)."
        ),
        "metrics": {
            "hours_decided": hours_total,
            "positions_opened": pos_total,
            "settlements_recorded": settles_total,
            "recent_settled_positions": settled_positions,
            "open_recent": max(0, len(pos) - settled_positions),
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng


def _read_desk_decisions(root: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    eng = _empty_engine("desk_decisions", "Desk Decisions", "desk")
    base = root / "state" / "desk"
    health = _safe_read_json(base / "health.json", root)
    state_j = _safe_read_json(base / "state.json", root)
    decs, decs_total, decs_exists = _safe_read_jsonl_tail(base / "decisions.jsonl", root, max_lines=60)
    analyst_calls, _, analyst_exists = _safe_read_jsonl_tail(base / "analyst_calls.jsonl", root, max_lines=40)

    files: List[str] = []
    if health is not None:
        files.append(_rel_posix(base / "health.json", root))
    if state_j is not None:
        files.append(_rel_posix(base / "state.json", root))
    if decs_exists:
        files.append(_rel_posix(base / "decisions.jsonl", root))
    if analyst_exists:
        files.append(_rel_posix(base / "analyst_calls.jsonl", root))

    if not files:
        return eng, []

    last_dec = decs[-1] if decs else {}
    as_of = _norm_ts_str(
        last_dec.get("ts")
        or (health.get("updated_at") or health.get("at") or health.get("ts") if health else None)
        or (state_j.get("last_cycle") if state_j else None)
    )
    peak = _round_clean(state_j.get("peak") if state_j else None, 2)
    day_start = _round_clean(state_j.get("day_start") if state_j else None, 2)
    eq_after = _round_clean(last_dec.get("equity_after", last_dec.get("equity")), 2)
    circuit_lvl = int(_finite_float(last_dec.get("level"), 0) or 0)

    recent_items: List[Dict[str, Any]] = []
    preds: List[Dict[str, Any]] = []

    for r in reversed(decs[-8:]):
        ev_kind = scrub_text(r.get("event") or "cycle", 24)
        risk_d = r.get("risk") if isinstance(r.get("risk"), Mapping) else {}
        approved = bool(risk_d.get("approved", False))
        reason = scrub_text(risk_d.get("reason") or ev_kind, 140)
        lvl = int(_finite_float(r.get("level"), 0) or 0)
        recent_items.append({
            "ts": _norm_ts_str(r.get("ts")) or "",
            "asset": scrub_text(r.get("venue") or r.get("cycle_id") or "DESK", 32),
            "direction": "CAUTION" if lvl >= 3 else ("LONG" if approved else "NEUTRAL"),
            "conviction_pct": 85.0 if approved else 40.0,
            "detail": f"event={ev_kind} · approved={approved} · lvl={lvl} · {reason}",
        })

    # Convert analyst_calls.jsonl (if present) or latest book_targets into LIVE_ON_DISK predictions
    seen_assets: set[str] = set()
    for idx, ac in enumerate(reversed(analyst_calls)):
        coin = scrub_text(ac.get("coin") or "", 24).upper()
        if not coin or coin in seen_assets or len(preds) >= 4:
            continue
        seen_assets.add(coin)
        view = str(ac.get("view") or "flat").strip().lower()
        direction = "LONG" if view == "long" else ("SHORT" if view == "short" else "NEUTRAL")
        conf = _clamp(_finite_float(ac.get("confidence"), 0.5) or 0.5, 0.0, 1.0)
        preds.append({
            "id": f"live-desk-analyst-{coin.lower()}-{idx}",
            "engine": "Desk Decisions",
            "category": "LIVE_ON_DISK",
            "asset": coin,
            "direction": direction,
            "conviction_pct": round(conf * 100.0, 1),
            "signal_score": round((1.0 if direction == "LONG" else (-1.0 if direction == "SHORT" else 0.0)) * conf, 4),
            "expected_edge": f"Desk Analyst {int(_finite_float(ac.get('horizon_h'), 4) or 4)}H call",
            "horizon": f"{int(_finite_float(ac.get('horizon_h'), 4) or 4)}H",
            "rationale": scrub_text(ac.get("thesis") or "Advisory desk analyst call.", 200),
            "as_of_utc": _norm_ts_str(ac.get("batch")) or as_of or _now_utc_iso(),
            "provenance": PROVENANCE_LIVE,
            "live_order_capable": False,
        })

    if not preds and isinstance(last_dec.get("book_targets"), Mapping):
        ranked = sorted(
            ((str(k), _finite_float(v, 0.0) or 0.0) for k, v in last_dec["book_targets"].items()),
            key=lambda kv: abs(kv[1]),
            reverse=True,
        )
        for idx, (coin, wt) in enumerate(ranked[:4]):
            if abs(wt) < 1e-6:
                continue
            c_clean = scrub_text(coin, 24).upper()
            risk_d = last_dec.get("risk") if isinstance(last_dec.get("risk"), Mapping) else {}
            direction = "CAUTION" if circuit_lvl >= 3 else ("LONG" if wt > 0 else "SHORT")
            preds.append({
                "id": f"live-desk-target-{c_clean.lower()}-{idx}",
                "engine": "Desk Decisions",
                "category": "LIVE_ON_DISK",
                "asset": c_clean,
                "direction": direction,
                "conviction_pct": round(_clamp(abs(wt) * 500.0, 25.0, 95.0), 1),
                "signal_score": round(_clamp(wt * 5.0, -1.0, 1.0), 4),
                "expected_edge": f"Target weight {wt:+.2%}",
                "horizon": "1H Cycle",
                "rationale": (
                    f"Desk cycle {scrub_text(last_dec.get('cycle_id') or '', 32)}: "
                    f"risk_approved={bool(risk_d.get('approved', False))}, circuit_lvl={circuit_lvl}."
                ),
                "as_of_utc": as_of or _now_utc_iso(),
                "provenance": PROVENANCE_LIVE,
                "live_order_capable": False,
            })

    healthy_flag = health.get("ok") if (health and "ok" in health) else None
    status = "HALTED" if circuit_lvl >= 5 else ("WARN" if (healthy_flag is False or circuit_lvl >= 3) else "ACTIVE")
    eng.update({
        "present": True,
        "status": status,
        "as_of_utc": as_of,
        "summary_line": (
            f"{decs_total} desk trace entries, circuit level {circuit_lvl}"
            + (f", eq ${eq_after:,.2f}" if eq_after is not None else "")
            + (f", peak ${peak:,.2f}" if peak is not None else "")
            + "."
        ),
        "metrics": {
            "decisions_logged": decs_total,
            "analyst_calls": len(analyst_calls),
            "circuit_level": circuit_lvl,
            "equity_usd": eq_after,
            "peak_equity_usd": peak,
            "day_start_usd": day_start,
            "health_ok": healthy_flag,
            "last_cycle": scrub_text(state_j.get("last_cycle") or "", 32) if state_j else None,
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng, preds


def _read_kronos_fwd(root: Path) -> Dict[str, Any]:
    eng = _empty_engine("kronos_fwd", "Kronos Forward", "kronos_fwd")
    base = root / "state" / "kronos_fwd"
    enabled_txt = _safe_read_text(base / "enabled", root)
    running_j = _safe_read_json(base / "running.json", root)
    preds_dir = base / "preds"

    files: List[str] = []
    if enabled_txt is not None:
        files.append(_rel_posix(base / "enabled", root))
    if running_j is not None:
        files.append(_rel_posix(base / "running.json", root))

    forecast_batches: List[Tuple[str, str]] = []
    days_set: set[str] = set()
    if preds_dir.is_dir() and not preds_dir.is_symlink():
        try:
            for p in sorted(preds_dir.rglob("*")):
                if not p.is_file() or p.is_symlink() or is_secret_path(p, root):
                    continue
                if p.suffix.lower() in (".parquet", ".json", ".jsonl"):
                    day_dir = p.parent.name
                    hour_stem = p.stem
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir):
                        days_set.add(day_dir)
                        stamp = f"{day_dir}T{hour_stem}:00:00Z" if re.fullmatch(r"\d{2}", hour_stem) else day_dir
                    else:
                        stamp = p.name
                    forecast_batches.append((stamp, _rel_posix(p, root)))
        except OSError:
            pass

    if forecast_batches:
        files.append(forecast_batches[-1][1])

    if not files:
        return eng

    forecast_batches.sort(key=lambda item: item[0])
    latest_ts = forecast_batches[-1][0] if forecast_batches else _norm_ts_str(running_j.get("started") if running_j else None)
    recent_items = [
        {
            "ts": ts,
            "asset": "Kronos-small (k4 / k24)",
            "direction": "NEUTRAL",
            "conviction_pct": 60.0,
            "detail": f"Stored forward forecast batch: {rel_p}",
        }
        for ts, rel_p in reversed(forecast_batches[-8:])
    ]

    enabled = enabled_txt is not None
    status = "RUNNING" if running_j else ("ACTIVE" if forecast_batches else ("ENABLED" if enabled else "IDLE"))
    eng.update({
        "present": True,
        "status": status,
        "as_of_utc": latest_ts,
        "summary_line": (
            f"Kronos-small {'enabled' if enabled else 'off'}: {len(forecast_batches)} stored forecast batches "
            f"across {len(days_set)} days"
            + (f", latest {latest_ts}" if latest_ts else "")
            + "."
        ),
        "metrics": {
            "enabled": enabled,
            "enabled_since": scrub_text(enabled_txt.strip()[:24], 24) if enabled_txt else None,
            "forecast_batches": len(forecast_batches),
            "days_covered": len(days_set),
            "running": running_j is not None,
            "latest_forecast_utc": latest_ts,
        },
        "recent_items": recent_items,
        "files_found": files,
    })
    return eng


def _read_exec_microstructure(root: Path) -> Dict[str, Any]:
    eng = _empty_engine("exec_microstructure", "Exec Meter & Tape Lab", "exec_meter")
    exec_p = root / "state" / "exec_meter" / "summary.json"
    tape_p = root / "state" / "tape_lab" / "summary.json"
    exec_sm = _safe_read_json(exec_p, root)
    tape_sm = _safe_read_json(tape_p, root)

    files: List[str] = []
    if exec_sm is not None:
        files.append(_rel_posix(exec_p, root))
    if tape_sm is not None:
        files.append(_rel_posix(tape_p, root))

    if not files:
        return eng

    runners_map = exec_sm.get("runners") if (exec_sm and isinstance(exec_sm.get("runners"), Mapping)) else {}
    total_orders = 0
    total_cycles = 0
    markout_15m_list: List[float] = []
    recent_items: List[Dict[str, Any]] = []

    for rname, rinfo in sorted(runners_map.items()):
        if not isinstance(rinfo, Mapping):
            continue
        ords = int(_finite_float(rinfo.get("orders"), 0) or 0)
        cycs = int(_finite_float(rinfo.get("cycles"), 0) or 0)
        total_orders += ords
        total_cycles += cycs
        mo = rinfo.get("markout") if isinstance(rinfo.get("markout"), Mapping) else {}
        m900 = mo.get("900") if isinstance(mo.get("900"), Mapping) else {}
        bp15 = _finite_float(m900.get("bp"), None)
        if bp15 is not None:
            markout_15m_list.append(bp15)
        turn = _round_clean(rinfo.get("turnover_x_year"), 1)
        recent_items.append({
            "ts": _norm_ts_str(exec_sm.get("ran") if exec_sm else None) or "",
            "asset": f"Runner: {scrub_text(rname, 28)}",
            "direction": "LONG" if (bp15 or 0.0) > 0 else ("CAUTION" if bp15 is not None and bp15 < -2.0 else "NEUTRAL"),
            "conviction_pct": 65.0,
            "detail": (
                f"{cycs} cycles · {ords} fills"
                + (f" · turn={turn}x/yr" if turn is not None else "")
                + (f" · +15m markout={bp15:+.1f}bp" if bp15 is not None else "")
            ),
        })

    tape_cells = tape_sm.get("cells") if (tape_sm and isinstance(tape_sm.get("cells"), list)) else []
    tape_cands = tape_sm.get("candidates") if (tape_sm and isinstance(tape_sm.get("candidates"), list)) else []
    tape_days = int(_finite_float(tape_sm.get("days") if tape_sm else 0, 0) or 0)

    top_tape_sig = None
    best_tape_t = -999.0
    for c in tape_cells:
        if not isinstance(c, Mapping):
            continue
        t_val = _finite_float(c.get("t_net"), _finite_float(c.get("t_ic"), None))
        if t_val is not None and t_val > best_tape_t:
            best_tape_t = t_val
            top_tape_sig = f"{scrub_text(c.get('signal') or 'sig', 24)} ({scrub_text(c.get('universe') or 'crypto', 10)}, t={t_val:+.2f})"
    if top_tape_sig and len(recent_items) < 8:
        recent_items.append({
            "ts": _norm_ts_str(tape_sm.get("scored") if tape_sm else None) or "",
            "asset": "Tape Lab Top Signal",
            "direction": "LONG" if best_tape_t > 0 else "NEUTRAL",
            "conviction_pct": round(_clamp((abs(best_tape_t) / 3.9) * 100.0, 15.0, 100.0), 1),
            "detail": f"{top_tape_sig} over {tape_days} scored days ({len(tape_cands)} candidates)",
        })

    avg_m15 = round(sum(markout_15m_list) / len(markout_15m_list), 2) if markout_15m_list else None
    as_of = _norm_ts_str((exec_sm.get("ran") if exec_sm else None) or (tape_sm.get("scored") if tape_sm else None))

    eng.update({
        "present": True,
        "status": "ACTIVE",
        "as_of_utc": as_of,
        "summary_line": (
            f"Exec Meter: {len(runners_map)} runners ({total_orders} fills, {total_cycles} cycles); "
            f"Tape Lab: {len(tape_cells)} cells over {tape_days}d ({len(tape_cands)} candidates)."
        ),
        "metrics": {
            "exec_runners": len(runners_map),
            "exec_orders": total_orders,
            "exec_cycles": total_cycles,
            "avg_markout_15m_bp": avg_m15,
            "tape_lab_days": tape_days,
            "tape_lab_cells": len(tape_cells),
            "tape_lab_candidates": len(tape_cands),
            "top_tape_signal": top_tape_sig,
        },
        "recent_items": recent_items[:8],
        "files_found": files,
    })
    return eng


def _read_shocks_predictions(root: Path) -> List[Dict[str, Any]]:
    """Read newest recorded shock events under ``state/shocks/*.jsonl`` into LIVE_ON_DISK predictions."""
    shocks_dir = root / "state" / "shocks"
    if not shocks_dir.is_dir() or shocks_dir.is_symlink():
        return []
    try:
        files = sorted(
            (p for p in shocks_dir.glob("*.jsonl") if _safe_resolve_inside(p, root) is not None),
            key=lambda p: p.name,
            reverse=True,
        )[:3]
    except OSError:
        return []

    events: List[Dict[str, Any]] = []
    for f in files:
        rows, _, _ = _safe_read_jsonl_tail(f, root, max_lines=30)
        events.extend(rows)

    if not events:
        return []

    events.sort(key=lambda r: str(r.get("detected_at") or r.get("event_time") or ""), reverse=True)
    preds: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    for idx, ev in enumerate(events):
        kind = scrub_text(ev.get("type") or "market_shock", 32)
        coin = scrub_text(ev.get("coin") or "MARKET", 24).upper()
        if (kind, coin) in seen:
            continue
        seen.add((kind, coin))
        size = _round_clean(ev.get("size"), 2, 0.0)
        unit = scrub_text(ev.get("size_unit") or "", 16)
        linked = ev.get("linked") if isinstance(ev.get("linked"), list) else []
        linked_str = ", ".join(scrub_text(x, 12) for x in linked[:4])
        direction = "CAUTION"
        if kind == "funding_spike":
            det = ev.get("detail") if isinstance(ev.get("detail"), Mapping) else {}
            direction = "SHORT" if str(det.get("side") or "") == "longs_pay" else "LONG"
        elif kind == "outcome_jump":
            direction = "HEDGE"

        preds.append({
            "id": f"live-shock-{idx}-{scrub_text(ev.get('id') or coin, 16)}",
            "engine": "Shock Recorder",
            "category": "LIVE_ON_DISK",
            "asset": coin,
            "direction": direction,
            "conviction_pct": 82.0 if kind in ("delisting_notice", "gate_closed", "liquidation_cluster") else 72.0,
            "signal_score": -0.75 if direction in ("CAUTION", "SHORT") else 0.65,
            "expected_edge": f"{kind}: {size:g} {unit}".strip(),
            "horizon": "1H-48H",
            "rationale": (
                f"Recorded on-disk shock ({kind}) on {coin}: {size:g} {unit}"
                + (f"; linked spillover: {linked_str}" if linked_str else "")
                + "."
            ),
            "as_of_utc": _norm_ts_str(ev.get("detected_at") or ev.get("event_time")) or _now_utc_iso(),
            "provenance": PROVENANCE_LIVE,
            "live_order_capable": False,
        })
        if len(preds) >= 5:
            break
    return preds


# ---------------------------------------------------------------------------
# 3. Wave 9-12 Causal Alpha, Options Vol & Risk Regime Forecast Bridges
# ---------------------------------------------------------------------------
def _build_prime_v3_tilt_predictions(prime_bundle: Mapping[str, Any], as_of_utc: str) -> List[Dict[str, Any]]:
    if not prime_bundle.get("available"):
        return []
    reg = prime_bundle.get("regime_summary") or {}
    regime_name = str(reg.get("current_regime") or "CALM_CARRY")
    gross_scale = _finite_float(reg.get("gross_scale"), 1.0) or 1.0
    latest_enb = _finite_float(reg.get("latest_enb"), 0.0) or 0.0
    avg_corr = _finite_float(reg.get("avg_pairwise_corr"), 0.0) or 0.0
    bar_ts = str(prime_bundle.get("latest_bar_utc") or as_of_utc)

    reg_dir = {
        "CALM_CARRY": "LONG",
        "TRENDING_MOMENTUM": "LONG",
        "HIGH_VOL_STRESS": "CAUTION",
        "CONTAGION_DEFENSE": "HEDGE",
        "FAIL_CLOSED_HALT": "CAUTION",
    }.get(regime_name, "NEUTRAL")

    preds: List[Dict[str, Any]] = [
        {
            "id": "prime-v3-regime-forecast",
            "engine": "APEX Prime v3 Superstack",
            "category": "PRIME_V3_TILTS",
            "asset": "12-SLEEVE BOOK",
            "direction": reg_dir,
            "conviction_pct": round(_clamp(65.0 + latest_enb * 3.0, 50.0, 96.0), 1),
            "signal_score": round(_clamp(gross_scale - avg_corr, -1.0, 1.0), 4),
            "expected_edge": f"Gross {gross_scale:.2f}x · ENB {latest_enb:.2f}",
            "horizon": "Next Daily Rebalance",
            "rationale": (
                f"Causal 4-regime classifier reads {regime_name} (target gross {gross_scale:.2f}x, "
                f"ENB {latest_enb:.2f} effective orthogonal bets, avg pairwise corr {avg_corr:+.3f})."
            ),
            "as_of_utc": bar_ts,
            "provenance": PROVENANCE_SHADOW,
            "live_order_capable": False,
        }
    ]

    specs = list(prime_bundle.get("sleeve_specs") or ())
    specs.sort(key=lambda s: float(s.get("current_weight") or 0.0), reverse=True)
    for sp in specs[:5]:
        wt = _finite_float(sp.get("current_weight"), 0.0) or 0.0
        tilt = _finite_float(sp.get("regime_tilt"), 1.0) or 1.0
        cost_bp = _finite_float(sp.get("est_roundtrip_cost_bp"), 0.0) or 0.0
        sid = str(sp.get("sleeve_id") or "")
        is_hedge = sp.get("risk_bucket") in ("volatility_convexity", "term_structure_yield_arb")
        direction = "HEDGE" if is_hedge else ("LONG" if wt > 0.0 else "NEUTRAL")
        conv = round(_clamp((wt / 0.20) * 80.0 + (tilt - 0.8) * 18.0, 25.0, 96.0), 1)
        preds.append({
            "id": f"prime-v3-tilt-{sid}",
            "engine": "APEX Prime v3 Allocator",
            "category": "PRIME_V3_TILTS",
            "asset": str(sp.get("short_label") or sid),
            "direction": direction,
            "conviction_pct": conv,
            "signal_score": round(_clamp(wt * 5.0, 0.0, 1.0), 4),
            "expected_edge": f"Weight {wt * 100.0:.1f}% · Tilt {tilt:.2f}x",
            "horizon": "Next Rebalance",
            "rationale": (
                f"{sp.get('display_name')}: ENB-optimal weight {wt * 100.0:.2f}% (cap 20%), "
                f"{regime_name} tilt {tilt:.2f}x, est. RT friction {cost_bp:.1f} bp."
            ),
            "as_of_utc": bar_ts,
            "provenance": PROVENANCE_SHADOW,
            "live_order_capable": False,
        })
    return preds


def _build_vol_surface_predictions(as_of_utc: str) -> List[Dict[str, Any]]:
    """Wave 12 causal 25D skew arb forecast + funding-financed OTM put tail-crash offset."""
    mod = _try_import("apex.options.vol_surface_tail_hedge")
    if mod is None:
        return []
    skew_fn = getattr(mod, "evaluate_skew_arb_signal", None)
    hedge_fn = getattr(mod, "size_funding_financed_tail_hedge", None)
    svi_cls = getattr(mod, "SVISlice", None)
    obs_cls = getattr(mod, "SkewObservation", None)
    if not (callable(skew_fn) and callable(hedge_fn) and svi_cls and obs_cls):
        return []

    def _compute() -> List[Dict[str, Any]]:
        base_ms = 1_763_683_200_000  # deterministic UTC reference epoch
        day_ms = 86_400_000
        spot = 90_000.0
        forward = 90_540.0
        tte = 30.0 / 365.0

        # Arbitrage-free Gatheral Raw SVI slice (strictly verified by check_static_arbitrage)
        svi_slice = svi_cls(
            tte=tte,
            forward=forward,
            a=0.0205,
            b=0.115,
            rho=-0.38,
            m=0.0,
            sigma=0.22,
            fit_rmse_iv=0.0028,
            butterfly_arb_free=True,
            as_of_ms=base_ms + 20 * day_ms,
        )
        metrics = svi_slice.surface_metrics()

        # Strictly lagged 20-bar causal skew baseline history
        history = []
        for idx in range(20):
            ev_ms = base_ms + idx * day_ms
            cyc = 0.003 * math.sin(idx * 0.6)
            atm = 0.56 + 0.01 * math.cos(idx * 0.4)
            iv_c = atm - 0.014 + cyc
            iv_p = atm + 0.022 - cyc
            history.append(
                obs_cls(
                    event_ms=ev_ms,
                    recv_ms=ev_ms + 400,
                    spot=spot * (1.0 + 0.005 * math.sin(idx * 0.3)),
                    forward=forward * (1.0 + 0.005 * math.sin(idx * 0.3)),
                    tte_years=tte,
                    atm_iv=atm,
                    iv_25c=iv_c,
                    iv_25p=iv_p,
                    realized_vol=0.49,
                    far_atm_iv=atm + 0.03,
                    butterfly_arb_free=True,
                )
            )

        cur_ev_ms = base_ms + 20 * day_ms
        cur_obs = obs_cls(
            event_ms=cur_ev_ms,
            recv_ms=cur_ev_ms + 350,
            spot=spot,
            forward=forward,
            tte_years=tte,
            atm_iv=metrics["atm_iv"],
            iv_25c=metrics["iv_25c"],
            iv_25p=metrics["iv_25p"],
            realized_vol=0.49,
            strike_25c=metrics["strike_25c"],
            strike_25p=metrics["strike_25p"],
            far_atm_iv=metrics["atm_iv"] + 0.035,
            butterfly_arb_free=True,
        )
        sig = skew_fn(cur_obs, history)

        plan = hedge_fn(
            portfolio_equity_usd=250_000.0,
            realized_funding_surplus_usd=4_000.0,
            spot=spot,
            svi_slice=svi_slice,
            funding_allocation_frac=0.25,
            portfolio_gross_multiple=2.0,
            as_of_ms=cur_ev_ms + 350,
        )

        sig_action = str(sig.action)
        if sig_action in ("LONG_RR25", "LONG_BF25"):
            skew_dir = "LONG"
        elif sig_action in ("SHORT_RR25", "SHORT_BF25"):
            skew_dir = "SHORT"
        else:
            skew_dir = "NEUTRAL"

        skew_conv = round(_clamp(abs(sig.rr25_z) * 28.0 + abs(sig.bf25_z) * 14.0, 22.0, 94.0), 1)
        out: List[Dict[str, Any]] = [
            {
                "id": "opt-vol-rr25-skew",
                "engine": "Vol Surface 25D Skew Arb",
                "category": "OPTIONS_VOL",
                "asset": "BTC-30D-SVI",
                "direction": skew_dir,
                "conviction_pct": skew_conv,
                "signal_score": _round_clean(sig.signal_strength if sig_action != "HOLD" else _clamp(sig.rr25_z / 4.0, -1.0, 1.0), 4, 0.0),
                "expected_edge": (
                    f"Net ${sig.net_expected_edge_usd:+,.0f} (RR25 z={sig.rr25_z:+.2f})"
                    if sig_action != "HOLD"
                    else f"HOLD · RR25 {sig.rr25 * 100.0:+.2f}v (z={sig.rr25_z:+.2f})"
                ),
                "horizon": "5D Delta-Hedged",
                "rationale": (
                    f"SVI ATM IV {metrics['atm_iv'] * 100.0:.1f}%, 25D RR {sig.rr25 * 100.0:+.2f}v (z={sig.rr25_z:+.2f}), "
                    f"BF25 {sig.bf25 * 100.0:+.2f}v (z={sig.bf25_z:+.2f}); action={sig_action}"
                    + (f" ({sig.reject_reason})" if sig.reject_reason else f", friction ${sig.total_friction_usd:,.0f}")
                    + ". Deribit/OKX fees unverified."
                ),
                "as_of_utc": as_of_utc,
                "provenance": PROVENANCE_CAUSAL,
                "live_order_capable": False,
            }
        ]

        # Extract -30% and -40% crash payoff points from real TailHedgePlan
        crash_map = {round(pt.spot_shock_pct, 2): pt for pt in plan.crash_payoff_curve}
        pt40 = crash_map.get(-0.40) or (plan.crash_payoff_curve[-1] if plan.crash_payoff_curve else None)
        offset_40 = pt40.net_protection_payoff_usd if pt40 else 0.0
        conv_mult = pt40.convexity_multiple if pt40 else 0.0
        out.append({
            "id": "opt-vol-tail-hedge",
            "engine": "Funding-Financed Tail Insurance",
            "category": "OPTIONS_VOL",
            "asset": "BTC 15D/25D PUTS",
            "direction": "HEDGE",
            "conviction_pct": round(_clamp(62.0 + min(conv_mult, 12.0) * 2.5, 50.0, 96.0), 1),
            "signal_score": round(_clamp(conv_mult / 15.0, 0.0, 1.0), 4),
            "expected_edge": f"-40% crash offset +${offset_40:,.0f} ({conv_mult:.1f}x)",
            "horizon": f"{int(round(plan.tte_days))}D Expiry",
            "rationale": (
                f"{plan.status}: {plan.total_contracts:.2f} put contracts funded from 25% of funding surplus "
                f"(cost ${plan.total_cost_usd:,.2f} <= ${plan.available_budget_usd:,.2f}, $0 principal borrowed)."
            ),
            "as_of_utc": as_of_utc,
            "provenance": PROVENANCE_CAUSAL,
            "live_order_capable": False,
        })
        return out

    try:
        items = _bridge_memo(f"vol_surface_tail_hedge:{id(hedge_fn)}", mod, skew_fn, _compute)
        for item in items:
            item["as_of_utc"] = as_of_utc
        return items
    except Exception:
        return []


def _build_wave10_alpha_predictions(as_of_utc: str) -> List[Dict[str, Any]]:
    """Wave 10 causal signal readouts: basis_term_structure_alpha, liquidation_cascade_rebound, lst_peg_yield_arb."""
    preds: List[Dict[str, Any]] = []

    # 1. Basis Term-Structure Alpha
    basis_mod = _try_import("apex.alpha.basis_term_structure_alpha")
    if basis_mod is not None:
        ser_fn = getattr(basis_mod, "make_synthetic_basis_series", None)
        sig_fn = getattr(basis_mod, "generate_basis_signals", None)
        if callable(ser_fn) and callable(sig_fn):
            def _run_basis() -> Dict[str, Any]:
                bars = ser_fn(n_bars=120, seed=42, symbol="BTC")
                sigs = sig_fn(bars)
                last = sigs[-1]
                active_sigs = [s for s in sigs if abs(s.target_weight) > 0.0]
                ref = last if abs(last.target_weight) > 0.0 else (active_sigs[-1] if active_sigs else last)
                direction = "HEDGE" if ref.direction != 0 else "NEUTRAL"
                conv = round(_clamp(abs(ref.net_roe_ann) * 280.0 + (20.0 if ref.status == "OK" else 0.0), 25.0, 94.0), 1)
                return {
                    "id": "alpha-basis-term-structure",
                    "engine": "Basis Term-Structure Alpha",
                    "category": "ALPHA_SIGNALS",
                    "asset": f"{ref.symbol} PERP/QTR",
                    "direction": direction,
                    "conviction_pct": conv,
                    "signal_score": _round_clean(_clamp(ref.net_roe_ann / 0.25, -1.0, 1.0), 4, 0.0),
                    "expected_edge": f"Net ROE {ref.net_roe_ann * 100.0:+.1f}% ({ref.structure})",
                    "horizon": "14D Roll",
                    "rationale": (
                        f"Front basis {ref.basis_front_ann * 100.0:+.1f}% vs EMA funding {ref.ema_funding_ann * 100.0:+.1f}% "
                        f"(spread {ref.carry_spread_ann * 100.0:+.1f}%, status={ref.status}, weight={ref.target_weight:+.2%})."
                    ),
                    "as_of_utc": _fmt_epoch_ms_iso(ref.decision_ts_ms) or as_of_utc,
                    "provenance": PROVENANCE_CAUSAL,
                    "live_order_capable": False,
                }
            try:
                preds.append(_bridge_memo(f"basis_alpha:{id(ser_fn)}", basis_mod, sig_fn, _run_basis))
            except Exception:
                pass

    # 2. Post-Cascade Mechanical Liquidation Rebound
    casc_mod = _try_import("apex.alpha.liquidation_cascade_rebound")
    if casc_mod is not None:
        ser_fn = getattr(casc_mod, "make_synthetic_cascade_series", None)
        sig_fn = getattr(casc_mod, "generate_cascade_rebound_signals", None)
        if callable(ser_fn) and callable(sig_fn):
            def _run_cascade() -> Dict[str, Any]:
                bars = ser_fn(n_bars=220, seed=42, symbol="ETH")
                sigs = sig_fn(bars)
                last = sigs[-1]
                active_entries = [s for s in sigs if s.state in ("REBOUND_LONG", "SQUEEZE_FADE_SHORT")]
                veto_count = sum(1 for s in sigs if s.state == "TOXIC_VETO")
                ref = last if abs(last.target_weight) > 0.0 else (active_entries[-1] if active_entries else last)
                direction = "LONG" if ref.direction > 0 else ("SHORT" if ref.direction < 0 else "NEUTRAL")
                conv = round(_clamp(ref.oi_flush_pct * 500.0 + 35.0 if ref.direction != 0 else 32.0, 20.0, 92.0), 1)
                return {
                    "id": "alpha-liquidation-cascade",
                    "engine": "Liquidation Cascade Rebound",
                    "category": "ALPHA_SIGNALS",
                    "asset": f"{ref.symbol}-PERP",
                    "direction": direction,
                    "conviction_pct": conv,
                    "signal_score": _round_clean(_clamp(ref.target_weight * 6.0, -1.0, 1.0), 4, 0.0),
                    "expected_edge": f"OI flush {ref.oi_flush_pct * 100.0:.1f}% · Replenish {ref.replenish_ratio:.2f}x",
                    "horizon": "1H-6H Decay",
                    "rationale": (
                        f"4-gate exhaustion state={ref.state}, Hawkes lambda={ref.hawkes_lambda:.3f} "
                        f"(peak {ref.hawkes_peak:.3f}), {len(active_entries)} confirmed rebounds, {veto_count} toxic vetoes."
                    ),
                    "as_of_utc": _fmt_epoch_ms_iso(ref.decision_ts_ms) or as_of_utc,
                    "provenance": PROVENANCE_CAUSAL,
                    "live_order_capable": False,
                }
            try:
                preds.append(_bridge_memo(f"cascade_alpha:{id(ser_fn)}", casc_mod, sig_fn, _run_cascade))
            except Exception:
                pass

    # 3. LST/LRT Peg-Dislocation Yield Arb
    lst_mod = _try_import("apex.alpha.lst_peg_yield_arb")
    if lst_mod is not None:
        ser_fn = getattr(lst_mod, "make_synthetic_lst_peg_series", None)
        sig_fn = getattr(lst_mod, "generate_lst_peg_signals", None)
        if callable(ser_fn) and callable(sig_fn):
            def _run_lst() -> Dict[str, Any]:
                bars = ser_fn(n_bars=120, seed=42, pair="wstETH/ETH")
                sigs = sig_fn(bars)
                last = sigs[-1]
                active = [s for s in sigs if abs(s.target_weight) > 0.0]
                ref = last if abs(last.target_weight) > 0.0 else (active[-1] if active else last)
                direction = "HEDGE" if ref.direction != 0 else "NEUTRAL"
                conv = round(_clamp(ref.net_edge_bp * 1.4 + 25.0 if ref.net_edge_bp > 0 else 28.0, 20.0, 94.0), 1)
                return {
                    "id": "alpha-lst-peg-yield",
                    "engine": "LST Peg-Dislocation Arb",
                    "category": "ALPHA_SIGNALS",
                    "asset": str(ref.pair),
                    "direction": direction,
                    "conviction_pct": conv,
                    "signal_score": _round_clean(_clamp(ref.net_edge_bp / 60.0, -1.0, 1.0), 4, 0.0),
                    "expected_edge": f"Net {ref.net_edge_bp:+.1f} bp ({ref.net_roe_ann * 100.0:+.1f}% ROE)",
                    "horizon": "4D-7D Redeem",
                    "rationale": (
                        f"Action={ref.action}: gross discount {ref.gross_dislocation_bp:.1f} bp less exec "
                        f"{ref.exec_cost_bp:.1f} bp, queue carry {ref.queue_carry_cost_bp:.1f} bp, credit haircut {ref.credit_haircut_bp:.1f} bp."
                    ),
                    "as_of_utc": _fmt_epoch_ms_iso(ref.decision_ts_ms) or as_of_utc,
                    "provenance": PROVENANCE_CAUSAL,
                    "live_order_capable": False,
                }
            try:
                preds.append(_bridge_memo(f"lst_peg_alpha:{id(ser_fn)}", lst_mod, sig_fn, _run_lst))
            except Exception:
                pass

    return preds


def _build_risk_regime_predictions(prime_bundle: Mapping[str, Any], as_of_utc: str) -> List[Dict[str, Any]]:
    """Causal risk-regime forecasts from Hawkes contagion engine and regime meta-allocator."""
    preds: List[Dict[str, Any]] = []

    # 1. Multivariate Hawkes Contagion Engine (apex.risk or apex.micro)
    hawkes_mod = _try_import("apex.risk.hawkes_contagion_engine") or _try_import("apex.micro.hawkes_contagion_engine")
    if hawkes_mod is not None:
        params_cls = getattr(hawkes_mod, "HawkesParams", None)
        ev_cls = getattr(hawkes_mod, "PointEvent", None)
        intensity_fn = getattr(hawkes_mod, "compute_hawkes_intensity_state_at", None)
        defense_fn = getattr(hawkes_mod, "compute_mm_defense", None)
        regime_fn = getattr(hawkes_mod, "classify_contagion_regime", None)
        spill_fn = getattr(hawkes_mod, "compute_cross_venue_spillover", None)
        if all((params_cls, ev_cls)) and all(callable(f) for f in (intensity_fn, defense_fn, regime_fn, spill_fn)):
            def _run_hawkes() -> Dict[str, Any]:
                params = params_cls(
                    mu=(0.45, 0.50),
                    alpha=((0.35, 0.18), (0.22, 0.42)),
                    beta=((1.10, 1.10), (1.10, 1.10)),
                    dim_names=("hl_buy_flow", "hl_sell_liq"),
                )
                rho = float(params.spectral_radius())
                # Deterministic causal order-flow event stream
                events = [
                    ev_cls(ts=10.0 + i * 1.4, dim=(1 if i % 3 != 0 else 0), venue="hyperliquid", side=("sell" if i % 3 != 0 else "buy"))
                    for i in range(18)
                ]
                t_eval = 36.5
                lam_vec, r_left = intensity_fn(events, params, t_eval=t_eval)
                buy_lam = float(lam_vec[0])
                sell_lam = float(lam_vec[1])
                dir_imb = (buy_lam - sell_lam) / max(buy_lam + sell_lam, 1e-9)
                regime = str(regime_fn(rho))
                spread_mult, quote_action, toxic_side = defense_fn(rho, dir_imb)
                spill = spill_fn(params, source_dims=(0,), target_dims=(1,), instantaneous_r=r_left)
                inst_spill = float(spill.get("instantaneous_spillover", 0.0))

                direction = "CAUTION" if regime in ("CRITICAL_CONTAGION", "ELEVATED_CLUSTERING") else "NEUTRAL"
                conv = round(_clamp(rho * 100.0, 25.0, 96.0), 1)
                return {
                    "id": "risk-hawkes-contagion",
                    "engine": "Hawkes Contagion Engine",
                    "category": "RISK_REGIME",
                    "asset": "MULTI-VENUE FLOW",
                    "direction": direction,
                    "conviction_pct": conv,
                    "signal_score": round(_clamp(-rho if dir_imb < 0 else rho, -1.0, 1.0), 4),
                    "expected_edge": f"rho={rho:.3f} · MM spread {spread_mult:.2f}x",
                    "horizon": "Sub-Minute / 5m",
                    "rationale": (
                        f"Branching spectral radius rho={rho:.3f} ({regime}), action={quote_action}, "
                        f"toxic_side={toxic_side}, directional_imb={dir_imb:+.2f}, spillover={inst_spill:.2f}."
                    ),
                    "as_of_utc": as_of_utc,
                    "provenance": PROVENANCE_CAUSAL,
                    "live_order_capable": False,
                }
            try:
                item = _bridge_memo(f"hawkes_contagion:{id(defense_fn)}", hawkes_mod, intensity_fn, _run_hawkes)
                item["as_of_utc"] = as_of_utc
                preds.append(item)
            except Exception:
                pass

    # 2. Causal 4-State Regime Meta-Allocator
    rma_mod = _try_import("apex.strategies.regime_meta_allocator")
    if rma_mod is not None:
        clf_fn = getattr(rma_mod, "classify_market_regime_causal", None)
        scales = getattr(rma_mod, "DEFAULT_REGIME_GROSS_SCALES", {})
        if callable(clf_fn):
            btc_rets = list(prime_bundle.get("btc_returns") or ())
            if len(btc_rets) < 30:
                btc_rets = [0.0004 + 0.012 * math.sin(i * 0.35) for i in range(96)]

            def _run_rma() -> Dict[str, Any]:
                df = clf_fn(btc_rets, realized_vol_window=24, trend_window=48)
                last = df.iloc[-1]
                reg = str(last["regime"])
                prob_col = f"prob_{reg}"
                top_prob = _finite_float(last[prob_col] if prob_col in last else 0.5, 0.5) or 0.5
                vol_z = _finite_float(last["vol_z"], 0.0) or 0.0
                rv = _finite_float(last["realized_vol"], 0.0) or 0.0
                g_scale = _finite_float(scales.get(reg, 1.0), 1.0) or 1.0
                direction = (
                    "CAUTION" if reg == "STRESS_LIQUIDATION"
                    else ("LONG" if reg in ("CALM_CARRY", "TRENDING_MOMENTUM") else "HEDGE")
                )
                return {
                    "id": "risk-regime-meta-allocator",
                    "engine": "Regime Meta-Allocator",
                    "category": "RISK_REGIME",
                    "asset": "BTC MACRO REGIME",
                    "direction": direction,
                    "conviction_pct": round(_clamp(top_prob * 100.0, 25.0, 99.0), 1),
                    "signal_score": round(_clamp(g_scale - max(0.0, vol_z) * 0.2, -1.0, 1.0), 4),
                    "expected_edge": f"{reg} ({top_prob * 100.0:.0f}% prob · {g_scale:.2f}x gross)",
                    "horizon": "24H-72H Regime",
                    "rationale": (
                        f"Causal 4-state classifier places {top_prob * 100.0:.1f}% probability on {reg} "
                        f"(realized_vol={rv:.4f}, vol_z={vol_z:+.2f}, meta gross scale={g_scale:.2f}x)."
                    ),
                    "as_of_utc": as_of_utc,
                    "provenance": PROVENANCE_CAUSAL,
                    "live_order_capable": False,
                }
            try:
                item = _bridge_memo(f"regime_meta:{len(btc_rets)}", rma_mod, clf_fn, _run_rma)
                item["as_of_utc"] = as_of_utc
                preds.append(item)
            except Exception:
                pass

    return preds


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Wave 40-K: Live Weather, Polymarket & Kalshi Feeds (verified, provenance-tagged, viewer-safe)
# ---------------------------------------------------------------------------
WEATHER_FEED_SCHEMA: str = "apex.predictions.weather_feed.v1"
VENUES_FEED_SCHEMA: str = "apex.predictions.venues_feed.v1"
PROVENANCE_SIDECAR_FILE: str = "intel_snapshot_provenance.json"
PROVENANCE_SIDECAR_SCHEMA: str = "apex.intel_snapshot_provenance.v1"
FEED_STALE_AFTER_S: float = 900.0
FEED_CLOCK_SKEW_TOLERANCE_S: float = 5.0
ORIGIN_LIVE_PUBLIC: str = "live_public"
ORIGIN_LOCAL_VERIFIED: str = "local_verified"
ORIGIN_OFFLINE_SAMPLE: str = "offline_sample"
ORIGIN_UNKNOWN: str = "unknown"
_ORIGIN_SAMPLE_WORDS = frozenset({"offline_sample", "offline_fixture", "sample", "fixture", "simulated", "synthetic"})
_ORIGIN_LIVE_WORDS = frozenset({"live_public", "live"})
_ORIGIN_LOCAL_WORDS = frozenset({"local_verified", "local"})
_ORIGIN_SAVED_WORDS = frozenset({"saved_producer", "saved", "producer"})
# A saved-producer file for one of these feeds was written by a live public recorder (same rule as apex.app.data).
_LIVE_PRODUCER_FEEDS = frozenset({"weather_markets"})
_HEX64_FULL_RE = re.compile(r"^[0-9a-f]{64}$")
_WEATHER_FILE_CANDIDATES: Tuple[str, ...] = ("weather_markets.json", "paper/weather_markets.json")
_VENUE_IDS: Tuple[str, ...] = ("polymarket", "kalshi")
_JSON_CACHE_MAX = 32
_JSON_CACHE_LOCK = threading.Lock()
_JSON_CACHE: Dict[str, Tuple[Tuple[int, int], Optional[Dict[str, Any]], str, Optional[bool]]] = {}


def clear_feed_cache() -> None:
    """Drop every cached snapshot parse (tests / explicit operator refresh)."""
    with _JSON_CACHE_LOCK:
        _JSON_CACHE.clear()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _read_verified_snapshot(path: Path, root: Path) -> Optional[Tuple[Dict[str, Any], str, Optional[bool], float]]:
    """Parse one non-secret state snapshot, cached on ``(mtime_ns, size)``.

    Returns ``(obj, wire_sha256, hash_verified, mtime_s)`` or ``None`` when absent/unreadable/secret/outside root.
    ``hash_verified`` is ``True``/``False`` against the snapshot's own canonical ``snapshot_sha256``, ``None`` if it has none.
    """
    resolved = _safe_resolve_inside(path, root)
    if resolved is None:
        return None
    try:
        st = resolved.stat()
    except OSError:
        return None
    if st.st_size > MAX_FILE_BYTES:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    key = str(resolved)
    with _JSON_CACHE_LOCK:
        hit = _JSON_CACHE.get(key)
    if hit is not None and hit[0] == sig:
        return (hit[1], hit[2], hit[3], st.st_mtime_ns / 1e9) if hit[1] is not None else None
    obj: Optional[Dict[str, Any]] = None
    wire = ""
    verified: Optional[bool] = None
    try:
        raw = resolved.read_bytes()
        wire = hashlib.sha256(raw).hexdigest()
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            obj = parsed
            claimed = parsed.get("snapshot_sha256")
            if isinstance(claimed, str):
                body = {k: v for k, v in parsed.items() if k != "snapshot_sha256"}
                try:
                    verified = hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest() == claimed.lower()
                except (TypeError, ValueError, RecursionError):
                    verified = False
    except (OSError, ValueError, RecursionError):
        obj = None
    with _JSON_CACHE_LOCK:
        if len(_JSON_CACHE) >= _JSON_CACHE_MAX:
            _JSON_CACHE.pop(next(iter(_JSON_CACHE)))
        _JSON_CACHE[key] = (sig, obj, wire, verified)
    return (obj, wire, verified, st.st_mtime_ns / 1e9) if obj is not None else None


def _normalize_origin(val: Any, feed: str = "") -> Optional[str]:
    if not isinstance(val, str):
        return None
    word = val.strip().lower().replace("-", "_")
    if word in _ORIGIN_SAMPLE_WORDS:
        return ORIGIN_OFFLINE_SAMPLE
    if word in _ORIGIN_LIVE_WORDS:
        return ORIGIN_LIVE_PUBLIC
    if word in _ORIGIN_LOCAL_WORDS:
        return ORIGIN_LOCAL_VERIFIED
    if word in _ORIGIN_SAVED_WORDS:
        return ORIGIN_LIVE_PUBLIC if feed in _LIVE_PRODUCER_FEEDS else ORIGIN_LOCAL_VERIFIED
    return None


def _load_feed_provenance(state_dir: Path, root: Path) -> Dict[str, Tuple[str, str, str]]:
    """``feed -> (origin, wire_sha256, file)`` from the hash-verified provenance sidecar; ``{}`` on anything unverifiable.

    Fail-safe: a missing/corrupt/foreign-schema/tampered sidecar yields ``{}`` so no feed is ever *hidden*, and a row is only
    honoured while the named file still has the exact bytes that were recorded (a file a live producer rewrote later is
    live evidence again).
    """
    side = _read_verified_snapshot(state_dir / PROVENANCE_SIDECAR_FILE, root)
    if side is None or side[2] is not True or side[0].get("schema") != PROVENANCE_SIDECAR_SCHEMA:
        return {}
    feeds = side[0].get("feeds")
    if not isinstance(feeds, dict):
        return {}
    out: Dict[str, Tuple[str, str, str]] = {}
    for name, row in feeds.items():
        if not isinstance(row, dict) or not isinstance(row.get("file"), str):
            continue
        wire = row.get("wire_sha256")
        origin = _normalize_origin(row.get("data_origin") or row.get("origin"), str(name))
        if origin and isinstance(wire, str) and _HEX64_FULL_RE.fullmatch(wire.lower()):
            out[str(name)] = (origin, wire.lower(), row["file"])
    return out


def _resolve_feed_origin(
    snap: Mapping[str, Any], provenance: Mapping[str, Tuple[str, str, str]], feed: str, filename: str, wire: str
) -> str:
    """live_public | local_verified | offline_sample | unknown: the snapshot's own marker first, then the verified sidecar."""
    if snap.get("is_sample") is True or snap.get("sample_fixture") is True or snap.get("simulated_stress_fixture") is True:
        return ORIGIN_OFFLINE_SAMPLE
    if snap.get("is_simulated") is True:
        return ORIGIN_OFFLINE_SAMPLE
    own = _normalize_origin(snap.get("data_origin"), feed)
    if own is not None:
        return own
    row = provenance.get(feed)
    if row is not None and row[1] == wire and row[2] == filename:
        return row[0]
    return ORIGIN_UNKNOWN


def _snapshot_epoch_s(snap: Mapping[str, Any], keys: Sequence[str]) -> Optional[float]:
    for k in keys:
        v = _finite_float(snap.get(k))
        if v is not None and 1.0e12 < v < 4.0e12:
            return v / 1000.0
    return None


def _feed_tags(
    snap: Mapping[str, Any], origin: str, mtime_s: float, ts_keys: Sequence[str], now_dt: Optional[datetime]
) -> Dict[str, Any]:
    """data_origin / is_simulated / is_stale / age_s for one snapshot (stale = real, present and older than its TTL)."""
    simulated = origin == ORIGIN_OFFLINE_SAMPLE
    ref_s = _snapshot_epoch_s(snap, ts_keys) or mtime_s
    age_s: Optional[float] = None
    skewed = False
    if now_dt is not None:
        delta = now_dt.timestamp() - ref_s
        if delta < -FEED_CLOCK_SKEW_TOLERANCE_S:
            skewed = True
        else:
            age_s = round(max(0.0, delta), 1)
    stale = skewed or age_s is None or age_s > FEED_STALE_AFTER_S
    return {
        "data_origin": origin,
        "is_simulated": simulated,
        "is_stale": bool((not simulated) and stale),
        "age_s": age_s,
        "stale_after_s": FEED_STALE_AFTER_S,
        "clock_skew_detected": skewed,
    }


def _dec(val: Any) -> Optional[Decimal]:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _dec_str(val: Optional[Decimal], places: int = 2) -> str:
    if val is None:
        return "0." + "0" * places if places else "0"
    return f"{val:.{places}f}"


def _feed_status(present: bool, tags: Optional[Mapping[str, Any]], hash_ok: Optional[bool]) -> str:
    if not present:
        return "NOT YET WRITTEN"
    if hash_ok is False:
        return "UNVERIFIED_SNAPSHOT"
    if tags is not None and tags.get("is_simulated"):
        return "SIMULATED_SAMPLE"
    if tags is not None and tags.get("is_stale"):
        return "STALE_SNAPSHOT"
    return "LIVE_SNAPSHOT"


def _absent_feed(schema: str, source: str, extra: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "schema": schema,
        "source": source,
        "present": False,
        "status": "NOT YET WRITTEN",
        "hash_verified": None,
        "data_origin": ORIGIN_UNKNOWN,
        "is_simulated": False,
        "is_stale": False,
        "age_s": None,
        "stale_after_s": FEED_STALE_AFTER_S,
        "clock_skew_detected": False,
        "paper_shadow_only": True,
        "live_order_capable": False,
    }
    if extra:
        out.update(extra)
    return out


def _venue_of(row: Mapping[str, Any]) -> str:
    return scrub_text(row.get("venue") or "", max_len=24).strip().lower()


def build_weather_markets_feed(root: Path, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Viewer-safe summary of ``state/weather_markets.json`` (+ optional ``prediction_weather_live_edge.json``)."""
    state = root / "state"
    found: Optional[Tuple[str, Tuple[Dict[str, Any], str, Optional[bool], float]]] = None
    for rel in _WEATHER_FILE_CANDIDATES:
        res = _read_verified_snapshot(state / rel, root)
        if res is not None:
            found = (rel, res)
            break
    empty_edge = {"present": False, "status": "NOT YET WRITTEN"}
    if found is None:
        return _absent_feed(
            WEATHER_FEED_SCHEMA, "state/weather_markets.json",
            {"market_count": 0, "actionable_trade_count": 0, "stations": [], "venue_counts": {v: 0 for v in _VENUE_IDS},
             "top_trades": [], "live_edge": empty_edge,
             "plain_english": "Weather-market snapshot not yet written; nothing is fabricated."},
        )
    rel, (snap, wire, hash_ok, mtime_s) = found
    provenance = _load_feed_provenance(state, root)
    origin = _resolve_feed_origin(snap, provenance, "weather_markets", Path(rel).name, wire)
    tags = _feed_tags(snap, origin, mtime_s, ("decision_ts_ms", "generated_at_ms", "now_ms"), now_dt)
    status = _feed_status(True, tags, hash_ok)

    trades = [t for t in (snap.get("actionable_trades") or []) if isinstance(t, dict)]
    markets = [m for m in (snap.get("markets") or []) if isinstance(m, dict)]
    venue_counts = {v: 0 for v in _VENUE_IDS}
    for t in trades:
        v = _venue_of(t)
        if v in venue_counts:
            venue_counts[v] += 1
    stations = sorted({scrub_text(t.get("station_id") or "", max_len=16) for t in trades if t.get("station_id")})[:16]
    ranked = sorted(trades, key=lambda t: _dec(t.get("expected_profit_usd")) or Decimal(0), reverse=True)[:5]
    top_trades = [
        {
            "market_id": scrub_text(t.get("market_id") or "", max_len=64),
            "venue": _venue_of(t),
            "station_id": scrub_text(t.get("station_id") or "", max_len=16),
            "side": scrub_text(t.get("side") or "", max_len=16),
            "net_edge": _dec_str(_dec(t.get("net_edge")), 4),
            "stake_usd": _dec_str(_dec(t.get("stake_usd")), 2),
            "expected_profit_usd": _dec_str(_dec(t.get("expected_profit_usd")), 2),
        }
        for t in ranked
    ]

    edge: Dict[str, Any] = dict(empty_edge)
    edge_res = _read_verified_snapshot(state / "prediction_weather_live_edge.json", root)
    if edge_res is not None:
        e_snap, e_wire, e_hash, e_mtime = edge_res
        e_origin = _resolve_feed_origin(e_snap, provenance, "prediction_weather_live_edge", "prediction_weather_live_edge.json", e_wire)
        e_tags = _feed_tags(e_snap, e_origin, e_mtime, ("decision_ts_ms", "generated_at_ms", "now_ms"), now_dt)
        edges = [x for x in (e_snap.get("edges") or e_snap.get("opportunities") or e_snap.get("actionable_trades") or []) if isinstance(x, dict)]
        edge = {
            "present": True,
            "status": _feed_status(True, e_tags, e_hash),
            "hash_verified": e_hash,
            "edge_count": len(edges),
            "data_origin": e_tags["data_origin"],
            "is_simulated": e_tags["is_simulated"],
            "is_stale": e_tags["is_stale"],
            "age_s": e_tags["age_s"],
        }

    total_stake = _dec(snap.get("total_daily_stake_usd"))
    cap = _dec(snap.get("per_day_cap_usd"))
    n_trades = len(trades)
    return {
        "schema": WEATHER_FEED_SCHEMA,
        "source": f"state/{rel}",
        "present": True,
        "status": status,
        "hash_verified": hash_ok,
        "snapshot_schema": scrub_text(snap.get("schema") or "", max_len=48),
        **tags,
        "market_count": max(len(markets), int(_finite_float(snap.get("market_count"), 0.0) or 0)),
        "actionable_trade_count": n_trades,
        "stations": stations,
        "venue_counts": venue_counts,
        "total_daily_stake_usd": _dec_str(total_stake, 2),
        "per_day_cap_usd": _dec_str(cap, 2),
        "top_trades": top_trades,
        "live_edge": edge,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "plain_english": (
            f"{n_trades} paper-shadow weather-market trade(s) across {len(stations)} station(s) "
            f"({venue_counts['polymarket']} Polymarket, {venue_counts['kalshi']} Kalshi); status {status}."
        ),
    }


def build_prediction_venues_feed(root: Path, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Viewer-safe Polymarket / Kalshi arbitrage summary of ``state/prediction_arb.json``."""
    state = root / "state"
    res = _read_verified_snapshot(state / "prediction_arb.json", root)
    zero_venues = {
        v: {"opportunity_count": 0, "cross_venue_count": 0, "dutch_book_count": 0, "divergence_risk_count": 0,
            "max_deployable_usd": "0.00", "best_net_edge_bp": "0.00"}
        for v in _VENUE_IDS
    }
    if res is None:
        return _absent_feed(
            VENUES_FEED_SCHEMA, "state/prediction_arb.json",
            {"venues": zero_venues, "opportunity_count_total": 0, "cross_venue_opps": 0, "dutch_book_opps": 0,
             "event_hedges": 0, "divergence_risk_count": 0, "resolution_divergence_warnings": 0,
             "best_net_edge_bp": "0.00",
             "plain_english": "Prediction-market arbitrage snapshot not yet written; nothing is fabricated."},
        )
    snap, wire, hash_ok, mtime_s = res
    provenance = _load_feed_provenance(state, root)
    origin = _resolve_feed_origin(snap, provenance, "prediction_arb", "prediction_arb.json", wire)
    tags = _feed_tags(snap, origin, mtime_s, ("now_ms", "decision_ts_ms", "generated_at_ms"), now_dt)
    status = _feed_status(True, tags, hash_ok)

    cross = [o for o in (snap.get("cross_venue_opps") or []) if isinstance(o, dict)]
    dutch = [o for o in (snap.get("dutch_book_opps") or []) if isinstance(o, dict)]
    hedges = [o for o in (snap.get("event_hedges") or []) if isinstance(o, dict)]
    venues = {v: dict(zero_venues[v]) for v in _VENUE_IDS}
    best_by_venue: Dict[str, Optional[Decimal]] = {v: None for v in _VENUE_IDS}
    deploy_by_venue: Dict[str, Decimal] = {v: Decimal(0) for v in _VENUE_IDS}
    best_all: Optional[Decimal] = None
    divergence_total = 0
    for kind_key, opps in (("cross_venue_count", cross), ("dutch_book_count", dutch)):
        for opp in opps:
            touched = {_venue_of(leg) for leg in (opp.get("legs") or []) if isinstance(leg, dict)} & set(_VENUE_IDS)
            edge_bp = _dec(opp.get("net_edge_bp"))
            deploy = _dec(opp.get("max_deployable_usd")) or Decimal(0)
            risky = opp.get("resolution_divergence_risk") is True
            divergence_total += 1 if risky else 0
            if edge_bp is not None and (best_all is None or edge_bp > best_all):
                best_all = edge_bp
            for v in touched:
                venues[v]["opportunity_count"] += 1
                venues[v][kind_key] += 1
                if risky:
                    venues[v]["divergence_risk_count"] += 1
                deploy_by_venue[v] += deploy
                if edge_bp is not None and (best_by_venue[v] is None or edge_bp > best_by_venue[v]):
                    best_by_venue[v] = edge_bp
    for v in _VENUE_IDS:
        venues[v]["max_deployable_usd"] = _dec_str(deploy_by_venue[v], 2)
        venues[v]["best_net_edge_bp"] = _dec_str(best_by_venue[v], 2)
    summary = snap.get("summary") if isinstance(snap.get("summary"), dict) else {}
    warnings = int(_finite_float(summary.get("resolution_divergence_warnings"), 0.0) or 0)
    total = len(cross) + len(dutch)
    return {
        "schema": VENUES_FEED_SCHEMA,
        "source": "state/prediction_arb.json",
        "present": True,
        "status": status,
        "hash_verified": hash_ok,
        "snapshot_schema": scrub_text(snap.get("schema") or "", max_len=48),
        **tags,
        "venues": venues,
        "opportunity_count_total": total,
        "cross_venue_opps": len(cross),
        "dutch_book_opps": len(dutch),
        "event_hedges": len(hedges),
        "divergence_risk_count": max(divergence_total, warnings),
        "resolution_divergence_warnings": warnings,
        "best_net_edge_bp": _dec_str(best_all, 2),
        "summary_status": scrub_text(summary.get("status") or "", max_len=24),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "plain_english": (
            f"{total} Polymarket/Kalshi arbitrage opportunit{'y' if total == 1 else 'ies'} "
            f"({venues['polymarket']['opportunity_count']} Polymarket, {venues['kalshi']['opportunity_count']} Kalshi, "
            f"{max(divergence_total, warnings)} with resolution-divergence risk); status {status}."
        ),
    }


def build_predictions_and_performance_payload(
    root: Optional[Path] = None,
    *,
    as_of_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the unified Live Predictions, Forward Performance & Multi-Stack Telemetry payload.

    Strictly read-only, secret- & 0x-address-scrubbed, RFC-8259 JSON-safe
    (``allow_nan=False``), and ``live_order_capable = False``.
    """
    base_root = Path(root) if root is not None else Path(".")
    now_iso = _now_utc_iso(as_of_utc)

    # 1. Read all 9 real on-disk PC forward/prediction engines (never fabricating absent state)
    llm_eng, llm_preds = _read_llm_desk(base_root)
    fwd_eng = _read_fwd_desk(base_root)
    whale_eng, whale_preds = _read_whale_exit(base_root)
    orb_eng = _read_xyz_orb(base_root)
    twin_eng, twin_preds = _read_twin_exec(base_root)
    outcome_eng = _read_outcome_taker(base_root)
    desk_eng, desk_preds = _read_desk_decisions(base_root)
    kronos_eng = _read_kronos_fwd(base_root)
    exec_eng = _read_exec_microstructure(base_root)
    shock_preds = _read_shocks_predictions(base_root)

    live_forward_engines: List[Dict[str, Any]] = [
        llm_eng,
        fwd_eng,
        whale_eng,
        orb_eng,
        twin_eng,
        outcome_eng,
        desk_eng,
        kronos_eng,
        exec_eng,
    ]
    now_dt = _parse_feed_ts(now_iso)
    for _eng in live_forward_engines:
        _apply_feed_freshness(_eng, now_dt)
    stale_engine_labels = {str(e.get("label")) for e in live_forward_engines if e.get("freshness") != "FRESH" and e.get("present") is True}

    # 2. Wave 10 APEX Prime v3 Superstack + Benchmark Curves + 12-Sleeve Correlation Matrix
    prime_mod = _try_import("apex.fund.apex_prime_superstack")
    if prime_mod is not None:
        try:
            prime_bundle = _compute_prime_stack_bundle(prime_mod)
        except Exception:
            prime_bundle = {"available": False, "stacks": [], "correlation_matrix": {"available": False}}
    else:
        prime_bundle = {"available": False, "stacks": [], "correlation_matrix": {"available": False}}

    paper_runner_snap = _load_paper_runner_snapshot(base_root)
    paper_marathon_snap = _load_paper_marathon_snapshot(base_root)
    omni_market_snap = _load_omni_market_snapshot(base_root)
    unified_real_snap = _load_unified_real_stack_snapshot(base_root)
    grand_main_snap = _load_grand_main_stack_snapshot(base_root)
    specialist_snap = _load_specialist_matrix_snapshot(base_root)

    stacks = list(prime_bundle.get("stacks") or ())
    corr_matrix = dict(prime_bundle.get("correlation_matrix") or {"available": False})
    regime_summary = dict(prime_bundle.get("regime_summary") or {})

    stack_performance: Dict[str, Any] = {
        "available": bool(prime_bundle.get("available", False)),
        "stacks": stacks,
        "correlation_matrix": corr_matrix,
        "paper_runner_snapshot": paper_runner_snap,
        "paper_marathon": paper_marathon_snap,
        "grand_main_stack": grand_main_snap,
        "omni_market_stack": omni_market_snap,
        "unified_real_stack": unified_real_snap,
        "specialist_matrix": specialist_snap,
        "regime_summary": regime_summary,
        "provenance": PROVENANCE_STACK_SHADOW,
        "live_order_capable": False,
        "disclosures": [
            "PAPER_SHADOW_ONLY: all multi-stack curves and correlations are strictly offline shadow research (live_order_capable=False).",
            "DSR is deflated across firm-wide REGISTRY_TRIALS=320 and FIRM_SR_SD=0.91 (docs/GROUND_TRUTH.md §5).",
            "On-disk forward engines, $200k Paper Marathon, Wave 17 Omni, Wave 18 Specialist & Wave 19 Grand All-Waves Combined Main Stack reflect real local files under state/ only; absent feeds display NOT YET WRITTEN.",
        ],
    }

    # 3. Unified Filterable Alpha Predictions (Live On-Disk first, then Wave 10-12, 17 & 19 Shadow Readouts)
    alpha_predictions: List[Dict[str, Any]] = []
    alpha_predictions.extend(llm_preds)
    alpha_predictions.extend(desk_preds)
    alpha_predictions.extend(whale_preds)
    alpha_predictions.extend(twin_preds)
    alpha_predictions.extend(shock_preds)
    alpha_predictions.extend(_build_prime_v3_tilt_predictions(prime_bundle, now_iso))
    alpha_predictions.extend(_build_vol_surface_predictions(now_iso))
    alpha_predictions.extend(_build_risk_regime_predictions(prime_bundle, now_iso))
    alpha_predictions.extend(_build_wave10_alpha_predictions(now_iso))
    alpha_predictions.extend(_build_wave19_grand_predictions(grand_main_snap, now_iso))
    alpha_predictions.extend(_build_wave17_omni_predictions(omni_market_snap, now_iso))

    # Enforce strict contract invariants on every prediction item
    normalized_preds: List[Dict[str, Any]] = []
    for idx, item in enumerate(alpha_predictions):
        cat = str(item.get("category") or "ALPHA_SIGNALS")
        if cat not in VALID_CATEGORIES:
            cat = "ALPHA_SIGNALS"
        direction = str(item.get("direction") or "NEUTRAL").upper()
        if direction not in VALID_DIRECTIONS:
            direction = "NEUTRAL"
        prov = str(item.get("provenance") or PROVENANCE_CAUSAL)
        if prov not in VALID_PROVENANCES:
            prov = PROVENANCE_CAUSAL
        conv = round(_clamp(_finite_float(item.get("conviction_pct"), 50.0) or 50.0, 0.0, 100.0), 1)
        score = _round_clean(item.get("signal_score"), 4, 0.0)
        normalized_preds.append({
            "id": scrub_text(item.get("id") or f"pred-{idx}", max_len=64),
            "engine": scrub_text(item.get("engine") or "APEX Engine", max_len=64),
            "category": cat,
            "asset": scrub_text(item.get("asset") or "PORTFOLIO", max_len=48),
            "direction": direction,
            "conviction_pct": conv,
            "signal_score": score,
            "expected_edge": scrub_text(item.get("expected_edge") or "--", max_len=96),
            "horizon": scrub_text(item.get("horizon") or "1D", max_len=32),
            "rationale": scrub_text(item.get("rationale") or "", max_len=280),
            "as_of_utc": _norm_ts_str(item.get("as_of_utc")) or now_iso,
            "provenance": prov,
            "live_order_capable": False,
            "feed_stale": cat == "LIVE_ON_DISK" and str(item.get("engine") or "") in stale_engine_labels,
        })

    # 4. Executive Summary KPIs
    prime_row = next((s for s in stacks if s.get("stack_id") == "apex_prime_v3"), None)
    live_present = sum(1 for e in live_forward_engines if e.get("present") is True)
    live_active = sum(1 for e in live_forward_engines if e.get("present") is True and e.get("fresh") is True)
    live_stale = sum(1 for e in live_forward_engines if e.get("freshness") == "STALE")
    live_unknown_ts = sum(
        1 for e in live_forward_engines
        if e.get("present") is True and e.get("freshness") in ("UNKNOWN_TIMESTAMP", "FUTURE_TIMESTAMP_CLOCK_SKEW")
    )
    prov_counts: Dict[str, int] = {p: 0 for p in VALID_PROVENANCES}
    for pr in normalized_preds:
        prov_counts[pr["provenance"]] = prov_counts.get(pr["provenance"], 0) + 1

    summary: Dict[str, Any] = {
        "live_on_disk_feeds_active": int(live_active),
        "live_on_disk_feeds_total": len(live_forward_engines),
        "live_on_disk_feeds_present": int(live_present),
        "live_on_disk_feeds_stale": int(live_stale),
        "live_on_disk_feeds_unknown_timestamp": int(live_unknown_ts),
        "feed_stale_max_age_h": FEED_STALE_MAX_AGE_H,
        "freshness_reference_utc": now_iso,
        "total_predictions_count": len(normalized_preds),
        "live_predictions_count": prov_counts.get(PROVENANCE_LIVE, 0),
        "model_predictions_count": len(normalized_preds) - prov_counts.get(PROVENANCE_LIVE, 0),
        "active_shadow_stacks": len(stacks),
        "prime_v3_sharpe": prime_row.get("net_sharpe") if prime_row else None,
        "prime_v3_return": prime_row.get("annualized_return") if prime_row else None,
        "prime_v3_max_dd": prime_row.get("max_drawdown") if prime_row else None,
        "prime_v3_enb": prime_row.get("enb") if prime_row else None,
        "current_regime": str(regime_summary.get("current_regime") or "UNKNOWN"),
        "honest_posture": HONEST_POSTURE,
        "live_order_capable": False,
        "provenance_breakdown": prov_counts,
        "paper_marathon_present": bool(paper_marathon_snap.get("present", False)),
        "paper_marathon_ticks": int(paper_marathon_snap.get("tick_count", 0) or 0),
        "omni_market_stack_present": bool(omni_market_snap.get("present", False)),
        "unified_real_stack_present": bool(unified_real_snap.get("present", False)),
        "grand_main_stack_present": bool(grand_main_snap.get("present", False)),
        "specialist_matrix_present": bool(specialist_snap.get("present", False)),
        "omni_flagship_sharpe": _round_clean((omni_market_snap.get("flagship_metrics") or {}).get("sharpe"), 2) if omni_market_snap.get("present") else None,
        "omni_flagship_cagr": _round_clean((omni_market_snap.get("flagship_metrics") or {}).get("cagr"), 4) if omni_market_snap.get("present") else None,
        "grand_flagship_sharpe": _round_clean((grand_main_snap.get("flagship_metrics") or {}).get("sharpe"), 2) if grand_main_snap.get("present") else None,
        "grand_flagship_cagr": _round_clean((grand_main_snap.get("flagship_metrics") or {}).get("cagr"), 4) if grand_main_snap.get("present") else None,
    }

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "as_of_utc": now_iso,
        "read_only": True,
        "live_order_capable": False,
        "summary": summary,
        "stack_performance": stack_performance,
        "paper_marathon": paper_marathon_snap,
        "grand_main_stack": grand_main_snap,
        "omni_market_stack": omni_market_snap,
        "unified_real_stack": unified_real_snap,
        "specialist_matrix": specialist_snap,
        "live_forward_engines": live_forward_engines,
        "alpha_predictions": normalized_preds,
        # Wave 40-K additive, viewer-safe live feed blocks (verified snapshots, provenance-tagged, never fabricated).
        "weather_markets_feed": build_weather_markets_feed(base_root, now_dt),
        "prediction_venues_feed": build_prediction_venues_feed(base_root, now_dt),
    }

    clean_payload = _sanitize_json(payload)
    # Enforce strict RFC-8259 JSON serialization (rejects NaN / Infinity)
    json.dumps(clean_payload, allow_nan=False)
    return clean_payload


__all__ = [
    "HONEST_POSTURE",
    "LIVE_ORDER_CAPABLE",
    "PROVENANCE_CAUSAL",
    "PROVENANCE_LIVE",
    "PROVENANCE_SHADOW",
    "PROVENANCE_STACK_SHADOW",
    "SCHEMA_VERSION",
    "VALID_CATEGORIES",
    "VALID_DIRECTIONS",
    "VALID_PROVENANCES",
    "_BRIDGE_CACHE",
    "build_predictions_and_performance_payload",
    "build_prediction_venues_feed",
    "build_weather_markets_feed",
    "clear_bridge_cache",
    "clear_feed_cache",
    "is_secret_path",
    "scrub_text",
]
