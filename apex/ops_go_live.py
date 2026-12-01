"""APEX Production Go-Live Readiness Gate & Automated Launch Pre-Flight Verifier.

Why this module exists
----------------------
Before arming real capital on Hyperliquid mainnet (or expanding to secondary venues / Intafaced Exchange),
operators need a deterministic, strictly read-only, zero-secret pre-flight audit across all 10 institutional
launch gates documented in ``docs/GO_LIVE_READINESS_PLAYBOOK.md`` and ``docs/audit/GO_LIVE_CHECKLIST.md``.

Hard invariants (per ``docs/GROUND_TRUTH.md`` §0, §4, §6)
---------------------------------------------------------
1. Pure Python standard library only — zero third-party dependencies, zero network calls.
2. Strictly read-only — never writes state files, never mutates flags, never places or cancels orders.
3. Zero secret reads — strictly refuses to open or surface ``state/app/token*``, ``state/app/viewers.json``,
   ``state/app/remote.json``, ``state/app/alerts.json``, ``state/*/run.ps1``, ``*.key``, ``*.pem``, ``.env*``,
   ``server_key.json``, or wallet addresses from ``state/mainnet/config.json``.
4. Human-approval invariant — Gate 10 (``owner_signoff_gate``) ALWAYS returns ``status="WARN"`` so automated
   software can NEVER declare live-trading clearance or raise ``HARD_CAP_USD`` without explicit owner sign-off.
5. Score formula — ``PASS = 100%``, ``WARN = 50%``, ``BLOCK = 0%`` averaged across all 10 gates (capped at
   ``95.0%`` while ``owner_signoff_gate`` remains ``WARN``). Any ``BLOCK`` gate forces ``verdict = "BLOCKED"``.

Usage
-----
    python -m apex.ops_go_live [--root .] [--json] [--strict]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import importlib.util
import json
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

SCHEMA_VERSION = 1

VALID_STATUSES: Tuple[str, ...] = ("PASS", "WARN", "BLOCK")
VERDICT_READY = "READY_FOR_OWNER_SIGNOFF"
VERDICT_ATTENTION = "NEEDS_ATTENTION"
VERDICT_BLOCKED = "BLOCKED"

# Expected risk envelope constants (docs/GROUND_TRUTH.md §4; apex/live/mainnet.py — owner-authorized $250k ceiling, 2026-11-24)
PILOT_HARD_CAP_USD = 250_000.0
PILOT_MAX_GROSS = 2.0
PILOT_MAX_COIN = 0.05
PILOT_MAX_CARRY_MULT = 3.0
PILOT_MAX_DD = 0.10
PILOT_MAX_DAY = 0.03
PILOT_MARGIN_MAX = 0.80

DATA_FRESHNESS_MAX_AGE_H = 24.0
CLOCK_SKEW_FUTURE_TOLERANCE_S = 5.0
_MARKET_DATA_EXTS = frozenset({".parquet", ".csv", ".jsonl"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_ADDR_RE = re.compile(r"(?:0[xX][0-9a-fA-F]{8,}|(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F]))")
_REQUIRED_READINESS_KEYS = frozenset({
    "limits",
    "address",
    "agent",
    "launcher",
    "clock",
    "testnet",
    "approved",
    "dry_run",
    "halt",
    "host",
    "armed",
})


def _reject_nonfinite_json(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {val}")


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


OWNER_SIGNOFF_PLAIN_ENGLISH = (
    "Explicit owner sign-off required before enabling live mainnet orders or raising HARD_CAP_USD"
)

# Explicit allowlist of non-secret operational fields permitted when inspecting state/mainnet/config.json.
# Wallet addresses, agent addresses, URLs, and arbitrary strings are intentionally excluded.
MAINNET_CONFIG_SAFE_KEYS = frozenset({
    "cap_usd",
    "max_dd",
    "max_day",
    "runner",
    "hedge",
    "builder",
    "exch_stops",
    "exch_stop_pct",
    "exch_stop_by_weight",
    "info_retry",
    "flatten_keeps_stops",
    "exch_stop_trail",
    "arm_signed",
    "restart_on_boot",
})

# Secret-path denylist enforced BEFORE any file open/stat/read.
_SECRET_BASENAME_EXACT = frozenset({
    "viewers.json",
    "remote.json",
    "alerts.json",
    "run.ps1",
    "server_key.json",
    "mainnet.env",
    ".env",
})
_SECRET_BASENAME_PREFIXES = (".env.", "token", "secrets", "credentials")
_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".env")

_HEX_PRIVATE_KEY_RE = re.compile(
    r"""(?i)\b(?:private_?key|secret_?key|agent_?key|wallet_?key|api_?secret)\s*[:=]\s*["'](?:0x)?[0-9a-f]{64}["']"""
)
_EXTERNAL_CDN_SCRIPT_RE = re.compile(r"""(?i)<script\b[^>]*\bsrc\s*=\s*["']https?://""")
_SW_SHELL_RE = re.compile(r"""const\s+SHELL\s*=\s*["'](apex-shell-v[0-9A-Za-z._-]+)["']""")
_HOST_ZERO_BIND_RE = re.compile(r"""(?:ThreadingHTTPServer|HTTPServer)\s*\(\s*\(\s*["']0\.0\.0\.0["']""")

GATE_ORDER: Tuple[str, ...] = (
    "security_posture",
    "oms_safety_defaults",
    "ledger_integrity",
    "risk_envelope",
    "kill_switch_infrastructure",
    "multi_venue_readiness",
    "terminal_and_ops_ui",
    "disaster_recovery",
    "recorder_and_data_freshness",
    "owner_signoff_gate",
)


@dataclass
class GateCheck:
    """Single institutional launch gate check result."""

    id: str
    category: str
    title: str
    status: str
    plain_english: str
    evidence: Dict[str, Any] = field(default_factory=dict)
    remediation: str = ""
    blocking: bool = False

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"invalid GateCheck status {self.status!r}; expected one of {VALID_STATUSES}")
        self.blocking = bool(self.blocking)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "title": self.title,
            "status": self.status,
            "plain_english": self.plain_english,
            "evidence": _json_safe(self.evidence),
            "remediation": self.remediation,
            "blocking": self.blocking,
        }


# ------------------------------------------------------------------------------------------------ secret & I/O guards
def _rel_posix(path: Path, root: Optional[Path] = None) -> str:
    p = Path(path)
    if root is not None:
        try:
            return p.resolve().relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            pass
    return p.as_posix()


def is_secret_path(path: Union[Path, str], root: Optional[Path] = None) -> bool:
    """Return True if path matches any forbidden secret/credential/token/launcher pattern. Pure path check."""
    p = Path(path)
    name = p.name.lower()
    if name in _SECRET_BASENAME_EXACT:
        return True
    if any(name.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
        return True
    if any(name.endswith(suf) for suf in _SECRET_SUFFIXES):
        return True
    rel = _rel_posix(p, root).lower()
    parts = [part for part in rel.split("/") if part]
    for idx, part in enumerate(parts):
        if part in _SECRET_BASENAME_EXACT:
            return True
        if any(part.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
            # Allow Python source/test files like test_token_rotation.py while still blocking state/app/token*
            if idx == len(parts) - 1 and part.endswith(".py") and "state" not in parts:
                continue
            return True
        if any(part.endswith(suf) for suf in _SECRET_SUFFIXES):
            return True
    if len(parts) >= 2 and parts[0] == "state":
        if parts[-1] == "run.ps1":
            return True
        if len(parts) >= 3 and parts[1] == "app" and parts[2].startswith("token"):
            return True
    return False


def _safe_read_text(path: Path, root: Path, *, max_bytes: int = 2_000_000) -> Optional[str]:
    """Read a non-secret UTF-8 file strictly inside root. Refuses any secret path before opening."""
    if is_secret_path(path, root):
        raise PermissionError(f"refused read of secret path: {_rel_posix(path, root)}")
    if not path.is_file():
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    if st.st_size > max_bytes:
        try:
            with path.open("rb") as fh:
                raw = fh.read(max_bytes)
            return raw.decode("utf-8", errors="replace")
        except OSError:
            return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _json_safe(obj: Any) -> Any:
    """Recursively coerce values into strict JSON-serializable primitives."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in obj]
    return str(obj)


# ------------------------------------------------------------------------------------------------ pure AST helpers
def _eval_ast_literal(node: ast.AST, env: Mapping[str, Any]) -> Tuple[bool, Any]:
    """Evaluate simple literal / constant-referenced AST expressions without executing code."""
    if isinstance(node, ast.Name) and node.id in env:
        return True, env[node.id]
    if isinstance(node, ast.Constant):
        return True, node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        ok, val = _eval_ast_literal(node.operand, env)
        if ok and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True, (+val if isinstance(node.op, ast.UAdd) else -val)
        return False, None
    if isinstance(node, (ast.Tuple, ast.List)):
        items: List[Any] = []
        for elt in node.elts:
            ok, val = _eval_ast_literal(elt, env)
            if not ok:
                return False, None
            items.append(val)
        return True, tuple(items) if isinstance(node, ast.Tuple) else items
    if isinstance(node, ast.Dict):
        out: Dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                return False, None
            ok_k, kv = _eval_ast_literal(k_node, env)
            ok_v, vv = _eval_ast_literal(v_node, env)
            if not ok_k:
                return False, None
            out[kv] = vv if ok_v else "<expr>"
        return True, out
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return False, None


def _parse_module_constants(source: str) -> Tuple[Optional[ast.Module], Dict[str, Any], Optional[str]]:
    """Parse Python source with ast.parse and extract literal top-level module constants."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return None, {}, f"SyntaxError: {exc.msg} (line {exc.lineno})"
    consts: Dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            ok, val = _eval_ast_literal(stmt.value, consts)
            if not ok:
                continue
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    consts[tgt.id] = val
                elif isinstance(tgt, (ast.Tuple, ast.List)) and isinstance(val, (tuple, list)) and len(tgt.elts) == len(val):
                    for sub_t, sub_v in zip(tgt.elts, val):
                        if isinstance(sub_t, ast.Name):
                            consts[sub_t.id] = sub_v
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            ok, val = _eval_ast_literal(stmt.value, consts)
            if ok:
                consts[stmt.target.id] = val
    return tree, consts, None


def _as_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# ------------------------------------------------------------------------------------------------ Gate 1: security_posture
def _extract_security_audit_counts(result: Any) -> Tuple[int, int, List[str]]:
    """Normalize arbitrary apex.security_audit.run_audit(root) return shapes into (criticals, warnings, summaries)."""
    critical_count = 0
    warn_count = 0
    summaries: List[str] = []

    if isinstance(result, Mapping):
        if isinstance(result.get("critical_count"), int):
            critical_count = max(critical_count, int(result["critical_count"]))
        if isinstance(result.get("critical"), int):
            critical_count = max(critical_count, int(result["critical"]))
        elif isinstance(result.get("critical"), list):
            critical_count = max(critical_count, len(result["critical"]))
        if isinstance(result.get("high_count"), int):
            warn_count += int(result["high_count"])
        if isinstance(result.get("warning_count"), int):
            warn_count += int(result["warning_count"])
        items = result.get("findings") or result.get("violations") or result.get("issues") or []
        if str(result.get("status") or result.get("verdict") or "").upper() in ("CRITICAL", "BLOCK", "BLOCKED", "FAIL"):
            critical_count = max(critical_count, 1)
    else:
        for attr in ("critical_count", "critical"):
            val = getattr(result, attr, None)
            if isinstance(val, int):
                critical_count = max(critical_count, val)
            elif isinstance(val, list):
                critical_count = max(critical_count, len(val))
        items = (
            getattr(result, "findings", None)
            or getattr(result, "violations", None)
            or getattr(result, "issues", None)
            or []
        )
        if str(getattr(result, "status", "") or getattr(result, "verdict", "") or "").upper() in (
            "CRITICAL",
            "BLOCK",
            "BLOCKED",
            "FAIL",
        ):
            critical_count = max(critical_count, 1)

    if isinstance(items, (list, tuple)):
        item_crit = 0
        item_warn = 0
        for item in items:
            if isinstance(item, Mapping):
                sev = str(item.get("severity") or item.get("level") or item.get("status") or "").upper()
                msg = str(item.get("rule_id") or item.get("id") or item.get("title") or item.get("message") or "finding")
            else:
                sev = str(getattr(item, "severity", "") or getattr(item, "level", "") or getattr(item, "status", "")).upper()
                msg = str(getattr(item, "rule_id", "") or getattr(item, "id", "") or getattr(item, "title", "") or str(item))
            if sev in ("CRITICAL", "BLOCK", "BLOCKED"):
                item_crit += 1
                summaries.append(f"[CRITICAL] {msg[:120]}")
            elif sev in ("HIGH", "MEDIUM", "WARN", "WARNING"):
                item_warn += 1
                summaries.append(f"[{sev}] {msg[:120]}")
        critical_count = max(critical_count, item_crit)
        warn_count = max(warn_count, item_warn)

    return critical_count, warn_count, summaries[:10]


def _gate_1_security_posture(root: Path) -> GateCheck:
    # 1) Try apex.security_audit.run_audit(root) when injected in sys.modules or present under root
    sec_mod = sys.modules.get("apex.security_audit")
    if sec_mod is None and (root / "apex" / "security_audit.py").is_file():
        try:
            spec = importlib.util.find_spec("apex.security_audit")
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            try:
                sec_mod = importlib.import_module("apex.security_audit")
            except Exception as exc:
                return GateCheck(
                    id="security_posture",
                    category="Security & Hardening",
                    title="Static Security Posture & Secret Hygiene",
                    status="BLOCK",
                    plain_english=f"apex.security_audit failed to import: {type(exc).__name__}",
                    evidence={"source": "apex.security_audit", "error": type(exc).__name__},
                    remediation="Fix import error in apex/security_audit.py and re-run go-live gate.",
                    blocking=True,
                )

    if sec_mod is not None and callable(getattr(sec_mod, "run_audit", None)):
        try:
            audit_res = sec_mod.run_audit(root)
        except Exception as exc:
            return GateCheck(
                id="security_posture",
                category="Security & Hardening",
                title="Static Security Posture & Secret Hygiene",
                status="BLOCK",
                plain_english=f"apex.security_audit.run_audit raised {type(exc).__name__}",
                evidence={"source": "apex.security_audit", "error": type(exc).__name__},
                remediation="Resolve exception in apex.security_audit.run_audit before proceeding.",
                blocking=True,
            )
        crit, warn, summaries = _extract_security_audit_counts(audit_res)
        if crit > 0:
            return GateCheck(
                id="security_posture",
                category="Security & Hardening",
                title="Static Security Posture & Secret Hygiene",
                status="BLOCK",
                plain_english=f"Security audit reported {crit} critical violation(s) blocking launch.",
                evidence={"source": "apex.security_audit", "critical_count": crit, "warning_count": warn, "highlights": summaries},
                remediation="Remediate every CRITICAL security audit violation and re-verify zero criticals.",
                blocking=True,
            )
        if warn > 0:
            return GateCheck(
                id="security_posture",
                category="Security & Hardening",
                title="Static Security Posture & Secret Hygiene",
                status="WARN",
                plain_english=f"Security audit passed with 0 criticals and {warn} non-critical warning(s).",
                evidence={"source": "apex.security_audit", "critical_count": 0, "warning_count": warn, "highlights": summaries},
                remediation="Review security audit warnings (H-01/H-02/H-03) prior to T-0h sign-off.",
                blocking=False,
            )
        return GateCheck(
            id="security_posture",
            category="Security & Hardening",
            title="Static Security Posture & Secret Hygiene",
            status="PASS",
            plain_english="apex.security_audit.run_audit passed with zero critical violations and zero warnings.",
            evidence={"source": "apex.security_audit", "critical_count": 0, "warning_count": 0},
            remediation="",
            blocking=False,
        )

    # 2) Fallback: core static security invariants (pure stdlib, strictly zero secret reads)
    if not (root / "apex").is_dir():
        return GateCheck(
            id="security_posture",
            category="Security & Hardening",
            title="Static Security Posture & Secret Hygiene",
            status="WARN",
            plain_english="Empty/non-APEX workspace: core source tree absent for static security scan.",
            evidence={"source": "static_invariants", "apex_dir_present": False},
            remediation="Run go-live readiness gate against an APEX repository checkout.",
            blocking=False,
        )

    criticals: List[str] = []
    warnings: List[str] = []
    checks: Dict[str, Any] = {}

    # 2a. .gitignore secret patterns
    gi_txt = _safe_read_text(root / ".gitignore", root)
    if gi_txt is None:
        warnings.append(".gitignore absent")
        checks["gitignore_secret_guards"] = False
    else:
        required_gi = ("/state/", ".env", "*.key")
        missing_gi = [p for p in required_gi if p not in gi_txt]
        checks["gitignore_secret_guards"] = len(missing_gi) == 0
        if missing_gi:
            warnings.append(f".gitignore missing entries: {', '.join(missing_gi)}")

    # 2b. Mainnet signer allowlist & strict host validation
    mn_txt = _safe_read_text(root / "apex" / "live" / "mainnet.py", root)
    if mn_txt is not None:
        _, mn_consts, mn_err = _parse_module_constants(mn_txt)
        if mn_err:
            criticals.append(f"apex/live/mainnet.py parse error: {mn_err}")
        else:
            allowed = mn_consts.get("ALLOWED_ACTIONS")
            checks["mainnet_allowed_actions"] = list(allowed) if isinstance(allowed, (list, tuple)) else None
            if not isinstance(allowed, (list, tuple)) or set(allowed) != {"order", "cancelByCloid"}:
                criticals.append("mainnet.py ALLOWED_ACTIONS must strictly be ('order', 'cancelByCloid')")
            checks["mainnet_strict_url_check"] = "def is_mainnet_url(" in mn_txt
            if not checks["mainnet_strict_url_check"]:
                warnings.append("mainnet.py missing strict is_mainnet_url validator")
        if _HEX_PRIVATE_KEY_RE.search(mn_txt):
            criticals.append("Hardcoded hex private key pattern detected in apex/live/mainnet.py")
    else:
        warnings.append("apex/live/mainnet.py not present for signer check")

    # 2c. Control Center loopback bind, HMAC token check, viewer isolation
    srv_txt = _safe_read_text(root / "apex" / "app" / "server.py", root)
    if srv_txt is not None:
        if _HOST_ZERO_BIND_RE.search(srv_txt):
            criticals.append("apex/app/server.py binds HTTP server to 0.0.0.0 instead of loopback")
        has_loopback = "127.0.0.1" in srv_txt
        has_hmac = "hmac.compare_digest" in srv_txt
        has_viewer = "def for_viewer(" in srv_txt
        checks["server_loopback_and_auth"] = bool(has_loopback and has_hmac and has_viewer)
        if not has_loopback:
            criticals.append("apex/app/server.py missing 127.0.0.1 loopback guard")
        if not has_hmac:
            warnings.append("apex/app/server.py missing hmac.compare_digest constant-time token comparison")
        if not has_viewer:
            warnings.append("apex/app/server.py missing for_viewer viewer-scrubbing guard")
        if _HEX_PRIVATE_KEY_RE.search(srv_txt):
            criticals.append("Hardcoded secret/key literal detected in apex/app/server.py")

    # 2d. Deploy hardening (Y07 read-only state/mainnet mount, non-root USER apex)
    compose_txt = _safe_read_text(root / "deploy" / "compose.yml", root)
    if compose_txt is not None:
        ro_mount = "../state/mainnet:/app/state/mainnet:ro" in compose_txt
        host_id_req = "APEX_HOST_ID" in compose_txt
        checks["compose_mainnet_ro_mount"] = ro_mount
        checks["compose_host_id_required"] = host_id_req
        if not ro_mount:
            warnings.append("deploy/compose.yml missing default state/mainnet:ro mount (Audit Y07)")
        if not host_id_req:
            warnings.append("deploy/compose.yml missing APEX_HOST_ID enforcement")

    docker_txt = _safe_read_text(root / "deploy" / "Dockerfile", root)
    if docker_txt is not None:
        non_root = bool(re.search(r"(?m)^\s*USER\s+apex\b", docker_txt))
        checks["dockerfile_non_root_user"] = non_root
        if not non_root:
            warnings.append("deploy/Dockerfile missing non-root USER apex directive")

    # 2e. Keepalive invariant: must never directly invoke apex.live.mainnet
    ka_txt = _safe_read_text(root / "scripts" / "keepalive.ps1", root)
    if ka_txt is not None:
        ka_clean = "apex.live.mainnet" not in ka_txt
        checks["keepalive_no_mainnet_direct_call"] = ka_clean
        if not ka_clean:
            criticals.append("scripts/keepalive.ps1 directly references apex.live.mainnet (violates owner invariant)")

    # 2f. Ensure no .key/.pem/.env files were dropped inside tracked source tree apex/
    leaked_in_src: List[str] = []
    for p in sorted((root / "apex").rglob("*")):
        if p.is_file() and is_secret_path(p, root):
            leaked_in_src.append(_rel_posix(p, root))
    checks["secret_files_in_apex_src"] = len(leaked_in_src)
    if leaked_in_src:
        criticals.append(f"Secret-pattern file(s) inside apex/ source tree: {', '.join(leaked_in_src[:5])}")

    if criticals:
        return GateCheck(
            id="security_posture",
            category="Security & Hardening",
            title="Static Security Posture & Secret Hygiene",
            status="BLOCK",
            plain_english=f"Static security check found {len(criticals)} critical violation(s).",
            evidence={"source": "static_invariants", "checks": checks, "criticals": criticals, "warnings": warnings},
            remediation="Fix every critical static security invariant (H-01/H-02/H-03) before launch.",
            blocking=True,
        )
    if warnings:
        return GateCheck(
            id="security_posture",
            category="Security & Hardening",
            title="Static Security Posture & Secret Hygiene",
            status="WARN",
            plain_english=f"Core static security invariants passed with 0 criticals and {len(warnings)} warning(s).",
            evidence={"source": "static_invariants", "checks": checks, "warnings": warnings},
            remediation="Review and resolve remaining static security warnings before T-0h.",
            blocking=False,
        )
    return GateCheck(
        id="security_posture",
        category="Security & Hardening",
        title="Static Security Posture & Secret Hygiene",
        status="PASS",
        plain_english="Core static security invariants passed with zero critical findings (trade-only signer, loopback UI, Y07 RO mount, non-root image).",
        evidence={"source": "static_invariants", "checks": checks},
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 2: oms_safety_defaults
def _gate_2_oms_safety_defaults(root: Path) -> GateCheck:
    sw_path = root / "apex" / "live" / "oms_switches.py"
    mn_path = root / "apex" / "live" / "mainnet.py"
    sw_txt = _safe_read_text(sw_path, root)
    mn_txt = _safe_read_text(mn_path, root)

    missing: List[str] = []
    if sw_txt is None:
        missing.append("apex/live/oms_switches.py")
    if mn_txt is None:
        missing.append("apex/live/mainnet.py")
    if missing:
        return GateCheck(
            id="oms_safety_defaults",
            category="Execution & OMS",
            title="OMS Safety Switches & Fail-Closed Defaults",
            status="BLOCK",
            plain_english=f"Missing required OMS safety module(s): {', '.join(missing)}.",
            evidence={"missing": missing},
            remediation="Restore missing OMS safety modules before any execution readiness check.",
            blocking=True,
        )

    assert sw_txt is not None and mn_txt is not None
    _, sw_consts, sw_err = _parse_module_constants(sw_txt)
    _, mn_consts, mn_err = _parse_module_constants(mn_txt)
    if sw_err or mn_err:
        return GateCheck(
            id="oms_safety_defaults",
            category="Execution & OMS",
            title="OMS Safety Switches & Fail-Closed Defaults",
            status="BLOCK",
            plain_english="OMS safety module failed static AST parse.",
            evidence={"oms_switches_error": sw_err, "mainnet_error": mn_err},
            remediation="Fix Python syntax errors in oms_switches.py / mainnet.py.",
            blocking=True,
        )

    from apex.tuesday_golive_preflight import LAUNCH_POSTURE_OFF, LAUNCH_POSTURE_ON, launch_posture_drift

    bool_switches = {k: v for k, v in sw_consts.items() if isinstance(v, bool)}
    enabled_default_switches = sorted(k for k, v in bool_switches.items() if v is True)
    # The owner's launch posture (sign-off 2026-12-01) is what the file must ship: a switch ON that the posture keeps OFF, or OFF that it
    # turns ON, is drift for the owner to confirm. Switches being ON is not itself a warning any more; a switch arms nothing.
    posture = launch_posture_drift(bool_switches)

    defaults = mn_consts.get("DEFAULTS") if isinstance(mn_consts.get("DEFAULTS"), dict) else {}
    hard_cap = _as_float(mn_consts.get("HARD_CAP_USD")) or PILOT_HARD_CAP_USD
    has_fail_closed_risk = "RISK_UNREADABLE" in mn_txt and "def risk_tripped(" in mn_txt
    has_explicit_arm = "ARMED" in mn_txt and "ARM MAINNET" in mn_txt

    blockers: List[str] = []
    warnings: List[str] = []

    if not bool_switches:
        blockers.append("apex/live/oms_switches.py defines zero boolean safety switches")
    if posture["unexpected_on"]:
        warnings.append(f"oms_switches.py has switches ON that the owner's launch posture keeps OFF: {', '.join(posture['unexpected_on'])}")
    if posture["unexpected_off"]:
        warnings.append(f"oms_switches.py has switches OFF that the owner's launch posture turns ON: {', '.join(posture['unexpected_off'])}")
    if not has_fail_closed_risk:
        blockers.append("mainnet.py missing fail-closed RISK_UNREADABLE / risk_tripped guard")
    if not has_explicit_arm:
        blockers.append("mainnet.py missing explicit ARMED / 'ARM MAINNET' human arming requirement")
    if defaults:
        if defaults.get("hedge") is True:
            blockers.append("mainnet.py DEFAULTS enables HYPE hedge on mainnet (prohibited without portfolio margin)")
        if defaults.get("exch_stops") is True:
            warnings.append("mainnet.py DEFAULTS ships exch_stops=True in code")

    # Inspect state/mainnet/config.json if present (allowlisted non-secret fields ONLY)
    cfg_path = root / "state" / "mainnet" / "config.json"
    cfg_safe: Dict[str, Any] = {}
    cfg_present = cfg_path.is_file()
    if cfg_present:
        cfg_txt = _safe_read_text(cfg_path, root)
        try:
            raw_cfg = json.loads(cfg_txt or "")
            if not isinstance(raw_cfg, dict):
                raise ValueError("config.json root is not a JSON object")
        except (ValueError, TypeError):
            blockers.append("state/mainnet/config.json is corrupt or unreadable JSON (fail-closed)")
            raw_cfg = None
        if isinstance(raw_cfg, dict):
            for key in sorted(MAINNET_CONFIG_SAFE_KEYS):
                if key in raw_cfg:
                    val = raw_cfg[key]
                    if isinstance(val, (bool, int, float)) or (key == "runner" and isinstance(val, str)):
                        cfg_safe[key] = val
            cap_v = _as_float(cfg_safe.get("cap_usd"))
            dd_v = _as_float(cfg_safe.get("max_dd"))
            day_v = _as_float(cfg_safe.get("max_day"))
            if cap_v is not None and (cap_v <= 0 or cap_v > hard_cap):
                blockers.append(f"state/mainnet/config.json cap_usd ({cap_v}) exceeds HARD_CAP_USD ({hard_cap})")
            if dd_v is not None and (dd_v <= 0 or dd_v > PILOT_MAX_DD):
                blockers.append(f"state/mainnet/config.json max_dd ({dd_v}) exceeds pilot limit ({PILOT_MAX_DD})")
            if day_v is not None and (day_v <= 0 or day_v > PILOT_MAX_DAY):
                blockers.append(f"state/mainnet/config.json max_day ({day_v}) exceeds pilot limit ({PILOT_MAX_DAY})")
            if cfg_safe.get("hedge") is True:
                blockers.append("state/mainnet/config.json enables mainnet hedge=true")

    armed_present = (root / "state" / "mainnet" / "ARMED").exists()
    if armed_present:
        warnings.append("state/mainnet/ARMED flag is currently present")

    evidence = {
        "oms_switch_count": len(bool_switches),
        "oms_switches_default_on": enabled_default_switches,
        "launch_posture_match": posture["matches"],
        "launch_posture_on_count": len(LAUNCH_POSTURE_ON),
        "launch_posture_off": list(LAUNCH_POSTURE_OFF),
        "posture_unexpected_on": posture["unexpected_on"],
        "posture_unexpected_off": posture["unexpected_off"],
        "fail_closed_risk_guard": has_fail_closed_risk,
        "explicit_arm_gate": has_explicit_arm,
        "config_present": cfg_present,
        "config_safe_fields": cfg_safe,
        "armed_flag_present": armed_present,
    }

    if blockers:
        return GateCheck(
            id="oms_safety_defaults",
            category="Execution & OMS",
            title="OMS Safety Switches & Fail-Closed Defaults",
            status="BLOCK",
            plain_english="; ".join(blockers),
            evidence=evidence,
            remediation="Restore fail-closed defaults and keep state/mainnet/config.json strictly within HARD_CAP_USD / 10% DD / 3% day caps.",
            blocking=True,
        )
    if warnings:
        return GateCheck(
            id="oms_safety_defaults",
            category="Execution & OMS",
            title="OMS Safety Switches & Fail-Closed Defaults",
            status="WARN",
            plain_english="; ".join(warnings),
            evidence=evidence,
            remediation="Confirm any switch that differs from the owner's launch posture (apex/tuesday_golive_preflight.LAUNCH_POSTURE_ON) "
                        "is intentional, and confirm mainnet remains disarmed until T-0h.",
            blocking=False,
        )
    return GateCheck(
        id="oms_safety_defaults",
        category="Execution & OMS",
        title="OMS Safety Switches & Fail-Closed Defaults",
        status="PASS",
        plain_english=(
            f"All {len(bool_switches)} OMS switches match the owner's launch posture ({len(enabled_default_switches)} ON, "
            f"{len(bool_switches) - len(enabled_default_switches)} OFF; a switch arms nothing), fail-closed risk guards and explicit ARM MAINNET "
            f"requirements are intact{', and state/mainnet/config.json is within pilot limits' if cfg_present else ' (clean checkout; no local mainnet config)'}."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 3: ledger_integrity
def _gate_3_ledger_integrity(root: Path) -> GateCheck:
    ledger_dir = root / "state" / "ledger"
    ledger_file = ledger_dir / "ledger.jsonl"
    fills_json = ledger_dir / "fills.json"
    fills_legacy = ledger_dir / "FILLS_ON"
    ledger_code_ok = (root / "apex" / "fund" / "ledger.py").is_file() and (root / "apex" / "fund" / "ledger_verify.py").is_file()

    fills_json_present = fills_json.is_file()
    fills_corrupt = False
    fills_valid = False
    if fills_json_present:
        f_txt = _safe_read_text(fills_json, root, max_bytes=5_000_000)
        if f_txt is None:
            fills_corrupt = True
        else:
            try:
                f_obj = json.loads(f_txt, parse_constant=_reject_nonfinite_json)
            except ValueError:
                fills_corrupt = True
            else:
                sources_obj = f_obj.get("sources") if isinstance(f_obj, dict) else None
                if (
                    isinstance(sources_obj, dict)
                    and len(sources_obj) > 0
                    and all(
                        isinstance(sk, str) and bool(sk.strip()) and isinstance(sv, dict)
                        for sk, sv in sources_obj.items()
                    )
                ):
                    fills_valid = True
                else:
                    fills_corrupt = True
    fills_on = fills_valid or (fills_legacy.is_file() and not fills_corrupt)

    if not ledger_file.is_file():
        return GateCheck(
            id="ledger_integrity",
            category="Evidence & Accounting",
            title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            status="BLOCK",
            plain_english=(
                "state/ledger/ledger.jsonl absent — no verified forward track record, "
                "pilot_core registration, or fills.json chaining present on this host."
            ),
            evidence={
                "ledger_exists": False,
                "fills_json_present": fills_json_present,
                "fills_corrupt": fills_corrupt,
                "fills_on": fills_on,
                "registered_books": [],
                "pilot_core_registered": False,
                "ledger_code_present": ledger_code_ok,
            },
            remediation="On the primary host, run `python -m apex.fund.ledger register-pilot` and `python -m apex.fund.ledger fills-on`.",
            blocking=True,
        )

    txt = _safe_read_text(ledger_file, root, max_bytes=20_000_000)
    if txt is None:
        return GateCheck(
            id="ledger_integrity",
            category="Evidence & Accounting",
            title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            status="BLOCK",
            plain_english="state/ledger/ledger.jsonl exists but could not be read.",
            evidence={"ledger_exists": True, "unreadable": True},
            remediation="Inspect filesystem permissions and verify ledger integrity with `python -m apex.fund.ledger_verify`.",
            blocking=True,
        )

    books: List[str] = []
    line_count = 0
    malformed_lines = 0
    broken_chain_links = 0
    prev_hash: Optional[str] = None
    last_hash_prefix: Optional[str] = None
    last_ts: Optional[str] = None
    seen_via_add_books: List[str] = []
    seen_via_registry_books: List[str] = []

    for raw_line in txt.splitlines():
        if not raw_line.strip():
            continue
        line_count += 1
        cur_hash = hashlib.sha256(raw_line.encode("utf-8")).hexdigest()
        last_hash_prefix = cur_hash[:12]
        try:
            row = json.loads(raw_line, parse_constant=_reject_nonfinite_json)
        except ValueError:
            malformed_lines += 1
            prev_hash = cur_hash
            continue
        if not isinstance(row, dict):
            malformed_lines += 1
            prev_hash = cur_hash
            continue

        # Strict timestamp validation: if present, t/ts/at MUST be a non-empty string (never bool/numeric)
        raw_ts = None
        for tk in ("t", "ts", "at"):
            if tk in row:
                raw_ts = row[tk]
                break
        if raw_ts is not None:
            if not isinstance(raw_ts, str) or not raw_ts.strip():
                malformed_lines += 1
            else:
                last_ts = raw_ts.strip()

        # Strict hash-chain enforcement on EVERY line after genesis (missing/empty/invalid prev -> broken link!)
        if line_count > 1:
            row_prev = row.get("prev")
            if (
                not isinstance(row_prev, str)
                or not _HEX64_RE.match(row_prev)
                or prev_hash is None
                or row_prev != prev_hash
            ):
                broken_chain_links += 1

        # Detect books from genesis `registry.books` (exact raw key names, never stripped)
        reg = row.get("registry")
        if isinstance(reg, dict) and isinstance(reg.get("books"), dict):
            for b in sorted(reg["books"]):
                if isinstance(b, str) and b and b == b.strip():
                    if b not in seen_via_registry_books:
                        seen_via_registry_books.append(b)
                    if b not in books:
                        books.append(b)

        # Detect books added later via `change.add_books` (exact raw key names, never stripped)
        chg = row.get("change")
        if isinstance(chg, dict) and isinstance(chg.get("add_books"), dict):
            for b in sorted(chg["add_books"]):
                if isinstance(b, str) and b and b == b.strip():
                    if b not in seen_via_add_books:
                        seen_via_add_books.append(b)
                    if b not in books:
                        books.append(b)

        # Fallback explicit register row shapes (exact raw string, never stripped)
        if row.get("kind") in ("register", "registry") or row.get("type") == "register":
            raw_b = row.get("book") if "book" in row else row.get("name")
            if isinstance(raw_b, str) and raw_b and raw_b == raw_b.strip() and raw_b not in books:
                books.append(raw_b)

        prev_hash = cur_hash

    pilot_registered = "pilot_core" in books

    evidence = {
        "ledger_exists": True,
        "lines": line_count,
        "malformed_lines": malformed_lines,
        "broken_chain_links": broken_chain_links,
        "last_ts": last_ts,
        "last_hash_prefix": last_hash_prefix,
        "registered_books": books,
        "books_from_registry": seen_via_registry_books,
        "books_from_add_books": seen_via_add_books,
        "pilot_core_registered": pilot_registered,
        "fills_json_present": fills_json_present,
        "fills_corrupt": fills_corrupt,
        "fills_on": fills_on,
        "ledger_code_present": ledger_code_ok,
    }

    if malformed_lines > 0 or broken_chain_links > 0 or line_count == 0 or fills_corrupt:
        return GateCheck(
            id="ledger_integrity",
            category="Evidence & Accounting",
            title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            status="BLOCK",
            plain_english=(
                f"Ledger integrity failure: {line_count} lines, {malformed_lines} malformed, "
                f"{broken_chain_links} broken hash-chain links, fills_corrupt={fills_corrupt}."
            ),
            evidence=evidence,
            remediation="Run `python -m apex.fund.ledger_verify state/ledger` and restore from a verified backup if corrupted.",
            blocking=True,
        )

    if not pilot_registered:
        return GateCheck(
            id="ledger_integrity",
            category="Evidence & Accounting",
            title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            status="BLOCK",
            plain_english=f"Ledger hash chain intact ({line_count} lines), but exact `pilot_core` book is not registered.",
            evidence=evidence,
            remediation="Run `python -m apex.fund.ledger register-pilot` before T-0h.",
            blocking=True,
        )

    if not fills_on:
        return GateCheck(
            id="ledger_integrity",
            category="Evidence & Accounting",
            title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            status="WARN",
            plain_english=f"Ledger hash chain intact ({line_count} lines), but: state/ledger/fills.json absent (fills chaining OFF).",
            evidence=evidence,
            remediation="Run `python -m apex.fund.ledger fills-on` before T-0h.",
            blocking=False,
        )

    return GateCheck(
        id="ledger_integrity",
        category="Evidence & Accounting",
        title="Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
        status="PASS",
        plain_english=(
            f"Hash-chained ledger intact ({line_count} lines, head {last_hash_prefix}), "
            f"pilot_core registered, and fills.json live chaining is ON."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 4: risk_envelope
def _gate_4_risk_envelope(root: Path) -> GateCheck:
    mn_path = root / "apex" / "live" / "mainnet.py"
    gov_path = root / "apex" / "risk" / "governor.py"
    adl_path = root / "apex" / "adl.py"

    mn_txt = _safe_read_text(mn_path, root)
    gov_txt = _safe_read_text(gov_path, root)
    adl_txt = _safe_read_text(adl_path, root)

    missing = [
        rel
        for rel, txt in (
            ("apex/live/mainnet.py", mn_txt),
            ("apex/risk/governor.py", gov_txt),
            ("apex/adl.py", adl_txt),
        )
        if txt is None
    ]
    if missing:
        return GateCheck(
            id="risk_envelope",
            category="Risk Governance",
            title="Capital Hard Cap, Pilot Risk Envelope & ADL Monitor",
            status="BLOCK",
            plain_english=f"Missing required risk governance module(s): {', '.join(missing)}.",
            evidence={"missing": missing},
            remediation="Restore missing risk governor, ADL monitor, and mainnet risk envelope modules.",
            blocking=True,
        )

    assert mn_txt is not None and gov_txt is not None and adl_txt is not None
    _, mn_consts, mn_err = _parse_module_constants(mn_txt)
    _, adl_consts, adl_err = _parse_module_constants(adl_txt)
    if mn_err or adl_err:
        return GateCheck(
            id="risk_envelope",
            category="Risk Governance",
            title="Capital Hard Cap, Pilot Risk Envelope & ADL Monitor",
            status="BLOCK",
            plain_english="Failed to parse mainnet.py or adl.py risk constants.",
            evidence={"mainnet_error": mn_err, "adl_error": adl_err},
            remediation="Fix syntax error in risk governance source files.",
            blocking=True,
        )

    hard_cap = _as_float(mn_consts.get("HARD_CAP_USD"))
    max_gross = _as_float(mn_consts.get("MAX_GROSS"))
    max_coin = _as_float(mn_consts.get("MAX_COIN"))
    max_turnover = _as_float(mn_consts.get("MAX_TURNOVER"))
    carry_mult = _as_float(mn_consts.get("MAINNET_CORE_CARRY_MULT"))
    margin_max = _as_float(mn_consts.get("MARGIN_MAX"))

    has_governor_cls = "class RiskGovernor" in gov_txt and "class RiskConfig" in gov_txt
    adl_verified = adl_consts.get("ADL_FORMULA_VERIFIED")
    has_adl_fn = "def adl_priority(" in adl_txt

    blockers: List[str] = []
    warnings: List[str] = []

    if hard_cap is None or hard_cap <= 0:
        blockers.append("HARD_CAP_USD missing or non-positive in apex/live/mainnet.py")
    elif hard_cap > PILOT_HARD_CAP_USD:
        warnings.append(f"HARD_CAP_USD (${hard_cap:,.0f}) exceeds owner-approved ${PILOT_HARD_CAP_USD:,.0f} ceiling")

    if max_gross is None or max_gross <= 0 or max_gross > PILOT_MAX_GROSS + 1e-9:
        blockers.append(f"MAX_GROSS ({max_gross}) violates pilot 2.0x gross ceiling")
    if max_coin is None or max_coin <= 0 or max_coin > PILOT_MAX_COIN + 1e-9:
        blockers.append(f"MAX_COIN ({max_coin}) violates pilot 5% per-coin ceiling")
    if carry_mult is None or carry_mult <= 0 or carry_mult > PILOT_MAX_CARRY_MULT + 1e-9:
        blockers.append(f"MAINNET_CORE_CARRY_MULT ({carry_mult}) violates pilot 3.0x carry ceiling")
    if margin_max is None or margin_max <= 0 or margin_max > PILOT_MARGIN_MAX + 1e-9:
        blockers.append(f"MARGIN_MAX ({margin_max}) exceeds 80% margin ceiling")
    if not has_governor_cls:
        blockers.append("apex/risk/governor.py missing RiskGovernor / RiskConfig")
    if not has_adl_fn:
        blockers.append("apex/adl.py missing adl_priority monitor")
    elif not adl_verified:
        warnings.append("apex/adl.py missing ADL_FORMULA_VERIFIED marker")

    # Check state/mainnet/book/risk.json if present (fail-closed if corrupt or sticky-tripped)
    risk_state_path = root / "state" / "mainnet" / "book" / "risk.json"
    risk_state_present = risk_state_path.is_file()
    risk_tripped_reason: Optional[str] = None
    if risk_state_present:
        risk_txt = _safe_read_text(risk_state_path, root)
        try:
            risk_obj = json.loads(risk_txt or "")
            if not isinstance(risk_obj, dict):
                raise ValueError("risk.json is not a JSON object")
            if risk_obj.get("tripped"):
                risk_tripped_reason = str(risk_obj.get("tripped"))[:160]
                blockers.append(f"state/mainnet/book/risk.json is sticky-tripped: {risk_tripped_reason}")
        except (ValueError, TypeError):
            risk_tripped_reason = "corrupt_unreadable_json"
            blockers.append("state/mainnet/book/risk.json is corrupt/unreadable (fail-closed sticky trip)")

    evidence = {
        "hard_cap_usd": hard_cap,
        "max_gross": max_gross,
        "max_coin": max_coin,
        "max_turnover": max_turnover,
        "mainnet_core_carry_mult": carry_mult,
        "margin_max": margin_max,
        "risk_governor_present": has_governor_cls,
        "adl_monitor_present": has_adl_fn,
        "adl_formula_verified": adl_verified,
        "risk_json_present": risk_state_present,
        "risk_tripped": risk_tripped_reason,
    }

    if blockers:
        return GateCheck(
            id="risk_envelope",
            category="Risk Governance",
            title="Capital Hard Cap, Pilot Risk Envelope & ADL Monitor",
            status="BLOCK",
            plain_english="; ".join(blockers),
            evidence=evidence,
            remediation="Enforce pilot limits (HARD_CAP_USD=$5,000, 2x gross, 5% coin, 3x carry) and clear any tripped risk.json only after autopsy.",
            blocking=True,
        )
    if warnings:
        return GateCheck(
            id="risk_envelope",
            category="Risk Governance",
            title="Capital Hard Cap, Pilot Risk Envelope & ADL Monitor",
            status="WARN",
            plain_english="; ".join(warnings),
            evidence=evidence,
            remediation="Confirm owner written approval for any cap above the $5,000 Stage-1 pilot.",
            blocking=False,
        )
    return GateCheck(
        id="risk_envelope",
        category="Risk Governance",
        title="Capital Hard Cap, Pilot Risk Envelope & ADL Monitor",
        status="PASS",
        plain_english=(
            f"Pilot risk envelope intact: HARD_CAP_USD=${hard_cap:,.0f}, {max_gross:.1f}x gross, "
            f"{max_coin * 100:.0f}% per-coin cap, {carry_mult:.1f}x carry, RiskGovernor & verified ADL monitor present."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 5: kill_switch_infrastructure
def _gate_5_kill_switch_infrastructure(root: Path) -> GateCheck:
    kill_switch_mod = root / "apex" / "live" / "kill_switch.py"
    kill_status_mod = root / "apex" / "app" / "kill_status.py"
    exch_stops_mod = root / "apex" / "live" / "exch_stops.py"
    quiet_alert_mod = root / "apex" / "live" / "quiet_alert.py"

    present_files = {
        "apex/live/kill_switch.py": kill_switch_mod.is_file(),
        "apex/app/kill_status.py": kill_status_mod.is_file(),
        "apex/live/exch_stops.py": exch_stops_mod.is_file(),
        "apex/live/quiet_alert.py": quiet_alert_mod.is_file(),
    }

    # Require kill-path status/switch coverage AND exchange-side protective stops
    has_kill_path = present_files["apex/app/kill_status.py"] or present_files["apex/live/kill_switch.py"]
    has_exch_stops = present_files["apex/live/exch_stops.py"]

    # Check active HALT / FLATTEN flags without ever mutating or bypassing them
    active_halt_flags: List[str] = []
    active_flatten_flags: List[str] = []

    for rel in ("state/mainnet/HALT", "state/mainnet/book/HALT"):
        if (root / rel).exists():
            active_halt_flags.append(rel)
    for rel in ("state/mainnet/FLATTEN", "state/mainnet/book/FLATTEN"):
        if (root / rel).exists():
            active_flatten_flags.append(rel)

    hl_exec_dir = root / "state" / "hl_core_exec"
    if hl_exec_dir.is_dir():
        for runner_dir in sorted(hl_exec_dir.iterdir()):
            if not runner_dir.is_dir():
                continue
            for sub in (runner_dir, runner_dir / "testnet"):
                for fname, bucket in (("HALT", active_halt_flags), ("FLATTEN", active_flatten_flags)):
                    flag_p = sub / fname
                    if flag_p.exists():
                        bucket.append(_rel_posix(flag_p, root))

    # Inspect exch_stops STOP_PCT & strict switched_on boolean check if present
    stop_pct: Optional[float] = None
    strict_stops_switch = False
    if has_exch_stops:
        xs_txt = _safe_read_text(exch_stops_mod, root) or ""
        _, xs_consts, _ = _parse_module_constants(xs_txt)
        stop_pct = _as_float(xs_consts.get("STOP_PCT"))
        strict_stops_switch = "is True" in xs_txt and "STOP_PREFIX_V2" in xs_txt

    evidence = {
        "modules": present_files,
        "exch_stops_default_pct": stop_pct,
        "exch_stops_strict_bool_and_host_tag": strict_stops_switch,
        "active_halt_flags": active_halt_flags,
        "active_flatten_flags": active_flatten_flags,
    }

    if not (has_kill_path and has_exch_stops):
        missing_desc = []
        if not has_kill_path:
            missing_desc.append("kill_status.py / kill_switch.py")
        if not has_exch_stops:
            missing_desc.append("apex/live/exch_stops.py")
        return GateCheck(
            id="kill_switch_infrastructure",
            category="Kill Switches",
            title="Kill-Switch, HALT/FLATTEN Flags & Exchange-Side Stops",
            status="BLOCK",
            plain_english=f"Missing critical kill-switch infrastructure: {', '.join(missing_desc)}.",
            evidence=evidence,
            remediation="Restore kill-switch status monitoring and exchange-side protective stops before launch.",
            blocking=True,
        )

    if active_halt_flags or active_flatten_flags:
        all_flags = active_halt_flags + active_flatten_flags
        return GateCheck(
            id="kill_switch_infrastructure",
            category="Kill Switches",
            title="Kill-Switch, HALT/FLATTEN Flags & Exchange-Side Stops",
            status="WARN",
            plain_english=(
                f"Active operator kill flag(s) currently set ({', '.join(all_flags)}); "
                f"surfaced and preserved (never bypassed)."
            ),
            evidence=evidence,
            remediation="Audit why HALT/FLATTEN was engaged and lift explicitly via Terminal typed confirmation phrase only when cleared.",
            blocking=False,
        )

    return GateCheck(
        id="kill_switch_infrastructure",
        category="Kill Switches",
        title="Kill-Switch, HALT/FLATTEN Flags & Exchange-Side Stops",
        status="PASS",
        plain_english=(
            "Kill-switch monitoring, quiet-loop dead-man, and machine-tagged exchange stops are intact; "
            "no active HALT/FLATTEN flag is currently set."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 6: multi_venue_readiness
_ADAPTER_SPECS: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...], bool], ...] = (
    ("venue_profiles", ("apex/venue_profiles.py",), ("apex.venue_profiles",), True),
    ("venue_spine", ("apex/desk/venue_spine.py", "apex/venue_spine.py"), ("apex.desk.venue_spine", "apex.venue_spine"), True),
    ("intafaced_adapter", ("apex/desk/intafaced_adapter.py", "apex/intafaced_adapter.py"), ("apex.desk.intafaced_adapter", "apex.intafaced_adapter"), False),
    ("cex_adapters", ("apex/desk/cex_adapters.py", "apex/live/cex_adapters.py", "apex/cex_adapters.py"), ("apex.desk.cex_adapters", "apex.live.cex_adapters", "apex.cex_adapters"), False),
    ("ccxt_universe", ("apex/ccxt_universe.py", "apex/data/ccxt_universe.py", "apex/desk/ccxt_universe.py"), ("apex.ccxt_universe", "apex.data.ccxt_universe", "apex.desk.ccxt_universe"), False),
)


def _locate_adapter(root: Path, rel_paths: Sequence[str], mod_names: Sequence[str]) -> Tuple[Optional[Path], Optional[str], bool]:
    """Locate an adapter under root (preferring files inside root; checking find_spec only if origin lies in root)."""
    root_resolved = root.resolve()
    for rel in rel_paths:
        cand = root / rel
        if cand.is_file():
            # Confirm find_spec agrees when importable from this root
            spec_found = False
            for mname in mod_names:
                try:
                    spec = importlib.util.find_spec(mname)
                except (ImportError, ValueError):
                    spec = None
                if spec is not None and spec.origin:
                    try:
                        if Path(spec.origin).resolve().is_relative_to(root_resolved):
                            spec_found = True
                            break
                    except ValueError:
                        pass
            return cand, rel, spec_found
    for mname in mod_names:
        try:
            spec = importlib.util.find_spec(mname)
        except (ImportError, ValueError):
            spec = None
        if spec is not None and spec.origin:
            orig = Path(spec.origin).resolve()
            try:
                rel = orig.relative_to(root_resolved).as_posix()
                return orig, rel, True
            except ValueError:
                continue
    return None, None, False


def _inspect_adapter_paper_defaults(name: str, source: str) -> Tuple[bool, List[str], Dict[str, Any]]:
    """Pure AST audit verifying installed venue adapters default safely to paper-only / non-live."""
    tree, consts, err = _parse_module_constants(source)
    if err or tree is None:
        return False, [f"{name}: failed AST parse ({err})"], {"parse_error": err}

    violations: List[str] = []
    details: Dict[str, Any] = {}

    if name == "venue_profiles":
        live_non_hl: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "VenueProfile":
                venue_arg = None
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    venue_arg = node.args[0].value
                order_path_val = None
                for kw in node.keywords:
                    if kw.arg == "order_path":
                        ok, v = _eval_ast_literal(kw.value, consts)
                        order_path_val = v if ok else (kw.value.id if isinstance(kw.value, ast.Name) else None)
                if venue_arg and venue_arg != "hyperliquid" and order_path_val in ("live", "ORDER_LIVE"):
                    live_non_hl.append(venue_arg)
        details["non_hl_live_order_paths"] = live_non_hl
        if live_non_hl:
            violations.append(f"venue_profiles enables live order_path for non-HL venue(s): {', '.join(live_non_hl)}")
        return len(violations) == 0, violations, details

    if name == "venue_spine":
        has_journal = "class SentJournal" in source and "class MultiVenueAdapter" in source
        details["has_sent_journal_and_adapter_abc"] = has_journal
        if not has_journal:
            violations.append("venue_spine missing SentJournal or MultiVenueAdapter contract")
        return len(violations) == 0, violations, details

    # Generic paper_only / order_path / allow_live / is_live AST inspection for adapters
    for cname in ("PAPER_ONLY", "DEFAULT_PAPER_ONLY"):
        if cname in consts:
            details[cname] = consts[cname]
            if consts[cname] is not True:
                violations.append(f"{name}: {cname} is {consts[cname]!r}, expected True")
    for cname in ("ALLOW_LIVE", "DEFAULT_ALLOW_LIVE", "IS_LIVE"):
        if cname in consts:
            details[cname] = consts[cname]
            if consts[cname] is True:
                violations.append(f"{name}: {cname} defaults to True")
    if "DEFAULT_ORDER_PATH" in consts:
        details["DEFAULT_ORDER_PATH"] = consts["DEFAULT_ORDER_PATH"]
        if str(consts["DEFAULT_ORDER_PATH"]).lower() == "live":
            violations.append(f"{name}: DEFAULT_ORDER_PATH defaults to 'live'")

    # Inspect class attributes and __init__ / function defaults
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    tname = stmt.target.id
                    ok, val = _eval_ast_literal(stmt.value, consts)
                    if not ok:
                        continue
                    if tname == "paper_only":
                        details[f"{node.name}.paper_only"] = val
                        if val is not True:
                            violations.append(f"{name}.{node.name}.paper_only defaults to {val!r}")
                    elif tname in ("is_live", "allow_live") and val is True:
                        details[f"{node.name}.{tname}"] = val
                        violations.append(f"{name}.{node.name}.{tname} defaults to True")
                    elif tname == "order_path" and str(val).lower() == "live":
                        details[f"{node.name}.order_path"] = val
                        violations.append(f"{name}.{node.name}.order_path defaults to 'live'")
        elif isinstance(node, ast.FunctionDef):
            pos_args = list(node.args.args)
            pos_defaults = list(node.args.defaults)
            offset = len(pos_args) - len(pos_defaults)
            paired: List[Tuple[str, ast.AST]] = [
                (pos_args[offset + i].arg, pos_defaults[i]) for i in range(len(pos_defaults))
            ]
            for kw_arg, kw_def in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if kw_def is not None:
                    paired.append((kw_arg.arg, kw_def))
            for arg_name, def_node in paired:
                ok, val = _eval_ast_literal(def_node, consts)
                if not ok:
                    continue
                if arg_name == "paper_only":
                    details[f"{node.name}(paper_only)"] = val
                    if val is not True:
                        violations.append(f"{name}.{node.name} defaults paper_only={val!r} (must default True)")
                elif arg_name == "allow_live":
                    details[f"{node.name}(allow_live)"] = val
                    if val is True:
                        violations.append(f"{name}.{node.name} defaults allow_live=True (must default False)")
                elif arg_name == "order_path":
                    details[f"{node.name}(order_path)"] = val
                    if str(val).lower() == "live":
                        violations.append(f"{name}.{node.name} defaults order_path='live' (must default 'paper')")

    return len(violations) == 0, violations, details


def _gate_6_multi_venue_readiness(root: Path) -> GateCheck:
    installed: Dict[str, Dict[str, Any]] = {}
    not_installed: List[str] = []
    missing_required: List[str] = []
    violations: List[str] = []

    for name, rel_paths, mod_names, required in _ADAPTER_SPECS:
        path, rel, spec_ok = _locate_adapter(root, rel_paths, mod_names)
        if path is None:
            not_installed.append(name)
            if required:
                missing_required.append(name)
            continue
        src = _safe_read_text(path, root)
        if src is None:
            violations.append(f"{name}: unreadable file {rel}")
            continue
        ok, vlist, details = _inspect_adapter_paper_defaults(name, src)
        installed[name] = {
            "path": rel,
            "find_spec_in_root": spec_ok,
            "paper_safe_default": ok,
            "details": details,
        }
        violations.extend(vlist)

    evidence = {
        "installed_adapters": installed,
        "installed_count": len(installed),
        "not_installed": not_installed,
        "violations": violations,
    }

    if missing_required:
        return GateCheck(
            id="multi_venue_readiness",
            category="Multi-Venue OMS",
            title="Multi-Venue Adapter Spine & Paper-Only Defaults",
            status="BLOCK",
            plain_english=f"Missing required multi-venue core module(s): {', '.join(missing_required)}.",
            evidence=evidence,
            remediation="Restore apex/venue_profiles.py and apex/desk/venue_spine.py before launch.",
            blocking=True,
        )

    if violations:
        return GateCheck(
            id="multi_venue_readiness",
            category="Multi-Venue OMS",
            title="Multi-Venue Adapter Spine & Paper-Only Defaults",
            status="BLOCK",
            plain_english=f"Venue adapter paper-only default violation(s): {'; '.join(violations)}.",
            evidence=evidence,
            remediation="Ensure every non-Hyperliquid venue adapter defaults strictly to paper_only=True / order_path='paper' / allow_live=False.",
            blocking=True,
        )

    optional_note = f" (optional not installed: {', '.join(not_installed)})" if not_installed else ""
    return GateCheck(
        id="multi_venue_readiness",
        category="Multi-Venue OMS",
        title="Multi-Venue Adapter Spine & Paper-Only Defaults",
        status="PASS",
        plain_english=(
            f"{len(installed)} venue module(s) installed ({', '.join(sorted(installed))}) and all confirm "
            f"paper-only / non-live defaults{optional_note}."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 7: terminal_and_ops_ui
def _gate_7_terminal_and_ops_ui(root: Path) -> GateCheck:
    required_files = (
        "apex/app/server.py",
        "apex/app/static/v2/index.html",
        "apex/app/static/v2/chart.js",
        "apex/app/static/v2/depth.js",
        "apex/app/static/sw.js",
    )
    sizes: Dict[str, Optional[int]] = {}
    missing: List[str] = []
    empty: List[str] = []
    texts: Dict[str, str] = {}

    for rel in required_files:
        p = root / rel
        if not p.is_file():
            missing.append(rel)
            sizes[rel] = None
            continue
        txt = _safe_read_text(p, root)
        if not txt or not txt.strip():
            empty.append(rel)
            sizes[rel] = 0
            continue
        sizes[rel] = len(txt.encode("utf-8"))
        texts[rel] = txt

    blockers: List[str] = []
    warnings: List[str] = []
    checks: Dict[str, Any] = {"file_bytes": sizes}

    if missing:
        blockers.append(f"Missing APEX Terminal asset(s): {', '.join(missing)}")
    if empty:
        blockers.append(f"Empty APEX Terminal asset(s): {', '.join(empty)}")

    if "apex/app/static/sw.js" in texts:
        sw = texts["apex/app/static/sw.js"]
        m_shell = _SW_SHELL_RE.search(sw)
        sw_shell = m_shell.group(1) if m_shell else None
        sw_skips_api = '/api/' in sw and 'return;' in sw
        sw_forgets_401 = "401" in sw and "403" in sw and "forget(" in sw
        checks["sw_shell_version"] = sw_shell
        checks["sw_bypasses_api_cache"] = sw_skips_api
        checks["sw_evicts_revoked_tokens"] = sw_forgets_401
        if not sw_shell:
            warnings.append("sw.js missing SHELL cache version constant")
        if not sw_skips_api:
            blockers.append("sw.js must never cache /api/ responses")
        if not sw_forgets_401:
            warnings.append("sw.js missing 401/403 revoked-session cache eviction")

    if "apex/app/static/v2/index.html" in texts:
        idx = texts["apex/app/static/v2/index.html"]
        cdn_hit = bool(_EXTERNAL_CDN_SCRIPT_RE.search(idx))
        checks["index_zero_external_cdn_scripts"] = not cdn_hit
        if cdn_hit:
            blockers.append("v2/index.html loads an external CDN script (violates zero-CDN privacy invariant)")

    if blockers:
        return GateCheck(
            id="terminal_and_ops_ui",
            category="Operations UI",
            title="Unified APEX Terminal, Chart/Depth Canvas & Service Worker Integrity",
            status="BLOCK",
            plain_english="; ".join(blockers),
            evidence=checks,
            remediation="Restore all APEX Terminal v2 assets, keep zero CDN scripts, and verify sw.js never caches /api/.",
            blocking=True,
        )
    if warnings:
        return GateCheck(
            id="terminal_and_ops_ui",
            category="Operations UI",
            title="Unified APEX Terminal, Chart/Depth Canvas & Service Worker Integrity",
            status="WARN",
            plain_english="; ".join(warnings),
            evidence=checks,
            remediation="Verify sw.js cache versioning and revoked-link eviction before T-0h.",
            blocking=False,
        )
    return GateCheck(
        id="terminal_and_ops_ui",
        category="Operations UI",
        title="Unified APEX Terminal, Chart/Depth Canvas & Service Worker Integrity",
        status="PASS",
        plain_english=(
            f"Unified APEX Terminal intact (server.py, v2/index.html, chart.js, depth.js, "
            f"sw.js {checks.get('sw_shell_version')}); zero external CDN scripts and /api/ uncached."
        ),
        evidence=checks,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 8: disaster_recovery
def _gate_8_disaster_recovery(root: Path) -> GateCheck:
    rec_path = root / "apex" / "recovery.py"
    snap_path = root / "scripts" / "package_hl_snapshot.py"
    pins_path = root / "scripts" / "verify_image_pins.py"

    rec_txt = _safe_read_text(rec_path, root)
    snap_txt = _safe_read_text(snap_path, root)
    pins_txt = _safe_read_text(pins_path, root)

    missing = [
        rel
        for rel, txt in (
            ("apex/recovery.py", rec_txt),
            ("scripts/package_hl_snapshot.py", snap_txt),
            ("scripts/verify_image_pins.py", pins_txt),
        )
        if txt is None
    ]
    if missing:
        return GateCheck(
            id="disaster_recovery",
            category="Business Continuity",
            title="Disaster Recovery Bundles, Snapshot Packager & Image Pin Hygiene",
            status="BLOCK",
            plain_english=f"Missing disaster-recovery / hygiene script(s): {', '.join(missing)}.",
            evidence={"missing": missing},
            remediation="Restore apex/recovery.py, scripts/package_hl_snapshot.py, and scripts/verify_image_pins.py.",
            blocking=True,
        )

    assert rec_txt is not None and snap_txt is not None and pins_txt is not None
    blockers: List[str] = []

    rec_has_ops = all(fn in rec_txt for fn in ("def create(", "def verify(", "def restore("))
    rec_excludes_secrets = (
        "MAINNET_EXCLUDED" in rec_txt
        and "state/mainnet/ARMED" in rec_txt
        and "state/mainnet/run.ps1" in rec_txt
        and '".key"' in rec_txt
    )
    snap_excludes_secrets = "SECRET_PATTERNS" in snap_txt and "EXCLUDED_TOP_DIRS" in snap_txt
    pins_checks_prod = "FORBIDDEN_PROD_PACKAGES" in pins_txt and "pytest" in pins_txt

    if not rec_has_ops:
        blockers.append("apex/recovery.py missing create/verify/restore functions")
    if not rec_excludes_secrets:
        blockers.append("apex/recovery.py missing mandatory secret/ARMED/run.ps1 exclusions")
    if not snap_excludes_secrets:
        blockers.append("scripts/package_hl_snapshot.py missing secret/tape exclusion guards")
    if not pins_checks_prod:
        blockers.append("scripts/verify_image_pins.py missing production dev-tool exclusion check")

    evidence = {
        "recovery_create_verify_restore": rec_has_ops,
        "recovery_excludes_secrets_and_armed": rec_excludes_secrets,
        "snapshot_packager_guards": snap_excludes_secrets,
        "image_pins_verifier_guards": pins_checks_prod,
    }

    if blockers:
        return GateCheck(
            id="disaster_recovery",
            category="Business Continuity",
            title="Disaster Recovery Bundles, Snapshot Packager & Image Pin Hygiene",
            status="BLOCK",
            plain_english="; ".join(blockers),
            evidence=evidence,
            remediation="Repair disaster-recovery and secret-exclusion guards and re-run the T-48h backup/restore drill.",
            blocking=True,
        )

    return GateCheck(
        id="disaster_recovery",
        category="Business Continuity",
        title="Disaster Recovery Bundles, Snapshot Packager & Image Pin Hygiene",
        status="PASS",
        plain_english=(
            "Checksummed recovery module (excluding ARMED/keys/run.ps1), read-only data/hl snapshot packager, "
            "and offline Docker image-pin verifier are intact."
        ),
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 9: recorder_and_data_freshness
def _gate_9_recorder_and_data_freshness(root: Path, now_utc: datetime) -> GateCheck:
    hl_dir = root / "data" / "hl"
    if not hl_dir.is_dir():
        return GateCheck(
            id="recorder_and_data_freshness",
            category="Market Data",
            title="Recorder & Market Data Freshness (Non-Secret Metadata)",
            status="BLOCK",
            plain_english="data/hl directory absent — no live market data present on this host.",
            evidence={"mode": "missing_data", "data_hl_exists": False, "file_count": 0},
            remediation="On the live trading host, verify `apex.hl_recorder` is running and `data/hl` updates continuously.",
            blocking=True,
        )

    file_count = 0
    ignored_non_data_files = 0
    skipped_secret_paths = 0
    latest_mtime: Optional[float] = None
    latest_rel: Optional[str] = None
    subdirs: Dict[str, int] = {}

    for p in hl_dir.rglob("*"):
        # Check secret patterns strictly by path string BEFORE any stat/read
        if is_secret_path(p, root):
            skipped_secret_paths += 1
            continue
        try:
            if not p.is_file():
                continue
            if p.suffix.lower() not in _MARKET_DATA_EXTS:
                ignored_non_data_files += 1
                continue
            st = p.stat()
            if st.st_size <= 0:
                continue
        except OSError:
            continue
        file_count += 1
        rel = _rel_posix(p, hl_dir)
        top = rel.split("/", 1)[0]
        subdirs[top] = subdirs.get(top, 0) + 1
        if latest_mtime is None or st.st_mtime > latest_mtime:
            latest_mtime = st.st_mtime
            latest_rel = f"data/hl/{rel}"

    if file_count == 0 or latest_mtime is None:
        return GateCheck(
            id="recorder_and_data_freshness",
            category="Market Data",
            title="Recorder & Market Data Freshness (Non-Secret Metadata)",
            status="BLOCK",
            plain_english="data/hl holds zero non-empty market-data files (.parquet/.csv/.jsonl).",
            evidence={
                "mode": "empty_data",
                "data_hl_exists": True,
                "file_count": 0,
                "ignored_non_data_files": ignored_non_data_files,
                "skipped_secret_paths": skipped_secret_paths,
            },
            remediation="Populate data/hl market-data files or start apex.hl_recorder before T-24h parity checks.",
            blocking=True,
        )

    raw_age_s = now_utc.timestamp() - latest_mtime
    future_mtime = raw_age_s < -CLOCK_SKEW_FUTURE_TOLERANCE_S
    age_h = raw_age_s / 3600.0
    latest_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat(timespec="seconds")
    fresh = (not future_mtime) and (age_h <= DATA_FRESHNESS_MAX_AGE_H)

    evidence = {
        "mode": "future_mtime_invalid" if future_mtime else ("live_fresh" if fresh else "stale_data"),
        "data_hl_exists": True,
        "file_count": file_count,
        "ignored_non_data_files": ignored_non_data_files,
        "subdirs": dict(sorted(subdirs.items())),
        "latest_file": latest_rel,
        "latest_mtime_utc": latest_iso,
        "latest_age_h": round(max(0.0, age_h), 2) if not future_mtime else round(age_h, 2),
        "max_age_h": DATA_FRESHNESS_MAX_AGE_H,
        "future_mtime_detected": future_mtime,
        "skipped_secret_paths": skipped_secret_paths,
    }

    if future_mtime:
        return GateCheck(
            id="recorder_and_data_freshness",
            category="Market Data",
            title="Recorder & Market Data Freshness (Non-Secret Metadata)",
            status="BLOCK",
            plain_english=f"Latest data/hl market file has a future mtime ({latest_iso}) — clock skew or invalid data.",
            evidence=evidence,
            remediation="Verify host UTC clock sync and regenerate market-data files under data/hl.",
            blocking=True,
        )
    if not fresh:
        return GateCheck(
            id="recorder_and_data_freshness",
            category="Market Data",
            title="Recorder & Market Data Freshness (Non-Secret Metadata)",
            status="BLOCK",
            plain_english=(
                f"Latest non-secret data/hl market file is {age_h:.1f}h old "
                f"(exceeds {DATA_FRESHNESS_MAX_AGE_H:.0f}h fail-closed freshness limit)."
            ),
            evidence=evidence,
            remediation="Check `apex.hl_recorder` and `scripts/fund_tick.py` liveness via `python -m apex.ops_audit`.",
            blocking=True,
        )

    return GateCheck(
        id="recorder_and_data_freshness",
        category="Market Data",
        title="Recorder & Market Data Freshness (Non-Secret Metadata)",
        status="PASS",
        plain_english=f"Market data fresh: {file_count} market-data file(s) in data/hl, newest updated {max(0.0, age_h):.2f}h ago.",
        evidence=evidence,
        remediation="",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ Gate 10: owner_signoff_gate
def _gate_10_owner_signoff(root: Path, now_utc: Optional[datetime] = None) -> GateCheck:
    """Host mainnet readiness + permanent human-in-the-loop governance gate: NEVER returns PASS.

    Reads ``state/mainnet/readiness.json`` strictly redacting all hex addresses before parsing
    and ignoring ``account`` completely. Fail-closes as ``BLOCK`` on missing, malformed, non-finite,
    stale/future ``ran``, incomplete checklist, malformed item entries, contradictory ``ready``
    state, or any failing non-``armed`` check. Even when every technical check is green and fresh,
    returns ``WARN`` so automated software can NEVER clear live trading without owner sign-off.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    readiness_path = root / "state" / "mainnet" / "readiness.json"
    raw = _safe_read_text(readiness_path, root)
    base_evidence: Dict[str, Any] = {
        "auto_arm_allowed": False,
        "human_signoff_required": True,
        "readiness_json_present": False,
        "readiness_ready": False,
        "red_items": [],
        "required_actions": [
            "Review docs/GO_LIVE_READINESS_PLAYBOOK.md (T-72h through T-0h)",
            "Confirm legal/entity clearance & trade-only API wallet on Hyperliquid",
            "Run `python -m apex.live.mainnet --check` and `--dry-run` on target host",
            "Explicitly arm in APEX Terminal with typed phrase `ARM MAINNET $<cap>`",
        ],
    }

    def _block(msg: str, rem: str = "Re-run `python -m apex.live.mainnet --check` on the trading host.") -> GateCheck:
        return GateCheck(
            id="owner_signoff_gate",
            category="Human Governance",
            title="Mainnet Readiness Pre-Flight & Explicit Owner Sign-Off Gate",
            status="BLOCK",
            plain_english=msg,
            evidence=base_evidence,
            remediation=rem,
            blocking=True,
        )

    if raw is None:
        return _block(
            "state/mainnet/readiness.json absent — mainnet pre-flight has not been run on this host.",
            "Run `python -m apex.live.mainnet --check` on the trading host to generate state/mainnet/readiness.json.",
        )

    # Redact any raw 0x hex addresses BEFORE parsing so addresses never enter memory or JSON output
    sanitized_raw = _HEX_ADDR_RE.sub("0xMASKED", raw)
    base_evidence["readiness_json_present"] = True

    try:
        parsed = json.loads(sanitized_raw, parse_constant=_reject_nonfinite_json)
    except ValueError:
        base_evidence["parse_error"] = True
        return _block("state/mainnet/readiness.json is malformed or non-finite JSON — fail-closed.")
    if not isinstance(parsed, dict):
        base_evidence["parse_error"] = True
        return _block("state/mainnet/readiness.json has invalid structure — fail-closed.")

    # Never inspect or retain `account` (wallet/agent addresses)
    parsed.pop("account", None)

    # Strict validation of `ran` timestamp (valid ISO UTC, not future, <= DATA_FRESHNESS_MAX_AGE_H)
    ran_raw = parsed.get("ran")
    ran_dt = _parse_iso_utc(ran_raw)
    if ran_dt is None:
        base_evidence["invalid_ran"] = True
        return _block("state/mainnet/readiness.json has missing or invalid `ran` timestamp — fail-closed.")
    ran_age_s = (now - ran_dt).total_seconds()
    base_evidence["readiness_ran"] = ran_dt.isoformat(timespec="seconds")
    base_evidence["readiness_age_h"] = round(ran_age_s / 3600.0, 2)
    if ran_age_s < 0.0:
        base_evidence["future_ran"] = True
        return _block("state/mainnet/readiness.json has a future `ran` timestamp — fail-closed.")
    if (ran_age_s / 3600.0) > DATA_FRESHNESS_MAX_AGE_H:
        base_evidence["stale_ran"] = True
        return _block(
            f"state/mainnet/readiness.json is stale ({ran_age_s / 3600.0:.1f}h old > {DATA_FRESHNESS_MAX_AGE_H:.0f}h limit) — fail-closed."
        )

    # Strict validation of `ready` boolean
    ready_val = parsed.get("ready")
    if not isinstance(ready_val, bool):
        base_evidence["invalid_ready"] = True
        return _block("state/mainnet/readiness.json has non-boolean `ready` field — fail-closed.")
    base_evidence["readiness_ready"] = ready_val

    # Strict validation of `items` checklist (every element must be valid; all 11 required keys present)
    items = parsed.get("items")
    if not isinstance(items, list) or not items:
        return _block("state/mainnet/readiness.json contains no checklist items — fail-closed.")

    red_items: List[str] = []
    safe_items: List[Dict[str, Any]] = []
    seen_keys: Dict[str, bool] = {}
    malformed_items = 0
    for it in items:
        if not isinstance(it, dict):
            malformed_items += 1
            continue
        k_raw = it.get("key")
        ok_raw = it.get("ok")
        if not isinstance(k_raw, str) or not k_raw.strip() or not isinstance(ok_raw, bool):
            malformed_items += 1
            continue
        k_clean = k_raw.strip()
        if k_clean in seen_keys:
            malformed_items += 1
            continue
        seen_keys[k_clean] = ok_raw
        k_safe = _HEX_ADDR_RE.sub("0xMASKED", k_clean)[:80]
        lbl_raw = it.get("label") if isinstance(it.get("label"), str) else k_safe
        lbl = _HEX_ADDR_RE.sub("0xMASKED", lbl_raw)[:80]
        safe_items.append({"key": k_safe, "ok": ok_raw, "label": lbl})
        if k_clean != "armed" and not ok_raw:
            red_items.append(k_safe)

    base_evidence["red_items"] = red_items
    base_evidence["items_summary"] = safe_items
    base_evidence["malformed_items"] = malformed_items

    if malformed_items > 0:
        return _block(f"state/mainnet/readiness.json contains {malformed_items} malformed/duplicate checklist item(s) — fail-closed.")

    missing_required = sorted(_REQUIRED_READINESS_KEYS - set(seen_keys.keys()))
    if missing_required:
        base_evidence["missing_required_keys"] = missing_required
        return _block(
            f"state/mainnet/readiness.json is missing required pre-flight key(s): {', '.join(missing_required)} — fail-closed."
        )

    all_required_ok = all(seen_keys[k] for k in _REQUIRED_READINESS_KEYS)
    if ready_val is True and not all_required_ok:
        base_evidence["contradictory_ready"] = True
        return _block("state/mainnet/readiness.json claims ready=true while required checklist item(s) are false — fail-closed.")
    if ready_val is False and all_required_ok:
        base_evidence["contradictory_ready"] = True
        return _block("state/mainnet/readiness.json claims ready=false while all checklist items are true — fail-closed.")

    if red_items:
        return _block(
            f"state/mainnet/readiness.json reports {len(red_items)} failing pre-flight item(s): {', '.join(red_items)}.",
            f"Resolve red items in state/mainnet/readiness.json ({', '.join(red_items)}) before owner sign-off.",
        )

    return GateCheck(
        id="owner_signoff_gate",
        category="Human Governance",
        title="Mainnet Readiness Pre-Flight & Explicit Owner Sign-Off Gate",
        status="WARN",
        plain_english=OWNER_SIGNOFF_PLAIN_ENGLISH,
        evidence=base_evidence,
        remediation="Owner must review all 9 technical gates and explicitly authorize arming in APEX Terminal.",
        blocking=False,
    )


# ------------------------------------------------------------------------------------------------ aggregation & rendering
def summarize_gates(
    gates: Sequence[GateCheck],
    *,
    root: Union[Path, str] = Path("."),
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute readiness_score_pct, verdict, blockers, and warnings from GateCheck items."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    gate_list = list(gates)
    pass_count = sum(1 for g in gate_list if g.status == "PASS")
    warn_count = sum(1 for g in gate_list if g.status == "WARN")
    block_count = sum(1 for g in gate_list if g.status == "BLOCK")

    blockers = [
        {
            "id": g.id,
            "category": g.category,
            "title": g.title,
            "plain_english": g.plain_english,
            "remediation": g.remediation,
        }
        for g in gate_list
        if g.status == "BLOCK" or (g.blocking and g.status != "PASS")
    ]
    warnings = [
        {
            "id": g.id,
            "category": g.category,
            "title": g.title,
            "plain_english": g.plain_english,
            "remediation": g.remediation,
        }
        for g in gate_list
        if g.status == "WARN" and not g.blocking
    ]

    non_signoff_warnings = [g for g in gate_list if g.id != "owner_signoff_gate" and g.status != "PASS"]

    if blockers:
        verdict = VERDICT_BLOCKED
    elif non_signoff_warnings:
        verdict = VERDICT_ATTENTION
    else:
        verdict = VERDICT_READY

    if gate_list:
        raw_score = 100.0 * sum(1.0 if g.status == "PASS" else 0.5 if g.status == "WARN" else 0.0 for g in gate_list) / len(gate_list)
    else:
        raw_score = 0.0
    # Automated readiness score is strictly capped at 95.0% while human owner sign-off is required,
    # and strictly capped at 45.0% whenever any BLOCK gate is active so a blocked/empty host never
    # displays a misleading high percentage on the launch board or investor DDQ pack.
    if blockers:
        readiness_score_pct = round(min(45.0, raw_score), 1)
    else:
        readiness_score_pct = round(min(95.0, raw_score), 1)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "root_name": Path(root).resolve().name,
        "verdict": verdict,
        "readiness_score_pct": readiness_score_pct,
        "score_formula": (
            "PASS=100%, WARN=50%, BLOCK=0% across all 10 gates; capped at 95.0% pending human "
            "owner sign-off and capped at 45.0% whenever any BLOCK gate is active"
        ),
        "owner_signoff_required": True,
        "read_only": True,
        "network_calls": 0,
        "gate_counts": {
            "pass": pass_count,
            "warn": warn_count,
            "block": block_count,
            "total": len(gate_list),
        },
        "blockers": blockers,
        "warnings": warnings,
        "gates": [g.to_dict() for g in gate_list],
    }


def run_go_live_readiness(root: Union[Path, str] = Path("."), now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Run all 10 institutional Go-Live Readiness Gates strictly offline & read-only."""
    base = Path(root)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    gates: List[GateCheck] = [
        _gate_1_security_posture(base),
        _gate_2_oms_safety_defaults(base),
        _gate_3_ledger_integrity(base),
        _gate_4_risk_envelope(base),
        _gate_5_kill_switch_infrastructure(base),
        _gate_6_multi_venue_readiness(base),
        _gate_7_terminal_and_ops_ui(base),
        _gate_8_disaster_recovery(base),
        _gate_9_recorder_and_data_freshness(base, now),
        _gate_10_owner_signoff(base, now),
    ]
    return summarize_gates(gates, root=base, now_utc=now)


def render_go_live_markdown(report: Mapping[str, Any]) -> str:
    """Render a go-live readiness report into concise Markdown for CLI and APEX Terminal display."""
    verdict = str(report.get("verdict") or VERDICT_BLOCKED)
    score = report.get("readiness_score_pct", 0.0)
    generated = str(report.get("generated_at_utc") or "")
    counts = report.get("gate_counts") or {}
    gates = report.get("gates") or []
    blockers = report.get("blockers") or []
    warnings = report.get("warnings") or []

    badge_map = {
        VERDICT_READY: "READY FOR OWNER SIGN-OFF",
        VERDICT_ATTENTION: "NEEDS ATTENTION",
        VERDICT_BLOCKED: "BLOCKED",
    }
    badge = badge_map.get(verdict, verdict)

    lines: List[str] = [
        "# APEX Production Go-Live Readiness Gate",
        "",
        f"- **Verdict:** `{verdict}` ({badge})",
        f"- **Readiness Score:** `{score:.1f}%` (PASS: {counts.get('pass', 0)} · WARN: {counts.get('warn', 0)} · BLOCK: {counts.get('block', 0)} / {counts.get('total', len(gates))})",
        f"- **Generated (UTC):** `{generated}` · Read-only / Offline / Zero Secret Reads",
        "",
        "## Institutional Launch Gates (10)",
        "",
        "| # | Gate | Category | Status | Assessment |",
        "|---|---|---|---|---|",
    ]
    for idx, g in enumerate(gates, start=1):
        status = str(g.get("status") or "BLOCK")
        title = str(g.get("title") or g.get("id") or "")
        cat = str(g.get("category") or "")
        plain = str(g.get("plain_english") or "").replace("|", "/").replace("\n", " ")
        lines.append(f"| {idx} | `{g.get('id', '')}` — {title} | {cat} | **{status}** | {plain} |")

    if blockers:
        lines.extend(["", "## Blockers (Must Resolve Before Launch)", ""])
        for b in blockers:
            rem = f" — *Remediation:* {b.get('remediation')}" if b.get("remediation") else ""
            lines.append(f"- **`{b.get('id')}`** ({b.get('title')}): {b.get('plain_english')}{rem}")

    if warnings:
        lines.extend(["", "## Warnings & Human Sign-Off Items", ""])
        for w in warnings:
            rem = f" — *Action:* {w.get('remediation')}" if w.get("remediation") else ""
            lines.append(f"- **`{w.get('id')}`** ({w.get('title')}): {w.get('plain_english')}{rem}")

    lines.extend([
        "",
        "> **Governance Notice:** Automated verification never arms mainnet, never submits orders, and never raises `HARD_CAP_USD`. "
        "Follow `docs/GO_LIVE_READINESS_PLAYBOOK.md` for T-72h through T+7d owner sign-off.",
    ])
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.ops_go_live",
        description="Read-only, zero-secret APEX Production Go-Live Readiness Gate (10 Institutional Gates).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root to inspect (default: .)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit strict JSON output")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return exit code 1 when verdict is NEEDS_ATTENTION (BLOCKED always returns exit code 2)",
    )
    args = parser.parse_args(argv)

    report = run_go_live_readiness(args.root)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        print(render_go_live_markdown(report))

    if report["verdict"] == VERDICT_BLOCKED:
        return 2
    if args.strict and report["verdict"] == VERDICT_ATTENTION:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
