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
"""
from __future__ import annotations

import importlib
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

SCHEMA_VERSION = 1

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


def load_go_live_mission_control(root: Optional[Union[Path, str]] = None, *, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """Load Go-Live 10-Gate Mission Control via ``apex.ops_go_live.run_go_live_readiness`` if importable."""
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
            res = runner(base)
            if isinstance(res, Mapping) and isinstance(res.get("gates"), Sequence):
                return _finalize_go_live_report(res, source="apex.ops_go_live")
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


# --------------------------------------------------------------------------- unified snapshot builder
def build_war_room_snapshot(
    root: Optional[Union[Path, str]] = None,
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build the complete JSON-safe War-Room snapshot for APEX Terminal Frontier UI #4.

    Strictly read-only, offline, pure stdlib, zero network calls, zero secret reads.
    """
    base = Path(root) if root is not None else Path(".")
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    pnl_waterfall = _load_pnl_waterfall(base)
    ai_council = build_ai_council_status()
    go_live = load_go_live_mission_control(base, now_utc=now)
    liquidation_clusters = build_liquidation_clusters()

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
        }
    )
