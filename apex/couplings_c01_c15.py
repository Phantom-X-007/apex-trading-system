"""All 15 Cross-Desk Couplings (C01–C15) — Strictly Gated on Solo Verdicts.

Pure offline / paper-shadow Lane A engine:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``PROHIBITS_PRICE_PUSHING = True``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, exact ``Decimal``.

Implements, gates, and causally verifies ALL 15 cross-desk couplings from
``docs/APEX_MASTER_STRATEGY.md`` §8 (C01–C08) & §14 (C09–C15):
  - ``C01``: ``Shield×Perps`` (``C01_SHIELD_X_PERPS``)
  - ``C02``: ``ROC×Carry`` (``C02_ROC_RESET_X_CARRY``)
  - ``C03``: ``Whale×ROC`` (``C03_WHALE_X_ROC_RESET``)
  - ``C04``: ``TWAP×Fade`` (``C04_TWAP_X_FADE_VETO``)
  - ``C05``: ``Weather×Energy`` (``C05_WEATHER_X_ENERGY_XYZ``)
  - ``C06``: ``Distress×Carry`` (``C06_DISTRESS_X_CARRY``)
  - ``C07``: ``Shield×M1×M3`` (``C07_SHIELD_M1_M3_CONFLUENCE``)
  - ``C08``: ``M2-Inverse`` (``C08_M2_INVERSE_FACTORY_BLACKLIST``)
  - ``C09``: ``Rate×Carry`` (``C09_RATE_X_CARRY``)
  - ``C10``: ``BoxSpike×All`` (``C10_BOX_STRESS_X_ALL``)
  - ``C11``: ``O2-Veto×Fade`` (``C11_O2_CASCADE_VETO_X_FADE``)
  - ``C12``: ``G2×M5`` (``C12_G2_X_M5_HIGH_CONVICTION_SHORT``)
  - ``C13``: ``S3×ROC`` (``C13_S3_X_ROC_RESET``)
  - ``C14``: ``O1×Meme`` (``C14_O1_X_MEME_COLLAPSE_LIQ``)
  - ``C15``: ``G1×S1`` (``C15_G1_X_S1_THERMAL_OVERNIGHT``)

Core Constitutional Rules
-------------------------
1. **Strict Solo-Verdict Gating (§8):** No coupling is graded or allowed to open a
   risk-increasing entry unless EVERY constituent solo component has a terminal solo
   verdict stamped at or before ``decision_ts_ms`` (zero lookahead from future verdicts).
2. **Risk Reductions Never Blocked:** Defensive vetoes, Shield exit overrides,
   factory blacklists, box-stress de-leveraging, and liquidation collapse exits
   (``C04``, ``C07`` exit, ``C08``, ``C10``, ``C11``, ``C14``) are ALWAYS surfaced
   even while trial grading awaits solo verdicts.
3. **Drift Protocol Hard-Blocked:** Any reference to Drift / Drift V2 in lending
   protocols, symbols, or venues fails closed immediately.
4. **Tamper-Evident Sealing & Causality:** Zero raw floats on the wire, constant-time
   ``content_sha256`` + ``snapshot_sha256`` verification, and multi-cut ``prefix_sha256``
   lookahead-shuffling proof covering both future market inputs AND future solo verdicts.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import hmac
import json
import random
import re
from typing import Any, Mapping, Sequence

from apex import master_couplings_engine as _eng
from apex.meme_desk.sniper_engine import w33_is_drift_reference

# ---------------------------------------------------------------------------
# Constitutional safety flags & constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.couplings_c01_c15.v1"

D = Decimal
ZERO = D("0")
ONE = D("1")
Q4 = D("0.0001")
MAX_EPOCH_MS: int = 253_402_300_799_999
SAMPLE_DECISION_TS_MS: int = _eng.SAMPLE_DECISION_TS_MS
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

TERMINAL_SOLO_STATUSES: frozenset[str] = frozenset({
    "PASS",
    "FAIL_NEGATIVE",
    "FAIL_DRAWDOWN",
    "FAIL_COST",
    "FAIL_SAMPLE",
    "MEASURED_SHADOW",
    "ACTIVE_DEFENSE",
})
NON_TERMINAL_SOLO_STATUSES: frozenset[str] = frozenset({
    "PENDING",
    "UNRUN",
    "INSUFFICIENT_DATA",
})
ALL_SOLO_STATUSES: frozenset[str] = TERMINAL_SOLO_STATUSES | NON_TERMINAL_SOLO_STATUSES


class CouplingsGateError(ValueError):
    """Fail-closed validation, Drift-block, or causality error in C01–C15."""


@dataclass(frozen=True)
class CouplingSpec:
    short_code: str
    coupling_id: str
    alias: str
    master_section: str
    required_solo_components: tuple[str, ...]
    defensive_role: bool
    summary: str


COUPLING_CATALOG: tuple[CouplingSpec, ...] = (
    CouplingSpec("C01", "C01_SHIELD_X_PERPS", "Shield×Perps", "§8.1", ("meme_shield", "hl_meme_perps"), False,
                 "Meme Shield concentration/rot score as short signal on newly listed HL meme perps"),
    CouplingSpec("C02", "C02_ROC_RESET_X_CARRY", "ROC×Carry", "§8.2", ("roc_reset", "carry"), False,
                 "V1 ROC-reset / MA200 trend filter gating carry long legs"),
    CouplingSpec("C03", "C03_WHALE_X_ROC_RESET", "Whale×ROC", "§8.3", ("wallet_book", "roc_reset"), False,
                 "Vetted whale wallet-book confluence gating ROC-reset trend entries"),
    CouplingSpec("C04", "C04_TWAP_X_FADE_VETO", "TWAP×Fade", "§8.4", ("twap_follow", "weekend_fade"), True,
                 "Hard veto blocking weekend fade against a working HL TWAP on the same market"),
    CouplingSpec("C05", "C05_WEATHER_X_ENERGY_XYZ", "Weather×Energy", "§8.5", ("weather_markets", "hl_xyz_energy"), False,
                 "Extreme-heat/cold ensemble anomalies feeding xyz energy builder perp drift"),
    CouplingSpec("C06", "C06_DISTRESS_X_CARRY", "Distress×Carry", "§8.6", ("depeg_redemption", "carry"), False,
                 "Verified depeg-with-redemption buy paired with extreme perp funding carry leg"),
    CouplingSpec("C07", "C07_SHIELD_M1_M3_CONFLUENCE", "Shield×M1×M3", "§8.7", ("meme_shield", "meme_m1", "meme_m3"), True,
                 "Same-slot M1 sniper + M3 smart-wallet confluence gets 2x size; Shield exit overrides everything"),
    CouplingSpec("C08", "C08_M2_INVERSE_FACTORY_BLACKLIST", "M2-Inverse", "§8.8", ("meme_m2", "meme_m1", "meme_m3", "meme_m4"), True,
                 "When M2 cannot beat factory dump, export factory signature as hard never-buy blacklist to M1/M3/M4"),
    CouplingSpec("C09", "C09_RATE_X_CARRY", "Rate×Carry", "§14.9", ("rate_r2", "carry"), False,
                 "European box-financed carry active only while carry - box_rate >= 2%/yr (American options refused)"),
    CouplingSpec("C10", "C10_BOX_STRESS_X_ALL", "BoxSpike×All", "§14.10", ("rate_r1_box", "portfolio_risk"), True,
                 "Box-spread stress spike (>= 100 bp over T-bill) cuts leverage across all sleeves"),
    CouplingSpec("C11", "C11_O2_CASCADE_VETO_X_FADE", "O2-Veto×Fade", "§14.11", ("liq_o2", "weekend_fade"), True,
                 "Hard veto blocking weekend fade against a move running into dense HL liquidation clusters (C244)"),
    CouplingSpec("C12", "C12_G2_X_M5_HIGH_CONVICTION_SHORT", "G2×M5", "§14.12", ("ground_truth_g2", "meme_m5"), False,
                 "On-chain rot + team/VC wallets moving to CEX gives high-conviction meme/alt perp short"),
    CouplingSpec("C13", "C13_S3_X_ROC_RESET", "S3×ROC", "§14.13", ("session_s3", "roc_reset"), False,
                 "Enter ROC-reset trend trades only in crypto sessions with positive measured drift"),
    CouplingSpec("C14", "C14_O1_X_MEME_COLLAPSE_LIQ", "O1×Meme", "§14.14", ("liq_o1", "meme_desk"), True,
                 "Memecoin collapses feed Meme Desk exit + O1 lending liquidation watch simultaneously"),
    CouplingSpec("C15", "C15_G1_X_S1_THERMAL_OVERNIGHT", "G1×S1", "§14.15", ("ground_truth_g1", "session_s1"), False,
                 "Point-in-time AI roof thermal gap entered specifically in the S1 overnight session"),
)

ALL_SHORT_CODES: tuple[str, ...] = tuple(s.short_code for s in COUPLING_CATALOG)
ALL_COUPLING_IDS: tuple[str, ...] = tuple(s.coupling_id for s in COUPLING_CATALOG)
SPEC_BY_ID: Mapping[str, CouplingSpec] = {s.coupling_id: s for s in COUPLING_CATALOG}
SPEC_BY_SHORT: Mapping[str, CouplingSpec] = {s.short_code: s for s in COUPLING_CATALOG}
ALL_REQUIRED_SOLO_COMPONENTS: tuple[str, ...] = tuple(
    sorted({comp for spec in COUPLING_CATALOG for comp in spec.required_solo_components})
)


# ---------------------------------------------------------------------------
# Strict helpers (zero raw floats, Drift hard-blocked)
# ---------------------------------------------------------------------------
def _wire(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise CouplingsGateError("non-finite Decimal on couplings wire")
        with localcontext(_CTX):
            if obj == ZERO:
                return "0"
            text = format(obj.normalize(), "f")
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            return "0" if text in ("", "-0") else text
    if obj is None or type(obj) in (bool, int, str):
        return obj
    if isinstance(obj, float):
        raise CouplingsGateError("raw float forbidden on couplings wire")
    if isinstance(obj, Mapping):
        return {str(k): _wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_wire(item) for item in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _wire(asdict(obj))
    raise CouplingsGateError(f"unsupported wire type: {type(obj).__name__}")


def _sha256_wire(obj: Any) -> str:
    raw = json.dumps(_wire(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _reject_drift(obj: Any, path: str = "root") -> None:
    if isinstance(obj, str):
        if w33_is_drift_reference(obj):
            raise CouplingsGateError(f"DRIFT_PROTOCOL_HARD_BLOCKED at {path}: {obj!r}")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _reject_drift(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _reject_drift(v, f"{path}[{i}]")
    elif hasattr(obj, "__dataclass_fields__"):
        for f_name in obj.__dataclass_fields__:
            _reject_drift(getattr(obj, f_name), f"{path}.{f_name}")


def _resolve_coupling_spec(key: str) -> CouplingSpec:
    k = str(key).strip()
    if k in SPEC_BY_ID:
        return SPEC_BY_ID[k]
    ku = k.upper()
    if ku in SPEC_BY_SHORT:
        return SPEC_BY_SHORT[ku]
    raise CouplingsGateError(f"unknown coupling identifier: {key!r}")


# ---------------------------------------------------------------------------
# Solo-Verdict Registry (Strict §8 Prerequisite Gate)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SoloVerdict:
    """Point-in-time solo verdict for one constituent desk or module."""

    component_id: str
    status: str  # TERMINAL_SOLO_STATUSES or NON_TERMINAL_SOLO_STATUSES
    decided_at_ms: int
    evidence_sha256: str
    net_sharpe: Decimal | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.component_id, str) or not self.component_id.strip():
            raise CouplingsGateError("component_id must be a non-empty string")
        _reject_drift(self.component_id, "SoloVerdict.component_id")
        st = str(self.status).strip().upper()
        if st not in ALL_SOLO_STATUSES:
            raise CouplingsGateError(f"invalid solo verdict status: {self.status!r}")
        if type(self.decided_at_ms) is not int or not 0 <= self.decided_at_ms <= MAX_EPOCH_MS:
            raise CouplingsGateError("decided_at_ms must be a valid epoch ms int")
        if not isinstance(self.evidence_sha256, str) or not _HEX64_RE.match(self.evidence_sha256.strip()):
            raise CouplingsGateError("evidence_sha256 must be a 64-hex SHA-256 string")
        if self.net_sharpe is not None:
            if isinstance(self.net_sharpe, (bool, float)) or not isinstance(self.net_sharpe, Decimal) or not self.net_sharpe.is_finite():
                raise CouplingsGateError("net_sharpe must be a finite Decimal or None")

    @property
    def is_terminal(self) -> bool:
        return self.status.strip().upper() in TERMINAL_SOLO_STATUSES


class SoloVerdictRegistry:
    """Point-in-time registry of solo verdicts governing C01–C15 activation (§8)."""

    def __init__(self, verdicts: Sequence[SoloVerdict] = ()) -> None:
        self._history: dict[str, list[SoloVerdict]] = {}
        for v in verdicts:
            self.record(v)

    def record(self, verdict: SoloVerdict) -> None:
        if not isinstance(verdict, SoloVerdict):
            raise CouplingsGateError("expected SoloVerdict")
        bucket = self._history.setdefault(verdict.component_id, [])
        bucket.append(verdict)
        bucket.sort(key=lambda item: (item.decided_at_ms, item.evidence_sha256))

    def verdict_at(self, component_id: str, decision_ts_ms: int, *, reject_future: bool = False) -> SoloVerdict | None:
        """Return latest solo verdict for ``component_id`` decided at or before ``decision_ts_ms``."""
        if type(decision_ts_ms) is not int or decision_ts_ms < 0:
            raise CouplingsGateError("decision_ts_ms must be a non-negative int")
        entries = self._history.get(component_id, ())
        if reject_future and any(v.decided_at_ms > decision_ts_ms for v in entries):
            raise CouplingsGateError(f"future solo verdict lookahead rejected for {component_id}")
        causal = [v for v in entries if v.decided_at_ms <= decision_ts_ms]
        return causal[-1] if causal else None

    def check_coupling_prerequisites(
        self, spec: CouplingSpec, decision_ts_ms: int, *, reject_future: bool = False
    ) -> dict[str, Any]:
        missing: list[str] = []
        non_terminal: list[str] = []
        resolved: dict[str, dict[str, Any]] = {}
        for comp in spec.required_solo_components:
            v = self.verdict_at(comp, decision_ts_ms, reject_future=reject_future)
            if v is None:
                missing.append(comp)
            elif not v.is_terminal:
                non_terminal.append(comp)
                resolved[comp] = {
                    "status": v.status.upper(),
                    "decided_at_ms": v.decided_at_ms,
                    "evidence_sha256": v.evidence_sha256,
                    "terminal": False,
                }
            else:
                resolved[comp] = {
                    "status": v.status.upper(),
                    "decided_at_ms": v.decided_at_ms,
                    "evidence_sha256": v.evidence_sha256,
                    "net_sharpe": None if v.net_sharpe is None else _wire(v.net_sharpe),
                    "terminal": True,
                }
        gate_passed = not missing and not non_terminal
        return {
            "solo_gate_passed": gate_passed,
            "missing_solo_verdicts": missing,
            "non_terminal_solo_verdicts": non_terminal,
            "resolved_verdicts": resolved,
        }


def build_complete_solo_verdict_registry(decided_at_ms: int = SAMPLE_DECISION_TS_MS - 3_600_000) -> SoloVerdictRegistry:
    """Build a deterministic registry containing terminal solo verdicts for all C01–C15 constituent desks."""
    reg = SoloVerdictRegistry()
    for comp in ALL_REQUIRED_SOLO_COMPONENTS:
        ev_hash = hashlib.sha256(f"solo-verdict:{comp}:{decided_at_ms}".encode("utf-8")).hexdigest()
        status = "ACTIVE_DEFENSE" if comp in {"meme_shield", "portfolio_risk"} else "MEASURED_SHADOW"
        reg.record(
            SoloVerdict(
                component_id=comp,
                status=status,
                decided_at_ms=decided_at_ms,
                evidence_sha256=ev_hash,
                net_sharpe=D("0.85") if status == "MEASURED_SHADOW" else None,
                notes="offline solo shadow verdict recorded prior to coupling trial",
            )
        )
    return reg


# ---------------------------------------------------------------------------
# Gated C01–C15 Evaluator (Solo-Verdict Gate + Unblocked Risk Reductions)
# ---------------------------------------------------------------------------
def evaluate_all_couplings_c01_c15(
    inputs: Mapping[str, Any],
    solo_registry: SoloVerdictRegistry,
    *,
    decision_ts_ms: int,
    reject_future_verdicts: bool = False,
) -> dict[str, Any]:
    """Evaluate any subset or all 15 couplings C01–C15 strictly gated on solo verdicts.

    * Accepts either short codes (``"C01".."C15"``) or full IDs
      (``"C01_SHIELD_X_PERPS".."C15_G1_X_S1_THERMAL_OVERNIGHT"``).
    * Refuses any Drift protocol reference fail-closed.
    * Suppresses risk-increasing alpha actions whenever any constituent solo verdict is
      missing or non-terminal, while ALWAYS surfacing defensive vetoes, exits, blacklists,
      and C10 box-stress de-leveraging (risk reductions are never blocked).
    """
    if type(decision_ts_ms) is not int or not 0 <= decision_ts_ms <= MAX_EPOCH_MS:
        raise CouplingsGateError("decision_ts_ms must be a valid epoch ms int")
    if not isinstance(inputs, Mapping):
        raise CouplingsGateError("inputs must be a mapping")
    if not isinstance(solo_registry, SoloVerdictRegistry):
        raise CouplingsGateError("solo_registry must be a SoloVerdictRegistry")

    canonical_inputs: dict[str, Any] = {}
    for raw_key, val in inputs.items():
        spec = _resolve_coupling_spec(raw_key)
        if spec.coupling_id in canonical_inputs:
            raise CouplingsGateError(f"duplicate coupling entry for {spec.coupling_id}")
        _reject_drift(val, path=spec.coupling_id)
        canonical_inputs[spec.coupling_id] = val

    try:
        raw_bundle = _eng.evaluate_all_couplings(canonical_inputs, decision_ts_ms=decision_ts_ms)
    except _eng.CouplingValidationError as exc:
        raise CouplingsGateError(f"{exc.code}: {exc}") from exc

    raw_decisions: Mapping[str, Mapping[str, Any]] = raw_bundle["decisions"]
    gated_decisions: dict[str, dict[str, Any]] = {}
    graded_ids: list[str] = []
    blocked_solo_ids: list[str] = []
    active_vetoes: list[str] = []
    active_exits: list[str] = []
    blacklisted_mints: list[str] = []
    risk_reductions: list[str] = []

    for spec in COUPLING_CATALOG:
        cid = spec.coupling_id
        if cid not in raw_decisions:
            continue
        raw = dict(raw_decisions[cid])
        prereq = solo_registry.check_coupling_prerequisites(
            spec, decision_ts_ms, reject_future=reject_future_verdicts
        )
        solo_ok = prereq["solo_gate_passed"]
        is_defensive_fire = bool(
            raw.get("veto")
            or raw.get("risk_reduction")
            or raw.get("direction") in ("EXIT", "BLACKLIST")
        )

        if solo_ok:
            graded_ids.append(cid)
            gate_status = "GRADED_AFTER_SOLO_VERDICTS"
            allowed_entry = bool(raw.get("active") and not raw.get("veto") and raw.get("direction") not in ("NONE", "FLAT", "EXIT", "BLACKLIST"))
            effective_mult = str(raw.get("effective_size_multiplier", "0"))
            action = "ENTER_COUPLED_SHADOW" if allowed_entry else ("DEFENSIVE_RISK_REDUCTION" if is_defensive_fire else "NO_SIGNAL")
        else:
            blocked_solo_ids.append(cid)
            gate_status = "BLOCKED_AWAITING_SOLO_VERDICTS"
            allowed_entry = False
            # Defensive risk reductions (vetoes, Shield exits, blacklists, C10 deleveraging) are NEVER blocked!
            if is_defensive_fire:
                effective_mult = str(raw.get("effective_size_multiplier", "0"))
                action = "DEFENSIVE_RISK_REDUCTION_UNBLOCKED"
            else:
                effective_mult = "0"
                action = "BLOCKED_AWAITING_SOLO_VERDICTS"

        if raw.get("veto"):
            active_vetoes.append(cid)
        if raw.get("direction") == "EXIT":
            active_exits.append(cid)
        if raw.get("direction") == "BLACKLIST":
            blacklisted_mints.append(str(raw.get("symbol", "")))
        if raw.get("risk_reduction") or is_defensive_fire:
            risk_reductions.append(cid)

        gated_decisions[cid] = _wire({
            "short_code": spec.short_code,
            "coupling_id": cid,
            "alias": spec.alias,
            "master_section": spec.master_section,
            "graded": solo_ok,
            "gate_status": gate_status,
            "allowed_entry": allowed_entry,
            "action": action,
            "risk_reduction_veto_active": is_defensive_fire,
            "effective_size_multiplier": effective_mult,
            "solo_prerequisites": prereq,
            "engine_decision": raw,
        })

    contents = _wire({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "decision_ts_ms": decision_ts_ms,
        "total_registered_couplings": len(COUPLING_CATALOG),
        "evaluated_count": len(gated_decisions),
        "graded_count": len(graded_ids),
        "blocked_awaiting_solo_count": len(blocked_solo_ids),
        "graded_couplings": graded_ids,
        "blocked_awaiting_solo_couplings": blocked_solo_ids,
        "box_stress_multiplier": raw_bundle["box_stress_multiplier"],
        "active_vetoes": active_vetoes,
        "active_exits": active_exits,
        "blacklisted_mints": sorted(set(x for x in blacklisted_mints if x)),
        "risk_reductions": risk_reductions,
        "decisions": gated_decisions,
    })
    content_sha = _sha256_wire(contents)
    envelope = {**contents, "content_sha256": content_sha}
    return {**envelope, "snapshot_sha256": _sha256_wire(envelope)}


def verify_couplings_c01_c15_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify canonical ``content_sha256`` and ``snapshot_sha256`` in constant time."""
    try:
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("prohibits_price_pushing") is not True
            or doc.get("total_registered_couplings") != 15
        ):
            return False
        cont_sha = doc.get("content_sha256")
        snap_sha = doc.get("snapshot_sha256")
        if not (isinstance(cont_sha, str) and len(cont_sha) == 64 and isinstance(snap_sha, str) and len(snap_sha) == 64):
            return False
        envelope = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        contents = {k: v for k, v in envelope.items() if k != "content_sha256"}
        if _wire(envelope) != envelope:
            return False
        return (
            hmac.compare_digest(_sha256_wire(contents), cont_sha)
            and hmac.compare_digest(_sha256_wire(envelope), snap_sha)
        )
    except Exception:
        return False


def build_offline_sample_inputs(decision_ts_ms: int = SAMPLE_DECISION_TS_MS) -> dict[str, Any]:
    """Return deterministic, Drift-free inputs covering ALL 15 cross-desk couplings C01–C15."""
    sample = _eng.build_offline_sample_inputs(decision_ts_ms)
    # Ensure C14 lending protocols are strictly Drift-free (kamino, marginfi)
    assert not any(w33_is_drift_reference(p) for p in sample["C14_O1_X_MEME_COLLAPSE_LIQ"].listed_on_lending_protocols)
    return sample


def prove_c01_c15_causality(
    *,
    base_ts_ms: int = SAMPLE_DECISION_TS_MS,
    frame_count: int = 4,
    cutoff_index: int = 2,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` invariance across ALL 15 couplings C01–C15
    when BOTH future market telemetry AND future solo verdicts are mutated/shuffled,
    plus verify a leaky hindsight negative control IS caught."""
    if frame_count < 2 or not 1 <= cutoff_index < frame_count:
        raise CouplingsGateError("invalid frame_count or cutoff_index")
    times = [base_ts_ms + i * 60_000 for i in range(frame_count)]
    cutoff_ts = times[cutoff_index - 1]
    base_frames = [(t, build_offline_sample_inputs(t)) for t in times]

    # Registry with terminal verdicts prior to frame 0, plus a delayed verdict arriving AFTER cutoff
    base_reg = build_complete_solo_verdict_registry(base_ts_ms - 3_600_000)

    def _run_timeline(frames_seq, reg: SoloVerdictRegistry) -> tuple[str, str]:
        snaps = [evaluate_all_couplings_c01_c15(inp, reg, decision_ts_ms=t) for t, inp in frames_seq]
        return _sha256_wire(snaps[:cutoff_index]), _sha256_wire(snaps[cutoff_index:])

    orig_prefix, orig_suffix = _run_timeline(base_frames, base_reg)
    trunc_prefix = _sha256_wire([
        evaluate_all_couplings_c01_c15(inp, base_reg, decision_ts_ms=t)
        for t, inp in base_frames[:cutoff_index]
    ])

    # Mutate future suffix: extreme C10 crisis shock + add future PENDING solo verdict strictly after cutoff!
    mut_reg = build_complete_solo_verdict_registry(base_ts_ms - 3_600_000)
    mut_reg.record(
        SoloVerdict(
            component_id="roc_reset",
            status="PENDING",
            decided_at_ms=cutoff_ts + 30_000,
            evidence_sha256=hashlib.sha256(b"future-pending-override").hexdigest(),
        )
    )
    rng = random.Random(seed)
    suffix_order = list(range(len(base_frames[cutoff_index:])))
    rng.shuffle(suffix_order)
    mut_suffix = []
    for k, (t, _) in enumerate(base_frames[cutoff_index:]):
        src_payload = base_frames[cutoff_index + suffix_order[k]][1]
        adj: dict[str, Any] = {}
        for cid, item in src_payload.items():
            if cid == "C15_G1_X_S1_THERMAL_OVERNIGHT" and isinstance(item, _eng.G1S1ThermalOvernightInput):
                adj[cid] = _eng.G1S1ThermalOvernightInput(
                    symbol=item.symbol,
                    obs_ts_ms=t - 60_000,
                    publication_ts_ms=t - 30_000,
                    earnings_ts_ms=t + 86_400_000,
                    claimed_utilization_pct=item.claimed_utilization_pct,
                    observed_thermal_utilization_pct=item.observed_thermal_utilization_pct,
                    is_overnight_session=item.is_overnight_session,
                    overnight_funding_drag_bp=item.overnight_funding_drag_bp,
                    min_thermal_gap_pct=item.min_thermal_gap_pct,
                    max_funding_drag_bp=item.max_funding_drag_bp,
                    venue=item.venue,
                )
            elif hasattr(item, "obs_ts_ms"):
                fields = {f: getattr(item, f) for f in item.__dataclass_fields__}
                fields["obs_ts_ms"] = t - 1_000
                adj[cid] = type(item)(**fields)
            else:
                adj[cid] = item
        adj["C10_BOX_STRESS_X_ALL"] = _eng.BoxStressAllInput(
            obs_ts_ms=t - 1_000,
            box_rate_ann_pct=D("7.10") + D(k) * D("0.15"),
            tbill_rate_ann_pct=D("4.50"),
        )
        mut_suffix.append((t, adj))
    mut_frames = [*base_frames[:cutoff_index], *mut_suffix]
    mut_prefix, mut_suffix_sha = _run_timeline(mut_frames, mut_reg)

    # Leaky negative control: peek at the future C10 crisis box rate during the prefix -> MUST diverge
    leaky_prefix_snaps = []
    future_box = mut_frames[-1][1]["C10_BOX_STRESS_X_ALL"]
    for t, inp in base_frames[:cutoff_index]:
        leaked_inp = dict(inp)
        leaked_inp["C10_BOX_STRESS_X_ALL"] = _eng.BoxStressAllInput(
            obs_ts_ms=t - 1_000,
            box_rate_ann_pct=future_box.box_rate_ann_pct,
            tbill_rate_ann_pct=future_box.tbill_rate_ann_pct,
        )
        leaky_prefix_snaps.append(evaluate_all_couplings_c01_c15(leaked_inp, base_reg, decision_ts_ms=t))
    leaky_prefix_sha = _sha256_wire(leaky_prefix_snaps)

    causal_ok = hmac.compare_digest(orig_prefix, trunc_prefix) and hmac.compare_digest(orig_prefix, mut_prefix)
    negative_control_caught = not hmac.compare_digest(orig_prefix, leaky_prefix_sha)
    suffix_changed = not hmac.compare_digest(orig_suffix, mut_suffix_sha)

    return {
        "passed": causal_ok and negative_control_caught and suffix_changed,
        "causal_prefix_equal": causal_ok,
        "negative_control_caught": negative_control_caught,
        "suffix_perturbed": suffix_changed,
        "cutoff_index": cutoff_index,
        "cutoff_ts_ms": cutoff_ts,
        "prefix_sha256": orig_prefix,
        "truncated_prefix_sha256": trunc_prefix,
        "perturbed_prefix_sha256": mut_prefix,
        "leaky_control_prefix_sha256": leaky_prefix_sha,
    }


def build_couplings_c01_c15_snapshot(
    *,
    decision_ts_ms: int = SAMPLE_DECISION_TS_MS,
    solo_registry: SoloVerdictRegistry | None = None,
) -> dict[str, Any]:
    """Build deterministic sealed snapshot across all 15 couplings C01–C15."""
    reg = build_complete_solo_verdict_registry(decision_ts_ms - 3_600_000) if solo_registry is None else solo_registry
    inputs = build_offline_sample_inputs(decision_ts_ms)
    return evaluate_all_couplings_c01_c15(inputs, reg, decision_ts_ms=decision_ts_ms)


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "PROHIBITS_PRICE_PUSHING",
    "SCHEMA",
    "SAMPLE_DECISION_TS_MS",
    "TERMINAL_SOLO_STATUSES",
    "NON_TERMINAL_SOLO_STATUSES",
    "ALL_SOLO_STATUSES",
    "COUPLING_CATALOG",
    "ALL_SHORT_CODES",
    "ALL_COUPLING_IDS",
    "SPEC_BY_ID",
    "SPEC_BY_SHORT",
    "ALL_REQUIRED_SOLO_COMPONENTS",
    "CouplingsGateError",
    "CouplingSpec",
    "SoloVerdict",
    "SoloVerdictRegistry",
    "build_complete_solo_verdict_registry",
    "build_offline_sample_inputs",
    "evaluate_all_couplings_c01_c15",
    "verify_couplings_c01_c15_snapshot",
    "prove_c01_c15_causality",
    "build_couplings_c01_c15_snapshot",
]
