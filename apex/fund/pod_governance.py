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
import json
import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from apex import fsutil

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
SCHEMA_VERSION = "APEX_POD_GOVERNANCE_V1"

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
