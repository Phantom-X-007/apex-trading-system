"""Wave 50-6 Pure Lane A Truth Patches & Header/Venue Health Audit Helpers.

Standalone, pure-stdlib, strictly read-only helpers designed for drop-in import by
the post-#445 Capstone Integrator (`apex/app/data.py`, `apex/app/apex2_data.py`,
`apex/app/static/v2/frontier_viz.js` backing payloads, and
`apex/estate_verticals_gap_auditor.py`):

1. ``SAFE_PROSE_SECRET_STRIP_RE`` + ``SAFE_LIVE_TRACK_SECRET_RE`` + ``redact_prose_safely``:
   Fixes the P12 ``"ri[redacted]"`` bug caused by missing non-word lookbehinds on
   ``sk-``/``pk_``/``rk-``/``ghp_``/``xoxb-``/``AKIA``/``AIza``/``Bearer`` prefixes,
   while preserving 100% redaction of real credentials, 64-hex private keys, PEM blocks,
   and 40-hex EVM address masking.
2. ``coerce_flashloan_mev_suite_shape``:
   Normalizes BOTH the flat ``grand_main_summary.json`` ``flashloan_mev_suite`` schema
   and the nested ``safety_verifier`` / ``allocator_summary`` schema into one validated,
   strictly fail-closed dry-run payload using exact ``decimal.Decimal`` math.
3. ``read_active_testnet_runner``:
   Safely reads ``state/testnet/runner.txt`` against the strict ``[a-z0-9_]{2,32}``
   allowlist with symlink/traversal/size guards and zero path or secret leakage.
4. ``classify_setup_and_header_health``:
   Truthfully classifies header health indicators (``1 STALE``, ``Loops 7/8``,
   ``16 SIM FIXTURES``, ``Setup 6/12``) into engineering readiness, owner-only pending
   actions, stale producers with exact one-command refresh fixes, and quarantined
   offline shadow/dry-run panels vs live public-feed panels.

Design & Safety Invariants
--------------------------
- Pure Python stdlib ONLY (zero ``apex.*`` imports, zero dynamic imports), so importing
  this module from live-reachable ``apex/app/data.py`` never leaks offline research into
  the live AST import graph.
- Strictly read-only: never writes files, never makes network requests, never reads
  secret files or environment variables, and never enables live execution.
- Exact ``decimal.Decimal`` arithmetic for all financial sums and percentages.
- Strict RFC-8259 JSON safety (``allow_nan=False``) on every structured payload.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

__all__ = (
    "EXECUTION_MODES",
    "TESTNET_RETIRED",
    "MT5_LIVE_AUTHORIZED",
    "MICRO_CANARY_DEFAULT_USD",
    "MICRO_CANARY_MAX_USD",
    "SAFE_PROSE_SECRET_STRIP_RE",
    "SAFE_LIVE_TRACK_SECRET_RE",
    "ACTIVE_TESTNET_RUNNER_RE",
    "FAST_PUBLIC_REFRESH_CMD",
    "FULL_MASTER_REFRESH_CMD",
    "redact_prose_safely",
    "coerce_flashloan_mev_suite_shape",
    "read_active_testnet_runner",
    "classify_setup_and_header_health",
)

# Wave 53 Owner Directive (2026-12-02): strictly 2 modes (PAPER $0 + LIVE MAINNET starting $15-$50/order micro-canary),
# zero testnet detours, and IC Markets MT5 authorized for real live money (ships disarmed by default).
EXECUTION_MODES: Tuple[str, ...] = ("PAPER", "LIVE_MAINNET")
TESTNET_RETIRED: bool = True
MT5_LIVE_AUTHORIZED: bool = True
MICRO_CANARY_DEFAULT_USD: str = "25.00"
MICRO_CANARY_MAX_USD: str = "50.00"

# --------------------------------------------------------------------------- 1. Safe prose secret redaction
SAFE_PROSE_SECRET_STRIP_RE: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])|"
    r"(?<![A-Za-z0-9_])(?:sk|pk|rk)[-_](?:proj[-_]|ant[-_]|live[-_]|test[-_])?[A-Za-z0-9_-]{8,}|"
    r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{8,}|"
    r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{16,}|"
    r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{8,}|"
    r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{20,}|"
    r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{12,}|"
    r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"(?<![A-Za-z0-9_])(?:private[_.-]?key|api[_.-]?key|password|passwd|mnemonic|secret|token)\s*[:=]\s*\S+)"
)

SAFE_LIVE_TRACK_SECRET_RE: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])|"
    r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])|"
    r"(?<![A-Za-z0-9_])(?:(?:sk|pk|rk)[-_](?:proj[-_]|ant[-_]|live[-_]|test[-_])?|"
    r"gh[pousr]_|github_pat_|xox[baprs]-|AKIA|AIza)[A-Za-z0-9_-]{8,}|"
    r"(?<![A-Za-z0-9_])(?:bearer|authorization|private[_.-]?key|api[_.-]?key|password|passwd|mnemonic)\s*[:=]|"
    r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
)

_EVM_ADDR_40_RE: re.Pattern[str] = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_CTRL_CHAR_RE: re.Pattern[str] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HOST_PATH_RE: re.Pattern[str] = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|"
    r"(?<![A-Za-z0-9_:])/(?:Users|home|root|tmp|var|etc|opt|srv|mnt|private|usr|proc|sys|run)/)"
    r"[^\s\"'<>,;)}\]]+"
)


def _mask_evm_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    return f"{raw[:6]}…{raw[-4:]}"


def redact_prose_safely(
    text: Any,
    *,
    replacement: str = "[redacted]",
    max_len: Optional[int] = None,
    mask_evm_addresses: bool = True,
    scrub_host_paths: bool = False,
) -> str:
    """Redact credentials, 64-hex keys, PEM blocks, and Bearer tokens without mangling hyphenated English prose.

    Preserves words like ``risk-reducing``, ``task-based``, ``desk-level``, ``mask-only``,
    and ``flask-app`` verbatim because every secret prefix requires a non-word lookbehind
    ``(?<![A-Za-z0-9_])``.
    """
    if not isinstance(text, str):
        return ""
    s = _CTRL_CHAR_RE.sub(" ", text)
    s = SAFE_PROSE_SECRET_STRIP_RE.sub(replacement, s)
    if mask_evm_addresses:
        s = _EVM_ADDR_40_RE.sub(_mask_evm_match, s)
    if scrub_host_paths:
        s = _HOST_PATH_RE.sub("[redacted-path]", s)
    if max_len is not None and max_len >= 0:
        return s[:max_len]
    return s


# --------------------------------------------------------------------------- 2. Mode 4 Flashloan & MEV normalizer
_FLASH_VECTOR_LABELS: Dict[str, str] = {
    "V1_ATOMIC_DEX_ARB": "V1 · Atomic Multi-Hop DEX Arb",
    "V2_OEV_LIQUIDATION": "V2 · OEV Flash Liquidation",
    "V3_PEG_MINT_REDEEM": "V3 · Peg / Pendle PT+YT Arb",
    "V4_ATOMIC_REFI_LOOP": "V4 · Atomic Debt Refi & Loop",
    "V5_JIT_LIQUIDITY": "V5 · JIT Concentrated Liquidity",
    "V6_CROSS_DOMAIN_SOLVER": "V6 · Cross-Domain Intent Solver",
}

_VALID_GATE_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "BLOCK"})
_MIN_REQUIRED_GATES = 8
_DEC_ZERO = Decimal("0")
_DEC_HUNDRED = Decimal("100")
_DEC_Q1 = Decimal("0.1")
_DEC_Q2 = Decimal("0.01")
_DEC_LIM_USD = Decimal("1e12")
_DEC_LIM_BP = Decimal("1e4")
_DEC_LIM_ROMC = Decimal("1e9")
_DEC_LIM_VEL = Decimal("1e6")

_FLASHLOAN_DISCLOSURE = (
    "DRY_RUN_PLAN_ONLY: deterministic 6-vector flashloan/MEV planner and 8-gate adversarial pre-flight "
    "safety verifier; zero private keys, zero RPC broadcasts, live_order_capable=False, is_live_data=False."
)


def _clean_str(val: Any, max_len: int = 160) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = redact_prose_safely(val, scrub_host_paths=True).strip()
    return s[:max_len] if s else None


def _safe_int(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if (math.isfinite(val) and val.is_integer()) else None
    if isinstance(val, Decimal):
        if not val.is_finite():
            return None
        try:
            iv = int(val)
            return iv if val == Decimal(iv) else None
        except (ValueError, OverflowError):
            return None
    if isinstance(val, str):
        s = val.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            try:
                return int(s)
            except ValueError:
                return None
    return None


def _safe_dec(val: Any, *, limit: Decimal = _DEC_LIM_USD) -> Optional[Decimal]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, float) and not math.isfinite(val):
        return None
    if not isinstance(val, (int, float, str, Decimal)):
        return None
    raw_s = val.strip() if isinstance(val, str) else str(val)
    if not raw_s or len(raw_s) > 64:
        return None
    try:
        d = Decimal(raw_s)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or abs(d) > limit:
        return None
    return _DEC_ZERO if d == _DEC_ZERO else d


def _dec_to_float(d: Optional[Decimal], quant: Decimal = _DEC_Q2) -> Optional[float]:
    if d is None or not d.is_finite():
        return None
    q = d.quantize(quant, rounding=ROUND_HALF_UP)
    f = float(q)
    return 0.0 if f == 0.0 else f


def _dec_to_str(d: Optional[Decimal], quant: Decimal = _DEC_Q2) -> Optional[str]:
    if d is None or not d.is_finite():
        return None
    q = d.quantize(quant, rounding=ROUND_HALF_UP)
    if q == _DEC_ZERO:
        q = _DEC_ZERO.quantize(quant)
    return format(q, "f")


def _fail_closed_flashloan_suite(status: str) -> Dict[str, Any]:
    return {
        "available": False,
        "status": status,
        "mode": "DRY_RUN_PLAN_ONLY",
        "execution_mode": "DRY_RUN_PLAN_ONLY",
        "provenance_tier": "OFFLINE_DRY_RUN_PLAN_ONLY",
        "live_order_capable": False,
        "live_execution_enabled": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "vectors_count": 0,
        "vectors": [],
        "allocator_summary": {},
        "safety_verifier": {
            "verifier_mode": "DRY_RUN_VERIFIER_ONLY",
            "bundle_id": "unavailable",
            "verdict": "BLOCKED_UNSAFE",
            "approved_for_private_sim": False,
            "gates_passed": 0,
            "gates_total": _MIN_REQUIRED_GATES,
            "gates_blocked": 0,
            "gates_warned": 0,
            "expected_net_profit_usd": None,
            "sandwich_extractable_usd": None,
            "max_worst_case_loss_usd": None,
            "adversarial_control_blocked": False,
            "adversarial_blocker_codes": [],
            "gates": [],
        },
        "disclosure": _FLASHLOAN_DISCLOSURE,
    }


def coerce_flashloan_mev_suite_shape(raw: Any) -> Dict[str, Any]:
    """Coerce flat or nested Mode 4 flashloan/MEV suite payloads into one canonical fail-closed shape.

    Supports BOTH:
      - Flat ``grand_main_summary.json["flashloan_mev_suite"]`` payloads (top-level
        ``safety_gates``, ``safety_gates_passed``, ``safety_gates_total``, ``verdict``,
        ``approved_for_private_sim``, ``reference_bundle_expected_net_profit_usd``,
        ``reference_bundle_sandwich_extractable_usd``, ``vectors``), AND
      - Nested payloads with ``safety_verifier`` and ``allocator_summary`` blocks.

    Fail-closed invariants:
      - Rejects non-mappings, ``live_order_capable != False``, ``live_execution_enabled == True``,
        ``is_live_data == True``, ``live_claims == True``, and non-finite JSON values.
      - Any ``BLOCK`` gate, malformed gate, duplicate gate number, or incomplete gate list
        (< 8 valid distinct gates) forces ``verdict = "BLOCKED_UNSAFE"`` and
        ``approved_for_private_sim = False``.
      - Uses exact ``decimal.Decimal`` summation when deriving missing ``allocator_summary``
        totals from executable/allocated vectors.
      - Always preserves ``live_order_capable = False`` and ``DRY_RUN_PLAN_ONLY``.
    """
    if not isinstance(raw, Mapping):
        return _fail_closed_flashloan_suite("INVALID_PAYLOAD")
    if raw.get("live_order_capable") is not False or raw.get("live_execution_enabled") is True:
        return _fail_closed_flashloan_suite("FAIL_CLOSED_LIVE_FLAG")
    if raw.get("is_live_data") is True or raw.get("live_claims") is True:
        return _fail_closed_flashloan_suite("FAIL_CLOSED_PROVENANCE")
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError):
        return _fail_closed_flashloan_suite("FAIL_CLOSED_NONFINITE")

    raw_vecs = raw.get("vectors")
    if raw_vecs is not None and (not isinstance(raw_vecs, Sequence) or isinstance(raw_vecs, (str, bytes))):
        return _fail_closed_flashloan_suite("INVALID_PAYLOAD")
    vecs_in = list(raw_vecs) if isinstance(raw_vecs, Sequence) else []

    raw_alloc = raw.get("allocator_summary")
    alloc_in: Mapping[str, Any] = raw_alloc if isinstance(raw_alloc, Mapping) else {}
    has_explicit_alloc = bool(alloc_in)

    vecs_out: List[Dict[str, Any]] = []
    vec_dec_rows: List[Dict[str, Any]] = []
    for item in vecs_in[:16]:
        if not isinstance(item, Mapping):
            continue
        vid = _clean_str(item.get("vector_id") or item.get("vector"), 64)
        if not vid:
            continue
        fee_bp_d = _safe_dec(item.get("provider_fee_bp"), limit=_DEC_LIM_BP)
        notional_d = _safe_dec(item.get("flashloan_notional_usd"), limit=_DEC_LIM_USD)
        raw_margin = (
            item.get("posted_margin_usd")
            if item.get("posted_margin_usd") is not None
            else item.get("required_margin_usd")
        )
        margin_d = _safe_dec(raw_margin, limit=_DEC_LIM_USD)
        gas_d = _safe_dec(item.get("gas_cost_usd"), limit=_DEC_LIM_USD)
        ev_d = _safe_dec(item.get("expected_net_profit_usd"), limit=_DEC_LIM_USD)
        daily_ev_d = _safe_dec(item.get("daily_expected_net_profit_usd"), limit=_DEC_LIM_USD)

        romc_pct_d = _safe_dec(item.get("annualized_romc_pct"), limit=_DEC_LIM_ROMC)
        if romc_pct_d is None:
            romc_raw_d = _safe_dec(item.get("annualized_romc"), limit=Decimal("1e7"))
            if romc_raw_d is not None:
                romc_pct_d = romc_raw_d * _DEC_HUNDRED

        executable = item.get("executable") is True
        if isinstance(item.get("allocated"), bool):
            allocated = bool(item["allocated"]) and executable
        elif not has_explicit_alloc:
            allocated = executable
        else:
            allocated = False

        margin_f = _dec_to_float(margin_d, _DEC_Q2)
        vec_row: Dict[str, Any] = {
            "vector_id": vid,
            "label": _clean_str(item.get("label") or item.get("display_name"), 96)
            or _FLASH_VECTOR_LABELS.get(vid, vid),
            "opportunity_id": _clean_str(item.get("opportunity_id"), 96) or vid,
            "chain": _clean_str(item.get("chain"), 48) or "ethereum",
            "provider": _clean_str(item.get("provider") or item.get("provider_name"), 48) or "balancer_v3",
            "provider_fee_bp": _dec_to_float(fee_bp_d, _DEC_Q2),
            "flashloan_notional_usd": _dec_to_float(notional_d, _DEC_Q2),
            "posted_margin_usd": margin_f,
            "required_margin_usd": margin_f,
            "gas_cost_usd": _dec_to_float(gas_d, _DEC_Q2),
            "expected_net_profit_usd": _dec_to_float(ev_d, _DEC_Q2),
            "daily_expected_net_profit_usd": _dec_to_float(daily_ev_d, _DEC_Q2),
            "annualized_romc_pct": _dec_to_float(romc_pct_d, _DEC_Q1),
            "channel": _clean_str(item.get("channel"), 48) or "PRIVATE_BUNDLE",
            "executable": executable,
            "allocated": allocated,
        }
        vecs_out.append(vec_row)
        vec_dec_rows.append({
            "executable": executable,
            "allocated": allocated,
            "notional_d": notional_d,
            "margin_d": margin_d,
            "gas_d": gas_d,
            "ev_d": ev_d,
            "daily_ev_d": daily_ev_d,
        })

    # Safety verifier: prefer nested safety_verifier.gates, else flat safety_gates / gates
    raw_sv = raw.get("safety_verifier")
    sv_in: Mapping[str, Any] = raw_sv if isinstance(raw_sv, Mapping) else {}
    malformed_gates = 0

    if raw_sv is not None and not isinstance(raw_sv, Mapping):
        malformed_gates += 1

    gates_source: Any = None
    if "gates" in sv_in:
        gates_source = sv_in.get("gates")
    elif "safety_gates" in raw:
        gates_source = raw.get("safety_gates")
    elif "gates" in raw:
        gates_source = raw.get("gates")

    gates_in: List[Any] = []
    if gates_source is not None:
        if isinstance(gates_source, Sequence) and not isinstance(gates_source, (str, bytes)):
            gates_in = list(gates_source)
        else:
            malformed_gates += 1

    gates_out: List[Dict[str, Any]] = []
    seen_gate_nums: set[int] = set()
    for g in gates_in[:16]:
        if not isinstance(g, Mapping):
            malformed_gates += 1
            continue
        gnum = _safe_int(g.get("gate_number"))
        gname = _clean_str(g.get("gate_name"), 80)
        gst_raw = _clean_str(g.get("status"), 24)
        gst = gst_raw.upper() if gst_raw else None
        if gnum is None or gnum < 1 or gnum > 64 or gnum in seen_gate_nums or not gname or gst not in _VALID_GATE_STATUSES:
            malformed_gates += 1
            continue
        seen_gate_nums.add(gnum)
        raw_blockers = g.get("blocker_codes")
        raw_warnings = g.get("warning_codes")
        blockers = (
            [redact_prose_safely(x, max_len=64, scrub_host_paths=True) for x in raw_blockers if isinstance(x, str)][:8]
            if isinstance(raw_blockers, Sequence) and not isinstance(raw_blockers, (str, bytes))
            else []
        )
        warnings = (
            [redact_prose_safely(x, max_len=64, scrub_host_paths=True) for x in raw_warnings if isinstance(x, str)][:8]
            if isinstance(raw_warnings, Sequence) and not isinstance(raw_warnings, (str, bytes))
            else []
        )
        gates_out.append({
            "gate_number": gnum,
            "gate_name": gname,
            "status": gst,
            "summary": _clean_str(g.get("summary"), 220) or "",
            "blocker_codes": blockers,
            "warning_codes": warnings,
        })

    if not vecs_out and not gates_out and malformed_gates == 0:
        return _fail_closed_flashloan_suite("EMPTY_SUITE")

    gates_passed = sum(1 for g in gates_out if g["status"] == "PASS")
    gates_blocked = sum(1 for g in gates_out if g["status"] == "BLOCK")
    gates_warned = sum(1 for g in gates_out if g["status"] == "WARN")

    raw_declared_total = sv_in.get("gates_total") if "gates_total" in sv_in else raw.get("safety_gates_total")
    declared_total = _safe_int(raw_declared_total)
    if raw_declared_total is not None and (declared_total is None or declared_total < _MIN_REQUIRED_GATES):
        malformed_gates += 1
    gates_total = max(
        len(gates_out),
        declared_total if (declared_total is not None and declared_total >= _MIN_REQUIRED_GATES) else _MIN_REQUIRED_GATES,
        _MIN_REQUIRED_GATES,
    )

    claimed_verdict = (_clean_str(sv_in.get("verdict") if "verdict" in sv_in else raw.get("verdict"), 64) or "").upper()
    has_claimed_approved = "approved_for_private_sim" in sv_in or "approved_for_private_sim" in raw
    claimed_approved = (
        sv_in.get("approved_for_private_sim")
        if "approved_for_private_sim" in sv_in
        else raw.get("approved_for_private_sim")
    )
    if has_claimed_approved and not isinstance(claimed_approved, bool):
        malformed_gates += 1

    # Strict fail-closed verdict derivation
    if (
        gates_blocked > 0
        or malformed_gates > 0
        or len(gates_out) < gates_total
        or claimed_verdict == "BLOCKED_UNSAFE"
        or claimed_approved is False
    ):
        verdict = "BLOCKED_UNSAFE"
        approved_for_private_sim = False
    elif gates_warned > 0 or claimed_verdict == "WARN_REVIEW":
        verdict = "WARN_REVIEW"
        approved_for_private_sim = False
    elif gates_passed >= gates_total and gates_total >= _MIN_REQUIRED_GATES:
        verdict = "APPROVED_FOR_PRIVATE_SIM"
        approved_for_private_sim = True
    else:
        verdict = "BLOCKED_UNSAFE"
        approved_for_private_sim = False

    sv_ev_d = _safe_dec(
        sv_in.get("expected_net_profit_usd")
        if sv_in.get("expected_net_profit_usd") is not None
        else raw.get("reference_bundle_expected_net_profit_usd"),
        limit=_DEC_LIM_USD,
    )
    sv_sand_d = _safe_dec(
        sv_in.get("sandwich_extractable_usd")
        if sv_in.get("sandwich_extractable_usd") is not None
        else raw.get("reference_bundle_sandwich_extractable_usd"),
        limit=_DEC_LIM_USD,
    )
    sv_loss_d = _safe_dec(
        sv_in.get("max_worst_case_loss_usd")
        if sv_in.get("max_worst_case_loss_usd") is not None
        else raw.get("reference_bundle_max_worst_case_loss_usd"),
        limit=_DEC_LIM_USD,
    )
    raw_adv_codes = sv_in.get("adversarial_blocker_codes")
    adv_codes = (
        [redact_prose_safely(x, max_len=64, scrub_host_paths=True) for x in raw_adv_codes if isinstance(x, str)][:8]
        if isinstance(raw_adv_codes, Sequence) and not isinstance(raw_adv_codes, (str, bytes))
        else []
    )
    sv_out: Dict[str, Any] = {
        "verifier_mode": "DRY_RUN_VERIFIER_ONLY",
        "bundle_id": _clean_str(sv_in.get("bundle_id") or raw.get("bundle_id"), 80) or "apex_w21_preflight_ref_balv3_arb",
        "verdict": verdict,
        "approved_for_private_sim": approved_for_private_sim,
        "gates_passed": gates_passed,
        "gates_total": gates_total,
        "gates_blocked": gates_blocked,
        "gates_warned": gates_warned,
        "malformed_gates": malformed_gates,
        "expected_net_profit_usd": _dec_to_float(sv_ev_d, _DEC_Q2),
        "sandwich_extractable_usd": _dec_to_float(sv_sand_d, _DEC_Q2),
        "max_worst_case_loss_usd": _dec_to_float(sv_loss_d, _DEC_Q2),
        "adversarial_control_blocked": sv_in.get("adversarial_control_blocked") is True,
        "adversarial_blocker_codes": adv_codes,
        "gates": gates_out,
    }

    # Exact Decimal allocator_summary computation when missing or partially populated
    exec_rows = [r for r in vec_dec_rows if r["executable"]]
    alloc_rows = [r for r in vec_dec_rows if r["allocated"]]
    sum_source = alloc_rows if alloc_rows else ([] if has_explicit_alloc else exec_rows)

    comp_ev_d = sum((r["ev_d"] for r in sum_source if r["ev_d"] is not None), _DEC_ZERO)
    comp_daily_ev_d = sum((r["daily_ev_d"] for r in sum_source if r["daily_ev_d"] is not None), _DEC_ZERO)
    comp_notional_d = sum((r["notional_d"] for r in sum_source if r["notional_d"] is not None), _DEC_ZERO)
    comp_margin_d = sum((r["margin_d"] for r in sum_source if r["margin_d"] is not None), _DEC_ZERO)
    comp_gas_d = sum((r["gas_d"] for r in sum_source if r["gas_d"] is not None), _DEC_ZERO)

    has_vecs = bool(vec_dec_rows)

    def _pick_dec(key: str, computed: Decimal, *, lim: Decimal = _DEC_LIM_USD) -> Optional[Decimal]:
        existing = _safe_dec(alloc_in.get(key), limit=lim)
        if existing is not None:
            return existing
        return computed if has_vecs else None

    tot_ev_d = _pick_dec("total_expected_net_profit_usd", comp_ev_d)
    tot_daily_ev_d = _pick_dec("total_daily_expected_net_profit_usd", comp_daily_ev_d)
    tot_notional_d = _pick_dec("total_flashloan_notional_usd", comp_notional_d)
    tot_margin_d = _pick_dec("total_margin_allocated_usd", comp_margin_d)
    tot_gas_d = _pick_dec("total_gas_allocated_usd", comp_gas_d)

    vel_existing_d = _safe_dec(alloc_in.get("portfolio_capital_velocity_multiplier"), limit=_DEC_LIM_VEL)
    if vel_existing_d is not None:
        tot_vel_d: Optional[Decimal] = vel_existing_d
    elif tot_notional_d is not None and tot_margin_d is not None and tot_margin_d > _DEC_ZERO:
        raw_vel = tot_notional_d / tot_margin_d
        tot_vel_d = min(raw_vel, _DEC_LIM_VEL)
    else:
        tot_vel_d = None

    total_candidates = _safe_int(alloc_in.get("total_candidates"))
    if total_candidates is None or total_candidates < 0:
        total_candidates = len(vecs_out)
    executable_count = _safe_int(alloc_in.get("executable_count"))
    if executable_count is None or executable_count < 0:
        executable_count = len(exec_rows)
    allocated_count = _safe_int(alloc_in.get("allocated_count"))
    if allocated_count is None or allocated_count < 0:
        allocated_count = len(alloc_rows)

    alloc_out: Dict[str, Any] = {
        "total_candidates": total_candidates,
        "executable_count": executable_count,
        "allocated_count": allocated_count,
        "total_expected_net_profit_usd": _dec_to_float(tot_ev_d, _DEC_Q2),
        "total_daily_expected_net_profit_usd": _dec_to_float(tot_daily_ev_d, _DEC_Q2),
        "total_flashloan_notional_usd": _dec_to_float(tot_notional_d, _DEC_Q2),
        "total_margin_allocated_usd": _dec_to_float(tot_margin_d, _DEC_Q2),
        "total_gas_allocated_usd": _dec_to_float(tot_gas_d, _DEC_Q2),
        "portfolio_capital_velocity_multiplier": _dec_to_float(tot_vel_d, _DEC_Q2),
        "decimal_totals": {
            "total_expected_net_profit_usd": _dec_to_str(tot_ev_d, _DEC_Q2),
            "total_daily_expected_net_profit_usd": _dec_to_str(tot_daily_ev_d, _DEC_Q2),
            "total_flashloan_notional_usd": _dec_to_str(tot_notional_d, _DEC_Q2),
            "total_margin_allocated_usd": _dec_to_str(tot_margin_d, _DEC_Q2),
            "total_gas_allocated_usd": _dec_to_str(tot_gas_d, _DEC_Q2),
        },
    }

    out: Dict[str, Any] = {
        "available": True,
        "status": "DRY_RUN_PLAN_ONLY",
        "mode": "DRY_RUN_PLAN_ONLY",
        "execution_mode": "DRY_RUN_PLAN_ONLY",
        "provenance_tier": "OFFLINE_DRY_RUN_PLAN_ONLY",
        "live_order_capable": False,
        "live_execution_enabled": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "vectors_count": len(vecs_out),
        "vectors": vecs_out,
        "allocator_summary": alloc_out,
        "safety_verifier": sv_out,
        "disclosure": _clean_str(raw.get("disclosure"), 320) or _FLASHLOAN_DISCLOSURE,
    }
    json.dumps(out, allow_nan=False)
    return out


# --------------------------------------------------------------------------- 3. Dynamic testnet runner helper
ACTIVE_TESTNET_RUNNER_RE: re.Pattern[str] = re.compile(r"\A[a-z0-9_]{2,32}\Z")
_MAX_RUNNER_TXT_BYTES = 256


def _has_symlink_component(base: Path, rel_parts: Tuple[str, ...]) -> bool:
    cur = base
    for part in rel_parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
    return False


def read_active_testnet_runner(
    state_root: Union[str, Path, None],
    default: str = "stack_core",
) -> str:
    """Safely read ``state/testnet/runner.txt`` against the ``[a-z0-9_]{2,32}`` allowlist.

    Accepts either the ``state/`` directory itself (reading ``<state_root>/testnet/runner.txt``)
    or a repo root directory containing ``state/testnet/runner.txt``. Rejects symlinks,
    path-traversal escapes, oversized files, invalid UTF-8, and any name outside
    ``[a-z0-9_]{2,32}``, returning ``default`` without leaking paths or secrets.
    """
    safe_default = default if (isinstance(default, str) and ACTIVE_TESTNET_RUNNER_RE.fullmatch(default)) else "stack_core"
    if state_root is None or (isinstance(state_root, str) and not state_root.strip()):
        return safe_default
    try:
        root_path = Path(state_root)
        if root_path.is_symlink() or not root_path.is_dir():
            return safe_default
        base = root_path.resolve()
    except (OSError, ValueError):
        return safe_default

    candidate_rel_paths: Tuple[Tuple[str, ...], ...] = (
        ("testnet", "runner.txt"),
        ("state", "testnet", "runner.txt"),
    )
    for rel_parts in candidate_rel_paths:
        if _has_symlink_component(base, rel_parts):
            continue
        candidate = base.joinpath(*rel_parts)
        try:
            resolved = candidate.resolve()
            resolved.relative_to(base)
            if not resolved.is_file():
                continue
            with resolved.open("rb") as fh:
                raw = fh.read(_MAX_RUNNER_TXT_BYTES + 1)
        except (OSError, ValueError):
            continue
        if len(raw) > _MAX_RUNNER_TXT_BYTES:
            return safe_default
        try:
            text = raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return safe_default
        if ACTIVE_TESTNET_RUNNER_RE.fullmatch(text):
            return text
        return safe_default
    return safe_default


# --------------------------------------------------------------------------- 4. Header & venue health audit
FAST_PUBLIC_REFRESH_CMD = "python -X specialize=0 scripts/refresh_live_master_app.py --fast-public-only"
FULL_MASTER_REFRESH_CMD = "python -X specialize=0 scripts/refresh_live_master_app.py"

_FAST_PUBLIC_PRODUCERS: frozenset[str] = frozenset({
    "ops_sentinel",
    "telemetry_spine",
    "oev",
    "oev_oracle",
    "usd_rate_map",
    "weather_markets",
    "ground_truth_desk",
    "venue_measurements",
    "intel_summary",
})

_OWNER_ONLY_SETUP_KEYS: frozenset[str] = frozenset({
    "address",
    "agent",
    "launcher",
    "mode",
    "agent_approved",
    "agent_expiry",
    "funds",
    "within_cap",
    "flat_start",
    "approved",
    "dry_run",
    "armed",
    "foreign_stops",
})

_OPT_IN_LOOP_NAMES: frozenset[str] = frozenset({"mainnet", "fullrate", "twin_exec"})

_INTEL_VERTICAL_LABELS: Dict[str, str] = {
    "oev": "OEV oracle",
    "oev_oracle": "OEV oracle",
    "multi_exec": "Multi-exec router",
    "vol": "Vol surface",
    "tca": "TCA report",
    "risk": "Portfolio risk",
    "onchain": "On-chain flow",
    "licensing": "Licensing",
    "sor": "Smart order router",
    "liq_squeeze": "Liquidation squeeze radar",
    "sql_lake": "SQL workbench",
    "predictions": "Prediction arb",
    "prime_admin": "Prime admin",
    "alpha_combiner": "Alpha combiner",
    "regime": "Regime detector",
    "compliance": "Compliance surveillance",
    "treasury": "Treasury yield",
    "funding_basis": "Funding basis",
    "mm_quoting": "MM quoting",
    "margin_tier": "Margin tier",
    "factor_hedge": "Factor hedge",
    "venue_sla": "Venue SLA",
    "counterparty_credit": "Counterparty credit",
    "options_hedger": "Options hedger",
    "ops_sentinel": "Ops sentinel",
    "telemetry_spine": "Telemetry spine",
    "intel_summary": "Intel summary",
    "tuesday_golive": "Go-live audit",
    "usd_rate_map": "USD rate map",
    "weather_markets": "Weather markets",
    "ground_truth_desk": "Ground-truth desk",
    "venue_measurements": "Venue measurements",
    "global_14_venue_connector": "14-venue go-live connector",
}

_SIM_ORIGINS: frozenset[str] = frozenset({
    "offline_sample",
    "offline_fixture",
    "sample",
    "fixture",
    "simulated",
    "synthetic",
})

_LIVE_ORIGINS: frozenset[str] = frozenset({"live_public", "local_verified", "live"})


def _safe_float_opt(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        x = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(x):
        return None
    r = round(x, 1)
    return 0.0 if r == 0.0 else r


def _refresh_cmd_for_producer(producer: str) -> str:
    key = producer.strip().lower()
    if key in _FAST_PUBLIC_PRODUCERS:
        return FAST_PUBLIC_REFRESH_CMD
    return FULL_MASTER_REFRESH_CMD


def _extract_readiness_source(
    venue_readiness: Optional[Mapping[str, Any]],
    snapshot: Optional[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    candidates: List[Any] = []
    if isinstance(snapshot, Mapping):
        mn = snapshot.get("mainnet")
        if isinstance(mn, Mapping) and isinstance(mn.get("readiness"), Mapping):
            candidates.append(mn.get("readiness"))
        dk = snapshot.get("desk")
        if isinstance(dk, Mapping) and isinstance(dk.get("mainnet_readiness"), Mapping):
            candidates.append(dk.get("mainnet_readiness"))
        if isinstance(snapshot.get("mainnet_readiness"), Mapping):
            candidates.append(snapshot.get("mainnet_readiness"))
        if isinstance(snapshot.get("readiness"), Mapping):
            candidates.append(snapshot.get("readiness"))
    if isinstance(venue_readiness, Mapping):
        if isinstance(venue_readiness.get("mainnet_readiness"), Mapping):
            candidates.append(venue_readiness.get("mainnet_readiness"))
        if isinstance(venue_readiness.get("readiness"), Mapping):
            candidates.append(venue_readiness.get("readiness"))
        if isinstance(venue_readiness.get("items"), Sequence) or "green" in venue_readiness:
            candidates.append(venue_readiness)
    # Prefer a source carrying full per-item checklist details
    for c in candidates:
        if isinstance(c, Mapping) and isinstance(c.get("items"), Sequence) and not isinstance(c.get("items"), (str, bytes)):
            return c
    for c in candidates:
        if isinstance(c, Mapping):
            return c
    return None


def _extract_mainnet_armed(
    venue_readiness: Optional[Mapping[str, Any]],
    snapshot: Optional[Mapping[str, Any]],
) -> bool:
    for container in (snapshot, venue_readiness):
        if not isinstance(container, Mapping):
            continue
        if container.get("mainnet_armed") is True:
            return True
        mn = container.get("mainnet")
        if isinstance(mn, Mapping) and mn.get("armed") is True:
            return True
        dk = container.get("desk")
        if isinstance(dk, Mapping) and dk.get("mainnet_armed") is True:
            return True
        summ = container.get("summary")
        if isinstance(summ, Mapping) and summ.get("mainnet_armed") is True:
            return True
    return False


def _extract_global_connector(
    venue_readiness: Optional[Mapping[str, Any]],
    snapshot: Optional[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    for container in (venue_readiness, snapshot):
        if not isinstance(container, Mapping):
            continue
        gc = container.get("global_14_venue_connector")
        if isinstance(gc, Mapping):
            return gc
        if "venues_100pct_engineering_ready" in container or "active_venues_count" in container:
            return container
    return None


def _extract_alert_triage(snapshot: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    if not isinstance(snapshot, Mapping):
        return {}
    at = snapshot.get("alert_triage")
    if isinstance(at, Mapping):
        return at
    iw = snapshot.get("intel_workbench")
    if isinstance(iw, Mapping) and isinstance(iw.get("alert_triage"), Mapping):
        return iw["alert_triage"]
    return {}


def classify_setup_and_header_health(
    venue_readiness: Optional[Mapping[str, Any]],
    snapshot: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Diagnose header health pills (``1 STALE``, ``Loops 7/8``, ``16 SIM FIXTURES``, ``Setup 6/12``).

    Separates:
      - ``engineering_ready_count`` / ``engineering_ready_total`` (code, tests, pre-account
        readiness checks, verified venue adapters/probes, and live system checks)
      - ``owner_action_pending_items`` (explicit external accounts, API keys, funding,
        share approval, dry run, and manual arming that only the human owner can perform)
      - ``stale_producers`` (exact stale producer names + one-command refresh fix)
      - ``sim_fixture_modules`` (exact breakdown of quarantined offline shadow/dry-run
        panels vs live public-feed panels)
    """
    vr = venue_readiness if isinstance(venue_readiness, Mapping) else {}
    sn = snapshot if isinstance(snapshot, Mapping) else {}

    eng_passed = 0
    eng_total = 0
    engineering_blockers: List[Dict[str, Any]] = []
    owner_actions: List[Dict[str, Any]] = []
    seen_owner_ids: set[str] = set()

    def _add_owner_action(
        item_id: str,
        category: str,
        label: str,
        action: str,
        source: str,
        *,
        blocks_live_arming: bool = True,
    ) -> None:
        if item_id in seen_owner_ids:
            return
        seen_owner_ids.add(item_id)
        owner_actions.append({
            "id": item_id,
            "category": category,
            "label": redact_prose_safely(label, max_len=96, scrub_host_paths=True),
            "action": redact_prose_safely(action, max_len=200, scrub_host_paths=True),
            "who": "owner",
            "source": source,
            "blocks_live_arming": blocks_live_arming,
        })

    def _add_eng_blocker(item_id: str, label: str, detail: str, source: str) -> None:
        engineering_blockers.append({
            "id": item_id,
            "label": redact_prose_safely(label, max_len=96, scrub_host_paths=True),
            "detail": redact_prose_safely(detail, max_len=200, scrub_host_paths=True),
            "source": source,
        })

    # ---------------- 1. Setup 6/12 (mainnet readiness)
    mainnet_armed = _extract_mainnet_armed(vr, sn)
    rd = _extract_readiness_source(vr, sn)
    setup_green = 0
    setup_total = 0
    setup_owner_pending = 0
    setup_eng_passed = 0
    setup_eng_total = 0

    if isinstance(rd, Mapping):
        raw_items = rd.get("items")
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
            valid_items = [it for it in raw_items if isinstance(it, Mapping)]
            setup_total = len(valid_items)
            for idx, it in enumerate(valid_items):
                key = str(it.get("key") or f"item_{idx}").strip().lower()[:48]
                label = str(it.get("label") or key.replace("_", " ").title())
                detail = str(it.get("detail") or "")
                todo = str(it.get("todo") or detail or f"Complete owner setup step: {label}")
                ok = it.get("ok") is True
                who = str(it.get("who") or "").strip().lower()
                is_owner_item = (who == "owner") or (key in _OWNER_ONLY_SETUP_KEYS)
                if ok:
                    setup_green += 1
                    if not is_owner_item or key not in _OWNER_ONLY_SETUP_KEYS:
                        setup_eng_total += 1
                        setup_eng_passed += 1
                else:
                    if is_owner_item:
                        setup_owner_pending += 1
                        cat = (
                            "arming"
                            if key == "armed"
                            else (
                                "funding"
                                if key in {"funds", "within_cap", "flat_start"}
                                else (
                                    "api_keys"
                                    if key in {"agent", "launcher", "agent_approved", "agent_expiry"}
                                    else ("external_account" if key in {"address", "mode"} else "owner_approval")
                                )
                            )
                        )
                        _add_owner_action(f"setup:{key}", cat, label, todo, "mainnet_readiness")
                    else:
                        setup_eng_total += 1
                        _add_eng_blocker(f"setup:{key}", label, detail or "Engineering/system readiness check red", "mainnet_readiness")
            eng_passed += setup_eng_passed
            eng_total += setup_eng_total
        else:
            g = _safe_int(rd.get("green"))
            t = _safe_int(rd.get("total"))
            ny = _safe_int(rd.get("need_you"))
            if g is not None and t is not None and t > 0 and 0 <= g <= t:
                setup_green = g
                setup_total = t
                red = t - g
                owner_red = min(red, max(0, ny)) if ny is not None else 0
                eng_red = max(0, red - owner_red)
                setup_owner_pending = owner_red
                setup_eng_total = max(0, t - owner_red)
                setup_eng_passed = max(0, setup_eng_total - eng_red)
                eng_passed += setup_eng_passed
                eng_total += setup_eng_total
                if owner_red > 0:
                    _add_owner_action(
                        "setup:owner_checklist",
                        "external_account",
                        f"{owner_red} owner-only Go-Live setup step(s) pending",
                        "Configure mainnet address, non-withdrawal API wallet, launcher key, share approvals, dry run, and manual arming.",
                        "mainnet_readiness",
                    )
                if eng_red > 0:
                    _add_eng_blocker(
                        "setup:system_checks",
                        f"{eng_red} system readiness check(s) red",
                        "One or more non-owner system readiness checks failed (strict PAPER + LIVE MAINNET policy; zero testnet checks required).",
                        "mainnet_readiness",
                    )

    # ---------------- 2. Pre-account venue engineering readiness (14-venue connector + 11-venue matrix)
    gc = _extract_global_connector(vr, sn)
    venues_eng_ready = 0
    venues_eng_total = 0
    venues_connected = 0
    stale_producers: List[Dict[str, Any]] = []
    seen_stale: set[str] = set()

    def _add_stale(producer: str, label: str, age_s: Optional[float], ttl_s: Optional[float], origin: str, route: str = "#/system/status") -> None:
        key = producer.strip().lower()
        if not key or key in seen_stale:
            return
        seen_stale.add(key)
        stale_producers.append({
            "producer": key,
            "label": redact_prose_safely(label or _INTEL_VERTICAL_LABELS.get(key, key.replace("_", " ").title()), max_len=80, scrub_host_paths=True),
            "age_s": age_s,
            "ttl_s": ttl_s,
            "data_origin": redact_prose_safely(origin or "unknown", max_len=32),
            "refresh_command": _refresh_cmd_for_producer(key),
            "route": route if isinstance(route, str) and route.startswith("#/") else "#/system/status",
        })

    if isinstance(gc, Mapping) and (gc.get("present") is True or "active_venues_count" in gc):
        hash_ok = gc.get("hash_verified")
        gc_status = str(gc.get("status") or "").upper()
        if hash_ok is False or gc_status in ("UNVERIFIED_SNAPSHOT", "GUARD_BREACH"):
            eng_total += 1
            _add_eng_blocker(
                "connector:integrity",
                f"Global 14-venue connector {gc_status or 'UNVERIFIED'}",
                "Connector snapshot failed SHA-256 verification or hard guard enforcement (Drift).",
                "global_14_venue_connector",
            )
        elif gc.get("present") is not False:
            act_n = max(0, _safe_int(gc.get("active_venues_count")) or 0)
            rdy_n = max(0, _safe_int(gc.get("venues_100pct_engineering_ready")) or 0)
            conn_n = max(0, _safe_int(gc.get("venues_account_connected")) or 0)
            venues_eng_total = act_n
            venues_eng_ready = min(rdy_n, act_n) if act_n > 0 else rdy_n
            venues_connected = conn_n
            if act_n > 0:
                eng_total += act_n
                eng_passed += venues_eng_ready
                if venues_eng_ready < act_n:
                    _add_eng_blocker(
                        "connector:venue_engineering",
                        f"{act_n - venues_eng_ready} active venue(s) below 100% engineering readiness",
                        f"{venues_eng_ready}/{act_n} active venues are at 100% engineering readiness.",
                        "global_14_venue_connector",
                    )
                unconnected = max(0, act_n - conn_n)
                if unconnected > 0:
                    _add_owner_action(
                        "venues:external_accounts",
                        "external_account",
                        f"Connect external venue accounts / API keys ({conn_n}/{act_n} connected)",
                        f"{venues_eng_ready}/{act_n} active venues are engineering-ready; {unconnected} await owner account/API key provisioning.",
                        "global_14_venue_connector",
                        blocks_live_arming=False,
                    )
            if gc.get("drift_hard_blocked") is False:
                eng_total += 1
                _add_eng_blocker("guard:drift", "Drift hard-block guard unverified", "Drift Protocol must remain permanently HARD_BLOCKED.", "global_14_venue_connector")
            # Wave 53 Owner Directive (2026-12-02): IC Markets MT5 is authorized for real live money (disarmed by default),
            # so mt5_demo_only=False is NO LONGER flagged as an engineering blocker.
            if gc.get("three_plane_isolation_verified") is False:
                eng_total += 1
                _add_eng_blocker("guard:three_plane", "Three-plane isolation unverified", "APEX trading account must stay isolated from Intafaced builder-fee plane.", "global_14_venue_connector")

            pre4 = gc.get("preflight_4chain")
            if isinstance(pre4, Mapping) and pre4.get("present") is True:
                p_pass = _safe_int(pre4.get("engineering_checks_passed"))
                p_tot = _safe_int(pre4.get("engineering_checks_total"))
                if pre4.get("status") == "UNVERIFIED_SNAPSHOT" or pre4.get("hash_verified") is False:
                    eng_total += 1
                    _add_eng_blocker("preflight:4chain", "4-chain preflight hash unverified", "zero_cap_4chain_preflight.json failed verification.", "preflight_4chain")
                elif p_pass is not None and p_tot is not None and p_tot > 0:
                    eng_total += p_tot
                    eng_passed += min(max(0, p_pass), p_tot)
                    if p_pass < p_tot:
                        _add_eng_blocker("preflight:4chain_checks", f"4-chain preflight {p_pass}/{p_tot}", "One or more 4-chain engineering checks failed.", "preflight_4chain")

            if gc.get("is_stale") is True:
                _add_stale(
                    "global_14_venue_connector",
                    "14-venue go-live connector",
                    _safe_float_opt(gc.get("age_s")),
                    _safe_float_opt(gc.get("stale_after_s")) or 21600.0,
                    str(gc.get("data_origin") or "local_verified"),
                    "#/treasury/venues",
                )

    # Also support pre-account summary fields when passed directly in venue_readiness
    if venues_eng_total == 0 and isinstance(vr.get("summary"), Mapping):
        vs = vr["summary"]
        v_ver = _safe_int(vs.get("verified_adapter_venues"))
        v_tot = _safe_int(vs.get("total_venues"))
        if v_ver is not None and v_tot is not None and v_tot > 0:
            venues_eng_total = v_tot
            venues_eng_ready = min(max(0, v_ver), v_tot)
            eng_total += v_tot
            eng_passed += venues_eng_ready
            if venues_eng_ready < v_tot:
                _add_eng_blocker(
                    "venues:adapters",
                    f"Venue adapters {venues_eng_ready}/{v_tot} verified",
                    "One or more venue adapter modules failed disk verification.",
                    "venue_connectivity",
                )

    pre_eng_p = _safe_int(vr.get("engineering_checks_passed"))
    pre_eng_t = _safe_int(vr.get("engineering_checks_total"))
    if pre_eng_p is not None and pre_eng_t is not None and pre_eng_t > 0:
        eng_total += pre_eng_t
        eng_passed += min(max(0, pre_eng_p), pre_eng_t)
        if pre_eng_p < pre_eng_t:
            _add_eng_blocker(
                "pre_account:checks",
                f"Pre-account engineering checks {pre_eng_p}/{pre_eng_t}",
                "Pre-account verification suite reported failing checks.",
                "venue_readiness",
            )

    # ---------------- 3. Loops 7/8 health
    raw_loops = sn.get("loops") if isinstance(sn.get("loops"), Sequence) and not isinstance(sn.get("loops"), (str, bytes)) else []
    loops_running = 0
    loops_total = 0
    stopped_loops: List[str] = []
    opt_in_idle_loops: List[str] = []
    unknown_loops: List[str] = []

    for row in raw_loops:
        if not isinstance(row, Mapping):
            continue
        loops_total += 1
        lname = str(row.get("name") or f"loop_{loops_total}").strip()
        llabel = redact_prose_safely(str(row.get("label") or lname), max_len=80, scrub_host_paths=True)
        note = str(row.get("note") or "").strip().lower()
        running = row.get("running")
        if running is True:
            loops_running += 1
        elif running is False:
            stopped_loops.append(lname)
            _add_eng_blocker(
                f"loop:{lname}",
                f"Loop stopped: {llabel}",
                str(row.get("note") or "Expected background loop is not running."),
                "loops",
            )
        else:
            if "opt-in" in note or "not started" in note or lname in _OPT_IN_LOOP_NAMES:
                opt_in_idle_loops.append(lname)
                if lname == "mainnet" and not mainnet_armed:
                    _add_owner_action(
                        "setup:armed",
                        "arming",
                        "Mainnet loop intentionally disarmed (opt-in)",
                        "Mainnet loop stays off by design until the owner completes Go-Live checks and arms manually.",
                        "loops",
                    )
            else:
                unknown_loops.append(lname)

    expected_active = max(0, loops_total - len(opt_in_idle_loops))
    if expected_active > 0:
        eng_total += expected_active
        eng_passed += min(loops_running, expected_active)

    if loops_total == 0:
        loops_status = "UNKNOWN"
        loops_expl = "No loop telemetry supplied in snapshot."
    elif stopped_loops:
        loops_status = "DEGRADED"
        loops_expl = f"{len(stopped_loops)} expected loop(s) stopped ({', '.join(stopped_loops[:4])})."
    elif unknown_loops:
        loops_status = "UNKNOWN"
        loops_expl = f"{loops_running}/{loops_total} loops running; {len(unknown_loops)} loop(s) have unknown status."
    elif opt_in_idle_loops:
        loops_status = "HEALTHY"
        loops_expl = (
            f"All {loops_running}/{expected_active} active loops are running; "
            f"{len(opt_in_idle_loops)} opt-in loop(s) ({', '.join(opt_in_idle_loops)}) are intentionally idle while disarmed."
        )
    else:
        loops_status = "HEALTHY"
        loops_expl = f"All {loops_running}/{loops_total} loops are running."

    loops_health: Dict[str, Any] = {
        "status": loops_status,
        "running_count": loops_running,
        "total_count": loops_total,
        "expected_active_count": expected_active,
        "stopped_unexpected_count": len(stopped_loops),
        "opt_in_idle_count": len(opt_in_idle_loops),
        "unknown_count": len(unknown_loops),
        "stopped_loops": stopped_loops,
        "opt_in_idle_loops": opt_in_idle_loops,
        "explanation": loops_expl,
    }

    # ---------------- 4. 1 STALE + 16 SIM FIXTURES (alert_triage + intel_workbench)
    triage = _extract_alert_triage(sn)
    raw_stale = triage.get("stale_feeds") if isinstance(triage.get("stale_feeds"), Sequence) and not isinstance(triage.get("stale_feeds"), (str, bytes)) else sn.get("stale_feeds")
    if isinstance(raw_stale, Sequence) and not isinstance(raw_stale, (str, bytes)):
        for sf in raw_stale:
            if not isinstance(sf, Mapping):
                continue
            prod = str(sf.get("feed") or sf.get("source") or sf.get("name") or sf.get("id") or "").strip().lower()
            if not prod:
                continue
            _add_stale(
                prod,
                str(sf.get("label") or _INTEL_VERTICAL_LABELS.get(prod, prod)),
                _safe_float_opt(sf.get("age_s")),
                _safe_float_opt(sf.get("ttl_s")),
                str(sf.get("data_origin") or "live_public"),
                str(sf.get("route") or "#/system/status"),
            )

    # Also check actionable_live for genuine live engineering/system alerts
    raw_actionable = triage.get("actionable_live") if isinstance(triage.get("actionable_live"), Sequence) and not isinstance(triage.get("actionable_live"), (str, bytes)) else []
    actionable_live_count = max(
        len([x for x in raw_actionable if isinstance(x, Mapping)]),
        max(0, _safe_int(triage.get("actionable_live_count")) or 0),
    )

    # Classify offline shadow/dry-run panels vs live public-feed panels
    offline_panels: List[Dict[str, Any]] = []
    live_panels: List[Dict[str, Any]] = []
    seen_offline: set[str] = set()
    seen_live: set[str] = set()

    def _add_offline_panel(mod_id: str, label: str, severity: str, origin: str, summary: str) -> None:
        key = mod_id.strip().lower()
        if not key or key in seen_offline:
            return
        seen_offline.add(key)
        offline_panels.append({
            "module_id": key,
            "label": redact_prose_safely(label or _INTEL_VERTICAL_LABELS.get(key, key), max_len=80, scrub_host_paths=True),
            "severity": str(severity or "INFO").upper()[:16],
            "data_origin": redact_prose_safely(origin or "offline_sample", max_len=32),
            "panel_class": "OFFLINE_SHADOW_DRY_RUN",
            "is_live_emergency": False,
            "summary": redact_prose_safely(summary or "Quarantined offline shadow/dry-run fixture.", max_len=160, scrub_host_paths=True),
        })

    def _add_live_panel(mod_id: str, label: str, origin: str, is_stale: bool, age_s: Optional[float]) -> None:
        key = mod_id.strip().lower()
        if not key or key in seen_live or key in seen_offline:
            return
        seen_live.add(key)
        live_panels.append({
            "module_id": key,
            "label": redact_prose_safely(label or _INTEL_VERTICAL_LABELS.get(key, key), max_len=80, scrub_host_paths=True),
            "data_origin": redact_prose_safely(origin or "live_public", max_len=32),
            "is_stale": bool(is_stale),
            "age_s": age_s,
            "panel_class": "LIVE_PUBLIC_FEED",
        })

    raw_sim = triage.get("simulated_fixtures") if isinstance(triage.get("simulated_fixtures"), Sequence) and not isinstance(triage.get("simulated_fixtures"), (str, bytes)) else sn.get("simulated_fixtures")
    if isinstance(raw_sim, Sequence) and not isinstance(raw_sim, (str, bytes)):
        for item in raw_sim:
            if not isinstance(item, Mapping):
                continue
            mid = str(item.get("feed") or item.get("module_id") or item.get("name") or item.get("id") or "").strip().lower()
            if not mid:
                continue
            _add_offline_panel(
                mid,
                str(item.get("label") or _INTEL_VERTICAL_LABELS.get(mid, mid)),
                str(item.get("severity") or "WARN"),
                str(item.get("data_origin") or "offline_sample"),
                str(item.get("summary") or "Quarantined offline shadow/dry-run fixture."),
            )

    # Inspect top-level live public feeds & intel_workbench verticals for full live-vs-shadow breakdown
    for top_key in ("ops_sentinel", "telemetry_spine"):
        blk = sn.get(top_key)
        if isinstance(blk, Mapping) and (blk.get("present") is True or blk.get("available") is True):
            orig = str(blk.get("data_origin") or "live_public").strip().lower()
            is_sim = blk.get("is_simulated") is True or orig in _SIM_ORIGINS
            is_st = blk.get("is_stale") is True or top_key in seen_stale
            if is_sim:
                _add_offline_panel(top_key, _INTEL_VERTICAL_LABELS.get(top_key, top_key), str(blk.get("status") or "INFO"), orig, "Offline sample fixture.")
            else:
                _add_live_panel(top_key, _INTEL_VERTICAL_LABELS.get(top_key, top_key), orig, is_st, _safe_float_opt(blk.get("age_s")))

    iw = sn.get("intel_workbench") if isinstance(sn.get("intel_workbench"), Mapping) else {}
    for k, v in iw.items():
        if k in ("alert_triage", "screener", "schema") or not isinstance(v, Mapping):
            continue
        if not (v.get("present") is True or v.get("available") is True):
            continue
        orig = str(v.get("data_origin") or "").strip().lower()
        is_sim = v.get("is_simulated") is True or orig in _SIM_ORIGINS
        is_st = v.get("is_stale") is True or str(k).lower() in seen_stale
        lbl = str(v.get("label") or _INTEL_VERTICAL_LABELS.get(str(k), str(k)))
        if is_sim:
            _add_offline_panel(str(k), lbl, str(v.get("status") or "INFO"), orig or "offline_sample", "Offline shadow/dry-run stress fixture.")
        elif orig in _LIVE_ORIGINS or str(k) in _FAST_PUBLIC_PRODUCERS:
            _add_live_panel(str(k), lbl, orig or "live_public", is_st, _safe_float_opt(v.get("age_s")))

    declared_sim_count = max(0, _safe_int(triage.get("simulated_fixture_count")) or 0)
    quarantined_fixture_count = max(len(offline_panels), declared_sim_count)
    sim_fixture_modules: Dict[str, Any] = {
        "quarantined_fixture_count": quarantined_fixture_count,
        "offline_shadow_count": len(offline_panels),
        "live_public_count": len(live_panels),
        "offline_shadow_dry_run_panels": offline_panels,
        "live_public_feed_panels": live_panels,
        "all_quarantined_non_live": True,
        "explanation": (
            f"{quarantined_fixture_count} offline shadow/dry-run fixture panel(s) are safely quarantined "
            f"(not live outages) alongside {len(live_panels)} live public-feed panel(s)."
            if quarantined_fixture_count > 0
            else f"0 quarantined offline fixtures; {len(live_panels)} live public-feed panel(s) observed."
        ),
    }

    declared_stale_count = max(0, _safe_int(triage.get("stale_feed_count")) or 0)
    effective_stale_count = max(len(stale_producers), declared_stale_count)

    # One-command refresh fix for all currently stale producers
    if effective_stale_count == 0:
        one_cmd_fix: Optional[str] = None
    elif stale_producers and all(sp["producer"] in _FAST_PUBLIC_PRODUCERS for sp in stale_producers):
        one_cmd_fix = FAST_PUBLIC_REFRESH_CMD
    elif not stale_producers:
        one_cmd_fix = FAST_PUBLIC_REFRESH_CMD
    else:
        one_cmd_fix = FULL_MASTER_REFRESH_CMD

    # Exact Decimal engineering readiness percentage
    if eng_total > 0:
        pct_d = (Decimal(eng_passed) * _DEC_HUNDRED / Decimal(eng_total)).quantize(_DEC_Q2, rounding=ROUND_HALF_UP)
        eng_pct_str = format(pct_d, "f")
    else:
        eng_pct_str = "0.00"
    eng_all_green = eng_total > 0 and eng_passed == eng_total and len(engineering_blockers) == 0

    only_owner_left = eng_all_green and len(owner_actions) > 0 and effective_stale_count == 0 and actionable_live_count == 0

    # Overall honest health verdict
    has_any_signal = bool(eng_total > 0 or setup_total > 0 or loops_total > 0 or effective_stale_count > 0 or offline_panels or live_panels or owner_actions)
    if not has_any_signal:
        overall_verdict = "UNAVAILABLE"
    elif engineering_blockers or (eng_total > 0 and eng_passed < eng_total) or actionable_live_count > 0:
        overall_verdict = "ENGINEERING_ACTION_NEEDED"
    elif effective_stale_count > 0:
        overall_verdict = "STALE_FEEDS_ONLY"
    elif owner_actions and not mainnet_armed:
        overall_verdict = "HEALTHY_PRE_ACCOUNT"
    else:
        overall_verdict = "HEALTHY_LIVE"

    setup_breakdown: Dict[str, Any] = {
        "setup_green": setup_green,
        "setup_total": setup_total,
        "setup_engineering_passed": setup_eng_passed,
        "setup_engineering_total": setup_eng_total,
        "setup_owner_pending": setup_owner_pending,
        "venues_engineering_ready": venues_eng_ready,
        "venues_engineering_total": venues_eng_total,
        "venues_account_connected": venues_connected,
        "mainnet_armed": mainnet_armed,
        "only_owner_actions_remaining": bool(eng_all_green and len(owner_actions) > 0),
        "explanation": (
            f"Setup {setup_green}/{setup_total}: {setup_eng_passed}/{setup_eng_total} engineering/host checks green; "
            f"{setup_owner_pending} remaining item(s) are explicit owner-only actions (account/keys/funding/arming; "
            f"zero testnet checks required — strictly PAPER + LIVE MAINNET)."
            if setup_total > 0
            else "No mainnet setup readiness checklist supplied (strictly PAPER + LIVE MAINNET; zero testnet checks required)."
        ),
    }

    header_pills: Dict[str, Any] = {
        "stale_count": effective_stale_count,
        "stale_label": f"{effective_stale_count} STALE" if effective_stale_count else "0 STALE",
        "loops_running": loops_running,
        "loops_total": loops_total,
        "loops_expected_active": expected_active,
        "loops_opt_in_idle": len(opt_in_idle_loops),
        "loops_stopped_unexpected": len(stopped_loops),
        "loops_label": f"Loops {loops_running}/{loops_total}" if loops_total > 0 else "Loops --",
        "sim_fixture_count": quarantined_fixture_count,
        "sim_fixtures_label": f"{quarantined_fixture_count} SIM FIXTURES",
        "setup_green": setup_green,
        "setup_total": setup_total,
        "setup_label": f"Setup {setup_green}/{setup_total}" if setup_total > 0 else "Setup --",
        "actionable_live_count": actionable_live_count,
    }

    if overall_verdict == "UNAVAILABLE":
        summary_txt = "No venue readiness or header health telemetry supplied; failing closed as UNAVAILABLE."
    elif overall_verdict == "ENGINEERING_ACTION_NEEDED":
        summary_txt = (
            f"Engineering action needed: {eng_passed}/{eng_total} engineering checks green "
            f"({len(engineering_blockers)} blocker(s), {actionable_live_count} actionable live alert(s))."
        )
    elif overall_verdict == "STALE_FEEDS_ONLY":
        summary_txt = (
            f"Engineering readiness is {eng_passed}/{eng_total} ({eng_pct_str}%), with "
            f"{effective_stale_count} stale public feed(s) refreshable via one command and "
            f"{len(owner_actions)} owner-only account/arming step(s) pending."
        )
    elif overall_verdict == "HEALTHY_PRE_ACCOUNT":
        summary_txt = (
            f"Pre-account engineering is 100% green ({eng_passed}/{eng_total}); "
            f"0 stale feeds, 0 crashed loops, and {len(owner_actions)} owner-only account/arming item(s) pending."
        )
    else:
        summary_txt = (
            f"System healthy ({eng_passed}/{eng_total} engineering checks green, "
            f"Loops {loops_running}/{loops_total}, 0 stale feeds)."
        )

    out: Dict[str, Any] = {
        "schema": "apex.w50.header_health_audit.v1",
        "overall_health_verdict": overall_verdict,
        "execution_modes": list(EXECUTION_MODES),
        "testnet_retired": TESTNET_RETIRED,
        "zero_testnet_detours": True,
        "mt5_live_authorized": MT5_LIVE_AUTHORIZED,
        "micro_canary_default_usd": MICRO_CANARY_DEFAULT_USD,
        "micro_canary_max_usd": MICRO_CANARY_MAX_USD,
        "engineering_ready_count": eng_passed,
        "engineering_ready_total": eng_total,
        "engineering_ready_pct": eng_pct_str,
        "engineering_all_green": eng_all_green,
        "engineering_blockers": engineering_blockers,
        "owner_action_pending_count": len(owner_actions),
        "owner_action_pending_items": owner_actions,
        "only_owner_actions_remaining": only_owner_left,
        "stale_count": effective_stale_count,
        "stale_producers": stale_producers,
        "one_command_refresh_fix": one_cmd_fix,
        "sim_fixture_modules": sim_fixture_modules,
        "loops_health": loops_health,
        "setup_breakdown": setup_breakdown,
        "header_pills": header_pills,
        "plain_english_summary": redact_prose_safely(summary_txt, max_len=280, scrub_host_paths=True),
    }
    json.dumps(out, allow_nan=False)
    return out
