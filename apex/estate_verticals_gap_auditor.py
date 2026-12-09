"""APEX Wave 35-A (Pure Lane A): Complete Estate Pillar, Engine, Data & Profit-Vertical Coverage-vs-Gap Master Auditor.

One brutally honest, machine-verified answer to: "which pillars, engines, local datasets and profit
verticals have we covered, and which did we miss or under-exploit?" - ready for Control Center ``22.3.0``.

Wave 41-F capstone: every Wave 40-41 engine is cited on the pillar it serves, and the 13 sealed Wave 40-41 snapshots
(refresh Stages 27-39) count as state evidence only when their own SHA-256 seal verifies. A missed frontier (F01-F08) is
credited as built only when the sealed Wave 40-B snapshot proves its engine ran and its causal prefix proof passed; its
real-data evidence, edge status and the external prerequisites that remain are reported beside the credit.

Wave 42-F capstone: the Wave 42-B zero-key public recorder module (``apex/live_public_recorders_frontier.py``) is cited on
P04, P10, P11 and P15, and its 4 sealed snapshots (refresh Stages 40-43) count as state evidence only when their schema,
read-only/paper posture and canonical SHA-256 seal verify (a hand-edited snapshot loses all credit). The append-only research
tapes under ``data/recorders`` are credited by existence and size only (never opened). The IC Markets demo-only MQL5 EA
(``mt5/APEX_Demo_ROC_Session_TripleSwap.mq5``) and its tester config are cited on P06 as non-Python assets: existence only,
never parsed or opened, so the AST engine scan is unchanged.

Wave 46-C capstone: the 8 sealed Wave 43-46 snapshots (refresh Stages 44-51: G1/G3 ground truth, the coupled-alpha lab, the wallet
shadow runners, the P02 / P14 / P05 labs, the C01-C15 couplings lab and the tomorrow launch manifest) are cited on the pillars they
serve and count as state evidence only when their schema, paper posture and canonical SHA-256 seal verify AND the snapshot proves
what it is credited for: a research lab only for a real-data run (its synthetic fallback is plumbing), a real-data run that found no
edge only as the registered run (reported as a recorded failure, never as an edge), the G1/G3 recorder only for a live public
recording, the wallet runners only once a wallet tape exists, the launch manifest only while every live path is disarmed. Adding
them can only lower a grade when they are missing; no grade rises for a failed backtest. Wave 44-A's remaining 5 next-gen hot-path
gates (evm_hidden_edges_bot, univ4_fluid_bot, oracle_rebase_bot, pga_gas_optimizer on P09; stablecoin_depeg_bot on P15) are cited
and counted as wired only when the bot's runner imports the gate and exports its wiring function (text check, nothing executed).

What is verified mechanically (never asserted from prose alone):
  * Engines: every engine module a pillar cites is looked up inside the repository and parsed with
    ``ast`` (nothing is imported or executed). Missing or unparsable engines are reported, not hidden.
  * Local data lake: 20 data domains are walked read-only (file counts and sizes, symlinks never
    followed, secret-looking names skipped). A domain only counts as *wired* when an engine source
    file actually references its path or loader module.
  * State evidence: nine whitelisted state artifacts are read as strict JSON (NaN/Infinity and
    duplicate keys fail closed); other evidence is checked by existence only. ``state/mainnet`` and
    ``state/testnet`` are never touched.

Coverage vocabulary (a pillar is never rubber-stamped):
  * ``LIVE_CAPABLE_DISARMED``     - a real live execution path exists in code and ships disarmed
  * ``COVERED_REAL_DATA_VERIFIED``- engine code plus real historical data/state evidence are both present
  * ``BUILT_BUT_UNDER_EXPLOITED`` - engines exist and/or real data sits on disk without full walk-forward
                                    or live wiring
  * ``PARTIAL_OFFLINE_ONLY``      - offline shadow model only, missing real data or live venue wiring
  * ``MISSED_UNBUILT_OPPORTUNITY``- no engine built for a legal, high-value vertical

Each pillar carries a *curated target* status (the honest judgement of the build team). The auditor then
verifies it and downgrades it automatically when the files, datasets or state evidence needed to back
the claim are not present - so the same module degrades honestly in clean CI (no data, no state).

Safety posture:
  * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  * Strictly read-only; never writes, never opens keys, ``.env*``, ``run.ps1`` or anything under
    ``state/mainnet`` / ``state/testnet``; stdlib-only imports (zero ``apex.live`` imports)
  * Exact ``decimal.Decimal`` for every score, percentage and basis-point value
  * Viewer-safe: only relative logical names (``data/live_hl``), no OS host paths, no ``0x`` addresses,
    no secrets, no external URLs; sealed with a canonical SHA-256 (``snapshot_sha256``)
  * No P&L is claimed here: realised performance must come from the registered ledgers
    (``state/strategy_performance_ledger.json`` when present)
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Constitutional safety, schema and vocabulary
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.estate_verticals_gap_audit.v1"
WAVE: str = "35-A"
TARGET_CONTROL_CENTER_VERSION: str = "26.10.1"
CAPSTONE_WAVE: str = "46-C"
WAVE49_CAPSTONE_TAG: str = "49-CAPSTONE"
WAVE51_CAPSTONE_TAG: str = "51-CAPSTONE"

STATUS_LIVE_CAPABLE_DISARMED: str = "LIVE_CAPABLE_DISARMED"
STATUS_COVERED_REAL_DATA_VERIFIED: str = "COVERED_REAL_DATA_VERIFIED"
STATUS_BUILT_BUT_UNDER_EXPLOITED: str = "BUILT_BUT_UNDER_EXPLOITED"
STATUS_PARTIAL_OFFLINE_ONLY: str = "PARTIAL_OFFLINE_ONLY"
STATUS_MISSED_UNBUILT_OPPORTUNITY: str = "MISSED_UNBUILT_OPPORTUNITY"
ALL_COVERAGE_STATUSES: Tuple[str, ...] = (
    STATUS_LIVE_CAPABLE_DISARMED,
    STATUS_COVERED_REAL_DATA_VERIFIED,
    STATUS_BUILT_BUT_UNDER_EXPLOITED,
    STATUS_PARTIAL_OFFLINE_ONLY,
    STATUS_MISSED_UNBUILT_OPPORTUNITY,
)

UTIL_ACTIVELY_EXPLOITED: str = "ACTIVELY_EXPLOITED"
UTIL_UNDER_EXPLOITED_ON_DISK: str = "UNDER_EXPLOITED_ON_DISK"
UTIL_UNCONNECTED_GOLDMINE: str = "UNCONNECTED_GOLDMINE"
UTIL_MISSING_IN_ENV: str = "MISSING_IN_ENV"
ALL_UTILIZATION_STATUSES: Tuple[str, ...] = (
    UTIL_ACTIVELY_EXPLOITED,
    UTIL_UNDER_EXPLOITED_ON_DISK,
    UTIL_UNCONNECTED_GOLDMINE,
    UTIL_MISSING_IN_ENV,
)

_Q2 = Decimal("0.01")
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")

# Maturity cap per verified status (readiness is never allowed to exceed what the evidence supports).
_STATUS_CAP: Dict[str, Decimal] = {
    STATUS_LIVE_CAPABLE_DISARMED: Decimal("85"),
    STATUS_COVERED_REAL_DATA_VERIFIED: Decimal("80"),
    STATUS_BUILT_BUT_UNDER_EXPLOITED: Decimal("60"),
    STATUS_PARTIAL_OFFLINE_ONLY: Decimal("45"),
    STATUS_MISSED_UNBUILT_OPPORTUNITY: Decimal("10"),
}
# Share of a domain's value counted as "used" for the data-lake utilization percentage.
_UTIL_WEIGHT: Dict[str, Decimal] = {
    UTIL_ACTIVELY_EXPLOITED: Decimal("1.00"),
    UTIL_UNDER_EXPLOITED_ON_DISK: Decimal("0.40"),
    UTIL_UNCONNECTED_GOLDMINE: Decimal("0.00"),
}
MAX_FILES_PER_DOMAIN: int = 500_000
MAX_SOURCE_BYTES: int = 4 * 1024 * 1024
MAX_STATE_JSON_BYTES: int = 16 * 1024 * 1024
MIN_ENGINE_RATIO_LIVE_OR_COVERED: Decimal = Decimal("0.60")
MIN_ENGINE_RATIO_BUILT: Decimal = Decimal("0.50")

_FORBIDDEN_PATH_PARTS: frozenset = frozenset({"mainnet", "testnet", ".git"})
_SECRET_NAME_RE = re.compile(
    r"(?i)(^\.env|\.env$|\.(?:pem|key|p12|pfx|keystore)$|"
    r"^(?:run\.ps1|id\.json|keypair[\w.-]*\.json|wallet\.json|secrets?\.json|credentials?\.json|token(?:\.txt|\.json)?|"
    r"mnemonic[\w.-]*|seed[_-]?phrase[\w.-]*|private[_-]?key[\w.-]*)$)"
)

# ---------------------------------------------------------------------------
# Viewer-safety patterns (relative logical names only)
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)")
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")
_BASE58_RE = re.compile(r"(?<![A-Za-z0-9_/-])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_/-])")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:\-/ ]{1,64}$")


def redact_viewer_text(text: str) -> str:
    """Strip URLs, credentials and raw host paths from any dynamic string before it enters a snapshot."""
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


def _safe_token(value: Any) -> Optional[str]:
    """Return a short, plain identifier from external JSON, or None when it is not one."""
    if not isinstance(value, str) or not _SAFE_TOKEN_RE.match(value) or value.startswith("/") or ".." in value:
        return None
    if (_URL_RE.search(value) or _EVM_ADDR_RE.search(value) or _WIN_PATH_RE.search(value) or _UNC_PATH_RE.search(value)
            or _UNIX_PATH_RE.search(value)):
        return None
    return value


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
    for m in _BASE58_RE.finditer(raw):
        tok = m.group(0)
        if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
            raise ValueError("Viewer safety violation: address-like token in snapshot")


# ---------------------------------------------------------------------------
# Exact decimal + canonical JSON + SHA-256 sealing
# ---------------------------------------------------------------------------
def _q2(value: Decimal) -> Decimal:
    return value.quantize(_Q2, rounding=ROUND_HALF_UP)


def _dec(value: Any) -> Optional[Decimal]:
    """Parse a finite Decimal from external JSON (bool, NaN and Infinity are rejected)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value).strip())
    except Exception:
        return None
    return d if d.is_finite() else None


def _decimal_str(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("Non-finite Decimal in snapshot")
    text = format(value, "f")
    return "0.00" if text in ("-0.00", "-0") else text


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
    """Deterministic strict ASCII JSON (sorted keys, no NaN)."""
    return json.dumps(_to_json_clean(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def verify_snapshot_integrity(snapshot: Mapping[str, Any]) -> bool:
    """True only for an untampered snapshot of this exact schema."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    expected = snapshot.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        return hmac.compare_digest(compute_snapshot_sha256(snapshot), expected)
    except (TypeError, ValueError):
        return False


def _iso_utc_from_ms(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Repository code verification (AST only - nothing is imported or executed)
# ---------------------------------------------------------------------------
def _default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


_SCAN_ROOTS: Tuple[str, ...] = ("apex", "scripts")
# Catalogue/auditor modules name every dataset in prose; they are not data consumers.
_SCAN_EXCLUDE_PREFIXES: Tuple[str, ...] = ("apex/app/", "apex/__pycache__/")
_SCAN_EXCLUDE_FILES: frozenset = frozenset({
    "apex/estate_verticals_gap_auditor.py",
    "apex/data_contracts.py",
    "apex/data_catalog.py",
    "apex/app_stance_auditor.py",
    "apex/estate_full_telemetry_harvester.py",
    "apex/estate_screen.py",
    "apex/ops_audit.py",
    "apex/pit_audit.py",
    "apex/provider_audit.py",
    "apex/security_audit.py",
    "apex/paper_book_health_auditor.py",
    "apex/strategy_performance_ledger.py",
    "apex/universal_strategy_infra_adapter.py",
})

_ENGINE_CACHE: Dict[Tuple[str, str, int, int], Dict[str, Any]] = {}
_SCAN_CACHE: Dict[str, Dict[str, frozenset]] = {}


def _read_text_bounded(path: Path, limit: int = MAX_SOURCE_BYTES) -> Optional[str]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with open(path, "rb") as fh:
            raw = fh.read(limit + 1)
        if len(raw) > limit:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _logical_name(rel: str) -> str:
    """Relative logical module name (never an OS path)."""
    rel = rel.replace("\\", "/")
    if rel.endswith(".py"):
        return rel[:-3].replace("/", ".")
    if rel.endswith("/"):
        return rel
    return rel


def _inspect_engine(root: Path, rel: str) -> Dict[str, Any]:
    """Verify one engine: file or directory exists inside the repo, and Python files parse."""
    clean = rel.replace("\\", "/")
    is_dir_spec = clean.endswith("/")
    path = root / clean.rstrip("/")
    info: Dict[str, Any] = {"logical": _logical_name(clean), "present": False, "kind": "missing",
                            "parses": False, "loc": 0, "declares_live_order_capable": None,
                            "imports_apex_live": False}
    try:
        st = path.stat()
    except OSError:
        return info
    if path.is_symlink():
        return info
    key = (str(root), clean, st.st_mtime_ns, st.st_size)
    cached = _ENGINE_CACHE.get(key)
    if cached is not None:
        return cached
    if path.is_dir():
        files = 0
        try:
            for entry in os.scandir(path):
                if entry.is_file(follow_symlinks=False) and entry.name.rsplit(".", 1)[-1] in {"py", "mjs", "js", "cjs", "ts", "rs", "sol"}:
                    files += 1
        except OSError:
            files = 0
        info.update(present=files > 0, kind="package" if (path / "__init__.py").is_file() else "bot_dir",
                    parses=files > 0, loc=files)
    elif path.is_file() and not is_dir_spec:
        if clean.endswith(".py"):
            text = _read_text_bounded(path)
            if text is not None:
                try:
                    tree = ast.parse(text)
                except (SyntaxError, ValueError):
                    info.update(present=True, kind="python_unparsable", loc=text.count("\n") + 1)
                else:
                    declared: Optional[bool] = None
                    live_import = False
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Import):
                            live_import = live_import or any(a.name == "apex.live" or a.name.startswith("apex.live.") for a in node.names)
                        elif isinstance(node, ast.ImportFrom):
                            mod = node.module or ""
                            live_import = live_import or mod == "apex.live" or mod.startswith("apex.live.") or (node.level > 0 and mod.split(".")[0] == "live")
                            if mod == "apex" and any(a.name == "live" for a in node.names):
                                live_import = True
                    for node in tree.body:
                        targets: List[Any] = []
                        value = None
                        if isinstance(node, ast.Assign):
                            targets, value = node.targets, node.value
                        elif isinstance(node, ast.AnnAssign):
                            targets, value = [node.target], node.value
                        for t in targets:
                            if isinstance(t, ast.Name) and t.id == "LIVE_ORDER_CAPABLE" and isinstance(value, ast.Constant) and isinstance(value.value, bool):
                                declared = value.value
                    info.update(present=True, kind="python", parses=True, loc=text.count("\n") + 1,
                                declares_live_order_capable=declared, imports_apex_live=live_import)
        else:
            info.update(present=True, kind="source_file", parses=True, loc=1)
    if len(_ENGINE_CACHE) > 4096:
        _ENGINE_CACHE.clear()
    _ENGINE_CACHE[key] = info
    return info


def _engine_verified(info: Mapping[str, Any]) -> bool:
    return bool(info.get("present")) and bool(info.get("parses"))


# Datasets -> regex proving an engine source references the dataset path or its loader module.
_DATASET_PATTERNS: Dict[str, "re.Pattern[str]"] = {
    "data/archive/futures_um": re.compile(r"futures_um|load_binance_archive|apex\.data\.(?:hourly|perp_universe|perp_ohlcv|metrics)|data/archive"),
    "data/live_hl": re.compile(r"live_hl"),
    "data/h1_fresh": re.compile(r"h1_fresh"),
    "data/funding": re.compile(r"data/funding(?![_a-z])|apex\.data\.funding|data\.funding\b"),
    "data/funding_raw": re.compile(r"funding_raw"),
    "data/binance_spot": re.compile(r"binance_spot"),
    "data/etf": re.compile(r"data/etf(?![_a-z])|/ *[\"']etf[\"']"),
    "data/etf_live": re.compile(r"etf_live"),
    "data/unlocks": re.compile(r"data/unlocks|apex\.data\.unlocks|data\.unlocks\b|from \.?unlocks import"),
    "data/xyz": re.compile(r"data/xyz|apex\.hl_xyz|from \.?hl_xyz import|/ *[\"']xyz[\"']"),
    "data/binance_tradfi": re.compile(r"binance_tradfi"),
    "data/binance_bvol": re.compile(r"binance_bvol|apex\.data\.bvol|data\.bvol\b"),
    "data/live_paxg": re.compile(r"live_paxg"),
    "data/listing_long": re.compile(r"listing_long"),
    "data/futures_delist": re.compile(r"futures_delist"),
    "data/depth": re.compile(r"data/depth|apex\.data\.depth|data\.depth\b"),
    "data/m1": re.compile(r"data/m1(?![_a-z0-9])|/ *[\"']m1[\"']|\bscalp1m\b|\bdeep1m\b|\bm1search\b"),
    "data/universe_ohlcv": re.compile(r"universe_ohlcv|apex\.data\.perp_ohlcv"),
    "data/llama": re.compile(r"data/llama|\bllama\b"),
    "data/notices": re.compile(r"data/notices|apex\.data\.notices|hl_notice"),
}


# Cheap substring prefilter (every regex alternative above contains at least one of these literals), so the
# repo scan only runs a regex on files that could possibly match.
_DATASET_LITERALS: Dict[str, Tuple[str, ...]] = {
    "data/archive/futures_um": ("futures_um", "load_binance_archive", "apex.data.", "data/archive"),
    "data/live_hl": ("live_hl",),
    "data/h1_fresh": ("h1_fresh",),
    "data/funding": ("data/funding", "apex.data.funding", "data.funding"),
    "data/funding_raw": ("funding_raw",),
    "data/binance_spot": ("binance_spot",),
    "data/etf": ("data/etf", 'etf"', "etf'"),
    "data/etf_live": ("etf_live",),
    "data/unlocks": ("data/unlocks", "apex.data.unlocks", "data.unlocks", "unlocks import"),
    "data/xyz": ("data/xyz", "apex.hl_xyz", "hl_xyz import", 'xyz"', "xyz'"),
    "data/binance_tradfi": ("binance_tradfi",),
    "data/binance_bvol": ("binance_bvol", "apex.data.bvol", "data.bvol"),
    "data/live_paxg": ("live_paxg",),
    "data/listing_long": ("listing_long",),
    "data/futures_delist": ("futures_delist",),
    "data/depth": ("data/depth", "apex.data.depth", "data.depth"),
    "data/m1": ("data/m1", 'm1"', "m1'", "scalp1m", "deep1m", "m1search"),
    "data/universe_ohlcv": ("universe_ohlcv", "apex.data.perp_ohlcv"),
    "data/llama": ("llama",),
    "data/notices": ("data/notices", "apex.data.notices", "hl_notice"),
}


def _dataset_matches(key: str, text: str) -> bool:
    return any(lit in text for lit in _DATASET_LITERALS[key]) and bool(_DATASET_PATTERNS[key].search(text))


def _datasets_in_text(text: str) -> frozenset:
    return frozenset(k for k in _DATASET_PATTERNS if _dataset_matches(k, text))


def _list_repo_python(root: Path) -> List[Tuple[str, Path, int, int]]:
    out: List[Tuple[str, Path, int, int]] = []
    for top in _SCAN_ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        stack = [base]
        while stack:
            cur = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name in {"__pycache__", "node_modules", ".venv", "target"}:
                            continue
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".py"):
                        rel = Path(entry.path).relative_to(root).as_posix()
                        if rel in _SCAN_EXCLUDE_FILES or any(rel.startswith(p) for p in _SCAN_EXCLUDE_PREFIXES):
                            continue
                        st = entry.stat(follow_symlinks=False)
                        out.append((rel, Path(entry.path), st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    out.sort(key=lambda t: t[0])
    return out


def _scan_dataset_consumers(root: Path) -> Dict[str, frozenset]:
    """Map repo-relative engine file -> frozenset of dataset keys its source references (cached by signature)."""
    files = _list_repo_python(root)
    sig = hashlib.sha256("|".join(f"{r}:{m}:{s}" for r, _p, m, s in files).encode("utf-8")).hexdigest()
    cache_key = f"{root}|{sig}"
    hit = _SCAN_CACHE.get(cache_key)
    if hit is not None:
        return hit
    result: Dict[str, frozenset] = {}
    for rel, path, _m, _s in files:
        text = _read_text_bounded(path)
        if not text:
            continue
        matched = _datasets_in_text(text)
        if matched:
            result[rel] = matched
    while len(_SCAN_CACHE) >= 4:
        _SCAN_CACHE.pop(next(iter(_SCAN_CACHE)))
    _SCAN_CACHE[cache_key] = result
    return result


def _engine_references_dataset(root: Path, rel: str, dataset_key: str, consumers: Mapping[str, frozenset]) -> bool:
    clean = rel.replace("\\", "/")
    if clean.endswith("/"):
        prefix = clean
        return any(r.startswith(prefix) and dataset_key in keys for r, keys in consumers.items())
    if dataset_key not in _DATASET_PATTERNS:
        return False
    if clean in consumers:
        return dataset_key in consumers[clean]
    # Excluded or non-scanned (e.g. node bots): read directly, still read-only and bounded.
    text = _read_text_bounded(root / clean)
    return bool(text and _dataset_matches(dataset_key, text))


# ---------------------------------------------------------------------------
# Data-lake and state access (strictly read-only, forbidden zones refused)
# ---------------------------------------------------------------------------
def _resolve_readonly_dir(value: Any) -> Tuple[Optional[Path], bool]:
    """Return (directory, refused). ``None``/missing -> (None, False); mainnet/testnet/.git -> (None, True)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, False          # a blank string must never resolve to the current directory
    try:
        path = Path(value)
    except TypeError:
        return None, False
    parts = {p.lower() for p in path.parts}
    if parts & _FORBIDDEN_PATH_PARTS:
        return None, True
    try:
        if path.is_symlink() or not path.is_dir():
            return None, False
    except OSError:
        return None, False
    return path, False


def _count_tree(root: Path) -> Tuple[int, int, int, bool]:
    """(files, bytes, top_level_entries, truncated) without following symlinks or opening any file."""
    files = 0
    total = 0
    truncated = False
    top = 0
    try:
        top = sum(1 for e in os.scandir(root) if not e.is_symlink() and not _SECRET_NAME_RE.search(e.name))
    except OSError:
        return 0, 0, 0, False
    stack = [root]
    while stack and not truncated:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink() or _SECRET_NAME_RE.search(entry.name):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    files += 1
                    total += entry.stat(follow_symlinks=False).st_size
                    if files >= MAX_FILES_PER_DOMAIN:
                        truncated = True
                        break
            except OSError:
                continue
    return files, total, top, truncated


def _strict_json_loads(text: str) -> Any:
    def _no_const(token: str) -> Any:
        raise ValueError(f"Non-finite JSON constant {token}")

    def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("Duplicate JSON key")
            out[k] = v
        return out

    return json.loads(text, parse_constant=_no_const, object_pairs_hook=_no_dupes)


def _safe_state_path(state_dir: Path, rel: str) -> Optional[Path]:
    clean = rel.replace("\\", "/")
    parts = [p for p in clean.split("/") if p]
    if not parts or clean.startswith("/") or ".." in parts:
        return None
    if {p.lower() for p in parts} & _FORBIDDEN_PATH_PARTS:
        return None
    if any(_SECRET_NAME_RE.search(p) for p in parts):
        return None
    candidate = state_dir.joinpath(*parts)
    try:
        if candidate.is_symlink():
            return None
    except OSError:
        return None
    return candidate


def _state_exists(state_dir: Optional[Path], rel: str) -> bool:
    if state_dir is None:
        return False
    path = _safe_state_path(state_dir, rel)
    if path is None:
        return False
    try:
        return path.exists()
    except OSError:
        return False


# Whitelisted artifacts that are parsed (everything else is existence-only).
_STATE_ARTIFACTS: Tuple[Tuple[str, str], ...] = (
    ("fleet_live_audit", "fleet_live_audit.json"),
    ("universal_strategy_registry", "universal_strategy_registry.json"),
    ("paper_book_health_audit", "paper_book_health_audit.json"),
    ("master_fund_ab", "master_fund_ab.json"),
    ("strategy_performance_ledger", "strategy_performance_ledger.json"),
    ("cross_exchange_edge_matrix", "cross_exchange_edge_matrix.json"),
    ("secrets_frontier_live", "secrets_frontier_live.json"),
    ("composable_pod_stack", "composable_pod_stack.json"),
    ("venue_measurements", "venue_measurements.json"),
)


# Wave 41-F: the 13 sealed Wave 40-41 engine snapshots (refresh Stages 27-39): (key, file, schema, engine, pillars served).
_FRONTIER_ENGINE_SNAPSHOTS: Tuple[Tuple[str, str, str, str, Tuple[str, ...]], ...] = (
    ("atomic_flash_loan_engine", "atomic_flash_loan_engine.json", "apex.atomic_flash_loan_engine.v1",
     "apex/atomic_flash_loan_engine.py", ("P08", "P09")),
    ("shizu_plus_alpha_lab", "shizu_plus_alpha_lab.json", "apex.shizu_plus_alpha_lab.v1", "apex/shizu_plus_alpha_lab.py", ("P02",)),
    ("nextgen_zero_cap_infra_kit", "nextgen_zero_cap_infra_kit.json", "apex.nextgen_zero_cap_infra_kit.v1",
     "apex/nextgen_zero_cap_infra_kit.py", ("P08", "P09")),
    ("detective_file_h1_h16", "detective_file_h1_h16.json", "apex.detective_file_h1_h16.v1",
     "apex/detective_file_h1_h16_engine.py", ("P03", "P12", "P15")),
    ("missed_frontiers_f01_f08", "missed_frontiers_f01_f08.json", "apex.missed_frontiers_f01_f08.v1",
     "apex/missed_frontiers_f01_f08_engine.py", ()),
    ("sweep_14c_closure", "sweep_14c_closure.json", "apex.sweep_14c_closure.v1", "apex/sweep_14c_closure_engine.py", ("P01", "P16")),
    ("meme_m7_m10_expansion", "meme_m7_m10_expansion.json", "apex.meme_m7_m10_expansion.v1",
     "apex/meme_desk/m7_m10_expansion_engine.py", ("P12",)),
    ("hl_kalman_statarb", "hl_kalman_statarb.json", "apex.hl_tradable_kalman_statarb.v1", "apex/hl_tradable_kalman_statarb.py", ("P14",)),
    ("prediction_weather_live_edge", "prediction_weather_live_edge.json", "apex.prediction_weather_live_edge.v1",
     "apex/prediction_weather_live_edge.py", ("P11",)),
    ("frontier_ml_ensemble", "frontier_ml_ensemble.json", "apex.frontier_ml_ensemble.v1", "apex/ensemble/frontier_meta_ensemble.py", ("P13",)),
    ("mt5_demo_desk", "mt5_demo_desk.json", "apex.mt5_demo_desk.v1", "apex/mt5_demo_desk.py", ("P06",)),
    ("intafaced_mm_desk", "intafaced_mm_desk.json", "apex.intafaced_mm_desk.v1", "apex/desk/intafaced_mm_engine.py", ("P07", "P10")),
    ("cross_desk_alpha_bridge", "cross_desk_alpha_bridge.json", "apex.cross_desk_alpha_bridge.v1", "apex/cross_desk_alpha_bridge.py", ("P13",)),
)
_SEALED_EVIDENCE_FILES: Dict[str, str] = {fname: key for key, fname, _schema, _engine, _p in _FRONTIER_ENGINE_SNAPSHOTS}
_FRONTIER_SNAPSHOT_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
_SUMMARY_TOP_BOOLS: Tuple[str, ...] = ("all_primitives_verified", "three_plane_isolated", "mt5_demo_only", "mt5_live_execution_blocked",
                                       "meme_desk_live_armed", "is_live_data", "terminal_edition_visible")


def _seal_verified(obj: Mapping[str, Any]) -> bool:
    """SHA-256 over the sorted compact JSON body equals ``snapshot_sha256`` (the Stage 27-39 seal). Never raises."""
    claimed = obj.get("snapshot_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    skip = {"snapshot_sha256"}
    if "content_sha256" in obj:
        c_claimed = obj.get("content_sha256")
        if isinstance(c_claimed, str) and len(c_claimed) == 64 and hmac.compare_digest(c_claimed.lower(), claimed.lower()):
            skip.add("content_sha256")
    body = {k: v for k, v in obj.items() if k not in skip}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                                               allow_nan=False).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            continue
        if hmac.compare_digest(digest, claimed):
            return True
    return False


def _frontier_records(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for rec in obj.get("frontiers") or []:
        if not isinstance(rec, Mapping) or not _safe_token(rec.get("frontier_id")):
            continue
        verdict = rec.get("verdict") if isinstance(rec.get("verdict"), Mapping) else {}
        sharpe = _dec(verdict.get("oos_net_sharpe"))
        out[str(rec["frontier_id"])] = {
            "built": rec.get("built") is True,
            "causal_proof_passed": rec.get("causal_proof_passed") is True,
            "real_data_backtested": rec.get("real_data_backtested") is True,
            "real_data_premise_tested": rec.get("real_data_premise_tested") is True,
            "evidence_class": _safe_token(rec.get("evidence_class")),
            "edge_status": _safe_token(verdict.get("edge_status")),
            "oos_net_sharpe": _q2(sharpe) if sharpe is not None else None,
        }
    return out


def _summarize_frontier_snapshot(key: str, obj: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted ints, booleans and safe tokens only (never free text)."""
    s: Dict[str, Any] = {}
    origin = _safe_token(obj.get("data_origin"))
    if origin:
        s["data_origin"] = origin
    summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
    for name, value in sorted(summ.items()):
        if len(s) >= 18 or not _safe_token(str(name)):
            continue
        if isinstance(value, bool) or (isinstance(value, int) and not isinstance(value, bool)):
            s[str(name)[:48]] = value
        elif name in ("edge_status", "weather_status") and _safe_token(value):
            s[str(name)] = _safe_token(value)
    for name in _SUMMARY_TOP_BOOLS:
        if isinstance(obj.get(name), bool):
            s[name] = obj[name]
    if key == "missed_frontiers_f01_f08":
        s["frontiers"] = _frontier_records(obj)
    return s


def load_frontier_engine_snapshots(state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Read the 13 Wave 40-41 snapshots. Each -> {status: absent|sealed|unsealed|corrupt|too_large, summary, ...}."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, fname, schema, engine, pillars in _FRONTIER_ENGINE_SNAPSHOTS:
        entry: Dict[str, Any] = {"key": key, "artifact": f"state/{fname}", "engine": _logical_name(engine), "pillars": list(pillars),
                                 "status": "absent", "seal_verified": False, "summary": {}}
        path = _safe_state_path(state_dir, fname) if state_dir is not None else None
        try:
            st = path.stat() if path is not None and path.is_file() else None
        except OSError:
            st = None
        if st is not None and st.st_size > MAX_STATE_JSON_BYTES:
            entry["status"] = "too_large"
        elif st is not None and path is not None:
            cache_key = (str(path), st.st_mtime_ns, st.st_size)
            cached = _FRONTIER_SNAPSHOT_CACHE.get(cache_key)
            if cached is None:
                text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
                try:
                    obj = _strict_json_loads(text) if text is not None else None
                except (ValueError, RecursionError):
                    obj = None
                cached = {"status": "corrupt", "seal_verified": False, "summary": {}}
                if isinstance(obj, Mapping):
                    posture_ok = (obj.get("schema") == schema and obj.get("paper_shadow_only") is True
                                  and obj.get("live_order_capable") is False)
                    sealed = posture_ok and _seal_verified(obj)
                    cached = {"status": "sealed" if sealed else "unsealed", "seal_verified": sealed,
                              "summary": _summarize_frontier_snapshot(key, obj) if sealed else {}}
                if len(_FRONTIER_SNAPSHOT_CACHE) > 256:
                    _FRONTIER_SNAPSHOT_CACHE.clear()
                _FRONTIER_SNAPSHOT_CACHE[cache_key] = cached
            entry.update(status=cached["status"], seal_verified=cached["seal_verified"], summary=dict(cached["summary"]))
        out[key] = entry
    return out


# Wave 42-F: the 4 sealed Wave 42-B public recorder snapshots (refresh Stages 40-43): (key, file, schema, tape under
# data/recorders, pillars served). Read only to verify their seals; the tapes are never opened.
_FRONTIER_RECORDER_MODULE: str = "apex/live_public_recorders_frontier.py"
_FRONTIER_RECORDER_SNAPSHOTS: Tuple[Tuple[str, str, str, str, Tuple[str, ...]], ...] = (
    ("deribit_options_live", "deribit_options_live.json", "apex.deribit_options_live.v1", "deribit_options_surface.jsonl", ("P04",)),
    ("defi_yields_pendle_live", "defi_yields_pendle_live.json", "apex.defi_yields_pendle_live.v1", "defi_yields_pendle.jsonl", ("P10",)),
    ("prediction_weather_calibration", "prediction_weather_calibration.json", "apex.prediction_weather_calibration.v1",
     "prediction_weather_resolutions.jsonl", ("P11",)),
    ("stable_depeg_kimchi_live", "stable_depeg_kimchi_live.json", "apex.stable_depeg_kimchi_live.v1",
     "stable_depeg_kimchi_episodes.jsonl", ("P15",)),
)
_RECORDER_EVIDENCE_FILES: Dict[str, str] = {fname: key for key, fname, _schema, _tape, _p in _FRONTIER_RECORDER_SNAPSHOTS}
_RECORDER_POSTURE: Tuple[Tuple[str, bool], ...] = (("paper_shadow_only", True), ("live_order_capable", False), ("read_only_public_data", True))
_RECORDER_SNAPSHOT_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
# Non-Python assets cited on a pillar: existence only (stat), never opened or parsed.
_PILLAR_ASSETS: Dict[str, Tuple[str, ...]] = {
    "P06": ("mt5/APEX_Demo_ROC_Session_TripleSwap.mq5", "mt5/tester/apex_demo_parity_week.ini", "mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set"),
}


def _summarize_recorder_snapshot(key: str, obj: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted ints, booleans and safe tokens only (never free text, never a measured price)."""
    s: Dict[str, Any] = {}
    origin = _safe_token(obj.get("data_origin"))
    if origin:
        s["data_origin"] = origin
    sources = obj.get("sources") if isinstance(obj.get("sources"), Mapping) else {}
    s["sources_total"] = len(sources)
    s["sources_ok"] = sum(1 for row in sources.values() if isinstance(row, Mapping) and row.get("status") == "OK")
    if key == "deribit_options_live":
        cur = obj.get("currencies") if isinstance(obj.get("currencies"), Mapping) else {}
        s["currencies_measured"] = len(cur)
        s["instruments_recorded"] = sum(v.get("instrument_count") for v in cur.values()
                                        if isinstance(v, Mapping) and isinstance(v.get("instrument_count"), int))
    elif key == "defi_yields_pendle_live":
        s["ranked_yield_count"] = len(obj.get("ranked_measured_yields") or [])
        s["pendle_market_count"] = len(obj.get("pendle_markets") or [])
        s["hlp_vault_measured"] = isinstance(obj.get("hyperliquid_hlp_vault"), Mapping)
    elif key == "prediction_weather_calibration":
        for name in ("market_count", "forecast_count", "open_count", "resolved_count"):
            if isinstance(obj.get(name), int) and not isinstance(obj.get(name), bool):
                s[name] = obj[name]
    elif key == "stable_depeg_kimchi_live":
        s["stablecoin_count"] = len(obj.get("stablecoins") or [])
        s["depeg_episode_count"] = len(obj.get("depeg_assets") or [])
        s["kimchi_measured"] = isinstance(obj.get("kimchi"), Mapping)
    return s


def load_frontier_recorder_snapshots(state_dir: Optional[Path], data_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Read the 4 Wave 42-B recorder snapshots. Each -> {status: absent|sealed|unsealed|corrupt|too_large, tape_present, ...}.

    Credit needs the schema, the read-only paper posture flags and the canonical SHA-256 seal (the same body the recorder hashes:
    sorted keys, compact separators, ASCII, Decimals already written as strings). The tape under ``data/recorders`` is checked by
    existence and size only.
    """
    out: Dict[str, Dict[str, Any]] = {}
    tape_root = None
    if data_dir is not None:
        candidate = Path(data_dir) / "recorders"
        try:
            tape_root = candidate if candidate.is_dir() and not candidate.is_symlink() else None
        except OSError:
            tape_root = None
    for key, fname, schema, tape, pillars in _FRONTIER_RECORDER_SNAPSHOTS:
        entry: Dict[str, Any] = {"key": key, "artifact": f"state/{fname}", "engine": _logical_name(_FRONTIER_RECORDER_MODULE),
                                 "pillars": list(pillars), "status": "absent", "seal_verified": False, "summary": {},
                                 "tape": f"data/recorders/{tape}", "tape_present": False, "tape_size_bytes": 0}
        if tape_root is not None:
            tpath = tape_root / tape
            try:
                if tpath.is_file() and not tpath.is_symlink():
                    size = tpath.stat().st_size
                    entry.update(tape_present=size > 0, tape_size_bytes=size)
            except OSError:
                pass
        path = _safe_state_path(state_dir, fname) if state_dir is not None else None
        try:
            st = path.stat() if path is not None and path.is_file() else None
        except OSError:
            st = None
        if st is not None and st.st_size > MAX_STATE_JSON_BYTES:
            entry["status"] = "too_large"
        elif st is not None and path is not None:
            cache_key = (str(path), st.st_mtime_ns, st.st_size)
            cached = _RECORDER_SNAPSHOT_CACHE.get(cache_key)
            if cached is None:
                text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
                try:
                    obj = _strict_json_loads(text) if text is not None else None
                except (ValueError, RecursionError):
                    obj = None
                cached = {"status": "corrupt", "seal_verified": False, "summary": {}}
                if isinstance(obj, Mapping):
                    posture_ok = obj.get("schema") == schema and all(obj.get(k) is v for k, v in _RECORDER_POSTURE)
                    sealed = posture_ok and _seal_verified(obj)
                    cached = {"status": "sealed" if sealed else "unsealed", "seal_verified": sealed,
                              "summary": _summarize_recorder_snapshot(key, obj) if sealed else {}}
                if len(_RECORDER_SNAPSHOT_CACHE) > 64:
                    _RECORDER_SNAPSHOT_CACHE.clear()
                _RECORDER_SNAPSHOT_CACHE[cache_key] = cached
            entry.update(status=cached["status"], seal_verified=cached["seal_verified"], summary=dict(cached["summary"]))
        out[key] = entry
    return out


# Wave 46-C: the 8 sealed Wave 43-46 snapshots (refresh Stages 44-51): (key, file, schema, engine, pillars served, kind).
# kind decides what a verified seal is credited as (never more than the run itself proves):
#   recorder  a live public recording (data_origin live_public, status OK or PARTIAL); an offline catalog run is not evidence
#   lab       a pre-registered research lab: credited only for a real-data run (a synthetic fallback is plumbing, never evidence);
#             a real-data run that found no edge is credited as the registered run, its verdict reported as a recorded failure
#   desk      a forward shadow runner: credited once it has a wallet tape to read (status OK or PARTIAL)
#   manifest  the launch manifest: credited while it verifies and reports every live path disarmed
_WAVE43_46_SNAPSHOTS: Tuple[Tuple[str, str, str, str, Tuple[str, ...], str], ...] = (
    ("g1_g3_ground_truth_live", "g1_g3_ground_truth_live.json", "apex.g1_g3_ground_truth_live.v1",
     "apex/ground_truth/g1_g3_public_recorders.py", ("P12",), "recorder"),
    ("coupled_alpha_discovery_lab", "coupled_alpha_discovery_lab.json", "apex.coupled_alpha_discovery_lab.v1",
     "apex/coupled_alpha_discovery_lab.py", ("P13",), "lab"),
    ("shadow_wallet_runners", "shadow_wallet_runners.json", "apex.shadow_wallet_runners.v1", "apex/shadow_wallet_runners.py",
     ("P12",), "desk"),
    ("p02_intraday_1h_grid", "p02_intraday_1h_grid.json", "apex.p02_intraday_1h_grid_lab.v1", "apex/p02_intraday_1h_grid_lab.py",
     ("P02",), "lab"),
    ("p14_hl_maker_residual", "p14_hl_maker_residual.json", "apex.p14_hl_maker_residual_book.v1",
     "apex/p14_hl_maker_residual_book.py", ("P14",), "lab"),
    ("p05_unified_event_book", "p05_unified_event_book.json", "apex.p05_unified_event_book.v1", "apex/p05_unified_event_book.py",
     ("P05",), "lab"),
    ("master_couplings_real_data_lab", "master_couplings_real_data_lab.json", "apex.master_couplings_real_data_lab.v1",
     "apex/master_couplings_real_data_lab.py", ("P13",), "lab"),
    ("tomorrow_launch_manifest", "tomorrow_launch_manifest.json", "apex.tomorrow_launch_manifest.v1",
     "apex/tomorrow_launch_orchestrator.py", ("P08", "P09", "P16"), "manifest"),
)
_WAVE43_46_EVIDENCE_FILES: Dict[str, str] = {fname: key for key, fname, *_rest in _WAVE43_46_SNAPSHOTS}
_WAVE43_46_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
_SYNTHETIC_ORIGIN_MARKERS: Tuple[str, ...] = ("SYNTHETIC", "FIXTURE", "SAMPLE", "OFFLINE", "BENCHMARK", "SIMULATED")
# Verdict tokens a lab uses when its registered real-data test found an edge (anything else on real data is a recorded failure).
_LAB_EDGE_FIELDS: Tuple[str, ...] = ("survivors_count", "pass_bar_cleared_count", "sleeves_cleared_count", "real_data_backtests_passed")


def _lab_counters(obj: Mapping[str, Any]) -> Dict[str, int]:
    return {k: obj[k] for k in _LAB_EDGE_FIELDS if isinstance(obj.get(k), int) and not isinstance(obj.get(k), bool)}


def _classify_wave43_46(kind: str, obj: Mapping[str, Any]) -> Tuple[bool, str]:
    """(credited as state evidence, honest basis token) for one SEALED Wave 43-46 snapshot."""
    origin = str(obj.get("data_origin") or "").upper()
    status = str(obj.get("status") or "").upper()
    if kind == "recorder":
        if origin == "LIVE_PUBLIC" and status in ("OK", "PARTIAL"):
            return True, "LIVE_PUBLIC_RECORDING"
        return False, "NOT_A_LIVE_RECORDING"
    if kind == "desk":
        return (True, "FORWARD_SHADOW_TAPE_READ") if status in ("OK", "PARTIAL") else (False, "WAITING_FOR_WALLET_TAPE")
    if kind == "manifest":
        summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
        if summ.get("all_live_paths_currently_disarmed") is True:
            return True, "LAUNCH_MANIFEST_ALL_LIVE_PATHS_DISARMED"
        return False, "LAUNCH_MANIFEST_NOT_ALL_DISARMED"
    # lab
    if not origin or any(marker in origin for marker in _SYNTHETIC_ORIGIN_MARKERS):
        return False, "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"
    counters = _lab_counters(obj)
    found_edge = any(v > 0 for v in counters.values())
    return True, ("REAL_DATA_REGISTERED_RUN_EDGE_PENDING_FORWARD" if found_edge else "REAL_DATA_REGISTERED_RUN_RECORDED_FAILURE")


def _summarize_wave43_46(key: str, obj: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted ints, booleans and safe tokens only (never free text, never a measured price or a cap)."""
    s: Dict[str, Any] = {}
    for name in ("data_origin", "status", "overall_verdict", "evidence_grade", "promotion_claim"):
        tok = _safe_token(obj.get(name))
        if tok:
            s[name] = tok
    s.update(_lab_counters(obj))
    for name in ("grid_size", "couplings_evaluated", "couplings_registered", "sleeves_evaluated", "real_data_backtests_run", "site_count",
                 "events_total", "causal_proofs_passed"):
        if isinstance(obj.get(name), int) and not isinstance(obj.get(name), bool):
            s[name] = obj[name]
    if key == "tomorrow_launch_manifest":
        summ = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
        fleet = obj.get("zero_collateral_launch_fleet") if isinstance(obj.get("zero_collateral_launch_fleet"), Mapping) else {}
        lock = fleet.get("launch_lock") if isinstance(fleet.get("launch_lock"), Mapping) else {}
        for name in ("family_count", "zero_collateral_bot_count", "profitable_family_count", "zero_collateral_launch_ready_count",
                     "on_account_launch_ready_count", "incubating_shadow_only_count", "auto_blocked_bleeder_count"):
            if isinstance(summ.get(name), int) and not isinstance(summ.get(name), bool):
                s[name] = summ[name]
        if isinstance(summ.get("all_live_paths_currently_disarmed"), bool):
            s["all_live_paths_currently_disarmed"] = summ["all_live_paths_currently_disarmed"]
        for name in ("launch_lock_status", "kill_switch_verdict"):
            tok = _safe_token(summ.get(name))
            if tok:
                s[name] = tok
        if isinstance(lock.get("locked_file_count"), int) and isinstance(lock.get("expected_locked_file_count"), int):
            s["mev_lock_files"] = f"{lock['locked_file_count']}/{lock['expected_locked_file_count']}"
    return s


def load_wave43_46_snapshots(state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Read the 8 Wave 43-46 snapshots. Each -> {status: absent|sealed|unsealed|corrupt|too_large, seal_verified, credited, ...}.

    Credit needs the schema, the paper/shadow posture flags and the canonical SHA-256 seal (sorted keys, compact separators), and
    then what the snapshot itself proves (see ``_classify_wave43_46``): a synthetic-fallback lab or an offline catalog run is sealed
    but never credited, and a real-data lab that found no edge is credited as the registered run, never as an edge.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for key, fname, schema, engine, pillars, kind in _WAVE43_46_SNAPSHOTS:
        entry: Dict[str, Any] = {"key": key, "artifact": f"state/{fname}", "engine": _logical_name(engine), "pillars": list(pillars),
                                 "kind": kind, "status": "absent", "seal_verified": False, "credited": False, "credit_basis": None,
                                 "summary": {}}
        path = _safe_state_path(state_dir, fname) if state_dir is not None else None
        try:
            st = path.stat() if path is not None and path.is_file() else None
        except OSError:
            st = None
        if st is not None and st.st_size > MAX_STATE_JSON_BYTES:
            entry["status"] = "too_large"
        elif st is not None and path is not None:
            cache_key = (str(path), st.st_mtime_ns, st.st_size)
            cached = _WAVE43_46_CACHE.get(cache_key)
            if cached is None:
                text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
                try:
                    obj = _strict_json_loads(text) if text is not None else None
                except (ValueError, RecursionError):
                    obj = None
                cached = {"status": "corrupt", "seal_verified": False, "credited": False, "credit_basis": None, "summary": {}}
                if isinstance(obj, Mapping):
                    posture_ok = (obj.get("schema") == schema and obj.get("paper_shadow_only") is True
                                  and obj.get("live_order_capable") is False)
                    sealed = posture_ok and _seal_verified(obj)
                    credited, basis = _classify_wave43_46(kind, obj) if sealed else (False, None)
                    cached = {"status": "sealed" if sealed else "unsealed", "seal_verified": sealed, "credited": credited,
                              "credit_basis": basis, "summary": _summarize_wave43_46(key, obj) if sealed else {}}
                if len(_WAVE43_46_CACHE) > 64:
                    _WAVE43_46_CACHE.clear()
                _WAVE43_46_CACHE[cache_key] = cached
            entry.update(status=cached["status"], seal_verified=cached["seal_verified"], credited=cached["credited"],
                         credit_basis=cached["credit_basis"], summary=dict(cached["summary"]))
        out[key] = entry
    return out


# Wave 46-C: the remaining 5 of 10 standalone bots' Wave 44-A next-gen hot-path gates, cited on the pillar each bot serves. A gate is
# counted as wired only when the gate file exists, the bot's runner imports it (statically, or the PGA runner's guarded dynamic
# import) and the runner exports its gate-wiring function (read as text, never run).
_HOT_PATH_GATES_44A: Tuple[Tuple[str, str, str, str], ...] = (
    ("evm_hidden_edges_bot/revm_multibuilder_gate.mjs", "evm_hidden_edges_bot/hidden_edges_runner.mjs",
     "evaluateHiddenEdgeWithRevmGate", "P09"),
    ("univ4_fluid_bot/hook_safety_and_oev_gate.mjs", "univ4_fluid_bot/univ4_fluid_runner.mjs", "evaluateUniv4FluidWithHookOevGate", "P09"),
    ("oracle_rebase_bot/pendle_pyth_latency_gate.mjs", "oracle_rebase_bot/oracle_rebase_runner.mjs",
     "evaluateOracleRebaseWithLatencyGate", "P09"),
    ("pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs", "pga_gas_optimizer/pga_runner.mjs", "calibrateMultiChainNextgenGas", "P09"),
    ("stablecoin_depeg_bot/redemption_par_arb_gate.mjs", "stablecoin_depeg_bot/depeg_runner.mjs", "evaluateDepegWithRedemptionGate",
     "P15"),
)


def _source_text(root: Path, rel: str) -> Optional[str]:
    path = root / rel
    try:
        if path.is_symlink() or not path.is_file():
            return None
    except OSError:
        return None
    return _read_text_bounded(path)


def audit_hot_path_gates_44a(repo_root: Path) -> List[Dict[str, Any]]:
    """One row per Wave 44-A gate: present, imported by its runner, wiring function exported by the runner (wired)."""
    rows: List[Dict[str, Any]] = []
    for gate, runner, export, pid in _HOT_PATH_GATES_44A:
        gate_text = _source_text(repo_root, gate)
        runner_text = _source_text(repo_root, runner) or ""
        base = re.escape(gate.rsplit("/", 1)[-1])
        imported = re.search(r"""(?:from\s+|import\s*\(\s*)["']\./""" + base + r"""["']""", runner_text) is not None
        exported = re.search(r"export\s+(?:async\s+)?function\s+" + re.escape(export) + r"\b", runner_text) is not None
        rows.append({"gate": gate, "runner": runner, "pillar": pid, "present": gate_text is not None, "runner_imports_gate": imported,
                     "runner_exports_wiring": exported, "wired": bool(gate_text is not None and imported and exported)})
    return rows


# Wave 49 S2-A: 11/11 zero-capital bot Rust N-API kernel wiring audit (text check only, never runs Node).
# Covers all 6 core 13-kernel bots plus all 5 Wave 49 fleet_kernels/1 bots.
_NAPI_FLEET_WIRING_W49: Tuple[Tuple[str, str, str, str, str, str], ...] = (
    ("mev_bot", "mev_bot/v3/v3_local_sizer.mjs", "mev_bot/v3/v3_local_sizer.mjs", "mc_evm_v3_v4_quote", "core_13", "P09"),
    ("sui_mev_bot", "sui_mev_bot/deepbook_v3_prescreen.mjs", "sui_mev_bot/sui_keeper.mjs", "deepbook_v3_prescreen.mjs", "core_13", "P09"),
    ("sol_jito_bot", "sol_jito_bot/native_speed_kernels.mjs", "sol_jito_bot/sol_jito_runner.mjs", "native_speed_kernels.mjs", "core_13", "P08"),
    ("meme_jito_bot", "meme_jito_bot/native_shield_kernel.mjs", "meme_jito_bot/meme_jito_runner.mjs", "native_shield_kernel.mjs", "core_13", "P08"),
    ("stablecoin_depeg_bot", "stablecoin_depeg_bot/psm_depeg_scanner.mjs", "stablecoin_depeg_bot/depeg_runner.mjs", "psm_depeg_scanner.mjs", "core_13", "P15"),
    ("univ4_fluid_bot", "univ4_fluid_bot/univ4_fluid_runner.mjs", "univ4_fluid_bot/univ4_fluid_runner.mjs", "mc_evm_v3_v4_quote", "core_13", "P09"),
    ("oracle_rebase_bot", "oracle_rebase_bot/native_fleet_kernel.mjs", "oracle_rebase_bot/oracle_rebase_runner.mjs", "native_fleet_kernel.mjs", "fleet_kernels_1", "P09"),
    ("keepers_evm", "keepers_evm/native_fleet_kernels.mjs", "keepers_evm/keeper_runner.mjs", "native_fleet_kernels.mjs", "fleet_kernels_1", "P09"),
    ("evm_hidden_edges_bot", "evm_hidden_edges_bot/native_pga_kernel.mjs", "evm_hidden_edges_bot/hidden_edges_runner.mjs", "native_pga_kernel.mjs", "fleet_kernels_1", "P09"),
    ("pga_gas_optimizer", "pga_gas_optimizer/native_pga_kernel.mjs", "pga_gas_optimizer/pga_runner.mjs", "native_pga_kernel.mjs", "fleet_kernels_1", "P09"),
    ("hypercore_evm_arb", "hypercore_evm_arb/native_hypercore_kernel.mjs", "hypercore_evm_arb/hypercore_arb_runner.mjs", "native_hypercore_kernel.mjs", "fleet_kernels_1", "P09"),
)

_WAVE49_FRONTIER_MODULES: Tuple[Tuple[str, str], ...] = (
    ("F01", "apex/frontiers/f01_portfolio_margin.py"),
    ("F02", "apex/frontiers/f02_microstructure_l2.py"),
    ("F03", "apex/frontiers/f03_kimchi_arb.py"),
    ("F04", "apex/frontiers/f04_cme_weekend_gap.py"),
    ("F05", "apex/frontiers/f05_pendle_yield_rotator.py"),
    ("F06", "apex/frontiers/f06_launchpool_premarket.py"),
    ("F07", "apex/frontiers/f07_options_skew_gex.py"),
    ("F08", "apex/frontiers/f08_bridge_intent_solver.py"),
)
_FRONTIERS_V2_SUITE_FILE: str = "frontiers_v2_suite.json"
_FRONTIERS_V2_SUITE_SCHEMA: str = "apex.frontiers.suite.v2"
_FRONTIERS_V2_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}


def audit_rust_napi_fleet_wiring_w49(repo_root: Path) -> List[Dict[str, Any]]:
    """One row per zero-capital bot (11/11): N-API kernel file present and referenced by its runner (text-only)."""
    rows: List[Dict[str, Any]] = []
    for bot_id, kernel_file, runner_file, needle, group, pid in _NAPI_FLEET_WIRING_W49:
        kernel_text = _source_text(repo_root, kernel_file)
        runner_text = _source_text(repo_root, runner_file) or ""
        present = kernel_text is not None
        referenced = bool(runner_text) and (needle in runner_text)
        rows.append({
            "bot_id": bot_id,
            "kernel_file": kernel_file,
            "runner": runner_file,
            "napi_group": group,
            "pillar": pid,
            "present": present,
            "runner_wired": referenced,
            "wired": bool(present and referenced),
        })
    return rows


def _content_seal_verified(obj: Mapping[str, Any]) -> bool:
    """SHA-256 over the sorted compact JSON body without ``content_sha256`` equals ``content_sha256``."""
    claimed = obj.get("content_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False
    body = {k: v for k, v in obj.items() if k != "content_sha256"}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                                               allow_nan=False).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            continue
        if hmac.compare_digest(digest, claimed):
            return True
    return False


def _frontiers_v2_records(obj: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for rec in obj.get("frontiers") or []:
        if not isinstance(rec, Mapping) or not _safe_token(rec.get("frontier_id")):
            continue
        fid = str(rec["frontier_id"]).upper()
        honest = _safe_token(rec.get("honest_status"))
        res = rec.get("result") if isinstance(rec.get("result"), Mapping) else {}
        sharpe = _dec(res.get("oos_net_sharpe") if isinstance(res, Mapping) else None)
        out[fid] = {
            "built": True,
            "causal_proof_passed": rec.get("causal_proof_passed") is True,
            "honest_status": honest,
            "real_data_backtested": honest in ("REAL_DATA_VERIFIED", "REAL_DATA_RECORDED_FAILURE"),
            "real_lake_certified": honest == "REAL_DATA_VERIFIED",
            "edge_status": honest,
            "oos_net_sharpe": _q2(sharpe) if sharpe is not None else None,
        }
    return out


def load_frontiers_v2_suite_snapshot(state_dir: Optional[Path]) -> Dict[str, Any]:
    """Read & verify Wave 49-S5 ``state/frontiers_v2_suite.json`` (``apex.frontiers.suite.v2``, ``content_sha256``). Fail closed."""
    entry: Dict[str, Any] = {
        "key": "frontiers_v2_suite",
        "artifact": f"state/{_FRONTIERS_V2_SUITE_FILE}",
        "engine": "apex.frontiers.suite",
        "status": "absent",
        "seal_verified": False,
        "summary": {},
    }
    path = _safe_state_path(state_dir, _FRONTIERS_V2_SUITE_FILE) if state_dir is not None else None
    try:
        st = path.stat() if path is not None and path.is_file() else None
    except OSError:
        st = None
    if st is not None and st.st_size > MAX_STATE_JSON_BYTES:
        entry["status"] = "too_large"
        return entry
    if st is None or path is None:
        return entry
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _FRONTIERS_V2_CACHE.get(cache_key)
    if cached is None:
        text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
        try:
            obj = _strict_json_loads(text) if text is not None else None
        except (ValueError, RecursionError):
            obj = None
        cached = {"status": "corrupt", "seal_verified": False, "summary": {}}
        if isinstance(obj, Mapping):
            posture_ok = (
                obj.get("schema") == _FRONTIERS_V2_SUITE_SCHEMA
                and obj.get("paper_shadow_only") is True
                and obj.get("live_order_capable") is False
                and obj.get("viewer_safe") is True
                and obj.get("hard_lines_1_5_clean") is True
            )
            sealed = posture_ok and _content_seal_verified(obj)
            if sealed:
                summ_raw = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
                f_recs = _frontiers_v2_records(obj)
                cached = {
                    "status": "sealed",
                    "seal_verified": True,
                    "summary": {
                        "frontiers_total": _int_or_none(summ_raw.get("frontiers_total")) or len(f_recs),
                        "frontiers_built": _int_or_none(summ_raw.get("frontiers_built")) or len(f_recs),
                        "causal_proofs_passed": _int_or_none(summ_raw.get("causal_proofs_passed")) or sum(1 for r in f_recs.values() if r["causal_proof_passed"]),
                        "real_data_verified_count": len(summ_raw.get("real_data_verified_ids") or []),
                        "real_data_recorded_failure_count": len(summ_raw.get("real_data_recorded_failure_ids") or []),
                        "awaiting_external_venue_data_count": len(summ_raw.get("awaiting_external_venue_data_ids") or []),
                        "frontiers": f_recs,
                    },
                }
            else:
                cached = {"status": "unsealed", "seal_verified": False, "summary": {}}
        if len(_FRONTIERS_V2_CACHE) > 64:
            _FRONTIERS_V2_CACHE.clear()
        _FRONTIERS_V2_CACHE[cache_key] = cached
    entry.update(status=cached["status"], seal_verified=cached["seal_verified"], summary=dict(cached["summary"]))
    return entry


# Wave 50-5 / Wave 51 Capstone: declarative stdlib mirror of WAVE50_DOMAIN_EVIDENCE_MAP
# (apex/fund/lake_full_utilization_suite.py; never imported here so EVGA stays 100% stdlib-only).
_WAVE50_LAKE_CONSUMER: str = "apex/fund/lake_full_utilization_suite.py"
_WAVE50_RECORDER_MOD: str = "apex/fund/public_pillar_recorders.py"

WAVE50_DOMAIN_EVIDENCE_MAP: Dict[str, Dict[str, Any]] = {
    "h1_fresh": {"domain_key": "h1_fresh", "dataset_key": "data/h1_fresh", "pillar_id": "P02", "evidence_file": "p02_h1_fresh_grid_book.json", "schema": "apex.p02_h1_fresh_grid_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "etf": {"domain_key": "etf", "dataset_key": "data/etf", "pillar_id": "P06", "evidence_file": "p06_tradfi_gold_forward_book.json", "schema": "apex.p06_tradfi_gold_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "unlocks": {"domain_key": "unlocks", "dataset_key": "data/unlocks", "pillar_id": "P05", "evidence_file": "p05_events_forward_book.json", "schema": "apex.p05_events_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "binance_tradfi": {"domain_key": "binance_tradfi", "dataset_key": "data/binance_tradfi", "pillar_id": "P06", "evidence_file": "p06_tradfi_gold_forward_book.json", "schema": "apex.p06_tradfi_gold_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "binance_bvol": {"domain_key": "binance_bvol", "dataset_key": "data/binance_bvol", "pillar_id": "P04", "evidence_file": "p04_deribit_vol_surface.json", "schema": "apex.p04_deribit_vol_surface.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": _WAVE50_RECORDER_MOD},
    "live_paxg": {"domain_key": "live_paxg", "dataset_key": "data/live_paxg", "pillar_id": "P06", "evidence_file": "p06_tradfi_gold_forward_book.json", "schema": "apex.p06_tradfi_gold_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "listing_long": {"domain_key": "listing_long", "dataset_key": "data/listing_long", "pillar_id": "P05", "evidence_file": "p05_events_forward_book.json", "schema": "apex.p05_events_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "futures_delist": {"domain_key": "futures_delist", "dataset_key": "data/futures_delist", "pillar_id": "P05", "evidence_file": "p05_events_forward_book.json", "schema": "apex.p05_events_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "depth": {"domain_key": "depth", "dataset_key": "data/depth", "pillar_id": "P07", "evidence_file": "p07_l2_cascade_forward_book.json", "schema": "apex.p07_l2_cascade_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": _WAVE50_RECORDER_MOD},
    "m1": {"domain_key": "m1", "dataset_key": "data/m1", "pillar_id": "P07", "evidence_file": "p07_l2_cascade_forward_book.json", "schema": "apex.p07_l2_cascade_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": _WAVE50_RECORDER_MOD},
    "universe_ohlcv": {"domain_key": "universe_ohlcv", "dataset_key": "data/universe_ohlcv", "pillar_id": "P14", "evidence_file": "p14_hl_maker_residual_book.json", "schema": "apex.p14_hl_maker_residual_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
    "llama": {"domain_key": "llama", "dataset_key": "data/llama", "pillar_id": "P10", "evidence_file": "p10_defi_yield_router_book.json", "schema": "apex.p10_defi_yield_router_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": _WAVE50_RECORDER_MOD},
    "notices": {"domain_key": "notices", "dataset_key": "data/notices", "pillar_id": "P05", "evidence_file": "p05_events_forward_book.json", "schema": "apex.p05_events_forward_book.v1", "consumer_module": _WAVE50_LAKE_CONSUMER, "recorder_module": None},
}

_WAVE50_PILLAR_BOOK_SCHEMAS: Dict[str, str] = {
    "p02_h1_fresh_grid_book.json": "apex.p02_h1_fresh_grid_book.v1",
    "p04_deribit_vol_surface.json": "apex.p04_deribit_vol_surface.v1",
    "p05_events_forward_book.json": "apex.p05_events_forward_book.v1",
    "p06_tradfi_gold_forward_book.json": "apex.p06_tradfi_gold_forward_book.v1",
    "p07_l2_cascade_forward_book.json": "apex.p07_l2_cascade_forward_book.v1",
    "p10_defi_yield_router_book.json": "apex.p10_defi_yield_router_book.v1",
    "p11_weather_resolution_journal.json": "apex.p11_weather_resolution_journal.v1",
    "p14_hl_maker_residual_book.json": "apex.p14_hl_maker_residual_book.v1",
    "p15_peg_kimchi_episodes.json": "apex.p15_peg_kimchi_episodes.v1",
}

_WAVE50_51_MODULES: Tuple[str, ...] = (
    "apex/app/w50_truth_patches.py",
    "apex/fund/lake_full_utilization_suite.py",
    "apex/fund/public_pillar_recorders.py",
    "apex/fund/live_rail_promotion_matrix.py",
    "apex/fund/forward_books_universal_scorer.py",
)

_WAVE50_51_SUITES: Tuple[Tuple[str, str, str, str], ...] = (
    ("lake_full_utilization_suite", "lake_full_utilization_suite.json", "apex.fund.lake_full_utilization_suite.v1", "apex/fund/lake_full_utilization_suite.py"),
    ("live_rail_promotion_matrix", "live_rail_promotion_matrix.json", "apex.live_rail_promotion_matrix.v1", "apex/fund/live_rail_promotion_matrix.py"),
    ("forward_books_universal_ledger", "forward_books_universal_ledger.json", "apex.forward_books_universal_ledger.v1", "apex/fund/forward_books_universal_scorer.py"),
)
_WAVE50_BOOK_CACHE: Dict[Tuple[str, int, int], bool] = {}
_WAVE50_51_SUITE_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}


def _dual_seal_verified(obj: Mapping[str, Any]) -> bool:
    """Require BOTH ``snapshot_sha256`` and ``content_sha256`` present, equal, and matching canonical body."""
    s_sha = obj.get("snapshot_sha256")
    c_sha = obj.get("content_sha256")
    if not isinstance(s_sha, str) or not isinstance(c_sha, str) or len(s_sha) != 64 or len(c_sha) != 64:
        return False
    if not hmac.compare_digest(s_sha.lower(), c_sha.lower()):
        return False
    return _seal_verified(obj)


def _wave50_pillar_book_is_real_evidence(obj: Mapping[str, Any]) -> bool:
    """Reject synthetic, fallback, or non-live Wave 50 pillar books from counting as sealed real evidence."""
    if obj.get("is_live_data") is False:
        return False
    origin = str(obj.get("data_origin") or "").strip().upper()
    if not origin or any(marker in origin for marker in _SYNTHETIC_ORIGIN_MARKERS):
        return False
    cp = obj.get("causal_proof")
    if isinstance(cp, Mapping):
        for cp_key in ("proof_origin", "proof_input_origin"):
            cp_origin = str(cp.get(cp_key) or "").strip().upper()
            if cp_origin and any(marker in cp_origin for marker in _SYNTHETIC_ORIGIN_MARKERS):
                return False
    for vkey in ("overall_verdict", "evidence_grade", "verdict"):
        val = str(obj.get(vkey) or "").strip().upper()
        if "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE" in val:
            return False
    return True


def _wave50_pillar_book_sealed(state_dir: Optional[Path], fname: str) -> bool:
    """Fail-closed check: Wave 50 pillar evidence file exists on disk, parses strictly, matches schema, verifies dual seal, and is non-synthetic."""
    expected_schema = _WAVE50_PILLAR_BOOK_SCHEMAS.get(fname)
    if expected_schema is None or state_dir is None:
        return False
    path = _safe_state_path(state_dir, fname)
    try:
        st = path.stat() if path is not None and path.is_file() else None
    except OSError:
        st = None
    if st is None or path is None or st.st_size > MAX_STATE_JSON_BYTES:
        return False
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _WAVE50_BOOK_CACHE.get(cache_key)
    if cached is not None:
        return cached
    text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
    try:
        obj = _strict_json_loads(text) if text is not None else None
    except (ValueError, RecursionError):
        obj = None
    ok = bool(
        isinstance(obj, Mapping)
        and obj.get("schema") == expected_schema
        and obj.get("paper_shadow_only") is True
        and obj.get("live_order_capable") is False
        and _dual_seal_verified(obj)
        and _wave50_pillar_book_is_real_evidence(obj)
    )
    if len(_WAVE50_BOOK_CACHE) > 256:
        _WAVE50_BOOK_CACHE.clear()
    _WAVE50_BOOK_CACHE[cache_key] = ok
    return ok


def load_wave50_51_suite_snapshots(state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Read & verify the 3 dual-sealed Wave 50+51 master suite snapshots fail-closed."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, fname, schema, engine in _WAVE50_51_SUITES:
        entry: Dict[str, Any] = {
            "key": key,
            "artifact": f"state/{fname}",
            "engine": _logical_name(engine),
            "status": "absent",
            "seal_verified": False,
            "summary": {},
        }
        path = _safe_state_path(state_dir, fname) if state_dir is not None else None
        try:
            st = path.stat() if path is not None and path.is_file() else None
        except OSError:
            st = None
        if st is not None and st.st_size > MAX_STATE_JSON_BYTES:
            entry["status"] = "too_large"
            out[key] = entry
            continue
        if st is None or path is None:
            out[key] = entry
            continue
        cache_key = (str(path), st.st_mtime_ns, st.st_size)
        cached = _WAVE50_51_SUITE_CACHE.get(cache_key)
        if cached is None:
            text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
            try:
                obj = _strict_json_loads(text) if text is not None else None
            except (ValueError, RecursionError):
                obj = None
            cached = {"status": "corrupt", "seal_verified": False, "summary": {}}
            if isinstance(obj, Mapping):
                posture_ok = (
                    obj.get("schema") == schema
                    and obj.get("paper_shadow_only") is True
                    and obj.get("live_order_capable") is False
                )
                if key == "live_rail_promotion_matrix":
                    posture_ok = posture_ok and obj.get("arming_state") == "DISARMED_BY_DEFAULT"
                sealed = posture_ok and _dual_seal_verified(obj)
                if sealed:
                    summ_out: Dict[str, Any] = {}
                    if key == "lake_full_utilization_suite":
                        cp = obj.get("causal_proofs_summary") if isinstance(obj.get("causal_proofs_summary"), Mapping) else {}
                        summ_out = {
                            "domains_covered_count": _int_or_none(obj.get("domains_covered_count")) or 0,
                            "domains_targeted_count": _int_or_none(obj.get("domains_targeted_count")) or 13,
                            "causal_proofs_passed": _int_or_none(cp.get("passed_count")) or 0,
                            "all_causal_proofs_passed": cp.get("all_passed") is True,
                        }
                    elif key == "live_rail_promotion_matrix":
                        sr = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
                        summ_out = {
                            "active_strategies_count": _int_or_none(sr.get("active_strategies_count")) or 0,
                            "active_with_live_rail_count": _int_or_none(sr.get("active_with_live_rail_count")) or 0,
                            "live_rails_total_count": _int_or_none(sr.get("live_rails_total_count")) or 7,
                            "live_rails_disarmed_count": _int_or_none(sr.get("live_rails_disarmed_count")) or 7,
                            "retired_mapped_to_live_rail_count": _int_or_none(sr.get("retired_mapped_to_live_rail_count")) or 0,
                        }
                    elif key == "forward_books_universal_ledger":
                        sr = obj.get("summary") if isinstance(obj.get("summary"), Mapping) else {}
                        summ_out = {
                            "active_books_total": _int_or_none(sr.get("active_books_total")) or 0,
                            "books_scored_total": _int_or_none(sr.get("books_scored_total")) or 0,
                            "books_missing_forward_record": _int_or_none(sr.get("books_missing_forward_record")) or 0,
                            "retired_excluded_count": _int_or_none(sr.get("retired_excluded_count")) or 0,
                            "anomaly_flagged_count": _int_or_none(sr.get("anomaly_flagged_count")) or 0,
                        }
                    cached = {"status": "sealed", "seal_verified": True, "summary": summ_out}
                else:
                    cached = {"status": "unsealed", "seal_verified": False, "summary": {}}
            if len(_WAVE50_51_SUITE_CACHE) > 64:
                _WAVE50_51_SUITE_CACHE.clear()
            _WAVE50_51_SUITE_CACHE[cache_key] = cached
        entry.update(status=cached["status"], seal_verified=cached["seal_verified"], summary=dict(cached["summary"]))
        out[key] = entry
    return out


def _pillar_assets_present(root: Path, pid: str) -> List[str]:
    present: List[str] = []
    for rel in _PILLAR_ASSETS.get(pid, ()):
        try:
            path = root / rel
            if path.is_file() and not path.is_symlink():
                present.append(rel)
        except OSError:
            continue
    return present


def _evidence_present(state_dir: Optional[Path], rel: str, sealed: Mapping[str, Mapping[str, Any]],
                      recorded: Optional[Mapping[str, Mapping[str, Any]]] = None,
                      wave43_46: Optional[Mapping[str, Mapping[str, Any]]] = None) -> bool:
    """Existence for the classic evidence names; a verified seal for the 13 Wave 40-41 and 4 Wave 42-B snapshots; a verified seal
    AND what the snapshot proves (``credited``) for the 8 Wave 43-46 snapshots."""
    key = _SEALED_EVIDENCE_FILES.get(rel)
    if key is not None:
        return bool((sealed.get(key) or {}).get("seal_verified"))
    rkey = _RECORDER_EVIDENCE_FILES.get(rel)
    if rkey is not None:
        return bool(((recorded or {}).get(rkey) or {}).get("seal_verified"))
    wkey = _WAVE43_46_EVIDENCE_FILES.get(rel)
    if wkey is not None:
        entry = (wave43_46 or {}).get(wkey) or {}
        return bool(entry.get("seal_verified") and entry.get("credited"))
    return _state_exists(state_dir, rel)


def _ml_feature_store_domain_map(root: Path) -> Dict[str, str]:
    """dataset key -> feature family, read from the feature store's ``DATA_LAKE_DOMAIN_SPECS`` literal by AST (never imported)."""
    text = _read_text_bounded(root / "apex" / "features" / "frontier_feature_store.py")
    if text is None:
        return {}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) and node.targets else None)
        if isinstance(target, ast.Name) and target.id == "DATA_LAKE_DOMAIN_SPECS" and node.value is not None:
            try:
                specs = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                return {}
            out: Dict[str, str] = {}
            for row in specs if isinstance(specs, tuple) else ():
                if isinstance(row, tuple) and len(row) == 3 and all(isinstance(x, str) for x in row) and _safe_token(row[2]):
                    out[row[0]] = row[2]
            return out
    return {}


def _get(obj: Any, *path: str) -> Any:
    cur = obj
    for key in path:
        if not isinstance(cur, Mapping) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _int_or_none(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _bool_or_none(v: Any) -> Optional[bool]:
    return v if isinstance(v, bool) else None


def _int_map(v: Any) -> Optional[Dict[str, int]]:
    if not isinstance(v, Mapping):
        return None
    out = {str(k)[:48]: x for k, x in v.items() if isinstance(x, int) and not isinstance(x, bool) and _safe_token(str(k))}
    return dict(sorted(out.items())) or None


def _summarize_artifact(key: str, obj: Mapping[str, Any]) -> Dict[str, Any]:
    """Whitelisted, viewer-safe digest of one state artifact (never copies free text)."""
    s: Dict[str, Any] = {}
    schema = _safe_token(obj.get("schema"))
    origin = _safe_token(obj.get("data_origin"))
    if schema:
        s["schema"] = schema
    if origin:
        s["data_origin"] = origin
    if key == "fleet_live_audit":
        oss = _get(obj, "operating_stance_summary") or {}
        for name in ("live_capable_modules", "paper_shadow_modules", "disarmed_bot_modules", "oms_switches_enabled",
                     "oms_switches_total", "total_modules_scanned"):
            v = _int_or_none(oss.get(name)) if isinstance(oss, Mapping) else None
            if v is not None:
                s[name] = v
        for name in ("oms_all_ship_off", "hard_lines_all_enforced"):
            b = _bool_or_none(oss.get(name)) if isinstance(oss, Mapping) else None
            if b is not None:
                s[name] = b
        rust = _get(obj, "rust_hot_path") or {}
        if isinstance(rust, Mapping):
            n = _int_or_none(rust.get("active_rust_kernels_count"))
            if n is not None:
                s["active_rust_kernels_count"] = n
            b = _bool_or_none(rust.get("hot_path_wired"))
            if b is not None:
                s["rust_hot_path_wired"] = b
            groups = rust.get("kernel_groups")
            if isinstance(groups, Mapping):
                s["rust_kernel_groups"] = {str(g)[:32]: len(v) for g, v in sorted(groups.items()) if isinstance(v, Mapping) and _safe_token(str(g))}
        lock = _get(obj, "mev_launch_lock") or {}
        if isinstance(lock, Mapping):
            ratio = _safe_token(lock.get("files_verified_ratio"))
            if ratio:
                s["mev_lock_files_verified_ratio"] = ratio
        fleet = _get(obj, "standalone_fleet") or {}
        if isinstance(fleet, Mapping):
            for name in ("disarmed_bots_verified", "present_bots", "total_bots_expected"):
                v = _int_or_none(fleet.get(name))
                if v is not None:
                    s[name] = v
            b = _bool_or_none(fleet.get("all_disarmed_ready"))
            if b is not None:
                s["all_disarmed_ready"] = b
    elif key == "universal_strategy_registry":
        summ = _get(obj, "summary") or {}
        if isinstance(summ, Mapping):
            for name in ("total_modules", "active_strategy_count", "curated_count"):
                v = _int_or_none(summ.get(name))
                if v is not None:
                    s[name] = v
            bs = _int_map(summ.get("by_status"))
            if bs:
                s["by_status"] = bs
    elif key == "paper_book_health_audit":
        h = _safe_token(obj.get("active_fleet_health"))
        if h:
            s["active_fleet_health"] = h
        bc = _int_map(obj.get("bucket_counts"))
        if bc:
            s["bucket_counts"] = bc
    elif key == "master_fund_ab":
        for study in ("study_1_summary", "study_2_summary"):
            blk = _get(obj, study) or {}
            if isinstance(blk, Mapping):
                s[study] = {k: v for k, v in {
                    "bars_passed": _int_or_none(blk.get("bars_passed")),
                    "bars_total": _int_or_none(blk.get("bars_total")),
                    "verdict": _safe_token(blk.get("verdict")),
                }.items() if v is not None}
        meta = _get(obj, "study_3_meta") or {}
        if isinstance(meta, Mapping):
            s["study_3_meta"] = {k: v for k, v in {
                "bars_passed": _int_or_none(meta.get("bars_passed")),
                "bars_total": _int_or_none(meta.get("bars_total")),
                "ab_superiority_confirmed": _bool_or_none(meta.get("ab_superiority_confirmed")),
            }.items() if v is not None}
        rt = _int_or_none(obj.get("registry_trials"))
        if rt is not None:
            s["registry_trials"] = rt
    elif key == "cross_exchange_edge_matrix":
        n = _int_or_none(obj.get("edge_count"))
        if n is not None:
            s["edge_count"] = n
        av = obj.get("active_venues")
        if isinstance(av, list):
            s["active_venue_count"] = len(av)
    elif key == "secrets_frontier_live":
        for name in ("engines_total", "engines_verified_count"):
            v = _int_or_none(obj.get(name))
            if v is not None:
                s[name] = v
    elif key == "composable_pod_stack":
        preset = _safe_token(obj.get("preset")) or _safe_token(_get(obj, "active_cycle", "preset"))
        if preset:
            s["preset"] = preset
        ap = obj.get("available_presets")
        if isinstance(ap, list):
            s["available_preset_count"] = len(ap)
    elif key == "venue_measurements":
        kp = _dec(_get(obj, "upbit_kimchi", "premium_bp"))
        if kp is not None:
            s["upbit_kimchi_premium_bp"] = _q2(kp)
        pd = _dec(_get(obj, "hl_stable_peg", "peg_deviation_bp"))
        if pd is not None:
            s["hl_stable_peg_deviation_bp"] = _q2(pd)
        prov = _get(obj, "recorders_provenance")
        if isinstance(prov, Mapping):
            clean = {str(k)[:48]: _safe_token(v) for k, v in sorted(prov.items()) if _safe_token(str(k)) and _safe_token(v)}
            if clean:
                s["recorders_provenance"] = clean
    return s


def load_state_artifacts(state_dir: Optional[Path]) -> Dict[str, Dict[str, Any]]:
    """Read the nine whitelisted artifacts. Returns key -> {status, summary, logical_name}."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, fname in _STATE_ARTIFACTS:
        entry: Dict[str, Any] = {"artifact": f"state/{fname}", "status": "absent", "summary": {}}
        path = _safe_state_path(state_dir, fname) if state_dir is not None else None
        if path is not None:
            try:
                exists = path.is_file()
                size = path.stat().st_size if exists else 0
            except OSError:
                exists, size = False, 0
            if exists and size > MAX_STATE_JSON_BYTES:
                entry["status"] = "too_large"
            elif exists:
                text = _read_text_bounded(path, MAX_STATE_JSON_BYTES)
                try:
                    obj = _strict_json_loads(text) if text is not None else None
                except (ValueError, RecursionError):
                    obj = None
                if isinstance(obj, Mapping):
                    entry["status"] = "ok"
                    entry["summary"] = _summarize_artifact(key, obj)
                else:
                    entry["status"] = "corrupt"
        out[key] = entry
    return out


# ---------------------------------------------------------------------------
# Catalogues (curated, honest, plain English; the auditor verifies and may downgrade)
# ---------------------------------------------------------------------------
def _ds(rel: str, engines: Sequence[str], evidence: Sequence[str], exploited: bool, note: str) -> Dict[str, Any]:
    return {"key": f"data/{rel}", "rel": rel, "engines": tuple(engines), "evidence": tuple(evidence),
            "exploited_claim": exploited, "note": note}


_DATASETS: Tuple[Dict[str, Any], ...] = (
    _ds("archive/futures_um",
        ("apex/data/hourly.py", "apex/data/perp_universe.py", "apex/data/perp_ohlcv.py", "apex/vol_band.py", "apex/carry_timing.py"),
        ("paper",), True,
        "The 30-coin Binance USD-M 1h lake (monthly archives, up to 57 months from 2022-01): the backbone of trend, band and carry research. "
        "Real forward paper books run on it, and Wave 50-5 cross-checks it against fresh 1h bars."),
    _ds("live_hl",
        ("apex/desk/analyst.py", "apex/carry_sameday_and_glide_study.py", "apex/desk/desk.py"),
        ("paper",), True,
        "Hyperliquid own-venue 1h bars plus hourly funding for 30 coins: the exact venue we trade, so the cleanest cost-realistic research tape."),
    _ds("h1_fresh", ("apex/data/hourly.py", _WAVE50_LAKE_CONSUMER), (WAVE50_DOMAIN_EVIDENCE_MAP["h1_fresh"]["evidence_file"],), True,
        "Fresh 1h parquet pulls wired into Wave 50-5 P02 grid book and archive cross-check (requires sealed p02_h1_fresh_grid_book.json on disk)."),
    _ds("funding",
        ("apex/data/funding.py", "apex/carry_sameday_and_glide_study.py", "apex/strategies/funding_dispersion_carry.py"),
        ("funding_basis.json",), True,
        "Cross-venue funding history (Binance-led) used to price funding dispersion and carry timing against Hyperliquid hourly funding."),
    _ds("funding_raw",
        ("apex/cap_switch.py", "apex/cross_venue.py", "apex/fund/unified_real_tape_stack.py"),
        ("funding_basis.json",), True,
        "888 raw funding parquets: the funding-dispersion and snapback evidence base; already feeds carry and cross-venue engines."),
    _ds("binance_spot",
        ("apex/carry.py", "apex/strategies/spot_perp_basis.py", "apex/data/cross.py"),
        ("funding_basis.json",), True,
        "775 spot parquets that pair with the funding lake for spot-perp cash-and-carry basis; wired into carry and basis engines."),
    _ds("etf", ("apex/roc_reset.py", "apex/perp_book.py", "apex/strategies/macro_cross_asset_alpha.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["etf"]["evidence_file"],), True,
        "Daily commodity/macro ETF history wired into Wave 50-5 P06 TradFi/gold forward paper book (requires sealed p06_tradfi_gold_forward_book.json)."),
    _ds("etf_live", ("apex/fund/macro_shadow.py", "apex/fund/market_regime_specialist_matrix.py", "apex/roc_reset.py"),
        ("paper",), True,
        "Live ETF recorder that feeds the macro shadow and regime matrix on paper."),
    _ds("unlocks", ("apex/data/unlocks.py", "apex/strategies/meme_listing_unlock_alpha.py", "apex/lockup_short.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["unlocks"]["evidence_file"],), True,
        "Public token-unlock schedules for roughly 330 tokens (early lockup-short missed the top deflated-Sharpe gate) now wired into Wave 50-5 P05 unified event forward paper book (requires sealed p05_events_forward_book.json)."),
    _ds("xyz", ("apex/hl_xyz.py", "apex/xyz_orb.py", "apex/strategies/hip3_weekend_gap_arb.py"),
        ("xyz_orb",), True,
        "HIP-3 xyz equity, commodity and gold perp history: the 24/7 proxy for TradFi that closed cash markets cannot offer."),
    _ds("binance_tradfi", ("apex/data/cross.py", "apex/fund/omni_market_unified_stack.py", "apex/strategies/builder_markets_super_engine.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["binance_tradfi"]["evidence_file"],), True,
        "Binance TradFi perp history (stocks, metals, oil) wired into Wave 50-5 P06 forward paper book (requires sealed p06_tradfi_gold_forward_book.json)."),
    _ds("binance_bvol", ("apex/data/bvol.py", "apex/move_fade.py", "apex/strategies/onchain_defi_vrp_events_engine.py", _WAVE50_LAKE_CONSUMER, _WAVE50_RECORDER_MOD),
        (WAVE50_DOMAIN_EVIDENCE_MAP["binance_bvol"]["evidence_file"],), True,
        "Binance BVOL implied-vol index history merged with zero-key Deribit option surface in Wave 50-5 P04 (requires sealed p04_deribit_vol_surface.json)."),
    _ds("live_paxg", ("apex/fund/estate_shadow.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["live_paxg"]["evidence_file"],), True,
        "PAXG tokenised-gold series wired into Wave 50-5 P06 cross-asset gold forward paper book (requires sealed p06_tradfi_gold_forward_book.json)."),
    _ds("listing_long", ("apex/listing_long.py", "apex/futures_delist.py", "apex/data/notices.py", "apex/hl_edge.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["listing_long"]["evidence_file"],), True,
        "Roughly 9.7k files of listing-event tape wired into Wave 50-5 P05 survivorship-free event book (requires sealed p05_events_forward_book.json)."),
    _ds("futures_delist", ("apex/futures_delist.py", "apex/fund/benchmark_certifier.py", "apex/fund/pareto_capital_allocator.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["futures_delist"]["evidence_file"],), True,
        "About 3.3k files of delisted-perp history wired into Wave 50-5 P05 survivorship-free event book (requires sealed p05_events_forward_book.json)."),
    _ds("depth", ("apex/data/depth.py", "apex/strategies/l2_depth_maker_mm_super_engine.py", "apex/hl_depth.py", _WAVE50_LAKE_CONSUMER, _WAVE50_RECORDER_MOD),
        (WAVE50_DOMAIN_EVIDENCE_MAP["depth"]["evidence_file"],), True,
        "555 coins of Binance order-book depth summaries (NOT tick-level L2) paired with HL L2 snapshot in Wave 50-5 P07 cascade book (requires sealed p07_l2_cascade_forward_book.json)."),
    _ds("m1", ("apex/scalp1m.py", "apex/deep1m.py", "apex/m1search.py", "apex/combine_test.py", _WAVE50_LAKE_CONSUMER, _WAVE50_RECORDER_MOD),
        (WAVE50_DOMAIN_EVIDENCE_MAP["m1"]["evidence_file"],), True,
        "1-minute bars with taker-buy volume (standalone 1m scalping loses to taker fees) wired into Wave 50-5 P07 fee-aware cascade-follow forward book (requires sealed p07_l2_cascade_forward_book.json)."),
    _ds("universe_ohlcv", ("apex/data/perp_ohlcv.py", "apex/factor_zoo.py", "apex/fund/omni_market_unified_stack.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["universe_ohlcv"]["evidence_file"],), True,
        "900 files of wide-universe OHLCV wired into Wave 50-5 P14 HL-tradable maker-only residual book (requires sealed p14_hl_maker_residual_book.json)."),
    _ds("llama", ("apex/data/cross.py", "apex/data/fees.py", "apex/hl_supply.py", "apex/treasury_yield_engine.py", _WAVE50_LAKE_CONSUMER, _WAVE50_RECORDER_MOD),
        (WAVE50_DOMAIN_EVIDENCE_MAP["llama"]["evidence_file"],), True,
        "Public DeFi stablecoin-supply and TVL series wired into Wave 50-5 P10 net-yield router book (requires sealed p10_defi_yield_router_book.json)."),
    _ds("notices", ("apex/data/notices.py", "apex/hl_notice.py", "apex/futures_delist.py", _WAVE50_LAKE_CONSUMER),
        (WAVE50_DOMAIN_EVIDENCE_MAP["notices"]["evidence_file"],), True,
        "242 saved exchange notice bodies wired into Wave 50-5 P05 unified event forward book (requires sealed p05_events_forward_book.json)."),
)
_DATASET_BY_KEY: Dict[str, Dict[str, Any]] = {d["key"]: d for d in _DATASETS}


def _pillar(pid: str, name: str, domain: str, target: str, weight: str, engines: Sequence[str], live: Sequence[str],
            datasets: Sequence[str], evidence: Sequence[str], covered: str, missed: str, upgrade: str) -> Dict[str, Any]:
    return {"pillar_id": pid, "name": name, "domain": domain, "target": target, "weight": Decimal(weight),
            "engines": tuple(engines), "live_engines": tuple(live), "datasets": tuple(f"data/{d}" for d in datasets),
            "evidence": tuple(evidence), "covered": covered, "missed": missed, "upgrade": upgrade}


_LIVE_CORE: Tuple[str, ...] = (
    "apex/live/hl_core_exec.py", "apex/live/mainnet.py", "apex/live/stack_exec.py", "apex/live/order_gate.py",
    "apex/live/exch_stops.py", "apex/live/reconcile.py", "apex/live/inflight.py", "apex/desk/execution.py",
)

_PILLARS: Tuple[Dict[str, Any], ...] = (
    _pillar(
        "P01", "Hyperliquid Core Perps (Trend / Carry / Weekend Fade / Funding Mechanics)", "Hyperliquid perps",
        STATUS_LIVE_CAPABLE_DISARMED, "1.80",
        ("apex/strategies/funding_mechanics.py", "apex/strategies/funding_persistence.py", "apex/carry.py", "apex/carry_timing.py",
         "apex/carry_sameday_and_glide_study.py", "apex/fade_forward.py", "apex/fade_cross_only.py", "apex/vol_band.py",
         "apex/band_sizing.py", "apex/hl_edge.py", "apex/fund/ma_trend.py", "apex/sweep_14c_closure_engine.py",
         "apex/strategies/w49_14c_closure_suite.py"),
        _LIVE_CORE, ("live_hl", "funding", "funding_raw", "archive/futures_um"),
        ("fleet_live_audit.json", "master_fund_ab.json", "universal_strategy_registry.json", "paper", "sweep_14c_closure.json"),
        "The only pillar with a complete live path in code: order gate, idempotent client ids, exchange-side stops, reconciliation and in-flight "
        "tracking, plus registered carry, band-trend and weekend-fade books running forward on paper. Costs, funding and rounding are modelled.",
        "Mainnet ships disarmed (arming is the owner's act; the order-management switches ship in the owner's signed launch posture, and a "
        "switch arms nothing), so nothing here has earned live money. "
        "The master-fund A/B cannot yet claim superiority, and Hyperliquid funding carry is capacity-bound and modest per dollar.",
        "Run the owner-approved testnet-to-mainnet graduation ladder on the proven sleeves only and publish the realised-vs-modelled slippage gap."),
    _pillar(
        "P02", "Intraday 1h/15m Multi-Coin Momentum, Breakout & Micro-Mean-Reversion", "Perps intraday",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.60",
        ("apex/alpha/intraday_breadth_engine.py", "apex/alpha/asia_breakout.py", "apex/alpha/fast_hull.py", "apex/alpha/frama_regime.py",
         "apex/alpha/trend_vt.py", "apex/scalp1m.py", "apex/deep1m.py", "apex/m1search.py", "apex/vwap_ema.py", "apex/lvn_reject.py",
         "apex/smc.py", "apex/strategies/microstructure_alpha.py", "apex/strategies/lead_lag_micro_alpha.py",
         "apex/shizu_plus_alpha_lab.py", "apex/p02_intraday_1h_grid_lab.py", "apex/fund/lake_full_utilization_suite.py"),
        (), ("archive/futures_um", "live_hl", "h1_fresh", "m1", "universe_ohlcv"),
        ("paper", "paper_book_health_audit.json", "shizu_plus_alpha_lab.json", "p02_intraday_1h_grid.json"),
        "A wide engine family (breakouts, hull and FRAMA regimes, session and 1-minute searches) with four early paper-book sleeves ticking "
        "forward on real data, backed by the huge 30-coin, up-to-57-month 1h lake.",
        "The 30-coin, up-to-57-month 1h lake is the largest unmined asset on the PC: no single registered, fee-aware, purged walk-forward verdict "
        "covers every momentum, breakout and micro-mean-reversion family across it. Fresh 1h pulls are not wired in, and none of this has a live path.",
        "Register one pre-declared grid across the whole lake with DSR/PBO and purged walk-forward, then promote only survivors to the paper fleet."),
    _pillar(
        "P03", "Cross-Exchange Funding Dispersion & Spot-Perp Cash-and-Carry Basis", "Funding and basis",
        STATUS_COVERED_REAL_DATA_VERIFIED, "1.70",
        ("apex/strategies/funding_dispersion_carry.py", "apex/strategies/spot_perp_basis.py", "apex/strategies/basis_term_structure.py",
         "apex/cross_venue.py", "apex/fund/cross_venue_funding_arb_engine.py", "apex/funding_basis_engine.py", "apex/cross_exchange_edge_loophole_matrix.py",
         "apex/cap_switch.py", "apex/detective_funding_loops.py", "apex/detective_file_h1_h16_engine.py",
         "apex/detective_h1_h16.py"),
        (), ("funding_raw", "binance_spot", "funding", "live_hl"),
        ("funding_basis.json", "cross_exchange_edge_matrix.json", "paper", "detective_file_h1_h16.json"),
        "Built on 888 raw funding parquets and 775 spot parquets with real measured data, a funding-basis engine and a cross-exchange edge matrix "
        "that prices every leg after fees, funding and rounding.",
        "Coverage is evidence of research, not of income: only Hyperliquid and Binance spot legs are reachable from this PC, so other venue legs "
        "stay paper or shadow until each account and regional access is provisioned by the owner. Net edges in the matrix are model estimates.",
        "Provision one additional compliant venue account (owner act), then forward-record the dispersion leg against the model for 28 days."),
    _pillar(
        "P04", "Volatility Risk Premium (BVOL vs Realized) & Options Box Financing (R1/R2)", "Vol and rates",
        STATUS_PARTIAL_OFFLINE_ONLY, "1.30",
        ("apex/vol_premium.py", "apex/vol_premium_catbond.py", "apex/vol_surface_engine.py", "apex/options_hedger_engine.py",
         "apex/strategies/options_vol_surface.py", "apex/strategies/onchain_defi_vrp_events_engine.py", "apex/strategies/rough_vol_variance_arb.py",
         "apex/strategies/vol_dispersion_rv.py", "apex/options/vol_surface_tail_hedge.py", "apex/rates/usd_rate_map.py",
         "apex/live_public_recorders_frontier.py", "apex/frontiers/f07_options_skew_gex.py",
         "apex/fund/lake_full_utilization_suite.py", "apex/fund/public_pillar_recorders.py"),
        (), ("binance_bvol",),
        ("usd_rate_map.json", "vol_surface.json", "options_hedger.json", "deribit_options_live.json"),
        "An implied-vs-realized volatility framework, a vol-surface engine, tail-hedge overlay, the R1 USD rate-map recorder that prices "
        "box-financing against crypto carry, and the Wave 42-B zero-key Deribit BTC/ETH chain recorder (ATM term structure, 25-delta "
        "skew proxy and the cheapest liquid put wing).",
        "Option chains are only as deep as the recorder's own history: until the Deribit tape accumulates, only a couple of BVOL index "
        "series exist on disk, and the R2 box-financing trade needs a brokerage or Deribit account that does not exist yet. The headline "
        "financing spread is a model output; nothing is executable.",
        "Start a read-only Deribit chain and skew recorder so the vol-surface engine runs on real quotes before any account is opened."),
    _pillar(
        "P05", "Token Unlocks (~330 tokens), New Listings & Delisting Structural Events", "Event structure",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.50",
        ("apex/lockup_short.py", "apex/listing_long.py", "apex/futures_delist.py", "apex/buy_the_breakers.py", "apex/hl_notice.py",
         "apex/event_blacklist.py", "apex/data/unlocks.py", "apex/data/notices.py", "apex/strategies/meme_listing_unlock_alpha.py",
         "apex/strategies/spot_basis_notices_delist_alpha.py", "apex/strategies/event_structural_alpha.py",
         "apex/p05_unified_event_book.py", "apex/frontiers/f06_launchpool_premarket.py", "apex/fund/lake_full_utilization_suite.py"),
        (), ("unlocks", "listing_long", "futures_delist", "notices", "llama"),
        ("paper", "p05_unified_event_book.json"),
        "The richest event tape on disk (unlock schedules, about 9.7k listing files, about 3.3k delisting files, 242 notices) with studies for "
        "unlock shorts, listing longs and delist forced-selling already coded.",
        "The unlock_short study survived its holdout but missed the top deflated-Sharpe gate, buy_the_breakers failed measurement, and none of the "
        "event engines has a live reaction path or a fee-aware forward book at scale.",
        "Combine unlock, listing and delist signals into one registered event book and run it forward on paper with borrow and funding costs."),
    _pillar(
        "P06", "TradFi / HIP-3 xyz Equity-Commodity-Gold Perps & Global Macro ETF Rotation", "TradFi on-chain",
        STATUS_COVERED_REAL_DATA_VERIFIED, "1.60",
        ("apex/hl_xyz.py", "apex/xyz_mm.py", "apex/xyz_mom.py", "apex/xyz_orb.py", "apex/strategies/hip3_weekend_gap_arb.py",
         "apex/strategies/index_rebalance_xyz.py", "apex/strategies/macro_cross_asset_alpha.py", "apex/strategies/xyz_clientele_tug.py",
         "apex/strategies/hip3_corporate_action_guard.py", "apex/fund/xyz_shadow.py", "apex/fund/macro_shadow.py", "apex/tv_gold.py",
         "apex/mt5_demo_desk.py", "apex/frontiers/f04_cme_weekend_gap.py", "apex/fund/lake_full_utilization_suite.py"),
        (), ("xyz", "binance_tradfi", "etf", "etf_live", "live_paxg"),
        ("xyz_orb", "paper", "universal_strategy_registry.json", "mt5_demo_desk.json"),
        "Real xyz, Binance TradFi and ETF history with a weekend-gap, opening-range, momentum and market-making family and a corporate-action "
        "guard; xyz opening-range and ETF macro shadows tick forward on live public feeds.",
        "Capacity is thin and weekend fades are crowded; the PAXG series is one file and the daily ETF history has no registered forward book. "
        "Nothing here is wired to live capital yet.",
        "Promote the best xyz sleeve to the live ladder at tiny size once its forward record clears its pre-registered bar."),
    _pillar(
        "P07", "Liquidation Cascades (O2/O4), Squeeze Radar & L2 Orderbook Depth (555 coins)", "Liquidations and depth",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.50",
        ("apex/liq_squeeze_radar.py", "apex/liq_desk/cascade_and_radar.py", "apex/liq_desk/o1_liquidator_shadow.py",
         "apex/liq_desk/o2_o4_cascade_and_radar.py", "apex/liq_desk/o3_oracle_lag_analyzer.py", "apex/cascade_fade.py",
         "apex/strategies/liquidation_cascade.py", "apex/strategies/liq_map.py", "apex/alpha/liquidation_cascade_rebound.py",
         "apex/strategies/hlp_liquidation_oi_flow_alpha.py", "apex/hl_depth.py", "apex/strategies/l2_depth_maker_mm_super_engine.py",
         "apex/adl.py", "apex/firepit_preliq_evc_engine.py", "apex/desk/intafaced_mm_engine.py",
         "apex/frontiers/f02_microstructure_l2.py", "apex/fund/lake_full_utilization_suite.py", "apex/fund/public_pillar_recorders.py"),
        (), ("depth", "live_hl"),
        ("liq_squeeze_radar.json", "liq_map", "firepit_preliq_evc.json", "intafaced_mm_desk.json"),
        "A squeeze radar, cascade-fade and liquidation-map stack, an L2 depth maker engine and a pre-liquidation scanner, all running on real "
        "public liquidation and book data.",
        "The 555-coin depth lake is sampled about every fifth day, so it is a regime filter rather than a microstructure tape; a tick-level L2 "
        "recorder has not accumulated enough history to certify any cascade edge, and the radar signals are paper-only.",
        "Let the live L2 recorder accumulate, then pre-register the cascade-fade rule against it with fee-aware fills before any size."),
    _pillar(
        "P08", "Solana Atomic MEV, Jito BAM 20ms & Kamino Flash (5 Native Rust Kernels)", "Solana MEV",
        STATUS_LIVE_CAPABLE_DISARMED, "1.40",
        ("apex/strategies/solana_atomic_arb.py", "apex/fund/solana_jito_bubloo_extractor.py", "apex/fund/onchain_mev_scanner.py",
         "apex/atomic_flash_loan_engine.py", "apex/nextgen_zero_cap_infra_kit.py", "sol_jito_bot/alt_shredstream_adapter.mjs"),
        ("sol_jito_bot/", "meme_jito_bot/"), (),
        ("solana_speed_stack.json", "fleet_live_audit.json", "atomic_flash_loan_engine.json", "nextgen_zero_cap_infra_kit.json",
         "tomorrow_launch_manifest.json"),
        "Disarmed Solana bots with Jito tip and leader controllers, route-graph and pool-discovery engines, lending-liquidation and LST scanners, "
        "a quote-parity canary and five native Rust AMM quote kernels.",
        "Realised on-chain profit is not claimed anywhere in this audit, the Rust hot path is registered but not wired into the live loop, and "
        "everything needs owner-provisioned keys, RPC and funding before it can touch mainnet.",
        "Wire the Rust quote kernels into the shadow loop, run it against live slots for a measured hit-rate, and only then request an owner arming decision."),
    _pillar(
        "P09", "EVM, HyperEVM & Sui Multi-Chain Atomic Arb, Flash Loans & OFA Solver (5 Rust Kernels + 18/18 MEV Lock)", "EVM MEV",
        STATUS_LIVE_CAPABLE_DISARMED, "1.40",
        ("apex/strategies/flashloan_arb.py", "apex/strategies/flashloan_master_engine.py", "apex/strategies/flashloan_safety_verifier.py",
         "apex/strategies/hyperevm_arb.py", "apex/strategies/intent_rfq_solver.py", "apex/mev_profit_optimizer.py",
         "apex/multichain_mev_venue_scorer.py", "apex/sui_ptb_zero_contract_engine.py", "apex/univ4_and_fluid_flash_engine.py",
         "apex/atomic_flash_loan_engine.py", "apex/nextgen_zero_cap_infra_kit.py", "sui_mev_bot/gas_coin_pool_n16.mjs",
         "hypercore_evm_arb/corewriter_async_buffer.mjs", "keepers_evm/flashblocks_timeboost_router.mjs",
         "evm_hidden_edges_bot/revm_multibuilder_gate.mjs", "univ4_fluid_bot/hook_safety_and_oev_gate.mjs",
         "oracle_rebase_bot/pendle_pyth_latency_gate.mjs", "pga_gas_optimizer/flashblocks_timeboost_calibrator.mjs",
         "evm_hidden_edges_bot/native_pga_kernel.mjs", "hypercore_evm_arb/native_hypercore_kernel.mjs",
         "keepers_evm/native_fleet_kernels.mjs", "oracle_rebase_bot/native_fleet_kernel.mjs",
         "pga_gas_optimizer/native_pga_kernel.mjs", "deploy/benchmark_rust_napi_fleet.mjs",
         "apex/frontiers/f08_bridge_intent_solver.py"),
        ("mev_bot/", "hypercore_evm_arb/", "sui_mev_bot/", "keepers_evm/", "evm_hidden_edges_bot/"), (),
        ("multichain_mev_venues.json", "fleet_live_audit.json", "atomic_flash_loan_engine.json", "nextgen_zero_cap_infra_kit.json",
         "tomorrow_launch_manifest.json"),
        "A sealed, launch-locked EVM executor and keeper set, HyperEVM and Sui bots, a flash-loan family with a safety verifier, an intent solver "
        "and five multichain Rust AMM kernels; every bot ships disarmed.",
        "No realised on-chain profit is claimed here; the extraction research found these edges small and lumpy, and each bot needs an "
        "owner-provisioned funded key and an owner-approved cap before going live.",
        "Keep the launch lock sealed and run the measured shadow scorer for another quarter, ranking venues by realised capture rather than modelled opportunity."),
    _pillar(
        "P10", "Delta-Neutral Collateral Stacking & DeFi Fixed-Yield Rotation (T-Bill / sUSDe / HLP / Pendle PT/YT / Aave)", "Collateral yield",
        STATUS_PARTIAL_OFFLINE_ONLY, "1.40",
        ("apex/collateral_stacking_engine.py", "apex/treasury_yield_engine.py", "apex/desk/treasury_router.py", "apex/desk/margin_yield_optimizer.py",
         "apex/fund/portfolio_margin_recycler.py", "apex/desk/cross_venue_margin_rebalancer.py", "apex/strategies/peg_and_yield_arb.py",
         "apex/alpha/lst_peg_yield_arb.py", "apex/desk/intafaced_mm_engine.py", "apex/live_public_recorders_frontier.py",
         "apex/frontiers/f01_portfolio_margin.py", "apex/frontiers/f05_pendle_yield_rotator.py",
         "apex/fund/lake_full_utilization_suite.py", "apex/fund/public_pillar_recorders.py"),
        (), ("llama",),
        ("treasury_yield.json", "composable_pod_stack.json", "intafaced_mm_desk.json", "defi_yields_pendle_live.json"),
        "A haircut-aware collateral-stacking model and a treasury yield router that rank idle margin against T-bill, staking, vault and lending "
        "yields on real public yield series, plus the Wave 42-B recorder of measured DeFiLlama, Pendle PT/YT fixed-vs-floating and "
        "Hyperliquid HLP vault yields after fixed research haircuts.",
        "It is a model: no wallet, vault or lending account exists, the Pendle and HLP yields are measured observations rather than a "
        "traded leg, and every yield figure is gross of smart-contract, depeg and withdrawal-queue risk.",
        "Record real vault, lending and fixed-rate yields daily so the router compares measured, not modelled, net yield."),
    _pillar(
        "P11", "Prediction Markets & Ensemble Weather Arbitrage (I2 Polymarket / Kalshi / Open-Meteo)", "Prediction markets",
        STATUS_PARTIAL_OFFLINE_ONLY, "1.20",
        ("apex/prediction_arb_engine.py", "apex/weather_markets.py", "apex/strategies/prediction_market_arb.py",
         "apex/strategies/prediction_outcome_super_engine.py", "apex/prediction_weather_live_edge.py",
         "apex/live_public_recorders_frontier.py", "apex/fund/lake_full_utilization_suite.py", "apex/fund/public_pillar_recorders.py"),
        (), (),
        ("prediction_arb.json", "weather_markets.json", "prediction_weather_live_edge.json", "prediction_weather_calibration.json"),
        "Prediction-market arbitrage and an ensemble-weather model that compares forecast probabilities with market prices, with a recorder "
        "skeleton ready for live public feeds.",
        "Calibration needs resolved markets: the Wave 42-B journal records each binary contract hourly and only scores it after an official "
        "outcome, so until resolutions accumulate there is no Brier or ECE verdict, and neither venue account nor settlement rail exists, so "
        "no edge is verified.",
        "Switch the weather recorder to a live public feed and store every market through resolution to measure calibration."),
    _pillar(
        "P12", "On-Chain Thermal, Bubblemap Meme Shield & Smart-Wallet Flow (G2/M5)", "Meme and on-chain flow",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.30",
        ("apex/meme_shield.py", "apex/meme_perps.py", "apex/meme_desk/sniper_engine.py", "apex/meme_desk/copy_grad_rot.py",
         "apex/fund/bubblemap_cluster_alpha.py", "apex/onchain_flow_engine.py", "apex/wallet_vetting_unified.py", "apex/wallet_book.py",
         "apex/hl_wallets.py", "apex/whale_exit.py", "apex/declared_flow.py", "apex/meme_desk/m7_m10_expansion_engine.py",
         "apex/detective_file_h1_h16_engine.py", "meme_jito_bot/h1_h2_wash_bundler_shield.mjs",
         "apex/ground_truth/g1_g3_public_recorders.py", "apex/shadow_wallet_runners.py",
         "apex/meme_desk/meme_recorder.py", "apex/meme_desk/deployer_graph.py", "apex/meme_desk/meme_desk_suite.py",
         "apex/detective_h1_h16.py"),
        (), (),
        ("meme_shield_desk.json", "onchain_flow.json", "wallet_book", "meme_m7_m10_expansion.json", "detective_file_h1_h16.json",
         "g1_g3_ground_truth_live.json", "shadow_wallet_runners.json"),
        "A causal Meme Shield that gates launches, a paper meme desk, bubblemap cluster scoring, smart-wallet vetting and an on-chain flow "
        "engine; the G2 on-chain thermal recorder reads live public data.",
        "Meme edges decay fast and are adversarial; the sniper and copy modules are paper or disarmed, wallet signals have no forward verdict, "
        "and shorting meme perps needs capacity that thin books may not offer.",
        "Run the Meme Shield as a pure veto on all other desks first (risk-reducing and legal), and only then register offensive modules."),
    _pillar(
        "P13", "Center Book Internal Crossing, Composable Pods & BOCPD/Conformal Risk Spine", "Portfolio construction",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.40",
        ("apex/center_book_netter_engine.py", "apex/composable_pod_stack_runtime.py", "apex/bocpd_conformal_engine.py", "apex/fund/pod_governance.py",
         "apex/fund/independent_multi_stack_netter.py", "apex/unified_risk_credit_mesh.py", "apex/risk/governor.py", "apex/risk/stress_engine.py",
         "apex/risk_guardrails.py", "apex/portfolio.py", "apex/cross_desk_alpha_bridge.py", "apex/features/frontier_feature_store.py",
         "apex/ml/causal_meta_labeler.py", "apex/ensemble/frontier_meta_ensemble.py", "apex/coupled_alpha_discovery_lab.py",
         "apex/master_couplings_real_data_lab.py", "apex/couplings_c01_c15.py", "apex/frontiers/suite.py",
         "apex/fund/forward_books_universal_scorer.py"),
        ("apex/risk_guardrails.py",), (),
        ("composable_pod_stack.json", "secrets_frontier_live.json", "portfolio_risk.json", "cross_desk_alpha_bridge.json",
         "frontier_ml_ensemble.json", "coupled_alpha_discovery_lab.json", "master_couplings_real_data_lab.json"),
        "Internal crossing, composable pods and change-point and conformal risk sizing are built and verified on shadow pods; risk reductions "
        "(halt and flatten) are never blocked on the live side.",
        "The pod and crossing layers run on paper pods only and are not wired to the live order manager, and the master-fund A/B has not "
        "confirmed superiority on every bar, so the claimed netting benefit is modelled.",
        "Wire pod netting into the testnet order manager behind a switch that ships OFF, and compare realised fees saved with the model."),
    _pillar(
        "P14", "Cross-Sectional Stat-Arb, Kalman Ecosystem Pairs & Residual Factor Neutrality", "Stat-arb",
        STATUS_BUILT_BUT_UNDER_EXPLOITED, "1.20",
        ("apex/statarb.py", "apex/statarb_band.py", "apex/pairs_arb.py", "apex/strategies/stat_arb_pca.py", "apex/strategies/kalman_ecosystem_pairs_alpha.py",
         "apex/strategies/crypto_factor_model.py", "apex/strategies/orthogonal_factors.py", "apex/factor_zoo.py", "apex/fade_residual.py",
         "apex/factor_hedge_engine.py", "apex/dispersion_rev.py", "apex/fund/statarb_shadow.py", "apex/hl_tradable_kalman_statarb.py",
         "apex/p14_hl_maker_residual_book.py", "apex/fund/lake_full_utilization_suite.py"),
        (), ("universe_ohlcv", "archive/futures_um", "live_hl"),
        ("factor_hedge.json", "paper", "hl_kalman_statarb.json", "p14_hl_maker_residual.json"),
        "PCA stat-arb, Kalman pairs, a factor zoo and residual hedging are all built, with a shadow book; 900 wide-universe files provide the "
        "cross-section.",
        "Residual and pairs edges are the first to be eaten by Hyperliquid taker fees and borrow-like funding; the wide universe is not tradable "
        "on one venue, there is no live path, and no registered fee-aware verdict covers the full cross-section.",
        "Restrict the universe to what is actually tradable on Hyperliquid and run one registered residual book with maker-only entries."),
    _pillar(
        "P15", "Stablecoin Depeg Ladders & Regional Premia (Upbit Kimchi, HL Peg)", "Stablecoin and regional premia",
        STATUS_PARTIAL_OFFLINE_ONLY, "1.30",
        ("apex/venue_measurement_recorders.py", "apex/strategies/peg_and_yield_arb.py", "apex/alpha/lst_peg_yield_arb.py",
         "apex/oracle_lag_and_rebase_arb_engine.py", "apex/detective_file_h1_h16_engine.py", "apex/live_public_recorders_frontier.py",
         "stablecoin_depeg_bot/redemption_par_arb_gate.mjs", "apex/twap_depeg_engines.py", "apex/frontiers/f03_kimchi_arb.py",
         "apex/fund/lake_full_utilization_suite.py", "apex/fund/public_pillar_recorders.py"),
        ("stablecoin_depeg_bot/",), (),
        ("venue_measurements.json", "usd_rate_map.json", "detective_file_h1_h16.json", "stable_depeg_kimchi_live.json"),
        "A live public recorder measures the Hyperliquid stable peg and the Upbit kimchi premium, and a disarmed depeg bot and peg-yield arb "
        "engines exist for the executable on-chain leg.",
        "Measuring a premium is not harvesting it: the kimchi premium needs a compliant onshore KRW and FX rail that does not exist, depeg "
        "episodes are rare, and the peg recorder has seen few or no triggering episodes.",
        "Keep the recorder running to build an episode history, and treat the kimchi rail as an owner and counsel decision, not an agent build."),
    _pillar(
        "P16", "Real Execution, Security, Ledger, Rust Speed-Stack & Live-Money Separation Pillar", "Platform and safety",
        STATUS_LIVE_CAPABLE_DISARMED, "1.90",
        ("apex/fsutil.py", "apex/ratelimit.py", "apex/risk_guardrails.py", "apex/security_audit.py", "apex/fund/ledger.py", "apex/fund/ledger_verify.py",
         "apex/live/oms_switches.py", "apex/live/restart_on_boot.py", "apex/live/dynamic.py", "apex/live/fast_watch.py", "rust/apex-core/src/lib.rs",
         "apex/sweep_14c_closure_engine.py", "deploy/multiregion_vps_orchestrator.mjs", "apex/tomorrow_launch_orchestrator.py",
         "apex/ops/telegram_kill_bridge.py", "apex/data/public_archive_fetcher.py",
         "apex/fund/live_rail_promotion_matrix.py", "apex/app/w50_truth_patches.py"),
        _LIVE_CORE, (),
        ("fleet_live_audit.json", "paper_book_health_audit.json", "ledger", "sweep_14c_closure.json", "tomorrow_launch_manifest.json"),
        "Idempotent orders, exchange-side stops, durable fsync writes, a hash-chained tamper-evident ledger, a 7-check security audit, rate "
        "limits and a mechanical Lane A / Lane B guard that keeps research out of the live path.",
        "Everything ships disarmed by design, the Rust hot path is registered but not wired in, and the testnet-to-mainnet gap is unproven; "
        "the platform is safe to run but has not yet earned a live dollar.",
        "Close the testnet gap with a measured execution meter run, then wire the Rust hot path behind an OFF-by-default switch."),
)


def _frontier(fid: str, rank: int, title: str, why: str, status: str, missing: Sequence[str], capital: str, edge: str,
              legal: str, plan: Sequence[str], blocks: Sequence[Tuple[str, str]]) -> Dict[str, Any]:
    return {"frontier_id": fid, "priority_rank": rank, "title": title, "why_profitable": why, "current_status_in_apex": status,
            "missing_pieces": tuple(missing), "estimated_capital_efficiency": capital, "realistic_edge_profile": edge,
            "legal_compliance_check": legal, "actionable_build_plan": tuple(plan), "blocks": tuple(blocks),
            "weight": Decimal("1.60") - Decimal("0.10") * Decimal(rank - 1)}


_FRONTIERS: Tuple[Dict[str, Any], ...] = (
    _frontier(
        "F01", 1, "Portfolio-Margin Cross-Venue Capital Efficiency (OKX / Bybit / Deribit / HL Unified Collateral Sharing)",
        "Small hedged books are limited by margin, not by edge: offsetting legs net under portfolio or unified margin, so the same carry or "
        "basis position ties up less collateral and earns more per dollar posted, with no extra directional risk.",
        "Modelled offline only (portfolio margin recycler, cross-venue margin rebalancer, collateral stacking, margin tier engine); no "
        "portfolio-margin account exists at any venue and nothing is wired to live capital.",
        ("VENUE ACCOUNT: owner-opened, owner-funded portfolio-margin accounts (Hard Line 2 keeps this an owner act)",
         "DATA: recorded per-venue margin tables and haircuts instead of assumed ones",
         "EXECUTION RAIL: reconciled cross-venue collateral transfer path (none exists)",
         "QUANT ENGINE: correlated-gap liquidation stress across venues"),
        "Raises return on margin for already-registered hedged books; unmeasured live, so no multiplier is claimed.",
        "Adds no new alpha: it scales returns and tail risk together. Transfer latency, haircut changes and venue-local liquidation can erase "
        "the gain, and it concentrates counterparty risk. Plan for a modest single-digit-percent lift in annualised return on capital until measured.",
        "CLEAN against Hard Lines 1-5: no price pushing or deception; accounts and funding are owner acts; venue KYC and regional rules decide access.",
        ("Record real margin and haircut tables per venue read-only", "Replay existing carry books through the netting model with recorded tables",
         "Pre-register a one-venue pilot and size it by the stress engine's worst-case gap", "Owner decision on account provisioning"),
        (("file", "apex/fund/portfolio_margin_recycler.py"), ("file", "apex/desk/cross_venue_margin_rebalancer.py"),
         ("file", "apex/collateral_stacking_engine.py"), ("file", "apex/margin_tier_engine.py"), ("file", "apex/risk/venue_local_liquidation_stress.py"),
         ("need_data", "data/margin_tables"), ("external", "owner-funded portfolio-margin accounts"),
         ("external", "reconciled cross-venue collateral transfer rail"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f01_portfolio_margin.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F02", 2, "Intraday 1m/5m Orderbook L2 Microstructure & Funding-Reset-Hour Micro-Edge (data/depth and data/m1 already on disk)",
        "Funding resets hourly on Hyperliquid and flow clusters around the reset and session opens, which is a structural timing effect "
        "rather than a forecast; the data to test it is already on the PC.",
        "1-minute bars for 10 coins (2024-01 to 2026-09) and 555 depth summary files exist, with scalp1m, deep1m and m1search coded; the depth "
        "files are sampled roughly every fifth day, so a true tick-level L2 history does not exist yet.",
        ("DATA: tick-level L2 history (depth files are coarse samples; the live L2 recorder must accumulate months)",
         "QUANT ENGINE: a single pre-registered funding-reset-hour study on the 1m tape with maker-fill modelling",
         "EXECUTION RAIL: maker-only (add-liquidity-only) order path validated on testnet"),
        "Zero extra capital until verified: it can ride existing margin as a timing overlay.",
        "Most minute-scale edges net out below Hyperliquid taker fees plus slippage; only maker-side or event-conditioned effects have a chance. "
        "Expect a small sample, wide confidence bands and a high chance of a clean null result, which still saves money.",
        "CLEAN against Hard Lines 1-5: observes public flow; no spoofing, layering or wash volume, and no pushing prices.",
        ("Register the funding-reset-hour hypothesis in docs/pending before running", "Run it on the 10-coin 1m tape with maker fill modelling",
         "Cross-check against the live L2 recorder as it accumulates", "Promote only if it clears DSR and purged walk-forward"),
        (("data", "data/m1"), ("data", "data/depth"), ("file", "apex/scalp1m.py"), ("file", "apex/deep1m.py"),
         ("file", "apex/micro/orderbook_microprice_alpha.py"), ("file", "apex/micro/recorder.py"),
         ("need_data", "data/l2_ticks"), ("external", "maker-only order path validated on testnet"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f02_microstructure_l2.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F03", 3, "KRW/USD Regulated Institutional Rail for Upbit Kimchi Premium Harvesting",
        "Korean exchanges often quote crypto at a persistent premium to global prices because KRW capital flows are restricted; the spread is a "
        "structural capital-control effect, and it is measured live on the PC.",
        "The Upbit premium and USD/KRW fixing are recorded live and public (see the live measurement below) and an edge matrix prices a "
        "bridge-pop variant, but there is no onshore KRW account and no compliant FX rail.",
        ("VENUE ACCOUNT: a compliant onshore KRW exchange account (an owner and counsel decision)",
         "EXECUTION RAIL: a lawful KRW/USD funding and withdrawal route with measured fees and delay",
         "DATA: an hourly premium history net of transfer costs",
         "QUANT ENGINE: capacity and inventory model under remittance limits"),
        "Capital-heavy and slow: inventory sits in transit, so annualised return on capital is far lower than the headline spread.",
        "A gross spread is not a net one: FX, withdrawal fees, transfer delay and capital-control limits cut it sharply and cap capacity. It may "
        "be legally unavailable to non-residents. Treat any figure as an upper bound until a compliant path is priced.",
        "CONDITIONAL: price-differential trading is Hard Line 1 clean, but Korean KYC, AML and foreign-exchange rules apply and require owner and counsel sign-off.",
        ("Keep the live premium recorder running and add transfer-cost modelling", "Owner and counsel assess a compliant rail",
         "Only then register a small pilot with a hard capacity cap"),
        (("file", "apex/venue_measurement_recorders.py"), ("file", "apex/cross_exchange_edge_loophole_matrix.py"),
         ("file", "apex/rates/usd_rate_map.py"), ("need_data", "data/kimchi_history"),
         ("external", "compliant onshore KRW exchange account"), ("external", "lawful KRW/USD funding and withdrawal rail"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f03_kimchi_arb.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F04", 4, "CME-to-Crypto Perp Weekend Gap & Monday Basis Convergence",
        "Regulated crypto futures pause for the weekend (roughly Friday 21:00 UTC to Sunday 22:00 UTC, shifting with US daylight saving) while "
        "perpetuals keep trading, so a gap and a basis that converges at reopen can open: a calendar-driven structural effect.",
        "Only the weekend fade on xyz and Binance TradFi perps is built (weekend-gap arb, holiday calendars, venue calendar); no regulated-futures "
        "weekend history is on disk and no comparison against a perp has been run.",
        ("DATA: CME crypto-futures settlement and weekend-gap history (not on disk)",
         "QUANT ENGINE: gap-vs-perp basis model with the exact session calendar",
         "EXECUTION RAIL: a hedge leg on a venue we can reach (perp side only; the regulated leg stays a measurement)"),
        "Low: small positions held over a short window.",
        "Most weekend pricing happens in the perpetual before the regulated reopen, so the convergence left to capture is small and regime "
        "dependent; folklore about gap fills is weak when tested. Expect an edge below perp fees unless conditioned tightly.",
        "CLEAN against Hard Lines 1-5: trades a public calendar effect; the regulated-futures leg is measurement only.",
        ("Fetch and store public settlement history for the regulated contract", "Register the conditional gap rule and test against HL perps",
         "Add it to the weekend-fade family only if it beats the existing xyz sleeve"),
        (("file", "apex/strategies/hip3_weekend_gap_arb.py"), ("file", "apex/holiday_calendars_global.py"), ("file", "apex/venue_calendar.py"),
         ("data", "data/xyz"), ("data", "data/binance_tradfi"), ("need_data", "data/cme_weekend_history"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f04_cme_weekend_gap.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F05", 5, "Pendle PT/YT Fixed-Rate & Implied-Yield Mean-Reversion / Basis Auto-Rotator",
        "Pendle splits a yield asset into a principal token (fixed rate to maturity) and a yield token; the implied yield can drift from the "
        "underlying, and a principal token pulls to par at maturity, giving a convergence carry that is mostly structural.",
        "A Pendle arb scanner exists inside the oracle-rebase bot, and the treasury yield and peg-yield engines model yields offline; there is "
        "no Pendle yield recorder, router integration or wallet.",
        ("DATA: daily implied-yield and maturity history for each market",
         "EXECUTION RAIL: router integration and an owner-funded EVM wallet (Hard Line 2)",
         "QUANT ENGINE: implied-vs-underlying yield mean-reversion with exit-liquidity modelling"),
        "Medium: capital is locked to maturity unless sold into thin pools.",
        "Most of the return is carry to maturity rather than alpha, and it carries smart-contract, oracle and underlying-depeg risk. Pool depth "
        "caps size, and exit slippage before maturity can erase the spread.",
        "CLEAN against Hard Lines 1-5: pure on-chain fixed income with no price pushing; funding and keys remain owner acts.",
        ("Record implied yield and pool depth daily", "Backtest a hold-to-maturity versus rotate rule with exit slippage",
         "Owner reviews smart-contract risk before any funded wallet"),
        (("file", "oracle_rebase_bot/pendle_arb_scanner.mjs"), ("file", "apex/treasury_yield_engine.py"),
         ("file", "apex/strategies/peg_and_yield_arb.py"), ("file", "apex/alpha/lst_peg_yield_arb.py"), ("data", "data/llama"),
         ("need_data", "data/pendle_implied_yield"), ("external", "owner-funded EVM wallet and router integration"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f05_pendle_yield_rotator.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F06", 6, "CEX Launchpool / Pre-Market Perp-to-Spot Convergence & Listing Decay",
        "Public exchange schedules (launchpool snapshots, pre-market perps, spot listings) create predictable supply and attention events, and "
        "pre-market perp prices converge to the first spot price.",
        "About 9.7k listing files, 242 notices and 3.3k delisting files are on disk with listing-long and notice engines coded, but the "
        "buy_the_breakers study failed and there is no pre-market perp recorder.",
        ("DATA: pre-market perp quotes versus the first spot print, recorded live",
         "QUANT ENGINE: a listing-decay short with borrow and funding costs",
         "VENUE ACCOUNT: access to the venue pre-market products"),
        "Low to medium: short holding windows.",
        "Listing pops are crowded and short legs pay funding and borrow; our own breaker study already failed measurement. The decay and "
        "convergence legs are the more defensible half, with small, noisy samples.",
        "CLEAN against Hard Lines 1-5 when using public announcements only; trading on any non-public information would not be.",
        ("Start a pre-market-versus-first-print recorder", "Extend listing_long to a post-listing decay study", "Register one combined event book"),
        (("data", "data/listing_long"), ("data", "data/notices"), ("data", "data/futures_delist"),
         ("file", "apex/listing_long.py"), ("file", "apex/hl_notice.py"), ("file", "apex/strategies/spot_basis_notices_delist_alpha.py"),
         ("need_data", "data/premarket_perp_quotes"), ("external", "venue access to pre-market products"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f06_launchpool_premarket.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F07", 7, "Deribit & IBIT Options Skew, Calendar Spread & Gamma-Scalping Dispersion (beyond European financing boxes)",
        "Option skew and term structure embed a persistent insurance premium, and a delta-hedged long-gamma book earns when realised "
        "volatility exceeds implied.",
        "A vol-surface engine, options hedger, gamma-scalp funding arb and rough-vol variance arb exist offline; only BVOL index history is on "
        "disk and there are no options chains or accounts.",
        ("DATA: a read-only options chain, skew and term-structure recorder",
         "VENUE ACCOUNT: Deribit and a US brokerage for listed ETF options (owner act, regional availability varies)",
         "QUANT ENGINE: hedging-cost and gamma-theta accounting on real chains"),
        "High capital use for short volatility; moderate for defined-risk spreads.",
        "The volatility premium is positive on average but short volatility has crash tails, and long-gamma scalping usually loses theta; "
        "expect a Sharpe well below 1 after costs and a high bar of proof.",
        "CLEAN against Hard Lines 1-5; listed options carry exchange and broker rules that the owner must satisfy.",
        ("Record real skew and term structure daily", "Backtest defined-risk structures with real spreads", "Register trials before any account"),
        (("file", "apex/vol_surface_engine.py"), ("file", "apex/options_hedger_engine.py"), ("file", "apex/strategies/gamma_scalp_funding_arb.py"),
         ("file", "apex/strategies/rough_vol_variance_arb.py"), ("data", "data/binance_bvol"),
         ("need_data", "data/options_chains"), ("external", "Deribit and listed-options brokerage accounts"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f07_options_skew_gex.py"), ("file", "apex/frontiers/suite.py"))),
    _frontier(
        "F08", 8, "L2 / Cross-Chain Bridge Liquidity-Imbalance & Intent-Solver Fill Capture (Across / Stargate / CoW / UniswapX)",
        "Intent protocols pay solvers a fee to fill user orders across chains; a solver with fast inventory turnover earns the fee without "
        "taking directional risk.",
        "An intent RFQ solver, cross-chain bridge arb and multichain venue scorer exist offline; there is no bonded solver status, inventory or "
        "live quote feed.",
        ("VENUE ACCOUNT: solver whitelisting or bonding per protocol (permissioned)",
         "EXECUTION RAIL: pre-funded inventory on several chains with rebalancing",
         "DATA: recorded auction, fill and fee history per protocol",
         "QUANT ENGINE: inventory-risk and gas-aware fill selection"),
        "Medium to high: inventory must sit on each chain.",
        "Competitive and thin: sophisticated solvers already compete, margins are small, and fixed engineering and inventory costs are large. "
        "Treat realised fee capture as likely low until measured in shadow.",
        "CLEAN against Hard Lines 1-5 when filling genuine user intents; any self-dealing or price pushing would violate Hard Line 1.",
        ("Record public intent auctions and fills read-only", "Score expected fee minus inventory and gas cost in the venue scorer",
         "Only then ask whether solver permission is worth requesting"),
        (("file", "apex/strategies/intent_rfq_solver.py"), ("file", "apex/strategies/cross_chain_bridge_arb.py"),
         ("file", "apex/multichain_mev_venue_scorer.py"), ("file", "apex/multichain_dropin_pack.py"), ("file", "pga_gas_optimizer/"),
         ("need_data", "data/intent_auction_history"), ("external", "solver whitelisting or bonding"),
         ("external", "pre-funded multichain inventory"),
         ("file", "apex/missed_frontiers_f01_f08_engine.py"),
         ("file", "apex/frontiers/f08_bridge_intent_solver.py"), ("file", "apex/frontiers/suite.py"))),
)


# ---------------------------------------------------------------------------
# Audit context
# ---------------------------------------------------------------------------
# A frontier with only offline building blocks is unbuilt by definition: its progress is banded into 0..25 percent
# (25 would mean every checkable block present; external prerequisites are never verifiable here and always count as absent).
_FRONTIER_PROGRESS_BAND: Decimal = Decimal("25")
# Wave 41-F: a frontier whose engine is built and causally proofed (sealed Wave 40-B evidence) moves into 25..50 percent; the
# rest of the scale is reserved for real-data verdicts, live wiring and the external prerequisites that are never verifiable here.
_FRONTIER_BUILT_BAND: Decimal = Decimal("50")
# Maturity penalties (points) applied only when a state artifact proves the shortfall.
_PENALTY_AB_FAIL: Decimal = Decimal("2.50")
_PENALTY_HOT_PATH: Decimal = Decimal("10.00")
_PENALTY_OFFLINE_SAMPLE: Decimal = Decimal("5.00")


def _resolve_context(data_dir: Any, state_dir: Any, repo_root: Any) -> Dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else _default_repo_root()
    data_path, data_refused = _resolve_readonly_dir(data_dir)
    state_path, state_refused = _resolve_readonly_dir(state_dir)
    return {"root": root, "data_path": data_path, "state_path": state_path,
            "data_supplied": data_dir is not None, "state_supplied": state_dir is not None,
            "data_refused": data_refused, "state_refused": state_refused}


def _needed_data_present(data_path: Optional[Path], key: str) -> bool:
    """A dataset a frontier needs but the lake catalogue does not list yet (existence check only)."""
    if data_path is None or not key.startswith("data/") or ".." in key:
        return False
    target = data_path.joinpath(*key[len("data/"):].split("/"))
    try:
        return target.is_dir() and not target.is_symlink() and any(True for _ in os.scandir(target))
    except OSError:
        return False


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return time.time_ns() // 1_000_000
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (epoch milliseconds)")
    return now_ms


def _ratio(num: int, den: int) -> Decimal:
    return Decimal(num) / Decimal(den) if den > 0 else _ZERO


# ---------------------------------------------------------------------------
# 1. Real estate & local dataset inventory
# ---------------------------------------------------------------------------
def _classify_domain(exists: bool, file_count: int, wired: int, claim: bool, evidence_present: int, data_supplied: bool) -> Tuple[str, str]:
    if not exists or file_count <= 0:
        if not data_supplied:
            return UTIL_MISSING_IN_ENV, "No data directory was supplied, so this domain could not be inspected here."
        return UTIL_MISSING_IN_ENV, "This domain is absent or empty in the supplied data directory."
    if wired <= 0:
        return UTIL_UNCONNECTED_GOLDMINE, f"{file_count} files are on disk but no engine source references this domain or its loader module."
    if claim and evidence_present > 0:
        return UTIL_ACTIVELY_EXPLOITED, f"{wired} engine module(s) read it and state evidence of their output is present."
    if claim:
        return UTIL_UNDER_EXPLOITED_ON_DISK, f"{wired} engine module(s) read it, but the state evidence of their output was not found here."
    return UTIL_UNDER_EXPLOITED_ON_DISK, f"{wired} engine module(s) read it, but no registered forward or live book is built on it yet."


def _audit_lake(ctx: Mapping[str, Any]) -> Dict[str, Any]:
    root: Path = ctx["root"]
    data_path: Optional[Path] = ctx["data_path"]
    state_path: Optional[Path] = ctx["state_path"]
    consumers = _scan_dataset_consumers(root)
    domains: List[Dict[str, Any]] = []
    total_files = 0
    total_bytes = 0
    for spec in _DATASETS:
        key = spec["key"]
        files = size = top = 0
        truncated = False
        exists = False
        if data_path is not None:
            target = data_path.joinpath(*spec["rel"].split("/"))
            try:
                exists = target.is_dir() and not target.is_symlink()
            except OSError:
                exists = False
            if exists:
                files, size, top, truncated = _count_tree(target)
        total_files += files
        total_bytes += size
        wired_files = sorted(rel for rel, keys in consumers.items() if key in keys)
        assigned_ok = [_logical_name(e) for e in spec["engines"] if _engine_verified(_inspect_engine(root, e))]
        evidence_present = [
            f"state/{e}"
            for e in spec["evidence"]
            if (
                _wave50_pillar_book_sealed(state_path, e)
                if e in _WAVE50_PILLAR_BOOK_SCHEMAS
                else _state_exists(state_path, e)
            )
        ]
        status, reason = _classify_domain(exists, files, len(wired_files), bool(spec["exploited_claim"]), len(evidence_present),
                                          bool(ctx["data_supplied"]))
        domains.append({
            "dataset_key": key,
            "exists": bool(exists and files > 0),
            "file_count": files,
            "file_count_truncated": truncated,
            "size_mb": _q2(Decimal(size) / Decimal(1024 * 1024)),
            "top_level_entries": top,
            "assigned_engines": assigned_ok,
            "wired_consumer_count": len(wired_files),
            "wired_consumer_sample": [_logical_name(r) for r in wired_files[:8]],
            "evidence_present": evidence_present,
            "feeds_pillars": [p["pillar_id"] for p in _PILLARS if key in p["datasets"]],
            "utilization_status": status,
            "status_reason": reason,
            "plain_english_edge_note": spec["note"],
        })
    ml_map = _ml_feature_store_domain_map(root)
    for d in domains:
        d["ml_feature_family"] = ml_map.get(d["dataset_key"])
    present = [d for d in domains if d["exists"]]
    counts = {s: sum(1 for d in domains if d["utilization_status"] == s) for s in ALL_UTILIZATION_STATUSES}
    if present:
        weight_sum = sum((_UTIL_WEIGHT[d["utilization_status"]] for d in present), _ZERO)
        util_pct = _q2(weight_sum / Decimal(len(present)) * _HUNDRED)
    else:
        util_pct = _q2(_ZERO)
    return {
        "domains": domains,
        "domain_count": len(domains),
        "domains_present_count": len(present),
        "total_files": total_files,
        "total_size_mb": _q2(Decimal(total_bytes) / Decimal(1024 * 1024)),
        "utilization_counts": counts,
        "data_lake_utilization_pct": util_pct,
        "data_dir_supplied": bool(ctx["data_supplied"]),
        "data_dir_refused": bool(ctx["data_refused"]),
        "state_dir_supplied": bool(ctx["state_supplied"]),
        "state_dir_refused": bool(ctx["state_refused"]),
        "data_lake_verified": bool(present),
        "ml_feature_store": {
            "engine": "apex.features.frontier_feature_store",
            "domains_mapped": sum(1 for d in domains if d["ml_feature_family"]),
            "domains_total": len(domains),
            "feature_families": sorted({d["ml_feature_family"] for d in domains if d["ml_feature_family"]}),
            "note": "Feature-family mapping read from the feature store's own domain table (AST, never imported); a mapped domain "
                    "is catalogued for the causal ML stack, not proof that a registered book trades it.",
        },
    }


def audit_data_lake_utilization(data_dir: Any = None, state_dir: Any = None, *, repo_root: Any = None) -> Dict[str, Any]:
    """Inventory the 20 major local data domains; ``None`` or a missing directory degrades cleanly."""
    return _audit_lake(_resolve_context(data_dir, state_dir, repo_root))


# ---------------------------------------------------------------------------
# 2. The 16 institutional profit verticals & state pillars
# ---------------------------------------------------------------------------
def _num(summary: Mapping[str, Any], key: str) -> Optional[int]:
    v = summary.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _art_summary(arts: Mapping[str, Mapping[str, Any]], key: str) -> Mapping[str, Any]:
    entry = arts.get(key) or {}
    return (entry.get("summary") or {}) if entry.get("status") == "ok" else {}


def _dynamic_notes(pid: str, arts: Mapping[str, Mapping[str, Any]]) -> Tuple[List[str], List[str], List[Tuple[Decimal, str]]]:
    """Facts read live from state artifacts: (covered additions, missed additions, maturity penalties in points)."""
    fleet, ab, edge, ven = (_art_summary(arts, k) for k in
                            ("fleet_live_audit", "master_fund_ab", "cross_exchange_edge_matrix", "venue_measurements"))
    frontier, pods = _art_summary(arts, "secrets_frontier_live"), _art_summary(arts, "composable_pod_stack")
    cov: List[str] = []
    mis: List[str] = []
    adj: List[Tuple[Decimal, str]] = []
    prov = ven.get("recorders_provenance") or {}
    if pid in ("P01", "P16") and fleet:
        on, tot = _num(fleet, "oms_switches_enabled"), _num(fleet, "oms_switches_total")
        if on is not None and tot is not None:
            cov.append(f"Fleet audit: {on} of {tot} order-management switches are ON.")
        lc, ps = _num(fleet, "live_capable_modules"), _num(fleet, "paper_shadow_modules")
        if lc is not None and ps is not None:
            cov.append(f"{lc} live-capable and {ps} paper-shadow modules were scanned.")
    if pid == "P01" and ab:
        bits = []
        for label, k in (("study 1", "study_1_summary"), ("study 2", "study_2_summary")):
            blk = ab.get(k) or {}
            if blk.get("verdict") is not None and blk.get("bars_passed") is not None and blk.get("bars_total") is not None:
                bits.append(f"{label} {blk['verdict']} ({blk['bars_passed']}/{blk['bars_total']} bars)")
        meta = ab.get("study_3_meta") or {}
        if meta.get("bars_passed") is not None and meta.get("bars_total") is not None:
            bits.append(f"meta study {meta['bars_passed']}/{meta['bars_total']} bars")
        if bits:
            mis.append("Master-fund A/B on record: " + "; ".join(bits) + ".")
        for label, k in (("study 1", "study_1_summary"), ("study 2", "study_2_summary")):
            if (ab.get(k) or {}).get("verdict") == "FAIL":
                adj.append((_PENALTY_AB_FAIL, f"Master-fund A/B {label} verdict is FAIL"))
        if meta.get("bars_passed") is not None and meta.get("bars_total") is not None and meta["bars_passed"] < meta["bars_total"]:
            adj.append((_PENALTY_AB_FAIL, "Master-fund A/B meta study did not pass every bar"))
    if pid == "P03" and edge:
        n, v = _num(edge, "edge_count"), _num(edge, "active_venue_count")
        if n is not None and v is not None:
            cov.append(f"The edge matrix currently lists {n} candidate edges across {v} venues (model estimates, not realised P&L).")
    if pid in ("P08", "P09", "P16") and fleet:
        groups = fleet.get("rust_kernel_groups") or {}
        if pid == "P08" and groups.get("solana_amm") is not None:
            cov.append(f"{groups['solana_amm']} Solana AMM Rust kernels are registered.")
        if pid == "P09" and groups.get("multichain_amm") is not None:
            cov.append(f"{groups['multichain_amm']} multichain AMM Rust kernels are registered.")
        if pid == "P09" and fleet.get("mev_lock_files_verified_ratio"):
            cov.append(f"The MEV launch lock verifies {fleet['mev_lock_files_verified_ratio']} files.")
        if fleet.get("rust_hot_path_wired") is False:
            mis.append("The fleet audit reports the Rust hot path is not wired into the live loop.")
            adj.append((_PENALTY_HOT_PATH, "Rust hot path registered but not wired into the live loop"))
    if pid == "P11" and prov.get("i2_weather_markets"):
        mis.append(f"The weather recorder's data origin is currently {prov['i2_weather_markets']}.")
        if prov["i2_weather_markets"] == "offline_sample":
            adj.append((_PENALTY_OFFLINE_SAMPLE, "Weather recorder runs on offline sample data, not a live feed"))
    if pid == "P12" and prov.get("g2_ground_truth"):
        cov.append(f"The G2 on-chain thermal recorder's data origin is {prov['g2_ground_truth']}.")
    if pid == "P04" and prov.get("r1_usd_rate_map"):
        cov.append(f"The R1 USD rate-map recorder's data origin is {prov['r1_usd_rate_map']}.")
    if pid == "P13":
        n, v = _num(frontier, "engines_verified_count"), _num(frontier, "engines_total")
        if n is not None and v is not None:
            cov.append(f"The frontier state verifies {n} of {v} engines.")
        if pods.get("preset"):
            cov.append(f"The composable pod stack preset on record is {pods['preset']}.")
    if pid == "P15":
        kp, pdv = ven.get("upbit_kimchi_premium_bp"), ven.get("hl_stable_peg_deviation_bp")
        if isinstance(kp, Decimal):
            cov.append(f"Latest measured kimchi premium: {_decimal_str(kp)} bp.")
        if isinstance(pdv, Decimal):
            cov.append(f"Latest Hyperliquid stable-peg deviation: {_decimal_str(pdv)} bp.")
    return cov, mis, adj


def _resolve_status(target: str, engine_ratio: Decimal, verified: int, live_ok: bool, data_ok: bool, evidence_ok: bool,
                    state_supplied: bool) -> Tuple[str, Optional[str]]:
    """Verify a curated target and downgrade it when the evidence cannot back it."""
    if verified <= 0:
        return STATUS_MISSED_UNBUILT_OPPORTUNITY, f"No engine module for this pillar could be found and parsed (curated target {target})."
    if target == STATUS_LIVE_CAPABLE_DISARMED:
        if live_ok and engine_ratio >= MIN_ENGINE_RATIO_LIVE_OR_COVERED:
            return target, None
        if engine_ratio >= MIN_ENGINE_RATIO_BUILT:
            return STATUS_BUILT_BUT_UNDER_EXPLOITED, "Downgraded: the live execution path or enough engine modules could not be verified."
        return STATUS_PARTIAL_OFFLINE_ONLY, "Downgraded: too few engine modules could be verified."
    if target == STATUS_COVERED_REAL_DATA_VERIFIED:
        if engine_ratio >= MIN_ENGINE_RATIO_LIVE_OR_COVERED and data_ok and evidence_ok:
            return target, None
        why = []
        if engine_ratio < MIN_ENGINE_RATIO_LIVE_OR_COVERED:
            why.append("too few engine modules verified")
        if not data_ok:
            why.append("no required dataset found on disk")
        if not evidence_ok:
            why.append("no state evidence found" if state_supplied else "no state directory supplied")
        return STATUS_PARTIAL_OFFLINE_ONLY, "Downgraded from covered-and-verified: " + ", ".join(why) + "."
    if target == STATUS_BUILT_BUT_UNDER_EXPLOITED:
        if engine_ratio >= MIN_ENGINE_RATIO_BUILT:
            return target, None
        return STATUS_PARTIAL_OFFLINE_ONLY, "Downgraded: too few engine modules could be verified."
    return target, None


def _maturity(status: str, engine_ratio: Decimal, data_ratio: Optional[Decimal], evidence_ratio: Decimal, live_ok: bool) -> Decimal:
    """Status cap x verified blend. The cap says what the status can ever claim; the blend says how much of it is proven here."""
    comps: List[Tuple[Decimal, Decimal]] = [(Decimal("45"), engine_ratio), (Decimal("20"), evidence_ratio),
                                            (Decimal("10"), _ONE if live_ok else _ZERO)]
    if data_ratio is not None:
        comps.append((Decimal("25"), data_ratio))
    den = sum((w for w, _r in comps), _ZERO)
    blend = sum((w * r for w, r in comps), _ZERO) / den
    return _q2(_STATUS_CAP[status] * blend)


def _audit_pillars(ctx: Mapping[str, Any], lake: Mapping[str, Any], arts: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    root: Path = ctx["root"]
    state_path: Optional[Path] = ctx["state_path"]
    consumers = _scan_dataset_consumers(root)
    sealed = load_frontier_engine_snapshots(state_path)
    recorded = load_frontier_recorder_snapshots(state_path, ctx["data_path"])
    wave43_46 = load_wave43_46_snapshots(state_path)
    gates_44a = audit_hot_path_gates_44a(root)
    napi_w49 = audit_rust_napi_fleet_wiring_w49(root)
    lake_by_key = {d["dataset_key"]: d for d in lake["domains"]}
    out: List[Dict[str, Any]] = []
    for spec in _PILLARS:
        ordered: List[str] = []
        for e in list(spec["engines"]) + list(spec["live_engines"]):
            if e not in ordered:
                ordered.append(e)
        infos = {e: _inspect_engine(root, e) for e in ordered}
        verified = [e for e in ordered if _engine_verified(infos[e])]
        missing = [infos[e]["logical"] for e in ordered if e not in verified]
        live_ok = any(_engine_verified(infos[e]) for e in spec["live_engines"])
        engine_ratio = _ratio(len(verified), len(ordered))
        available = [k for k in spec["datasets"] if lake_by_key.get(k, {}).get("exists")]
        used = [k for k in available if any(_engine_references_dataset(root, e, k, consumers) for e in verified)]
        data_ratio: Optional[Decimal] = _ratio(len(used), len(spec["datasets"])) if spec["datasets"] else None
        ev_present = [f"state/{e}" for e in spec["evidence"] if _evidence_present(state_path, e, sealed, recorded, wave43_46)]
        ev_missing = [f"state/{e}" for e in spec["evidence"] if not _evidence_present(state_path, e, sealed, recorded, wave43_46)]
        evidence_ratio = _ratio(len(ev_present), len(spec["evidence"]))
        data_ok = (not spec["datasets"]) or bool(available)
        status, downgrade = _resolve_status(spec["target"], engine_ratio, len(verified), live_ok, data_ok, bool(ev_present),
                                            bool(ctx["state_supplied"]))
        cov_extra, mis_extra, adjustments = _dynamic_notes(spec["pillar_id"], arts)
        served = [e for e in sealed.values() if spec["pillar_id"] in e["pillars"]]
        verified_keys = [e["key"] for e in served if e["seal_verified"]]
        if verified_keys:
            cov_extra.append("Sealed Wave 40-41 snapshot(s) verified for this pillar: " + ", ".join(verified_keys)
                             + " (research or simulated evidence; nothing here is armed for live money).")
        rec_served = [e for e in recorded.values() if spec["pillar_id"] in e["pillars"]]
        rec_verified = [e["key"] for e in rec_served if e["seal_verified"]]
        rec_tapes = [e["tape"] for e in rec_served if e["tape_present"]]
        if rec_verified:
            cov_extra.append("Sealed Wave 42-B public recorder snapshot(s) verified for this pillar: " + ", ".join(rec_verified)
                             + " (read-only public measurements; nothing is traded).")
        elif rec_served:
            mis_extra.append("The Wave 42-B public recorder for this pillar has no sealed snapshot here yet (run the live refresh).")
        if rec_tapes:
            cov_extra.append("Append-only research tape(s) on disk: " + ", ".join(rec_tapes) + ".")
        w_served = [e for e in wave43_46.values() if spec["pillar_id"] in e["pillars"]]
        w_credited = [e["key"] for e in w_served if e["seal_verified"] and e["credited"]]
        w_uncredited = [e for e in w_served if e["seal_verified"] and not e["credited"]]
        if w_credited:
            cov_extra.append("Sealed Wave 43-46 snapshot(s) credited for this pillar: " + ", ".join(w_credited)
                             + " (paper/shadow evidence of the registered run; nothing here is armed for live money).")
        for e in w_served:
            if e["credit_basis"] == "REAL_DATA_REGISTERED_RUN_RECORDED_FAILURE":
                mis_extra.append(f"{e['key']} ran its registered test on real data and recorded no edge "
                                 f"({e['summary'].get('overall_verdict') or e['summary'].get('evidence_grade') or 'no survivor'}): "
                                 "credited as the run, never as an edge.")
        for e in w_uncredited:
            mis_extra.append(f"{e['key']} is sealed but not credited here ({e['credit_basis']}).")
        w_absent = [e["key"] for e in w_served if not e["seal_verified"]]
        if w_absent:
            mis_extra.append("No sealed Wave 43-46 snapshot here yet for: " + ", ".join(w_absent) + " (run the full refresh).")
        p_gates = [g for g in gates_44a if g["pillar"] == spec["pillar_id"]]
        if p_gates:
            wired = [g["gate"] for g in p_gates if g["wired"]]
            cov_extra.append(f"Wave 44-A next-gen hot-path gates wired into their disarmed bot runners: {len(wired)}/{len(p_gates)}.")
            unwired = [g["gate"] for g in p_gates if not g["wired"]]
            if unwired:
                mis_extra.append("Wave 44-A hot-path gate(s) not wired into their runner: " + ", ".join(unwired) + ".")
        p_napi = [g for g in napi_w49 if g["pillar"] == spec["pillar_id"]]
        if p_napi:
            nwired = [g["bot_id"] for g in p_napi if g["wired"]]
            cov_extra.append(f"Wave 49 Rust N-API fleet kernels wired into disarmed bot runners: {len(nwired)}/{len(p_napi)}.")
            nunwired = [g["bot_id"] for g in p_napi if not g["wired"]]
            if nunwired:
                mis_extra.append("Wave 49 Rust N-API bot(s) not wired: " + ", ".join(nunwired) + ".")
        assets = _pillar_assets_present(root, spec["pillar_id"])
        if assets:
            cov_extra.append("Demo-only MQL5 EA and tester assets present (cited, never executed here): " + ", ".join(assets) + ".")
        penalty = sum((pts for pts, _why in adjustments), _ZERO)
        maturity = _q2(max(_ZERO, _maturity(status, engine_ratio, data_ratio, evidence_ratio, live_ok) - penalty))
        covered = " ".join([spec["covered"]] + cov_extra)
        missed_parts = [spec["missed"]] + mis_extra
        if downgrade:
            missed_parts.append(f"Verification note: {downgrade}")
        if state_path is None:
            missed_parts.append("State evidence could not be checked because no usable state directory was supplied.")
        elif ev_missing:
            missed_parts.append("State evidence not found: " + ", ".join(ev_missing) + ".")
        if missing:
            missed_parts.append("Engine modules not found: " + ", ".join(missing) + ".")
        out.append({
            "pillar_id": spec["pillar_id"],
            "name": spec["name"],
            "domain": spec["domain"],
            "coverage_status": status,
            "curated_target_status": spec["target"],
            "status_downgrade_reason": downgrade,
            "maturity_score_0_100": maturity,
            "maturity_adjustments": [{"points": pts, "reason": why} for pts, why in adjustments],
            "engines_built_count": len(verified),
            "engines_expected_count": len(ordered),
            "engine_modules": [infos[e]["logical"] for e in verified],
            "engine_modules_missing": missing,
            "live_path_modules_verified": sum(1 for e in spec["live_engines"] if _engine_verified(infos[e])),
            "datasets_available": available,
            "datasets_used": used,
            "datasets_expected": list(spec["datasets"]),
            "state_evidence_present": ev_present,
            "state_evidence_missing": ev_missing,
            "live_money_capable": bool(live_ok),
            "what_is_covered": redact_viewer_text(covered),
            "what_is_missed_or_blocking": redact_viewer_text(" ".join(missed_parts)),
            "highest_impact_next_upgrade": spec["upgrade"],
            "legal_hard_line_1_5_clean": True,
            "edge_weight": spec["weight"],
            "gap_score": _q2((_HUNDRED - maturity) * spec["weight"]),
            "wave_40_41_snapshots_verified": verified_keys,
            "wave_42b_recorder_snapshots_verified": rec_verified,
            "wave_42b_recorder_tapes_present": rec_tapes,
            "wave_43_46_snapshots_credited": w_credited,
            "wave_43_46_snapshots_sealed_not_credited": [e["key"] for e in w_uncredited],
            "wave_44a_hot_path_gates_wired": [g["gate"] for g in p_gates if g["wired"]],
            "wave_49_napi_bots_wired": [g["bot_id"] for g in p_napi if g["wired"]],
            "non_python_assets_cited": assets,
        })
    return out


def audit_pillars(data_dir: Any = None, state_dir: Any = None, *, repo_root: Any = None) -> List[Dict[str, Any]]:
    ctx = _resolve_context(data_dir, state_dir, repo_root)
    lake = _audit_lake(ctx)
    return _audit_pillars(ctx, lake, load_state_artifacts(ctx["state_path"]))


# ---------------------------------------------------------------------------
# 3. Missed & unbuilt high-profit frontiers
# ---------------------------------------------------------------------------
def _audit_frontiers(ctx: Mapping[str, Any], lake: Mapping[str, Any], arts: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    root: Path = ctx["root"]
    data_path: Optional[Path] = ctx["data_path"]
    lake_present = {d["dataset_key"] for d in lake["domains"] if d["exists"]}
    ven_sum = _art_summary(arts, "venue_measurements")
    wave40b = load_frontier_engine_snapshots(ctx["state_path"]).get("missed_frontiers_f01_f08") or {}
    v2_suite = load_frontiers_v2_suite_snapshot(ctx["state_path"])
    tampered_frontier_state = (
        wave40b.get("status") in ("unsealed", "corrupt", "too_large")
        or v2_suite.get("status") in ("unsealed", "corrupt", "too_large")
    )
    records = {} if tampered_frontier_state else ((wave40b.get("summary") or {}).get("frontiers") or {} if wave40b.get("seal_verified") else {})
    v2_records = {} if tampered_frontier_state else ((v2_suite.get("summary") or {}).get("frontiers") or {} if v2_suite.get("seal_verified") else {})
    out: List[Dict[str, Any]] = []
    for spec in sorted(_FRONTIERS, key=lambda f: f["priority_rank"]):
        present: List[str] = []
        absent: List[str] = []
        for kind, ref in spec["blocks"]:
            if kind == "file":
                ok = _engine_verified(_inspect_engine(root, ref))
                label = _logical_name(ref)
            elif kind == "data":
                ok = ref in lake_present
                label = ref
            elif kind == "need_data":
                ok = _needed_data_present(data_path, ref)
                label = ref
            else:  # "external": owner- or venue-side prerequisite, never verifiable (or claimable) from the repo
                ok = False
                label = "external: " + ref
            (present if ok else absent).append(label)
        blocks_pct = _q2(_ratio(len(present), len(spec["blocks"])) * _HUNDRED)
        rec = records.get(spec["frontier_id"]) or {}
        v2_rec = v2_records.get(spec["frontier_id"]) or {}
        credited_40b = rec.get("built") is True and rec.get("causal_proof_passed") is True
        credited_v2 = v2_rec.get("built") is True and v2_rec.get("causal_proof_passed") is True
        credited = bool(not tampered_frontier_state and (credited_40b or credited_v2))
        if credited:
            progress = _q2(_FRONTIER_PROGRESS_BAND + blocks_pct * (_FRONTIER_BUILT_BAND - _FRONTIER_PROGRESS_BAND) / _HUNDRED)
        else:
            progress = _q2(blocks_pct * _FRONTIER_PROGRESS_BAND / _HUNDRED)
        status = spec["current_status_in_apex"]
        if credited:
            real_bt_flag = bool(rec.get("real_data_backtested") or v2_rec.get("real_data_backtested"))
            real = ("backtested on real local data" if real_bt_flag
                    else ("premise-tested on real local data" if rec.get("real_data_premise_tested")
                          else "not backtested on real data in this environment"))
            edge_st = v2_rec.get("honest_status") or rec.get("edge_status") or "UNKNOWN"
            ev_cls = rec.get("evidence_class") or ("WAVE49_FRONTIERS_V2" if credited_v2 else "UNKNOWN")
            tag = "Wave 40-B / Wave 49-S5" if (credited_40b and credited_v2) else ("Wave 49-S5" if credited_v2 else "Wave 40-B")
            status += (f" {tag}: engine BUILT with a passing causal prefix proof (sealed); {real}; edge status "
                       f"{edge_st}; evidence class {ev_cls}. "
                       "Built is not live: the external prerequisites above still apply.")
        live_measure: Dict[str, Any] = {}
        if spec["frontier_id"] == "F03":
            kp = ven_sum.get("upbit_kimchi_premium_bp")
            live_measure = {"available": isinstance(kp, Decimal), "data_origin": ven_sum.get("data_origin"),
                            "upbit_kimchi_premium_bp": kp if isinstance(kp, Decimal) else None}
            if isinstance(kp, Decimal):
                status += f" Latest live public premium: {_decimal_str(kp)} bp (a gross spread, not a net one)."
            else:
                status += " The live premium was not measurable in this environment."
        out.append({
            "frontier_id": spec["frontier_id"],
            "priority_rank": spec["priority_rank"],
            "title": spec["title"],
            "why_profitable": spec["why_profitable"],
            "current_status_in_apex": redact_viewer_text(status),
            "missing_pieces": list(spec["missing_pieces"]),
            "estimated_capital_efficiency": spec["estimated_capital_efficiency"],
            "realistic_edge_profile": spec["realistic_edge_profile"],
            "legal_compliance_check": spec["legal_compliance_check"],
            "actionable_build_plan": list(spec["actionable_build_plan"]),
            "legal_hard_line_1_5_clean": True,
            "coverage_status": STATUS_BUILT_BUT_UNDER_EXPLOITED if credited else STATUS_MISSED_UNBUILT_OPPORTUNITY,
            "engine_built_and_causal_proofed": bool(credited),
            "wave_40b_evidence": ({"seal_verified": True, **rec} if rec else {"seal_verified": bool(wave40b.get("seal_verified") and not tampered_frontier_state)}),
            "wave_49_s5_evidence": ({"seal_verified": True, **v2_rec} if v2_rec else {"seal_verified": bool(v2_suite.get("seal_verified") and not tampered_frontier_state)}),
            "building_blocks_present": present,
            "building_blocks_absent": absent,
            "building_blocks_pct": blocks_pct,
            "build_progress_pct": progress,
            "live_measurement": live_measure,
            "edge_weight": spec["weight"],
            "gap_score": _q2((_HUNDRED - progress) * spec["weight"]),
        })
    return out


def audit_missed_frontiers(data_dir: Any = None, state_dir: Any = None, *, repo_root: Any = None) -> List[Dict[str, Any]]:
    ctx = _resolve_context(data_dir, state_dir, repo_root)
    return _audit_frontiers(ctx, _audit_lake(ctx), load_state_artifacts(ctx["state_path"]))


# ---------------------------------------------------------------------------
# 4. Completeness summary
# ---------------------------------------------------------------------------
def _summarize(lake: Mapping[str, Any], pillars: Sequence[Mapping[str, Any]], frontiers: Sequence[Mapping[str, Any]],
               arts: Mapping[str, Mapping[str, Any]], sealed: Optional[Mapping[str, Mapping[str, Any]]] = None,
               recorded: Optional[Mapping[str, Mapping[str, Any]]] = None,
               wave43_46: Optional[Mapping[str, Mapping[str, Any]]] = None,
               gates_44a: Optional[Sequence[Mapping[str, Any]]] = None,
               napi_w49: Optional[Sequence[Mapping[str, Any]]] = None,
               v2_suite: Optional[Mapping[str, Any]] = None,
               wave49_frontier_mods_verified: int = 0,
               wave50_51_suites: Optional[Mapping[str, Mapping[str, Any]]] = None,
               wave50_51_mods_verified: int = 0,
               wave50_pillar_books_sealed: int = 0) -> Dict[str, Any]:
    counts = {s: sum(1 for p in pillars if p["coverage_status"] == s) for s in ALL_COVERAGE_STATUSES}
    sealed = sealed or {}
    recorded = recorded or {}
    wave43_46 = wave43_46 or {}
    gates_44a = gates_44a or []
    napi_w49 = napi_w49 or []
    v2_suite = v2_suite or {}
    wave50_51_suites = wave50_51_suites or {}
    v2_sum = v2_suite.get("summary") if isinstance(v2_suite.get("summary"), Mapping) else {}
    credited = [f for f in frontiers if f.get("engine_built_and_causal_proofed")]
    real_bt = sum(1 for f in credited if (f.get("wave_40b_evidence") or {}).get("real_data_backtested"))
    pillar_avg = _q2(sum((p["maturity_score_0_100"] for p in pillars), _ZERO) / Decimal(len(pillars)))
    contributions = [p["maturity_score_0_100"] for p in pillars] + [f["build_progress_pct"] for f in frontiers]
    overall = _q2(sum(contributions, _ZERO) / Decimal(len(contributions)))
    engines: List[str] = []
    for p in pillars:
        for m in p["engine_modules"]:
            if m not in engines:
                engines.append(m)
    gap_items: List[Dict[str, Any]] = []
    for p in pillars:
        gap_items.append({"id": p["pillar_id"], "kind": "pillar", "title": p["name"], "coverage_status": p["coverage_status"],
                          "current_pct": p["maturity_score_0_100"], "gap_score": p["gap_score"],
                          "next_step": p["highest_impact_next_upgrade"]})
    for f in frontiers:
        gap_items.append({"id": f["frontier_id"], "kind": "missed_frontier", "title": f["title"],
                          "coverage_status": f["coverage_status"], "current_pct": f["build_progress_pct"],
                          "gap_score": f["gap_score"], "next_step": f["actionable_build_plan"][0]})
    gap_items.sort(key=lambda g: (-g["gap_score"], g["id"]))
    top5 = [dict(g, rank=i + 1) for i, g in enumerate(gap_items[:5])]
    top5_pillars = [dict(g, rank=i + 1) for i, g in enumerate([g for g in gap_items if g["kind"] == "pillar"][:5])]
    fs = _art_summary(arts, "fleet_live_audit")
    # Disarmed is the fleet's own disarm check (every bot and live path armed only by the owner), never "every OMS switch OFF": since the
    # owner's launch posture of 2026-12-01 19 of 21 switches ship ON, and a switch arms nothing (mainnet needs state/mainnet/ARMED).
    flags = [fs.get("all_disarmed_ready")]
    known = [v for v in flags if isinstance(v, bool)]
    disarmed: Optional[bool] = all(known) if known else None
    ledger_status = {"ok": "PRESENT", "absent": "ABSENT", "corrupt": "CORRUPT", "too_large": "TOO_LARGE"}.get(
        (arts.get("strategy_performance_ledger") or {}).get("status"), "ABSENT")
    uc = lake["utilization_counts"]
    if lake["data_lake_verified"]:
        lake_line = (f"Of {lake['domain_count']} data domains, {lake['domains_present_count']} are on disk: {uc[UTIL_ACTIVELY_EXPLOITED]} actively "
                     f"exploited, {uc[UTIL_UNDER_EXPLOITED_ON_DISK]} under-exploited and {uc[UTIL_UNCONNECTED_GOLDMINE]} not connected to any "
                     f"engine (utilization {_decimal_str(lake['data_lake_utilization_pct'])}%).")
    else:
        lake_line = "The local data lake could not be inspected in this environment, so data utilization is unverified (0.00%)."
    verdict = (
        f"Of {len(pillars)} profit pillars, {counts[STATUS_LIVE_CAPABLE_DISARMED]} have a live path that ships disarmed, "
        f"{counts[STATUS_COVERED_REAL_DATA_VERIFIED]} are covered on real data, {counts[STATUS_BUILT_BUT_UNDER_EXPLOITED]} are built but "
        f"under-exploited, {counts[STATUS_PARTIAL_OFFLINE_ONLY]} are partial or offline-only and {counts[STATUS_MISSED_UNBUILT_OPPORTUNITY]} "
        + (f"are missed; of {len(frontiers)} further legal frontiers, {len(credited)} have a built engine with a passing causal proof "
           f"(engine and proof only: {real_bt} backtested on real data here, none live) and {len(frontiers) - len(credited)} are not built. "
           if credited else f"are missed; {len(frontiers)} further legal frontiers are not built. ")
        + f"{lake_line} "
        f"Overall estate coverage is {_decimal_str(overall)}% by this audit's strict scoring. "
        "No profit is claimed by this audit: real performance must be read from the registered ledgers, and nothing is armed for live money."
    )
    return {
        "pillar_count": len(pillars),
        "missed_frontier_count": len(frontiers),
        "status_counts": counts,
        "pillar_average_maturity_pct": pillar_avg,
        "overall_estate_coverage_pct": overall,
        "data_lake_utilization_pct": lake["data_lake_utilization_pct"],
        "data_lake_utilization_counts": dict(uc),
        "data_lake_verified": lake["data_lake_verified"],
        "total_engines_verified": len(engines),
        "top_5_biggest_gaps": top5,
        "top_5_pillar_gaps": top5_pillars,
        "live_paths_all_disarmed": disarmed,
        "strategy_performance_ledger_status": ledger_status,
        "state_artifacts_readable": sum(1 for a in arts.values() if a["status"] == "ok"),
        "frontiers_built_causal_proofed": len(credited),
        "missed_frontiers_unbuilt_count": len(frontiers) - len(credited),
        "frontiers_real_data_backtested": real_bt,
        "pillars_built_verified_count": sum(1 for p in pillars if p["engines_built_count"] == p["engines_expected_count"] and p["engines_built_count"] > 0),
        "wave49_frontier_modules_verified": wave49_frontier_mods_verified,
        "wave49_frontier_modules_total": len(_WAVE49_FRONTIER_MODULES),
        "wave49_frontiers_v2_suite_sealed": bool(v2_suite.get("seal_verified")),
        "wave49_frontiers_v2_real_data_verified": _int_or_none(v2_sum.get("real_data_verified_count")) or 0,
        "wave49_frontiers_v2_recorded_failures": _int_or_none(v2_sum.get("real_data_recorded_failure_count")) or 0,
        "wave49_napi_bots_total": len(_NAPI_FLEET_WIRING_W49),
        "wave49_napi_bots_wired": sum(1 for g in napi_w49 if g.get("wired")),
        "frontier_engine_snapshots_sealed": sum(1 for e in sealed.values() if e.get("seal_verified")),
        "frontier_engine_snapshots_total": len(_FRONTIER_ENGINE_SNAPSHOTS),
        "frontier_public_recorders_sealed": sum(1 for e in recorded.values() if e.get("seal_verified")),
        "frontier_public_recorders_total": len(_FRONTIER_RECORDER_SNAPSHOTS),
        "frontier_public_recorder_tapes_present": sum(1 for e in recorded.values() if e.get("tape_present")),
        "wave43_46_snapshots_total": len(_WAVE43_46_SNAPSHOTS),
        "wave43_46_snapshots_sealed": sum(1 for e in wave43_46.values() if e.get("seal_verified")),
        "wave43_46_snapshots_credited": sum(1 for e in wave43_46.values() if e.get("seal_verified") and e.get("credited")),
        "wave43_46_real_data_recorded_failures": sum(1 for e in wave43_46.values()
                                                     if e.get("credit_basis") == "REAL_DATA_REGISTERED_RUN_RECORDED_FAILURE"),
        "wave44a_hot_path_gates_total": len(_HOT_PATH_GATES_44A),
        "wave44a_hot_path_gates_wired": sum(1 for g in gates_44a if g.get("wired")),
        "wave50_51_modules_verified": wave50_51_mods_verified,
        "wave50_51_modules_total": len(_WAVE50_51_MODULES),
        "wave50_pillar_books_sealed": wave50_pillar_books_sealed,
        "wave50_pillar_books_total": len(_WAVE50_PILLAR_BOOK_SCHEMAS),
        "wave50_lake_suite_sealed": bool((wave50_51_suites.get("lake_full_utilization_suite") or {}).get("seal_verified")),
        "wave51_live_rail_matrix_sealed": bool((wave50_51_suites.get("live_rail_promotion_matrix") or {}).get("seal_verified")),
        "wave51_forward_books_sealed": bool((wave50_51_suites.get("forward_books_universal_ledger") or {}).get("seal_verified")),
        "plain_english_executive_verdict": redact_viewer_text(verdict),
    }


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------
def build_estate_verticals_gap_audit_snapshot(data_dir: Any = None, state_dir: Any = None, now_ms: Optional[int] = None,
                                              *, repo_root: Any = None) -> Dict[str, Any]:
    """Build the sealed, viewer-safe master audit. Missing directories degrade to a clean, honest CI result."""
    now = _normalize_now_ms(now_ms)
    ctx = _resolve_context(data_dir, state_dir, repo_root)
    arts = load_state_artifacts(ctx["state_path"])
    lake = _audit_lake(ctx)
    pillars = _audit_pillars(ctx, lake, arts)
    frontiers = _audit_frontiers(ctx, lake, arts)
    sealed = load_frontier_engine_snapshots(ctx["state_path"])
    recorded = load_frontier_recorder_snapshots(ctx["state_path"], ctx["data_path"])
    wave43_46 = load_wave43_46_snapshots(ctx["state_path"])
    gates_44a = audit_hot_path_gates_44a(ctx["root"])
    napi_w49 = audit_rust_napi_fleet_wiring_w49(ctx["root"])
    v2_suite = load_frontiers_v2_suite_snapshot(ctx["state_path"])
    w49_mods_ok = sum(1 for _fid, rel in _WAVE49_FRONTIER_MODULES if _engine_verified(_inspect_engine(ctx["root"], rel)))
    w50_51_suites = load_wave50_51_suite_snapshots(ctx["state_path"])
    w50_51_mods_ok = sum(1 for rel in _WAVE50_51_MODULES if _engine_verified(_inspect_engine(ctx["root"], rel)))
    w50_books_ok = sum(1 for fname in _WAVE50_PILLAR_BOOK_SCHEMAS if _wave50_pillar_book_sealed(ctx["state_path"], fname))
    summary = _summarize(
        lake, pillars, frontiers, arts, sealed, recorded, wave43_46, gates_44a, napi_w49, v2_suite, w49_mods_ok,
        wave50_51_suites=w50_51_suites,
        wave50_51_mods_verified=w50_51_mods_ok,
        wave50_pillar_books_sealed=w50_books_ok,
    )
    degraded = not (lake["data_lake_verified"] or summary["state_artifacts_readable"] > 0)
    payload: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "capstone_wave": CAPSTONE_WAVE,
        "target_control_center_version": TARGET_CONTROL_CENTER_VERSION,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "hard_lines_1_5_clean": True,
        "data_origin": "degraded_clean_ci" if degraded else "local_verified",
        "degraded_clean_ci": degraded,
        "now_ms": now,
        "generated_at_utc": _iso_utc_from_ms(now),
        "data_lake": lake,
        "pillars": pillars,
        "missed_frontiers": frontiers,
        "state_artifacts": [{"key": k, "artifact": a["artifact"], "status": a["status"], "summary": a["summary"]}
                            for k, a in sorted(arts.items())],
        "frontier_engine_snapshots": [sealed[key] for key, *_rest in _FRONTIER_ENGINE_SNAPSHOTS],
        "frontier_public_recorder_snapshots": [recorded[key] for key, *_rest in _FRONTIER_RECORDER_SNAPSHOTS],
        "wave43_46_snapshots": [wave43_46[key] for key, *_rest in _WAVE43_46_SNAPSHOTS],
        "wave44a_hot_path_gates": gates_44a,
        "wave49_napi_fleet_wiring": napi_w49,
        "wave49_frontiers_v2_suite": v2_suite,
        "wave50_51_suites": [w50_51_suites[key] for key, *_rest in _WAVE50_51_SUITES],
        "summary": summary,
    }
    _assert_viewer_safe(payload)
    payload["snapshot_sha256"] = compute_snapshot_sha256(payload)
    return payload


# ---------------------------------------------------------------------------
# CLI (read-only; prints, never writes)
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 35-A estate pillar/engine/data/vertical gap auditor (read-only).")
    ap.add_argument("--data-dir", default=None, help="Local data lake directory (optional).")
    ap.add_argument("--state-dir", default=None, help="Local state directory (optional, read-only).")
    ap.add_argument("--now-ms", type=int, default=None, help="Fixed epoch-ms clock for reproducible output.")
    ap.add_argument("--json", action="store_true", help="Print the full sealed snapshot as JSON.")
    args = ap.parse_args(list(argv) if argv is not None else None)
    snap = build_estate_verticals_gap_audit_snapshot(args.data_dir, args.state_dir, args.now_ms)
    if args.json:
        print(canonical_json(snap))
        return 0
    s = snap["summary"]
    print(f"{SCHEMA}  (Control Center {TARGET_CONTROL_CENTER_VERSION}, {EXECUTION_MODE})")
    print(f"  pillars={s['pillar_count']}  status_counts={s['status_counts']}")
    print(f"  overall_estate_coverage_pct={_decimal_str(s['overall_estate_coverage_pct'])}  "
          f"data_lake_utilization_pct={_decimal_str(s['data_lake_utilization_pct'])}  engines_verified={s['total_engines_verified']}")
    for g in s["top_5_biggest_gaps"]:
        print(f"  gap #{g['rank']}: {g['id']} {_decimal_str(g['gap_score'])}  {g['title'][:90]}")
    print(f"  verdict: {s['plain_english_executive_verdict']}")
    print(f"  snapshot_sha256={snap['snapshot_sha256']}")
    return 0


__all__ = [
    "ALL_COVERAGE_STATUSES", "ALL_UTILIZATION_STATUSES", "EXECUTION_MODE", "LIVE_ORDER_CAPABLE", "PAPER_SHADOW_ONLY", "SCHEMA",
    "TARGET_CONTROL_CENTER_VERSION", "WAVE", "WAVE49_CAPSTONE_TAG", "WAVE50_DOMAIN_EVIDENCE_MAP", "WAVE51_CAPSTONE_TAG",
    "audit_data_lake_utilization", "audit_missed_frontiers", "audit_pillars",
    "audit_hot_path_gates_44a", "audit_rust_napi_fleet_wiring_w49", "build_estate_verticals_gap_audit_snapshot", "canonical_json",
    "compute_snapshot_sha256", "load_frontier_engine_snapshots", "load_frontier_recorder_snapshots", "load_frontiers_v2_suite_snapshot",
    "load_state_artifacts", "load_wave43_46_snapshots", "load_wave50_51_suite_snapshots", "main", "redact_viewer_text", "verify_snapshot_integrity",
]

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
