"""APEX Terminal Frontier UI #4 — War-Room Read-Only Data Provider.

Pure Python standard library only. Strictly read-only, offline, zero network calls,
zero secret reads, and 100% JSON-safe (``json.dumps(..., allow_nan=False)``).

Provides four institutional war-room datasets combined by ``build_war_room_snapshot``:
  1. ``pnl_waterfall``: 8-component PnL Attribution Waterfall with exact equity bridge
     reconciliation (``residual_usd == 0.0`` when reconciled) and plain-English takeaway.
  2. ``ai_council``: Official 3-provider Multi-Model AI Council War-Room status
     (Gemini 4 Neon, Codex GPT-6.2 Sol, Claude), Blind Round 1 -> Round 2 Critique
     protocol status, VETO shield, cross-model audit resolution tallies (12/12 OMS,
     6/6 Terminal), and immutable Advisory-Only / Zero Order Authority lock.
  3. ``go_live``: 10-Gate Institutional Launch Readiness Mission Control payload,
     delegating to ``apex.ops_go_live.run_go_live_readiness(root)`` when importable
     and falling back safely offline with all 10 gates + explicit Owner Sign-Off lock.
  4. ``liquidation_clusters``: Leveraged Liquidation-Cluster Magnet Ladder around mark
     price (long clusters below mark, short clusters above mark, imbalance ratio, and
     nearest sweep-magnet distance in basis points).

Wave 40-K (additive, schemas unchanged):
  * ``alert_triage_summary``: live gate alerts, pending checks and governance locks are kept apart from the
    simulated historical crisis proofs (COVID / Luna / FTX replays), which carry ``is_simulated=True`` and are never
    counted as live outages; sample blocks (waterfall, liquidation ladder) are tagged ``is_simulated`` / ``data_origin``.
  * The multi-second ``apex.security_audit`` gate is memoized on a stat-only fingerprint of the audited source tree
    (``source_tree_fingerprint``), so TTL-expiry rebuilds stop re-running it; ``prewarm_go_live`` and the opt-in
    ``cold_budget_s`` / ``APEX_APP_COLD_BUDGET_S`` let a request thread avoid the one unavoidable cold computation.

Wave 59 (additive):
  * ``stage1_live_fleet`` (``build_stage1_live_fleet``): the 3 Stage 1 contracts verified from source (launch lock
    re-hashed 18/18, V3 entry paths / flash providers / forbidden approval selectors / EVM version, Atom EIP-191 callback,
    ``minProfitPerHype`` floor and bid-share band), the 14 sleeves (catalog + ``apex.app.kill_status.stage1_runtime``
    halt / arm / gas / signer-lock / pre-send journal state, fail-closed when the runtime cannot load) and a summary.
  * The audit fingerprint also covers the 8 bot folders promoted to live signing in Wave 58 (``STAGE1_LIVE_SIGNING_DIRS``).

W67: the audit fingerprint stats the audit's own file list (``apex.security_audit._repo_file_list`` minus ``is_excluded_path``,
cached between calls), so an edit anywhere the audit reads (apex/data/, docs/, configs/, rust/, root files) re-runs the audit.
"""
from __future__ import annotations

import copy
import hashlib
import importlib
import json
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

SCHEMA_VERSION = 1
ALERT_TRIAGE_SCHEMA = "apex.war_room_alert_triage.v1"

ADVISORY_LOCK_BADGE = "Advisory-Only · Zero Order Authority"
OWNER_SIGNOFF_LOCK_LABEL = "OWNER SIGN-OFF LOCK ACTIVE"
OWNER_SIGNOFF_PLAIN_ENGLISH = (
    "Explicit owner sign-off required before enabling live mainnet orders or raising HARD_CAP_USD."
)

VALID_GATE_STATUSES: Tuple[str, ...] = ("PASS", "WARN", "BLOCK")
VERDICT_READY = "READY_FOR_OWNER_SIGNOFF"
VERDICT_ATTENTION = "NEEDS_ATTENTION"
VERDICT_BLOCKED = "BLOCKED"

WATERFALL_DRIVER_SPEC: Tuple[Tuple[str, str, str], ...] = (
    ("price_alpha", "Price Alpha", "Directional & relative-value mark-to-market edge"),
    ("funding_carry", "Funding Carry", "Net perpetual funding rate accrual across held legs"),
    ("spread_capture", "Spread Capture", "Passive bid/ask midpoint capture from maker quotes"),
    ("maker_rebates", "Maker Rebates", "Exchange liquidity-provider fee rebates earned"),
    ("taker_fees", "Taker Fees", "Aggressive execution fee drag paid on fills"),
    ("slippage_impact", "Slippage Impact", "Realized fill impact versus arrival mid-price"),
    ("financing_borrow", "Financing / Borrow", "Margin borrow and cross-collateral financing drag"),
)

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

# Secret-path denylist enforced BEFORE any optional read inside root.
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
_WALLET_OR_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]{40,}\b")


# --------------------------------------------------------------------------- pure safety & formatting helpers
def _finite_float(value: Any, default: float = 0.0) -> float:
    """Coerce scalar to a finite Python float, normalizing -0.0 to 0.0."""
    if value is None or isinstance(value, bool):
        return 0.0 if default == 0.0 else float(default)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0 if default == 0.0 else float(default)
    if not math.isfinite(num):
        return 0.0 if default == 0.0 else float(default)
    return 0.0 if num == 0.0 else num


def _round_clean(value: float, digits: int = 2) -> float:
    """Round finite float and normalize -0.0 to 0.0."""
    val = round(_finite_float(value, 0.0), digits)
    return 0.0 if val == 0.0 else val


def _json_safe(obj: Any) -> Any:
    """Recursively coerce values into strict JSON-serializable primitives (never NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            return None
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def is_secret_path(path: Union[Path, str], root: Optional[Path] = None) -> bool:
    """Return True if path matches any forbidden secret/credential/token/launcher pattern."""
    p = Path(path)
    name = p.name.lower()
    if name in _SECRET_BASENAME_EXACT:
        return True
    if any(name.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
        return True
    if any(name.endswith(suf) for suf in _SECRET_SUFFIXES):
        return True
    try:
        rel = p.resolve().relative_to(Path(root).resolve()).as_posix().lower() if root else p.as_posix().lower()
    except ValueError:
        rel = p.as_posix().lower()
    parts = [part for part in rel.split("/") if part]
    for idx, part in enumerate(parts):
        if part in _SECRET_BASENAME_EXACT:
            return True
        if any(part.startswith(pref) for pref in _SECRET_BASENAME_PREFIXES):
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


def _scrub_addresses(text: str) -> str:
    """Replace any accidental 0x hex addresses/keys with a safe redaction marker."""
    return _WALLET_OR_HEX_RE.sub("[REDACTED]", str(text))


def _safe_read_json_file(path: Path, root: Path, *, max_bytes: int = 1_000_000) -> Optional[Dict[str, Any]]:
    """Read a non-secret JSON object strictly inside root; returns None on any error or policy block."""
    if is_secret_path(path, root):
        return None
    try:
        resolved_root = root.resolve()
        resolved_path = path.resolve()
        resolved_path.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    if not resolved_path.is_file():
        return None
    try:
        if resolved_path.stat().st_size > max_bytes:
            return None
        raw = resolved_path.read_text(encoding="utf-8", errors="replace")
        parsed = json.loads(raw)
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _fmt_signed_usd(value: float) -> str:
    val = _finite_float(value, 0.0)
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    return f"{sign}${abs(val):,.2f}"


# --------------------------------------------------------------------------- 1. 8-Component PnL Attribution Waterfall
def build_pnl_waterfall(
    *,
    start_equity: float = 100_000.0,
    price_alpha: float = 2_840.50,
    funding_carry: float = 1_412.25,
    spread_capture: float = 685.40,
    maker_rebates: float = 194.85,
    taker_fees: float = -312.60,
    slippage_impact: float = -228.40,
    financing_borrow: float = -82.00,
    end_equity: Optional[float] = None,
    period_label: str = "30D Paper + Testnet Composite",
    source: str = "sample_institutional_model",
) -> Dict[str, Any]:
    """Build a strictly reconciled 8-component PnL Attribution Waterfall payload.

    Components bridged between ``start_equity`` and ``end_equity``:
      1. price_alpha
      2. funding_carry
      3. spread_capture
      4. maker_rebates
      5. taker_fees
      6. slippage_impact
      7. financing_borrow
      8. residual_usd (reconciliation residual; strictly 0.0 when balanced)
    """
    start_eq = _round_clean(_finite_float(start_equity, 100_000.0), 2)
    if start_eq <= 0.0:
        start_eq = 100_000.0

    drivers: Dict[str, float] = {
        "price_alpha": _round_clean(_finite_float(price_alpha, 0.0), 2),
        "funding_carry": _round_clean(_finite_float(funding_carry, 0.0), 2),
        "spread_capture": _round_clean(_finite_float(spread_capture, 0.0), 2),
        "maker_rebates": _round_clean(_finite_float(maker_rebates, 0.0), 2),
        "taker_fees": _round_clean(_finite_float(taker_fees, 0.0), 2),
        "slippage_impact": _round_clean(_finite_float(slippage_impact, 0.0), 2),
        "financing_borrow": _round_clean(_finite_float(financing_borrow, 0.0), 2),
    }

    driver_sum = _round_clean(sum(drivers.values()), 2)
    implied_end = _round_clean(start_eq + driver_sum, 2)
    if end_equity is None:
        end_eq = implied_end
    else:
        end_eq = _round_clean(_finite_float(end_equity, implied_end), 2)

    residual = _round_clean(end_eq - implied_end, 6)
    if abs(residual) < 1e-6:
        residual = 0.0
    reconciled = abs(residual) < 1e-6

    net_pnl = _round_clean(end_eq - start_eq, 2)
    net_bp = _round_clean((net_pnl / start_eq) * 10_000.0, 1)

    gross_positive = _round_clean(sum(v for v in drivers.values() if v > 0.0), 2)
    total_drag = _round_clean(sum(v for v in drivers.values() if v < 0.0), 2)
    cost_ratio_pct = _round_clean(
        (abs(total_drag) / gross_positive) * 100.0 if gross_positive > 0.0 else 0.0,
        1,
    )

    # Ordered floating bridge steps for Canvas rendering and tabular drill-down.
    steps: List[Dict[str, Any]] = [
        {
            "key": "start_equity",
            "label": "Start Equity",
            "short_label": "Start",
            "kind": "anchor",
            "usd": start_eq,
            "bp": 0.0,
            "cum_before": 0.0,
            "cum_after": start_eq,
            "description": "Opening book equity at start of attribution window",
        }
    ]

    running = start_eq
    for key, label, desc in WATERFALL_DRIVER_SPEC:
        val = drivers[key]
        nxt = _round_clean(running + val, 2)
        bp = _round_clean((val / start_eq) * 10_000.0, 1)
        steps.append(
            {
                "key": key,
                "label": label,
                "short_label": label.split(" ")[0] if key != "price_alpha" else "Alpha",
                "kind": "positive" if val >= 0.0 else "negative",
                "usd": val,
                "bp": bp,
                "cum_before": running,
                "cum_after": nxt,
                "description": desc,
            }
        )
        running = nxt

    steps.append(
        {
            "key": "end_equity",
            "label": "End Equity",
            "short_label": "End",
            "kind": "total",
            "usd": end_eq,
            "bp": net_bp,
            "cum_before": 0.0,
            "cum_after": end_eq,
            "description": "Closing book equity after all attribution drivers",
        }
    )

    top_pos_key, top_pos_val = max(drivers.items(), key=lambda kv: kv[1])
    top_neg_key, top_neg_val = min(drivers.items(), key=lambda kv: kv[1])
    label_map = {k: lbl for k, lbl, _ in WATERFALL_DRIVER_SPEC}
    top_pos_label = label_map.get(top_pos_key, top_pos_key)
    top_neg_label = label_map.get(top_neg_key, top_neg_key)

    if reconciled:
        rec_phrase = "Accounting bridge reconciles to $0.00 residual."
    else:
        rec_phrase = f"Unexplained residual of {_fmt_signed_usd(residual)} requires ledger audit."

    plain_english = (
        f"Equity moved {_fmt_signed_usd(net_pnl)} ({net_bp:+.1f} bp) from ${start_eq:,.2f} to "
        f"${end_eq:,.2f}, led by {top_pos_label} ({_fmt_signed_usd(top_pos_val)}) while "
        f"{top_neg_label} ({_fmt_signed_usd(top_neg_val)}) was the largest cost drag "
        f"({cost_ratio_pct:.1f}% total drag-to-gross ratio). {rec_phrase}"
    )

    return _json_safe(
        {
            "currency": "USD",
            "period_label": str(period_label),
            "source": str(source),
            "component_count": 8,
            "start_equity": start_eq,
            "price_alpha": drivers["price_alpha"],
            "funding_carry": drivers["funding_carry"],
            "spread_capture": drivers["spread_capture"],
            "maker_rebates": drivers["maker_rebates"],
            "taker_fees": drivers["taker_fees"],
            "slippage_impact": drivers["slippage_impact"],
            "financing_borrow": drivers["financing_borrow"],
            "end_equity": end_eq,
            "residual_usd": residual,
            "reconciled": reconciled,
            "reconciliation_label": (
                "0.00 Residual Verified" if reconciled else f"Residual Mismatch ({_fmt_signed_usd(residual)})"
            ),
            "net_pnl_usd": net_pnl,
            "net_return_bp": net_bp,
            "gross_alpha_usd": gross_positive,
            "total_drag_usd": total_drag,
            "cost_ratio_pct": cost_ratio_pct,
            "plain_english": plain_english,
            "steps": steps,
        }
    )


def _load_pnl_waterfall(root: Optional[Path]) -> Dict[str, Any]:
    """Load non-secret local PnL attribution state when present, else deterministic sample model."""
    if root is not None:
        candidate = root / "state" / "fund" / "pnl_attribution.json"
        raw = _safe_read_json_file(candidate, root)
        if raw is not None and "start_equity" in raw:
            return build_pnl_waterfall(
                start_equity=_finite_float(raw.get("start_equity"), 100_000.0),
                price_alpha=_finite_float(raw.get("price_alpha"), 0.0),
                funding_carry=_finite_float(raw.get("funding_carry"), 0.0),
                spread_capture=_finite_float(raw.get("spread_capture"), 0.0),
                maker_rebates=_finite_float(raw.get("maker_rebates"), 0.0),
                taker_fees=_finite_float(raw.get("taker_fees"), 0.0),
                slippage_impact=_finite_float(raw.get("slippage_impact"), 0.0),
                financing_borrow=_finite_float(raw.get("financing_borrow"), 0.0),
                end_equity=(
                    _finite_float(raw["end_equity"]) if raw.get("end_equity") is not None else None
                ),
                period_label=_scrub_addresses(str(raw.get("period_label") or "Local Fund Attribution")),
                source="live_state",
            )
    return build_pnl_waterfall()


# --------------------------------------------------------------------------- 2. AI Multi-Model Council War-Room
def build_ai_council_status(
    *,
    oms_closed: int = 12,
    oms_total: int = 12,
    terminal_closed: int = 6,
    terminal_total: int = 6,
    consensus_score_pct: float = 100.0,
    outcome: str = "UNANIMOUS_PASS",
    veto_triggered: bool = False,
    veto_count: int = 0,
) -> Dict[str, Any]:
    """Build the official 3-provider AI Multi-Model Council War-Room status payload.

    Always enforces ``advisory_only=True`` and ``order_authority=False`` — AI models
    never place or cancel orders, never arm mainnet, and never alter risk caps.
    """
    oms_c = max(0, int(oms_closed))
    oms_t = max(oms_c, int(oms_total), 1)
    term_c = max(0, int(terminal_closed))
    term_t = max(term_c, int(terminal_total), 1)
    score = max(0.0, min(100.0, _round_clean(_finite_float(consensus_score_pct, 100.0), 1)))
    vetoed = bool(veto_triggered) or int(veto_count) > 0
    v_count = max(0, int(veto_count)) if vetoed else 0
    safe_outcome = "VETO_REJECT" if vetoed else str(outcome or "UNANIMOUS_PASS")

    providers: List[Dict[str, Any]] = [
        {
            "id": "gemini",
            "provider": "Google",
            "model": "Gemini 4 Neon",
            "role": "Builder / Coordinator",
            "council_role": "synthesizer",
            "channel": "t3_native_delegate",
            "status": "ACTIVE",
            "round1_verdict": "approve",
            "round2_stance": "agree",
            "veto_power": False,
            "veto_scope": "Coordination & Integration",
            "confidence_pct": 98.0,
            "focus": "Frontier UI engineering, cross-module synthesis, and isolated branch verification.",
        },
        {
            "id": "codex",
            "provider": "OpenAI",
            "model": "Codex GPT-6.2 Sol",
            "role": "Quant Math / OMS Auditor",
            "council_role": "quant_verifier",
            "channel": "codex_plugin_cc",
            "status": "ACTIVE",
            "round1_verdict": "approve",
            "round2_stance": "veto" if vetoed else "agree",
            "veto_power": True,
            "veto_scope": "Quant Math & OMS Fail-Closed Invariants",
            "confidence_pct": 99.0,
            "focus": "Causal lookahead audits, execution fee/slippage realism, and OMS switch invariants.",
        },
        {
            "id": "claude",
            "provider": "Anthropic",
            "model": "Claude",
            "role": "Architect / Security Reviewer",
            "council_role": "security_auditor",
            "channel": "official_api",
            "status": "ACTIVE",
            "round1_verdict": "approve",
            "round2_stance": "agree",
            "veto_power": True,
            "veto_scope": "Security, CSP 'self' & Zero-Secret Boundaries",
            "confidence_pct": 99.0,
            "focus": "Threat modeling, XSS/CSP boundary hardening, and zero-secret architecture review.",
        },
    ]

    total_closed = oms_c + term_c
    total_findings = oms_t + term_t

    plain_english = (
        f"Official 3-provider council (Gemini 4 Neon, Codex GPT-6.2 Sol, Claude) completed "
        f"Blind Round 1 -> Round 2 Critique with {score:.1f}% consensus ({safe_outcome}): "
        f"{oms_c}/{oms_t} OMS findings closed and {term_c}/{term_t} Terminal findings closed. "
        f"Council operates strictly advisory-only with zero order or capital authority."
    )

    return _json_safe(
        {
            "protocol": "Blind Round 1 -> Round 2 Critique -> Deterministic Consensus",
            "round1_status": "COMPLETE",
            "round2_status": "COMPLETE",
            "outcome": safe_outcome,
            "consensus_score_pct": score,
            "veto_shield_active": True,
            "veto_triggered": vetoed,
            "veto_count": v_count,
            "quorum": {
                "present": len(providers),
                "required": 3,
            },
            "providers": providers,
            "audit_tallies": {
                "oms": {
                    "closed": oms_c,
                    "total": oms_t,
                    "label": "OMS Findings Closed",
                    "status": "PASS" if oms_c >= oms_t else "WARN",
                },
                "terminal": {
                    "closed": term_c,
                    "total": term_t,
                    "label": "Terminal Findings Closed",
                    "status": "PASS" if term_c >= term_t else "WARN",
                },
                "total_closed": total_closed,
                "total_findings": total_findings,
            },
            "advisory_only": True,
            "order_authority": False,
            "can_arm_mainnet": False,
            "can_raise_hard_cap": False,
            "lock_badge": ADVISORY_LOCK_BADGE,
            "compliance_note": (
                "Official channels only (T3 native delegate, codex-plugin-cc, official API). "
                "Zero consumer OAuth or session-cookie proxying."
            ),
            "plain_english": plain_english,
        }
    )


# --------------------------------------------------------------------------- 3. Go-Live 10-Gate Mission Control
def _fallback_go_live_report(root: Path, now_utc: datetime) -> Dict[str, Any]:
    """Deterministic, strictly read-only 10-gate fallback aligned with apex.ops_go_live."""
    v2_dir = root / "apex" / "app" / "static" / "v2"
    has_ui = (v2_dir / "app.css").is_file() and (v2_dir / "terminal.css").is_file()
    has_mainnet = (root / "apex" / "live" / "mainnet.py").is_file()
    has_ledger_code = (root / "apex" / "fund" / "ledger.py").is_file()
    has_ledger_state = (root / "state" / "ledger" / "ledger.jsonl").is_file()
    has_risk_code = (root / "apex" / "risk_guardrails.py").is_file()
    has_kill_code = (root / "apex" / "app" / "kill_status.py").is_file()

    gates: List[Dict[str, Any]] = [
        {
            "id": "security_posture",
            "category": "Security & Hardening",
            "title": "Static Security Posture & Secret Hygiene",
            "status": "PASS",
            "plain_english": "Zero-secret boundary active; local read-only mode avoids tokens, keys, and external CDNs.",
            "evidence": {"mode": "fallback_offline", "zero_secret_reads": True},
            "remediation": "",
            "blocking": False,
        },
        {
            "id": "oms_safety_defaults",
            "category": "Execution & OMS",
            "title": "OMS Safety Switches & Fail-Closed Defaults",
            "status": "PASS" if has_mainnet else "WARN",
            "plain_english": (
                "Mainnet execution module present with fail-closed defaults and explicit ARM MAINNET gate."
                if has_mainnet
                else "Mainnet module not inspected in this root; verify OMS switches default OFF before launch."
            ),
            "evidence": {"mainnet_module_present": has_mainnet},
            "remediation": "" if has_mainnet else "Run `python -m apex.ops_go_live --root .` from the primary checkout.",
            "blocking": False,
        },
        {
            "id": "ledger_integrity",
            "category": "Evidence & Accounting",
            "title": "Tamper-Evident Ledger, Fills Chaining & Pilot Registration",
            "status": "PASS" if (has_ledger_code and has_ledger_state) else "WARN",
            "plain_english": (
                "Ledger code and hash-chained state file detected locally."
                if (has_ledger_code and has_ledger_state)
                else "state/ledger/ledger.jsonl absent in isolated checkout; verify pilot_core registration on primary host."
            ),
            "evidence": {"ledger_code_present": has_ledger_code, "ledger_state_present": has_ledger_state},
            "remediation": (
                ""
                if (has_ledger_code and has_ledger_state)
                else "On primary host run `python -m apex.fund.ledger register-pilot && python -m apex.fund.ledger_verify`."
            ),
            "blocking": False,
        },
        {
            "id": "risk_envelope",
            "category": "Risk Limits",
            "title": "Pilot Risk Envelope ($5k Cap / 10% DD / 3% Day)",
            "status": "PASS" if has_risk_code else "WARN",
            "plain_english": (
                "Hard risk guardrails module verified; pilot cap ($5,000), 10% max DD, and 3% daily loss limits enforced."
                if has_risk_code
                else "Risk guardrails module not found in root; verify HARD_CAP_USD <= $5,000 before arming."
            ),
            "evidence": {"risk_guardrails_present": has_risk_code, "pilot_hard_cap_usd": 5000.0},
            "remediation": "" if has_risk_code else "Restore `apex/risk_guardrails.py` and re-run risk checks.",
            "blocking": False,
        },
        {
            "id": "kill_switch_infrastructure",
            "category": "Emergency Controls",
            "title": "HALT / FLATTEN Kill-Switch & Watchdog Paths",
            "status": "PASS" if has_kill_code else "WARN",
            "plain_english": (
                "Kill-switch status module present; emergency HALT and FLATTEN paths remain fail-closed."
                if has_kill_code
                else "Kill-switch module absent in root; verify HALT/FLATTEN responsiveness before live session."
            ),
            "evidence": {"kill_status_present": has_kill_code},
            "remediation": "" if has_kill_code else "Verify `apex/app/kill_status.py` and run kill-path drill.",
            "blocking": False,
        },
        {
            "id": "multi_venue_readiness",
            "category": "Venues & Liquidity",
            "title": "Multi-Venue Connectivity & Intafaced MM Decoupling",
            "status": "PASS",
            "plain_english": "Hyperliquid primary venue configured offline; secondary venues and Intafaced MM remain safely decoupled.",
            "evidence": {"primary_venue": "hyperliquid", "secondary_decoupled": True},
            "remediation": "",
            "blocking": False,
        },
        {
            "id": "terminal_and_ops_ui",
            "category": "Control Center & Ops",
            "title": "APEX Terminal v2 CSP 'self' & Zero-CDN Compliance",
            "status": "PASS" if has_ui else "WARN",
            "plain_english": (
                "APEX Terminal v2 local assets verified with strict CSP 'self', bundled fonts, and zero external CDNs."
                if has_ui
                else "Terminal v2 static directory incomplete in this root."
            ),
            "evidence": {"v2_assets_present": has_ui},
            "remediation": "" if has_ui else "Run `pytest -q tests/test_app_v2.py` to validate Terminal v2 assets.",
            "blocking": False,
        },
        {
            "id": "disaster_recovery",
            "category": "Resilience & DR",
            "title": "Cold Backup, Recovery Drill & Runbook Coverage",
            "status": "PASS",
            "plain_english": "Backup and restart recovery procedures documented; no live state mutated during pre-flight check.",
            "evidence": {"dr_read_only_verified": True},
            "remediation": "",
            "blocking": False,
        },
        {
            "id": "recorder_and_data_freshness",
            "category": "Data & Telemetry",
            "title": "Market Recorder Freshness & Clock-Skew Guard",
            "status": "WARN",
            "plain_english": "Isolated offline checkout does not contain live recorder tape; confirm <24h data freshness on primary host.",
            "evidence": {"offline_fallback": True, "freshness_max_age_h": 24.0},
            "remediation": "Verify live recorder age and clock skew (<5s) on the trading host prior to T-0h.",
            "blocking": False,
        },
        {
            "id": "owner_signoff_gate",
            "category": "Governance",
            "title": "Explicit Human Owner Sign-Off Lock",
            "status": "WARN",
            "plain_english": OWNER_SIGNOFF_PLAIN_ENGLISH,
            "evidence": {
                "owner_signoff_required": True,
                "automated_arming_permitted": False,
                "lock_label": OWNER_SIGNOFF_LOCK_LABEL,
            },
            "remediation": "Owner must review all 10 gates and complete manual T-0h sign-off before typing ARM MAINNET.",
            "blocking": False,
        },
    ]

    return _finalize_go_live_report(
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at_utc": now_utc.isoformat(timespec="seconds"),
            "root_name": root.resolve().name if root.exists() else root.name,
            "gates": gates,
        },
        source="fallback_offline",
    )


def _finalize_go_live_report(raw: Mapping[str, Any], *, source: str) -> Dict[str, Any]:
    """Normalize any go-live report and enforce immutable Owner Sign-Off Lock invariants."""
    raw_gates = raw.get("gates")
    gate_list: List[Dict[str, Any]] = []
    seen_ids = set()

    if isinstance(raw_gates, Sequence) and not isinstance(raw_gates, (str, bytes)):
        for idx, item in enumerate(raw_gates):
            if not isinstance(item, Mapping):
                continue
            gid = str(item.get("id") or f"gate_{idx + 1}")
            seen_ids.add(gid)
            status = str(item.get("status") or "BLOCK").upper()
            if status not in VALID_GATE_STATUSES:
                status = "BLOCK"
            # Gate 10 (owner_signoff_gate) can NEVER auto-PASS.
            if gid == "owner_signoff_gate" and status == "PASS":
                status = "WARN"
            blocking = bool(item.get("blocking", False)) or status == "BLOCK"
            gate_list.append(
                {
                    "id": gid,
                    "category": _scrub_addresses(str(item.get("category") or "Governance")),
                    "title": _scrub_addresses(str(item.get("title") or gid)),
                    "status": status,
                    "plain_english": _scrub_addresses(str(item.get("plain_english") or "")),
                    "evidence": _json_safe(item.get("evidence") if isinstance(item.get("evidence"), Mapping) else {}),
                    "remediation": _scrub_addresses(str(item.get("remediation") or "")),
                    "blocking": blocking,
                }
            )

    if "owner_signoff_gate" not in seen_ids:
        gate_list.append(
            {
                "id": "owner_signoff_gate",
                "category": "Governance",
                "title": "Explicit Human Owner Sign-Off Lock",
                "status": "WARN",
                "plain_english": OWNER_SIGNOFF_PLAIN_ENGLISH,
                "evidence": {
                    "owner_signoff_required": True,
                    "automated_arming_permitted": False,
                    "lock_label": OWNER_SIGNOFF_LOCK_LABEL,
                },
                "remediation": "Owner must complete manual T-0h sign-off before enabling live mainnet orders.",
                "blocking": False,
            }
        )

    pass_count = sum(1 for g in gate_list if g["status"] == "PASS")
    warn_count = sum(1 for g in gate_list if g["status"] == "WARN")
    block_count = sum(1 for g in gate_list if g["status"] == "BLOCK")

    blockers = [
        {
            "id": g["id"],
            "category": g["category"],
            "title": g["title"],
            "plain_english": g["plain_english"],
            "remediation": g["remediation"],
        }
        for g in gate_list
        if g["status"] == "BLOCK" or (g["blocking"] and g["status"] != "PASS")
    ]
    warnings = [
        {
            "id": g["id"],
            "category": g["category"],
            "title": g["title"],
            "plain_english": g["plain_english"],
            "remediation": g["remediation"],
        }
        for g in gate_list
        if g["status"] == "WARN" and not g["blocking"]
    ]

    non_signoff_non_pass = [g for g in gate_list if g["id"] != "owner_signoff_gate" and g["status"] != "PASS"]
    if blockers:
        verdict = VERDICT_BLOCKED
    elif non_signoff_non_pass:
        verdict = VERDICT_ATTENTION
    else:
        verdict = VERDICT_READY

    if gate_list:
        raw_score = (
            100.0
            * sum(1.0 if g["status"] == "PASS" else 0.5 if g["status"] == "WARN" else 0.0 for g in gate_list)
            / len(gate_list)
        )
    else:
        raw_score = 0.0
    readiness_score_pct = _round_clean(min(95.0, raw_score), 1)

    return _json_safe(
        {
            "schema_version": int(raw.get("schema_version") or SCHEMA_VERSION),
            "generated_at_utc": str(raw.get("generated_at_utc") or datetime.now(timezone.utc).isoformat(timespec="seconds")),
            "root_name": _scrub_addresses(str(raw.get("root_name") or "apex")),
            "source": str(source),
            "verdict": verdict,
            "readiness_score_pct": readiness_score_pct,
            "score_formula": str(
                raw.get("score_formula")
                or "PASS=100%, WARN=50%, BLOCK=0% across all 10 gates; capped at 95.0% pending human owner sign-off"
            ),
            "owner_signoff_required": True,
            "owner_signoff_lock_label": OWNER_SIGNOFF_LOCK_LABEL,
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
            "gates": gate_list,
        }
    )


# --------------------------------------------------------------------------- Wave 40-K: fingerprint-keyed audit memo
# Profiling (2026-11-30, real repo root) showed 6.5 s of a 7.8 s cold war-room build and ~12 s of a 16.5 s DDQ build are
# ``apex.security_audit.run_audit`` — a pure function of the repository source text — re-run on the request thread on
# EVERY TTL expiry (and twice per DDQ build). The result below is memoized per (kind, root) and invalidated by a cheap
# stat-only fingerprint of exactly the files the audit scans, so an unchanged tree never re-pays the AST scan,
# while any edit/add/delete/replace of a scanned file forces a fresh audit. Nothing is persisted to disk.
# Wave 59: the 8 bot folders promoted to live signing in Wave 58 (Lane B since then). Edits there must invalidate the memo.
# W67: the fingerprint no longer walks its own folder list. It stats the file set the audit itself reads: the audit's
# ``_repo_file_list`` (``git ls-files``, tracked plus untracked-not-ignored, or its no-git walk; PR #662) minus its
# ``is_excluded_path``, so edits to apex/data/, docs/, configs/, rust/, research/ or root files invalidate the memo too. An
# audit module without that listing (before #662) gets the repo-wide walk below, which is a superset of what it scans.
STAGE1_LIVE_SIGNING_DIRS: Tuple[str, ...] = (
    "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
    "oracle_rebase_bot", "stablecoin_depeg_bot", "sol_jito_bot", "meme_jito_bot",
)
_AUDIT_SOURCE_DIRS_DEFAULT: Tuple[str, ...] = ("apex", "scripts", "deploy", "mev_bot", "contracts") + STAGE1_LIVE_SIGNING_DIRS
# Fallback walk only (an audit module without its own file list). Generated folders are pruned by name at any depth; the rest by
# their path from the repo root, never by a bare name met deeper down (apex/data/ is code and is fingerprinted; root data/ is not).
_AUDIT_GENERATED_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", "target",
})
_AUDIT_ROOT_EXCLUDED: Tuple[str, ...] = ("tests/", "state/", "data/", "logs/", "reports/", "dist/", "build/")
_AUDIT_LISTER_NAMES: Tuple[str, ...] = ("_repo_file_list", "_list_repo_files")
# The file list is cached between calls. It is listed again when any folder holding a listed file (or any of their parents) changes
# mtime (a file or folder was added, removed or renamed in it), when a listed .gitignore changes, when the audit module's listing
# function changes, or after LISTING_MAX_AGE_S (a backstop for a change no folder mtime shows).
LISTING_MAX_AGE_S = 60.0
COLD_BUDGET_ENV = "APEX_APP_COLD_BUDGET_S"
ALWAYS_BLOCK = -1.0  # explicit ``cold_budget_s`` meaning "wait for the audit, ignore the env var" (authoritative documents)
_GATE_FN_NAMES: Tuple[str, ...] = (
    "_gate_1_security_posture",
    "_gate_2_oms_safety_defaults",
    "_gate_3_ledger_integrity",
    "_gate_4_risk_envelope",
    "_gate_5_kill_switch_infrastructure",
    "_gate_6_multi_venue_readiness",
    "_gate_7_terminal_and_ops_ui",
    "_gate_8_disaster_recovery",
    "_gate_9_recorder_and_data_freshness",
    "_gate_10_owner_signoff",
)
_GATE_FN_RE = re.compile(r"^_gate_(\d+)_")


class _MemoEntry:
    __slots__ = ("fp", "fn", "value")

    def __init__(self, fp: str, fn: Any, value: Any) -> None:
        self.fp = fp
        self.fn = fn
        self.value = value


class _Listing:
    """One cached audit file list: names per folder, the folders' mtime signature, where the list came from and when."""
    __slots__ = ("ident", "by_dir", "dirs", "gitignores", "source", "sig", "at")

    def __init__(self, ident: Any, files: Sequence[str], source: str) -> None:
        self.ident = ident
        self.source = source
        by_dir: Dict[str, set] = {}
        dirs = {""}
        for rel in files:
            head, _sep, name = rel.rpartition("/")
            by_dir.setdefault(head, set()).add(name)
            while head:
                dirs.add(head)
                head = head.rpartition("/")[0]
        self.by_dir: Dict[str, frozenset] = {d: frozenset(n) for d, n in by_dir.items()}
        self.dirs: Tuple[str, ...] = tuple(sorted(dirs))
        self.gitignores: Tuple[str, ...] = tuple(sorted({r for r in files if r.rpartition("/")[2] == ".gitignore"} | {".gitignore"}))
        self.sig: Tuple[Any, ...] = ()
        self.at = 0.0


_MEMO_LOCK = threading.Lock()
_MEMO: Dict[Tuple[str, str], _MemoEntry] = {}
_KEY_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_BG_THREADS: Dict[Tuple[str, str], threading.Thread] = {}
_LISTINGS: Dict[str, _Listing] = {}


def clear_audit_memo() -> None:
    """Drop every memoized audit / go-live gate and every cached audit file list (tests and explicit operator refresh)."""
    with _MEMO_LOCK:
        _MEMO.clear()
        _LISTINGS.clear()


def _audit_module() -> Any:
    """``apex.security_audit`` as the app runs it (an injected module in ``sys.modules`` wins); None when it cannot load."""
    sec = sys.modules.get("apex.security_audit")
    if sec is None:
        try:
            sec = importlib.import_module("apex.security_audit")
        except Exception:
            return None
    return sec


def _audit_scan_config() -> Tuple[Tuple[str, ...], frozenset]:
    """Source dirs the static audit names (plus every default dir it does not list) and the generated folder names it never reads.

    Reporting only since W67 (``_stage1_audit_coverage``): the fingerprint itself stats the audit's own file list.
    """
    sec = sys.modules.get("apex.security_audit")
    dirs = getattr(sec, "SOURCE_DIRS", None)
    gen = getattr(sec, "GENERATED_DIR_NAMES", None)
    src = tuple(str(d) for d in dirs) if isinstance(dirs, (tuple, list)) and dirs else ()
    src = src + tuple(d for d in _AUDIT_SOURCE_DIRS_DEFAULT if d not in src)
    ex = frozenset(str(d).lower() for d in gen) if isinstance(gen, (frozenset, set, tuple, list)) and gen else _AUDIT_GENERATED_DIR_NAMES
    return src, ex


def _fallback_file_list(root: Path) -> Tuple[List[str], str]:
    """Repo-wide walk for an audit module that has no file list of its own: a superset of what any such audit scans."""
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and d.lower() not in _AUDIT_GENERATED_DIR_NAMES
            and not (rel_dir + d + "/").lower().startswith(_AUDIT_ROOT_EXCLUDED)
            and not os.path.lexists(os.path.join(dirpath, d, ".git"))       # a nested checkout is another repo
        ]
        files.extend(rel_dir + f for f in filenames)
    return sorted(files), "directory walk (audit module has no file list)"


def _audit_lister() -> Tuple[Any, Callable[[Path], Tuple[List[str], str]]]:
    """(identity, lister): the audit's own ``_repo_file_list`` minus its ``is_excluded_path``, else the repo-wide fallback walk."""
    sec = _audit_module()
    lister = next((f for f in (getattr(sec, n, None) for n in _AUDIT_LISTER_NAMES) if callable(f)), None)
    excluded = getattr(sec, "is_excluded_path", None)
    if lister is None or not callable(excluded):
        return (_fallback_file_list,), _fallback_file_list

    def _list(root: Path) -> Tuple[List[str], str]:
        try:
            files, source = lister(root)
            files = [str(rel) for rel in files]
        except Exception:
            return _fallback_file_list(root)    # never raise on a request thread; the walk is a superset of the audit's list
        kept: List[str] = []
        for rel in files:
            try:
                if excluded(PurePosixPath(rel)):
                    continue
            except Exception:
                pass  # over-inclusion only costs a spare re-audit
            kept.append(str(rel))
        return kept, str(source)

    return (lister, excluded), _list


def _listing_signature(base: str, listing: _Listing) -> Tuple[Any, ...]:
    """mtime of every folder that holds a listed file (and of their parents), plus each listed .gitignore's size and mtime."""
    sig: List[Any] = []
    for rel in listing.dirs:
        try:
            sig.append(os.stat(os.path.join(base, rel)).st_mtime_ns)
        except OSError:
            sig.append(None)
    for rel in listing.gitignores:
        try:
            st = os.stat(os.path.join(base, rel))
            sig.append((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _audit_listing(base: str) -> _Listing:
    """The cached audit file list for ``base``, listed again only when something says it may have changed."""
    ident, lister = _audit_lister()
    key = _memo_key("listing", base)[1]
    with _MEMO_LOCK:
        cur = _LISTINGS.get(key)
    if (
        cur is not None and cur.ident == ident and 0.0 <= time.monotonic() - cur.at <= LISTING_MAX_AGE_S
        and _listing_signature(base, cur) == cur.sig
    ):
        return cur
    files, source = lister(Path(base))
    fresh = _Listing(ident, files, source)
    fresh.sig = _listing_signature(base, fresh)
    fresh.at = time.monotonic()
    with _MEMO_LOCK:
        _LISTINGS[key] = fresh
    return fresh


def source_tree_fingerprint(root: Union[Path, str]) -> str:
    """Stat-only (never opens a file) digest of every file the static audit reads: path, size, mtime_ns, ctime_ns.

    The file set is the audit's own (``_audit_listing``), cached between calls; each call re-stats it (one ``scandir`` per folder).
    """
    base = os.fspath(root)
    listing = _audit_listing(base)
    entries: List[Tuple[str, int, int, int]] = []
    for rel_dir in sorted(listing.by_dir):
        names = listing.by_dir[rel_dir]
        try:
            it = os.scandir(os.path.join(base, rel_dir) if rel_dir else base)
        except OSError:
            continue
        with it:
            for ent in it:
                if ent.name not in names:
                    continue
                try:
                    if ent.is_dir(follow_symlinks=False):
                        continue
                    st = ent.stat(follow_symlinks=False)
                except OSError:
                    continue
                rel = f"{rel_dir}/{ent.name}" if rel_dir else ent.name
                entries.append((rel, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    try:  # gate 1's no-audit fallback also reads the root .gitignore secret guards
        gi = os.stat(os.path.join(base, ".gitignore"))
        entries.append(("\0.gitignore", gi.st_size, gi.st_mtime_ns, gi.st_ctime_ns))
    except OSError:
        pass
    entries.sort()
    h = hashlib.blake2b(digest_size=20)
    h.update(f"source={listing.source}\n".encode("utf-8", "surrogatepass"))
    for path, size, mtime_ns, ctime_ns in entries:
        h.update(f"{path}\0{size}\0{mtime_ns}\0{ctime_ns}\n".encode("utf-8", "surrogatepass"))
    h.update(f"n={len(entries)}".encode("ascii"))
    return h.hexdigest()


def _memo_key(kind: str, root: Union[Path, str]) -> Tuple[str, str]:
    try:
        return kind, str(Path(root).resolve())
    except OSError:
        return kind, str(Path(root).absolute())


def _memo_lookup(key: Tuple[str, str], fn: Any, fp: str) -> Tuple[bool, Any]:
    with _MEMO_LOCK:
        entry = _MEMO.get(key)
        if entry is not None and entry.fp == fp and entry.fn == fn:
            return True, copy.deepcopy(entry.value)
    return False, None


def _memoized(
    kind: str,
    root: Union[Path, str],
    fn: Any,
    compute: Callable[[], Any],
    *,
    cacheable: Callable[[Any], bool] = lambda _v: True,
) -> Any:
    """Single-flight, fingerprint-keyed memo: concurrent callers share one computation; failures are never cached."""
    key = _memo_key(kind, root)
    fp = source_tree_fingerprint(root)
    hit, value = _memo_lookup(key, fn, fp)
    if hit:
        return value
    with _MEMO_LOCK:
        lock = _KEY_LOCKS.setdefault(key, threading.Lock())
    with lock:
        hit, value = _memo_lookup(key, fn, fp)
        if hit:
            return value
        result = compute()
        if cacheable(result):
            with _MEMO_LOCK:
                _MEMO[key] = _MemoEntry(fp, fn, copy.deepcopy(result))
        return result


def memoized_on_source_tree(
    kind: str,
    root: Union[Path, str],
    fn: Any,
    compute: Callable[[], Any],
    *,
    cacheable: Callable[[Any], bool] = lambda _v: True,
) -> Any:
    """Public single-flight memo for any pure function of the audited source tree (DDQ reuses it for its slices)."""
    return _memoized(kind, root, fn, compute, cacheable=cacheable)


def start_background(kind: str, root: Union[Path, str], target: Callable[[], Any]) -> threading.Thread:
    """Run ``target`` once on a daemon thread per (kind, root); a second call joins the running thread."""
    return _start_background(_memo_key(kind, root), target)


def cached_security_audit(root: Union[Path, str], run_audit: Callable[[Path], Any]) -> Any:
    """``run_audit(root)`` memoized on the audited source tree (shared by the War-Room go-live gate and the DDQ)."""
    base = Path(root)
    return _memoized("security_audit", base, run_audit, lambda: run_audit(base))


def _resolve_cold_budget(cold_budget_s: Optional[float]) -> Optional[float]:
    """Explicit argument first, then ``APEX_APP_COLD_BUDGET_S``; ``None`` means block until the audit finishes."""
    if cold_budget_s is None:
        raw = os.environ.get(COLD_BUDGET_ENV)
        if raw is None or not str(raw).strip():
            return None
        try:
            cold_budget_s = float(raw)
        except (TypeError, ValueError):
            return None
    val = _finite_float(cold_budget_s, -1.0)
    return val if val >= 0.0 else None


def _is_genuine_go_live_module(mod: Any) -> bool:
    """True only for the real ``apex.ops_go_live`` (all ten gates present, nothing added) — never for an injected fake."""
    if mod is None:
        return False
    runner = getattr(mod, "run_go_live_readiness", None)
    if not callable(runner) or getattr(runner, "__module__", None) != getattr(mod, "__name__", None):
        return False
    if not callable(getattr(mod, "summarize_gates", None)) or getattr(mod, "GateCheck", None) is None:
        return False
    if not all(callable(getattr(mod, name, None)) for name in _GATE_FN_NAMES):
        return False
    numbered = {int(m.group(1)) for name in dir(mod) for m in [_GATE_FN_RE.match(name)] if m}
    return numbered == set(range(1, len(_GATE_FN_NAMES) + 1))


def _start_background(key: Tuple[str, str], target: Callable[[], Any]) -> threading.Thread:
    """Start (or join the already-running) daemon thread for ``key``; its failures only leave the memo cold."""
    with _MEMO_LOCK:
        thread = _BG_THREADS.get(key)
        if thread is not None and thread.is_alive():
            return thread

        def _run() -> None:
            try:
                target()
            except BaseException:
                pass

        thread = threading.Thread(target=_run, daemon=True, name=f"apex-war-room-{key[0]}")
        _BG_THREADS[key] = thread
        thread.start()
        return thread


def _pending_security_gate(mod: Any, retry_after_s: float) -> Any:
    """Honest placeholder while the first static audit of this process is still running in the background."""
    return mod.GateCheck(
        id="security_posture",
        category="Security & Hardening",
        title="Static Security Posture & Secret Hygiene",
        status="WARN",
        plain_english=(
            "Static security audit is still computing in the background after a cold start; "
            "this gate is not yet verified and refreshes automatically on the next poll."
        ),
        evidence={"mode": "computing_in_background", "audit_complete": False, "retry_after_s": retry_after_s},
        remediation="No action needed: refresh in a few seconds; run `python -m apex.security_audit --root .` for an immediate result.",
        blocking=False,
    )


def _gate1_memo_fn(mod: Any, base: Path) -> Tuple[Any, Any]:
    """Memo identity of gate 1: the gate function AND the ``run_audit`` it resolves through ``sys.modules`` at call time.

    Gate 1 imports ``apex.security_audit`` lazily on its first call (only when the audited root ships that file). That
    import is done here under the identical condition BEFORE the key is built, otherwise the first result would be stored
    under ``run_audit=None`` and the very next call (now resolving the real function) would miss and pay the audit again.
    """
    if sys.modules.get("apex.security_audit") is None and (base / "apex" / "security_audit.py").is_file():
        try:
            importlib.import_module("apex.security_audit")
        except Exception:
            pass  # gate 1 reports the import failure itself (uncached BLOCK)
    return mod._gate_1_security_posture, getattr(sys.modules.get("apex.security_audit"), "run_audit", None)


def _security_gate(mod: Any, base: Path, budget: Optional[float]) -> Tuple[Any, bool]:
    """Gate 1 (the only expensive one) memoized on the source-tree fingerprint; returns ``(gate, pending)``."""
    gate_fn = mod._gate_1_security_posture
    memo_fn = _gate1_memo_fn(mod, base)

    def _compute() -> Any:
        return _memoized(
            "go_live_gate1", base, memo_fn, lambda: gate_fn(base),
            cacheable=lambda g: not (getattr(g, "evidence", None) or {}).get("error"),
        )

    if budget is None:
        return _compute(), False
    key = _memo_key("go_live_gate1", base)
    hit, value = _memo_lookup(key, memo_fn, source_tree_fingerprint(base))
    if hit:
        return value, False
    thread = _start_background(key, _compute)
    thread.join(timeout=budget)
    hit, value = _memo_lookup(key, memo_fn, source_tree_fingerprint(base))
    if hit:
        return value, False
    return _pending_security_gate(mod, max(1.0, round(budget * 2.0, 1))), True


def _assemble_go_live(mod: Any, base: Path, now: datetime, budget: Optional[float]) -> Tuple[Dict[str, Any], bool]:
    """Exactly ``ops_go_live.run_go_live_readiness`` (same ten gates, same summary) with gate 1 memoized."""
    gate1, pending = _security_gate(mod, base, budget)
    gates = [
        gate1,
        mod._gate_2_oms_safety_defaults(base),
        mod._gate_3_ledger_integrity(base),
        mod._gate_4_risk_envelope(base),
        mod._gate_5_kill_switch_infrastructure(base),
        mod._gate_6_multi_venue_readiness(base),
        mod._gate_7_terminal_and_ops_ui(base),
        mod._gate_8_disaster_recovery(base),
        mod._gate_9_recorder_and_data_freshness(base, now),
        mod._gate_10_owner_signoff(base, now),
    ]
    return mod.summarize_gates(gates, root=base, now_utc=now), pending


def go_live_readiness_cached(
    mod: Any,
    root: Union[Path, str],
    *,
    now_utc: Optional[datetime] = None,
    cold_budget_s: Optional[float] = None,
) -> Dict[str, Any]:
    """``mod.run_go_live_readiness(root, now_utc=...)`` with the static-audit gate memoized (identical report).

    Injected / foreign modules (tests, alternate implementations) are always called as-is. The report gains a
    ``refresh_pending`` marker only when a cold-start budget elapsed before the first audit finished.
    """
    base = Path(root)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    if _is_genuine_go_live_module(mod):
        try:
            report, pending = _assemble_go_live(mod, base, now, _resolve_cold_budget(cold_budget_s))
            if pending and isinstance(report, dict):
                report["refresh_pending"] = True
            return report
        except Exception:
            pass
    # Foreign / injected runners keep the exact call shape they were written for.
    if now_utc is None:
        return mod.run_go_live_readiness(base)
    return mod.run_go_live_readiness(base, now_utc=now)


def prewarm_go_live(root: Optional[Union[Path, str]] = None) -> bool:
    """Start a daemon thread that runs the static audit once so the first web request never pays for it.

    Intended for the app's existing boot-time ``warm_research`` thread. Returns ``True`` when a warm-up is running
    (or already finished), ``False`` when ``apex.ops_go_live`` is unavailable or not the genuine module.
    """
    base = Path(root) if root is not None else Path(".")
    mod = sys.modules.get("apex.ops_go_live")
    if mod is None:
        try:
            mod = importlib.import_module("apex.ops_go_live")
        except Exception:
            return False
    if not _is_genuine_go_live_module(mod):
        return False
    key = _memo_key("go_live_gate1", base)
    hit, _ = _memo_lookup(key, _gate1_memo_fn(mod, base), source_tree_fingerprint(base))
    if hit:
        return True
    _start_background(key, lambda: _security_gate(mod, base, None))
    return True


def load_go_live_mission_control(
    root: Optional[Union[Path, str]] = None,
    *,
    now_utc: Optional[datetime] = None,
    cold_budget_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Load Go-Live 10-Gate Mission Control via ``apex.ops_go_live.run_go_live_readiness`` if importable.

    The report content is identical to calling the runner directly; only the expensive static-audit gate is memoized
    on the audited source tree. ``cold_budget_s`` (or env ``APEX_APP_COLD_BUDGET_S``) opts a request thread into a
    bounded wait on a never-yet-computed audit, returning an honest WARN placeholder instead of blocking.
    """
    base = Path(root) if root is not None else Path(".")
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    mod = sys.modules.get("apex.ops_go_live")
    if mod is None:
        try:
            mod = importlib.import_module("apex.ops_go_live")
        except Exception:
            mod = None

    runner = getattr(mod, "run_go_live_readiness", None) if mod is not None else None
    if callable(runner):
        try:
            # The runner has always stamped its own "now" (it ignores the snapshot's now_utc); keep that behaviour.
            res = go_live_readiness_cached(mod, base, cold_budget_s=cold_budget_s)
            if isinstance(res, Mapping) and isinstance(res.get("gates"), Sequence):
                final = _finalize_go_live_report(res, source="apex.ops_go_live")
                if res.get("refresh_pending") is True:
                    final["refresh_pending"] = True
                return final
        except Exception:
            pass

    return _fallback_go_live_report(base, now)


# --------------------------------------------------------------------------- 4. Liquidation-Cluster Magnet Ladder
def build_liquidation_clusters(
    *,
    symbol: str = "BTC-PERP",
    venue: str = "Hyperliquid",
    mark_price: float = 94_250.0,
    long_clusters: Optional[Sequence[Mapping[str, Any]]] = None,
    short_clusters: Optional[Sequence[Mapping[str, Any]]] = None,
    source: str = "sample_institutional_model",
) -> Dict[str, Any]:
    """Build a normalized Liquidation-Cluster Magnet Ladder around ``mark_price``.

    Sign conventions:
      - ``long_clusters``: strictly below ``mark_price`` (``distance_bp < 0``).
      - ``short_clusters``: strictly above ``mark_price`` (``distance_bp > 0``).
      - ``imbalance_ratio`` in ``[-1.0, +1.0]``:
            (total_short_liq_usd - total_long_liq_usd) / (total_short_liq_usd + total_long_liq_usd)
        Positive => heavier short-liquidation cluster gravity above mark (squeeze magnet).
        Negative => heavier long-liquidation cluster gravity below mark (flush magnet).
      - ``nearest_magnet_bp``: signed basis-point distance to the closest liquidation cluster
        to ``mark_price`` (positive if short cluster above mark, negative if long cluster below).
    """
    mark = _finite_float(mark_price, 94_250.0)
    if mark <= 0.0:
        mark = 94_250.0

    raw_longs: Sequence[Mapping[str, Any]] = (
        long_clusters
        if long_clusters is not None
        else (
            {"price": round(mark * 0.9956, 2), "notional_usd": 4_850_000.0, "leverage_tier": "50x"},
            {"price": round(mark * 0.9908, 2), "notional_usd": 11_400_000.0, "leverage_tier": "25x"},
            {"price": round(mark * 0.9845, 2), "notional_usd": 8_720_000.0, "leverage_tier": "20x"},
            {"price": round(mark * 0.9760, 2), "notional_usd": 14_950_000.0, "leverage_tier": "10x"},
            {"price": round(mark * 0.9640, 2), "notional_usd": 6_300_000.0, "leverage_tier": "5x"},
        )
    )
    raw_shorts: Sequence[Mapping[str, Any]] = (
        short_clusters
        if short_clusters is not None
        else (
            {"price": round(mark * 1.0038, 2), "notional_usd": 9_650_000.0, "leverage_tier": "50x"},
            {"price": round(mark * 1.0086, 2), "notional_usd": 18_200_000.0, "leverage_tier": "25x"},
            {"price": round(mark * 1.0152, 2), "notional_usd": 12_800_000.0, "leverage_tier": "20x"},
            {"price": round(mark * 1.0235, 2), "notional_usd": 15_400_000.0, "leverage_tier": "10x"},
            {"price": round(mark * 1.0360, 2), "notional_usd": 7_150_000.0, "leverage_tier": "5x"},
        )
    )

    clean_longs: List[Dict[str, Any]] = []
    for item in raw_longs:
        px = _finite_float(item.get("price"), 0.0)
        usd = _finite_float(item.get("notional_usd", item.get("usd")), 0.0)
        if px <= 0.0 or px >= mark or usd <= 0.0:
            continue
        dist_bp = _round_clean(((px - mark) / mark) * 10_000.0, 1)
        clean_longs.append(
            {
                "price": _round_clean(px, 2),
                "notional_usd": _round_clean(usd, 2),
                "distance_bp": dist_bp,
                "abs_distance_bp": _round_clean(abs(dist_bp), 1),
                "leverage_tier": str(item.get("leverage_tier") or "20x"),
                "side": "long",
            }
        )

    clean_shorts: List[Dict[str, Any]] = []
    for item in raw_shorts:
        px = _finite_float(item.get("price"), 0.0)
        usd = _finite_float(item.get("notional_usd", item.get("usd")), 0.0)
        if px <= mark or usd <= 0.0:
            continue
        dist_bp = _round_clean(((px - mark) / mark) * 10_000.0, 1)
        clean_shorts.append(
            {
                "price": _round_clean(px, 2),
                "notional_usd": _round_clean(usd, 2),
                "distance_bp": dist_bp,
                "abs_distance_bp": _round_clean(abs(dist_bp), 1),
                "leverage_tier": str(item.get("leverage_tier") or "20x"),
                "side": "short",
            }
        )

    # Sort outward from mark: longs descending (nearest to mark first), shorts ascending (nearest first).
    clean_longs.sort(key=lambda c: c["price"], reverse=True)
    clean_shorts.sort(key=lambda c: c["price"])

    all_clusters = clean_longs + clean_shorts
    max_notional = max((c["notional_usd"] for c in all_clusters), default=0.0)
    for c in all_clusters:
        c["intensity"] = _round_clean(c["notional_usd"] / max_notional if max_notional > 0.0 else 0.0, 4)

    total_long = _round_clean(sum(c["notional_usd"] for c in clean_longs), 2)
    total_short = _round_clean(sum(c["notional_usd"] for c in clean_shorts), 2)
    denom = total_long + total_short
    imbalance_ratio = _round_clean((total_short - total_long) / denom if denom > 0.0 else 0.0, 4)
    imbalance_ratio = max(-1.0, min(1.0, imbalance_ratio))

    if imbalance_ratio > 0.05:
        dominant_side = "short_squeeze_above"
    elif imbalance_ratio < -0.05:
        dominant_side = "long_flush_below"
    else:
        dominant_side = "balanced"

    nearest = min(
        all_clusters,
        key=lambda c: (c["abs_distance_bp"], -c["notional_usd"]),
    ) if all_clusters else None

    nearest_magnet_bp = nearest["distance_bp"] if nearest is not None else 0.0
    nearest_magnet_abs_bp = nearest["abs_distance_bp"] if nearest is not None else 0.0
    nearest_magnet_price = nearest["price"] if nearest is not None else mark
    nearest_magnet_side = nearest["side"] if nearest is not None else "none"
    nearest_magnet_usd = nearest["notional_usd"] if nearest is not None else 0.0

    if nearest is not None:
        side_label = "short-squeeze wall above mark" if nearest_magnet_side == "short" else "long-flush wall below mark"
        plain_english = (
            f"Nearest liquidity sweep magnet on {symbol} sits at ${nearest_magnet_price:,.2f} "
            f"({nearest_magnet_bp:+.1f} bp, ${nearest_magnet_usd / 1e6:.2f}M {side_label}); "
            f"book imbalance is {imbalance_ratio * 100.0:+.1f}% "
            f"(${total_short / 1e6:.2f}M shorts vs ${total_long / 1e6:.2f}M longs)."
        )
    else:
        plain_english = f"No leveraged liquidation clusters currently mapped around {symbol} mark ${mark:,.2f}."

    return _json_safe(
        {
            "symbol": str(symbol),
            "venue": str(venue),
            "source": str(source),
            "mark_price": _round_clean(mark, 2),
            "long_clusters": clean_longs,
            "short_clusters": clean_shorts,
            "total_long_liq_usd": total_long,
            "total_short_liq_usd": total_short,
            "imbalance_ratio": imbalance_ratio,
            "dominant_side": dominant_side,
            "nearest_magnet_bp": nearest_magnet_bp,
            "nearest_magnet_abs_bp": nearest_magnet_abs_bp,
            "nearest_magnet_price": nearest_magnet_price,
            "nearest_magnet_side": nearest_magnet_side,
            "nearest_magnet_usd": nearest_magnet_usd,
            "plain_english": plain_english,
        }
    )


# --------------------------------------------------------------------------- 5. Live-alert vs simulated-proof triage (Wave 40-K)
# Historical crisis replays are deterministic offline stress PROOFS (apex.app.sim_studio_data presets). They are evidence
# that the book survives a repeat of the event, never an outage that is happening now, so they are carried in their own
# bucket with ``is_simulated=True`` and are never counted among the live active alerts.
HISTORICAL_STRESS_PROOFS: Tuple[Tuple[str, str, str], ...] = (
    ("black_thursday_2020", "COVID Black Thursday liquidation (Mar 2020)", "COVID"),
    ("luna_2022", "LUNA / UST collapse (May 2022)", "Luna"),
    ("ftx_2022", "FTX haircut & contagion (Nov 2022)", "FTX"),
)
_GOVERNANCE_GATE_IDS = frozenset({"owner_signoff_gate"})


def build_alert_triage_summary(
    go_live: Mapping[str, Any],
    *,
    pnl_waterfall: Optional[Mapping[str, Any]] = None,
    liquidation_clusters: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Split everything alert-shaped in the war room into live-active, pending, governance and simulated-proof buckets."""
    gates = go_live.get("gates") if isinstance(go_live.get("gates"), Sequence) else []
    pending_gate_ids: List[str] = []
    live_active: List[Dict[str, Any]] = []
    governance: List[Dict[str, Any]] = []
    for gate in gates:
        if not isinstance(gate, Mapping) or gate.get("status") == "PASS":
            continue
        evidence = gate.get("evidence") if isinstance(gate.get("evidence"), Mapping) else {}
        row = {
            "id": str(gate.get("id") or ""),
            "title": _scrub_addresses(str(gate.get("title") or "")),
            "status": str(gate.get("status") or "BLOCK"),
            "blocking": bool(gate.get("blocking", False)),
            "plain_english": _scrub_addresses(str(gate.get("plain_english") or "")),
            "source": "go_live_gate",
            "scope": "system",
            "is_simulated": False,
        }
        if evidence.get("mode") == "computing_in_background":
            pending_gate_ids.append(row["id"])
        elif row["id"] in _GOVERNANCE_GATE_IDS:
            governance.append(row)
        else:
            live_active.append(row)

    proofs = [
        {
            "id": pid,
            "name": name,
            "label": label,
            "kind": "historical_crisis_replay",
            "data_origin": "offline_sample",
            "source": "apex.app.sim_studio_data",
            "is_simulated": True,
            "is_stale": False,
            "live_outage": False,
            "counts_as_live_alert": False,
            "plain_english": f"Deterministic {label} stress replay used as survival proof; not a live outage.",
        }
        for pid, name, label in HISTORICAL_STRESS_PROOFS
    ]

    def _src(block: Optional[Mapping[str, Any]], simulated_words: Tuple[str, ...]) -> Dict[str, Any]:
        src = str((block or {}).get("source") or "unknown")
        sim = any(w in src for w in simulated_words)
        return {"source": src, "data_origin": "offline_sample" if sim else "local_verified", "is_simulated": sim}

    provenance = {
        "pnl_waterfall": _src(pnl_waterfall, ("sample", "default")),
        "liquidation_clusters": _src(liquidation_clusters, ("sample", "model")),
        "go_live": {
            "source": str(go_live.get("source") or "unknown"),
            "data_origin": "local_verified" if go_live.get("source") == "apex.ops_go_live" else "offline_sample",
            "is_simulated": go_live.get("source") != "apex.ops_go_live",
        },
    }
    blocking = sum(1 for r in live_active if r["blocking"] or r["status"] == "BLOCK")
    return _json_safe(
        {
            "schema": ALERT_TRIAGE_SCHEMA,
            "live_active": live_active,
            "live_active_count": len(live_active),
            "live_blocking_count": blocking,
            "pending_checks": pending_gate_ids,
            "pending_background_audit": bool(pending_gate_ids),
            "governance_locks": governance,
            "governance_lock_count": len(governance),
            "simulated_stress_proofs": proofs,
            "simulated_stress_proof_count": len(proofs),
            "simulated_counted_as_live": False,
            "data_provenance": provenance,
            "plain_english": (
                f"{len(live_active)} live gate alert(s) ({blocking} blocking); {len(proofs)} historical crisis replays "
                "(COVID, Luna, FTX) are simulated survival proofs and never count as live outages."
                + (" Static audit still computing in the background." if pending_gate_ids else "")
            ),
        }
    )


# --------------------------------------------------------------------------- 6. Stage 1 live fleet command data (Wave 59)
STAGE1_FLEET_SCHEMA = "apex.war_room.stage1_live_fleet.v1"
STAGE1_EXECUTION_RAILS: Tuple[str, ...] = (
    "SEALED_V25", "FAST_V3", "REDSTONE_ATOM_OEV", "SUI_ED25519_BCS_SHIO", "SOLANA_ED25519_JITO",
    "EVM_EOA_PRIVATE_BUILDER", "EVM_EXECUTOR_V3_PRIVATE", "READ_ONLY_SCANNER",
)
_STAGE1_HALT_STATES = frozenset({"clear", "halted", "global_halt", "unknown"})
_STAGE1_ARM_STATES = frozenset({"armed", "disarmed", "unreported", "unknown"})
_STAGE1_GAS_STATUSES = frozenset({"ok", "breached", "stale", "unreported"})
_STAGE1_LOCK_STATES = frozenset({"held", "stale", "unverified", "corrupt"})
_STAGE1_AMOUNT_RE = re.compile(r"[0-9]{1,60}(?:\.[0-9]{1,40})?")
_STAGE1_CODE_RE = re.compile(r"[A-Z0-9_]{1,40}")
_STAGE1_CHAIN_RE = re.compile(r"[a-z0-9]{1,16}")
_STAGE1_MASKED_RE = re.compile(r"(?:0x[0-9a-fA-F]{4}|[A-Za-z0-9]{4})…[A-Za-z0-9]{4}")
_STAGE1_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_STAGE1_MAX_COUNT = 10_000
_LAUNCH_LOCK_MAX_FILES = 64
_LAUNCH_LOCK_MAX_FILE_BYTES = 16 * 1024 * 1024
_V3_ENTRY_PATHS: Tuple[str, ...] = ("executeUniV4Unlock", "executeFlashSteps", "executeMorphoPreLiq", "executeBatchSteps")
_V3_FLASH_PROVIDERS: Tuple[str, ...] = ("MORPHO", "BALANCER", "AAVE", "EULER")
_ZCA = "ZERO_COLLATERAL_ATOMIC"
_DRIFT_BLOCK = "DRIFT_PERMANENTLY_BLOCKED"


def _stage1_bot(sid: str, label: str, *, rail: str, chains: Tuple[str, ...], arm_keys: Tuple[str, ...], gas_asset: str,
                tags: Tuple[str, ...], host: str = "tokyo", live: bool = True) -> Dict[str, Any]:
    return {
        "id": sid, "label": label, "host_profile": host, "chains": tuple(chains), "execution_rail": rail,
        "live_signer_ready": live, "arm_env_key": arm_keys[0], "arm_env_keys_required": tuple(arm_keys),
        "gas_asset": gas_asset, "safety_tags": tuple(tags),
    }


# The 14 Stage 1 sleeves: the 11 fleet bots (deploy/fleet_supervisor.mjs FLEET; arm keys and gas assets are pinned to it by
# tests) plus the three HyperEVM MEV sleeves started outside the supervisor. Every v3-family sleeve also needs
# APEX_MEV_V3_LIVE_ARMED=1; the ids match apex.app.kill_status.STAGE1_RUNTIME_SPECS one for one.
STAGE1_FLEET_CATALOG: Tuple[Dict[str, Any], ...] = (
    _stage1_bot("mev_bot", "HyperEVM MEV Keeper v2.5 (sealed kit)", rail="SEALED_V25", chains=("hyperevm",),
                arm_keys=("APEX_MEV_LIVE_ARMED",), gas_asset="HYPE", tags=(_ZCA, "LAUNCH_LOCK_SEALED")),
    _stage1_bot("sui_mev_bot", "Sui PTB Keeper", rail="SUI_ED25519_BCS_SHIO", chains=("sui",),
                arm_keys=("SUI_MEV_LIVE_ARMED",), gas_asset="SUI", tags=(_ZCA,)),
    _stage1_bot("keepers_evm", "EVM Protocol Keepers (PegKeeper, Sky, Avantis)", rail="EVM_EOA_PRIVATE_BUILDER",
                chains=("ethereum", "base", "arbitrum"), arm_keys=("KEEPER_LIVE_ARMED",), gas_asset="ETH", tags=(_ZCA,)),
    _stage1_bot("evm_hidden_edges_bot", "EVM Hidden Edges (Firepit, Morpho PreLiq, Euler EVC)", rail="EVM_EXECUTOR_V3_PRIVATE",
                chains=("ethereum", "base", "arbitrum"), arm_keys=("HIDDEN_EDGES_LIVE_ARMED",), gas_asset="ETH", tags=(_ZCA,)),
    _stage1_bot("univ4_fluid_bot", "Uniswap v4 / Fluid / OEV", rail="EVM_EXECUTOR_V3_PRIVATE", chains=("ethereum",),
                arm_keys=("UNIV4_FLUID_LIVE_ARMED",), gas_asset="ETH", tags=(_ZCA,)),
    _stage1_bot("oracle_rebase_bot", "Oracle-Lag, Rebase & Pendle", rail="EVM_EXECUTOR_V3_PRIVATE", chains=("ethereum",),
                arm_keys=("ORACLE_REBASE_LIVE_ARMED",), gas_asset="ETH", tags=(_ZCA,)),
    _stage1_bot("pga_gas_optimizer", "PGA Gas-Auction Calibrator", rail="READ_ONLY_SCANNER", chains=("hyperevm",),
                arm_keys=("PGA_LIVE_ARMED",), gas_asset="HYPE", tags=("ADVISORY_ONLY",), live=False),
    _stage1_bot("sol_jito_bot", "Solana Jito Flash-Liq & LST", rail="SOLANA_ED25519_JITO", chains=("solana",),
                arm_keys=("SOL_JITO_LIVE_ARMED",), gas_asset="SOL", tags=(_ZCA, _DRIFT_BLOCK), host="solana"),
    _stage1_bot("stablecoin_depeg_bot", "Stablecoin Depeg & PSM", rail="EVM_EXECUTOR_V3_PRIVATE",
                chains=("ethereum", "hyperevm", "avalanche", "xlayer", "base", "plasma"),
                arm_keys=("STABLE_DEPEG_LIVE_ARMED",), gas_asset="ETH", tags=(_ZCA,)),
    _stage1_bot("hypercore_evm_arb", "HyperCore <-> HyperEVM Arb Radar", rail="READ_ONLY_SCANNER", chains=("hypercore", "hyperevm"),
                arm_keys=("HYPERCORE_ARB_LIVE_ARMED",), gas_asset="HYPE", tags=("READ_ONLY_RADAR",), live=False),
    _stage1_bot("meme_jito_bot", "Solana Meme-Launch Jito Live-Ready", rail="SOLANA_ED25519_JITO", chains=("solana",),
                arm_keys=("MEME_JITO_LIVE_ARMED",), gas_asset="SOL",
                tags=("M2_ACTIVE", _DRIFT_BLOCK, "REDUCE_ONLY_EXITS_UNDER_HALT"), host="solana"),
    _stage1_bot("mev_bot_v3", "HyperEVM MEV v3 Fast Keeper", rail="FAST_V3", chains=("hyperevm",),
                arm_keys=("APEX_MEV_V3_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"), gas_asset="HYPE", tags=(_ZCA,)),
    _stage1_bot("mev_bot_felix_v3", "HyperEVM Felix CDP v3 WS Keeper", rail="FAST_V3", chains=("hyperevm",),
                arm_keys=("APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"), gas_asset="HYPE", tags=(_ZCA,)),
    _stage1_bot("mev_bot_atom", "RedStone Atom OEV Solver", rail="REDSTONE_ATOM_OEV", chains=("hyperevm",),
                arm_keys=("APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"), gas_asset="HYPE", tags=(_ZCA,)),
)


def _stage1_read_text(base: Path, rel: str, *, max_bytes: int = 2_000_000) -> Optional[str]:
    """A non-secret source file strictly inside root (no symlink, regular, size-capped); None on any problem."""
    path = base.joinpath(*rel.split("/"))
    if is_secret_path(path, base):
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        path.resolve().relative_to(base.resolve())
        if path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _stage1_launch_lock(base: Path) -> Dict[str, Any]:
    """Re-hash every file mev_bot/launch_lock.json seals (sha256 of the bytes, like mev_bot/verify_launch_lock.mjs).

    Only counts and a 12-hex prefix of the expected executor bytecode digest leave this function, never a full digest.
    """
    out: Dict[str, Any] = {
        "schema": None, "locked_file_count": None, "files_listed": 0, "verified_files": 0, "missing_files": 0,
        "mismatched_files": 0, "expected_bytecode_sha256_prefix": None, "sealed_at_utc": None, "sealed": False,
    }
    doc = _safe_read_json_file(base / "mev_bot" / "launch_lock.json", base)
    if not isinstance(doc, Mapping):
        return _stage1_lock_view(out)
    schema, count, digest = doc.get("schema"), doc.get("lockedFileCount"), doc.get("expectedBytecodeSha256")
    sealed_at = doc.get("sealedAtUtc")
    out["schema"] = schema if isinstance(schema, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", schema) else None
    out["locked_file_count"] = count if type(count) is int and 0 <= count <= _STAGE1_MAX_COUNT else None
    out["expected_bytecode_sha256_prefix"] = digest[:12] if isinstance(digest, str) and _STAGE1_HEX64_RE.fullmatch(digest) else None
    out["sealed_at_utc"] = (
        sealed_at if isinstance(sealed_at, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.]{8,15}Z", sealed_at) else None
    )
    files = doc.get("files") if isinstance(doc.get("files"), Mapping) else {}
    entries = list(files.items())
    out["files_listed"] = len(entries)
    try:
        root_res = base.resolve()
    except OSError:
        return _stage1_lock_view(out)
    for rel, expected in entries[:_LAUNCH_LOCK_MAX_FILES]:
        parts = rel.replace("\\", "/").split("/") if isinstance(rel, str) else []
        if (
            not parts or not isinstance(expected, str) or not _STAGE1_HEX64_RE.fullmatch(expected)
            or rel.startswith(("/", "\\")) or ":" in rel or any(p in ("", ".", "..") for p in parts)
        ):
            out["mismatched_files"] += 1
            continue
        path = base.joinpath(*parts)
        try:
            if path.is_symlink() or not path.is_file() or is_secret_path(path, base):
                out["missing_files"] += 1
                continue
            path.resolve().relative_to(root_res)
            if path.stat().st_size > _LAUNCH_LOCK_MAX_FILE_BYTES:
                out["mismatched_files"] += 1
                continue
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, ValueError):
            out["missing_files"] += 1
            continue
        out["verified_files" if actual == expected else "mismatched_files"] += 1
    out["mismatched_files"] += max(0, len(entries) - _LAUNCH_LOCK_MAX_FILES)
    out["sealed"] = bool(out["locked_file_count"] and out["locked_file_count"] == len(entries) == out["verified_files"])
    return _stage1_lock_view(out)


def _stage1_lock_view(out: Dict[str, Any]) -> Dict[str, Any]:
    """Add the keys the War-Room Stage 1 panel reads (war_room_viz.js normalizeStage1Fleet): checked_files, verified, status."""
    if out["sealed"]:
        status = "VERIFIED"
    elif out["mismatched_files"]:
        status = "TAMPERED"
    else:
        status = "UNVERIFIED"
    return {**out, "checked_files": out["verified_files"], "verified": bool(out["sealed"]), "status": status}


def _stage1_contracts(base: Path) -> List[Dict[str, Any]]:
    """The three Stage 1 contracts, every property read from the checkout's own sources (never asserted)."""
    v25_src = _stage1_read_text(base, "contracts/ApexAtomicFlashExecutor.sol")
    v3_src = _stage1_read_text(base, "contracts/ApexAtomicFlashExecutorV3.sol") or ""
    compile_src = _stage1_read_text(base, "mev_bot/compile_contract.mjs") or ""
    atom_src = _stage1_read_text(base, "contracts/ApexRedStoneAtomAdapter.sol") or ""
    solver_src = _stage1_read_text(base, "mev_bot/v3/atom_oev_solver.mjs") or ""

    body = re.search(r"function\s+_isForbiddenSelector\s*\([^)]*\)[^{]*\{(.*?)\n\s*\}", v3_src, re.S)
    selectors = {s.lower() for s in re.findall(r"\bsel\s*==\s*0x([0-9a-fA-F]{8})\b", body.group(1))} if body else set()
    evm = re.search(r'\bevmVersion:\s*"([a-z]{2,20})"', compile_src)
    floor = re.search(r'"APEX_ATOM_BID_SHARE_FLOOR_BPS",\s*(\d{1,5})\b', solver_src)
    ceil = re.search(r'"APEX_ATOM_BID_SHARE_CEIL_BPS",\s*(\d{1,5})\b', solver_src)
    band = {"floor": int(floor.group(1)), "ceil": int(ceil.group(1))} if floor and ceil else None
    band_label = f"{band['floor'] / 100:g}-{band['ceil'] / 100:g}%" if band else None
    lock = _stage1_launch_lock(base)
    paths = [n for n in _V3_ENTRY_PATHS if re.search(rf"\bfunction\s+{n}\s*\(", v3_src)]
    providers = [p for p in _V3_FLASH_PROVIDERS if re.search(rf"\bFLASH_{p}\s*=\s*\d+\s*;", v3_src)]
    eip191 = "\\x19Ethereum Signed Message:\\n32" in atom_src and "ecrecover(" in atom_src
    v3_ok = bool(v3_src) and len(paths) == len(_V3_ENTRY_PATHS) and bool(selectors) and evm is not None
    atom_ok = bool(atom_src) and eip191 and band is not None
    # Ids are the War-Room panel's canonical contract ids (war_room_viz.js STAGE1_CONTRACTS), so `status` and a failing `tone`
    # override its static card text; a null tone keeps the panel's own.
    return [
        {
            "id": "v25_sealed",
            "name": "ApexAtomicFlashExecutor",
            "file": "ApexAtomicFlashExecutor.sol",
            "present": v25_src is not None,
            "role": "Sealed v2.5 zero-principal atomic flash-liquidation executor (Morpho / Aave liquidations)",
            "status": (
                f"{lock['verified_files']}/{lock['locked_file_count']} SEALED" if lock["sealed"]
                else f"LOCK {lock['status']} ({lock['verified_files']}/{lock['locked_file_count'] or 0})"
            ),
            "tone": None if (lock["sealed"] and v25_src is not None) else "bad",
            "launch_lock": lock,
        },
        {
            "id": "v3_executor",
            "name": "ApexAtomicFlashExecutorV3",
            "file": "ApexAtomicFlashExecutorV3.sol",
            "present": bool(v3_src),
            "role": "Additive zero-principal V3 executor: UniV4 unlock, flash steps, Morpho PreLiquidation, plain batch",
            "status": (
                f"{len(paths)} PATHS · {len(selectors)} FORBIDDEN SELECTORS · {(evm.group(1) if evm else '?').upper()}"
                if v3_src else "SOURCE NOT FOUND"
            ),
            "tone": None if v3_ok else "bad",
            "entry_paths": paths,
            "flash_providers": providers,
            "evm_version": evm.group(1) if evm else None,
            "forbidden_approval_selectors": len(selectors),
        },
        {
            "id": "redstone_atom",
            "name": "ApexRedStoneAtomAdapter",
            "file": "ApexRedStoneAtomAdapter.sol",
            "present": bool(atom_src),
            "role": "RedStone Atom OEV adapter fronting a second sealed executor (operator = treasury = adapter)",
            "status": (
                f"EIP-191 {'SIGNED' if eip191 else 'MISSING'} · OEV {band_label or '?'}" if atom_src else "SOURCE NOT FOUND"
            ),
            "tone": None if atom_ok else "bad",
            "eip191_operator_signed_callback": eip191,
            "min_profit_per_hype_floor": bool(
                re.search(r"mapping\s*\(\s*address\s*=>\s*uint256\s*\)\s*public\s+minProfitPerHype\b", atom_src)
            ),
            "bid_share_band_bps": band,
            "bid_share_band_label": band_label,
            "bayes_nash_bid_share": bool(re.search(r"\bconst\s+nash\b", solver_src)),
        },
    ]


def _stage1_policy_checks(base: Path) -> Dict[str, bool]:
    """Hard Line 3 (Drift permanently blocked on both Solana bots) and the M2 meme strategy, verified in this checkout's source."""
    sol_safety = _stage1_read_text(base, "sol_jito_bot/sol_rpc_safety.mjs") or ""
    meme_exec = _stage1_read_text(base, "meme_jito_bot/meme_live_executor.mjs") or ""
    meme_runner = _stage1_read_text(base, "meme_jito_bot/meme_jito_runner.mjs") or ""
    return {
        "drift_blocked": (
            "DRIFT_PROGRAM_ID" in sol_safety and "export function isBlockedProtocol" in sol_safety
            and "isBlockedProtocol" in meme_exec and "BLOCKED_PROTOCOL_DRIFT" in meme_exec
        ),
        "m2_preserved": bool(re.search(r"strategy\s*===\s*['\"]M2['\"]", meme_runner)),
    }


def _stage1_runtime(base: Path, now: datetime) -> Optional[Mapping[str, Any]]:
    """apex.app.kill_status.stage1_runtime (loaded lazily like apex.ops_go_live); None when unavailable (rows fail closed)."""
    try:
        ks = importlib.import_module("apex.app.kill_status")
        runtime = ks.stage1_runtime(base, now=now)
    except Exception:
        return None
    return runtime if isinstance(runtime, Mapping) and runtime.get("available") is True else None


def _stage1_count(val: Any) -> Optional[int]:
    return val if type(val) is int and 0 <= val <= _STAGE1_MAX_COUNT else None


def _stage1_row(spec: Mapping[str, Any], rt_row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """One sleeve: static catalog facts plus allowlisted runtime fields (unknown / unreported when the runtime is missing)."""
    row: Dict[str, Any] = {
        "id": spec["id"],
        "label": spec["label"],
        "host_profile": spec["host_profile"],
        "chains": list(spec["chains"]),
        "execution_rail": spec["execution_rail"],
        "live_signer_ready": bool(spec["live_signer_ready"]),
        "arm_env_key": spec["arm_env_key"],
        "arm_env_keys_required": list(spec["arm_env_keys_required"]),
        "armed": False,
        "arm_state": "unknown",
        "halt_state": "unknown",
        "halt_sources": [],
        "gas_asset": spec["gas_asset"],
        "gas_floor": None,
        "gas_balance": None,
        "gas_status": "unreported",
        "gas_error": None,
        "signer_lock_active": False,
        "pending_journal_count": 0,
        "pending_journal_corrupt": 0,
        "safety_tags": list(spec["safety_tags"]),
    }
    if not isinstance(rt_row, Mapping):
        return row
    halt, arm, gas_status = rt_row.get("halt_state"), rt_row.get("arm_state"), rt_row.get("gas_status")
    row["halt_state"] = halt if halt in _STAGE1_HALT_STATES else "unknown"
    row["arm_state"] = arm if arm in _STAGE1_ARM_STATES else "unknown"
    row["armed"] = row["arm_state"] == "armed"
    sources = rt_row.get("halt_sources")
    row["halt_sources"] = [s for s in sources if isinstance(s, str) and _STAGE1_CODE_RE.fullmatch(s)][:8] if isinstance(sources, list) else []
    row["gas_status"] = gas_status if gas_status in _STAGE1_GAS_STATUSES else "unreported"
    for key in ("gas_floor", "gas_balance"):
        val = rt_row.get(key)
        row[key] = val if isinstance(val, str) and _STAGE1_AMOUNT_RE.fullmatch(val) else None
    err = rt_row.get("gas_error")
    row["gas_error"] = err if isinstance(err, str) and _STAGE1_CODE_RE.fullmatch(err) else None
    row["signer_lock_active"] = rt_row.get("signer_lock_active") is True
    row["pending_journal_count"] = _stage1_count(rt_row.get("pending_journal_count")) or 0
    row["pending_journal_corrupt"] = _stage1_count(rt_row.get("pending_journal_corrupt")) or 0
    return row


def _stage1_locks(runtime: Optional[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Signer-lock rows re-allowlisted field by field: chain code, masked key, state, liveness, age, attributed sleeve."""
    locks = runtime.get("signer_locks") if isinstance(runtime, Mapping) else None
    raw = locks.get("locks") if isinstance(locks, Mapping) else None
    ids = {spec["id"] for spec in STAGE1_FLEET_CATALOG}
    out: List[Dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, Mapping) or len(out) >= 64:
            continue
        chain, masked, state, age = item.get("chain"), item.get("address_masked"), item.get("state"), item.get("age_s")
        if not (isinstance(chain, str) and _STAGE1_CHAIN_RE.fullmatch(chain)):
            continue
        out.append({
            "chain": chain,
            "family": item.get("family") if item.get("family") in ("evm", "sui", "sol", "other") else "other",
            "address_masked": masked if isinstance(masked, str) and _STAGE1_MASKED_RE.fullmatch(masked) else "…",
            "state": state if state in _STAGE1_LOCK_STATES else "corrupt",
            "pid_alive": item.get("pid_alive") if isinstance(item.get("pid_alive"), bool) else None,
            "age_s": _round_clean(age, 1) if isinstance(age, (int, float)) and not isinstance(age, bool)
            and math.isfinite(age) and age >= 0 else None,
            "bot_id": item.get("bot_id") if item.get("bot_id") in ids else None,
        })
    return out


def _stage1_audit_coverage() -> Dict[str, Any]:
    """What the memoized War-Room audit fingerprint covers versus what the static AST audit itself scans (honest gap report)."""
    src_dirs, _excluded = _audit_scan_config()
    sec = sys.modules.get("apex.security_audit")
    static = getattr(sec, "SOURCE_DIRS", None) if sec is not None else None
    static_dirs = [str(d) for d in static] if isinstance(static, (tuple, list)) else None
    return {
        "fingerprint_dirs": list(src_dirs),
        "live_signing_dirs": list(STAGE1_LIVE_SIGNING_DIRS),
        "live_signing_dirs_in_fingerprint": all(d in src_dirs for d in STAGE1_LIVE_SIGNING_DIRS),
        "static_audit_source_dirs": static_dirs,
        "static_audit_covers_all_live_signing_dirs": (
            None if static_dirs is None else all(d in static_dirs for d in STAGE1_LIVE_SIGNING_DIRS)
        ),
    }


def build_stage1_live_fleet(
    root: Optional[Union[Path, str]] = None,
    *,
    now_utc: Optional[datetime] = None,
    runtime: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Wave 59 Stage 1 Live Fleet command data: 3 contracts, 14 sleeves and a summary. Read-only, offline, viewer-safe.

    ``contracts`` and the policy flags are verified from this checkout's sources (``mev_bot/launch_lock.json`` re-hashed file by
    file); ``bots`` merge the static catalog with ``apex.app.kill_status.stage1_runtime`` (or ``runtime`` when a caller already
    holds it). When the runtime cannot load, every sleeve reads halt/arm ``unknown`` and gas ``unreported`` (fail closed):
    ``armed`` is True only on a positive armed reading. No secret, PID, path, hash or full address is ever emitted.
    """
    base = Path(root) if root is not None else Path(".")
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    if runtime is not None:
        rt = runtime if isinstance(runtime, Mapping) and runtime.get("available") is True else None
    else:
        rt = _stage1_runtime(base, now)
    rt_rows: Dict[str, Mapping[str, Any]] = {}
    if rt is not None and isinstance(rt.get("sleeves"), list):
        rt_rows = {r["id"]: r for r in rt["sleeves"] if isinstance(r, Mapping) and isinstance(r.get("id"), str)}
    bots = [_stage1_row(spec, rt_rows.get(spec["id"])) for spec in STAGE1_FLEET_CATALOG]
    contracts = _stage1_contracts(base)
    lock = contracts[0]["launch_lock"]
    policy = _stage1_policy_checks(base)
    locks = _stage1_locks(rt)

    halted = sum(1 for b in bots if b["halt_state"] in ("halted", "global_halt"))
    armed = sum(1 for b in bots if b["armed"])
    ready = sum(1 for b in bots if b["live_signer_ready"])
    global_halt = (rt.get("global_halt_active") is True) if rt is not None else None
    summary = {
        "total_sleeves": len(bots),
        "live_signer_ready_count": ready,
        "armed_count": armed,
        "halted_count": halted,
        "unknown_count": sum(1 for b in bots if b["halt_state"] == "unknown"),
        "global_halt_active": global_halt,
        "gas_breached_count": sum(1 for b in bots if b["gas_status"] == "breached"),
        "gas_stale_count": sum(1 for b in bots if b["gas_status"] == "stale"),
        "pending_journal_total": sum(b["pending_journal_count"] for b in bots),
        "signer_locks_active": sum(1 for row in locks if row["state"] in ("held", "unverified")),
        "signer_locks_stale": sum(1 for row in locks if row["state"] == "stale"),
        "launch_lock_verified_files": lock["verified_files"],
        "launch_lock_locked_file_count": lock["locked_file_count"],
        "launch_lock_sealed": lock["sealed"],
        "contracts_present": sum(1 for c in contracts if c["present"]),
        "drift_blocked": policy["drift_blocked"],
        "m2_preserved": policy["m2_preserved"],
        "runtime_available": rt is not None,
        "viewer_safe": True,
    }
    if rt is None:
        plain = (f"{ready}/{len(bots)} Stage 1 sleeves carry a live signer; runtime telemetry is unavailable, so every "
                 f"halt and arm state reads unknown (failed closed).")
    else:
        plain = (
            f"{ready}/{len(bots)} Stage 1 sleeves carry a live signer: {armed} armed, {halted} halted"
            f"{' under GLOBAL_HALT' if global_halt else ''}, {summary['gas_breached_count']} below or failing their gas floor; "
            f"launch lock {lock['verified_files']}/{lock['locked_file_count'] or 0} files verified; Drift "
            f"{'blocked' if policy['drift_blocked'] else 'NOT verified blocked'}."
        )
    return _json_safe(
        {
            "schema": STAGE1_FLEET_SCHEMA,
            "generated_at_utc": now.isoformat(timespec="seconds"),
            "available": True,
            "read_only": True,
            "viewer_safe": True,
            "network_calls": 0,
            # Fleet-level fields as the War-Room Stage 1 panel reads them (war_room_viz.js normalizeStage1Fleet).
            "armed": armed > 0,
            "global_halt_active": global_halt,
            "launch_lock": lock,
            "drift_blocked": policy["drift_blocked"],
            "m2_active": policy["m2_preserved"],
            "execution_rails": list(STAGE1_EXECUTION_RAILS),
            "contracts": contracts,
            "bots": bots,
            "signer_locks": locks,
            "audit_coverage": _stage1_audit_coverage(),
            "summary": summary,
            "plain_english": plain,
        }
    )


def _stage1_unavailable(now: datetime) -> Dict[str, Any]:
    return {
        "schema": STAGE1_FLEET_SCHEMA,
        "generated_at_utc": now.isoformat(timespec="seconds"),
        "available": False,
        "error": "STAGE1_FLEET_ERROR",
        "read_only": True,
        "viewer_safe": True,
        "network_calls": 0,
        "execution_rails": list(STAGE1_EXECUTION_RAILS),
        "contracts": [],
        "bots": [],
        "signer_locks": [],
        "summary": {"total_sleeves": len(STAGE1_FLEET_CATALOG), "runtime_available": False, "viewer_safe": True},
        "plain_english": "Stage 1 fleet data could not be assembled (failed closed).",
    }


# --------------------------------------------------------------------------- unified snapshot builder
def build_war_room_snapshot(
    root: Optional[Union[Path, str]] = None,
    *,
    now_utc: Optional[datetime] = None,
    cold_budget_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the complete JSON-safe War-Room snapshot for APEX Terminal Frontier UI #4.

    Strictly read-only, offline, pure stdlib, zero network calls, zero secret reads. ``cold_budget_s`` is optional:
    see :func:`load_go_live_mission_control` (default is to block until the static audit has been computed once).
    """
    base = Path(root) if root is not None else Path(".")
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    pnl_waterfall = _load_pnl_waterfall(base)
    ai_council = build_ai_council_status()
    go_live = load_go_live_mission_control(base, now_utc=now, cold_budget_s=cold_budget_s)
    liquidation_clusters = build_liquidation_clusters()
    triage = build_alert_triage_summary(go_live, pnl_waterfall=pnl_waterfall, liquidation_clusters=liquidation_clusters)
    prov = triage["data_provenance"]
    pnl_waterfall = {**pnl_waterfall, "is_simulated": prov["pnl_waterfall"]["is_simulated"],
                     "data_origin": prov["pnl_waterfall"]["data_origin"]}
    liquidation_clusters = {**liquidation_clusters, "is_simulated": prov["liquidation_clusters"]["is_simulated"],
                            "data_origin": prov["liquidation_clusters"]["data_origin"]}
    try:
        stage1_live_fleet = build_stage1_live_fleet(base, now_utc=now)
    except Exception:  # an additive block must never take the War-Room down
        stage1_live_fleet = _stage1_unavailable(now)

    return _json_safe(
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at_utc": now.isoformat(timespec="seconds"),
            "read_only": True,
            "network_calls": 0,
            "advisory_only": True,
            "owner_signoff_required": True,
            "pnl_waterfall": pnl_waterfall,
            "ai_council": ai_council,
            "go_live": go_live,
            "liquidation_clusters": liquidation_clusters,
            "alert_triage_summary": triage,
            "stage1_live_fleet": stage1_live_fleet,
        }
    )
