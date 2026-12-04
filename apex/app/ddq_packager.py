"""APEX Institutional Investor Due-Diligence Questionnaire (DDQ) & Verified Data-Room Packager.

Why
---
Family offices, hedge funds, exchange partners (Intafaced), and commercial licensees
require a standardized, AIMA-aligned institutional Due-Diligence Questionnaire (DDQ)
backed by deterministic, verifiable facts from the APEX codebase rather than static
marketing slides.

Security & safety invariants (per ``docs/GROUND_TRUTH.md`` §0, §4, §6)
----------------------------------------------------------------------
1. Pure Python standard library + safe read-only APEX module imports only.
2. Strictly offline & read-only: zero network sockets, zero unrequested disk writes,
   zero state mutations, zero order placement, zero arming or risk-cap changes.
3. Zero secret file reads: strictly refuses to open ``state/app/token*``,
   ``state/app/viewers.json``, ``state/app/remote.json``, ``state/app/alerts.json``,
   ``state/*/run.ps1``, ``*.key``, ``*.pem``, ``.env*``, or ``server_key.json``.
4. Defense-in-depth scrubbing: redacts every ``0x[0-9a-fA-F]{40,}`` address/key,
   PEM block, Bearer/API secret pattern, and external/executable URL across JSON,
   Markdown, and HTML outputs; emits strict NaN-free JSON (``allow_nan=False``).
5. Zero-CDN, XSS-proof HTML: ``render_ddq_html`` embeds hex-validated CSS custom
   properties via ``apex.app.licensing.render_theme_css``, escapes every interpolated
   string with ``html.escape(..., quote=True)``, and emits zero ``<script>`` tags and
   zero ``http://`` or ``https://`` URLs.

Usage
-----
    python -m apex.app.ddq_packager [--root .] [--format {json,md,html}]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import html
import importlib
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import brand as BR
from . import licensing as LIC
from . import war_room_data as WRD

SCHEMA_VERSION = 1
DDQ_STANDARD = "AIMA-Aligned Institutional DDQ v1.0"

DDQ_SECTION_ORDER: Tuple[str, ...] = (
    "firm_and_architecture",
    "strategy_and_research_discipline",
    "risk_management_and_hard_caps",
    "execution_and_multi_venue_oms",
    "custody_and_key_security",
    "operational_resilience_and_failover",
    "independent_cryptographic_verification",
    "commercial_licensing_tiers",
)

SECTION_META: Dict[str, Tuple[int, str]] = {
    "firm_and_architecture": (1, "Firm & Architecture"),
    "strategy_and_research_discipline": (2, "Strategy & Research Discipline"),
    "risk_management_and_hard_caps": (3, "Risk Management & Hard Caps"),
    "execution_and_multi_venue_oms": (4, "Execution & Multi-Venue OMS"),
    "custody_and_key_security": (5, "Custody & Key Security"),
    "operational_resilience_and_failover": (6, "Operational Resilience & Failover"),
    "independent_cryptographic_verification": (7, "Independent Cryptographic Verification"),
    "commercial_licensing_tiers": (8, "Commercial Licensing Tiers"),
}

STATUS_VERIFIED = "VERIFIED"
STATUS_ATTENTION = "ATTENTION"
STATUS_INCOMPLETE = "INCOMPLETE"

# Documented pilot envelope constants (apex/live/mainnet.py; docs/GROUND_TRUTH.md §4)
DEFAULT_PILOT_HARD_CAP_USD = 5_000.0
DEFAULT_PILOT_MAX_GROSS = 2.0
DEFAULT_PILOT_MAX_COIN = 0.05
DEFAULT_PILOT_MAX_TURNOVER = 4.0
DEFAULT_PILOT_CARRY_MULT = 3.0
DEFAULT_PILOT_MARGIN_MAX = 0.80
DEFAULT_PILOT_MAX_DD = 0.10
DEFAULT_PILOT_MAX_DAY = 0.03

DEFAULT_CLASSIFICATION = "CONFIDENTIAL — INSTITUTIONAL DUE-DILIGENCE DATA ROOM"
DEFAULT_PREPARED_FOR = "Qualified Institutional Investors, Family Offices, Exchange Partners & Commercial Licensees"
DEFAULT_DISCLAIMER = (
    "Read-only institutional due-diligence package generated strictly offline from static source "
    "invariants and non-secret operational metadata. Zero credentials, private keys, tokens, or wallet "
    "addresses were accessed. Automated verification never arms live trading, submits orders, or alters "
    "capital limits; explicit owner sign-off is required for any live deployment. This document is for "
    "informational due-diligence purposes only and does not constitute investment advice or an offer to sell."
)

# --------------------------------------------------------------------------- secret path & content guards
_SECRET_BASENAME_EXACT = frozenset({
    "token",
    "viewers.json",
    "remote.json",
    "alerts.json",
    "run.ps1",
    "server_key.json",
    "mainnet.env",
    "testnet.env",
    ".env",
    "secrets.json",
    "credentials.json",
})
_SECRET_BASENAME_PREFIXES = (".env", "token", "secrets", "credentials")
_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".jks", ".der", ".crt", ".cer", ".env")

_SENSITIVE_DICT_KEYS = frozenset({
    "address",
    "agent_address",
    "wallet_address",
    "private_key",
    "api_key",
    "apikey",
    "secret",
    "api_secret",
    "password",
    "passwd",
    "passphrase",
    "token",
    "auth_token",
    "bearer",
    "alert_url",
    "heartbeat_url",
    "webhook_url",
})

_RE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_RE_PEM_BLOCK = re.compile(
    r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----[\s\S]*?-----END\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"
)
_RE_PEM_LINE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----")
_RE_HEX_ADDR_OR_KEY = re.compile(r"(?<![0-9a-fA-F])0[xX][0-9a-fA-F]{40,}(?![0-9a-fA-F])")
_RE_URL_SCHEME = re.compile(
    r"(?:https?|ftp|ftps|ws|wss|file|javascript|vbscript|data)\s*:\s*[^\s<>\"'`)]*",
    re.IGNORECASE,
)
_RE_PROTO_REL_URL = re.compile(r"(?<![A-Za-z0-9:])//[A-Za-z0-9][A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s<>\"'`)]*")
_RE_WWW_URL = re.compile(r"(?i)\bwww\.[a-z0-9-]+\.[a-z]{2,}[^\s<>\"'`)]*")
_RE_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_RE_SK_TOKEN = re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])")
_RE_GH_PAT = re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}(?![A-Za-z0-9])")
_RE_AWS_KEY = re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")
_RE_QUERY_TOKEN = re.compile(r"([?&]t=)([^&\s\"'<>]+)")
_RE_KV_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|secret(?:[_-]?key)?|password|passwd|private[_-]?key|passphrase|"
    r"hl_mainnet_agent_key|hl_testnet_key|apex_token|x-apex-token)\s*([:=])\s*(['\"]?)([^\s,'\";\)]+)\3"
)
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _rel_posix(path: Path, root: Optional[Path] = None) -> str:
    p = Path(path)
    if root is not None:
        try:
            return p.resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            pass
    return p.as_posix()


def is_secret_path(path: Union[Path, str], root: Optional[Path] = None) -> bool:
    """Return True if ``path`` matches any forbidden secret/token/key/launcher file. Pure path check."""
    p = Path(path)
    name = p.name.lower()
    if name in _SECRET_BASENAME_EXACT:
        return True
    if ".env." in name or name.endswith(".env"):
        return True
    if any(name.endswith(suf) for suf in _SECRET_SUFFIXES):
        return True
    rel = _rel_posix(p, root).lower()
    parts = [part for part in rel.split("/") if part]
    for idx, part in enumerate(parts):
        if part in _SECRET_BASENAME_EXACT:
            return True
        if ".env." in part or part.endswith(".env"):
            return True
        if any(part.endswith(suf) for suf in _SECRET_SUFFIXES):
            return True
        if any(part.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
            if idx == len(parts) - 1 and part.endswith(".py") and "state" not in parts:
                continue
            return True
    if len(parts) >= 2 and parts[0] == "state":
        if parts[-1] == "run.ps1":
            return True
        if len(parts) >= 3 and parts[1] == "app" and parts[2].startswith("token"):
            return True
    return False


def scrub_sensitive_text(value: Any) -> str:
    """Scrub 0x addresses/keys, PEM blocks, URLs, Bearer/API tokens, and secret key-value literals."""
    if value is None:
        return ""
    s = _RE_CONTROL.sub("", str(value))
    s = _RE_PEM_BLOCK.sub("[REDACTED_PEM]", s)
    s = _RE_PEM_LINE.sub("[REDACTED_PEM]", s)
    s = _RE_HEX_ADDR_OR_KEY.sub("[REDACTED]", s)
    s = _RE_URL_SCHEME.sub("[URL_REMOVED]", s)
    s = _RE_PROTO_REL_URL.sub("[URL_REMOVED]", s)
    s = _RE_WWW_URL.sub("[URL_REMOVED]", s)
    s = _RE_BEARER.sub("Bearer [REDACTED]", s)
    s = _RE_SK_TOKEN.sub("[REDACTED]", s)
    s = _RE_GH_PAT.sub("[REDACTED]", s)
    s = _RE_AWS_KEY.sub("[REDACTED]", s)
    s = _RE_QUERY_TOKEN.sub(r"\1[REDACTED]", s)
    s = _RE_KV_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)
    return s


def _to_json_safe(obj: Any) -> Any:
    """Recursively coerce nested structures into deterministic, scrubbed, NaN-free JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, str):
        return scrub_sensitive_text(obj)
    if isinstance(obj, Path):
        return scrub_sensitive_text(obj.as_posix())
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_DICT_KEYS:
                continue
            out[scrub_sensitive_text(ks)] = _to_json_safe(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(item) for item in obj]
    if isinstance(obj, (set, frozenset)):
        items = [_to_json_safe(item) for item in obj]
        return sorted(items, key=lambda x: str(x))
    return scrub_sensitive_text(str(obj))


def _esc(value: Any) -> str:
    """Scrub sensitive tokens/URLs/addresses and strictly HTML-escape (including quotes)."""
    return html.escape(scrub_sensitive_text(value), quote=True)


def _finite(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_import(module_name: str) -> Tuple[Optional[Any], Optional[str]]:
    """Safely import an APEX module without ever raising."""
    try:
        return importlib.import_module(module_name), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {scrub_sensitive_text(str(exc))[:140]}"


def _safe_file_exists(root: Path, rel: str) -> bool:
    """Check existence of a strictly non-secret regular file inside root."""
    cand = root / rel
    if is_secret_path(cand, root):
        return False
    try:
        return cand.is_file() and not cand.is_symlink()
    except OSError:
        return False


def _read_registry_trials_static(root: Path) -> Tuple[Optional[int], str, bool]:
    """Read ``REGISTRY_TRIALS`` via static AST from ``root/apex/trials.py`` with safe fallback."""
    trials_path = root / "apex" / "trials.py"
    if _safe_file_exists(root, "apex/trials.py"):
        try:
            tree = ast.parse(trials_path.read_text(encoding="utf-8", errors="replace"), filename="trials.py")
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "REGISTRY_TRIALS":
                            if (
                                isinstance(node.value, ast.Constant)
                                and isinstance(node.value.value, int)
                                and not isinstance(node.value.value, bool)
                            ):
                                return int(node.value.value), "root:apex/trials.py", True
        except Exception:
            pass
    trials_mod, _ = _safe_import("apex.trials")
    if trials_mod is not None and isinstance(getattr(trials_mod, "REGISTRY_TRIALS", None), int):
        return int(trials_mod.REGISTRY_TRIALS), "installed:apex.trials", False
    return None, "unavailable", False


# --------------------------------------------------------------------------- brand & theme resolution
def _resolve_brand_metadata(
    root: Path,
    brand_cfg: Optional[Mapping[str, Any]],
    now: datetime,
) -> Dict[str, Any]:
    """Resolve non-secret branding metadata and validated theme settings."""
    if brand_cfg is None:
        brand_path = root / "state" / "app" / "brand.json"
        if not is_secret_path(brand_path, root) and brand_path.is_file() and not brand_path.is_symlink():
            base = BR.config(path=brand_path)
        else:
            base = {**BR.DEFAULT_BRAND, "source": "default", "custom_loaded": False}
        cfg: Dict[str, Any] = {}
    else:
        base = {**BR.DEFAULT_BRAND, "source": "caller_override", "custom_loaded": True}
        cfg = dict(brand_cfg) if isinstance(brand_cfg, Mapping) else {}

    def _pick_str(keys: Sequence[str], fallback: str, max_len: int = 160) -> str:
        for k in keys:
            v = cfg.get(k)
            if isinstance(v, str) and v.strip():
                return scrub_sensitive_text(v.strip())[:max_len]
        return scrub_sensitive_text(fallback)[:max_len]

    firm_name = _pick_str(
        ("firm_name", "organization", "brand_name", "name"),
        str(base.get("organization") or "Intafaced / APEX Capital"),
        120,
    )
    organization = _pick_str(
        ("organization", "firm_name"),
        str(base.get("organization") or firm_name),
        120,
    )
    product_name = _pick_str(
        ("product_name",),
        str(base.get("product_name") or "APEX Terminal"),
        80,
    )
    short_name = _pick_str(
        ("short_name",),
        str(base.get("short_name") or "APEX"),
        24,
    )
    tagline = _pick_str(
        ("tagline", "strategy_name", "subtitle"),
        str(base.get("tagline") or "Intafaced Market Maker · Multi-Venue Fund & Pro Terminal"),
        180,
    )
    edition = _pick_str(
        ("edition",),
        str(base.get("edition") or "Proprietary Desk & Institutional Terminal"),
        120,
    )
    classification = _pick_str(("classification",), DEFAULT_CLASSIFICATION, 120)
    prepared_for = _pick_str(("prepared_for", "audience"), DEFAULT_PREPARED_FOR, 160)
    as_of = _pick_str(("as_of",), now.date().isoformat(), 40)
    disclaimer = _pick_str(("disclaimer",), DEFAULT_DISCLAIMER, 800)

    req_theme = str(cfg.get("theme") or LIC.DEFAULT_THEME).strip().lower()
    theme_id = req_theme if req_theme in LIC.THEME_PRESETS else LIC.DEFAULT_THEME

    safe_css_vars: Dict[str, str] = {}
    raw_css_vars = cfg.get("css_vars")
    if isinstance(raw_css_vars, Mapping):
        for rk, rv in raw_css_vars.items():
            if (
                isinstance(rk, str)
                and rk in LIC.ALLOWED_CSS_VARS
                and isinstance(rv, str)
                and _HEX_COLOR_RE.fullmatch(rv.strip())
            ):
                safe_css_vars[rk] = rv.strip().lower()

    # Optional brand.json accent hex override when no explicit --accent was supplied
    raw_accent = cfg.get("accent") if "accent" in cfg else (base.get("accent") if base.get("custom_loaded") else None)
    if isinstance(raw_accent, str) and _HEX_COLOR_RE.fullmatch(raw_accent.strip()) and "--accent" not in safe_css_vars:
        safe_css_vars["--accent"] = raw_accent.strip().lower()

    return {
        "firm_name": firm_name,
        "organization": organization,
        "product_name": product_name,
        "short_name": short_name,
        "tagline": tagline,
        "edition": edition,
        "intafaced_role": scrub_sensitive_text(str(base.get("intafaced_role") or "")),
        "classification": classification,
        "prepared_for": prepared_for,
        "as_of": as_of,
        "theme": theme_id,
        "theme_label": LIC.THEME_PRESETS[theme_id]["label"],
        "css_vars": safe_css_vars,
        "brand_source": "caller_override" if brand_cfg is not None else ("brand.json" if base.get("custom_loaded") else "default"),
        "custom_brand_loaded": bool(base.get("custom_loaded")),
        "white_label_ready": bool(base.get("white_label_ready", True)),
        "workspaces": list(base.get("workspaces") or BR.DEFAULT_BRAND["workspaces"]),
        "editions_catalog": list(base.get("editions_catalog") or BR.DEFAULT_BRAND["editions_catalog"]),
        "disclaimer": disclaimer,
    }


# --------------------------------------------------------------------------- read-only repo telemetry collectors
def _collect_security_audit(root: Path) -> Dict[str, Any]:
    mod, err = _safe_import("apex.security_audit")
    if mod is None or not callable(getattr(mod, "run_audit", None)):
        return {
            "available": False,
            "ok": False,
            "critical_count": 0,
            "total_violations": 0,
            "counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
            "checks": {},
            "total_files_scanned": 0,
            "error": err or "apex.security_audit.run_audit unavailable",
        }
    try:
        # Wave 40-K: memoized on the audited source tree (shared with the War-Room go-live gate); never cached on error.
        rep = WRD.cached_security_audit(root, mod.run_audit)
    except Exception as exc:
        return {
            "available": True,
            "ok": False,
            "critical_count": 1,
            "total_violations": 1,
            "counts": {"CRITICAL": 1, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
            "checks": {},
            "total_files_scanned": 0,
            "error": f"{type(exc).__name__}: {scrub_sensitive_text(str(exc))[:140]}",
        }

    raw_counts = rep.get("counts") if isinstance(rep, Mapping) else {}
    counts = {
        "CRITICAL": int((raw_counts or {}).get("CRITICAL", 0)),
        "HIGH": int((raw_counts or {}).get("HIGH", 0)),
        "MEDIUM": int((raw_counts or {}).get("MEDIUM", 0)),
        "LOW": int((raw_counts or {}).get("LOW", 0)),
    }
    raw_checks = rep.get("checks") if isinstance(rep, Mapping) else {}
    checks: Dict[str, Dict[str, Any]] = {}
    total_scanned = 0
    if isinstance(raw_checks, Mapping):
        for name, info in sorted(raw_checks.items()):
            if not isinstance(info, Mapping):
                continue
            scanned = int(info.get("files_scanned", 0))
            total_scanned += scanned
            checks[str(name)] = {
                "passed": bool(info.get("passed", False)),
                "files_scanned": scanned,
                "violations": int(info.get("violations", 0)),
            }
    raw_findings = rep.get("findings") if isinstance(rep, Mapping) else []
    findings_count = len(raw_findings) if isinstance(raw_findings, Sequence) else 0
    return {
        "available": True,
        "ok": bool(rep.get("ok", False)) and counts["CRITICAL"] == 0,
        "critical_count": counts["CRITICAL"],
        "total_violations": findings_count,
        "counts": counts,
        "checks": checks,
        "total_files_scanned": total_scanned,
    }


def _collect_go_live_report(root: Path, now: datetime) -> Dict[str, Any]:
    mod, err = _safe_import("apex.ops_go_live")
    if mod is None or not callable(getattr(mod, "run_go_live_readiness", None)):
        return {
            "available": False,
            "verdict": "UNAVAILABLE",
            "readiness_score_pct": 0.0,
            "owner_signoff_required": True,
            "gate_counts": {"pass": 0, "warn": 0, "block": 0, "total": 0},
            "gates_by_id": {},
            "blockers": [],
            "warnings": [],
            "error": err or "apex.ops_go_live.run_go_live_readiness unavailable",
        }
    try:
        # Wave 40-K: identical ten-gate report; only the static-audit gate is memoized on the audited source tree.
        rep = WRD.go_live_readiness_cached(mod, root, now_utc=now, cold_budget_s=WRD.ALWAYS_BLOCK)
    except Exception as exc:
        return {
            "available": True,
            "verdict": "ERROR",
            "readiness_score_pct": 0.0,
            "owner_signoff_required": True,
            "gate_counts": {"pass": 0, "warn": 0, "block": 1, "total": 0},
            "gates_by_id": {},
            "blockers": [{"id": "ops_go_live_error", "plain_english": scrub_sensitive_text(str(exc))[:140]}],
            "warnings": [],
            "error": f"{type(exc).__name__}: {scrub_sensitive_text(str(exc))[:140]}",
        }

    gates_by_id: Dict[str, Dict[str, Any]] = {}
    for g in rep.get("gates") or []:
        if isinstance(g, Mapping) and g.get("id"):
            gates_by_id[str(g["id"])] = dict(g)

    score = _finite(rep.get("readiness_score_pct"))
    return {
        "available": True,
        "verdict": str(rep.get("verdict") or "NEEDS_ATTENTION"),
        "readiness_score_pct": round(score, 1) if score is not None else 0.0,
        "owner_signoff_required": bool(rep.get("owner_signoff_required", True)),
        "gate_counts": dict(rep.get("gate_counts") or {"pass": 0, "warn": 0, "block": 0, "total": len(gates_by_id)}),
        "gates_by_id": gates_by_id,
        "blockers": list(rep.get("blockers") or []),
        "warnings": list(rep.get("warnings") or []),
    }


def _collect_mission_control_slices(root: Path, now: datetime) -> Dict[str, Dict[str, Any]]:
    """Collect venues, strategies, and terminal slices via ``apex.cli_mission_control`` without duplicating audits."""
    mod, err = _safe_import("apex.cli_mission_control")
    if mod is None or not callable(getattr(mod, "build_mission_control_snapshot", None)):
        return {
            "available": {"ok": False, "error": err or "apex.cli_mission_control unavailable"},
            "venues": {},
            "strategies": {},
            "terminal": {},
        }
    def _collect() -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {"available": {"ok": True}}
        for mode in ("venues", "strategies", "terminal"):
            try:
                snap = mod.build_mission_control_snapshot(root=root, mode=mode, now_utc=now)
                out[mode] = dict(snap.get(mode) or {})
            except Exception as exc:
                out[mode] = {"collected": False, "error": f"{type(exc).__name__}: {scrub_sensitive_text(str(exc))[:140]}"}
        return out

    # Wave 40-K: the venues / strategies / terminal slices are pure functions of the source tree under ``apex/`` (the
    # 110-exchange CCXT discovery and the strategy docstring AST pass cost ~0.5 s per rebuild), so an unchanged tree is
    # served from the same fingerprint-keyed memo as the static audit; an errored slice is never cached.
    return WRD.memoized_on_source_tree(
        "ddq_mission_control_slices",
        root,
        mod.build_mission_control_snapshot,
        _collect,
        cacheable=lambda res: not any(
            isinstance(res.get(m), Mapping) and res[m].get("collected") is False for m in ("venues", "strategies", "terminal")
        ),
    )


def prewarm_ddq(root: Union[Path, str] = Path(".")) -> bool:
    """Heat the DDQ's expensive memos (static audit, go-live gate 1, mission-control slices) off the request thread.

    Meant for the app's boot-time warm-up thread. Returns ``True`` once the daemon warm-up is running (a second call joins
    it); failures only leave the memos cold, so the next real request simply pays the original cost.
    """
    base = Path(root).resolve()

    def _warm() -> None:
        now = _utc_now(None)
        _collect_security_audit(base)
        _collect_go_live_report(base, now)
        _collect_mission_control_slices(base, now)

    WRD.start_background("ddq_prewarm", base, _warm)
    return True


# --------------------------------------------------------------------------- 8 AIMA section builders
def _section_1_firm_and_architecture(
    brand_meta: Dict[str, Any],
    go_live: Dict[str, Any],
    mc_terminal: Dict[str, Any],
    mc_venues: Dict[str, Any],
) -> Dict[str, Any]:
    term_gate = go_live["gates_by_id"].get("terminal_and_ops_ui") or {}
    signoff_gate = go_live["gates_by_id"].get("owner_signoff_gate") or {}
    ifx = mc_venues.get("intafaced_adapter") if isinstance(mc_venues.get("intafaced_adapter"), Mapping) else {}

    term_present = int(mc_terminal.get("present_count", 0))
    term_total = int(mc_terminal.get("total_count", 10))
    core_present = int(mc_terminal.get("core_present_count", 0))
    core_total = int(mc_terminal.get("core_total_count", 6))

    if term_gate.get("status") == "PASS" and core_present >= core_total and core_total > 0:
        status = STATUS_VERIFIED
    elif term_present > 0 or go_live.get("available"):
        status = STATUS_ATTENTION if term_present > 0 else STATUS_INCOMPLETE
    else:
        status = STATUS_INCOMPLETE

    facts = {
        "firm_name": brand_meta["firm_name"],
        "organization": brand_meta["organization"],
        "product_name": brand_meta["product_name"],
        "tagline": brand_meta["tagline"],
        "edition": brand_meta["edition"],
        "intafaced_boundary_role": brand_meta["intafaced_role"] or "House Market-Maker & Multi-Venue Liquidity Router",
        "intafaced_adapter_decoupled": bool(ifx.get("ready")),
        "system_domains": [
            "Research & Validation (strictly causal, no order authority)",
            "Pure Signal / Target Generation (deterministic, I/O-separated)",
            "Execution / Multi-Venue OMS (idempotent SentJournal & signing boundary)",
            "Risk Management & Kill Switches (risk-reduction only, never increases exposure)",
            "Public Market Data Recorders (read-only public feeds, zero keys)",
            "Append-Only Hash-Chained Forward Ledger (RFC 3161 + OpenTimestamps)",
            "Unified APEX Control Center (loopback-only, zero-CDN, role-isolated)",
        ],
        "terminal_workspaces": [w.get("id") for w in brand_meta.get("workspaces") or [] if isinstance(w, Mapping)],
        "terminal_assets_verified": f"{term_present}/{term_total} (core {core_present}/{core_total})",
        "go_live_verdict": go_live.get("verdict"),
        "go_live_score_pct": go_live.get("readiness_score_pct"),
        "owner_signoff_required": bool(go_live.get("owner_signoff_required", True)),
        "owner_signoff_gate_status": signoff_gate.get("status", "WARN"),
    }

    qa = [
        {
            "q_id": "1.1",
            "question": "Describe the firm structure, institutional mandate, and architectural separation from Intafaced Exchange.",
            "answer": (
                f"{brand_meta['firm_name']} operates {brand_meta['product_name']} ({brand_meta['edition']}). "
                "APEX is engineered as a standalone, self-hosted quantitative trading, house market-making, "
                "and institutional portfolio platform. Its interface to Intafaced Exchange runs exclusively "
                "through a decoupled MultiVenueAdapter boundary with zero cross-repository code imports."
            ),
            "evidence": (
                f"brand.source={brand_meta['brand_source']}; "
                f"intafaced_adapter_ready={bool(ifx.get('ready'))}"
            ),
        },
        {
            "q_id": "1.2",
            "question": "How are research, signal generation, execution, risk, and reporting domains isolated?",
            "answer": (
                "APEX enforces seven hard domain boundaries: research studies and pure strategy functions "
                "cannot import signing or live-venue libraries; execution and OMS signing live strictly "
                "behind explicit arming gates; risk controls can only hold or reduce exposure; public data "
                "recorders hold zero keys; and the operations terminal binds solely to loopback with zero CDNs."
            ),
            "evidence": (
                f"terminal_assets={term_present}/{term_total}; "
                f"terminal_gate={term_gate.get('status', 'UNAVAILABLE')}"
            ),
        },
        {
            "q_id": "1.3",
            "question": "Can automated tooling or remote users self-authorize live capital deployment?",
            "answer": (
                "No. Automated readiness scoring is hard-capped at 95.0% while Gate 10 (owner_signoff_gate) "
                "permanently remains WARN. Enabling real capital or raising HARD_CAP_USD requires explicit "
                "human owner sign-off and a typed confirmation phrase in the local operator console."
            ),
            "evidence": (
                f"go_live_verdict={go_live.get('verdict')}; "
                f"readiness_score_pct={go_live.get('readiness_score_pct')}; "
                f"owner_signoff_required={facts['owner_signoff_required']}"
            ),
        },
    ]

    return {
        "number": 1,
        "id": "firm_and_architecture",
        "title": "Firm & Architecture",
        "status": status,
        "summary": (
            f"{brand_meta['firm_name']} — {brand_meta['product_name']} operates across 7 isolated system domains, "
            f"with {term_present}/{term_total} unified zero-CDN Terminal assets verified and permanent "
            f"human-in-the-loop go-live governance (verdict: {go_live.get('verdict')}, "
            f"score: {go_live.get('readiness_score_pct')}%)."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_2_strategy_and_research(
    root: Path,
    mc_strategies: Dict[str, Any],
    sec_audit: Dict[str, Any],
    trials_count: Optional[int],
    trials_source: str,
    trials_in_root: bool,
) -> Dict[str, Any]:
    engine_count = int(mc_strategies.get("engine_count", 0))
    runner_count = int(mc_strategies.get("runner_count", 0))
    engines_list = [
        str(e.get("name"))
        for e in (mc_strategies.get("engines") or [])
        if isinstance(e, Mapping) and e.get("name")
    ]
    orch = mc_strategies.get("orchestrator") if isinstance(mc_strategies.get("orchestrator"), Mapping) else {}
    live_default_sleeves = int(orch.get("live_authorized_default_count", 0))

    purity_chk = (sec_audit.get("checks") or {}).get("strategy_purity") or {}
    purity_passed = bool(purity_chk.get("passed", False))

    validation_modules = {
        "holdout_open_once": _safe_file_exists(root, "apex/validation/holdout.py"),
        "overfit_pbo_cscv": _safe_file_exists(root, "apex/validation/overfit.py"),
        "promotion_pipeline": _safe_file_exists(root, "apex/validation/promotion_pipeline.py"),
    }

    if (
        engine_count > 0
        and trials_in_root
        and (trials_count or 0) > 0
        and purity_passed
        and live_default_sleeves == 0
    ):
        status = STATUS_VERIFIED
    elif engine_count > 0 or (trials_count or 0) > 0:
        status = STATUS_ATTENTION if live_default_sleeves == 0 else STATUS_INCOMPLETE
    else:
        status = STATUS_INCOMPLETE

    facts = {
        "registry_trials": trials_count,
        "registry_trials_source": trials_source,
        "trials_file_present_in_root": trials_in_root,
        "strategy_engine_count": engine_count,
        "study_runner_count": runner_count,
        "strategy_engines": engines_list,
        "strategy_purity_audit_passed": purity_passed,
        "strategy_purity_files_scanned": int(purity_chk.get("files_scanned", 0)),
        "orchestrator_present": bool(orch.get("file_present", False)),
        "orchestrator_sleeve_count": int(orch.get("sleeve_count", 0)),
        "orchestrator_live_authorized_defaults": live_default_sleeves,
        "validation_modules": validation_modules,
        "portfolio_promotion_gates": {
            "profit_factor_min": 1.2,
            "psr_min": 0.95,
            "dsr_min": 0.90,
            "bootstrap_95_max_dd_cap": 0.25,
            "min_trades": 100,
        },
        "causal_mandates": [
            "Pre-registration in docs/HL_EDGE.md before observing results",
            "Firm-wide Deflated Sharpe Ratio (DSR) scaled by REGISTRY_TRIALS",
            "One-shot cryptographic holdout lock via apex/validation/holdout.open_once",
            "Purged K-fold / CSCV Probability of Backtest Overfitting (PBO) & embargo",
            "Mandatory lookahead-shuffling test on every new signal",
        ],
    }

    qa = [
        {
            "q_id": "2.1",
            "question": "How does APEX prevent data-mining bias, lookahead leakage, and backtest overfitting?",
            "answer": (
                f"Every research cluster is pre-registered before execution and increments the firm-wide "
                f"trial counter (REGISTRY_TRIALS={trials_count}), which deflates every new Deflated Sharpe "
                "Ratio (DSR). Signals must pass causal closed-bar timestamp enforcement, a mandatory "
                "lookahead-shuffling test, purged walk-forward / CSCV PBO checks, double-cost stress tests, "
                "and one-shot holdout locks recorded with commit and code hashes."
            ),
            "evidence": (
                f"REGISTRY_TRIALS={trials_count} ({trials_source}); "
                f"holdout_guard={validation_modules['holdout_open_once']}; "
                f"overfit_pbo={validation_modules['overfit_pbo_cscv']}"
            ),
        },
        {
            "q_id": "2.2",
            "question": "What strategies are installed and how are signal modules isolated from execution keys?",
            "answer": (
                f"The repository inventories {engine_count} pure strategy engine module(s) and "
                f"{runner_count} study runner(s). Static AST enforcement (security_audit.strategy_purity) "
                "forbids any strategy module from importing signing libraries, exchange clients, or "
                "apex.live execution paths, keeping signal generation deterministic and I/O-free."
            ),
            "evidence": (
                f"engine_count={engine_count}; runner_count={runner_count}; "
                f"strategy_purity_passed={purity_passed}"
            ),
        },
        {
            "q_id": "2.3",
            "question": "What quantitative bar is required before promoting a strategy from shadow/paper to live capital?",
            "answer": (
                "Passing backtest gates (Profit Factor > 1.2, PSR > 0.95, DSR > 0.90, bootstrap 95th-pct "
                "max DD < 25%, >= 100 trades) earns only a forward paper run — never live capital. "
                "Central-book sleeves default strictly to non-live states (0 sleeves LIVE_AUTHORIZED by "
                "default), and promotion requires pre-registered forward evidence plus explicit owner sign-off."
            ),
            "evidence": (
                f"orchestrator_present={facts['orchestrator_present']}; "
                f"live_authorized_defaults={live_default_sleeves}"
            ),
        },
    ]

    return {
        "number": 2,
        "id": "strategy_and_research_discipline",
        "title": "Strategy & Research Discipline",
        "status": status,
        "summary": (
            f"{engine_count} strategy engine(s) (+{runner_count} study runner(s)) governed by "
            f"REGISTRY_TRIALS={trials_count} DSR deflation, one-shot holdout locks, fail-closed "
            f"sleeve defaults ({live_default_sleeves} live-authorized), and static strategy-purity auditing."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_3_risk_management(root: Path, go_live: Dict[str, Any]) -> Dict[str, Any]:
    risk_gate = go_live["gates_by_id"].get("risk_envelope") or {}
    kill_gate = go_live["gates_by_id"].get("kill_switch_infrastructure") or {}
    oms_gate = go_live["gates_by_id"].get("oms_safety_defaults") or {}

    risk_ev = risk_gate.get("evidence") if isinstance(risk_gate.get("evidence"), Mapping) else {}
    kill_ev = kill_gate.get("evidence") if isinstance(kill_gate.get("evidence"), Mapping) else {}
    oms_ev = oms_gate.get("evidence") if isinstance(oms_gate.get("evidence"), Mapping) else {}

    hard_cap = _finite(risk_ev.get("hard_cap_usd"))
    max_gross = _finite(risk_ev.get("max_gross"))
    max_coin = _finite(risk_ev.get("max_coin"))
    max_turnover = _finite(risk_ev.get("max_turnover"))
    carry_mult = _finite(risk_ev.get("mainnet_core_carry_mult"))
    margin_max = _finite(risk_ev.get("margin_max"))
    stop_pct = _finite(kill_ev.get("exch_stops_default_pct"))
    active_halts = list(kill_ev.get("active_halt_flags") or [])
    active_flattens = list(kill_ev.get("active_flatten_flags") or [])

    stress_present = _safe_file_exists(root, "apex/risk/stress_engine.py")
    order_gate_present = _safe_file_exists(root, "apex/live/order_gate.py")

    if risk_gate.get("status") == "PASS" and kill_gate.get("status") == "PASS":
        status = STATUS_VERIFIED
    elif risk_gate.get("status") == "BLOCK" or kill_gate.get("status") == "BLOCK":
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_ATTENTION

    cap_disp = hard_cap if hard_cap is not None else DEFAULT_PILOT_HARD_CAP_USD
    gross_disp = max_gross if max_gross is not None else DEFAULT_PILOT_MAX_GROSS
    coin_disp = max_coin if max_coin is not None else DEFAULT_PILOT_MAX_COIN
    margin_disp = margin_max if margin_max is not None else DEFAULT_PILOT_MARGIN_MAX

    facts = {
        "risk_envelope_gate_status": risk_gate.get("status", "UNAVAILABLE"),
        "kill_switch_gate_status": kill_gate.get("status", "UNAVAILABLE"),
        "pilot_hard_cap_usd": hard_cap,
        "pilot_max_gross_leverage": max_gross,
        "pilot_max_coin_fraction": max_coin,
        "pilot_max_turnover": max_turnover,
        "pilot_carry_multiplier": carry_mult,
        "pilot_margin_max": margin_max,
        "pilot_max_drawdown_stop": DEFAULT_PILOT_MAX_DD,
        "pilot_max_day_loss_stop": DEFAULT_PILOT_MAX_DAY,
        "fail_closed_risk_guard": bool(oms_ev.get("fail_closed_risk_guard", False)),
        "explicit_arm_gate": bool(oms_ev.get("explicit_arm_gate", False)),
        "risk_governor_present": bool(risk_ev.get("risk_governor_present", False)),
        "adl_monitor_present": bool(risk_ev.get("adl_monitor_present", False)),
        "stress_engine_present": stress_present,
        "order_gate_present": order_gate_present,
        "exch_stops_default_pct": stop_pct,
        "exch_stops_strict_bool_and_host_tag": bool(kill_ev.get("exch_stops_strict_bool_and_host_tag", False)),
        "active_halt_flags": active_halts,
        "active_flatten_flags": active_flattens,
        "risk_tripped_reason": risk_ev.get("risk_tripped"),
    }

    qa = [
        {
            "q_id": "3.1",
            "question": "What hard capital, leverage, concentration, and margin limits are enforced in code?",
            "answer": (
                f"Stage-1 mainnet deployment is code-capped at HARD_CAP_USD=${cap_disp:,.0f} (raising it "
                "requires a code change and explicit owner re-arming), with hard limits of "
                f"{gross_disp:.1f}x gross exposure, {coin_disp * 100:.0f}% max per-coin equity weight, "
                f"{margin_disp * 100:.0f}% real margin ceiling, 10% peak-to-trough drawdown stop, and "
                "3% daily loss stop."
            ),
            "evidence": (
                f"risk_envelope={risk_gate.get('status', 'UNAVAILABLE')}; "
                f"hard_cap_usd={hard_cap}; max_gross={max_gross}; max_coin={max_coin}"
            ),
        },
        {
            "q_id": "3.2",
            "question": "How do drawdown trips, HALT/FLATTEN kill switches, and unreadable risk state behave?",
            "answer": (
                "Risk controls are strictly fail-closed: an unreadable or corrupt risk.json is treated as "
                "sticky-tripped (RISK_UNREADABLE). Drawdown or daily-loss breaches confirm on a 20-second "
                "second read, flatten positions, and stay tripped until manually cleared after autopsy. "
                "HALT blocks new risk openings while FLATTEN closes and holds flat; risk reductions "
                "(reduce_only) are never blocked by OrderGate or HALT."
            ),
            "evidence": (
                f"fail_closed_risk_guard={facts['fail_closed_risk_guard']}; "
                f"kill_switch_gate={kill_gate.get('status', 'UNAVAILABLE')}; "
                f"active_halt={len(active_halts)}; active_flatten={len(active_flattens)}"
            ),
        },
        {
            "q_id": "3.3",
            "question": "What exchange-side protections and tail-risk monitors protect against venue shocks or ADL?",
            "answer": (
                "APEX ships machine-tagged, reduce-only exchange-side stop-market orders (exch_stops.py, "
                f"default {stop_pct * 100:.0f}% mark-triggered stop band when configured), an alert-only "
                "Auto-Deleveraging (ADL) priority monitor (apex/adl.py), and an institutional portfolio "
                "stress / VaR engine."
                if stop_pct is not None
                else "APEX defines machine-tagged, reduce-only exchange-side stop-market infrastructure "
                "(apex/live/exch_stops.py), an alert-only Auto-Deleveraging (ADL) priority monitor, and "
                "a portfolio stress / VaR module."
            ),
            "evidence": (
                f"exch_stops_pct={stop_pct}; adl_monitor={facts['adl_monitor_present']}; "
                f"stress_engine={stress_present}"
            ),
        },
    ]

    return {
        "number": 3,
        "id": "risk_management_and_hard_caps",
        "title": "Risk Management & Hard Caps",
        "status": status,
        "summary": (
            f"Risk envelope gate is {risk_gate.get('status', 'UNAVAILABLE')} and kill-switch gate is "
            f"{kill_gate.get('status', 'UNAVAILABLE')}; pilot hard cap ${cap_disp:,.0f}, "
            f"{gross_disp:.1f}x gross, {coin_disp * 100:.0f}% per-coin cap, 10% DD / 3% daily stops, "
            "and unblockable reduce-only kill semantics."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_4_execution_and_oms(
    root: Path,
    go_live: Dict[str, Any],
    mc_venues: Dict[str, Any],
) -> Dict[str, Any]:
    oms_gate = go_live["gates_by_id"].get("oms_safety_defaults") or {}
    mv_gate = go_live["gates_by_id"].get("multi_venue_readiness") or {}
    oms_ev = oms_gate.get("evidence") if isinstance(oms_gate.get("evidence"), Mapping) else {}
    mv_ev = mv_gate.get("evidence") if isinstance(mv_gate.get("evidence"), Mapping) else {}

    ccxt_d = mc_venues.get("ccxt") if isinstance(mc_venues.get("ccxt"), Mapping) else {}
    vp_d = mc_venues.get("venue_profiles") if isinstance(mc_venues.get("venue_profiles"), Mapping) else {}
    ifx_d = mc_venues.get("intafaced_adapter") if isinstance(mc_venues.get("intafaced_adapter"), Mapping) else {}

    reconcile_present = _safe_file_exists(root, "apex/ops_reconcile.py")
    marathon_present = _safe_file_exists(root, "apex/ops_paper_marathon.py")

    if oms_gate.get("status") == "PASS" and mv_gate.get("status") == "PASS":
        status = STATUS_VERIFIED
    elif oms_gate.get("status") == "BLOCK" or mv_gate.get("status") == "BLOCK":
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_ATTENTION

    ccxt_total = int(ccxt_d.get("total_venues", 0))
    verticals_active = int(ccxt_d.get("active_vertical_count", 0))
    profile_count = int(vp_d.get("profile_count", 0))
    live_paths = list(vp_d.get("live_order_paths") or [])
    switch_count = int(oms_ev.get("oms_switch_count", 0))
    switches_on = list(oms_ev.get("oms_switches_default_on") or [])

    facts = {
        "oms_safety_gate_status": oms_gate.get("status", "UNAVAILABLE"),
        "multi_venue_gate_status": mv_gate.get("status", "UNAVAILABLE"),
        "oms_boolean_switch_count": switch_count,
        "oms_switches_default_on": switches_on,
        "oms_launch_posture_match": oms_ev.get("launch_posture_match") is True,
        "ccxt_offline_universe_available": bool(ccxt_d.get("available", False)),
        "ccxt_total_venues": ccxt_total,
        "ccxt_active_vertical_count": verticals_active,
        "ccxt_by_vertical": dict(ccxt_d.get("by_vertical") or {}),
        "apex_venue_profile_count": profile_count,
        "live_order_paths": live_paths,
        "non_live_profile_count": int(vp_d.get("non_live_count", 0)),
        "installed_venue_adapters": sorted((mv_ev.get("installed_adapters") or {}).keys())
        if isinstance(mv_ev.get("installed_adapters"), Mapping)
        else [],
        "intafaced_adapter_ready": bool(ifx_d.get("ready", False)),
        "intafaced_default_mode": str(ifx_d.get("default_mode") or "paper"),
        "reconciliation_engine_present": reconcile_present,
        "paper_marathon_drill_present": marathon_present,
        "execution_controls": {
            "idempotent_cloid": "sha256(cycle|coin|leg)[:32] with machine tag logged to SentJournal before send",
            "order_tif_and_band": "Market IOC limit within 0.5% slippage and 100 bp decision-mid price band",
            "precision_rounding": "Venue-native price_to_precision / amount_to_precision; $10 minimum notional",
            "builder_fee_opt_out": "CCXT_QUIET disables frontend builder-code fee approvals",
        },
    }

    qa = [
        {
            "q_id": "4.1",
            "question": "How is multi-venue connectivity structured and which venues can send live orders?",
            "answer": (
                f"APEX maps {ccxt_total} CCXT venues across {verticals_active}/5 product verticals "
                f"(spot, perp, future, option, DEX) alongside {profile_count} explicit APEX venue profiles "
                "and a decoupled Intafaced Exchange adapter. Every secondary CEX and Intafaced adapter "
                "defaults strictly to paper-only mode (allow_live=False); only the audited Hyperliquid path "
                "carries a live order implementation, which remains disarmed by default."
            ),
            "evidence": (
                f"multi_venue_gate={mv_gate.get('status', 'UNAVAILABLE')}; "
                f"live_order_paths={live_paths or ['none']}; "
                f"intafaced_ready={facts['intafaced_adapter_ready']}"
            ),
        },
        {
            "q_id": "4.2",
            "question": "How does the OMS guarantee order idempotency and prevent duplicate fills after timeouts?",
            "answer": (
                "Every order and cancel carries a deterministic client order ID (cloid) derived from cycle, "
                "coin, and leg plus a unique machine tag, persisted to write-ahead SentJournal / "
                "sent_cloids.jsonl BEFORE transmission. Orders use IOC limits capped at 0.5% slippage "
                "inside a 100 bp decision-mid price band, rounded strictly by venue precision, and foreign "
                "fills trigger immediate discrepancy alerts."
            ),
            "evidence": (
                f"oms_safety_gate={oms_gate.get('status', 'UNAVAILABLE')}; "
                f"oms_switches={switch_count} (default_on={len(switches_on)})"
            ),
        },
        {
            "q_id": "4.3",
            "question": "How are exchange positions, fills, and execution edge cases reconciled and chaos-tested?",
            "answer": (
                "APEX includes a deterministic, Decimal-exact 3-way reconciliation engine "
                "(Internal OMS vs. Exchange vs. SentJournal) with an 8-component zero-residual PnL "
                "attribution waterfall (apex/ops_reconcile.py), plus an offline 6-drill chaos & "
                "paper-marathon certification suite (apex/ops_paper_marathon.py) testing timeout-after-accept "
                "idempotency, HTTP 429 rate-limit isolation, stale/crossed books, and flash-crash margin stops."
            ),
            "evidence": (
                f"ops_reconcile={reconcile_present}; ops_paper_marathon={marathon_present}"
            ),
        },
    ]

    return {
        "number": 4,
        "id": "execution_and_multi_venue_oms",
        "title": "Execution & Multi-Venue OMS",
        "status": status,
        "summary": (
            f"OMS safety gate {oms_gate.get('status', 'UNAVAILABLE')} ({switch_count} switches, "
            f"{len(switches_on)} defaulted ON) and multi-venue gate {mv_gate.get('status', 'UNAVAILABLE')}; "
            f"{ccxt_total} CCXT venues ({verticals_active}/5 verticals), {profile_count} APEX profiles, "
            f"Intafaced adapter {'ready (paper default)' if facts['intafaced_adapter_ready'] else 'not present'}."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_5_custody_and_security(
    root: Path,
    sec_audit: Dict[str, Any],
    go_live: Dict[str, Any],
) -> Dict[str, Any]:
    sec_gate = go_live["gates_by_id"].get("security_posture") or {}
    checks = sec_audit.get("checks") if isinstance(sec_audit.get("checks"), Mapping) else {}
    passed_checks = sum(1 for c in checks.values() if isinstance(c, Mapping) and c.get("passed"))
    total_checks = len(checks)

    compose_present = _safe_file_exists(root, "deploy/compose.yml")
    dockerfile_present = _safe_file_exists(root, "deploy/Dockerfile")

    if sec_audit.get("ok") and int(sec_audit.get("critical_count", 0)) == 0 and sec_gate.get("status") == "PASS":
        status = STATUS_VERIFIED
    elif int(sec_audit.get("critical_count", 0)) > 0 or not sec_audit.get("ok"):
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_ATTENTION

    facts = {
        "custody_model": "100% self-hosted on client-owned PC or VPS; zero third-party custody",
        "api_wallet_scope": "Trade-only API wallet; withdrawals disabled at exchange level",
        "mainnet_signer_allowlist": ["order", "cancelByCloid"],
        "static_security_audit_ok": bool(sec_audit.get("ok", False)),
        "critical_violations": int(sec_audit.get("critical_count", 0)),
        "total_violations": int(sec_audit.get("total_violations", 0)),
        "total_files_scanned": int(sec_audit.get("total_files_scanned", 0)),
        "security_checks_passed": f"{passed_checks}/{total_checks}",
        "security_checks": checks,
        "security_posture_gate_status": sec_gate.get("status", "UNAVAILABLE"),
        "network_perimeter": "Strict 127.0.0.1 loopback bind + private Tailscale TLS (zero public inbound ports)",
        "browser_headers": [
            "Strict zero-CDN Content-Security-Policy (default-src 'self'; script-src 'self'; frame-ancestors 'none')",
            "X-Frame-Options: DENY",
            "X-Content-Type-Options: nosniff",
            "Referrer-Policy: no-referrer",
            "HttpOnly session cookies + constant-time hmac.compare_digest",
        ],
        "container_hardening": {
            "compose_present": compose_present,
            "dockerfile_present": dockerfile_present,
            "non_root_user": "USER apex",
            "mainnet_ro_mount": "state/mainnet mounted read-only on non-mainnet containers (Audit Y07)",
        },
        "zero_secret_data_room_guard": True,
    }

    qa = [
        {
            "q_id": "5.1",
            "question": "Who holds asset custody and what permissions do trading API keys possess?",
            "answer": (
                "Assets remain 100% self-custodied in the client's own exchange account; APEX has zero "
                "third-party custody. Live execution uses a delegated trade-only API wallet with "
                "withdrawals disabled at the exchange. Inside APEX, the mainnet signer allowlists strictly "
                "('order', 'cancelByCloid') — zero transfer, withdrawal, or spot-send actions exist."
            ),
            "evidence": (
                f"security_posture_gate={sec_gate.get('status', 'UNAVAILABLE')}; "
                "allowed_actions=['order', 'cancelByCloid']"
            ),
        },
        {
            "q_id": "5.2",
            "question": "How are private keys, tokens, and credentials isolated from source code, backups, and LP exports?",
            "answer": (
                "Secrets live exclusively outside Git, outside Docker images, and outside checksummed "
                "recovery bundles (root-only environment files or local excluded state). Automated static "
                f"auditing (apex.security_audit) verified {passed_checks}/{total_checks} security invariants "
                f"across {facts['total_files_scanned']} source files with {facts['critical_violations']} "
                "critical finding(s). All LP tear sheets and DDQ packages refuse to open secret files and "
                "actively redact 0x addresses, keys, tokens, and external URLs."
            ),
            "evidence": (
                f"security_audit_ok={facts['static_security_audit_ok']}; "
                f"critical={facts['critical_violations']}; "
                f"files_scanned={facts['total_files_scanned']}"
            ),
        },
        {
            "q_id": "5.3",
            "question": "How is the APEX Control Center secured against unauthorized access, XSS, and viewer privilege escalation?",
            "answer": (
                "The Control Center binds exclusively to loopback (127.0.0.1) and is accessed remotely "
                "only over private Tailscale TLS with an explicit Host allowlist. Authentication uses "
                "constant-time hmac.compare_digest and HttpOnly cookies. Viewer/LP tokens are hard-locked "
                "to read-only (for_viewer() field redaction, 403 on all POSTs and OWNER_ONLY routes), "
                "while strict zero-CDN CSP and X-Frame-Options: DENY headers eliminate third-party scripts."
            ),
            "evidence": (
                f"server_headers_passed={bool((checks.get('server_security_headers') or {}).get('passed', False))}; "
                f"viewer_isolation_passed={bool((checks.get('viewer_isolation') or {}).get('passed', False))}"
            ),
        },
    ]

    return {
        "number": 5,
        "id": "custody_and_key_security",
        "title": "Custody & Key Security",
        "status": status,
        "summary": (
            f"Static security audit is {'PASS' if facts['static_security_audit_ok'] else 'FAIL'} "
            f"({passed_checks}/{total_checks} checks passed, {facts['critical_violations']} criticals, "
            f"{facts['total_files_scanned']} files scanned); 100% self-hosted zero-custody architecture "
            "with trade-only API signer allowlist and strict loopback/Tailscale isolation."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_6_operational_resilience(root: Path, go_live: Dict[str, Any]) -> Dict[str, Any]:
    dr_gate = go_live["gates_by_id"].get("disaster_recovery") or {}
    data_gate = go_live["gates_by_id"].get("recorder_and_data_freshness") or {}
    dr_ev = dr_gate.get("evidence") if isinstance(dr_gate.get("evidence"), Mapping) else {}
    data_ev = data_gate.get("evidence") if isinstance(data_gate.get("evidence"), Mapping) else {}

    resilience_modules = {
        "checksummed_recovery": _safe_file_exists(root, "apex/recovery.py"),
        "durable_atomic_fsutil": _safe_file_exists(root, "apex/fsutil.py"),
        "singleton_locks": _safe_file_exists(root, "apex/singleton.py"),
        "quiet_loop_deadman": _safe_file_exists(root, "apex/live/quiet_alert.py"),
        "incident_sentinel": _safe_file_exists(root, "apex/ops_incident_sentinel.py"),
        "restart_on_boot": _safe_file_exists(root, "apex/live/restart_on_boot.py"),
        "keepalive_script": _safe_file_exists(root, "scripts/keepalive.ps1"),
        "docker_compose": _safe_file_exists(root, "deploy/compose.yml"),
        "image_pin_verifier": _safe_file_exists(root, "scripts/verify_image_pins.py"),
    }

    if dr_gate.get("status") == "PASS" and data_gate.get("status") == "PASS":
        status = STATUS_VERIFIED
    elif dr_gate.get("status") == "PASS":
        status = STATUS_VERIFIED if data_ev.get("mode") == "empty_checkout_ci" else STATUS_ATTENTION
    elif dr_gate.get("status") == "BLOCK":
        status = STATUS_INCOMPLETE
    else:
        status = STATUS_ATTENTION

    facts = {
        "disaster_recovery_gate_status": dr_gate.get("status", "UNAVAILABLE"),
        "recorder_freshness_gate_status": data_gate.get("status", "UNAVAILABLE"),
        "recovery_create_verify_restore": bool(dr_ev.get("recovery_create_verify_restore", False)),
        "recovery_excludes_secrets_and_armed": bool(dr_ev.get("recovery_excludes_secrets_and_armed", False)),
        "snapshot_packager_guards": bool(dr_ev.get("snapshot_packager_guards", False)),
        "image_pins_verifier_guards": bool(dr_ev.get("image_pins_verifier_guards", False)),
        "market_data_mode": str(data_ev.get("mode") or "unverified"),
        "market_data_file_count": int(data_ev.get("file_count", 0)),
        "resilience_modules": resilience_modules,
        "host_identity_guard": "Mandatory unique APEX_HOST_ID in deploy/.env prevents dual-host arming collisions",
        "clock_sync_policy": "Hourly NTP/w32tm sync + Hyperliquid server-clock skew telemetry in health.json",
    }

    qa = [
        {
            "q_id": "6.1",
            "question": "How does APEX survive host crashes, power loss, or partial disk writes?",
            "answer": (
                "All critical live state uses atomic durable writes (temp + fsync + rename with .bak "
                "retention via apex/fsutil.py) and singleton lockfiles separating testnet and mainnet loops. "
                "Checksummed disaster-recovery archives (apex/recovery.py create/verify/restore) hash every "
                "file with SHA-256, abort if source files mutate mid-backup, and strictly exclude ARMED "
                "flags, launcher scripts, and private keys so a restored host can never auto-arm."
            ),
            "evidence": (
                f"disaster_recovery_gate={dr_gate.get('status', 'UNAVAILABLE')}; "
                f"recovery_excludes_secrets={facts['recovery_excludes_secrets_and_armed']}"
            ),
        },
        {
            "q_id": "6.2",
            "question": "What automated watchdogs, dead-man switches, and failover protections run 24/7?",
            "answer": (
                "Operational monitoring layers a 12-minute dead-man watcher on armed loops (quiet_alert.py), "
                "a 5-minute fast-watch heartbeat, a 15-minute keepalive supervisor (never invoking mainnet "
                "directly), Docker restart: always policies with container healthchecks, hourly clock-skew "
                "verification, and an SSRF-hardened 12-invariant Incident Sentinel (ops_incident_sentinel.py) "
                "that blocks private/RFC1918/Tailscale/IMDS alert targets."
            ),
            "evidence": (
                f"quiet_alert={resilience_modules['quiet_loop_deadman']}; "
                f"incident_sentinel={resilience_modules['incident_sentinel']}; "
                f"docker_compose={resilience_modules['docker_compose']}"
            ),
        },
        {
            "q_id": "6.3",
            "question": "How are dual-host collisions and dependency supply-chain drift prevented during failover?",
            "answer": (
                "Docker Compose refuses to start unless a unique APEX_HOST_ID is set, and mainnet arming "
                "files bind to that host identity so a standby server cloned from backups cannot inherit "
                "live arming. Production containers are verified offline by scripts/verify_image_pins.py "
                "to confirm pinned hashes and zero development/test tooling inside production images."
            ),
            "evidence": (
                f"image_pins_guards={facts['image_pins_verifier_guards']}; "
                f"market_data_mode={facts['market_data_mode']}"
            ),
        },
    ]

    return {
        "number": 6,
        "id": "operational_resilience_and_failover",
        "title": "Operational Resilience & Failover",
        "status": status,
        "summary": (
            f"Disaster-recovery gate is {dr_gate.get('status', 'UNAVAILABLE')} (SHA-256 recovery bundles "
            "excluding ARMED/keys, offline image-pin verifier, atomic durable writes, 12-min dead-man "
            f"watcher, and unique APEX_HOST_ID failover fencing); market-data mode: {facts['market_data_mode']}."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_7_cryptographic_verification(root: Path, go_live: Dict[str, Any]) -> Dict[str, Any]:
    lg_gate = go_live["gates_by_id"].get("ledger_integrity") or {}
    lg_ev = lg_gate.get("evidence") if isinstance(lg_gate.get("evidence"), Mapping) else {}

    ledger_exists = bool(lg_ev.get("ledger_exists", False))
    ledger_lines = int(lg_ev.get("lines", 0))
    malformed = int(lg_ev.get("malformed_lines", 0))
    broken_links = int(lg_ev.get("broken_chain_links", 0))
    registered_books = list(lg_ev.get("registered_books") or [])
    pilot_registered = bool(lg_ev.get("pilot_core_registered", False))
    fills_on = bool(lg_ev.get("fills_on", False))
    head_prefix = lg_ev.get("last_hash_prefix")

    ledger_code_ok = _safe_file_exists(root, "apex/fund/ledger.py") and _safe_file_exists(
        root, "apex/fund/ledger_verify.py"
    )
    fund_admin_present = _safe_file_exists(root, "apex/fund/fund_admin_accounting.py")
    track_record_present = _safe_file_exists(root, "apex/fund/track_record.py")

    if lg_gate.get("status") == "PASS":
        status = STATUS_VERIFIED
    elif lg_gate.get("status") == "BLOCK":
        status = STATUS_INCOMPLETE
    elif ledger_code_ok:
        status = STATUS_VERIFIED if not ledger_exists else STATUS_ATTENTION
    else:
        status = STATUS_INCOMPLETE

    facts = {
        "ledger_gate_status": lg_gate.get("status", "UNAVAILABLE"),
        "ledger_code_present": ledger_code_ok,
        "standalone_verifier_module": "apex/fund/ledger_verify.py (stdlib-only, zero internal APEX imports)",
        "hash_algorithm": "SHA-256 append-only line chain with pinned genesis.json & --held anti-fork check",
        "external_timestamp_anchors": [
            "RFC 3161 DigiCert Time-Stamping Authority (verified via OpenSSL trusted roots)",
            "RFC 3161 Sectigo Time-Stamping Authority (verified via OpenSSL trusted roots)",
            "Bitcoin blockchain OpenTimestamps (OTS) calendar proofs",
        ],
        "unproven_interval_rule": "Unproven gains excluded from return/Sharpe; unproven losses still count in max DD; >5% unproven forces UNPROVEN verdict",
        "ledger_present_in_checkout": ledger_exists,
        "ledger_lines": ledger_lines,
        "malformed_lines": malformed,
        "broken_chain_links": broken_links,
        "ledger_head_prefix": head_prefix,
        "registered_books": registered_books,
        "pilot_core_registered": pilot_registered,
        "fills_chaining_on": fills_on,
        "fund_admin_accounting_present": fund_admin_present,
        "track_record_module_present": track_record_present,
    }

    qa = [
        {
            "q_id": "7.1",
            "question": "How is APEX's forward track record protected against back-editing, omission, or cherry-picking?",
            "answer": (
                "Every hourly portfolio state and fill record is appended to state/ledger/ledger.jsonl in "
                "a SHA-256 hash chain where each line hashes the preceding line and genesis line 0 is "
                "pinned in genesis.json. Any LP or auditor holding a previous head hash can pass --held "
                "to prove the chain was never truncated, restarted, or forked."
            ),
            "evidence": (
                f"ledger_code_present={ledger_code_ok}; ledger_present={ledger_exists}; "
                f"lines={ledger_lines}; broken_links={broken_links}; head={head_prefix or 'none'}"
            ),
        },
        {
            "q_id": "7.2",
            "question": "What independent third-party timestamping proves records existed before market outcomes?",
            "answer": (
                "Each ledger line hash is anchored externally via two independent RFC 3161 public "
                "Time-Stamping Authorities (DigiCert and Sectigo) and committed to Bitcoin blocks via "
                "OpenTimestamps. Performance intervals count as proven only when both endpoints carry "
                "verified timestamps; unproven gains are discarded while unproven losses still penalize "
                "drawdown, and >5% unproven intervals automatically force an UNPROVEN verdict."
            ),
            "evidence": (
                f"pilot_core_registered={pilot_registered}; fills_chaining_on={fills_on}; "
                f"registered_books={registered_books or ['clean_checkout']}"
            ),
        },
        {
            "q_id": "7.3",
            "question": "Can an LP or fund administrator verify the ledger and NAV accounting without trusting APEX code?",
            "answer": (
                "Yes. apex/fund/ledger_verify.py is a single-file, Python standard-library-only verifier "
                "with zero APEX imports that recomputes every book's positions, fills, funding, borrow, "
                "and equity from archived inputs (and cross-checks Hyperliquid public history under --online). "
                "For multi-LP administration, apex/fund/fund_admin_accounting.py implements exact Decimal "
                "series-of-shares HWM NAV, FIFO/LIFO/HIFO/AVG_COST tax lots, and formula-injection-safe CSV export."
            ),
            "evidence": (
                f"standalone_verifier={ledger_code_ok}; "
                f"fund_admin_accounting={fund_admin_present}; "
                f"track_record={track_record_present}"
            ),
        },
    ]

    return {
        "number": 7,
        "id": "independent_cryptographic_verification",
        "title": "Independent Cryptographic Verification",
        "status": status,
        "summary": (
            "Append-only SHA-256 hash-chained forward ledger anchored by DigiCert/Sectigo RFC 3161 "
            "and Bitcoin OpenTimestamps, independently auditable via stdlib-only ledger_verify.py "
            f"(code present: {ledger_code_ok}; checkout ledger lines: {ledger_lines}, broken links: {broken_links})."
        ),
        "facts": facts,
        "qa": qa,
    }


def _section_8_commercial_licensing(
    root: Path,
    brand_meta: Dict[str, Any],
    now: datetime,
) -> Dict[str, Any]:
    sdk_present = _safe_file_exists(root, "apex/app/client_sdk.py")
    licensing_present = _safe_file_exists(root, "apex/app/licensing.py")
    brand_present = _safe_file_exists(root, "apex/app/brand.py")

    tier_matrix: List[Dict[str, Any]] = []
    all_lp_locked = True
    for tier in LIC.TIERS:
        owner_ws = LIC.resolve_workspace({"tier": tier, "active": True}, "owner", now=now)
        viewer_ws = LIC.resolve_workspace({"tier": tier, "active": True}, "lp_viewer", now=now)
        lp_locked = (viewer_ws["can_control"] is False) and (viewer_ws["read_only"] is True)
        if not lp_locked:
            all_lp_locked = False
        caps = owner_ws["capabilities"]
        tier_matrix.append({
            "tier": tier,
            "owner_can_control": bool(owner_ws["can_control"]),
            "lp_viewer_hard_locked_readonly": lp_locked,
            "can_white_label": bool(caps.get("can_white_label", False)),
            "can_multi_account": bool(caps.get("can_multi_account", False)),
            "can_export_tearsheet": bool(caps.get("can_export_tearsheet", False)),
            "can_view_audit": bool(caps.get("can_view_audit", False)),
            "max_accounts": int(owner_ws["limits"]["max_accounts"]),
            "max_viewers": int(owner_ws["limits"]["max_viewers"]),
        })

    theme_presets = [
        {
            "id": tid,
            "label": str(tinfo["label"]),
            "color_scheme": str(tinfo["color_scheme"]),
            "accent": str(tinfo["css_vars"]["--accent"]),
        }
        for tid, tinfo in LIC.THEME_PRESETS.items()
    ]

    if licensing_present and brand_present and all_lp_locked:
        status = STATUS_VERIFIED
    elif all_lp_locked:
        status = STATUS_ATTENTION
    else:
        status = STATUS_INCOMPLETE

    facts = {
        "tiers_supported": list(LIC.TIERS),
        "tier_count": len(LIC.TIERS),
        "all_tiers_lp_viewer_locked_readonly": all_lp_locked,
        "tier_matrix": tier_matrix,
        "editions_catalog": brand_meta["editions_catalog"],
        "theme_presets": theme_presets,
        "allowed_css_var_count": len(LIC.ALLOWED_CSS_VARS),
        "active_theme_id": brand_meta["theme"],
        "white_label_ready": brand_meta["white_label_ready"],
        "licensing_module_in_root": licensing_present,
        "brand_module_in_root": brand_present,
        "read_only_client_sdk_in_root": sdk_present,
    }

    qa = [
        {
            "q_id": "8.1",
            "question": "What commercial licensing tiers and deployment editions are offered?",
            "answer": (
                f"APEX packages one unified self-hosted codebase into {len(LIC.TIERS)} license tiers "
                "(proprietary_desk, hedge_fund, family_office, individual_pro, and lp_viewer), serving "
                "Proprietary & Intafaced MM Desks (up to 25 accounts / 50 viewers), Hedge Funds (50 / 200), "
                "Family Offices (15 / 25), Individual Pro Operators (2 / 3), and read-only LP portals (1 / 1)."
            ),
            "evidence": (
                f"tiers={', '.join(LIC.TIERS)}; "
                f"editions_catalog_count={len(brand_meta['editions_catalog'])}"
            ),
        },
        {
            "q_id": "8.2",
            "question": "How is read-only isolation enforced for LP viewers and expired or inactive licenses?",
            "answer": (
                "apex.app.licensing.resolve_workspace() is strictly fail-closed: any viewer or LP role "
                "(viewer, lp, lp_viewer, investor, family_viewer, auditor, readonly, guest, or unknown) "
                "and any lp_viewer tier unconditionally resolves to can_control=False / read_only=True "
                "regardless of configuration overrides. Missing, inactive, or expired licenses immediately "
                "lock all control capabilities."
            ),
            "evidence": (
                f"all_tiers_lp_viewer_locked_readonly={all_lp_locked}; "
                f"licensing_in_root={licensing_present}"
            ),
        },
        {
            "q_id": "8.3",
            "question": "How do white-label branding, theme customization, and institutional SDK access stay injection-safe?",
            "answer": (
                f"APEX ships {len(theme_presets)} hex-validated dark institutional theme presets "
                f"({', '.join(p['id'] for p in theme_presets)}) constrained strictly to "
                f"{len(LIC.ALLOWED_CSS_VARS)} allowlisted CSS custom properties and 3/6-digit hex colors. "
                "Downstream reporting pipelines connect through the official GET-only Python SDK "
                "(apex/app/client_sdk.py) enforcing loopback/TLS-only transport, zero token logging, and "
                "print-ready LP tear sheets alongside this AIMA DDQ packager."
            ),
            "evidence": (
                f"allowed_css_vars={len(LIC.ALLOWED_CSS_VARS)}; "
                f"client_sdk_in_root={sdk_present}; active_theme={brand_meta['theme']}"
            ),
        },
    ]

    return {
        "number": 8,
        "id": "commercial_licensing_tiers",
        "title": "Commercial Licensing Tiers",
        "status": status,
        "summary": (
            f"{len(LIC.TIERS)} commercial license tiers verified with fail-closed LP read-only lock "
            f"(all_lp_locked={all_lp_locked}), {len(theme_presets)} hex-validated white-label themes "
            f"({len(LIC.ALLOWED_CSS_VARS)} allowlisted CSS vars), and GET-only institutional client SDK."
        ),
        "facts": facts,
        "qa": qa,
    }


# --------------------------------------------------------------------------- public payload builder
def build_ddq_payload(
    root: Union[Path, str] = Path("."),
    brand_cfg: Optional[Mapping[str, Any]] = None,
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Collect verified, scrubbed, non-secret institutional facts into an 8-section AIMA DDQ dict.

    Strictly offline, read-only, zero secret file reads, and guaranteed ``json.dumps(..., allow_nan=False)`` safe.
    """
    root_path = Path(root).resolve()
    now = _utc_now(now_utc)

    brand_meta = _resolve_brand_metadata(root_path, brand_cfg, now)
    sec_audit = _collect_security_audit(root_path)
    go_live = _collect_go_live_report(root_path, now)
    mc_slices = _collect_mission_control_slices(root_path, now)
    trials_count, trials_source, trials_in_root = _read_registry_trials_static(root_path)

    sections: Dict[str, Dict[str, Any]] = {
        "firm_and_architecture": _section_1_firm_and_architecture(
            brand_meta, go_live, mc_slices.get("terminal") or {}, mc_slices.get("venues") or {}
        ),
        "strategy_and_research_discipline": _section_2_strategy_and_research(
            root_path,
            mc_slices.get("strategies") or {},
            sec_audit,
            trials_count,
            trials_source,
            trials_in_root,
        ),
        "risk_management_and_hard_caps": _section_3_risk_management(root_path, go_live),
        "execution_and_multi_venue_oms": _section_4_execution_and_oms(
            root_path, go_live, mc_slices.get("venues") or {}
        ),
        "custody_and_key_security": _section_5_custody_and_security(root_path, sec_audit, go_live),
        "operational_resilience_and_failover": _section_6_operational_resilience(root_path, go_live),
        "independent_cryptographic_verification": _section_7_cryptographic_verification(root_path, go_live),
        "commercial_licensing_tiers": _section_8_commercial_licensing(root_path, brand_meta, now),
    }

    statuses = [sections[k]["status"] for k in DDQ_SECTION_ORDER]
    verified_count = sum(1 for st in statuses if st == STATUS_VERIFIED)
    attention_count = sum(1 for st in statuses if st == STATUS_ATTENTION)
    incomplete_count = sum(1 for st in statuses if st == STATUS_INCOMPLETE)

    if incomplete_count > 0:
        overall_status = STATUS_INCOMPLETE
    elif attention_count > 0:
        overall_status = STATUS_ATTENTION
    else:
        overall_status = STATUS_VERIFIED

    executive_summary = (
        f"{brand_meta['firm_name']} ({brand_meta['product_name']}) Institutional Data-Room DDQ: "
        f"{verified_count}/8 sections VERIFIED, {attention_count} ATTENTION, {incomplete_count} INCOMPLETE. "
        f"Static security audit {'PASS' if sec_audit.get('ok') else 'FAIL'} "
        f"({sec_audit.get('critical_count', 0)} criticals across {sec_audit.get('total_files_scanned', 0)} files); "
        f"Go-Live Readiness verdict {go_live.get('verdict')} ({go_live.get('readiness_score_pct')}% — "
        f"capped pending explicit owner sign-off); firm-wide trial registry REGISTRY_TRIALS={trials_count}."
    )

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "standard": DDQ_STANDARD,
        "tool": "apex.app.ddq_packager",
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "root_name": root_path.name or ".",
        "section_order": list(DDQ_SECTION_ORDER),
        "section_count": len(DDQ_SECTION_ORDER),
        "overall_status": overall_status,
        "section_counts": {
            "verified": verified_count,
            "attention": attention_count,
            "incomplete": incomplete_count,
            "total": len(DDQ_SECTION_ORDER),
        },
        "executive_summary": executive_summary,
        "metadata": brand_meta,
        "data_room_guarantees": {
            "read_only": True,
            "offline_only": True,
            "zero_secret_file_reads": True,
            "zero_external_cdns": True,
            "addresses_and_urls_scrubbed": True,
            "html_strictly_escaped": True,
            "live_execution_touched": False,
            "owner_signoff_required": True,
        },
        "sections": sections,
    }
    clean_payload = _to_json_safe(payload)
    clean_payload["pack_sha256"] = compute_ddq_pack_sha256(clean_payload)
    return clean_payload


_DDQ_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def compute_ddq_pack_sha256(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic canonical SHA-256 digest over a DDQ payload (excluding ``pack_sha256``)."""
    body = {k: v for k, v in payload.items() if k != "pack_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_ddq_pack_sha256(payload: Mapping[str, Any]) -> Tuple[bool, str]:
    """Fail-closed integrity & zero-leakage verification of a SHA-256 sealed DDQ payload."""
    if not isinstance(payload, Mapping) or payload.get("schema_version") != SCHEMA_VERSION:
        return False, "invalid_schema"
    digest = payload.get("pack_sha256")
    if not isinstance(digest, str) or not _DDQ_SHA256_RE.fullmatch(digest):
        return False, "invalid_pack_sha256"
    try:
        expected = compute_ddq_pack_sha256(payload)
    except (TypeError, ValueError):
        return False, "non_canonical_payload"
    if not hmac.compare_digest(expected, digest):
        return False, "digest_mismatch"
    serialized = json.dumps(payload, sort_keys=True, allow_nan=False)
    if re.search(r"0[xX][0-9a-fA-F]{40}(?![0-9a-fA-F])|0[xX][0-9a-fA-F]{64}(?![0-9a-fA-F])|https?://", serialized, re.IGNORECASE):
        return False, "leakage_detected"
    return True, "ok"


def build_ddq_audit_pack_bundle(
    root: Union[str, Path] = ".",
    *,
    tenant_license: Any,
    now_ms: int,
    brand_cfg: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    ledger_entries: int = 0,
    ledger_chain_ok: bool = True,
    three_plane_isolated: bool = False,  # W62 A10 (I-5): attested only when the caller passes evidence-backed True
    data_catalog_sha12: str = "",
    causality_proofs: Sequence[Mapping[str, Any]] = (),
) -> Dict[str, Any]:
    """Build a unified, deterministically sealed DDQ + ``apex.audit_pack.v1`` institutional data-room bundle."""
    from . import tenant_entitlements as TE

    ddq = build_ddq_payload(root=root, brand_cfg=brand_cfg, now_utc=now_utc)
    sec_ok = bool(ddq["sections"]["custody_and_key_security"]["facts"].get("static_security_audit_ok"))
    audit_pack = TE.build_audit_certificate_pack(
        tenant_license,
        now_ms=now_ms,
        security_audit_passed=sec_ok,
        ledger_entries=ledger_entries,
        ledger_chain_ok=ledger_chain_ok,
        three_plane_isolated=three_plane_isolated,
        data_catalog_sha12=data_catalog_sha12,
        causality_proofs=causality_proofs,
    )
    bundle = {
        "schema": "apex.ddq_audit_bundle.v1",
        "ddq_pack_sha256": ddq["pack_sha256"],
        "audit_pack_sha256": audit_pack["pack_sha256"],
        "ddq": ddq,
        "audit_certificate_pack": audit_pack,
    }
    bundle["bundle_sha256"] = hashlib.sha256(
        json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
    ).hexdigest()
    return bundle


# --------------------------------------------------------------------------- Markdown renderer
def _fmt_md_value(val: Any) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, bool):
        return "YES" if val else "NO"
    if isinstance(val, int):
        return f"{val:,}"
    if isinstance(val, float):
        return f"{val:.4g}" if math.isfinite(val) else "n/a"
    if isinstance(val, (list, tuple)):
        if not val:
            return "none"
        if all(isinstance(x, (str, int, float, bool)) for x in val):
            return ", ".join(scrub_sensitive_text(x) for x in val[:14]) + (" ..." if len(val) > 14 else "")
        return f"{len(val)} item(s)"
    if isinstance(val, Mapping):
        parts = [
            f"{scrub_sensitive_text(k)}={_fmt_md_value(v)}"
            for k, v in list(val.items())[:8]
            if not isinstance(v, (Mapping, list, tuple))
        ]
        return "; ".join(parts) if parts else f"{len(val)} field(s)"
    return scrub_sensitive_text(val)


def render_ddq_markdown(payload: Mapping[str, Any]) -> str:
    """Render a boardroom-ready, address/secret/URL-scrubbed Institutional DDQ Markdown document."""
    clean = _to_json_safe(payload) if isinstance(payload, Mapping) else {}
    meta = clean.get("metadata") if isinstance(clean.get("metadata"), Mapping) else {}
    sections = clean.get("sections") if isinstance(clean.get("sections"), Mapping) else {}
    counts = clean.get("section_counts") if isinstance(clean.get("section_counts"), Mapping) else {}

    firm_name = str(meta.get("firm_name") or "APEX Institutional")
    product_name = str(meta.get("product_name") or "APEX Terminal")
    tagline = str(meta.get("tagline") or "")
    classification = str(meta.get("classification") or DEFAULT_CLASSIFICATION)
    prepared_for = str(meta.get("prepared_for") or DEFAULT_PREPARED_FOR)
    as_of = str(meta.get("as_of") or "")
    generated = str(clean.get("generated_at_utc") or "")
    standard = str(clean.get("standard") or DDQ_STANDARD)
    overall = str(clean.get("overall_status") or STATUS_ATTENTION)
    summary = str(clean.get("executive_summary") or "")
    disclaimer = str(meta.get("disclaimer") or DEFAULT_DISCLAIMER)

    lines: List[str] = [
        f"# {firm_name} — Institutional Investor Due-Diligence Questionnaire (DDQ)",
        "",
        f"> **{classification}**",
        "",
        f"- **Platform / Product:** {product_name}" + (f" — {tagline}" if tagline else ""),
        f"- **Standard:** `{standard}`",
        f"- **Prepared For:** {prepared_for}",
        f"- **As Of:** `{as_of}` · **Generated (UTC):** `{generated}`",
        f"- **Overall Verification Status:** `{overall}` "
        f"(VERIFIED: {counts.get('verified', 0)} · ATTENTION: {counts.get('attention', 0)} · "
        f"INCOMPLETE: {counts.get('incomplete', 0)} / {counts.get('total', 8)})",
        "- **Data-Room Guarantees:** Strictly Read-Only · Offline Only · Zero Secret File Reads · "
        "Zero External CDNs · Addresses & URLs Scrubbed · Owner Sign-Off Required",
        "",
        "## Executive Summary",
        "",
        summary or "Institutional due-diligence snapshot generated offline.",
        "",
        "## AIMA 8-Section Verification Scorecard",
        "",
        "| # | DDQ Section | Status | Verified Summary |",
        "| :---: | :--- | :---: | :--- |",
    ]

    order = list(clean.get("section_order") or DDQ_SECTION_ORDER)
    for idx, sec_key in enumerate(order, 1):
        sec = sections.get(sec_key) if isinstance(sections.get(sec_key), Mapping) else {}
        sec_num = sec.get("number", idx)
        sec_title = str(sec.get("title") or SECTION_META.get(sec_key, (idx, sec_key))[1])
        sec_status = str(sec.get("status") or STATUS_INCOMPLETE)
        sec_sum = str(sec.get("summary") or "").replace("|", "/").replace("\n", " ")
        lines.append(f"| {sec_num} | {sec_title} | `{sec_status}` | {sec_sum} |")

    for idx, sec_key in enumerate(order, 1):
        sec = sections.get(sec_key) if isinstance(sections.get(sec_key), Mapping) else {}
        sec_num = sec.get("number", idx)
        sec_title = str(sec.get("title") or SECTION_META.get(sec_key, (idx, sec_key))[1])
        sec_status = str(sec.get("status") or STATUS_INCOMPLETE)
        sec_sum = str(sec.get("summary") or "")
        facts = sec.get("facts") if isinstance(sec.get("facts"), Mapping) else {}
        qa_list = sec.get("qa") if isinstance(sec.get("qa"), Sequence) else []

        lines.extend([
            "",
            f"## {sec_num}. {sec_title} (`{sec_status}`)",
            "",
            sec_sum,
            "",
            "### Verified Facts & Telemetry",
            "",
            "| Control / Metric | Verified Value |",
            "| :--- | :--- |",
        ])

        for fk, fv in facts.items():
            if fk in ("tier_matrix", "editions_catalog", "theme_presets", "security_checks"):
                continue
            label = str(fk).replace("_", " ").strip().title()
            val_str = _fmt_md_value(fv).replace("|", "/").replace("\n", " ")
            lines.append(f"| {label} | {val_str} |")

        if sec_key == "custody_and_key_security" and isinstance(facts.get("security_checks"), Mapping) and facts["security_checks"]:
            lines.extend([
                "",
                "### Static Cybersecurity Invariant Checks",
                "",
                "| Invariant Check | Result | Files Scanned | Violations |",
                "| :--- | :---: | :---: | :---: |",
            ])
            for cname, cinfo in sorted(facts["security_checks"].items()):
                if not isinstance(cinfo, Mapping):
                    continue
                res_txt = "PASS" if cinfo.get("passed") else "FAIL"
                lines.append(
                    f"| `{cname}` | `{res_txt}` | {cinfo.get('files_scanned', 0)} | {cinfo.get('violations', 0)} |"
                )

        if sec_key == "commercial_licensing_tiers" and isinstance(facts.get("tier_matrix"), Sequence) and facts["tier_matrix"]:
            lines.extend([
                "",
                "### Commercial Licensing Capability & Quota Matrix",
                "",
                "| Tier | Owner Control | LP Read-Only Lock | White-Label | Multi-Account | Max Accounts | Max Viewers |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            ])
            for row in facts["tier_matrix"]:
                if not isinstance(row, Mapping):
                    continue
                lines.append(
                    f"| `{row.get('tier')}` | `{'YES' if row.get('owner_can_control') else 'NO'}` | "
                    f"`{'ENFORCED' if row.get('lp_viewer_hard_locked_readonly') else 'FAIL'}` | "
                    f"`{'YES' if row.get('can_white_label') else 'NO'}` | "
                    f"`{'YES' if row.get('can_multi_account') else 'NO'}` | "
                    f"{row.get('max_accounts', 0)} | {row.get('max_viewers', 0)} |"
                )

        if qa_list:
            lines.extend(["", "### AIMA Questionnaire Responses", ""])
            for item in qa_list:
                if not isinstance(item, Mapping):
                    continue
                qid = str(item.get("q_id") or "")
                q_txt = str(item.get("question") or "")
                a_txt = str(item.get("answer") or "")
                ev_txt = str(item.get("evidence") or "")
                lines.append(f"**Q{qid}. {q_txt}**")
                lines.append("")
                lines.append(a_txt)
                if ev_txt:
                    lines.append("")
                    lines.append(f"_Verified Evidence:_ `{ev_txt}`")
                lines.append("")

    lines.extend([
        "---",
        "",
        f"_{disclaimer}_",
        "",
    ])
    return scrub_sensitive_text("\n".join(lines))


# --------------------------------------------------------------------------- HTML renderer (zero-CDN, A4 PDF-ready)
def _status_badge_html(status: Any) -> str:
    st = str(status or STATUS_INCOMPLETE).strip().upper()
    if st in (STATUS_VERIFIED, "PASS", "OK", "GREEN"):
        cls = "ok"
    elif st in (STATUS_ATTENTION, "WARN", "AMBER"):
        cls = "warn"
    else:
        cls = "bad"
    return f'<span class="badge {cls}">{_esc(st)}</span>'


def _fmt_html_value(val: Any) -> str:
    if val is None:
        return "&mdash;"
    if isinstance(val, bool):
        return '<span class="badge ok">YES</span>' if val else '<span class="badge muted-b">NO</span>'
    if isinstance(val, int):
        return _esc(f"{val:,}")
    if isinstance(val, float):
        return _esc(f"{val:.4g}") if math.isfinite(val) else "&mdash;"
    if isinstance(val, (list, tuple)):
        if not val:
            return '<span class="muted">none</span>'
        if all(isinstance(x, (str, int, float, bool)) for x in val):
            joined = ", ".join(scrub_sensitive_text(x) for x in val[:16])
            if len(val) > 16:
                joined += f" (+{len(val) - 16} more)"
            return _esc(joined)
        return _esc(f"{len(val)} item(s)")
    if isinstance(val, Mapping):
        parts = [
            f"{scrub_sensitive_text(k)}: {_fmt_md_value(v)}"
            for k, v in list(val.items())[:8]
            if not isinstance(v, (Mapping, list, tuple))
        ]
        return _esc("; ".join(parts)) if parts else _esc(f"{len(val)} field(s)")
    s = scrub_sensitive_text(val).strip()
    return _esc(s) if s else "&mdash;"


def render_ddq_html(payload: Mapping[str, Any]) -> str:
    """Render a self-contained, print/PDF-ready, zero-CDN, strictly HTML-escaped A4 DDQ document.

    Styled exclusively with hex-validated APEX theme CSS custom properties from
    ``apex.app.licensing.render_theme_css``. Contains zero ``<script>`` tags and zero external URLs.
    """
    clean = _to_json_safe(payload) if isinstance(payload, Mapping) else {}
    meta = clean.get("metadata") if isinstance(clean.get("metadata"), Mapping) else {}
    sections = clean.get("sections") if isinstance(clean.get("sections"), Mapping) else {}
    counts = clean.get("section_counts") if isinstance(clean.get("section_counts"), Mapping) else {}

    # Validate theme & hex-only CSS overrides strictly via apex.app.licensing
    req_theme = str(meta.get("theme") or LIC.DEFAULT_THEME).strip().lower()
    theme_id = req_theme if req_theme in LIC.THEME_PRESETS else LIC.DEFAULT_THEME
    safe_overrides: Dict[str, str] = {}
    raw_overrides = meta.get("css_vars")
    if isinstance(raw_overrides, Mapping):
        for rk, rv in raw_overrides.items():
            if (
                isinstance(rk, str)
                and rk in LIC.ALLOWED_CSS_VARS
                and isinstance(rv, str)
                and _HEX_COLOR_RE.fullmatch(rv.strip())
            ):
                safe_overrides[rk] = rv.strip().lower()
    theme_css_block = LIC.render_theme_css(theme_id, overrides=safe_overrides or None)

    firm_name = _esc(meta.get("firm_name") or "APEX Institutional")
    product_name = _esc(meta.get("product_name") or "APEX Terminal")
    tagline = _esc(meta.get("tagline") or "")
    classification = _esc(meta.get("classification") or DEFAULT_CLASSIFICATION)
    prepared_for = _esc(meta.get("prepared_for") or DEFAULT_PREPARED_FOR)
    as_of = _esc(meta.get("as_of") or "Snapshot")
    generated = _esc(clean.get("generated_at_utc") or "")
    standard = _esc(clean.get("standard") or DDQ_STANDARD)
    theme_label = _esc(LIC.THEME_PRESETS[theme_id]["label"])
    overall = str(clean.get("overall_status") or STATUS_ATTENTION)
    summary = _esc(clean.get("executive_summary") or "")
    disclaimer = _esc(meta.get("disclaimer") or DEFAULT_DISCLAIMER)

    order = list(clean.get("section_order") or DDQ_SECTION_ORDER)

    scorecard_rows: List[str] = []
    section_blocks: List[str] = []

    for idx, sec_key in enumerate(order, 1):
        sec = sections.get(sec_key) if isinstance(sections.get(sec_key), Mapping) else {}
        sec_num = int(sec.get("number", idx)) if isinstance(sec.get("number"), int) else idx
        sec_title = str(sec.get("title") or SECTION_META.get(sec_key, (idx, sec_key))[1])
        sec_status = str(sec.get("status") or STATUS_INCOMPLETE)
        sec_sum = str(sec.get("summary") or "")
        facts = sec.get("facts") if isinstance(sec.get("facts"), Mapping) else {}
        qa_list = sec.get("qa") if isinstance(sec.get("qa"), Sequence) else []
        anchor = f"ddq-sec-{sec_num}"

        scorecard_rows.append(
            f'<tr>'
            f'<td class="num center">{sec_num}</td>'
            f'<td><a class="toc-link" href="#{anchor}">{_esc(sec_title)}</a></td>'
            f'<td class="center">{_status_badge_html(sec_status)}</td>'
            f'<td>{_esc(sec_sum)}</td>'
            f'</tr>'
        )

        # Key-value facts rows
        kv_rows: List[str] = []
        for fk, fv in facts.items():
            if fk in ("tier_matrix", "editions_catalog", "theme_presets", "security_checks"):
                continue
            label = str(fk).replace("_", " ").strip().title()
            kv_rows.append(f'<tr><th>{_esc(label)}</th><td class="val">{_fmt_html_value(fv)}</td></tr>')

        extra_table_html = ""
        if sec_key == "custody_and_key_security" and isinstance(facts.get("security_checks"), Mapping) and facts["security_checks"]:
            chk_rows = []
            for cname, cinfo in sorted(facts["security_checks"].items()):
                if not isinstance(cinfo, Mapping):
                    continue
                badge = _status_badge_html("PASS" if cinfo.get("passed") else "FAIL")
                chk_rows.append(
                    f'<tr>'
                    f'<td class="mono">{_esc(cname)}</td>'
                    f'<td class="center">{badge}</td>'
                    f'<td class="num right">{_esc(str(cinfo.get("files_scanned", 0)))}</td>'
                    f'<td class="num right">{_esc(str(cinfo.get("violations", 0)))}</td>'
                    f'</tr>'
                )
            extra_table_html = (
                '<div class="subhead">Static Cybersecurity Invariant Checks</div>'
                '<table class="grid-tbl"><thead><tr>'
                '<th>Invariant</th><th class="center">Result</th>'
                '<th class="right">Files</th><th class="right">Violations</th>'
                f'</tr></thead><tbody>{"".join(chk_rows)}</tbody></table>'
            )

        if sec_key == "commercial_licensing_tiers" and isinstance(facts.get("tier_matrix"), Sequence) and facts["tier_matrix"]:
            tier_rows = []
            for row in facts["tier_matrix"]:
                if not isinstance(row, Mapping):
                    continue
                lock_badge = (
                    '<span class="badge ok">ENFORCED</span>'
                    if row.get("lp_viewer_hard_locked_readonly")
                    else '<span class="badge bad">FAIL</span>'
                )
                tier_rows.append(
                    f'<tr>'
                    f'<td class="mono">{_esc(row.get("tier", ""))}</td>'
                    f'<td class="center">{_fmt_html_value(bool(row.get("owner_can_control")))}</td>'
                    f'<td class="center">{lock_badge}</td>'
                    f'<td class="center">{_fmt_html_value(bool(row.get("can_white_label")))}</td>'
                    f'<td class="center">{_fmt_html_value(bool(row.get("can_multi_account")))}</td>'
                    f'<td class="num right">{_esc(str(row.get("max_accounts", 0)))}</td>'
                    f'<td class="num right">{_esc(str(row.get("max_viewers", 0)))}</td>'
                    f'</tr>'
                )
            extra_table_html = (
                '<div class="subhead">Commercial Licensing Capability &amp; Quota Matrix</div>'
                '<table class="grid-tbl"><thead><tr>'
                '<th>License Tier</th><th class="center">Owner Control</th>'
                '<th class="center">LP Read-Only Lock</th><th class="center">White-Label</th>'
                '<th class="center">Multi-Account</th><th class="right">Max Accts</th>'
                '<th class="right">Max Viewers</th>'
                f'</tr></thead><tbody>{"".join(tier_rows)}</tbody></table>'
            )

        qa_cards: List[str] = []
        for item in qa_list:
            if not isinstance(item, Mapping):
                continue
            qid = _esc(item.get("q_id") or "")
            q_txt = _esc(item.get("question") or "")
            a_txt = _esc(item.get("answer") or "")
            ev_txt = _esc(item.get("evidence") or "")
            ev_block = f'<div class="qa-ev">Verified Evidence: <span class="mono">{ev_txt}</span></div>' if ev_txt else ""
            qa_cards.append(
                f'<div class="qa-item">'
                f'<div class="qa-q"><span class="qa-id">Q{qid}</span> {q_txt}</div>'
                f'<p class="qa-a">{a_txt}</p>'
                f'{ev_block}'
                f'</div>'
            )

        section_blocks.append(
            f'<section class="panel sec-card" id="{anchor}">'
            f'<div class="sec-head">'
            f'<h2><span class="sec-num">0{sec_num}</span> {_esc(sec_title)}</h2>'
            f'{_status_badge_html(sec_status)}'
            f'</div>'
            f'<p class="sec-summary">{_esc(sec_sum)}</p>'
            f'<div class="subhead">Verified Telemetry &amp; Controls</div>'
            f'<table class="kv"><tbody>{"".join(kv_rows)}</tbody></table>'
            f'{extra_table_html}'
            f'<div class="subhead">AIMA Questionnaire Responses</div>'
            f'<div class="qa-list">{"".join(qa_cards)}</div>'
            f'</section>'
        )

    verified_n = int(counts.get("verified", 0))
    attention_n = int(counts.get("attention", 0))
    incomplete_n = int(counts.get("incomplete", 0))
    total_n = int(counts.get("total", len(order)))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{firm_name} — Institutional DDQ Data Room</title>
<style>
{theme_css_block}
* {{ box-sizing: border-box; }}
@page {{ size: A4 portrait; margin: 12mm; }}
html, body {{
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  font-size: 12px;
  line-height: 1.48;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}}
.sheet {{
  max-width: 980px;
  margin: 0 auto;
  padding: 22px 26px 28px;
}}
.masthead {{
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 18px;
  padding-bottom: 14px;
  border-bottom: 2px solid var(--accent);
  margin-bottom: 14px;
}}
.brand-kicker {{
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 4px;
}}
.firm-title {{
  margin: 0;
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.01em;
  color: var(--text);
}}
.tagline {{
  margin: 3px 0 0;
  font-size: 12.5px;
  color: var(--soft);
}}
.meta-right {{
  text-align: right;
  font-size: 11px;
  color: var(--muted);
  white-space: nowrap;
  line-height: 1.55;
}}
.meta-right b {{ color: var(--text2); }}
.guarantees {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 14px;
}}
.pill {{
  display: inline-block;
  padding: 3px 8px;
  border-radius: 999px;
  background: var(--raise);
  border: 1px solid var(--edge);
  color: var(--text2);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
}}
.kpi-strip {{
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 16px;
}}
.kpi {{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 10px 12px;
}}
.kpi-lbl {{
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--muted);
}}
.kpi-val {{
  font-size: 17px;
  font-weight: 700;
  margin: 4px 0 2px;
  color: var(--text);
}}
.kpi-sub {{
  font-size: 10px;
  color: var(--soft);
}}
.panel {{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 14px;
}}
.sec-card {{
  break-inside: avoid;
}}
.sec-head {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  border-bottom: 1px solid var(--line);
  padding-bottom: 7px;
  margin-bottom: 9px;
}}
.panel h2 {{
  margin: 0;
  font-size: 12.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--accent);
}}
.sec-num {{
  display: inline-block;
  padding: 1px 6px;
  margin-right: 6px;
  border-radius: 4px;
  background: var(--raise);
  border: 1px solid var(--edge);
  color: var(--text);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
}}
.sec-summary {{
  margin: 0 0 10px;
  color: var(--text2);
  font-size: 12px;
}}
.subhead {{
  margin: 12px 0 6px;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  color: var(--muted);
}}
table {{
  width: 100%;
  border-collapse: collapse;
}}
.kv th, .kv td {{
  padding: 5px 6px;
  border-bottom: 1px solid var(--line2);
  font-size: 11.2px;
  vertical-align: top;
}}
.kv tr:last-child th, .kv tr:last-child td {{ border-bottom: 0; }}
.kv th {{
  width: 34%;
  text-align: left;
  font-weight: 500;
  color: var(--soft);
}}
.kv td.val {{
  text-align: left;
  color: var(--text);
  word-break: break-word;
}}
.grid-tbl th, .grid-tbl td {{
  padding: 5px 7px;
  border: 1px solid var(--line2);
  font-size: 11px;
  vertical-align: top;
}}
.grid-tbl thead th {{
  background: var(--raise);
  color: var(--muted);
  font-weight: 700;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  text-align: left;
}}
.toc-link {{
  color: var(--text);
  text-decoration: none;
  font-weight: 600;
}}
.qa-list {{
  display: flex;
  flex-direction: column;
  gap: 8px;
}}
.qa-item {{
  background: var(--raise);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 9px 11px;
  break-inside: avoid;
}}
.qa-q {{
  font-weight: 700;
  color: var(--text);
  font-size: 11.5px;
  margin-bottom: 4px;
}}
.qa-id {{
  color: var(--accent);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  margin-right: 4px;
}}
.qa-a {{
  margin: 0;
  color: var(--text2);
  font-size: 11.3px;
}}
.qa-ev {{
  margin-top: 5px;
  font-size: 10px;
  color: var(--muted);
  word-break: break-word;
}}
.badge {{
  display: inline-block;
  padding: 2px 7px;
  border-radius: 4px;
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.06em;
  white-space: nowrap;
}}
.badge.ok {{ background: var(--ok-bg); color: var(--up); }}
.badge.warn {{ background: var(--warn-bg); color: var(--warn); }}
.badge.bad {{ background: var(--bad-bg); color: var(--down); }}
.badge.muted-b {{ background: var(--muted-bg); color: var(--muted); }}
.num, .mono {{
  font-variant-numeric: tabular-nums;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}}
.center {{ text-align: center; }}
.right {{ text-align: right; }}
.muted {{ color: var(--muted); }}
.footer {{
  margin-top: 14px;
  padding-top: 10px;
  border-top: 1px solid var(--line);
  font-size: 9.8px;
  color: var(--muted);
  line-height: 1.5;
}}
@media print {{
  html, body {{
    background: #ffffff;
    color: #111827;
    font-size: 10px;
  }}
  .sheet {{
    max-width: 100%;
    padding: 0;
  }}
  .masthead {{ border-bottom-color: #111827; }}
  .brand-kicker, .panel h2, .qa-id {{ color: #111827; }}
  .firm-title, .kpi-val, .kv td.val, .qa-q, .toc-link {{ color: #111827; }}
  .tagline, .kpi-lbl, .kpi-sub, .kv th, .meta-right, .sec-summary, .qa-a, .qa-ev, .footer {{ color: #374151; }}
  .kpi, .panel, .qa-item, .pill {{
    background: #ffffff;
    border-color: #d1d5db;
    color: #111827;
  }}
  .sec-num, .grid-tbl thead th {{
    background: #f3f4f6;
    color: #111827;
    border-color: #d1d5db;
  }}
  .kv th, .kv td, .grid-tbl th, .grid-tbl td {{ border-color: #e5e7eb; }}
  .badge.ok {{ background: #d1fae5; color: #065f46; }}
  .badge.warn {{ background: #fef3c7; color: #92400e; }}
  .badge.bad {{ background: #fee2e2; color: #991b1b; }}
  .badge.muted-b {{ background: #f3f4f6; color: #4b5563; }}
}}
</style>
</head>
<body>
<main class="sheet">
  <header class="masthead">
    <div>
      <div class="brand-kicker">{classification}</div>
      <h1 class="firm-title">{firm_name}</h1>
      <p class="tagline">{product_name}{(" — " + tagline) if tagline else ""}</p>
    </div>
    <div class="meta-right">
      <div>Standard: <b>{standard}</b></div>
      <div>As Of: <b>{as_of}</b></div>
      <div>Generated (UTC): <b class="mono">{generated}</b></div>
      <div>Theme: <b>{theme_label}</b> · Status: {_status_badge_html(overall)}</div>
    </div>
  </header>

  <div class="guarantees" aria-label="Data-Room Integrity Guarantees">
    <span class="pill">READ-ONLY</span>
    <span class="pill">STRICTLY OFFLINE</span>
    <span class="pill">ZERO SECRET FILE READS</span>
    <span class="pill">ZERO EXTERNAL CDNS</span>
    <span class="pill">ADDRESSES &amp; URLS SCRUBBED</span>
    <span class="pill">OWNER SIGN-OFF REQUIRED</span>
  </div>

  <section class="kpi-strip" aria-label="DDQ Verification Summary">
    <div class="kpi">
      <div class="kpi-lbl">Overall Posture</div>
      <div class="kpi-val">{_status_badge_html(overall)}</div>
      <div class="kpi-sub">{standard}</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Verified Sections</div>
      <div class="kpi-val num">{verified_n} / {total_n}</div>
      <div class="kpi-sub">Attention: {attention_n} · Incomplete: {incomplete_n}</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Prepared For</div>
      <div class="kpi-val" style="font-size:12px;">{prepared_for}</div>
      <div class="kpi-sub">LP-Safe Scrubbed Export</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Custody &amp; Control</div>
      <div class="kpi-val" style="font-size:13px;">100% Self-Hosted</div>
      <div class="kpi-sub">Trade-Only API · Zero Withdrawals</div>
    </div>
  </section>

  <section class="panel">
    <div class="sec-head">
      <h2>Executive Summary &amp; 8-Section Scorecard</h2>
      {_status_badge_html(overall)}
    </div>
    <p class="sec-summary">{summary}</p>
    <table class="grid-tbl">
      <thead>
        <tr>
          <th class="center">#</th>
          <th>AIMA DDQ Section</th>
          <th class="center">Status</th>
          <th>Verified Summary</th>
        </tr>
      </thead>
      <tbody>
        {"".join(scorecard_rows)}
      </tbody>
    </table>
  </section>

  {"".join(section_blocks)}

  <footer class="footer">
    {disclaimer}
  </footer>
</main>
</body>
</html>
"""


# --------------------------------------------------------------------------- CLI entry point
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m apex.app.ddq_packager",
        description="APEX AIMA-Aligned Institutional Investor DDQ & Verified Data-Room Packager (offline, read-only).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Repository root directory to inspect (default: current directory).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "md", "html"),
        default="md",
        dest="output_format",
        help="Output format printed cleanly to stdout (default: md).",
    )
    parser.add_argument(
        "--theme",
        choices=tuple(sorted(LIC.THEME_PRESETS)),
        default=None,
        help="Optional validated APEX theme preset for HTML rendering.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    brand_override: Optional[Dict[str, Any]] = {"theme": args.theme} if args.theme else None
    payload = build_ddq_payload(root=args.root, brand_cfg=brand_override)

    if args.output_format == "json":
        print(json.dumps(payload, indent=2, allow_nan=False, sort_keys=True))
    elif args.output_format == "html":
        print(render_ddq_html(payload), end="")
    else:
        print(render_ddq_markdown(payload), end="")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
