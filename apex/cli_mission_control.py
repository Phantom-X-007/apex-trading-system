"""APEX Unified CLI Mission Control & Daily Executive Board Packet Generator.

Aggregates read-only desk telemetry across security posture, go-live readiness / owner preflight,
multi-venue CCXT & Intafaced adapter coverage, installed strategy engines & trial registry, and
unified APEX Terminal web assets into a single deterministic JSON snapshot and printable Markdown
executive board packet.

Hard safety invariants (per ``docs/GROUND_TRUTH.md`` §0, §4, §6):
- Pure Python standard library + safe optional imports of read-only APEX modules.
- Strictly read-only: never writes files, state, ledgers, configs, or runtime flags.
- Strictly offline: zero network calls, zero sockets, zero exchange HTTP requests.
- Zero secret reads: refuses to open ``.env*``, ``state/app/token*``, ``state/app/viewers.json``,
  ``state/app/remote.json``, ``state/app/alerts.json``, ``state/*/run.ps1``, ``*.key``, ``*.pem``,
  or ``server_key.json``. Never surfaces wallet addresses or private credentials.
- Human-approval invariant: never arms live trading or raises pilot risk caps.

Usage:
    python -m apex.cli_mission_control [--root .] [--mode {all,preflight,security,venues,strategies,terminal}]
                                       [--json | --markdown]
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import json
import math
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

SCHEMA_VERSION = 1

VALID_MODES: Tuple[str, ...] = (
    "all",
    "preflight",
    "security",
    "venues",
    "strategies",
    "terminal",
)

ALL_SECTIONS: Tuple[str, ...] = (
    "security",
    "go_live",
    "venues",
    "strategies",
    "terminal",
)

MODE_TO_SECTIONS: Dict[str, Tuple[str, ...]] = {
    "all": ALL_SECTIONS,
    "preflight": ("go_live",),
    "security": ("security",),
    "venues": ("venues",),
    "strategies": ("strategies",),
    "terminal": ("terminal",),
}

STATUS_GREEN = "GREEN"
STATUS_AMBER = "AMBER"
STATUS_RED = "RED"
STATUS_SKIPPED = "SKIPPED"

# Documented pilot envelope defaults (apex/live/mainnet.py; docs/GROUND_TRUTH.md §4)
DEFAULT_PILOT_HARD_CAP_USD = 5_000.0
DEFAULT_PILOT_MAX_GROSS = 2.0
DEFAULT_PILOT_MAX_COIN = 0.05
DEFAULT_PILOT_MARGIN_MAX = 0.80

# Allowlist of strictly non-secret operational fields permitted when reading state/mainnet/config.json.
# Addresses, agent_address, URLs, and arbitrary credentials are intentionally excluded.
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

# Paths that Mission Control must NEVER open or read under any circumstance.
FORBIDDEN_FILE_NAMES = frozenset({
    "token",
    "viewers.json",
    "remote.json",
    "alerts.json",
    "run.ps1",
    "mainnet.env",
    "testnet.env",
    "server_key.json",
})

FORBIDDEN_SUFFIXES = frozenset({
    ".env",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".der",
})

# Canonical unified APEX Terminal assets (filename, candidate relative paths in priority order, tier).
TERMINAL_ASSETS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("index.html", ("apex/app/static/v2/index.html",), "core"),
    ("app.js", ("apex/app/static/v2/app.js",), "core"),
    ("chart.js", ("apex/app/static/v2/chart.js",), "core"),
    ("depth.js", ("apex/app/static/v2/depth.js",), "core"),
    ("pro_widgets.js", ("apex/app/static/v2/pro_widgets.js",), "core"),
    ("cockpit_viz.js", ("apex/app/static/v2/cockpit_viz.js",), "extension"),
    ("sim_studio.js", ("apex/app/static/v2/sim_studio.js",), "extension"),
    ("ticker_tape.js", ("apex/app/static/v2/ticker_tape.js",), "extension"),
    ("wow_skin.css", ("apex/app/static/v2/wow_skin.css",), "extension"),
    ("sw.js", ("apex/app/static/sw.js", "apex/app/static/v2/sw.js"), "core"),
)

# --------------------------------------------------------------------------- scrubbing & JSON safety
_RE_HEX64 = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_RE_ADDR40 = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_RE_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_RE_PEM_BLOCK = re.compile(
    r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----[\s\S]*?-----END\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"
)
_RE_PEM_LINE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----")
_RE_SK_TOKEN = re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}(?![A-Za-z0-9_-])")
_RE_GH_PAT = re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}(?![A-Za-z0-9])")
_RE_AWS_KEY = re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")
_RE_KV_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|secret(?:[_-]?key)?|password|passwd|private[_-]?key|passphrase|"
    r"hl_mainnet_agent_key|hl_testnet_key|apex_token)\s*([:=])\s*(['\"]?)([^\s,'\";\)]+)\3"
)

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


def is_forbidden_secret_path(path: Path) -> bool:
    """Return True if ``path`` matches any secret/credential file that must never be opened."""
    name = path.name.lower()
    if name in FORBIDDEN_FILE_NAMES:
        return True
    if name.startswith(".env") or name.startswith("token"):
        return True
    if name.endswith(".env") or ".env." in name:
        return True
    if path.suffix.lower() in FORBIDDEN_SUFFIXES:
        return True
    return False


def scrub_sensitive_text(text: str) -> str:
    """Redact any 0x addresses, 64-hex keys, PEM blocks, Bearer/API tokens, or secret literals."""
    if not text:
        return ""
    s = str(text)
    s = _RE_PEM_BLOCK.sub("[REDACTED_PEM]", s)
    s = _RE_PEM_LINE.sub("[REDACTED_PEM]", s)
    s = _RE_HEX64.sub("[REDACTED_KEY]", s)
    s = _RE_ADDR40.sub("[REDACTED_ADDR]", s)
    s = _RE_BEARER.sub("Bearer [REDACTED]", s)
    s = _RE_SK_TOKEN.sub("[REDACTED_SECRET]", s)
    s = _RE_GH_PAT.sub("[REDACTED_SECRET]", s)
    s = _RE_AWS_KEY.sub("[REDACTED_SECRET]", s)
    s = _RE_KV_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)
    return s


def _to_json_safe(obj: Any) -> Any:
    """Convert nested structures into deterministic, secret-scrubbed, NaN-free JSON primitives."""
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
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_DICT_KEYS:
                continue
            cleaned[scrub_sensitive_text(ks)] = _to_json_safe(v)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(item) for item in obj]
    if isinstance(obj, (set, frozenset)):
        items = [_to_json_safe(item) for item in obj]
        return sorted(items, key=lambda x: str(x))
    return scrub_sensitive_text(str(obj))


def _safe_import(module_name: str) -> Tuple[Optional[Any], Optional[str]]:
    """Safely import an optional APEX module without ever raising."""
    try:
        return importlib.import_module(module_name), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:140]}"


def _safe_read_json_allowlist(path: Path, allowed_keys: frozenset[str]) -> Dict[str, Any]:
    """Read a JSON dict file keeping ONLY keys in ``allowed_keys``; refuses forbidden secret paths."""
    if is_forbidden_secret_path(path) or not path.is_file() or path.is_symlink():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in sorted(allowed_keys) if k in raw}


def _utc_now(now_utc: Optional[datetime] = None) -> datetime:
    dt = now_utc or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --------------------------------------------------------------------------- 1. security collector
def _collect_security(root: Path) -> Dict[str, Any]:
    """Run ``apex.security_audit.run_audit(root)`` strictly offline and read-only."""
    mod, err = _safe_import("apex.security_audit")
    if mod is None or not hasattr(mod, "run_audit"):
        return {
            "collected": True,
            "available": False,
            "status": STATUS_AMBER,
            "ok": False,
            "critical_count": 0,
            "total_violations": 0,
            "counts": {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
            "checks": {},
            "total_files_scanned": 0,
            "findings_preview": [],
            "error": err or "apex.security_audit.run_audit unavailable",
        }

    try:
        report = mod.run_audit(root)
    except Exception as exc:
        return {
            "collected": True,
            "available": True,
            "status": STATUS_RED,
            "ok": False,
            "critical_count": 1,
            "total_violations": 1,
            "counts": {"CRITICAL": 1, "HIGH": 0, "MEDIUM": 0, "LOW": 0},
            "checks": {},
            "total_files_scanned": 0,
            "findings_preview": [],
            "error": f"{type(exc).__name__}: {str(exc)[:160]}",
        }

    raw_counts = report.get("counts") if isinstance(report, Mapping) else {}
    counts = {
        "CRITICAL": int((raw_counts or {}).get("CRITICAL", 0)),
        "HIGH": int((raw_counts or {}).get("HIGH", 0)),
        "MEDIUM": int((raw_counts or {}).get("MEDIUM", 0)),
        "LOW": int((raw_counts or {}).get("LOW", 0)),
    }
    raw_findings = report.get("findings") if isinstance(report, Mapping) else []
    findings_list = list(raw_findings) if isinstance(raw_findings, Sequence) else []
    raw_checks = report.get("checks") if isinstance(report, Mapping) else {}

    checks_out: Dict[str, Dict[str, Any]] = {}
    total_scanned = 0
    if isinstance(raw_checks, Mapping):
        for name, info in sorted(raw_checks.items()):
            if not isinstance(info, Mapping):
                continue
            scanned = int(info.get("files_scanned", 0))
            total_scanned += scanned
            checks_out[str(name)] = {
                "passed": bool(info.get("passed", False)),
                "files_scanned": scanned,
                "violations": int(info.get("violations", 0)),
            }

    # Intentionally omit raw source snippets so a hardcoded-secret finding can never echo secrets.
    findings_preview: List[Dict[str, Any]] = []
    for item in findings_list[:20]:
        if not isinstance(item, Mapping):
            continue
        findings_preview.append({
            "check_id": str(item.get("check_id") or ""),
            "severity": str(item.get("severity") or "UNKNOWN"),
            "file": str(item.get("file") or ""),
            "line": int(item.get("line") or 0),
            "message": scrub_sensitive_text(str(item.get("message") or "")),
        })

    ok = bool(report.get("ok", False)) and counts["CRITICAL"] == 0
    total_violations = len(findings_list)
    if not ok or counts["CRITICAL"] > 0:
        status = STATUS_RED
    elif total_violations > 0:
        status = STATUS_AMBER
    else:
        status = STATUS_GREEN

    return {
        "collected": True,
        "available": True,
        "status": status,
        "ok": ok,
        "critical_count": counts["CRITICAL"],
        "total_violations": total_violations,
        "counts": counts,
        "checks": checks_out,
        "total_files_scanned": total_scanned,
        "findings_preview": findings_preview,
    }


# --------------------------------------------------------------------------- 2. go-live / preflight collector
def _inspect_ledger_readonly(root: Path, today: date) -> Dict[str, Any]:
    """Read-only inspection of ``state/ledger/ledger.jsonl`` mirroring ``scripts/owner_preflight.py``."""
    a5_end = today + timedelta(weeks=26)
    ledger_dir = root / "state" / "ledger"
    ledger_file = ledger_dir / "ledger.jsonl"
    fills_flag = ledger_dir / "fills.json"
    fills_legacy = ledger_dir / "FILLS_ON"

    info: Dict[str, Any] = {
        "exists": ledger_file.is_file() and not ledger_file.is_symlink(),
        "lines": 0,
        "registered_books": [],
        "pilot_registered": False,
        "fills_on": fills_flag.exists() or fills_legacy.exists(),
        "last_ts": None,
        "last_hash_prefix": None,
        "if_started_today_a5_end": a5_end.isoformat(),
    }
    if not info["exists"]:
        return info

    books: List[str] = []
    last_ts: Optional[str] = None
    last_hash: Optional[str] = None
    count = 0
    try:
        text = ledger_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info

    for raw in text.splitlines():
        if not raw.strip():
            continue
        count += 1
        last_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts_val = row.get("t") or row.get("ts") or row.get("at")
        if ts_val is not None:
            last_ts = scrub_sensitive_text(str(ts_val))
        reg_books = (row.get("registry") or {}).get("books") if isinstance(row.get("registry"), dict) else None
        if isinstance(reg_books, dict):
            for b in sorted(reg_books):
                sb = scrub_sensitive_text(str(b)).strip()
                if sb and sb not in books:
                    books.append(sb)
        if row.get("kind") in ("register", "registry") or row.get("type") == "register":
            ch = row.get("change") if isinstance(row.get("change"), dict) else None
            if ch and isinstance(ch.get("add_books"), dict):
                for b in sorted(ch["add_books"]):
                    sb = scrub_sensitive_text(str(b)).strip()
                    if sb and sb not in books:
                        books.append(sb)
            b = scrub_sensitive_text(str(row.get("book") or row.get("name") or "")).strip()
            if b and b not in books:
                books.append(b)
        elif row.get("book"):
            b = scrub_sensitive_text(str(row["book"])).strip()
            if b and b not in books:
                books.append(b)

    info["lines"] = count
    info["registered_books"] = books
    info["pilot_registered"] = any("pilot" in b or b == "stack_core" for b in books)
    info["last_ts"] = last_ts
    info["last_hash_prefix"] = str(last_hash)[:12] if last_hash else None
    return info


def _inspect_switches_readonly(root: Path) -> Dict[str, Any]:
    """Read-only audit of live safety switches & paper forward twins (zero secrets)."""
    mainnet_dir = root / "state" / "mainnet"
    ideas_dir = root / "state" / "fund" / "paper_ideas"

    a2_mod, _ = _safe_import("apex.app.apex2_data")
    if a2_mod is not None and hasattr(a2_mod, "oms_switches"):
        try:
            sw = a2_mod.oms_switches(mainnet_dir=mainnet_dir, ideas_dir=ideas_dir)
            if isinstance(sw, Mapping):
                switches_list = sw.get("switches") if isinstance(sw.get("switches"), Sequence) else []
                on_names = sorted(
                    str(item.get("name"))
                    for item in switches_list
                    if isinstance(item, Mapping) and item.get("on") is True
                )
                paper_ideas = sw.get("paper_ideas") if isinstance(sw.get("paper_ideas"), Mapping) else {}
                return {
                    "source": "apex.app.apex2_data.oms_switches",
                    "on_count": int(sw.get("on_count", len(on_names))),
                    "total_count": int(sw.get("total_count", len(switches_list))),
                    "switches_on": on_names,
                    "paper_ideas": {str(k): bool(v) for k, v in sorted(paper_ideas.items())},
                }
        except Exception:
            pass

    # Pure-stdlib fallback if optional apex modules are unavailable.
    cfg = _safe_read_json_allowlist(mainnet_dir / "config.json", MAINNET_CONFIG_SAFE_KEYS)
    mainnet_switches = ("info_retry", "flatten_keeps_stops", "exch_stop_trail", "arm_signed")
    on_names = sorted(name for name in mainnet_switches if cfg.get(name) is True)
    return {
        "source": "stdlib_fallback",
        "on_count": len(on_names),
        "total_count": len(mainnet_switches),
        "switches_on": on_names,
        "paper_ideas": {},
    }


def _inspect_pilot_envelope(root: Path) -> Dict[str, Any]:
    """Read documented pilot limits and safe mainnet kill-flag presence (existence booleans only)."""
    mn_mod, _ = _safe_import("apex.live.mainnet")
    hard_cap = float(getattr(mn_mod, "HARD_CAP_USD", DEFAULT_PILOT_HARD_CAP_USD)) if mn_mod else DEFAULT_PILOT_HARD_CAP_USD
    max_gross = float(getattr(mn_mod, "MAX_GROSS", DEFAULT_PILOT_MAX_GROSS)) if mn_mod else DEFAULT_PILOT_MAX_GROSS
    max_coin = float(getattr(mn_mod, "MAX_COIN", DEFAULT_PILOT_MAX_COIN)) if mn_mod else DEFAULT_PILOT_MAX_COIN
    margin_max = float(getattr(mn_mod, "MARGIN_MAX", DEFAULT_PILOT_MARGIN_MAX)) if mn_mod else DEFAULT_PILOT_MARGIN_MAX

    mainnet_dir = root / "state" / "mainnet"
    safe_cfg = _safe_read_json_allowlist(mainnet_dir / "config.json", MAINNET_CONFIG_SAFE_KEYS)
    halt_active = (mainnet_dir / "HALT").exists()
    flatten_active = (mainnet_dir / "FLATTEN").exists()
    return {
        "hard_cap_usd": hard_cap,
        "max_gross": max_gross,
        "max_coin": max_coin,
        "margin_max": margin_max,
        "config_cap_usd": safe_cfg.get("cap_usd"),
        "exch_stops_configured": safe_cfg.get("exch_stops") is True,
        "mainnet_halt_active": halt_active,
        "mainnet_flatten_active": flatten_active,
    }


def _collect_go_live(root: Path, now: datetime) -> Dict[str, Any]:
    """Run ``apex.ops_go_live.run_go_live_readiness(root)`` if available, else owner_preflight summary."""
    ledger_info = _inspect_ledger_readonly(root, today=now.date())
    switches_info = _inspect_switches_readonly(root)
    pilot_info = _inspect_pilot_envelope(root)

    go_live_mod, _ = _safe_import("apex.ops_go_live")
    if go_live_mod is not None and callable(getattr(go_live_mod, "run_go_live_readiness", None)):
        try:
            report = go_live_mod.run_go_live_readiness(root)
        except Exception as exc:
            return {
                "collected": True,
                "source": "apex.ops_go_live",
                "ops_go_live_available": True,
                "status": STATUS_RED,
                "verdict": "ERROR",
                "readiness_score_pct": 0.0,
                "gate_counts": {"pass": 0, "warn": 0, "block": 1, "total": 0},
                "blockers": [{"id": "ops_go_live_error", "title": "Go-Live Readiness Error", "plain_english": scrub_sensitive_text(str(exc)[:160])}],
                "warnings": [],
                "gates": [],
                "ledger": ledger_info,
                "switches": switches_info,
                "pilot_envelope": pilot_info,
                "pilot_registered": bool(ledger_info["pilot_registered"]),
                "owner_signoff_required": True,
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            }

        verdict = str(report.get("verdict") or "NEEDS_ATTENTION")
        raw_score = report.get("readiness_score_pct", 0.0)
        try:
            score_pct = float(raw_score)
            if not math.isfinite(score_pct):
                score_pct = 0.0
        except (TypeError, ValueError):
            score_pct = 0.0

        raw_counts = report.get("gate_counts") if isinstance(report.get("gate_counts"), Mapping) else {}
        gate_counts = {
            "pass": int(raw_counts.get("pass", 0)),
            "warn": int(raw_counts.get("warn", 0)),
            "block": int(raw_counts.get("block", 0)),
            "total": int(raw_counts.get("total", len(report.get("gates") or []))),
        }

        blockers = [
            {
                "id": str(b.get("id") or ""),
                "title": scrub_sensitive_text(str(b.get("title") or "")),
                "plain_english": scrub_sensitive_text(str(b.get("plain_english") or "")),
                "remediation": scrub_sensitive_text(str(b.get("remediation") or "")),
            }
            for b in (report.get("blockers") or [])
            if isinstance(b, Mapping)
        ]
        warnings = [
            {
                "id": str(w.get("id") or ""),
                "title": scrub_sensitive_text(str(w.get("title") or "")),
                "plain_english": scrub_sensitive_text(str(w.get("plain_english") or "")),
                "remediation": scrub_sensitive_text(str(w.get("remediation") or "")),
            }
            for w in (report.get("warnings") or [])
            if isinstance(w, Mapping)
        ]
        gates = [
            {
                "id": str(g.get("id") or ""),
                "category": str(g.get("category") or ""),
                "title": scrub_sensitive_text(str(g.get("title") or "")),
                "status": str(g.get("status") or ""),
                "plain_english": scrub_sensitive_text(str(g.get("plain_english") or "")),
            }
            for g in (report.get("gates") or [])
            if isinstance(g, Mapping)
        ]

        if verdict == "BLOCKED" or gate_counts["block"] > 0 or blockers or pilot_info["mainnet_halt_active"] or pilot_info["mainnet_flatten_active"]:
            status = STATUS_RED
        elif verdict == "READY_FOR_OWNER_SIGNOFF":
            status = STATUS_GREEN
        else:
            status = STATUS_AMBER

        return {
            "collected": True,
            "source": "apex.ops_go_live",
            "ops_go_live_available": True,
            "status": status,
            "verdict": verdict,
            "readiness_score_pct": round(score_pct, 1),
            "gate_counts": gate_counts,
            "blockers": blockers,
            "warnings": warnings,
            "gates": gates,
            "ledger": ledger_info,
            "switches": switches_info,
            "pilot_envelope": pilot_info,
            "pilot_registered": bool(ledger_info["pilot_registered"]),
            "owner_signoff_required": True,
        }

    # Fallback path: owner_preflight summary (ledger + switches + pilot registration)
    blockers_fb: List[Dict[str, str]] = []
    warnings_fb: List[Dict[str, str]] = []

    if pilot_info["mainnet_halt_active"]:
        blockers_fb.append({
            "id": "mainnet_halt_flag",
            "title": "Mainnet HALT Flag Active",
            "plain_english": "state/mainnet/HALT is present; new mainnet openings are halted.",
            "remediation": "Inspect incident logs and confirm resolution before clearing HALT.",
        })
    if pilot_info["mainnet_flatten_active"]:
        blockers_fb.append({
            "id": "mainnet_flatten_flag",
            "title": "Mainnet FLATTEN Flag Active",
            "plain_english": "state/mainnet/FLATTEN is present; desk is in emergency flatten posture.",
            "remediation": "Confirm flat exchange positions and post-mortem review before clearing FLATTEN.",
        })

    if not ledger_info["exists"]:
        warnings_fb.append({
            "id": "ledger_missing",
            "title": "Forward Ledger Not Present",
            "plain_english": "state/ledger/ledger.jsonl is absent in this checkout (expected in clean CI dirs).",
            "remediation": "Register pilot book and run `python -m apex.fund.ledger fills-on` on the live/paper host.",
        })
    elif not ledger_info["pilot_registered"]:
        warnings_fb.append({
            "id": "pilot_unregistered",
            "title": "Pilot Book Not Yet Registered",
            "plain_english": "Forward ledger exists but no pilot/stack_core book registration entry was detected.",
            "remediation": "Register pilot book (3x carry, 2x gross, 5% coin cap) in the forward ledger.",
        })

    if not ledger_info["fills_on"]:
        warnings_fb.append({
            "id": "fills_chaining_off",
            "title": "Forward Fills Chaining Off",
            "plain_english": "Forward fills chaining is not enabled (`state/ledger/fills.json` absent).",
            "remediation": "Run `python -m apex.fund.ledger fills-on` when ready to start the 26-week A5 clock.",
        })

    if blockers_fb:
        status = STATUS_RED
        verdict = "BLOCKED"
    elif ledger_info["pilot_registered"] and ledger_info["fills_on"]:
        status = STATUS_GREEN
        verdict = "READY_FOR_OWNER_SIGNOFF"
    else:
        status = STATUS_AMBER
        verdict = "NEEDS_ATTENTION"

    return {
        "collected": True,
        "source": "owner_preflight_fallback",
        "ops_go_live_available": False,
        "status": status,
        "verdict": verdict,
        "readiness_score_pct": None,
        "gate_counts": None,
        "blockers": blockers_fb,
        "warnings": warnings_fb,
        "gates": [],
        "ledger": ledger_info,
        "switches": switches_info,
        "pilot_envelope": pilot_info,
        "pilot_registered": bool(ledger_info["pilot_registered"]),
        "owner_signoff_required": True,
    }


# --------------------------------------------------------------------------- 3. venues collector
def _collect_venues(root: Path) -> Dict[str, Any]:
    """Inspect CCXT 100+ venue universe, ``apex/venue_profiles.py``, and ``apex/desk/intafaced_adapter.py``."""
    # 3a. CCXT offline discovery (zero network calls)
    ccxt_info: Dict[str, Any] = {
        "available": False,
        "total_venues": 0,
        "by_tier": {"1": 0, "2": 0, "3": 0},
        "by_vertical": {"spot": 0, "perp": 0, "future": 0, "option": 0, "dex": 0},
        "active_vertical_count": 0,
        "funding_venues": 0,
        "l2_book_venues": 0,
        "ws_venues": 0,
        "dex_venues": 0,
        "apex_profiled": [],
        "apex_verified_any": [],
    }
    ccxt_mod, ccxt_err = _safe_import("apex.desk.ccxt_universe")
    if ccxt_mod is not None and hasattr(ccxt_mod, "discover_ccxt_venues") and hasattr(ccxt_mod, "summarize_universe"):
        try:
            discovered = ccxt_mod.discover_ccxt_venues()
            summary = ccxt_mod.summarize_universe(discovered)
            raw_tier = summary.get("by_tier") or {}
            by_tier = {str(k): int(v) for k, v in sorted(raw_tier.items(), key=lambda kv: str(kv[0]))}
            raw_vert = summary.get("by_vertical") or {}
            by_vertical = {
                vert: int(raw_vert.get(vert, 0))
                for vert in ("spot", "perp", "future", "option", "dex")
            }
            ccxt_info = {
                "available": True,
                "total_venues": int(summary.get("total_venues", len(discovered))),
                "by_tier": by_tier,
                "by_vertical": by_vertical,
                "active_vertical_count": sum(1 for c in by_vertical.values() if c > 0),
                "funding_venues": int(summary.get("funding_venues", 0)),
                "l2_book_venues": int(summary.get("l2_book_venues", 0)),
                "ws_venues": int(summary.get("ws_venues", 0)),
                "dex_venues": int(summary.get("dex_venues", 0)),
                "apex_profiled": sorted(str(x) for x in (summary.get("apex_profiled") or [])),
                "apex_verified_any": sorted(str(x) for x in (summary.get("apex_verified_any") or [])),
            }
        except Exception as exc:
            ccxt_info["error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
    elif ccxt_err:
        ccxt_info["error"] = ccxt_err

    # 3b. apex/venue_profiles.py readiness
    vp_file = root / "apex" / "venue_profiles.py"
    vp_file_present = vp_file.is_file() and not vp_file.is_symlink()
    vp_mod, vp_err = _safe_import("apex.venue_profiles")
    profiles_list: List[Dict[str, Any]] = []
    live_paths: List[str] = []
    if vp_mod is not None and isinstance(getattr(vp_mod, "PROFILES", None), Mapping):
        for name, prof in sorted(vp_mod.PROFILES.items()):
            order_path = str(getattr(prof, "order_path", "none"))
            if order_path == "live":
                live_paths.append(str(name))
            verified_map = getattr(prof, "verified", None)
            profiles_list.append({
                "name": str(name),
                "label": str(getattr(prof, "label", name)),
                "kinds": list(getattr(prof, "kinds", ())),
                "carry": str(getattr(prof, "carry", "none")),
                "interval_h": getattr(prof, "interval_h", None),
                "order_path": order_path,
                "verified_fields_count": len(verified_map) if isinstance(verified_map, Mapping) else 0,
            })

    vp_info: Dict[str, Any] = {
        "file_present": vp_file_present,
        "importable": vp_mod is not None,
        "profile_count": len(profiles_list),
        "live_order_paths": sorted(live_paths),
        "non_live_count": len(profiles_list) - len(live_paths),
        "profiles": profiles_list,
    }
    if vp_err:
        vp_info["error"] = vp_err

    # 3c. apex/desk/intafaced_adapter.py readiness
    ifx_file = root / "apex" / "desk" / "intafaced_adapter.py"
    ifx_file_present = ifx_file.is_file() and not ifx_file.is_symlink()
    ifx_mod, ifx_err = _safe_import("apex.desk.intafaced_adapter")
    ifx_symbols = {
        "IntafacedVenueAdapter": hasattr(ifx_mod, "IntafacedVenueAdapter") if ifx_mod else False,
        "IntafacedHouseMM": hasattr(ifx_mod, "IntafacedHouseMM") if ifx_mod else False,
        "FakeIntafacedExchange": hasattr(ifx_mod, "FakeIntafacedExchange") if ifx_mod else False,
        "IntafacedSentJournal": hasattr(ifx_mod, "IntafacedSentJournal") if ifx_mod else False,
    }
    ifx_ready = ifx_file_present and ifx_mod is not None and all(ifx_symbols.values())
    ifx_info: Dict[str, Any] = {
        "file_present": ifx_file_present,
        "importable": ifx_mod is not None,
        "ready": ifx_ready,
        "venue_name": str(getattr(ifx_mod, "INTAFACED_VENUE_NAME", "intafaced")) if ifx_mod else "intafaced",
        "cloid_prefix": str(getattr(ifx_mod, "INTAFACED_CLOID_PREFIX", "ifx-")) if ifx_mod else "ifx-",
        "default_mode": "paper",
        "components": ifx_symbols,
        "boundary": "Decoupled MultiVenueAdapter spine (zero external repo imports)",
    }
    if ifx_err:
        ifx_info["error"] = ifx_err

    # Overall venues status
    if (
        ccxt_info["available"]
        and ccxt_info["total_venues"] >= 100
        and ccxt_info["active_vertical_count"] == 5
        and vp_file_present
        and vp_info["profile_count"] > 0
        and ifx_ready
    ):
        status = STATUS_GREEN
    elif ccxt_info["available"] or vp_info["profile_count"] > 0 or ifx_info["importable"]:
        status = STATUS_AMBER
    else:
        status = STATUS_RED

    return {
        "collected": True,
        "status": status,
        "ccxt": ccxt_info,
        "venue_profiles": vp_info,
        "intafaced_adapter": ifx_info,
    }


# --------------------------------------------------------------------------- 4. strategies collector
def _first_docstring_line(path: Path) -> str:
    """Safely extract the first docstring line of a Python file via AST without executing it."""
    if is_forbidden_secret_path(path) or not path.is_file() or path.is_symlink():
        return ""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=path.name)
        doc = ast.get_docstring(tree) or ""
        first = doc.strip().splitlines()[0].strip() if doc.strip() else ""
        return scrub_sensitive_text(first[:140])
    except Exception:
        return ""


def _read_registry_trials_from_file(trials_path: Path) -> Optional[int]:
    """Statically parse ``REGISTRY_TRIALS = <int>`` from ``apex/trials.py`` via AST."""
    if not trials_path.is_file() or trials_path.is_symlink():
        return None
    try:
        tree = ast.parse(trials_path.read_text(encoding="utf-8", errors="replace"), filename=trials_path.name)
    except Exception:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "REGISTRY_TRIALS":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int) and not isinstance(node.value.value, bool):
                        return int(node.value.value)
    return None


def _collect_strategies(root: Path) -> Dict[str, Any]:
    """Inventory strategy engines under ``apex/strategies/``, orchestrator readiness, and ``REGISTRY_TRIALS``."""
    strat_dir = root / "apex" / "strategies"
    engines: List[Dict[str, Any]] = []
    runners: List[Dict[str, Any]] = []

    if strat_dir.is_dir():
        for p in sorted(strat_dir.glob("*.py")):
            if not p.is_file() or p.is_symlink() or p.name.startswith("_"):
                continue
            entry = {
                "name": p.stem,
                "path": f"apex/strategies/{p.name}",
                "summary": _first_docstring_line(p),
            }
            if p.stem.startswith("run_"):
                runners.append(entry)
            else:
                engines.append(entry)

    orch_file = root / "apex" / "fund" / "strategy_stack_orchestrator.py"
    orch_present = orch_file.is_file() and not orch_file.is_symlink()
    orch_mod, orch_err = _safe_import("apex.fund.strategy_stack_orchestrator")
    orch_info: Dict[str, Any] = {
        "file_present": orch_present,
        "importable": orch_mod is not None,
        "sleeve_count": 0,
        "live_authorized_default_count": 0,
        "sleeves": [],
    }
    if orch_mod is not None:
        catalog = getattr(orch_mod, "DEFAULT_APEX_STACK_CATALOG", None)
        if isinstance(catalog, Mapping):
            sleeve_ids = sorted(str(k) for k in catalog.keys())
            live_defaults = 0
            for spec in catalog.values():
                st = getattr(spec, "state", None) or getattr(spec, "default_state", None)
                if str(st).endswith("LIVE_AUTHORIZED"):
                    live_defaults += 1
            orch_info["sleeve_count"] = len(sleeve_ids)
            orch_info["live_authorized_default_count"] = live_defaults
            orch_info["sleeves"] = sleeve_ids
    elif not orch_present:
        orch_info["note"] = "Optional apex/fund/strategy_stack_orchestrator.py not present in this checkout"
    elif orch_err:
        orch_info["error"] = orch_err

    # Registered trial count: prefer root's apex/trials.py statically, fallback to installed apex.trials
    trials_val = _read_registry_trials_from_file(root / "apex" / "trials.py")
    trials_source = "root:apex/trials.py" if trials_val is not None else "unavailable"
    if trials_val is None:
        trials_mod, _ = _safe_import("apex.trials")
        if trials_mod is not None and isinstance(getattr(trials_mod, "REGISTRY_TRIALS", None), int):
            trials_val = int(trials_mod.REGISTRY_TRIALS)
            trials_source = "installed:apex.trials"

    total_modules = len(engines) + len(runners)
    if orch_info["live_authorized_default_count"] > 0:
        status = STATUS_RED
    elif len(engines) > 0 and trials_val is not None and trials_val > 0:
        status = STATUS_GREEN
    else:
        status = STATUS_AMBER

    return {
        "collected": True,
        "status": status,
        "strategies_dir_present": strat_dir.is_dir(),
        "engine_count": len(engines),
        "runner_count": len(runners),
        "total_modules": total_modules,
        "engines": engines,
        "runners": runners,
        "orchestrator": orch_info,
        "registry_trials": trials_val,
        "registry_trials_source": trials_source,
    }


# --------------------------------------------------------------------------- 5. terminal assets collector
def _collect_terminal(root: Path) -> Dict[str, Any]:
    """Verify unified APEX Terminal static web assets strictly read-only."""
    assets_out: List[Dict[str, Any]] = []
    present_assets: List[str] = []
    missing_assets: List[str] = []
    core_present = 0
    core_total = 0
    ext_present = 0
    ext_total = 0
    total_bytes = 0

    for name, candidates, tier in TERMINAL_ASSETS:
        if tier == "core":
            core_total += 1
        else:
            ext_total += 1

        found_rel: Optional[str] = None
        size_bytes = 0
        for rel in candidates:
            p = root / rel
            if p.is_file() and not p.is_symlink():
                try:
                    size_bytes = int(p.stat().st_size)
                except OSError:
                    size_bytes = 0
                found_rel = rel
                break

        present = found_rel is not None and size_bytes > 0
        if present:
            present_assets.append(name)
            total_bytes += size_bytes
            if tier == "core":
                core_present += 1
            else:
                ext_present += 1
        else:
            missing_assets.append(name)

        assets_out.append({
            "name": name,
            "tier": tier,
            "present": present,
            "path": found_rel or candidates[0],
            "size_bytes": size_bytes,
        })

    present_count = len(present_assets)
    total_count = len(TERMINAL_ASSETS)

    if present_count == total_count:
        status = STATUS_GREEN
    elif core_present == 0:
        status = STATUS_RED
    else:
        status = STATUS_AMBER

    return {
        "collected": True,
        "status": status,
        "present_count": present_count,
        "total_count": total_count,
        "core_present_count": core_present,
        "core_total_count": core_total,
        "extension_present_count": ext_present,
        "extension_total_count": ext_total,
        "total_bytes": total_bytes,
        "present_assets": present_assets,
        "missing_assets": missing_assets,
        "assets": assets_out,
    }


# --------------------------------------------------------------------------- overall aggregation
def _skipped_section(mode: str) -> Dict[str, Any]:
    return {
        "collected": False,
        "status": STATUS_SKIPPED,
        "note": f"Not collected in mode '{mode}'",
    }


def _synthesize_verdict(sections: Mapping[str, Mapping[str, Any]], mode: str) -> Tuple[str, str, List[str]]:
    """Compute overall desk_status (GREEN/AMBER/RED), plain-English summary, and next operator actions."""
    collected_statuses = [
        str(sec.get("status") or STATUS_AMBER)
        for sec in sections.values()
        if sec.get("collected") is True
    ]

    if any(st == STATUS_RED for st in collected_statuses):
        desk_status = STATUS_RED
    elif any(st == STATUS_AMBER for st in collected_statuses):
        desk_status = STATUS_AMBER
    else:
        desk_status = STATUS_GREEN

    actions: List[str] = []

    def _add_action(text: str) -> None:
        cleaned = scrub_sensitive_text(text).strip()
        if cleaned and cleaned not in actions:
            actions.append(cleaned)

    # Security actions
    sec = sections.get("security") or {}
    if sec.get("collected"):
        if not sec.get("ok") or int(sec.get("critical_count", 0)) > 0:
            _add_action(
                f"Resolve {int(sec.get('critical_count', 0))} critical static security finding(s) via "
                "`python -m apex.security_audit` before deploying or arming live services."
            )
        elif int(sec.get("total_violations", 0)) > 0:
            _add_action(
                f"Review {int(sec.get('total_violations', 0))} non-critical security audit finding(s) "
                "via `python -m apex.security_audit`."
            )

    # Go-live / preflight actions
    gl = sections.get("go_live") or {}
    if gl.get("collected"):
        for blocker in gl.get("blockers") or []:
            if isinstance(blocker, Mapping):
                rem = blocker.get("remediation") or blocker.get("plain_english") or blocker.get("title")
                if rem:
                    _add_action(f"[BLOCKER] {rem}")
        ledger = gl.get("ledger") if isinstance(gl.get("ledger"), Mapping) else {}
        if not ledger.get("pilot_registered"):
            _add_action(
                "Register pilot book (3x carry, 2x gross, 5% coin cap) in `state/ledger/ledger.jsonl` "
                "and enable fills chaining (`python -m apex.fund.ledger fills-on`) to start the 26-week A5 clock."
            )
        elif not ledger.get("fills_on"):
            _add_action("Enable forward fills chaining via `python -m apex.fund.ledger fills-on`.")

    # Venues actions
    ven = sections.get("venues") or {}
    if ven.get("collected"):
        ccxt_d = ven.get("ccxt") if isinstance(ven.get("ccxt"), Mapping) else {}
        vp_d = ven.get("venue_profiles") if isinstance(ven.get("venue_profiles"), Mapping) else {}
        ifx_d = ven.get("intafaced_adapter") if isinstance(ven.get("intafaced_adapter"), Mapping) else {}
        if not ccxt_d.get("available"):
            _add_action("Install optional `ccxt` package to enable 110-venue offline multi-vertical discovery.")
        if not vp_d.get("file_present"):
            _add_action("Verify `apex/venue_profiles.py` is present in the target checkout root.")
        if not ifx_d.get("ready"):
            _add_action("Verify `apex/desk/intafaced_adapter.py` decoupled MultiVenueAdapter components.")

    # Strategies actions
    st_sec = sections.get("strategies") or {}
    if st_sec.get("collected"):
        if int(st_sec.get("engine_count", 0)) == 0:
            _add_action("Verify strategy engine modules under `apex/strategies/` are present in this checkout.")
        orch = st_sec.get("orchestrator") if isinstance(st_sec.get("orchestrator"), Mapping) else {}
        if int(orch.get("live_authorized_default_count", 0)) > 0:
            _add_action("[BLOCKER] StrategyStackOrchestrator has sleeves defaulting to LIVE_AUTHORIZED; restore fail-closed default.")
        elif not orch.get("file_present"):
            _add_action(
                "Optional: install/merge `apex/fund/strategy_stack_orchestrator.py` when enabling "
                "Central-Book cross-sleeve netting."
            )

    # Terminal actions
    term = sections.get("terminal") or {}
    if term.get("collected"):
        missing = list(term.get("missing_assets") or [])
        if missing:
            _add_action(
                f"Verify or merge missing unified APEX Terminal asset(s) ({len(missing)}/{int(term.get('total_count', 10))}): "
                + ", ".join(missing)
                + "."
            )

    # Always preserve the human-approval governance reminder
    cap_usd = DEFAULT_PILOT_HARD_CAP_USD
    if gl.get("collected") and isinstance(gl.get("pilot_envelope"), Mapping):
        try:
            cap_usd = float(gl["pilot_envelope"].get("hard_cap_usd") or DEFAULT_PILOT_HARD_CAP_USD)
        except (TypeError, ValueError):
            cap_usd = DEFAULT_PILOT_HARD_CAP_USD
    _add_action(
        f"Maintain explicit owner sign-off before enabling live mainnet orders or raising HARD_CAP_USD (${cap_usd:,.0f} pilot cap)."
    )

    # Compose crisp plain-English executive summary
    parts: List[str] = [f"APEX Mission Control ({mode}) is {desk_status}."]
    if sec.get("collected"):
        if sec.get("ok"):
            parts.append(
                f"Static security audit passed with 0 critical violations across {int(sec.get('total_files_scanned', 0))} scanned files."
            )
        else:
            parts.append(
                f"Static security audit flagged {int(sec.get('critical_count', 0))} critical finding(s) "
                f"({int(sec.get('total_violations', 0))} total)."
            )
    if gl.get("collected"):
        sw = gl.get("switches") if isinstance(gl.get("switches"), Mapping) else {}
        lg = gl.get("ledger") if isinstance(gl.get("ledger"), Mapping) else {}
        parts.append(
            f"Go-live preflight ({gl.get('source')}) verdict is {gl.get('verdict')}; "
            f"{int(sw.get('on_count', 0))}/{int(sw.get('total_count', 0))} live switches ON, "
            f"pilot_registered={bool(lg.get('pilot_registered'))}, fills_on={bool(lg.get('fills_on'))}."
        )
    if ven.get("collected"):
        ccxt_d = ven.get("ccxt") if isinstance(ven.get("ccxt"), Mapping) else {}
        vp_d = ven.get("venue_profiles") if isinstance(ven.get("venue_profiles"), Mapping) else {}
        ifx_d = ven.get("intafaced_adapter") if isinstance(ven.get("intafaced_adapter"), Mapping) else {}
        parts.append(
            f"Venues: {int(ccxt_d.get('total_venues', 0))} CCXT exchanges across "
            f"{int(ccxt_d.get('active_vertical_count', 0))}/5 verticals, "
            f"{int(vp_d.get('profile_count', 0))} APEX profiles, "
            f"Intafaced adapter={'ready' if ifx_d.get('ready') else 'incomplete'}."
        )
    if st_sec.get("collected"):
        parts.append(
            f"Strategies: {int(st_sec.get('engine_count', 0))} engines "
            f"(+{int(st_sec.get('runner_count', 0))} runners), "
            f"REGISTRY_TRIALS={st_sec.get('registry_trials')}."
        )
    if term.get("collected"):
        parts.append(
            f"Unified Terminal: {int(term.get('present_count', 0))}/{int(term.get('total_count', 10))} assets verified."
        )

    return desk_status, " ".join(parts), actions


# --------------------------------------------------------------------------- public snapshot API
def build_mission_control_snapshot(
    root: Union[Path, str] = Path("."),
    mode: str = "all",
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Collect read-only offline APEX Mission Control telemetry into a deterministic JSON-safe dict."""
    norm_mode = str(mode or "all").strip().lower()
    if norm_mode not in MODE_TO_SECTIONS:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {VALID_MODES}")

    root_path = Path(root).resolve()
    now = _utc_now(now_utc)
    selected = set(MODE_TO_SECTIONS[norm_mode])

    sections: Dict[str, Dict[str, Any]] = {
        "security": _collect_security(root_path) if "security" in selected else _skipped_section(norm_mode),
        "go_live": _collect_go_live(root_path, now) if "go_live" in selected else _skipped_section(norm_mode),
        "venues": _collect_venues(root_path) if "venues" in selected else _skipped_section(norm_mode),
        "strategies": _collect_strategies(root_path) if "strategies" in selected else _skipped_section(norm_mode),
        "terminal": _collect_terminal(root_path) if "terminal" in selected else _skipped_section(norm_mode),
    }

    desk_status, summary, actions = _synthesize_verdict(sections, norm_mode)

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "tool": "apex.cli_mission_control",
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "mode": norm_mode,
        "root_name": root_path.name or ".",
        "sections_collected": [s for s in ALL_SECTIONS if s in selected],
        "desk_status": desk_status,
        "plain_english_summary": summary,
        "next_operator_actions": actions,
        "safety_invariants": {
            "read_only": True,
            "offline_only": True,
            "zero_secret_reads": True,
            "live_execution_touched": False,
        },
        "security": sections["security"],
        "go_live": sections["go_live"],
        "venues": sections["venues"],
        "strategies": sections["strategies"],
        "terminal": sections["terminal"],
    }
    return _to_json_safe(payload)


# --------------------------------------------------------------------------- renderers
def _status_badge(status: str) -> str:
    st = str(status or "UNKNOWN").upper()
    if st == STATUS_GREEN:
        return "`GREEN`"
    if st == STATUS_AMBER:
        return "`AMBER`"
    if st == STATUS_RED:
        return "`RED`"
    return f"`{st}`"


def render_board_packet_markdown(snapshot: Mapping[str, Any]) -> str:
    """Render a clean, printable, strictly address/secret-scrubbed Executive Daily Board Packet in Markdown."""
    clean = _to_json_safe(snapshot) if isinstance(snapshot, Mapping) else {}
    desk_status = str(clean.get("desk_status") or "UNKNOWN")
    generated = str(clean.get("generated_at_utc") or "")
    mode = str(clean.get("mode") or "all")
    root_name = str(clean.get("root_name") or ".")
    summary = str(clean.get("plain_english_summary") or "")
    actions = clean.get("next_operator_actions") or []

    sec = clean.get("security") or {}
    gl = clean.get("go_live") or {}
    ven = clean.get("venues") or {}
    st_sec = clean.get("strategies") or {}
    term = clean.get("terminal") or {}

    lines: List[str] = [
        "# APEX Daily Executive Board Packet — Mission Control",
        "",
        f"- **Desk Status:** {_status_badge(desk_status)}",
        f"- **Generated (UTC):** `{generated}`",
        f"- **Scope:** `{root_name}` · **Mode:** `{mode}`",
        "- **Operating Posture:** Read-Only · Strictly Offline · Zero Secret Reads · Live Execution Untouched",
        "",
        "## Executive Summary",
        "",
        summary or "No summary available.",
        "",
        "## Desk Telemetry Scorecard",
        "",
        "| Domain | Status | Headline Telemetry |",
        "| :--- | :---: | :--- |",
    ]

    # Scorecard rows
    if sec.get("collected"):
        sec_headline = (
            f"PASS (0 critical, {sec.get('total_files_scanned', 0)} files scanned)"
            if sec.get("ok")
            else f"FAIL ({sec.get('critical_count', 0)} critical / {sec.get('total_violations', 0)} total)"
        )
    else:
        sec_headline = str(sec.get("note") or "Skipped")
    lines.append(f"| 1. Security Posture | {_status_badge(sec.get('status', 'SKIPPED'))} | {sec_headline} |")

    if gl.get("collected"):
        sw = gl.get("switches") or {}
        lg = gl.get("ledger") or {}
        score_str = f" · Score {gl['readiness_score_pct']:.1f}%" if gl.get("readiness_score_pct") is not None else ""
        gl_headline = (
            f"Verdict `{gl.get('verdict')}`{score_str} · Live switches ON: {sw.get('on_count', 0)}/{sw.get('total_count', 0)} "
            f"· Pilot registered: `{lg.get('pilot_registered', False)}`"
        )
    else:
        gl_headline = str(gl.get("note") or "Skipped")
    lines.append(f"| 2. Go-Live & Preflight | {_status_badge(gl.get('status', 'SKIPPED'))} | {gl_headline} |")

    if ven.get("collected"):
        ccxt_d = ven.get("ccxt") or {}
        vp_d = ven.get("venue_profiles") or {}
        ifx_d = ven.get("intafaced_adapter") or {}
        ven_headline = (
            f"{ccxt_d.get('total_venues', 0)} CCXT venues ({ccxt_d.get('active_vertical_count', 0)}/5 verticals) "
            f"· {vp_d.get('profile_count', 0)} APEX profiles · Intafaced: `{'ready' if ifx_d.get('ready') else 'incomplete'}`"
        )
    else:
        ven_headline = str(ven.get("note") or "Skipped")
    lines.append(f"| 3. Venues & Adapters | {_status_badge(ven.get('status', 'SKIPPED'))} | {ven_headline} |")

    if st_sec.get("collected"):
        orch = st_sec.get("orchestrator") or {}
        st_headline = (
            f"{st_sec.get('engine_count', 0)} engines (+{st_sec.get('runner_count', 0)} runners) "
            f"· Orchestrator: `{'present' if orch.get('file_present') else 'optional/absent'}` "
            f"· Registered trials: `{st_sec.get('registry_trials')}`"
        )
    else:
        st_headline = str(st_sec.get("note") or "Skipped")
    lines.append(f"| 4. Strategies & Trials | {_status_badge(st_sec.get('status', 'SKIPPED'))} | {st_headline} |")

    if term.get("collected"):
        kb = round(float(term.get("total_bytes", 0)) / 1024.0, 1)
        term_headline = (
            f"{term.get('present_count', 0)}/{term.get('total_count', 10)} assets verified "
            f"(core {term.get('core_present_count', 0)}/{term.get('core_total_count', 6)}, {kb:.1f} KB)"
        )
    else:
        term_headline = str(term.get("note") or "Skipped")
    lines.append(f"| 5. Unified Terminal | {_status_badge(term.get('status', 'SKIPPED'))} | {term_headline} |")

    # Section 1 details
    if sec.get("collected"):
        lines.extend([
            "",
            "## 1. Security Posture",
            "",
            f"- **Audit Result:** `{'PASS' if sec.get('ok') else 'FAIL'}` · "
            f"**Critical:** `{sec.get('critical_count', 0)}` · **Total Violations:** `{sec.get('total_violations', 0)}` · "
            f"**Files Scanned:** `{sec.get('total_files_scanned', 0)}`",
        ])
        checks = sec.get("checks") or {}
        if checks:
            lines.extend([
                "",
                "| Invariant Check | Result | Files Scanned | Violations |",
                "| :--- | :---: | :---: | :---: |",
            ])
            for cname, cinfo in sorted(checks.items()):
                mark = "PASS" if cinfo.get("passed") else "FAIL"
                lines.append(
                    f"| `{cname}` | `{mark}` | {cinfo.get('files_scanned', 0)} | {cinfo.get('violations', 0)} |"
                )
        preview = sec.get("findings_preview") or []
        if preview:
            lines.append("")
            lines.append("**Findings (scrubbed):**")
            for f in preview[:10]:
                lines.append(
                    f"- `[{f.get('severity')}]` `{f.get('check_id')}` (`{f.get('file')}:{f.get('line')}`): {f.get('message')}"
                )

    # Section 2 details
    if gl.get("collected"):
        lg = gl.get("ledger") or {}
        sw = gl.get("switches") or {}
        pe = gl.get("pilot_envelope") or {}
        lines.extend([
            "",
            "## 2. Go-Live Readiness & Owner Preflight",
            "",
            f"- **Source:** `{gl.get('source')}` · **Verdict:** `{gl.get('verdict')}` · **Owner Sign-Off Required:** `True`",
            f"- **Forward Ledger:** `{'present' if lg.get('exists') else 'absent'}` ({lg.get('lines', 0)} lines, "
            f"head=`{lg.get('last_hash_prefix') or 'none'}`) · **Pilot Registered:** `{lg.get('pilot_registered', False)}` · "
            f"**Fills Chaining:** `{lg.get('fills_on', False)}` · **26-Week A5 Target (if started today):** `{lg.get('if_started_today_a5_end')}`",
            f"- **Safety Switches:** `{sw.get('on_count', 0)}/{sw.get('total_count', 0)}` live switches ON "
            f"(pilot cap `${float(pe.get('hard_cap_usd') or DEFAULT_PILOT_HARD_CAP_USD):,.0f}`, "
            f"max gross `{pe.get('max_gross', DEFAULT_PILOT_MAX_GROSS)}x`, "
            f"max coin `{float(pe.get('max_coin', DEFAULT_PILOT_MAX_COIN)) * 100:.0f}%`, "
            f"HALT=`{pe.get('mainnet_halt_active', False)}`, FLATTEN=`{pe.get('mainnet_flatten_active', False)}`)",
        ])
        if gl.get("blockers"):
            lines.append("- **Active Blockers:**")
            for b in gl["blockers"]:
                lines.append(f"  - **{b.get('title')}**: {b.get('plain_english')}")
        if gl.get("warnings"):
            lines.append("- **Advisory Warnings:**")
            for w in gl["warnings"][:8]:
                lines.append(f"  - **{w.get('title')}**: {w.get('plain_english')}")

    # Section 3 details
    if ven.get("collected"):
        ccxt_d = ven.get("ccxt") or {}
        vp_d = ven.get("venue_profiles") or {}
        ifx_d = ven.get("intafaced_adapter") or {}
        by_v = ccxt_d.get("by_vertical") or {}
        by_t = ccxt_d.get("by_tier") or {}
        lines.extend([
            "",
            "## 3. Multi-Venue Universe & Adapter Readiness",
            "",
            f"- **CCXT Offline Discovery:** `{ccxt_d.get('total_venues', 0)}` total venues "
            f"(Tier 1: `{by_t.get('1', 0)}`, Tier 2: `{by_t.get('2', 0)}`, Tier 3/DEX: `{by_t.get('3', 0)}`)",
            f"- **5 Product Verticals:** Spot `{by_v.get('spot', 0)}` · Perp `{by_v.get('perp', 0)}` · "
            f"Future `{by_v.get('future', 0)}` · Option `{by_v.get('option', 0)}` · DEX `{by_v.get('dex', 0)}` "
            f"(Funding: `{ccxt_d.get('funding_venues', 0)}`, L2 Book: `{ccxt_d.get('l2_book_venues', 0)}`, WS: `{ccxt_d.get('ws_venues', 0)}`)",
            f"- **APEX Venue Profiles (`apex/venue_profiles.py`):** `{vp_d.get('profile_count', 0)}` profiles "
            f"(live order path: `{', '.join(vp_d.get('live_order_paths') or []) or 'none'}`; non-live: `{vp_d.get('non_live_count', 0)}`)",
            f"- **Intafaced Exchange Adapter (`apex/desk/intafaced_adapter.py`):** "
            f"`{'READY' if ifx_d.get('ready') else 'INCOMPLETE'}` · default mode=`{ifx_d.get('default_mode', 'paper')}` · "
            f"cloid prefix=`{ifx_d.get('cloid_prefix', 'ifx-')}` · {ifx_d.get('boundary', '')}",
        ])

    # Section 4 details
    if st_sec.get("collected"):
        orch = st_sec.get("orchestrator") or {}
        engine_names = [e.get("name", "") for e in (st_sec.get("engines") or []) if isinstance(e, Mapping)]
        lines.extend([
            "",
            "## 4. Strategy Stack & Research Registry",
            "",
            f"- **Installed Strategy Engines (`apex/strategies/`):** `{st_sec.get('engine_count', 0)}` engines, "
            f"`{st_sec.get('runner_count', 0)}` study runners (`{st_sec.get('total_modules', 0)}` total modules)",
            f"- **Firm-Wide Trial Registry (`REGISTRY_TRIALS`):** `{st_sec.get('registry_trials')}` "
            f"(source: `{st_sec.get('registry_trials_source')}`)",
            f"- **Strategy Stack Orchestrator:** `{'installed' if orch.get('file_present') else 'not installed in this checkout'}` "
            f"(catalog sleeves: `{orch.get('sleeve_count', 0)}`, live-authorized defaults: `{orch.get('live_authorized_default_count', 0)}`)",
        ])
        if engine_names:
            lines.append(f"- **Engine Inventory:** `{', '.join(engine_names)}`")

    # Section 5 details
    if term.get("collected"):
        lines.extend([
            "",
            "## 5. Unified APEX Terminal Assets",
            "",
            f"- **Verified Assets:** `{term.get('present_count', 0)}/{term.get('total_count', 10)}` "
            f"(Core: `{term.get('core_present_count', 0)}/{term.get('core_total_count', 6)}` · "
            f"Extensions: `{term.get('extension_present_count', 0)}/{term.get('extension_total_count', 4)}`)",
            "",
            "| Asset | Tier | Present | Size (KB) | Path |",
            "| :--- | :---: | :---: | :---: | :--- |",
        ])
        for asset in term.get("assets") or []:
            kb = round(float(asset.get("size_bytes", 0)) / 1024.0, 1)
            lines.append(
                f"| `{asset.get('name')}` | {asset.get('tier')} | "
                f"`{'YES' if asset.get('present') else 'MISSING'}` | {kb:.1f} | `{asset.get('path')}` |"
            )

    # Next operator actions
    lines.extend([
        "",
        "## Next Operator Actions",
        "",
    ])
    if actions:
        for idx, action in enumerate(actions, 1):
            lines.append(f"{idx}. {action}")
    else:
        lines.append("1. No immediate actions required.")

    lines.extend([
        "",
        "---",
        "_Generated offline by `python -m apex.cli_mission_control`. Strictly read-only, address/secret-scrubbed, "
        "and safe for owner review or LP board-packet archiving. No credentials were accessed and no live orders were touched._",
    ])

    return scrub_sensitive_text("\n".join(lines) + "\n")


def render_console_summary(snapshot: Mapping[str, Any]) -> str:
    """Render a compact, crisp operator console view for terminal inspection."""
    clean = _to_json_safe(snapshot) if isinstance(snapshot, Mapping) else {}
    lines: List[str] = [
        f"=== APEX MISSION CONTROL [{clean.get('desk_status', 'UNKNOWN')}] ===",
        f"Generated (UTC): {clean.get('generated_at_utc', '')} | Mode: {clean.get('mode', 'all')} | Root: {clean.get('root_name', '.')}",
        "Posture: READ-ONLY | OFFLINE | ZERO SECRET READS | LIVE EXECUTION UNTOUCHED",
        "",
        str(clean.get("plain_english_summary") or ""),
        "",
        "Sections:",
    ]

    for sec_name in ALL_SECTIONS:
        sec = clean.get(sec_name) or {}
        st = sec.get("status", "SKIPPED")
        if not sec.get("collected"):
            lines.append(f"  [{st:<7}] {sec_name:<10} : {sec.get('note', 'skipped')}")
            continue
        if sec_name == "security":
            detail = f"ok={sec.get('ok')} critical={sec.get('critical_count', 0)} violations={sec.get('total_violations', 0)} scanned={sec.get('total_files_scanned', 0)}"
        elif sec_name == "go_live":
            sw = sec.get("switches") or {}
            lg = sec.get("ledger") or {}
            detail = f"source={sec.get('source')} verdict={sec.get('verdict')} switches_on={sw.get('on_count', 0)}/{sw.get('total_count', 0)} pilot_registered={lg.get('pilot_registered', False)}"
        elif sec_name == "venues":
            ccxt_d = sec.get("ccxt") or {}
            vp_d = sec.get("venue_profiles") or {}
            ifx_d = sec.get("intafaced_adapter") or {}
            detail = f"ccxt={ccxt_d.get('total_venues', 0)} ({ccxt_d.get('active_vertical_count', 0)}/5 verticals) profiles={vp_d.get('profile_count', 0)} intafaced_ready={ifx_d.get('ready', False)}"
        elif sec_name == "strategies":
            orch = sec.get("orchestrator") or {}
            detail = f"engines={sec.get('engine_count', 0)} runners={sec.get('runner_count', 0)} orchestrator={orch.get('file_present', False)} trials={sec.get('registry_trials')}"
        else:
            detail = f"assets={sec.get('present_count', 0)}/{sec.get('total_count', 10)} missing={len(sec.get('missing_assets') or [])}"
        lines.append(f"  [{st:<7}] {sec_name:<10} : {detail}")

    actions = clean.get("next_operator_actions") or []
    if actions:
        lines.append("")
        lines.append("Next Operator Actions:")
        for idx, act in enumerate(actions, 1):
            lines.append(f"  {idx}. {act}")

    return scrub_sensitive_text("\n".join(lines))


# --------------------------------------------------------------------------- CLI entry point
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m apex.cli_mission_control",
        description="APEX Unified CLI Mission Control & Daily Executive Board Packet Generator (strictly offline & read-only).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path("."),
        help="Repository root directory to inspect (default: current directory).",
    )
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="all",
        help="Telemetry subset to collect (default: all).",
    )
    fmt_group = parser.add_mutually_exclusive_group()
    fmt_group.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit deterministic, NaN-free JSON snapshot to stdout.",
    )
    fmt_group.add_argument(
        "--markdown",
        action="store_true",
        dest="as_markdown",
        help="Emit printable, scrubbed Markdown Executive Board Packet to stdout.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    snapshot = build_mission_control_snapshot(root=args.root, mode=args.mode)
    if args.as_json:
        print(json.dumps(snapshot, indent=2, allow_nan=False, sort_keys=True))
    elif args.as_markdown:
        print(render_board_packet_markdown(snapshot), end="")
    else:
        print(render_console_summary(snapshot))

    return 2 if snapshot.get("desk_status") == STATUS_RED else 0


if __name__ == "__main__":
    raise SystemExit(main())
