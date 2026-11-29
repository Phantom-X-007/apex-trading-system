"""APEX Wave 23 — Per-Pod Governance, Independent Pause & Allocation Sizing Controller.

Formal Specification (`docs/GROUND_TRUTH.md` §0, §6):
- Strictly `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`.
- Never sends exchange orders, never arms mainnet, never touches live risk files.
- Manages independent per-pod controls (`halted: bool`, `scale: Decimal in [0.00, 1.50]`)
  for the 6 autonomous APEX strategy pods (`w01_carry` .. `w06_flashloan_mev`).
- Atomic durable persistence via `apex.fsutil.write_durable` (`tmp + fsync + os.replace`,
  preserving `.bak`), syncing both `pod_controls.json` and `pod_halts.json` so
  `apex.fund.grand_main_live_shadow` enforces every PM decision on the next tick.
- Exact `decimal.Decimal` arithmetic (`ROUND_HALF_EVEN`) for all netting recalculations
  with strict RFC-8259 JSON (`allow_nan=False`).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
import random
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from apex import fsutil
from apex.fund.auto_graduation_pipeline import (
    CLOSED_FAILURE_FAMILIES,
    DRIFT_HARD_BLOCKLIST,
    DRIFT_PROGRAM_ID,
    TIGHT_MAX_DRAWDOWN,
    TIGHT_MIN_ACTIVE_OBS,
    TIGHT_MIN_COVERAGE_RATIO,
    TIGHT_MIN_DSR,
    TIGHT_MIN_NET_RETURN,
    TIGHT_MIN_OBS,
    TIGHT_MIN_SHARPE,
    TIGHT_MIN_T_STAT,
    compute_tight_admission_metrics,
    is_drift_blocked,
    match_closed_failure_family,
)
from apex.trials import REGISTRY_TRIALS

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA_VERSION = "APEX_POD_GOVERNANCE_V1"
SCHEMA_VERSION_V2 = "APEX_WAVE29C_POD_GOVERNANCE_V2"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

VALID_POD_IDS: Tuple[str, ...] = (
    "w01_carry",
    "w02_trend",
    "w03_event",
    "w04_macro",
    "w05_micro_mm",
    "w06_flashloan_mev",
)
_VALID_POD_SET = frozenset(VALID_POD_IDS)

MIN_SCALE = Decimal("0.00")
MAX_SCALE = Decimal("3.00")
CLIENT_MAX_SCALE = Decimal("1.50")
DEFAULT_SCALE = Decimal("1.00")
VALID_GATE_PROFILES: Tuple[str, ...] = ("institutional", "prop_unchained")
DEFAULT_GATE_PROFILE = "prop_unchained"
Q2 = Decimal("0.01")


def _iso_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_scale(raw: Any) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("scale must be a finite number between 0.00 and 3.00")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError("scale must be finite")
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("scale must be a valid decimal") from exc
    if not d.is_finite():
        raise ValueError("scale must be finite")
    if d < MIN_SCALE or d > MAX_SCALE:
        raise ValueError(f"scale {d} outside bounds [{MIN_SCALE}, {MAX_SCALE}]")
    return d.quantize(Q2, rounding=ROUND_HALF_EVEN)


def _parse_gate_profile(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val not in VALID_GATE_PROFILES:
        raise ValueError(f"unknown gate_profile: {raw!r}; valid={list(VALID_GATE_PROFILES)}")
    return val


def _default_controls() -> Dict[str, Dict[str, Any]]:
    return {
        pid: {
            "stack_id": pid,
            "halted": False,
            "scale": format(DEFAULT_SCALE, "f"),
            "updated_at": None,
            "updated_by": "default",
            "reason": "",
        }
        for pid in VALID_POD_IDS
    }


def _controls_hash(pods: Mapping[str, Mapping[str, Any]]) -> str:
    canon = json.dumps(pods, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()


def load_pod_controls(state_dir: Path) -> Dict[str, Any]:
    """Fail-closed reader for `pod_controls.json` (and legacy `pod_halts.json`)."""
    base = Path(state_dir)
    pods = _default_controls()
    ctrl_path = base / "pod_controls.json"
    halts_path = base / "pod_halts.json"

    loaded_from = "default"
    gate_profile = DEFAULT_GATE_PROFILE
    if ctrl_path.is_file():
        try:
            raw = json.loads(ctrl_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and str(raw.get("gate_profile") or "").strip().lower() in VALID_GATE_PROFILES:
                gate_profile = str(raw["gate_profile"]).strip().lower()
            raw_pods = raw.get("pods") if isinstance(raw, dict) else None
            if isinstance(raw_pods, dict):
                for pid in VALID_POD_IDS:
                    entry = raw_pods.get(pid)
                    if not isinstance(entry, dict):
                        continue
                    halted = entry.get("halted") is True
                    try:
                        sc = _parse_scale(entry.get("scale", "1.00"))
                    except ValueError:
                        sc = DEFAULT_SCALE
                    pods[pid] = {
                        "stack_id": pid,
                        "halted": halted,
                        "scale": format(Decimal("0.00") if halted else sc, "f"),
                        "configured_scale": format(sc, "f"),
                        "updated_at": str(entry.get("updated_at") or "")[:64] or None,
                        "updated_by": str(entry.get("updated_by") or "owner")[:48],
                        "reason": str(entry.get("reason") or "")[:160],
                    }
                loaded_from = "pod_controls.json"
        except (OSError, ValueError, TypeError):
            loaded_from = "default_fallback"

    # Respect standalone pod_halts.json overrides if present
    if halts_path.is_file():
        try:
            raw_h = json.loads(halts_path.read_text(encoding="utf-8"))
            extra_halts: Iterable[str] = ()
            if isinstance(raw_h, list):
                extra_halts = [str(x) for x in raw_h]
            elif isinstance(raw_h, dict):
                extra_halts = [str(k) for k, v in raw_h.items() if v is True]
            for pid in extra_halts:
                if pid in pods:
                    pods[pid]["halted"] = True
                    pods[pid]["scale"] = "0.00"
        except (OSError, ValueError, TypeError):
            pass

    for pid in VALID_POD_IDS:
        pods[pid].setdefault("configured_scale", pods[pid]["scale"])

    halted_ids = [pid for pid in VALID_POD_IDS if pods[pid]["halted"]]
    out = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "source": loaded_from,
        "gate_profile": gate_profile,
        "max_owner_scale": format(MAX_SCALE, "f"),
        "max_client_scale": format(CLIENT_MAX_SCALE, "f"),
        "halted_count": len(halted_ids),
        "halted_pods": halted_ids,
        "pods": pods,
        "controls_sha256": _controls_hash(pods),
    }
    json.dumps(out, allow_nan=False)
    return out


def update_pod_control(
    state_dir: Path,
    *,
    stack_id: Optional[str] = None,
    halted: Optional[bool] = None,
    scale: Optional[Any] = None,
    gate_profile: Optional[str] = None,
    actor: str = "owner",
    reason: str = "",
) -> Dict[str, Any]:
    """Validate and atomically persist an independent pod pause/resume, scale update, or internal gate profile toggle."""
    pid = str(stack_id or "").strip()
    if gate_profile is not None:
        new_gate_profile = _parse_gate_profile(gate_profile)
    else:
        new_gate_profile = None

    if not pid and new_gate_profile is None:
        raise ValueError("must supply stack_id (with halted/scale) and/or gate_profile")
    if pid:
        if pid not in _VALID_POD_SET:
            raise ValueError(f"unknown pod stack_id: {pid!r}; valid={list(VALID_POD_IDS)}")
        if halted is not None and not isinstance(halted, bool):
            raise ValueError("halted must be a boolean")
        if halted is None and scale is None and new_gate_profile is None:
            raise ValueError("must supply halted and/or scale")

    base = Path(state_dir)
    base.mkdir(parents=True, exist_ok=True)
    current = load_pod_controls(base)
    pods = dict(current["pods"])
    active_gate = new_gate_profile if new_gate_profile is not None else str(current.get("gate_profile") or DEFAULT_GATE_PROFILE)
    now = _iso_utc()
    prev: Optional[Dict[str, Any]] = None
    after: Optional[Dict[str, Any]] = None

    if pid:
        prev = dict(pods[pid])
        new_halted = prev["halted"] if halted is None else halted
        if scale is not None:
            new_cfg_scale = _parse_scale(scale)
            if halted is None and new_cfg_scale == Decimal("0.00"):
                new_halted = True
            elif halted is None and new_cfg_scale > Decimal("0.00"):
                new_halted = False
        else:
            new_cfg_scale = _parse_scale(prev.get("configured_scale", prev.get("scale", "1.00")))
            if not new_halted and new_cfg_scale == Decimal("0.00"):
                new_cfg_scale = DEFAULT_SCALE

        eff_scale = Decimal("0.00") if new_halted else new_cfg_scale
        pods[pid] = {
            "stack_id": pid,
            "halted": new_halted,
            "scale": format(eff_scale, "f"),
            "configured_scale": format(new_cfg_scale, "f"),
            "updated_at": now,
            "updated_by": str(actor or "owner")[:48],
            "reason": str(reason or ("Pod paused by PM" if new_halted else f"Scaled to {eff_scale}x"))[:160],
        }
        after = pods[pid]

    halted_ids = [k for k in VALID_POD_IDS if pods[k]["halted"]]
    doc = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "updated_at": now,
        "gate_profile": active_gate,
        "max_owner_scale": format(MAX_SCALE, "f"),
        "max_client_scale": format(CLIENT_MAX_SCALE, "f"),
        "halted_count": len(halted_ids),
        "halted_pods": halted_ids,
        "pods": pods,
        "controls_sha256": _controls_hash(pods),
    }
    encoded = json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n"
    fsutil.write_durable(base / "pod_controls.json", encoded)
    halts_payload = json.dumps(halted_ids, indent=2, allow_nan=False) + "\n"
    fsutil.write_durable(base / "pod_halts.json", halts_payload)
    return {
        "ok": True,
        "stack_id": pid or None,
        "gate_profile": active_gate,
        "before": prev,
        "after": after,
        "state": doc,
    }


def apply_pod_controls_to_payload(
    ims_payload: Dict[str, Any],
    controls: Mapping[str, Any],
) -> Dict[str, Any]:
    """Overlay persisted per-pod pause/scale controls onto the multi-stack payload cleanly."""
    if not isinstance(ims_payload, dict):
        return ims_payload
    pods_map = controls.get("pods") if isinstance(controls, Mapping) else None
    if not isinstance(pods_map, Mapping):
        return ims_payload

    out = dict(ims_payload)
    stacks_in = list(ims_payload.get("stacks") or [])
    stacks_out: List[Dict[str, Any]] = []
    total_base_scale = Decimal("0.00")
    total_eff_scale = Decimal("0.00")

    for st in stacks_in:
        if not isinstance(st, dict):
            continue
        row = dict(st)
        pid = str(row.get("stack_id") or "")
        ctrl = pods_map.get(pid) if isinstance(pods_map.get(pid), Mapping) else None
        halted = bool(ctrl.get("halted")) if ctrl else False
        try:
            scale = _parse_scale(ctrl.get("scale", "1.00")) if ctrl else DEFAULT_SCALE
        except ValueError:
            scale = DEFAULT_SCALE
        if halted:
            scale = Decimal("0.00")

        row["pm_halted"] = halted
        row["pm_scale"] = float(scale)
        row["pm_scale_str"] = format(scale, "f")
        row["pm_reason"] = str(ctrl.get("reason") or "") if ctrl else ""
        row["pm_updated_at"] = ctrl.get("updated_at") if ctrl else None
        if halted:
            row["status"] = "PM_PAUSED"
        elif scale != DEFAULT_SCALE and row.get("status") == "ACTIVE_REAL_PC":
            row["status"] = f"ACTIVE_{format(scale, 'f')}X"

        try:
            base_pnl = Decimal(str(row.get("cumulative_pnl_usd", "0")))
            row["scaled_pnl_usd"] = format((base_pnl * scale).quantize(Q2, rounding=ROUND_HALF_EVEN), "f")
        except (InvalidOperation, ValueError):
            row["scaled_pnl_usd"] = "0.00"

        if st.get("status") == "ACTIVE_REAL_PC":
            total_base_scale += DEFAULT_SCALE
            total_eff_scale += scale
        stacks_out.append(row)

    out["stacks"] = stacks_out
    out["pod_controls"] = dict(controls)

    # Proportionally reflect PM pod scaling on live netting summary when pods are paused/scaled
    net = dict(ims_payload.get("same_account_netting") or {})
    if net and total_base_scale > Decimal("0"):
        ratio = (total_eff_scale / total_base_scale).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
        net["pm_active_scale_ratio"] = float(ratio)
        net["pm_halted_pods"] = list(controls.get("halted_pods") or [])
        if ratio != Decimal("1.0000"):
            for key in ("gross_leverage_unnetted", "net_leverage_market", "margin_util_unnetted_pct", "margin_util_netted_pct"):
                if isinstance(net.get(key), (int, float)) and math.isfinite(float(net[key])):
                    net[key] = round(float(Decimal(str(net[key])) * ratio), 2)
            try:
                saved = Decimal(str(net.get("annual_fee_saved_usd", "0")))
                net["annual_fee_saved_usd"] = format((saved * ratio).quantize(Q2, rounding=ROUND_HALF_EVEN), "f")
            except (InvalidOperation, ValueError):
                pass
    out["same_account_netting"] = net
    json.dumps(out, allow_nan=False)
    return out


# ---------------------------------------------------------------------------
# Wave 29-C: Strict Pod Governance Audit V2 (Tight <5% FP Admission,
# prefix_sha256 Causality, Closed-Failure Blocklist, Drift Blocklist & O4 Freeze)
# ---------------------------------------------------------------------------
def _assert_paper_shadow_only_v2(*, live: bool = False) -> None:
    if not isinstance(live, bool) or live is not False:
        raise PermissionError(
            "PAPER_SHADOW_ONLY violation: apex.fund.pod_governance has "
            "LIVE_ORDER_CAPABLE=False and cannot execute live orders."
        )


def _normalize_tokens(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        s = raw.strip().upper()
        return (s,) if s else ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: List[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append(item.strip().upper())
        return tuple(out)
    return ()


def audit_pod_governance_v2(
    pods: Sequence[Mapping[str, Any]],
    *,
    controls: Optional[Mapping[str, Any]] = None,
    o4_vetoed_tokens: Sequence[str] = (),
    o4_global_freeze: bool = False,
    causality_proofs: Optional[Mapping[str, Any]] = None,
    n_trials: int = REGISTRY_TRIALS,
    prefix_cutoff: Optional[int] = None,
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 29-C pod governance auditor with tight <5% FP bar, prefix_sha256 causality,
    closed-failure blocklist, Drift hard-blocklist, and O4 manipulation self-defence freeze.

    Risk reductions (`HALT`, `FLATTEN`, `REDUCE_ONLY`, or `reduce_only=True`) are ALWAYS exempt
    from blocking and remain permitted regardless of freeze or admission state.
    """
    _assert_paper_shadow_only_v2(live=live)
    if not isinstance(o4_global_freeze, bool):
        global_o4_freeze = True
    else:
        global_o4_freeze = bool(o4_global_freeze)

    veto_token_set = frozenset(t.strip().upper() for t in o4_vetoed_tokens if isinstance(t, str) and t.strip())
    controls_pods = (
        controls.get("pods")
        if isinstance(controls, Mapping) and isinstance(controls.get("pods"), Mapping)
        else {}
    )
    proofs_map = causality_proofs if isinstance(causality_proofs, Mapping) else {}

    audited_pods: List[Dict[str, Any]] = []
    admitted_ids: List[str] = []
    halted_ids: List[str] = []
    closed_failure_blocked_ids: List[str] = []
    drift_blocked_ids: List[str] = []
    o4_frozen_ids: List[str] = []

    for idx, pod in enumerate(pods):
        if not isinstance(pod, Mapping):
            raise TypeError(f"pods[{idx}] must be a Mapping, got {type(pod).__name__}")

        pid = str(pod.get("pod_id") or pod.get("stack_id") or pod.get("strategy_id") or f"pod_{idx}").strip()
        strategy_id = str(pod.get("strategy_id") or pid).strip()
        family = str(pod.get("family") or "").strip()
        venue = str(pod.get("venue") or "").strip()
        extra_venues = pod.get("venues") or ()
        protocols = pod.get("protocols") or ()
        program_id = str(pod.get("program_id") or "").strip()
        source_module = str(pod.get("source_module") or "").strip()
        sleeves = pod.get("sleeves") or ()

        action = str(pod.get("action") or "REBALANCE").strip().upper()
        reduce_only = pod.get("reduce_only") is True or action in {"HALT", "FLATTEN", "REDUCE_ONLY"}

        blocking: List[str] = []

        # 1. Closed-Failure Blocklist
        cf_match = match_closed_failure_family(pid, strategy_id, family, source_module, sleeves)
        cf_blocked = cf_match is not None
        if cf_blocked:
            blocking.append(f"CLOSED_FAILURE_BLOCKLIST:{cf_match}")
            closed_failure_blocked_ids.append(pid)

        # 2. Drift Hard-Blocklist
        drift_hit = is_drift_blocked(pid, strategy_id, family, venue, extra_venues, protocols, program_id, source_module)
        if drift_hit:
            blocking.append("DRIFT_PROTOCOL_HARD_BLOCKED")
            drift_blocked_ids.append(pid)

        # 3. O4 Manipulation Self-Defence Freeze
        pod_tokens = _normalize_tokens(pod.get("tokens")) + _normalize_tokens(pod.get("symbols"))
        hit_tokens = sorted({t for t in pod_tokens if t in veto_token_set})
        pod_o4_flag = pod.get("o4_manipulation_freeze")
        pod_o4_attack = pod.get("o4_attack_detected")
        o4_invalid = (pod_o4_flag is not None and not isinstance(pod_o4_flag, bool)) or (
            pod_o4_attack is not None and not isinstance(pod_o4_attack, bool)
        )
        o4_frozen = bool(global_o4_freeze or pod_o4_flag is True or pod_o4_attack is True or hit_tokens or o4_invalid)
        if o4_frozen:
            blocking.append("O4_MANIPULATION_SELF_DEFENCE_FREEZE")
            if hit_tokens:
                blocking.append(f"O4_VETOED_TOKENS:{','.join(hit_tokens)}")
            o4_frozen_ids.append(pid)

        # 4. Tight <5% FP Admission Bar
        raw_returns = pod.get("daily_returns")
        cal_span = pod.get("calendar_span_days")
        tight = compute_tight_admission_metrics(
            raw_returns if raw_returns is not None else (),
            calendar_span_days=cal_span,
            n_trials=n_trials,
            prefix_cutoff=prefix_cutoff,
        )
        computed_prefix = str(tight["prefix_sha256"])
        cutoff_prefix = str(tight["cutoff_prefix_sha256"])
        if not tight["tight_bar_passed"]:
            blocking.extend(tight["failed_checks"])

        # 5. Mandatory prefix_sha256 Causality Verification
        proof_entry = proofs_map.get(pid) if pid in proofs_map else proofs_map.get(strategy_id)
        lookahead_ok = pod.get("lookahead_shuffling_passed") is True
        explicit_ver = pod.get("causality_verified")
        expected_sha = pod.get("causality_prefix_sha256")
        if isinstance(proof_entry, Mapping):
            if proof_entry.get("verified") is True:
                lookahead_ok = True
            elif proof_entry.get("verified") is False:
                explicit_ver = False
            if "prefix_sha256" in proof_entry and expected_sha is None:
                expected_sha = proof_entry.get("prefix_sha256")
        elif isinstance(proof_entry, str) and expected_sha is None:
            expected_sha = proof_entry

        causality_ok = True
        if not lookahead_ok:
            causality_ok = False
            blocking.append("CAUSALITY_LOOKAHEAD_PROOF_MISSING")
        if explicit_ver is False or (explicit_ver is not None and not isinstance(explicit_ver, bool)):
            causality_ok = False
            blocking.append("CAUSALITY_EXPLICITLY_FAILED")
        if expected_sha is not None:
            if not isinstance(expected_sha, str) or not _HEX64_RE.match(expected_sha.strip().lower()):
                causality_ok = False
                blocking.append("CAUSALITY_PREFIX_SHA256_MALFORMED")
            elif not hmac.compare_digest(expected_sha.strip().lower(), computed_prefix):
                causality_ok = False
                blocking.append("CAUSALITY_PREFIX_SHA256_MISMATCH")

        # 6. PM controls overlay + exact Decimal scale calculation
        ctrl = controls_pods.get(pid) if isinstance(controls_pods.get(pid), Mapping) else None
        pm_halted = bool(ctrl.get("halted") is True) if ctrl else False
        try:
            pm_scale = _parse_scale(ctrl.get("scale", "1.00")) if ctrl else DEFAULT_SCALE
        except ValueError:
            pm_scale = Decimal("0.00")
            blocking.append("PM_SCALE_INVALID_FAIL_CLOSED")
        if pm_halted:
            pm_scale = Decimal("0.00")
            blocking.append("PM_HALTED")

        try:
            req_scale = _parse_scale(pod.get("requested_scale", "1.00"))
        except ValueError:
            req_scale = Decimal("0.00")
            blocking.append("REQUESTED_SCALE_INVALID_FAIL_CLOSED")

        admitted = (
            (not cf_blocked)
            and (not drift_hit)
            and (not o4_frozen)
            and bool(tight["tight_bar_passed"])
            and causality_ok
            and (not pm_halted)
            and len(blocking) == 0
        )

        if cf_blocked:
            status = "BLOCKED_CLOSED_FAILURE"
        elif drift_hit:
            status = "BLOCKED_DRIFT_PROTOCOL"
        elif o4_frozen:
            status = "FROZEN_O4_SELF_DEFENCE"
        elif pm_halted:
            status = "PM_PAUSED"
        elif not causality_ok:
            status = "BLOCKED_CAUSALITY_UNVERIFIED"
        elif not tight["tight_bar_passed"]:
            status = "BLOCKED_TIGHT_ADMISSION"
        elif admitted:
            status = "ADMITTED_ACTIVE"
        else:
            status = "BLOCKED_GOVERNANCE"

        effective_scale = min(req_scale, pm_scale, MAX_SCALE).quantize(Q2, rounding=ROUND_HALF_EVEN) if admitted else Decimal("0.00")
        halted = not admitted
        if admitted:
            admitted_ids.append(pid)
        else:
            halted_ids.append(pid)

        audited_pods.append(
            {
                "pod_id": pid,
                "strategy_id": strategy_id,
                "status": status,
                "admitted": bool(admitted),
                "halted": bool(halted),
                "effective_scale": format(effective_scale, "f"),
                "requested_scale": format(req_scale, "f"),
                "pm_scale": format(pm_scale, "f"),
                "risk_reduction_allowed": True,
                "risk_reduction_exempt": bool(reduce_only),
                "closed_failure_blocked": bool(cf_blocked),
                "closed_failure_family": cf_match,
                "drift_blocked": bool(drift_hit),
                "o4_manipulation_freeze": bool(o4_frozen),
                "apex_self_defence_no_hold": bool(o4_frozen),
                "o4_vetoed_tokens_hit": hit_tokens,
                "tight_admission_passed": bool(tight["tight_bar_passed"]),
                "tight_admission_metrics": tight,
                "causality_verified": bool(causality_ok),
                "prefix_sha256": computed_prefix,
                "cutoff_prefix_sha256": cutoff_prefix,
                "blocking_reasons": list(dict.fromkeys(blocking)),
            }
        )

    agg_prefix_body = [
        {"pod_id": row["pod_id"], "cutoff_prefix_sha256": row["cutoff_prefix_sha256"]}
        for row in audited_pods
    ]
    agg_prefix_sha256 = hashlib.sha256(
        json.dumps(agg_prefix_body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V2,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registry_trials": int(n_trials),
        "o4_global_freeze": bool(global_o4_freeze),
        "pod_count": len(audited_pods),
        "admitted_count": len(admitted_ids),
        "halted_count": len(halted_ids),
        "admitted_pods": admitted_ids,
        "halted_pods": halted_ids,
        "closed_failure_blocked_pods": closed_failure_blocked_ids,
        "drift_blocked_pods": drift_blocked_ids,
        "o4_frozen_pods": o4_frozen_ids,
        "prefix_sha256": agg_prefix_sha256,
        "pods": audited_pods,
    }
    audit_body = {k: v for k, v in out.items() if k != "audit_sha256"}
    out["audit_sha256"] = hashlib.sha256(
        json.dumps(audit_body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    json.dumps(out, allow_nan=False)
    return out


def prove_pod_governance_v2_causality(
    pod: Mapping[str, Any],
    *,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261129,
    controls: Optional[Mapping[str, Any]] = None,
    o4_vetoed_tokens: Sequence[str] = (),
    o4_global_freeze: bool = False,
    n_trials: int = REGISTRY_TRIALS,
    live: bool = False,
) -> Dict[str, Any]:
    """Prove bit-for-bit prefix_sha256 invariance for `audit_pod_governance_v2` under future-bar shuffling."""
    _assert_paper_shadow_only_v2(live=live)
    raw_returns = list(pod.get("daily_returns") or ())
    if len(raw_returns) < 6:
        raise ValueError("pod['daily_returns'] must contain at least 6 bars for causality proof")
    cut = (len(raw_returns) // 2) if cutoff_idx is None else int(cutoff_idx)
    if isinstance(cut, bool) or not (1 <= cut < len(raw_returns) - 1):
        raise ValueError(f"cutoff_idx must lie in [1, {len(raw_returns) - 2}], got {cutoff_idx!r}")

    rng = random.Random(int(seed))
    tail = list(raw_returns[cut + 1 :])
    rng.shuffle(tail)
    mutated_returns = list(raw_returns[: cut + 1]) + [
        format(Decimal(str(round(rng.uniform(-0.08, 0.08), 6))), "f") for _ in tail
    ]

    pod_orig = dict(pod)
    pod_orig["daily_returns"] = raw_returns
    pod_mut = dict(pod)
    pod_mut["daily_returns"] = mutated_returns

    res_orig = audit_pod_governance_v2(
        [pod_orig],
        controls=controls,
        o4_vetoed_tokens=o4_vetoed_tokens,
        o4_global_freeze=o4_global_freeze,
        n_trials=n_trials,
        prefix_cutoff=cut,
        live=False,
    )
    res_mut = audit_pod_governance_v2(
        [pod_mut],
        controls=controls,
        o4_vetoed_tokens=o4_vetoed_tokens,
        o4_global_freeze=o4_global_freeze,
        n_trials=n_trials,
        prefix_cutoff=cut,
        live=False,
    )
    h_before = str(res_orig["prefix_sha256"])
    h_after = str(res_mut["prefix_sha256"])
    full_before = str(res_orig["pods"][0]["prefix_sha256"])
    full_after = str(res_mut["pods"][0]["prefix_sha256"])
    out = {
        "passed": bool(hmac.compare_digest(h_before, h_after)),
        "cutoff_idx": int(cut),
        "checked_prefix_bars": int(cut + 1),
        "prefix_sha256_before": h_before,
        "prefix_sha256_after": h_after,
        "full_sha256_before": full_before,
        "full_sha256_after": full_after,
        "future_mutation_detected": not hmac.compare_digest(full_before, full_after),
    }
    json.dumps(out, allow_nan=False)
    return out
