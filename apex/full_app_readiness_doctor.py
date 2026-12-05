"""Unified Full-App Stage 1-7 Live Readiness Doctor CLI (Wave 59 PR-A3, extended in Wave 62 A2; Pure Lane A).

Read-only, fail-closed, viewer-safe readiness verifier covering the entire APEX estate:
  - Stage 1: Zero-Collateral MEV, Liquidation & Arbitrage Fleet (sealed 18/18 launch lock,
    Wave 58 additive contracts V3 + RedStone Atom adapter, 14 entry files, env.example
    disarmed defaults, Hard Line 5 Drift blocklist, meme_jito_bot M2 preservation,
    read-only lstat probes of state/paper HALTs / .signer_lock_* / pending journals /
    exact-Decimal operator gas floats, Rust apex_core + apex-napi status, Docker/Systemd
    hardening invariants).
  - Stage 2: Funded Hyperliquid Mainnet, Same-Day Carry & Weekend Fade (state/mainnet/ARMED
    & state/carry/ARMED posture, pure-AST 19/21 OMS launch posture verification against
    apex.tuesday_golive_preflight.LAUNCH_POSTURE_ON, 16 core Lane B money-path files,
    apex/carry_exec/, preflight & DR drill verifiers).
  - Stage 3: 7-Rail Universal Fleet, Control Center & Governance (universal_fleet_launcher,
    mainnet_fleet_wiring, top_profit_live_dispatcher pure-AST safety checks, Control Center
    server/version/sw.js SHELL lockstep, check_lane_guard.py <-> .github/CODEOWNERS parity,
    programmatic 7/7 apex.security_audit with optional --skip-audit, and Intafaced
    three-plane isolation verification).
  - Stages 4-7 and the Wave 60-62 live stack (apex/readiness_doctor_w62.py): MT5 bridge (Stage 4), Stage 5-7 executors
    and their fail-closed hooks, the Wave 61/62 safety posture (relay gas floor I10, pooled_http deadline, Polymarket
    v2 journal + lock, fail-closed EVM signer, HL vault binding, RAIL_HOLD vs RAIL_HALT, carry pending isolation,
    Telegram mainnet kill path, netfix block list, O4 gate seal), the 12 live/desk status feeds, the Rust
    stage_kernels contract, and the owner posture (kill-path switches, ARMED files, disk floor).

Verdict: hard checks decide it (READY_DISARMED only when every hard check passes and nothing is armed); advisory checks
(`hard: false`) are reported and only block on FAIL. Volatile fields (`volatile`, `volatile_detail`: feed ages, free
disk) are shown but left out of `content_sha256`, so two runs on an unchanged tree hash the same.

Safety invariants:
  - Pure Lane A (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
  - ZERO imports from `apex.live.*` (all `apex/live/` files are inspected strictly via
    read-only text/AST parsing).
  - Strictly read-only: NEVER creates, writes, modifies, or deletes files; NEVER opens
    network connections; NEVER echoes raw `0x` addresses, Solana/Sui pubkeys, or secrets.

Usage:
  python -m apex.full_app_readiness_doctor
  python -m apex.full_app_readiness_doctor --json
  python -m apex.full_app_readiness_doctor --root /path/to/repo --skip-audit
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import sys
import time
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from apex import security_audit as _security_audit
from apex import tuesday_golive_preflight as _golive_preflight

# ---------------------------------------------------------------------------
# Lane A & Schema Constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
VIEWER_SAFE: bool = True
SCHEMA: str = "apex.full_app_readiness_doctor.v2"

VERDICT_READY_DISARMED: str = "READY_DISARMED"
VERDICT_READY_ARMED: str = "READY_ARMED"
VERDICT_ATTENTION_NEEDED: str = "ATTENTION_NEEDED"
VERDICT_BLOCKED: str = "BLOCKED"
STAGE_KEYS: tuple[str, ...] = (
    "stage1_mev_fleet",
    "stage2_funded_mainnet",
    "stage3_universal_fleet_and_governance",
    "stage4_mt5_bridge",
    "stage5_7_executors",
    "live_stack_safety_w61_62",
    "live_feeds_and_kernels",
    "owner_posture",
)
VALID_VERDICTS: frozenset[str] = frozenset({
    VERDICT_READY_DISARMED,
    VERDICT_READY_ARMED,
    VERDICT_ATTENTION_NEEDED,
    VERDICT_BLOCKED,
})

STATUS_PASS: str = "PASS"
STATUS_WARN: str = "WARN"
STATUS_FAIL: str = "FAIL"

LAUNCH_LOCK_SCHEMA: str = "APEX_MEV_LAUNCH_LOCK_V2"
EXPECTED_LOCKED_FILE_COUNT: int = 18
SEALED_EXECUTOR_REL: str = "contracts/ApexAtomicFlashExecutor.sol"
DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"

# Exact 11 core fleet bots (mirrors deploy/fleet_supervisor.mjs)
STAGE1_CORE_BOTS: tuple[dict[str, Any], ...] = (
    {"id": "mev_bot", "entry": "mev_bot/hyperevm_ws_keeper.mjs", "env_example": "mev_bot/env.example", "state_dir": "mev_bot", "status_file": "keeper_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5")},
    {"id": "sui_mev_bot", "entry": "sui_mev_bot/sui_keeper.mjs", "env_example": "sui_mev_bot/env.example", "state_dir": "sui_mev_bot", "status_file": "keeper_status.json", "gas_asset": "SUI", "gas_decimals": 9, "gas_floor": Decimal("2.0")},
    {"id": "keepers_evm", "entry": "keepers_evm/keeper_runner.mjs", "env_example": "keepers_evm/env.example", "state_dir": "keepers_evm", "status_file": "keeper_status.json", "gas_asset": "ETH", "gas_decimals": 18, "gas_floor": Decimal("0.05")},
    {"id": "evm_hidden_edges_bot", "entry": "evm_hidden_edges_bot/hidden_edges_runner.mjs", "env_example": "evm_hidden_edges_bot/env.example", "state_dir": "evm_hidden_edges_bot", "status_file": "keeper_status.json", "gas_asset": "ETH", "gas_decimals": 18, "gas_floor": Decimal("0.05")},
    {"id": "univ4_fluid_bot", "entry": "univ4_fluid_bot/univ4_fluid_runner.mjs", "env_example": "univ4_fluid_bot/env.example", "state_dir": "univ4_fluid_bot", "status_file": "keeper_status.json", "gas_asset": "ETH", "gas_decimals": 18, "gas_floor": Decimal("0.05")},
    {"id": "oracle_rebase_bot", "entry": "oracle_rebase_bot/oracle_rebase_runner.mjs", "env_example": "oracle_rebase_bot/env.example", "state_dir": "oracle_rebase_bot", "status_file": "keeper_status.json", "gas_asset": "ETH", "gas_decimals": 18, "gas_floor": Decimal("0.05")},
    {"id": "pga_gas_optimizer", "entry": "pga_gas_optimizer/pga_runner.mjs", "env_example": "pga_gas_optimizer/env.example", "state_dir": "pga_gas_optimizer", "status_file": "fee_advisory.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5")},
    {"id": "sol_jito_bot", "entry": "sol_jito_bot/sol_jito_runner.mjs", "env_example": "sol_jito_bot/env.example", "state_dir": "sol_jito_bot", "status_file": "keeper_status.json", "gas_asset": "SOL", "gas_decimals": 9, "gas_floor": Decimal("0.5")},
    {"id": "stablecoin_depeg_bot", "entry": "stablecoin_depeg_bot/depeg_runner.mjs", "env_example": "stablecoin_depeg_bot/env.example", "state_dir": "stablecoin_depeg_bot", "status_file": "keeper_status.json", "gas_asset": "ETH", "gas_decimals": 18, "gas_floor": Decimal("0.05")},
    {"id": "hypercore_evm_arb", "entry": "hypercore_evm_arb/hypercore_arb_runner.mjs", "env_example": "hypercore_evm_arb/env.example", "state_dir": "hypercore_evm_arb", "status_file": "keeper_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5")},
    {"id": "meme_jito_bot", "entry": "meme_jito_bot/meme_jito_runner.mjs", "env_example": "meme_jito_bot/env.example", "state_dir": "meme_jito_bot", "status_file": "keeper_status.json", "gas_asset": "SOL", "gas_decimals": 9, "gas_floor": Decimal("0.5")},
)

STAGE1_V3_ENTRIES: tuple[str, ...] = (
    "mev_bot/v3/v3_fast_keeper.mjs",
    "mev_bot/v3/v3_felix_ws_keeper.mjs",
    "mev_bot/v3/atom_oev_solver.mjs",
)

# Extra gas-bearing v2.5 Felix / v3 / Atom status targets under state/paper/
STAGE1_EXTRA_GAS_PROBES: tuple[dict[str, Any], ...] = (
    {"id": "mev_bot_felix", "state_dir": "mev_bot", "status_file": "felix_keeper_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5"), "bond_floor": None},
    {"id": "mev_bot_v3", "state_dir": "mev_bot_v3", "status_file": "keeper_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5"), "bond_floor": None},
    {"id": "mev_bot_v3_felix", "state_dir": "mev_bot_v3", "status_file": "felix_v3_keeper_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.5"), "bond_floor": None},
    {"id": "mev_bot_atom", "state_dir": "mev_bot_atom", "status_file": "atom_status.json", "gas_asset": "HYPE", "gas_decimals": 18, "gas_floor": Decimal("0.05"), "bond_floor": Decimal("0.1")},
)

# Exact 16 core live money-path files (AGENTS.md)
STAGE2_CORE_MONEY_PATH_FILES: tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/desk/execution.py",
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
    "apex/fund/ledger.py",
    "apex/fund/ledger_verify.py",
)

STAGE2_CARRY_EXEC_REQUIRED: tuple[str, ...] = (
    "apex/carry_exec/__init__.py",
    "apex/carry_exec/engine.py",
    "apex/carry_exec/executor.py",
    "apex/carry_exec/gate.py",
    "apex/carry_exec/hl_perp.py",
    "apex/carry_exec/binance_spot.py",
    "apex/carry_exec/venue_adapters.py",
    "apex/carry_exec/ws_book_cache.py",
)

STAGE2_SUPPORT_MODULES: tuple[str, ...] = (
    "apex/tuesday_golive_preflight.py",
    "apex/dr_drill_verifier.py",
    "apex/carry_sameday_and_glide_study.py",
    "apex/fade_forward.py",
)

# Known pre-send pending journal relative paths under state/paper/
_STATIC_PENDING_JOURNALS: tuple[str, ...] = (
    "mev_bot/pending_tx.json",
    "mev_bot/felix_pending_tx.json",
    "mev_bot_v3/v3_pending_tx.json",
    "mev_bot_v3/felix_pending_tx.json",
    "sui_mev_bot/submission_pending",
)

# Terminal statuses in Solana/Meme live_journal entries (anything else counts as unresolved/pending)
_SOL_JOURNAL_TERMINAL_STATES: frozenset[str] = frozenset({
    "CONFIRMED",
    "FINALIZED",
    "LANDED",
    "FAILED_ONCHAIN",
    "EXPIRED",
    "DROPPED",
    "SETTLED",
    "REJECTED",
})

_GAS_BASE_KEYS: tuple[str, ...] = (
    "nativeBalanceBase",
    "operatorBalanceWei",
    "gasBalanceBase",
    "gas_balance_base_units",
)
_GAS_DECIMAL_KEYS: tuple[str, ...] = (
    "gas_balance",
    "native_balance",
    "wallet_gas_balance",
)

_MAX_READ_BYTES: int = 4 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_EXACT_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_ETH_ADDR_40_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX_64_0X_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,15})://([^\s'\"`<>\\]+)")
_SECRET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"),
    _HEX_64_0X_RE,
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_ENV_ARMED_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z0-9_]*ARMED)\s*=\s*(.*)$", re.IGNORECASE)
_COMPOSE_MEV_MOUNT_RE = re.compile(r"""^\s*-\s*['"]?(?:source:\s*)?(?:\.{1,2}/)?mev_bot(?:/|:|\s|['"]|$)""", re.IGNORECASE)
_COMPOSE_MEV_SOURCE_RE = re.compile(r"""^\s*source\s*:\s*['"]?(?:\.{1,2}/)?mev_bot(?:/|\s|['"]|$)""", re.IGNORECASE)
_FORBIDDEN_INTAFACED_LIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("intafaced_adapter_import", re.compile(r"\b(?:intafaced_adapter|intafaced_mm_engine)\b")),
    ("builder_key_ref", re.compile(r"\bINTAFACED_BUILDER_KEY\b")),
    ("customer_orders_ref", re.compile(r"\b(?:INTAFACED_CUSTOMER_ORDERS|read_customer_orders|customer_order_feed|hold_customer_funds)\b")),
)


# ---------------------------------------------------------------------------
# Viewer-Safe Masking, Strict Read-Only I/O & Decimal Helpers
# ---------------------------------------------------------------------------

def mask_eth_address(addr: str) -> str:
    """Mask a 0x40 (or 0x64 Sui) hex address to 0x1234...abcd."""
    s = str(addr or "").strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{40,64}", s):
        low = s.lower()
        return f"{low[:6]}...{low[-4:]}"
    return sanitize_text(s)


def mask_signer_lock_name(filename: str) -> str:
    """Mask any EVM (0x40), Sui (0x64), or Solana (base58) address inside a `.signer_lock_*` filename."""
    name = Path(str(filename or "")).name
    # EVM: .signer_lock_<chainId>_0x<40hex>.lock
    m_evm = re.fullmatch(r"(\.signer_lock_[A-Za-z0-9-]+_)(0x[0-9a-fA-F]{40,64})(\.lock.*)?", name)
    if m_evm:
        return f"{m_evm.group(1)}{mask_eth_address(m_evm.group(2))}{m_evm.group(3) or ''}"
    # Solana: .signer_lock_sol_<base58>.lock
    m_sol = re.fullmatch(r"(\.signer_lock_sol_)([1-9A-HJ-NP-Za-km-z]{16,64})(\.lock.*)?", name)
    if m_sol:
        key = m_sol.group(2)
        return f"{m_sol.group(1)}{key[:4]}...{key[-4:]}{m_sol.group(3) or ''}"
    # Fallback: mask any long identifier segment after `.signer_lock_`
    if name.startswith(".signer_lock_"):
        body = name[len(".signer_lock_"):]
        stem, suffix = (body[:-5], ".lock") if body.endswith(".lock") else (body, "")
        if len(stem) > 12:
            return f".signer_lock_{stem[:4]}...{stem[-4:]}{suffix}"
    return sanitize_text(name)


def _redact_url_match(match: re.Match[str]) -> str:
    scheme = match.group(1).lower()
    rest = match.group(2)
    authority = re.split(r"[/?#;]", rest, maxsplit=1)[0]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    has_tail = len(rest) > len(authority) or "@" in match.group(2)
    host = authority if re.fullmatch(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?", authority) else "***"
    return f"{scheme}://{host}/***" if (has_tail or host == "***") else f"{scheme}://{host}"


def sanitize_text(text: Any, *, max_len: int = 512) -> str:
    """Scrub URLs, secrets, and raw 0x addresses from any output string."""
    out = str(text if text is not None else "")
    out = _URL_RE.sub(_redact_url_match, out)
    for pat in _SECRET_RES:
        out = pat.sub("[REDACTED_SECRET]", out)
    out = _ETH_ADDR_40_RE.sub(lambda m: f"{m.group(0)[:6].lower()}...{m.group(0)[-4:].lower()}", out)
    if len(out) > max_len:
        out = out[: max_len - 3] + "..."
    return out


def _sanitize_deep(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return "[TRUNCATED]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, Decimal):
        return _fmt_decimal(value)
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, Mapping):
        return {sanitize_text(k, max_len=128): _sanitize_deep(v, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_deep(v, depth=depth + 1) for v in value]
    return sanitize_text(value)


def _fmt_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("non-finite Decimal")
    if value == 0:
        return "0"
    txt = format(value, "f")
    return txt.rstrip("0").rstrip(".") if "." in txt else txt


def _parse_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (Decimal, int, float, str)):
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
    else:
        raw = str(value).strip()
    try:
        dec = value if isinstance(value, Decimal) else Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _probe_lstat(path: Path) -> dict[str, Any]:
    """Fail-closed lstat probe: ONLY ENOENT reads as absent; symlinks and I/O errors fail closed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"present": False, "is_symlink": False, "is_file": False, "is_dir": False, "size": 0, "error": None}
    except OSError as exc:
        return {
            "present": True,
            "is_symlink": False,
            "is_file": False,
            "is_dir": False,
            "size": 0,
            "error": type(exc).__name__,
        }
    is_lnk = stat.S_ISLNK(st.st_mode)
    return {
        "present": True,
        "is_symlink": is_lnk,
        "is_file": (not is_lnk) and stat.S_ISREG(st.st_mode),
        "is_dir": (not is_lnk) and stat.S_ISDIR(st.st_mode),
        "size": int(st.st_size),
        "error": "SYMLINK_REFUSED" if is_lnk else None,
    }


def _probe_lstat_rel(base: Path, rel: str) -> dict[str, Any]:
    """Fail-closed lstat probe verifying no intermediate directory under `base` is a symlink."""
    parts = [p for p in rel.strip().replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return {"present": True, "is_symlink": False, "is_file": False, "is_dir": False, "size": 0, "error": "INVALID_REL_PATH"}
    cur = base
    for idx, part in enumerate(parts):
        cur = cur / part
        pr = _probe_lstat(cur)
        if pr["error"] is not None:
            return pr
        if idx < len(parts) - 1:
            if not pr["present"]:
                return {"present": False, "is_symlink": False, "is_file": False, "is_dir": False, "size": 0, "error": None}
            if not pr["is_dir"]:
                return {"present": True, "is_symlink": False, "is_file": False, "is_dir": False, "size": 0, "error": "NOT_A_DIRECTORY"}
        else:
            return pr
    return {"present": False, "is_symlink": False, "is_file": False, "is_dir": False, "size": 0, "error": None}


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _read_text_regular(path: Path, *, max_bytes: int = _MAX_READ_BYTES) -> tuple[str | None, str | None]:
    """Read a regular non-symlink UTF-8 file strictly bounded by max_bytes."""
    probe = _probe_lstat(path)
    if not probe["present"]:
        return None, "missing"
    if probe["error"] is not None:
        return None, str(probe["error"])
    if not probe["is_file"]:
        return None, "not_regular_file"
    if probe["size"] > max_bytes:
        return None, f"exceeds_max_bytes({probe['size']})"
    try:
        return path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"read_error({type(exc).__name__})"


def _read_json_strict(path: Path, *, max_bytes: int = _MAX_READ_BYTES) -> tuple[Any, str | None]:
    text, err = _read_text_regular(path, max_bytes=max_bytes)
    if err is not None or text is None:
        return None, err or "unreadable"
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, TypeError) as exc:
        return None, f"corrupt_json({str(exc)[:100]})"
    return parsed, None


def _sha256_text_lf(path: Path) -> tuple[str | None, str | None]:
    """SHA-256 of UTF-8 file with CRLF normalized to LF (matches mev_bot/verify_launch_lock.mjs)."""
    text, err = _read_text_regular(path)
    if err is not None or text is None:
        return None, err
    normalized = text.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest(), None


def _safe_rel_under_root(root: Path, rel: str) -> Path | None:
    if not isinstance(rel, str) or not rel.strip():
        return None
    norm = rel.strip()
    if "\\" in norm or norm.startswith("/") or ":" in norm:
        return None
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    candidate = root.joinpath(*parts)
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return candidate


def _make_check(
    check_id: str,
    title: str,
    status: str,
    detail: str,
    details: Mapping[str, Any] | None = None,
    *,
    hard: bool = True,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "title": title,
        "status": status,
        "ok": status == STATUS_PASS,
        "hard": bool(hard),
        "detail": sanitize_text(detail),
        "details": _sanitize_deep(dict(details or {})),
    }


def _stage_status(checks: Sequence[Mapping[str, Any]]) -> str:
    if any(c["status"] == STATUS_FAIL for c in checks):
        return STATUS_FAIL
    if any(c["status"] == STATUS_WARN for c in checks):
        return STATUS_WARN
    return STATUS_PASS


def _unquote_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    elif "\t#" in val:
        val = val.split("\t#", 1)[0].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


# ---------------------------------------------------------------------------
# Stage 1 Evaluators — Zero-Collateral MEV, Liquidation & Arbitrage Fleet
# ---------------------------------------------------------------------------

def _check_s1_launch_lock(root: Path, owner_actions: list[str]) -> dict[str, Any]:
    lock_path = root / "mev_bot" / "launch_lock.json"
    manifest, err = _read_json_strict(lock_path)
    if err is not None or not isinstance(manifest, dict):
        return _make_check(
            "s1_launch_lock",
            "MEV Launch Lock (18/18 SHA-256 + Executor)",
            STATUS_FAIL,
            f"mev_bot/launch_lock.json unreadable: {err or 'not_json_object'}",
            {"lock_present": False},
        )

    errors: list[str] = []
    schema = manifest.get("schema")
    if schema != LAUNCH_LOCK_SCHEMA:
        errors.append(f"unexpected_schema:{schema}")
    locked_count = manifest.get("lockedFileCount")
    files_map = manifest.get("files")
    if not isinstance(files_map, dict) or not files_map:
        errors.append("empty_or_invalid_files_map")
        files_map = {}
    if locked_count != EXPECTED_LOCKED_FILE_COUNT or len(files_map) != EXPECTED_LOCKED_FILE_COUNT:
        errors.append(f"locked_count_mismatch:declared={locked_count},actual={len(files_map)},expected={EXPECTED_LOCKED_FILE_COUNT}")

    expected_bytecode_sha = manifest.get("expectedBytecodeSha256")
    if not isinstance(expected_bytecode_sha, str) or not _SHA256_RE.fullmatch(expected_bytecode_sha):
        errors.append("invalid_expectedBytecodeSha256")

    if SEALED_EXECUTOR_REL not in files_map:
        errors.append(f"missing_sealed_entry:{SEALED_EXECUTOR_REL}")

    verified_count = 0
    executor_sol_ok = False
    for rel, expected_hash in sorted(files_map.items()):
        if not isinstance(expected_hash, str) or not _SHA256_RE.fullmatch(expected_hash):
            errors.append(f"invalid_hash_entry:{rel}")
            continue
        target = _safe_rel_under_root(root, rel)
        if target is None:
            errors.append(f"unsafe_rel_path:{rel}")
            continue
        actual_hash, read_err = _sha256_text_lf(target)
        if read_err is not None or actual_hash is None:
            errors.append(f"unreadable:{rel}({read_err})")
            continue
        if actual_hash != expected_hash:
            errors.append(f"sha256_mismatch:{rel}(expected={expected_hash[:12]},got={actual_hash[:12]})")
            continue
        verified_count += 1
        if rel == SEALED_EXECUTOR_REL:
            executor_sol_ok = True

    # Verify mev_bot/package.json dependencies are exact-pinned (mirrors verify_launch_lock.mjs)
    pkg_data, pkg_err = _read_json_strict(root / "mev_bot" / "package.json")
    unpinned: list[str] = []
    if pkg_err is not None or not isinstance(pkg_data, dict):
        errors.append(f"package_json_unreadable:{pkg_err or 'not_object'}")
    else:
        for section in ("dependencies", "devDependencies"):
            deps = pkg_data.get(section)
            if isinstance(deps, dict):
                for dep_name, spec in deps.items():
                    if not _EXACT_SEMVER_RE.fullmatch(str(spec)):
                        unpinned.append(f"{dep_name}@{spec}")
        if unpinned:
            errors.append(f"unpinned_mev_bot_deps:{','.join(sorted(unpinned))}")

    # Optional compiled artifact check (present on deploy host after `npm run compile`; fail closed if tampered)
    artifact_path = root / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
    art_probe = _probe_lstat(artifact_path)
    artifact_verified = False
    if art_probe["present"]:
        art_data, art_err = _read_json_strict(artifact_path)
        if art_err is not None or not isinstance(art_data, dict):
            errors.append(f"artifact_unreadable:{art_err or 'not_object'}")
        else:
            bytecode = art_data.get("bytecode")
            if not isinstance(bytecode, str) or not bytecode.startswith("0x"):
                errors.append("artifact_missing_bytecode")
            else:
                actual_bc_sha = hashlib.sha256(bytecode.encode("utf-8")).hexdigest()
                if actual_bc_sha != expected_bytecode_sha:
                    errors.append(f"bytecode_sha256_mismatch:got={actual_bc_sha[:12]}")
                else:
                    artifact_verified = True
    else:
        owner_actions.append(
            "Stage 1: Run `npm --prefix mev_bot ci && npm --prefix mev_bot run compile && node mev_bot/verify_launch_lock.mjs --require-artifact` on deploy host before deploy:live."
        )

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        f"{verified_count}/{EXPECTED_LOCKED_FILE_COUNT} sealed files SHA-256 verified"
        f" | ApexAtomicFlashExecutor.sol={'OK' if executor_sol_ok else 'FAIL'}"
        f" | artifact={'VERIFIED' if artifact_verified else 'NOT_COMPILED_IN_CHECKOUT'}"
        if not errors
        else f"Launch lock integrity failure ({len(errors)}): {'; '.join(errors[:4])}"
    )
    return _make_check(
        "s1_launch_lock",
        "MEV Launch Lock (18/18 SHA-256 + Executor)",
        status,
        detail,
        {
            "schema": schema,
            "owner": manifest.get("owner"),
            "sealed_at_utc": manifest.get("sealedAtUtc"),
            "verified_files": verified_count,
            "expected_files": EXPECTED_LOCKED_FILE_COUNT,
            "executor_sol_verified": executor_sol_ok,
            "artifact_compiled": art_probe["present"],
            "artifact_bytecode_verified": artifact_verified,
            "errors": errors,
        },
    )


def _check_s1_wave58_contracts(root: Path) -> dict[str, Any]:
    errors: list[str] = []

    v3_rel = "contracts/ApexAtomicFlashExecutorV3.sol"
    v3_text, v3_err = _read_text_regular(root / v3_rel)
    v3_entrypoints = (
        "executeUniV4Unlock",
        "executeFlashSteps",
        "executeMorphoPreLiq",
        "executeBatchSteps",
    )
    v3_missing_markers: list[str] = []
    if v3_err is not None or v3_text is None:
        errors.append(f"{v3_rel}:{v3_err}")
    else:
        for fn in v3_entrypoints:
            if not re.search(rf"\bfunction\s+{fn}\s*\(", v3_text):
                v3_missing_markers.append(f"entrypoint:{fn}")
        if not re.search(r"\bfunction\s+_isForbiddenSelector\s*\(", v3_text) or "_isForbiddenSelector(" not in v3_text:
            v3_missing_markers.append("guard:_isForbiddenSelector")
        if not re.search(r"\bfunction\s+_checkNoLoss\s*\(", v3_text) or len(re.findall(r"_checkNoLoss\s*\(", v3_text)) < 5:
            # 1 declaration + 4 execution paths
            v3_missing_markers.append("guard:_checkNoLoss")
        if v3_missing_markers:
            errors.append(f"V3_missing({','.join(v3_missing_markers)})")

    atom_rel = "contracts/ApexRedStoneAtomAdapter.sol"
    atom_text, atom_err = _read_text_regular(root / atom_rel)
    atom_missing_markers: list[str] = []
    if atom_err is not None or atom_text is None:
        errors.append(f"{atom_rel}:{atom_err}")
    else:
        if not re.search(r"\bfunction\s+onAtomOperation\s*\(", atom_text):
            atom_missing_markers.append("entrypoint:onAtomOperation")
        if not re.search(r"\bfunction\s+_requireOperatorSig\s*\(", atom_text) or "ecrecover(" not in atom_text:
            atom_missing_markers.append("guard:operator_signature")
        if "minProfitPerHype" not in atom_text or not re.search(r"\bfunction\s+setProfitTokenFloor\s*\(", atom_text):
            atom_missing_markers.append("guard:minProfitPerHype")
        if atom_missing_markers:
            errors.append(f"AtomAdapter_missing({','.join(atom_missing_markers)})")

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        "V3 (4 entrypoints + _isForbiddenSelector + _checkNoLoss) & RedStoneAtomAdapter (onAtomOperation + operator sig + minProfitPerHype) verified"
        if not errors
        else f"Wave 58 contract verification failed: {'; '.join(errors)}"
    )
    return _make_check(
        "s1_wave58_contracts",
        "Wave 58 Contracts (ExecutorV3 + RedStone Atom)",
        status,
        detail,
        {
            "v3_present": v3_err is None,
            "v3_missing_markers": v3_missing_markers,
            "atom_present": atom_err is None,
            "atom_missing_markers": atom_missing_markers,
            "errors": errors,
        },
    )


def _check_s1_fleet_entries_and_hardlines(root: Path) -> dict[str, Any]:
    errors: list[str] = []

    # 1. All 11 core bots + 3 v3/Atom entries
    expected_entries = [b["entry"] for b in STAGE1_CORE_BOTS] + list(STAGE1_V3_ENTRIES)
    missing_entries = [rel for rel in expected_entries if not _probe_lstat(root / rel)["is_file"]]
    if missing_entries:
        errors.append(f"missing_entries({len(missing_entries)}):{','.join(missing_entries[:5])}")

    # 2. All env.example arm flags strictly default to "0"
    env_examples = ["deploy/.env.example"] + [b["env_example"] for b in STAGE1_CORE_BOTS]
    arm_flags_checked = 0
    non_zero_arm_flags: list[str] = []
    missing_env_examples: list[str] = []
    for rel in env_examples:
        text, err = _read_text_regular(root / rel)
        if err is not None or text is None:
            missing_env_examples.append(rel)
            continue
        for lineno, raw_line in enumerate(text.splitlines(), 1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _ENV_ARMED_LINE_RE.match(line)
            if not m:
                continue
            key = m.group(1).strip()
            val = _unquote_env_value(m.group(2))
            arm_flags_checked += 1
            if val != "0":
                non_zero_arm_flags.append(f"{rel}:{lineno}:{key}={val}")
    if missing_env_examples:
        errors.append(f"missing_env_example:{','.join(missing_env_examples)}")
    if non_zero_arm_flags:
        errors.append(f"non_zero_arm_defaults:{','.join(non_zero_arm_flags)}")
    if arm_flags_checked == 0:
        errors.append("zero_arm_flags_found_in_env_examples")

    # 3. Hard Line 5 Drift blocklist in sol_jito_bot/sol_live_tx_signer.mjs (+ sol_rpc_safety.mjs)
    signer_rel = "sol_jito_bot/sol_live_tx_signer.mjs"
    safety_rel = "sol_jito_bot/sol_rpc_safety.mjs"
    signer_text, signer_err = _read_text_regular(root / signer_rel)
    safety_text, safety_err = _read_text_regular(root / safety_rel)
    drift_ok = (
        signer_err is None
        and signer_text is not None
        and DRIFT_PROGRAM_ID in signer_text
        and "DRIFT_PROGRAM_ID" in signer_text
        and "DriftBlockedError" in signer_text
        and safety_err is None
        and safety_text is not None
        and DRIFT_PROGRAM_ID in safety_text
    )
    if not drift_ok:
        errors.append("hard_line_5_drift_blocklist_missing_or_incomplete")

    # 4. M2 strategy preserved in meme_jito_bot/
    m2_files = (
        "meme_jito_bot/snipe_and_copy.mjs",
        "meme_jito_bot/meme_jito_runner.mjs",
        "meme_jito_bot/meme_live_executor.mjs",
    )
    m2_missing: list[str] = []
    for rel in m2_files:
        txt, rerr = _read_text_regular(root / rel)
        if rerr is not None or txt is None or not re.search(r"""(?:['"]M2['"]|\bM2\s*:)""", txt):
            m2_missing.append(rel)
    if m2_missing:
        errors.append(f"meme_m2_missing:{','.join(m2_missing)}")

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        f"14/14 entries present | {arm_flags_checked} env.example *_ARMED flags strictly '0' | Drift blocklist & meme M2 intact"
        if not errors
        else f"Stage 1 fleet/hardline failure: {'; '.join(errors)}"
    )
    return _make_check(
        "s1_fleet_entries_and_hardlines",
        "Stage 1 Fleet Entries (14), Disarmed Defaults & Hard Lines",
        status,
        detail,
        {
            "entries_total": len(expected_entries),
            "entries_missing": missing_entries,
            "env_examples_checked": len(env_examples) - len(missing_env_examples),
            "arm_flags_checked": arm_flags_checked,
            "non_zero_arm_flags": non_zero_arm_flags,
            "drift_blocklist_ok": drift_ok,
            "meme_m2_preserved": not m2_missing,
            "errors": errors,
        },
    )


def _check_s1_state_halts_locks_journals(root: Path, owner_actions: list[str]) -> dict[str, Any]:
    paper_probe = _probe_lstat_rel(root, "state/paper")
    paper_dir = root / "state" / "paper"
    if paper_probe["error"] is not None:
        return _make_check(
            "s1_state_halts_locks_journals",
            "Stage 1 HALTs, Signer Locks & Pending Journals (lstat)",
            STATUS_FAIL,
            f"state/paper probe failed closed: {paper_probe['error']}",
            {"paper_dir_error": paper_probe["error"]},
        )

    # HALT targets: GLOBAL_HALT + mev_bot/{HALT,felix_HALT} + mev_bot_v3/HALT + mev_bot_atom/HALT + all 11 per-bot HALTs
    halt_rels: list[str] = [
        "GLOBAL_HALT",
        "mev_bot/HALT",
        "mev_bot/felix_HALT",
        "mev_bot_v3/HALT",
        "mev_bot_atom/HALT",
    ]
    for bot in STAGE1_CORE_BOTS:
        rel = f"{bot['state_dir']}/HALT"
        if rel not in halt_rels:
            halt_rels.append(rel)

    active_halts: list[str] = []
    fault_errors: list[str] = []
    for rel in halt_rels:
        p = _probe_lstat_rel(root, f"state/paper/{rel}")
        if p["error"] is not None:
            fault_errors.append(f"halt_probe_error:state/paper/{rel}({p['error']})")
        elif p["present"]:
            active_halts.append(f"state/paper/{rel}")

    # Active .signer_lock_* files under state/paper/
    signer_locks: list[dict[str, Any]] = []
    if paper_probe["is_dir"]:
        try:
            entries = sorted(os.listdir(paper_dir))
        except OSError as exc:
            fault_errors.append(f"paper_dir_listdir_error:{type(exc).__name__}")
            entries = []
        for name in entries:
            if not name.startswith(".signer_lock_"):
                continue
            lp = _probe_lstat(paper_dir / name)
            masked = mask_signer_lock_name(name)
            if lp["error"] is not None or not lp["is_file"]:
                fault_errors.append(f"signer_lock_fault:{masked}({lp['error'] or 'not_regular_file'})")
                continue
            ldata, lerr = _read_json_strict(paper_dir / name)
            if lerr is not None or not isinstance(ldata, dict):
                fault_errors.append(f"signer_lock_corrupt:{masked}({lerr or 'not_json_object'})")
            else:
                signer_locks.append({
                    "file": masked,
                    "pid": ldata.get("pid") if isinstance(ldata.get("pid"), int) and not isinstance(ldata.get("pid"), bool) else None,
                })

    # Pending pre-send journals
    pending_journals: list[dict[str, Any]] = []
    for rel in _STATIC_PENDING_JOURNALS:
        jp = paper_dir / rel
        pr = _probe_lstat_rel(root, f"state/paper/{rel}")
        if pr["error"] is not None:
            fault_errors.append(f"journal_probe_error:state/paper/{rel}({pr['error']})")
        elif pr["present"]:
            jdata, jerr = _read_json_strict(jp)
            if jerr is not None:
                fault_errors.append(f"journal_corrupt:state/paper/{rel}({jerr})")
            else:
                pending_journals.append({"path": f"state/paper/{rel}", "state": "PENDING_UNRECONCILED"})

    # Check EVM live_pending_tx_*.json and Solana/Meme live_journal/*.json + atom_bid_journal.json integrity
    if paper_probe["is_dir"]:
        try:
            subdirs = sorted(os.listdir(paper_dir))
        except OSError:
            subdirs = []
        for sub in subdirs:
            sub_path = paper_dir / sub
            sp = _probe_lstat(sub_path)
            if not sp["is_dir"]:
                continue
            try:
                sub_entries = sorted(os.listdir(sub_path))
            except OSError:
                continue
            for fname in sub_entries:
                if fname.startswith("live_pending_tx_") and fname.endswith(".json"):
                    fp = sub_path / fname
                    pr = _probe_lstat(fp)
                    masked_name = _ETH_ADDR_40_RE.sub(lambda m: mask_eth_address(m.group(0)), fname)
                    if pr["error"] is not None:
                        fault_errors.append(f"journal_probe_error:state/paper/{sub}/{masked_name}({pr['error']})")
                    elif pr["present"]:
                        _jd, jerr = _read_json_strict(fp)
                        if jerr is not None:
                            fault_errors.append(f"journal_corrupt:state/paper/{sub}/{masked_name}({jerr})")
                        else:
                            pending_journals.append({"path": f"state/paper/{sub}/{masked_name}", "state": "PENDING_UNRECONCILED"})
                elif fname == "atom_bid_journal.json":
                    fp = sub_path / fname
                    _jd, jerr = _read_json_strict(fp)
                    if jerr is not None:
                        fault_errors.append(f"journal_corrupt:state/paper/{sub}/{fname}({jerr})")
                elif fname == "live_journal":
                    jdir = sub_path / fname
                    jdp = _probe_lstat(jdir)
                    if jdp["error"] is not None:
                        fault_errors.append(f"journal_dir_error:state/paper/{sub}/live_journal({jdp['error']})")
                    elif jdp["is_dir"]:
                        try:
                            jfiles = sorted(os.listdir(jdir))
                        except OSError as exc:
                            fault_errors.append(f"journal_dir_listdir:state/paper/{sub}/live_journal({type(exc).__name__})")
                            jfiles = []
                        for jf in jfiles:
                            if not jf.endswith(".json"):
                                continue
                            jdata, jerr = _read_json_strict(jdir / jf)
                            label_sig = f"{jf[:6]}...{jf[-9:]}" if len(jf) > 20 else jf
                            if jerr is not None or not isinstance(jdata, dict):
                                fault_errors.append(f"journal_corrupt:state/paper/{sub}/live_journal/{label_sig}({jerr or 'not_object'})")
                            else:
                                st_val = str(jdata.get("status") or jdata.get("state") or "PENDING").upper()
                                if st_val not in _SOL_JOURNAL_TERMINAL_STATES:
                                    pending_journals.append({
                                        "path": f"state/paper/{sub}/live_journal/{label_sig}",
                                        "state": st_val,
                                    })

    if active_halts:
        owner_actions.append(f"Stage 1: Inspect and explicitly clear active HALT file(s) before arming: {', '.join(active_halts)}.")
    if signer_locks:
        owner_actions.append(f"Stage 1: Verify active signer lock holder(s) ({len(signer_locks)}) before starting a second keeper.")
    if pending_journals:
        owner_actions.append(f"Stage 1: Reconcile {len(pending_journals)} pending pre-send journal(s) on-chain before resuming live sends.")

    if fault_errors:
        status = STATUS_FAIL
        detail = f"Fail-closed state/paper fault ({len(fault_errors)}): {'; '.join(fault_errors[:4])}"
    elif active_halts or signer_locks or pending_journals:
        status = STATUS_WARN
        detail = (
            f"Active runtime locks/halts detected: halts={len(active_halts)}, "
            f"signer_locks={len(signer_locks)}, pending_journals={len(pending_journals)}"
        )
    else:
        status = STATUS_PASS
        detail = (
            f"0 active HALTs ({len(halt_rels)} probed), 0 active signer locks, 0 pending pre-send journals"
            + (" (state/paper clean/absent)" if not paper_probe["present"] else "")
        )

    return _make_check(
        "s1_state_halts_locks_journals",
        "Stage 1 HALTs, Signer Locks & Pending Journals (lstat)",
        status,
        detail,
        {
            "paper_dir_present": paper_probe["present"],
            "halts_probed": len(halt_rels),
            "active_halts": active_halts,
            "active_signer_locks": signer_locks,
            "pending_journals": pending_journals,
            "fault_errors": fault_errors,
        },
    )


def _extract_gas_balance_decimal(
    payload: Mapping[str, Any],
    *,
    decimals: int,
    asset: str,
) -> tuple[Decimal | None, bool, str | None]:
    """Return (balance_decimal_or_None, was_present, error_or_None) using exact Decimal."""
    scale = Decimal(10) ** decimals
    for key in _GAS_BASE_KEYS:
        if key in payload and payload[key] is not None:
            raw = payload[key]
            if isinstance(raw, bool):
                return None, True, f"invalid_bool:{key}"
            if isinstance(raw, int):
                if raw < 0:
                    return None, True, f"negative:{key}"
                return Decimal(raw) / scale, True, None
            if isinstance(raw, str) and re.fullmatch(r"\d{1,78}", raw.strip()):
                return Decimal(raw.strip()) / scale, True, None
            return None, True, f"invalid_base_units:{key}"

    for key in _GAS_DECIMAL_KEYS:
        if key in payload and payload[key] is not None:
            dec = _parse_decimal(payload[key])
            if dec is None or dec < 0:
                return None, True, f"invalid_decimal:{key}"
            return dec, True, None

    gas_obj = payload.get("gas")
    if isinstance(gas_obj, Mapping) and gas_obj.get("balance") is not None:
        dec = _parse_decimal(gas_obj.get("balance"))
        if dec is None or dec < 0:
            return None, True, "invalid_decimal:gas.balance"
        return dec, True, None

    gas_bals = payload.get("gas_balances")
    if isinstance(gas_bals, Mapping) and asset in gas_bals and gas_bals[asset] is not None:
        dec = _parse_decimal(gas_bals[asset])
        if dec is None or dec < 0:
            return None, True, f"invalid_decimal:gas_balances.{asset}"
        return dec, True, None

    return None, False, None


def _is_status_live_armed(payload: Mapping[str, Any]) -> bool:
    if payload.get("armed") is True or payload.get("live_armed") is True or payload.get("liveArmed") is True:
        return True
    mode = str(payload.get("mode") or "").upper()
    return "LIVE_ARMED" in mode and "DRY_RUN" not in mode and "DISARMED" not in mode


def _check_s1_operator_gas_floats(root: Path, owner_actions: list[str]) -> tuple[dict[str, Any], bool]:
    paper_dir = root / "state" / "paper"
    probes = [
        {
            "id": b["id"],
            "rel": f"state/paper/{b['state_dir']}/{b['status_file']}",
            "gas_asset": b["gas_asset"],
            "gas_decimals": b["gas_decimals"],
            "gas_floor": b["gas_floor"],
            "bond_floor": None,
        }
        for b in STAGE1_CORE_BOTS
        if b["status_file"] == "keeper_status.json"
    ] + [
        {
            "id": x["id"],
            "rel": f"state/paper/{x['state_dir']}/{x['status_file']}",
            "gas_asset": x["gas_asset"],
            "gas_decimals": x["gas_decimals"],
            "gas_floor": x["gas_floor"],
            "bond_floor": x["bond_floor"],
        }
        for x in STAGE1_EXTRA_GAS_PROBES
    ]

    results: list[dict[str, Any]] = []
    fail_reasons: list[str] = []
    warn_reasons: list[str] = []
    any_s1_armed = False
    reported_count = 0

    for spec in probes:
        fp = root / spec["rel"]
        pr = _probe_lstat_rel(root, spec["rel"])
        if pr["error"] is not None:
            fail_reasons.append(f"{spec['id']}:status_probe_error({pr['error']})")
            results.append({
                "bot": spec["id"],
                "asset": spec["gas_asset"],
                "floor": _fmt_decimal(spec["gas_floor"]),
                "observed": None,
                "status": "CORRUPT_FAIL_CLOSED",
            })
            continue
        if not pr["present"]:
            results.append({
                "bot": spec["id"],
                "asset": spec["gas_asset"],
                "floor": _fmt_decimal(spec["gas_floor"]),
                "observed": None,
                "status": "ABSENT_DISARMED",
            })
            continue
        data, err = _read_json_strict(fp)
        if err is not None or not isinstance(data, dict):
            fail_reasons.append(f"{spec['id']}:status_corrupt({err or 'not_object'})")
            results.append({
                "bot": spec["id"],
                "asset": spec["gas_asset"],
                "floor": _fmt_decimal(spec["gas_floor"]),
                "observed": None,
                "status": "CORRUPT_FAIL_CLOSED",
            })
            continue

        armed = _is_status_live_armed(data)
        if armed:
            any_s1_armed = True
        bal, present, bal_err = _extract_gas_balance_decimal(
            data,
            decimals=spec["gas_decimals"],
            asset=spec["gas_asset"],
        )
        if bal_err is not None:
            fail_reasons.append(f"{spec['id']}:{bal_err}")
            results.append({
                "bot": spec["id"],
                "asset": spec["gas_asset"],
                "floor": _fmt_decimal(spec["gas_floor"]),
                "observed": None,
                "armed": armed,
                "status": "INVALID_TELEMETRY_FAIL_CLOSED",
            })
            continue

        if not present or bal is None:
            if armed:
                fail_reasons.append(f"{spec['id']}:missing_gas_telemetry_while_armed")
                row_status = "MISSING_TELEMETRY_ARMED_FAIL"
            else:
                row_status = "UNREPORTED_PAPER"
            results.append({
                "bot": spec["id"],
                "asset": spec["gas_asset"],
                "floor": _fmt_decimal(spec["gas_floor"]),
                "observed": None,
                "armed": armed,
                "status": row_status,
            })
            continue

        reported_count += 1
        below_floor = bal < spec["gas_floor"]
        row: dict[str, Any] = {
            "bot": spec["id"],
            "asset": spec["gas_asset"],
            "floor": _fmt_decimal(spec["gas_floor"]),
            "observed": _fmt_decimal(bal),
            "armed": armed,
            "status": "OK" if not below_floor else ("BELOW_FLOOR_ARMED" if armed else "BELOW_FLOOR_DISARMED"),
        }
        if below_floor:
            msg = f"{spec['id']}={_fmt_decimal(bal)} {spec['gas_asset']} < floor {_fmt_decimal(spec['gas_floor'])}"
            if armed:
                fail_reasons.append(msg)
            else:
                warn_reasons.append(msg)

        # RedStone Atom adapter bond float check (exact Decimal)
        if spec["bond_floor"] is not None:
            bond_raw = data.get("bondBalanceWei")
            if bond_raw is not None:
                if isinstance(bond_raw, bool) or not (
                    (isinstance(bond_raw, int) and bond_raw >= 0)
                    or (isinstance(bond_raw, str) and re.fullmatch(r"\d{1,78}", bond_raw.strip()))
                ):
                    fail_reasons.append(f"{spec['id']}:invalid_bondBalanceWei")
                    row["bond_status"] = "INVALID_BOND_TELEMETRY"
                else:
                    bond_dec = Decimal(str(bond_raw).strip()) / (Decimal(10) ** 18)
                    row["bond_observed"] = _fmt_decimal(bond_dec)
                    row["bond_floor"] = _fmt_decimal(spec["bond_floor"])
                    if bond_dec < spec["bond_floor"]:
                        bmsg = f"{spec['id']}_bond={_fmt_decimal(bond_dec)} HYPE < floor {_fmt_decimal(spec['bond_floor'])}"
                        if armed:
                            fail_reasons.append(bmsg)
                        else:
                            warn_reasons.append(bmsg)
                        row["bond_status"] = "BOND_BELOW_FLOOR"
                    else:
                        row["bond_status"] = "OK"
            elif armed:
                fail_reasons.append(f"{spec['id']}:missing_bondBalanceWei_while_armed")
                row["bond_status"] = "MISSING_BOND_ARMED"

        results.append(row)

    if reported_count == 0 and not fail_reasons:
        owner_actions.append(
            "Stage 1: Fund hot operator gas floats above floors before arming (HYPE >= 0.5, SUI >= 2.0, ETH >= 0.05, SOL >= 0.5; Atom gas >= 0.05 HYPE + bond >= 0.1 HYPE)."
        )
    elif warn_reasons:
        owner_actions.append(f"Stage 1: Top up low operator gas/bond float(s): {'; '.join(warn_reasons)}.")

    if fail_reasons:
        status = STATUS_FAIL
        detail = f"Gas float failure ({len(fail_reasons)}): {'; '.join(fail_reasons[:4])}"
    elif warn_reasons:
        status = STATUS_WARN
        detail = f"Gas float below floor ({len(warn_reasons)}): {'; '.join(warn_reasons[:4])}"
    else:
        status = STATUS_PASS
        detail = (
            f"{reported_count}/{len(probes)} status files reported gas >= floor (exact Decimal)"
            if reported_count > 0
            else f"0/{len(probes)} live status files present (disarmed checkout; floors: HYPE>=0.5, SUI>=2.0, ETH>=0.05, SOL>=0.5)"
        )

    return (
        _make_check(
            "s1_operator_gas_floats",
            "Stage 1 Operator Gas & Atom Bond Floats (Decimal)",
            status,
            detail,
            {
                "probed": len(probes),
                "reported": reported_count,
                "any_stage1_armed": any_s1_armed,
                "bots": results,
                "warn_reasons": warn_reasons,
                "fail_reasons": fail_reasons,
            },
        ),
        any_s1_armed,
    )


def _check_s1_rust_acceleration(root: Path, *, stage1_armed: bool, owner_actions: list[str]) -> dict[str, Any]:
    errors: list[str] = []
    required_rust_files = (
        "apex/core_bridge.py",
        "rust/apex-core/Cargo.toml",
        "rust/apex-napi/Cargo.toml",
        "rust/apex-napi/index.mjs",
        "rust/apex-napi/fleet_twins.mjs",
    )
    missing_rust = [rel for rel in required_rust_files if not _probe_lstat(root / rel)["is_file"]]
    if missing_rust:
        errors.append(f"missing_rust_files:{','.join(missing_rust)}")

    # Count declared kernels in rust/apex-napi/index.mjs + fleet_twins.mjs (expected 16)
    napi_kernel_count = 0
    napi_idx, idx_err = _read_text_regular(root / "rust/apex-napi/index.mjs")
    twins_txt, twins_err = _read_text_regular(root / "rust/apex-napi/fleet_twins.mjs")
    if idx_err is None and napi_idx is not None:
        m_k = re.search(r"export\s+const\s+KERNELS\s*=\s*Object\.freeze\(\[(.*?)\]\);", napi_idx, re.DOTALL)
        if m_k:
            napi_kernel_count += len(re.findall(r'"[a-z0-9_]+"', m_k.group(1)))
    if twins_err is None and twins_txt is not None:
        m_f = re.search(r"export\s+const\s+FLEET_KERNELS\s*=\s*Object\.freeze\(\[(.*?)\]\);", twins_txt, re.DOTALL)
        if m_f:
            napi_kernel_count += len(re.findall(r'"[a-z0-9_]+"', m_f.group(1)))
    if not missing_rust and napi_kernel_count < 16:
        errors.append(f"expected_16_napi_kernels_got_{napi_kernel_count}")

    # Check Python apex_core via apex.core_bridge
    py_bridge_ok = False
    py_core_available = False
    py_core_version: str | None = None
    py_error: str | None = None
    try:
        import apex.core_bridge as _cb

        py_bridge_ok = True
        py_core_available = bool(_cb.available())
        py_core_version = _cb.version()
    except Exception as exc:
        py_error = f"{type(exc).__name__}: {str(exc)[:120]}"
        errors.append(f"core_bridge_import_failed:{py_error}")

    # Probe Node rust/apex-napi native binary candidates
    napi_dir = root / "rust" / "apex-napi"
    napi_candidates: list[Path] = []
    if napi_dir.is_dir():
        for name in (
            "apex_napi.node",
            "apex_napi.win32-x64.node",
            "apex_napi.linux-x64.node",
            "apex_napi.linux-arm64.node",
            "apex_napi.darwin-arm64.node",
            "apex_napi.darwin-x64.node",
        ):
            napi_candidates.append(napi_dir / name)
        for rel_bin in (
            "target/release/apex_napi.node",
            "target/release/apex_napi.dll",
            "target/release/libapex_napi.so",
            "target/release/libapex_napi.dylib",
        ):
            napi_candidates.append(napi_dir / rel_bin)
        # Also detect any *.node or apex_napi.dll in rust/apex-napi or rust/target/release
        for glob_base in (napi_dir, root / "rust" / "target" / "release"):
            if glob_base.is_dir():
                for pat in ("*.node", "apex_napi.dll", "libapex_napi.so", "libapex_napi.dylib"):
                    for p in sorted(glob_base.glob(pat)):
                        if p not in napi_candidates:
                            napi_candidates.append(p)

    found_napi_rel: str | None = None
    for cand in napi_candidates:
        pr = _probe_lstat(cand)
        if pr["is_file"]:
            try:
                found_napi_rel = cand.relative_to(root).as_posix()
            except ValueError:
                found_napi_rel = cand.name
            break

    if not found_napi_rel:
        owner_actions.append(
            "Stage 1: Build Node native Rust addon (`cargo build --release --manifest-path rust/apex-napi/Cargo.toml`) or deploy via `deploy/Dockerfile` `fleet` target before arming Solana/Stage 1 speed bots."
        )
    if not py_core_available:
        owner_actions.append(
            "Stage 1/2: Build Python Rust core (`python -m apex.rust_build`) on production host for native HL rounding & speed kernels."
        )

    if errors:
        status = STATUS_FAIL
        detail = f"Rust acceleration bridge error: {'; '.join(errors)}"
    elif stage1_armed and not found_napi_rel:
        status = STATUS_WARN
        detail = f"Python apex_core={'v' + str(py_core_version) if py_core_available else 'FALLBACK'}; Node apex-napi binary missing while Stage 1 armed"
    else:
        status = STATUS_PASS
        py_tag = f"loaded(v{py_core_version})" if py_core_available else "python-fallback"
        node_tag = f"present({found_napi_rel})" if found_napi_rel else "not-built-in-checkout(Docker fleet builds it)"
        detail = f"Python apex_core={py_tag} | Node apex-napi={node_tag} | {napi_kernel_count}/16 kernels declared"

    return _make_check(
        "s1_rust_acceleration",
        "Rust Acceleration (Python apex_core + Node apex-napi)",
        status,
        detail,
        {
            "python_bridge_imported": py_bridge_ok,
            "python_apex_core_available": py_core_available,
            "python_apex_core_version": py_core_version,
            "node_apex_napi_binary_present": found_napi_rel is not None,
            "node_apex_napi_binary_path": found_napi_rel,
            "napi_kernel_count": napi_kernel_count,
            "errors": errors,
        },
    )


def _check_s1_deploy_hardening(root: Path) -> dict[str, Any]:
    errors: list[str] = []

    # 1. .dockerignore has **/.env*
    di_text, di_err = _read_text_regular(root / ".dockerignore")
    di_has_env_deny = False
    if di_err is not None or di_text is None:
        errors.append(f".dockerignore:{di_err}")
    else:
        lines = [ln.strip() for ln in di_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        di_has_env_deny = "**/.env*" in lines
        if not di_has_env_deny:
            errors.append(".dockerignore_missing_**/.env*")

    # 2. deploy/compose.yml has zero ./mev_bot: / ../mev_bot: bind mounts & APEX_FLEET_LIVE_ARMED: "0"
    comp_text, comp_err = _read_text_regular(root / "deploy/compose.yml")
    mev_bind_mounts: list[int] = []
    compose_fleet_disarmed = False
    if comp_err is not None or comp_text is None:
        errors.append(f"deploy/compose.yml:{comp_err}")
    else:
        for lineno, raw_line in enumerate(comp_text.splitlines(), 1):
            code = raw_line.split("#", 1)[0]
            if not code.strip():
                continue
            if _COMPOSE_MEV_MOUNT_RE.search(code) or _COMPOSE_MEV_SOURCE_RE.search(code):
                mev_bind_mounts.append(lineno)
            if re.search(r"""^\s*APEX_FLEET_LIVE_ARMED\s*:\s*["']0["']\s*$""", code):
                compose_fleet_disarmed = True
        if mev_bind_mounts:
            errors.append(f"compose_has_mev_bot_bind_mount_lines:{mev_bind_mounts}")
        if not compose_fleet_disarmed:
            errors.append("compose_missing_APEX_FLEET_LIVE_ARMED_0")

    # 3. deploy/systemd/apex-mev-fleet.service uses /usr/bin/env node & APEX_FLEET_LIVE_ARMED=0
    svc_rel = "deploy/systemd/apex-mev-fleet.service"
    svc_text, svc_err = _read_text_regular(root / svc_rel)
    svc_uses_env_node = False
    svc_disarmed = False
    if svc_err is not None or svc_text is None:
        errors.append(f"{svc_rel}:{svc_err}")
    else:
        for raw_line in svc_text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("ExecStart=") and "/usr/bin/env node" in line:
                svc_uses_env_node = True
            if line == "Environment=APEX_FLEET_LIVE_ARMED=0":
                svc_disarmed = True
        if not svc_uses_env_node:
            errors.append("systemd_service_missing_ExecStart_/usr/bin/env_node")
        if not svc_disarmed:
            errors.append("systemd_service_missing_APEX_FLEET_LIVE_ARMED=0")

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        ".dockerignore (**/.env*), compose.yml (0 mev_bot mounts, APEX_FLEET_LIVE_ARMED='0'), systemd (/usr/bin/env node, disarmed) verified"
        if not errors
        else f"Deploy hardening invariant failure: {'; '.join(errors)}"
    )
    return _make_check(
        "s1_deploy_hardening",
        "Docker & Systemd Hardening Invariants",
        status,
        detail,
        {
            "dockerignore_env_deny": di_has_env_deny,
            "compose_mev_bot_mount_lines": mev_bind_mounts,
            "compose_fleet_disarmed": compose_fleet_disarmed,
            "systemd_uses_env_node": svc_uses_env_node,
            "systemd_fleet_disarmed": svc_disarmed,
            "errors": errors,
        },
    )


# ---------------------------------------------------------------------------
# Stage 2 Evaluators — Funded Hyperliquid Mainnet, Carry & Weekend Fade
# ---------------------------------------------------------------------------

def _check_s2_arm_posture(root: Path, owner_actions: list[str]) -> tuple[dict[str, Any], bool]:
    errors: list[str] = []
    warnings: list[str] = []
    mainnet_arm_path = root / "state" / "mainnet" / "ARMED"
    carry_arm_path = root / "state" / "carry" / "ARMED"

    m_probe = _probe_lstat_rel(root, "state/mainnet/ARMED")
    c_probe = _probe_lstat_rel(root, "state/carry/ARMED")
    m_halt_probe = _probe_lstat_rel(root, "state/mainnet/HALT")
    m_flatten_probe = _probe_lstat_rel(root, "state/mainnet/FLATTEN")

    mainnet_armed = False
    carry_armed = False

    if m_probe["error"] is not None:
        errors.append(f"state/mainnet/ARMED:{m_probe['error']}")
    elif m_probe["present"]:
        if not m_probe["is_file"]:
            errors.append("state/mainnet/ARMED:not_regular_file")
        else:
            mdata, merr = _read_json_strict(mainnet_arm_path)
            if merr is not None or not isinstance(mdata, dict):
                errors.append(f"state/mainnet/ARMED:invalid_receipt({merr or 'not_json_object'})")
            else:
                mainnet_armed = True

    if c_probe["error"] is not None:
        errors.append(f"state/carry/ARMED:{c_probe['error']}")
    elif c_probe["present"]:
        if not c_probe["is_file"]:
            errors.append("state/carry/ARMED:not_regular_file")
        else:
            ctext, cerr = _read_text_regular(carry_arm_path)
            if cerr is not None or ctext is None:
                errors.append(f"state/carry/ARMED:{cerr}")
            else:
                stripped = ctext.strip()
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped, parse_constant=_reject_json_constant)
                        if not isinstance(parsed, dict):
                            errors.append("state/carry/ARMED:not_json_object")
                        else:
                            carry_armed = True
                    except ValueError as exc:
                        errors.append(f"state/carry/ARMED:corrupt_json({str(exc)[:80]})")
                else:
                    carry_armed = True

    for rel, pr in (("state/mainnet/HALT", m_halt_probe), ("state/mainnet/FLATTEN", m_flatten_probe)):
        if pr["error"] is not None:
            errors.append(f"{rel}:{pr['error']}")
        elif pr["present"]:
            warnings.append(f"{rel}_PRESENT")

    if not mainnet_armed and not errors:
        owner_actions.append(
            "Stage 2: Deposit liquid capital, run live DR1-DR9 drills + fresh `python -m apex.live.mainnet --dry-run`, then explicitly create `state/mainnet/ARMED` via Control Center."
        )
    if warnings:
        owner_actions.append(f"Stage 2: Active mainnet kill-switch flag(s) present: {', '.join(warnings)}.")

    if errors:
        status = STATUS_FAIL
        detail = f"Stage 2 ARM/halt file fault: {'; '.join(errors)}"
    elif warnings:
        status = STATUS_WARN
        m_label = "ARMED" if mainnet_armed else "DISARMED"
        c_label = "ARMED" if carry_armed else "DISARMED"
        detail = f"state/mainnet/ARMED={m_label} | state/carry/ARMED={c_label} | active flags: {', '.join(warnings)}"
    else:
        status = STATUS_PASS
        m_label = "ARMED" if mainnet_armed else "DISARMED"
        c_label = "ARMED" if carry_armed else "DISARMED"
        detail = f"state/mainnet/ARMED={m_label} | state/carry/ARMED={c_label}"

    return (
        _make_check(
            "s2_arm_posture",
            "Stage 2 ARM Posture (Mainnet & Carry)",
            status,
            detail,
            {
                "mainnet_armed": mainnet_armed,
                "carry_armed": carry_armed,
                "mainnet_halt_present": bool(m_halt_probe["present"] and m_halt_probe["error"] is None),
                "mainnet_flatten_present": bool(m_flatten_probe["present"] and m_flatten_probe["error"] is None),
                "warnings": warnings,
                "errors": errors,
            },
        ),
        mainnet_armed or carry_armed,
    )


def _parse_oms_switches_ast(path: Path) -> tuple[dict[str, bool] | None, str | None]:
    """Read apex/live/oms_switches.py strictly via AST (ZERO runtime import of apex.live!)."""
    text, err = _read_text_regular(path)
    if err is not None or text is None:
        return None, err or "unreadable"
    try:
        tree = ast.parse(text, filename="apex/live/oms_switches.py")
    except SyntaxError as exc:
        return None, f"syntax_error:{exc.msg}"

    switches: dict[str, bool] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            val = stmt.value
            if isinstance(val, ast.Constant) and type(val.value) is bool:
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        switches[tgt.id] = val.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            if isinstance(stmt.value, ast.Constant) and type(stmt.value.value) is bool:
                switches[stmt.target.id] = stmt.value.value
    return switches, None


def _check_s2_oms_switches_posture(root: Path) -> dict[str, Any]:
    oms_path = root / "apex" / "live" / "oms_switches.py"
    switches, err = _parse_oms_switches_ast(oms_path)
    if err is not None or switches is None:
        return _make_check(
            "s2_oms_switches_posture",
            "OMS Switches Launch Posture (Pure AST 19/21)",
            STATUS_FAIL,
            f"apex/live/oms_switches.py AST parse failed: {err}",
            {"error": err},
        )

    drift = _golive_preflight.launch_posture_drift(switches)
    all_names = _golive_preflight.ALL_OMS_SWITCHES
    missing_names = [n for n in all_names if n not in switches]
    on_count = sum(1 for n in all_names if switches.get(n) is True)
    expected_on = len(_golive_preflight.LAUNCH_POSTURE_ON)

    ok = drift["matches"] and not missing_names and on_count == expected_on
    status = STATUS_PASS if ok else STATUS_FAIL
    detail = (
        f"{on_count}/{len(all_names)} ON (exact match with owner 2026-12-01 LAUNCH_POSTURE_ON; STAGGER_FULL_PASS & TESTNET_HALT_PER_ORDER OFF)"
        if ok
        else (
            f"OMS posture drift: on={on_count}/{len(all_names)}, "
            f"unexpected_on={drift['unexpected_on']}, unexpected_off={drift['unexpected_off']}, missing={missing_names}"
        )
    )
    return _make_check(
        "s2_oms_switches_posture",
        "OMS Switches Launch Posture (Pure AST 19/21)",
        status,
        detail,
        {
            "total_switches": len(all_names),
            "on_count": on_count,
            "expected_on_count": expected_on,
            "matches_launch_posture": drift["matches"],
            "unexpected_on": drift["unexpected_on"],
            "unexpected_off": drift["unexpected_off"],
            "missing_switches": missing_names,
        },
    )


def _check_s2_core_money_path_and_carry(root: Path) -> dict[str, Any]:
    missing_core = [rel for rel in STAGE2_CORE_MONEY_PATH_FILES if not _probe_lstat(root / rel)["is_file"]]
    missing_carry = [rel for rel in STAGE2_CARRY_EXEC_REQUIRED if not _probe_lstat(root / rel)["is_file"]]
    missing_support = [rel for rel in STAGE2_SUPPORT_MODULES if not _probe_lstat(root / rel)["is_file"]]

    all_missing = missing_core + missing_carry + missing_support
    status = STATUS_FAIL if all_missing else STATUS_PASS
    detail = (
        f"16/16 Lane B core money-path files, {len(STAGE2_CARRY_EXEC_REQUIRED)}/{len(STAGE2_CARRY_EXEC_REQUIRED)} carry_exec modules, "
        f"preflight & DR verifier present"
        if not all_missing
        else f"Missing Stage 2 files ({len(all_missing)}): {', '.join(all_missing[:6])}"
    )
    return _make_check(
        "s2_core_money_path_and_carry",
        "Stage 2 Core Money Path (16 Files), Carry Exec & Verifiers",
        status,
        detail,
        {
            "core_files_present": len(STAGE2_CORE_MONEY_PATH_FILES) - len(missing_core),
            "core_files_expected": len(STAGE2_CORE_MONEY_PATH_FILES),
            "missing_core": missing_core,
            "missing_carry_exec": missing_carry,
            "missing_support": missing_support,
        },
    )


# ---------------------------------------------------------------------------
# Stage 3 Evaluators — 7-Rail Universal Fleet, Control Center & Governance
# ---------------------------------------------------------------------------

def _extract_top_level_constants(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read literal top-level module constants via pure AST without executing or importing the file."""
    text, err = _read_text_regular(path)
    if err is not None or text is None:
        return None, err or "unreadable"
    try:
        tree = ast.parse(text, filename=path.as_posix())
    except SyntaxError as exc:
        return None, f"syntax_error:{exc.msg}"

    found: dict[str, Any] = {}
    for stmt in tree.body:
        targets: list[str] = []
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            targets = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val_node = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            targets = [stmt.target.id]
            val_node = stmt.value
        if not targets or val_node is None:
            continue
        try:
            literal = ast.literal_eval(val_node)
        except (ValueError, TypeError):
            continue
        for name in targets:
            found[name] = literal
    return found, None


def _check_s3_fleet_and_control_center(root: Path, owner_actions: list[str]) -> dict[str, Any]:
    errors: list[str] = []

    # 1. Pure-AST inspection of the 3 Stage 3 fleet rails modules (ZERO apex.live import!)
    fleet_specs = (
        ("apex/live/universal_fleet_launcher.py", {"LIVE_ORDER_CAPABLE": False, "TESTNET_ALLOWED": False}, True),
        ("apex/live/mainnet_fleet_wiring.py", {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY": True, "TESTNET_ALLOWED": False}, False),
        ("apex/live/top_profit_live_dispatcher.py", {"LIVE_ORDER_CAPABLE": False, "STRICT_MAINNET_ONLY": True, "TESTNET_ALLOWED": False}, False),
    )
    rail_count = 0
    for rel, expected_consts, check_rails in fleet_specs:
        consts, err = _extract_top_level_constants(root / rel)
        if err is not None or consts is None:
            errors.append(f"{rel}:{err}")
            continue
        for k, exp_v in expected_consts.items():
            if consts.get(k) is not exp_v:
                errors.append(f"{rel}:{k}={consts.get(k)!r}!=expected({exp_v!r})")
        if check_rails:
            rails = consts.get("VENUE_RAILS")
            if isinstance(rails, tuple) and len(rails) == 7:
                rail_count = len(rails)
            else:
                errors.append(f"{rel}:VENUE_RAILS_count!=7")

    # 2. Control Center server, version.py, and sw.js SHELL lockstep
    if not _probe_lstat(root / "apex/app/server.py")["is_file"]:
        errors.append("apex/app/server.py:missing")

    ver_consts, ver_err = _extract_top_level_constants(root / "apex/app/version.py")
    cc_version: str | None = None
    cc_shell: str | None = None
    sw_shell: str | None = None
    if ver_err is not None or ver_consts is None:
        errors.append(f"apex/app/version.py:{ver_err}")
    else:
        cc_version = ver_consts.get("VERSION") if isinstance(ver_consts.get("VERSION"), str) else None
        cc_shell = ver_consts.get("SHELL") if isinstance(ver_consts.get("SHELL"), str) else None
        if not cc_version or not cc_shell:
            errors.append("apex/app/version.py:missing_VERSION_or_SHELL")

    sw_text, sw_err = _read_text_regular(root / "apex/app/static/sw.js")
    if sw_err is not None or sw_text is None:
        errors.append(f"apex/app/static/sw.js:{sw_err}")
    else:
        m_sh = re.search(r"""\bconst\s+SHELL\s*=\s*["']([^"']+)["']""", sw_text)
        sw_shell = m_sh.group(1) if m_sh else None
        if not sw_shell:
            errors.append("sw.js:missing_SHELL")
        elif cc_shell and sw_shell != cc_shell:
            errors.append(f"shell_lockstep_mismatch:version.py={cc_shell},sw.js={sw_shell}")

    if not errors:
        owner_actions.append(
            "Stage 3: 7-rail universal fleet ships standalone & disarmed (`LIVE_ORDER_CAPABLE=False`); wire and arm per-rail (`LIVE_MAINNET_CANARY` $15-$50/order) only via owner-approved Lane B review."
        )

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        f"7-rail fleet (universal_fleet_launcher, mainnet_fleet_wiring, top_profit_live_dispatcher) disarmed & mainnet-only | "
        f"Control Center v{cc_version} ({cc_shell}) lockstep OK"
        if not errors
        else f"Stage 3 fleet/Control Center failure: {'; '.join(errors)}"
    )
    return _make_check(
        "s3_fleet_and_control_center",
        "Stage 3 7-Rail Fleet & Control Center Lockstep",
        status,
        detail,
        {
            "venue_rails_count": rail_count,
            "control_center_version": cc_version,
            "control_center_shell": cc_shell,
            "sw_shell": sw_shell,
            "errors": errors,
        },
    )


def _extract_lane_guard_sets(path: Path) -> tuple[frozenset[str] | None, tuple[str, ...] | None, str | None]:
    """Parse LANE_B_EXACT and LANE_B_PREFIXES from scripts/check_lane_guard.py via pure AST."""
    text, err = _read_text_regular(path)
    if err is not None or text is None:
        return None, None, err or "unreadable"
    try:
        tree = ast.parse(text, filename="scripts/check_lane_guard.py")
    except SyntaxError as exc:
        return None, None, f"syntax_error:{exc.msg}"

    exact: frozenset[str] | None = None
    prefixes: tuple[str, ...] | None = None
    for stmt in tree.body:
        name: str | None = None
        val_node: ast.AST | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, val_node = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            name, val_node = stmt.target.id, stmt.value
        if name == "LANE_B_EXACT" and val_node is not None:
            # Supports frozenset({...}) or set literal
            inner = val_node.args[0] if (isinstance(val_node, ast.Call) and val_node.args) else val_node
            try:
                raw = ast.literal_eval(inner)
                if isinstance(raw, (set, frozenset, list, tuple)):
                    exact = frozenset(str(x) for x in raw)
            except (ValueError, TypeError):
                return None, None, "failed_to_parse_LANE_B_EXACT"
        elif name == "LANE_B_PREFIXES" and val_node is not None:
            try:
                raw = ast.literal_eval(val_node)
                if isinstance(raw, (tuple, list)):
                    prefixes = tuple(str(x) for x in raw)
            except (ValueError, TypeError):
                return None, None, "failed_to_parse_LANE_B_PREFIXES"

    if exact is None or prefixes is None:
        return None, None, "missing_LANE_B_EXACT_or_LANE_B_PREFIXES"
    return exact, prefixes, None


def _split_codeowners_line(line: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] == " ":
            cur.append("\\ ")
            i += 2
        elif ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    if cur:
        tokens.append("".join(cur))
    return tokens


def _codeowners_last_match(rules: Sequence[tuple[str, list[str]]], path: str) -> tuple[str, list[str]] | None:
    hit: tuple[str, list[str]] | None = None
    for pattern, owners in rules:
        lit = pattern.lstrip("/")
        if (pattern.endswith("/") and path.startswith(lit)) or path == lit or path.startswith(lit + "/"):
            hit = (pattern, owners)
    return hit


def _check_s3_lane_guard_codeowners_parity(root: Path) -> dict[str, Any]:
    exact, prefixes, lg_err = _extract_lane_guard_sets(root / "scripts/check_lane_guard.py")
    if lg_err is not None or exact is None or prefixes is None:
        return _make_check(
            "s3_lane_guard_codeowners_parity",
            "Lane Guard <-> .github/CODEOWNERS Parity",
            STATUS_FAIL,
            f"scripts/check_lane_guard.py AST parse failed: {lg_err}",
            {"error": lg_err},
        )

    co_text, co_err = _read_text_regular(root / ".github/CODEOWNERS")
    if co_err is not None or co_text is None:
        return _make_check(
            "s3_lane_guard_codeowners_parity",
            "Lane Guard <-> .github/CODEOWNERS Parity",
            STATUS_FAIL,
            f".github/CODEOWNERS unreadable: {co_err}",
            {"error": co_err},
        )

    rules: list[tuple[str, list[str]]] = []
    invalid_rules: list[str] = []
    for raw in co_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = _split_codeowners_line(line)
        pattern = tokens[0].replace(r"\ ", " ")
        owners = tokens[1:]
        if not pattern.startswith("/") or any(c in pattern for c in "*?[!\\"):
            invalid_rules.append(f"unsupported_pattern:{pattern}")
        if not owners or not all(o.startswith("@") for o in owners):
            invalid_rules.append(f"missing_owner:{pattern}")
        rules.append((pattern, owners))

    probes = sorted(exact) + [f"{pref}codeowners_probe/new_file.py" for pref in prefixes]
    uncovered = [p for p in probes if _codeowners_last_match(rules, p) is None]

    errors = invalid_rules + ([f"uncovered({len(uncovered)}):{','.join(uncovered[:5])}"] if uncovered else [])
    if not rules:
        errors.append("empty_codeowners")

    status = STATUS_FAIL if errors else STATUS_PASS
    detail = (
        f"100% parity: {len(exact)} LANE_B_EXACT + {len(prefixes)} LANE_B_PREFIXES covered by {len(rules)} CODEOWNERS rules"
        if not errors
        else f"CODEOWNERS parity failure: {'; '.join(errors)}"
    )
    return _make_check(
        "s3_lane_guard_codeowners_parity",
        "Lane Guard <-> .github/CODEOWNERS Parity",
        status,
        detail,
        {
            "lane_b_exact_count": len(exact),
            "lane_b_prefix_count": len(prefixes),
            "codeowners_rules_count": len(rules),
            "uncovered": uncovered,
            "invalid_rules": invalid_rules,
        },
    )


def _check_s3_security_audit(root: Path, *, skip_audit: bool) -> dict[str, Any]:
    if skip_audit:
        return _make_check(
            "s3_security_audit",
            "Zero-Trust Security Audit (7/7)",
            STATUS_PASS,
            "Skipped via --skip-audit (run without --skip-audit for full 7/7 static security audit)",
            {"skipped": True},
        )

    report = _security_audit.run_audit(root)
    checks_map = report.get("checks") if isinstance(report.get("checks"), Mapping) else {}
    total_checks = len(checks_map)
    passed_checks = sum(1 for info in checks_map.values() if isinstance(info, Mapping) and info.get("passed") is True)
    findings = report.get("findings") if isinstance(report.get("findings"), list) else []
    ok = bool(report.get("ok")) and total_checks == 7 and passed_checks == 7 and len(findings) == 0

    status = STATUS_PASS if ok else STATUS_FAIL
    detail = (
        f"{passed_checks}/{total_checks} PASS, 0 violations"
        if ok
        else f"Security audit failed: {passed_checks}/{total_checks} passed, {len(findings)} violation(s)"
    )
    return _make_check(
        "s3_security_audit",
        "Zero-Trust Security Audit (7/7)",
        status,
        detail,
        {
            "skipped": False,
            "passed_checks": passed_checks,
            "total_checks": total_checks,
            "violations": len(findings),
            "failed_checks": sorted(
                k for k, info in checks_map.items() if not (isinstance(info, Mapping) and info.get("passed") is True)
            ),
        },
    )


def _check_s3_intafaced_three_plane_isolation(root: Path) -> dict[str, Any]:
    errors: list[str] = []

    adapter_rel = "apex/desk/intafaced_adapter.py"
    adapter_text, adapter_err = _read_text_regular(root / adapter_rel)
    if adapter_err is not None or adapter_text is None:
        errors.append(f"{adapter_rel}:{adapter_err}")
    else:
        for marker, label in (
            ("audit_three_plane_isolation", "missing_audit_three_plane_isolation"),
            ("PAPER_SHADOW_ONLY", "missing_PAPER_SHADOW_ONLY"),
            ("LIVE_ORDER_CAPABLE", "missing_LIVE_ORDER_CAPABLE"),
            ("unified", "missing_unified_mode_spec"),
            ("standard", "missing_standard_builder_mode_spec"),
            ("0.00025", "missing_perp_builder_fee_0.025pct"),
        ):
            if marker not in adapter_text:
                errors.append(f"intafaced_adapter:{label}")
        # Verify PAPER_SHADOW_ONLY=True and LIVE_ORDER_CAPABLE=False via AST
        consts, _ = _extract_top_level_constants(root / adapter_rel)
        if consts is not None:
            if consts.get("LIVE_ORDER_CAPABLE") is True:
                errors.append("intafaced_adapter:LIVE_ORDER_CAPABLE_must_be_False")
            if "PAPER_SHADOW_ONLY" in consts and consts.get("PAPER_SHADOW_ONLY") is not True:
                errors.append("intafaced_adapter:PAPER_SHADOW_ONLY_must_be_True")

    # Scan apex/live/*.py strictly as text to verify zero cross-contamination with Intafaced customer/builder plane
    live_dir = root / "apex" / "live"
    live_files_scanned = 0
    contamination_hits: list[str] = []
    if live_dir.is_dir():
        for p in sorted(live_dir.glob("*.py")):
            if not _probe_lstat(p)["is_file"]:
                continue
            live_files_scanned += 1
            txt, rerr = _read_text_regular(p)
            if rerr is not None or txt is None:
                continue
            rel = p.relative_to(root).as_posix()
            for tag, pat in _FORBIDDEN_INTAFACED_LIVE_PATTERNS:
                if pat.search(txt):
                    contamination_hits.append(f"{rel}:{tag}")
    if contamination_hits:
        errors.append(f"live_plane_contamination:{','.join(contamination_hits[:5])}")

    # If state/mainnet/config.json is present, confirm no builder/apex address collision (never echoing raw addresses)
    cfg_probe = _probe_lstat_rel(root, "state/mainnet/config.json")
    if cfg_probe["error"] is not None:
        errors.append(f"state/mainnet/config.json:{cfg_probe['error']}")
    elif cfg_probe["is_file"]:
        cfg_data, cfg_err = _read_json_strict(root / "state" / "mainnet" / "config.json")
        if cfg_err is None and isinstance(cfg_data, dict):
            acct = str(cfg_data.get("address") or cfg_data.get("account") or "").strip().lower()
            builder = str(cfg_data.get("builder_address") or cfg_data.get("intafaced_builder_address") or "").strip().lower()
            if acct and builder and acct == builder:
                errors.append("config_plane_collision:apex_account_equals_intafaced_builder")

    # W66: report what the isolation audit itself returns (W65 R-101, #650). The checks above are a static lint; they never prove
    # isolation, and the audit reports NOT_CHECKED for every plane it cannot verify (Hyperliquid entity links are read only by the
    # Stage 2 C04 arm-time check). A BREACH, a failed seal/invariant check or an audit that cannot run fails this check.
    audit_status: str | None = None
    audit_verdict: str | None = None
    plane_statuses: dict[str, str] = {}
    audit_violations: list[str] = []
    try:
        from apex.desk import intafaced_adapter as _ia  # local import: pure, paper-only, no I/O

        audit_doc = _ia.audit_three_plane_isolation()
        _sealed_ok, audit_verdict = _ia.verify_three_plane_audit_certificate(audit_doc)
        audit_status = str(audit_doc.get("isolation_status"))
        planes = audit_doc.get("plane_checks")
        if isinstance(planes, Mapping):
            plane_statuses = {str(k): str(v.get("status")) for k, v in planes.items() if isinstance(v, Mapping)}
        raw_violations = audit_doc.get("violations")
        audit_violations = [str(v) for v in raw_violations[:5]] if isinstance(raw_violations, list) else ["invalid_violations"]
    except Exception as exc:  # noqa: BLE001 - an audit that cannot run is reported as a failure, never as a pass
        errors.append(f"isolation_audit_unavailable:{type(exc).__name__}")
    if audit_status is not None:
        if audit_verdict not in ("ok", "isolation_not_checked", "isolation_failed"):
            errors.append(f"isolation_audit_certificate_invalid:{audit_verdict}")
        if audit_status == "BREACH" or audit_violations:
            errors.append(f"isolation_audit_breach:{','.join(audit_violations) or 'plane_failed'}")
        elif audit_status not in ("ISOLATED", "NOT_CHECKED"):
            errors.append(f"isolation_audit_unknown_status:{audit_status[:32]}")
    planes_text = ", ".join(f"{k} {v}" for k, v in plane_statuses.items()) or "no plane statuses"

    status = STATUS_FAIL if errors else STATUS_PASS
    if errors:
        detail = f"Three-plane isolation failure: {'; '.join(errors)}"
    elif audit_status == "ISOLATED":
        detail = (f"isolation audit returned ISOLATED ({planes_text}); static lint clean (intafaced_adapter paper-only, "
                  f"0 cross-contamination markers across {live_files_scanned} apex/live/*.py files)")
    else:
        detail = (f"isolation audit returned {audit_status} ({planes_text}): isolation is not verified here, venue entity "
                  f"linkage is read only by the Stage 2 C04 arm-time check; static lint clean (intafaced_adapter paper-only, "
                  f"0 cross-contamination markers across {live_files_scanned} apex/live/*.py files)")
    return _make_check(
        "s3_intafaced_three_plane_isolation",
        "Intafaced 3-Plane Isolation Invariants",
        status,
        detail,
        {
            "live_files_scanned": live_files_scanned,
            "contamination_hits": contamination_hits,
            "errors": errors,
            "isolation_audit_status": audit_status,
            "isolation_audit_verdict": audit_verdict,
            "plane_statuses": plane_statuses,
            "three_plane_isolated": audit_status == "ISOLATED" and not errors,
        },
    )


# ---------------------------------------------------------------------------
# Orchestrator & CLI Rendering
# ---------------------------------------------------------------------------

def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = sanitize_text(item)
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


_VOLATILE_KEYS: frozenset[str] = frozenset({"volatile", "volatile_detail", "elapsed_ms"})


def _strip_volatile(value: Any) -> Any:
    """The report without its run-to-run fields (feed ages, free disk), for content_sha256."""
    if isinstance(value, Mapping):
        return {k: _strip_volatile(v) for k, v in value.items() if k not in _VOLATILE_KEYS}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        _strip_volatile(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def run_readiness_doctor(
    root: Path | str = Path("."),
    *,
    skip_audit: bool = False,
    env: Mapping[str, str] | None = None,
    now: float | None = None,
    disk_usage: Any = None,
) -> dict[str, Any]:
    """Run the full Stage 1-7 read-only readiness doctor against `root` (env / now / disk_usage are injectable for tests)."""
    t0 = time.perf_counter()
    root_path = Path(root).resolve()
    owner_actions: list[str] = []

    # Stage 1
    c_s1_lock = _check_s1_launch_lock(root_path, owner_actions)
    c_s1_contracts = _check_s1_wave58_contracts(root_path)
    c_s1_entries = _check_s1_fleet_entries_and_hardlines(root_path)
    c_s1_state = _check_s1_state_halts_locks_journals(root_path, owner_actions)
    c_s1_gas, s1_armed = _check_s1_operator_gas_floats(root_path, owner_actions)
    c_s1_rust = _check_s1_rust_acceleration(root_path, stage1_armed=s1_armed, owner_actions=owner_actions)
    c_s1_deploy = _check_s1_deploy_hardening(root_path)
    s1_checks = [c_s1_lock, c_s1_contracts, c_s1_entries, c_s1_state, c_s1_gas, c_s1_rust, c_s1_deploy]

    # Stage 2
    c_s2_arm, s2_armed = _check_s2_arm_posture(root_path, owner_actions)
    c_s2_oms = _check_s2_oms_switches_posture(root_path)
    c_s2_core = _check_s2_core_money_path_and_carry(root_path)
    s2_checks = [c_s2_arm, c_s2_oms, c_s2_core]

    # Stage 3
    c_s3_fleet = _check_s3_fleet_and_control_center(root_path, owner_actions)
    c_s3_parity = _check_s3_lane_guard_codeowners_parity(root_path)
    c_s3_audit = _check_s3_security_audit(root_path, skip_audit=skip_audit)
    c_s3_iso = _check_s3_intafaced_three_plane_isolation(root_path)
    s3_checks = [c_s3_fleet, c_s3_parity, c_s3_audit, c_s3_iso]

    # Stages 4-7, Wave 61/62 safety posture, live feeds, Rust contract, owner posture (lazy: that module imports this one)
    from apex import readiness_doctor_w62 as _w62

    w62 = _w62.run_w62_checks(root_path, owner_actions, env=env, now=now, disk_usage=disk_usage)

    all_checks = s1_checks + s2_checks + s3_checks + [c for checks in w62.values() for c in checks]
    pass_count = sum(1 for c in all_checks if c["status"] == STATUS_PASS)
    warn_count = sum(1 for c in all_checks if c["status"] == STATUS_WARN)
    fail_count = sum(1 for c in all_checks if c["status"] == STATUS_FAIL)
    hard_checks = [c for c in all_checks if c.get("hard", True)]
    hard_warn_count = sum(1 for c in hard_checks if c["status"] == STATUS_WARN)
    advisory_warn_count = warn_count - hard_warn_count
    any_armed = bool(s1_armed or s2_armed)

    if fail_count > 0:
        overall_verdict = VERDICT_BLOCKED
    elif hard_warn_count > 0:
        overall_verdict = VERDICT_ATTENTION_NEEDED
    elif any_armed:
        overall_verdict = VERDICT_READY_ARMED
    else:
        overall_verdict = VERDICT_READY_DISARMED

    elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
    stages = {
        "stage1_mev_fleet": {
            "title": "Stage 1 -- Zero-Collateral MEV, Liquidation & Arbitrage Fleet",
            "status": _stage_status(s1_checks),
            "checks": s1_checks,
        },
        "stage2_funded_mainnet": {
            "title": "Stage 2 -- Funded Hyperliquid Mainnet, Same-Day Carry & Weekend Fade",
            "status": _stage_status(s2_checks),
            "checks": s2_checks,
        },
        "stage3_universal_fleet_and_governance": {
            "title": "Stage 3 -- 7-Rail Universal Fleet, Control Center & Governance",
            "status": _stage_status(s3_checks),
            "checks": s3_checks,
        },
        "stage4_mt5_bridge": {
            "title": "Stage 4 -- MT5 Gold/FX Bridge (IC Markets, live-authorized, disarmed)",
            "status": _stage_status(w62["stage4_mt5_bridge"]),
            "checks": w62["stage4_mt5_bridge"],
        },
        "stage5_7_executors": {
            "title": "Stages 5-7 -- Deribit Vol + Hedge, Prediction Dutch-Book, DeFi Yield/CLMM Executors",
            "status": _stage_status(w62["stage5_7_executors"]),
            "checks": w62["stage5_7_executors"],
        },
        "live_stack_safety_w61_62": {
            "title": "Wave 61/62 Live-Stack Safety Posture (pure AST/text)",
            "status": _stage_status(w62["live_stack_safety_w61_62"]),
            "checks": w62["live_stack_safety_w61_62"],
        },
        "live_feeds_and_kernels": {
            "title": "Live Status Feeds & Rust Stage Kernels",
            "status": _stage_status(w62["live_feeds_and_kernels"]),
            "checks": w62["live_feeds_and_kernels"],
        },
        "owner_posture": {
            "title": "Owner Posture (report-only: kill-path switches, ARMED files, disk)",
            "status": _stage_status(w62["owner_posture"]),
            "checks": w62["owner_posture"],
        },
    }

    body: dict[str, Any] = _sanitize_deep({
        "schema": SCHEMA,
        "overall_verdict": overall_verdict,
        "viewer_safe": VIEWER_SAFE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "security_audit_skipped": bool(skip_audit),
        "summary": {
            "total_checks": len(all_checks),
            "passed": pass_count,
            "warned": warn_count,
            "failed": fail_count,
            "any_armed": any_armed,
            "hard_checks": len(hard_checks),
            "hard_passed": sum(1 for c in hard_checks if c["status"] == STATUS_PASS),
            "hard_warned": hard_warn_count,
            "advisory_warned": advisory_warn_count,
        },
        "stages": stages,
        "owner_action_items": _dedupe_preserve_order(owner_actions),
    })
    body["content_sha256"] = _canonical_sha256(body)
    body["elapsed_ms"] = elapsed_ms
    return body


def exit_code_for_verdict(verdict: str) -> int:
    if verdict in (VERDICT_READY_DISARMED, VERDICT_READY_ARMED):
        return 0
    if verdict == VERDICT_ATTENTION_NEEDED:
        return 2
    return 1


def format_ascii_report(report: Mapping[str, Any]) -> str:
    """Render a crisp, color-free, pure-ASCII readiness table suitable for Windows & Linux terminals."""
    verdict = str(report.get("overall_verdict", VERDICT_BLOCKED))
    summary = report.get("summary") or {}
    lines: list[str] = []
    bar = "=" * 96
    sub = "-" * 96
    lines.append(bar)
    lines.append(f"APEX FULL-APP STAGE 1-7 LIVE READINESS DOCTOR | VERDICT: {verdict}")
    lines.append(
        f"Schema: {report.get('schema')} | Checks: {summary.get('passed', 0)}/{summary.get('total_checks', 0)} PASS"
        f", {summary.get('warned', 0)} WARN ({summary.get('advisory_warned', 0)} advisory), {summary.get('failed', 0)} FAIL"
        f" | Hard: {summary.get('hard_passed', 0)}/{summary.get('hard_checks', 0)} PASS"
        f" | Armed: {'YES' if summary.get('any_armed') else 'NO (DISARMED)'}"
        f" | Elapsed: {report.get('elapsed_ms', 0)} ms"
    )
    lines.append(
        f"Posture: PAPER_SHADOW_ONLY={report.get('paper_shadow_only')} | "
        f"LIVE_ORDER_CAPABLE={report.get('live_order_capable')} | VIEWER_SAFE={report.get('viewer_safe')}"
    )
    lines.append(bar)

    stages = report.get("stages") or {}
    for stage_key in STAGE_KEYS:
        st = stages.get(stage_key)
        if not isinstance(st, Mapping):
            continue
        lines.append(f"[{st.get('status', 'FAIL'):<4}] {st.get('title', stage_key)}")
        lines.append(sub)
        lines.append(f"  {'STATUS':<6} | {'CHECK ID (adv = advisory)':<34} | DETAIL")
        lines.append(f"  {'-' * 6}-+-{'-' * 34}-+-{'-' * 48}")
        for chk in st.get("checks", ()):
            c_status = str(chk.get("status", "FAIL"))
            c_id = str(chk.get("check_id", "")) + ("" if chk.get("hard", True) else " (adv)")
            c_detail = str(chk.get("detail", ""))
            if chk.get("volatile_detail"):
                c_detail += f" [{sanitize_text(chk['volatile_detail'], max_len=64)}]"
            lines.append(f"  {c_status:<6} | {c_id:<34} | {c_detail}")
        lines.append("")

    actions = report.get("owner_action_items") or []
    lines.append(sub)
    lines.append("OWNER GO-LIVE ACTION ITEMS:")
    if not actions:
        lines.append("  (none)")
    else:
        for idx, item in enumerate(actions, 1):
            lines.append(f"  {idx}. {item}")
    lines.append(bar)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.full_app_readiness_doctor",
        description="APEX Unified Full-App Stage 1-7 Live Readiness Doctor (Pure Lane A, read-only, viewer-safe).",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory (default: .)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit strict viewer-safe JSON output")
    parser.add_argument(
        "--skip-audit",
        action="store_true",
        help="Skip programmatic apex.security_audit for sub-second readiness checks",
    )
    args = parser.parse_args(argv)

    report = run_readiness_doctor(args.root, skip_audit=args.skip_audit)
    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        print(format_ascii_report(report))
    return exit_code_for_verdict(str(report["overall_verdict"]))


if __name__ == "__main__":
    raise SystemExit(main())
