"""Complete Detective File (H1–H16) — Strictly Legal Trading-Side of Hard Line 1.

Pure offline / paper-shadow Lane A engine:
``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``HARD_LINE_1_CLEAN = True``.
Zero ``apex.live`` imports, zero network I/O, zero key/signing imports, exact ``Decimal``.

Implements and unifies all 16 structural-gap & behavioral-loop trials from
``docs/APEX_MASTER_STRATEGY.md`` §14B:
  - **Trade against fakers:**
      - ``H1`` Wash-volume radar (Gotbit / circular A->B->A / shared funder /
        flat-holder-count-rising-volume / round-size repeats -> short perp + blacklist)
      - ``H2`` Bundler remaining-balance exit tracker (short ahead of cluster exit + unblocked cover)
      - ``H3`` Real two-sided post-only MM quote/inventory engine (genuine risk, zero wash self-match)
  - **Own the venue:**
      - ``H4`` HIP-3 own-venue staking/fee & launchpad creator-fee economics model
  - **Funding & settlement loops:**
      - ``H5`` Settlement-hour drift (CEX 4h/8h clock vs HL hourly average)
      - ``H6`` Schedule-mismatch carry (dynamic interval switching & 4-leg net APR)
      - ``H7`` Funding-cap dislocation convergence (HL 0.5%/h cap release)
      - ``H8`` First-hours new-listing extreme funding carry (hedged)
  - **Unified Flow Calendar (``H9–H13``):**
      - ``H9`` TGE / airdrop / points-program dumps
      - ``H10`` CEX spot delisting forced-selling vs HL perp (distinct from HL_EDGE §140)
      - ``H11`` Announced crypto index / ETF & HL ``xyz:`` equity index rebalances
      - ``H12`` Deribit Friday 08:00 UTC options-expiry OI strike pins
      - ``H13`` Korea / Upbit KRW premium sentiment, prefunded kimchi arb & listing pop (-> M8)
  - **Speed holes:**
      - ``H14`` Jito post-swap backrun arbitrage (strictly ``is_backrun_only=True``)
      - ``H15`` Cross-chain bridge congestion gap (both legs holdable)
      - ``H16`` Slow prediction-market public-source speed arb (strictly ``PUBLIC_OFFICIAL``)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import hmac
import json
import random
from typing import Any, Mapping, Sequence

from apex import detective_file_h1_h16_engine as _core
from apex import meme_shield as _shield
from apex import real_mm_and_speed_holes as _speed
from apex.meme_desk.sniper_engine import w33_is_drift_reference

# ---------------------------------------------------------------------------
# Constitutional safety & Hard Line 1 boundaries
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
HARD_LINE_1_CLEAN: bool = True
PROHIBITS_WASH_BUNDLING_AND_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.detective_h1_h16.v1"

D = Decimal
ZERO = D("0")
ONE = D("1")
BPS = D("10000")
HOUR_MS: int = 3_600_000
DAY_MS: int = 24 * HOUR_MS
SAMPLE_NOW_MS: int = 1_722_585_600_000  # Friday 2024-08-02T08:00:00Z (Deribit expiry anchor)
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)

FAMILIES: Mapping[str, tuple[str, ...]] = _core.FAMILIES
ALL_HOLES: tuple[str, ...] = _core.HOLES
FLOW_CALENDAR_HOLES: tuple[str, ...] = ("H9", "H10", "H11", "H12", "H13")

FORBIDDEN_HARD_LINE_1_ACTIONS: frozenset[str] = frozenset({
    "WASH_TRADE",
    "SELF_MATCH_VOLUME",
    "HIDDEN_BUNDLED_LAUNCH",
    "COORDINATED_DUMP",
    "ORACLE_PRICE_PUSH",
    "FRONTRUN_SANDWICH",
    "NON_PUBLIC_LEAK_TRADE",
})

RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({
    "HALT",
    "FLATTEN",
    "REDUCE_ONLY",
    "COVER_INTO_DUMP",
    "PULL_BOTH",
})

HOLE_DESCRIPTIONS: Mapping[str, str] = {
    "H1": "Wash-volume radar (Gotbit/circular A->B->A/flat-holder-count -> short perp + blacklist)",
    "H2": "Bundler remaining-balance exit tracker (short ahead of cluster exit + unblocked cover)",
    "H3": "Real two-sided post-only MM quote & inventory engine (zero self-match, three-plane isolated)",
    "H4": "HIP-3 own-venue staking/fee economics & launchpad creator-fee model",
    "H5": "Settlement-hour drift (CEX 4h/8h settlement clock vs HL hourly average)",
    "H6": "Schedule-mismatch carry (cross-venue funding schedule & interval-switch capture)",
    "H7": "Funding-cap dislocation convergence (trade convergence on cap release)",
    "H8": "New-listing first-hours extreme funding carry (hedged on spot or secondary venue)",
    "H9": "Flow Calendar: TGE / airdrop / points-program dumps",
    "H10": "Flow Calendar: CEX spot delisting forced-sell vs HL perp (separate from HL_EDGE §140)",
    "H11": "Flow Calendar: Announced crypto index/ETF & HL xyz equity index rebalances",
    "H12": "Flow Calendar: Deribit Friday 08:00 UTC options-expiry OI strike pins",
    "H13": "Flow Calendar: Korea / Upbit KRW premium sentiment, kimchi arb & listing pop (-> M8)",
    "H14": "Speed Hole: Jito post-swap backrun arbitrage (strictly backrun-only, zero frontrun)",
    "H15": "Speed Hole: Cross-chain bridge congestion gap (both legs holdable)",
    "H16": "Speed Hole: Slow prediction-market public-source speed arb (strictly PUBLIC_OFFICIAL)",
}


class DetectiveFileError(ValueError):
    """Fail-closed validation, causality, or Hard Line 1 refusal in Detective File H1–H16."""


# ---------------------------------------------------------------------------
# Strict helpers (zero raw floats, Drift hard-blocked, Hard Line 1 guard)
# ---------------------------------------------------------------------------
def _wire(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise DetectiveFileError("non-finite Decimal on Detective File wire")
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
        raise DetectiveFileError("raw float forbidden on Detective File wire")
    if isinstance(obj, Mapping):
        return {str(k): _wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_wire(item) for item in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _wire(asdict(obj))
    raise DetectiveFileError(f"unsupported wire type: {type(obj).__name__}")


def _sha256_wire(obj: Any) -> str:
    raw = json.dumps(_wire(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _reject_drift_tree(obj: Any, path: str = "root") -> None:
    if isinstance(obj, str):
        if w33_is_drift_reference(obj):
            raise DetectiveFileError(f"DRIFT_PROTOCOL_HARD_BLOCKED at {path}: {obj!r}")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _reject_drift_tree(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _reject_drift_tree(v, f"{path}[{i}]")
    elif hasattr(obj, "__dataclass_fields__"):
        for f_name in obj.__dataclass_fields__:
            _reject_drift_tree(getattr(obj, f_name), f"{path}.{f_name}")


def enforce_hard_line_1_intent(intent_kind: str) -> None:
    """Fail closed immediately on any creator-side deception, wash, bundling, or price-pushing intent."""
    norm = str(intent_kind).strip().upper()
    if norm in FORBIDDEN_HARD_LINE_1_ACTIONS:
        raise DetectiveFileError(f"HARD_LINE_1_VIOLATION_REFUSED: forbidden action {norm!r}")


# ---------------------------------------------------------------------------
# Individual H1–H16 Evaluators (strictly causal, exact Decimal, zero stubs)
# ---------------------------------------------------------------------------
def evaluate_hole(
    hole: str,
    inputs: Mapping[str, Any],
    *,
    now_ms: int,
    reduce_only: bool = False,
    action_override: str | None = None,
) -> dict[str, Any]:
    """Evaluate any Detective File hole H1–H16 cleanly with Drift block & risk-reduction immunity."""
    if type(reduce_only) is not bool:
        raise DetectiveFileError("reduce_only must be a strict bool")
    h = str(hole).strip().upper()
    if h not in ALL_HOLES:
        raise DetectiveFileError(f"unknown Detective File hole: {hole!r}")
    act_ov = (action_override or "").strip().upper()
    if act_ov:
        enforce_hard_line_1_intent(act_ov)
    if reduce_only or act_ov in RISK_REDUCTION_ACTIONS:
        body = _wire({
            "schema": SCHEMA,
            "hole": h,
            "now_ms": now_ms,
            "action": act_ov if act_ov in RISK_REDUCTION_ACTIONS else "REDUCE_ONLY",
            "risk_reduction_immune": True,
            "direction": 0,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "hard_line_1_clean": HARD_LINE_1_CLEAN,
        })
        return {**body, "snapshot_sha256": _sha256_wire(body)}

    _reject_drift_tree(inputs, path=h)
    try:
        core_res = _core.evaluate_signal(h, inputs, now_ms=now_ms)
    except ValueError as exc:
        raise DetectiveFileError(f"{h} evaluation refused: {exc}") from exc

    body = _wire({
        "schema": SCHEMA,
        "hole": h,
        "family": next(fam for fam, members in FAMILIES.items() if h in members),
        "now_ms": now_ms,
        "risk_reduction_immune": bool(core_res.get("signal") == "COVER_INTO_DUMP" or core_res.get("guard_action") == "PULL_BOTH"),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "hard_line_1_clean": HARD_LINE_1_CLEAN,
        "result": core_res,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


def evaluate_h1_raw_wash_window(
    decision: _shield.Stamp,
    previous: _shield.WashWindow,
    current: _shield.WashWindow,
    funding: tuple[_shield.FundingLink, ...] = (),
    status: _shield.WashStatus | None = None,
    *,
    perp_listed: bool = False,
) -> dict[str, Any]:
    """Raw trade/transfer window forensic H1 wash-volume radar (A->B->A, Gotbit, flat holders)."""
    report = _shield.score_wash_volume(decision, previous, current, funding, status, perp_listed=perp_listed)
    action = (
        "SHORT_PERP_AND_BLACKLIST"
        if report.short_signal
        else ("BLACKLIST_ONLY" if report.blacklist else "CLEAN")
    )
    body = _wire({
        "schema": SCHEMA,
        "hole": "H1",
        "mode": "raw_trade_transfer_window",
        "decision_slot": report.decision.slot,
        "decision_ms": report.decision.ms,
        "flags": list(report.flags),
        "volume_per_trader": report.volume_per_trader,
        "blacklist": report.blacklist,
        "short_signal": report.short_signal,
        "action": action,
        "report_sha256": report.snapshot_sha256,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    })
    return {**body, "snapshot_sha256": _sha256_wire(body)}


# Named convenience evaluators for every hole H1–H16
def evaluate_h1_wash_radar(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H1", inputs, now_ms=now_ms)


def evaluate_h2_bundler_exit(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H2", inputs, now_ms=now_ms)


def evaluate_h3_real_mm(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H3", inputs, now_ms=now_ms)


def evaluate_h4_hip3_venue_economics(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H4", inputs, now_ms=now_ms)


def evaluate_h5_settlement_drift(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H5", inputs, now_ms=now_ms)


def evaluate_h6_schedule_mismatch_carry(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H6", inputs, now_ms=now_ms)


def evaluate_h7_funding_cap_convergence(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H7", inputs, now_ms=now_ms)


def evaluate_h8_new_listing_carry(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H8", inputs, now_ms=now_ms)


def evaluate_h9_tge_airdrop_dump(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H9", inputs, now_ms=now_ms)


def evaluate_h10_spot_delisting(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H10", inputs, now_ms=now_ms)


def evaluate_h11_index_rebalance(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H11", inputs, now_ms=now_ms)


def evaluate_h12_deribit_expiry_pin(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H12", inputs, now_ms=now_ms)


def evaluate_h13_korea_upbit_premium(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H13", inputs, now_ms=now_ms)


def evaluate_h14_jito_backrun(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H14", inputs, now_ms=now_ms)


def evaluate_h15_cross_chain_gap(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H15", inputs, now_ms=now_ms)


def evaluate_h16_slow_prediction_market(inputs: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    return evaluate_hole("H16", inputs, now_ms=now_ms)


# ---------------------------------------------------------------------------
# Unified Flow Calendar (H9–H13) — Single Causal Event Recorder & Evaluator
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FlowCalendarEntry:
    entry_id: str
    hole: str  # H9 | H10 | H11 | H12 | H13
    announced_at_ms: int
    effective_at_ms: int
    coin: str
    payload: Mapping[str, Any]
    # Receipt clock (PC) time APEX first held the announcement. ``announced_at_ms`` stays the
    # venue's published time (exchange clock). ``None`` = replay of official timestamps only.
    received_at_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entry_id, str) or not self.entry_id.strip():
            raise DetectiveFileError("entry_id must be a non-empty string")
        if self.hole not in FLOW_CALENDAR_HOLES:
            raise DetectiveFileError(f"FlowCalendarEntry hole must be one of {FLOW_CALENDAR_HOLES}, got {self.hole!r}")
        if type(self.announced_at_ms) is not int or self.announced_at_ms < 0:
            raise DetectiveFileError("announced_at_ms must be a non-negative int")
        if type(self.effective_at_ms) is not int or self.effective_at_ms < self.announced_at_ms:
            raise DetectiveFileError("effective_at_ms must be >= announced_at_ms")
        if self.received_at_ms is not None and (type(self.received_at_ms) is not int or self.received_at_ms < 0):
            raise DetectiveFileError("received_at_ms must be None or a non-negative int")
        _reject_drift_tree(self.coin, "coin")
        _reject_drift_tree(self.payload, f"FlowCalendarEntry[{self.entry_id}].payload")

    @property
    def known_at_ms(self) -> int:
        """When APEX could act: receipt time if recorded, else the published time (replay)."""
        return self.announced_at_ms if self.received_at_ms is None else self.received_at_ms

    @property
    def receipt_latency_ms(self) -> int | None:
        """Receipt minus publication (cross-clock: PC receipt clock minus venue clock; signed)."""
        return None if self.received_at_ms is None else self.received_at_ms - self.announced_at_ms


class UnifiedFlowCalendar:
    """Single point-in-time event recorder & evaluator across H9–H13 predictable flows.

    Strictly hides any event not yet known at ``now_ms`` (zero future info): known means
    received (``received_at_ms``) when a receipt stamp exists, else published.
    """

    def __init__(self, entries: Sequence[FlowCalendarEntry] = ()) -> None:
        self._entries: dict[str, FlowCalendarEntry] = {}
        for item in entries:
            self.register_event(item)

    def register_event(self, entry: FlowCalendarEntry) -> None:
        if not isinstance(entry, FlowCalendarEntry):
            raise DetectiveFileError("expected FlowCalendarEntry")
        if entry.entry_id in self._entries:
            raise DetectiveFileError(f"duplicate FlowCalendarEntry id: {entry.entry_id}")
        self._entries[entry.entry_id] = entry

    @property
    def total_events(self) -> int:
        return len(self._entries)

    def visible_events_at(self, now_ms: int) -> tuple[FlowCalendarEntry, ...]:
        if type(now_ms) is not int or now_ms < 0:
            raise DetectiveFileError("now_ms must be a non-negative int")
        visible = [e for e in self._entries.values() if e.known_at_ms <= now_ms]
        visible.sort(key=lambda e: (e.known_at_ms, e.hole, e.entry_id))
        return tuple(visible)

    def latency_to_act(self, entry_id: str, acted_at_ms: int) -> dict[str, Any]:
        """Split an action's delay into publication->receipt and receipt->action.

        ``acted_at_ms`` is on the receipt/PC clock. ``receipt_to_act_ms`` is same-clock;
        ``published_to_receipt_ms`` and ``published_to_act_ms`` are cross-clock and inherit PC skew.
        """
        entry = self._entries.get(entry_id)
        if entry is None:
            raise DetectiveFileError(f"unknown FlowCalendarEntry id: {entry_id}")
        if type(acted_at_ms) is not int or acted_at_ms < entry.known_at_ms:
            raise DetectiveFileError("acted_at_ms must be an int at or after the entry was known")
        return {
            "entry_id": entry_id,
            "published_ms": entry.announced_at_ms,
            "received_ms": entry.received_at_ms,
            "acted_ms": acted_at_ms,
            "published_to_receipt_ms": entry.receipt_latency_ms,
            "receipt_to_act_ms": None if entry.received_at_ms is None else acted_at_ms - entry.received_at_ms,
            "published_to_act_ms": acted_at_ms - entry.announced_at_ms,
            "measurable": entry.received_at_ms is not None,
        }

    def latency_report(self) -> dict[str, Any]:
        """Per-hole publication->receipt latency over entries that carry a receipt stamp."""
        by_hole: dict[str, list[int]] = {}
        unstamped = 0
        for entry in self._entries.values():
            lat = entry.receipt_latency_ms
            if lat is None:
                unstamped += 1
                continue
            by_hole.setdefault(entry.hole, []).append(lat)
        holes = {}
        for hole in sorted(by_hole):
            vals = sorted(by_hole[hole])
            n = len(vals)
            holes[hole] = {
                "count": n,
                "median_ms": vals[(n - 1) // 2],
                "p90_ms": vals[min(n - 1, (9 * n) // 10)],
                "max_ms": vals[-1],
                "negative_count": sum(1 for v in vals if v < 0),
            }
        return {"clock": "cross_clock_receipt_minus_published", "unstamped_entries": unstamped, "holes": holes}

    def evaluate_at(self, now_ms: int) -> dict[str, Any]:
        """Evaluate every causally visible H9–H13 event at ``now_ms``."""
        visible = self.visible_events_at(now_ms)
        evaluations: list[dict[str, Any]] = []
        m8_upbit_feeds: list[dict[str, Any]] = []
        for entry in visible:
            scored = evaluate_hole(entry.hole, entry.payload, now_ms=now_ms)
            row = {
                "entry_id": entry.entry_id,
                "hole": entry.hole,
                "coin": entry.coin,
                "announced_at_ms": entry.announced_at_ms,
                "effective_at_ms": entry.effective_at_ms,
                "evaluation": scored,
            }
            if entry.received_at_ms is not None:  # absent keys keep replay-only snapshots unchanged
                row["received_at_ms"] = entry.received_at_ms
                row["receipt_latency_ms"] = entry.receipt_latency_ms
            evaluations.append(row)
            if entry.hole == "H13" and scored["result"].get("listing_momentum_actionable"):
                m8_upbit_feeds.append({
                    "entry_id": entry.entry_id,
                    "coin": entry.coin,
                    "direction": scored["result"].get("listing_direction"),
                    "remaining_edge_bp": scored["result"].get("listing_remaining_edge_bp"),
                })

        body = _wire({
            "schema": "apex.detective_h1_h16.flow_calendar.v1",
            "now_ms": now_ms,
            "visible_count": len(evaluations),
            "holes_present": sorted({e["hole"] for e in evaluations}),
            "m8_upbit_listing_feeds": m8_upbit_feeds,
            "events": evaluations,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        })
        return {**body, "snapshot_sha256": _sha256_wire(body)}


def prove_flow_calendar_h9_h13_causality(
    entries: Sequence[FlowCalendarEntry],
    decision_times_ms: Sequence[int],
    *,
    cutoff_ms: int,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` invariance across H9–H13 (including H10 & H11 windows,
    closing Gap G3) when post-cutoff events are appended, mutated, or shuffled."""
    times = sorted(t for t in decision_times_ms if t <= cutoff_ms)
    if not times:
        raise DetectiveFileError("at least one decision time <= cutoff_ms required")

    def _run(ev_list: Sequence[FlowCalendarEntry]) -> str:
        cal = UnifiedFlowCalendar(ev_list)
        out = [cal.evaluate_at(t) for t in times]
        return _sha256_wire(out)

    base_sha = _run(entries)
    prefix_entries = [e for e in entries if e.known_at_ms <= cutoff_ms]
    trunc_sha = _run(prefix_entries)

    # Inject post-cutoff H10 & H11 events strictly after cutoff_ms and shuffle order
    future_t = cutoff_ms + 60_000
    poison_h10 = FlowCalendarEntry(
        entry_id="future_h10_poison",
        hole="H10",
        announced_at_ms=future_t,
        effective_at_ms=future_t + HOUR_MS,
        coin="POISON",
        payload=build_sample_inputs(future_t)["H10"],
    )
    poison_h11 = FlowCalendarEntry(
        entry_id="future_h11_poison",
        hole="H11",
        announced_at_ms=future_t + 1_000,
        effective_at_ms=future_t + 2 * HOUR_MS,
        coin="POISON",
        payload=build_sample_inputs(future_t + 1_000)["H11"],
    )
    rng = random.Random(seed)
    mut_entries = [*prefix_entries, poison_h10, poison_h11]
    rng.shuffle(mut_entries)
    mut_sha = _run(mut_entries)

    passed = hmac.compare_digest(base_sha, trunc_sha) and hmac.compare_digest(base_sha, mut_sha)
    return {
        "passed": passed,
        "cutoff_ms": cutoff_ms,
        "prefix_decision_count": len(times),
        "prefix_sha256": base_sha,
        "truncated_prefix_sha256": trunc_sha,
        "perturbed_prefix_sha256": mut_sha,
    }


# ---------------------------------------------------------------------------
# Deterministic Sample Fixtures, Full H1–H16 Causality Proof & Sealed Snapshot
# ---------------------------------------------------------------------------
def build_sample_inputs(now_ms: int = SAMPLE_NOW_MS) -> dict[str, dict[str, Any]]:
    """Build deterministic, strictly causal, zero-float fixtures for all 16 holes H1–H16."""
    t = now_ms
    sample = _speed.build_offline_sample_timeline(t)[0]
    return {
        "H1": {
            "volume_usd": D("40000"),
            "unique_traders": 100,
            "baseline_volume_per_trader_usd": D("100"),
            "circular_flow_ratio": D("0.40"),
            "shared_funder_ratio": D("0.60"),
            "volume_multiple": D("4"),
            "holder_growth_ratio": D("0.005"),
            "round_repeat_ratio": D("0.60"),
            "perp_listed": True,
            "observed_ms": t,
            "enforcement_published_ms": t - 60_000,
        },
        "H2": {
            "total_supply": D("1000"),
            "prev_cluster_balance": D("380"),
            "cluster_balance": D("350"),
            "largest_wallet_balance": D("275"),
            "previous_ms": t - HOUR_MS,
            "observed_ms": t,
            "perp_listed": True,
            "short_open": False,
        },
        "H3": {
            "state": sample["h3_markets"][0],
            "plane": "apex_trading",
            "aggregate_public_book": True,
            "adverse_selection_bp": D("1"),
        },
        "H4": {
            "hype_usd": D("20"),
            "maker_fraction": D("0.40"),
            "stake_hurdle_apr": D("0.10"),
            "hip3_annual_opex_usd": D("1000"),
            "hip3_deployer_share": D("0.50"),
            "native_daily_volume_usd": D("100000"),
            "native_capital_usd": D("100000"),
            "native_annual_opex_usd": D("1000"),
            "native_revenue_bp": D("2.5"),
            "launchpad_daily_volume_usd": D("100000"),
            "launchpad_capital_usd": D("100000"),
            "launchpad_annual_opex_usd": D("1000"),
            "launchpad_creator_fee_bp": D("30"),
        },
        "H5": {
            "coin": "BTC",
            "telemetry_timestamp_ms": t,
            "cex_funding_rate": D("0.005"),
            "hl_hourly_funding_rate": D("0.0001"),
        },
        "H6": {
            "coin": "BTC",
            "telemetry_timestamp_ms": t,
            "leg_a_venue": "binance",
            "leg_b_venue": "hyperliquid",
            "leg_a_settlement_ms": (t // (8 * HOUR_MS) + 1) * 8 * HOUR_MS,
            "entry_lead_minutes": 30,
            "exit_lag_minutes": 30,
            "rate_a": D("0.005"),
            "rate_b": D("-0.0001"),
        },
        "H7": {
            "coin": "BTC",
            "telemetry_timestamp_ms": t,
            "funding_rate_hourly": D("0.004"),
            "prev_funding_rate_hourly": D("0.005"),
            "perp_spot_premium": D("0.004"),
            "prev_perp_spot_premium": D("0.007"),
        },
        "H8": {
            "coin": "NEWCOIN",
            "telemetry_timestamp_ms": t,
            "listing_timestamp_ms": t - HOUR_MS,
            "hl_funding_rate_hourly": D("0.005"),
            "hl_orderbook_depth_usd": D("100000"),
            "hedge_venue": "binance_spot",
            "hedge_orderbook_depth_usd": D("100000"),
            "desired_notional_usd": D("500"),
            "hedge_venue_available": True,
        },
        "H9": {
            "event": {
                "event_id": "tge-public-01",
                "coin": "TGECOIN",
                "event_type": "TGE_CLAIM",
                "announced_at_ms": t - HOUR_MS,
                "tge_timestamp_ms": t + HOUR_MS,
                "entry_price": D("100"),
                "unlock_supply_pct_float": D("10"),
                "unlock_notional_usd": D("10000000"),
                "adv_24h_usd": D("10000000"),
                "orderbook_depth_usd": D("300000"),
            },
            "desired_notional_usd": D("500"),
        },
        "H10": {
            "coin": "DELISTCOIN",
            "cex_venue": "binance",
            "delisting_kind": "CEX_SPOT",
            "announced_at_ms": t - HOUR_MS,
            "spot_delist_effective_ms": t + HOUR_MS,
            "hl_perp_open": True,
            "hl_delist_announced": False,
            "entry_price": D("100"),
            "affected_cex_spot_vol_usd": D("500000"),
            "total_global_spot_vol_usd": D("1000000"),
            "hl_oi_usd": D("2000000"),
            "hl_depth_usd": D("300000"),
            "desired_notional_usd": D("500"),
        },
        "H11": {
            "coin": "IDXCOIN",
            "index_name": "Crypto Top 10 Index",
            "announced_at_ms": t - HOUR_MS,
            "effective_ms": t + HOUR_MS,
            "tracking_aum_usd": D("100000000"),
            "current_weight": D("0.01"),
            "target_weight": D("0.02"),
            "adv_24h_usd": D("500000"),
            "orderbook_depth_usd": D("200000"),
            "desired_notional_usd": D("500"),
        },
        "H12": {
            "coin": "BTC",
            "telemetry_timestamp_ms": t,
            "expiry_timestamp_ms": t + 7 * DAY_MS,
            "spot_price": D("99"),
            "oi_surface": [{"strike_price": D("100"), "call_oi_contracts": D("100"), "put_oi_contracts": D("100")}],
        },
        "H13": {
            "coin": "BTC",
            "telemetry_timestamp_ms": t,
            "upbit_price_krw": D("150000000"),
            "fx_krw_per_usd": D("1400"),
            "global_price_usd": D("100000"),
            "listing_announced_at_ms": t - 300,
            "listing_trading_open_ms": t + HOUR_MS,
            "hl_perp_available": True,
            "hl_depth_usd": D("200000"),
            "arb": {
                "books_observed_ms": t,
                "upbit_bid_krw": D("150000000"),
                "upbit_ask_krw": D("150010000"),
                "global_bid_usd": D("99900"),
                "global_ask_usd": D("100000"),
                "all_in_cost_bp": D("80"),
                "both_legs_prefunded": True,
            },
        },
        "H14": {
            "opp": sample["h14_opportunities"][0],
            "trigger_swap_observed_ms": t - 150,
            "public_post_swap": True,
            "cex_bid": D("149"),
            "cex_ask": D("151"),
        },
        "H15": {
            "event": sample["h15_events"][0],
            "legs_holdable": True,
        },
        "H16": {
            "observation": sample["h16_pairs"][0][0],
            "quote": sample["h16_pairs"][0][1],
        },
    }


def prove_all_h1_h16_causality(base_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Run ``prefix_sha256`` lookahead-shuffling causality proofs across ALL 16 holes H1–H16
    plus the unified H9–H13 Flow Calendar."""
    times = [base_ms, base_ms + HOUR_MS, base_ms + 2 * HOUR_MS, base_ms + 3 * HOUR_MS]
    cutoff = base_ms + HOUR_MS
    per_hole: dict[str, Any] = {}
    for hole in ALL_HOLES:
        frames = [_core.SignalFrame(t, build_sample_inputs(t)[hole]) for t in times]
        proof = _core.prove_signal_prefix(hole, frames, cutoff_ms=cutoff)
        per_hole[hole] = proof

    # Unified H9–H13 flow calendar causality proof (closes Gap G3 for H10 & H11 windows)
    cal_times = [base_ms, base_ms + 10_000, base_ms + 20_000, base_ms + 30_000]
    cal_cutoff = base_ms + 10_000
    s0 = build_sample_inputs(base_ms)
    s_late = build_sample_inputs(base_ms + 20_000)
    cal_entries = [
        FlowCalendarEntry("cal_h9", "H9", base_ms - HOUR_MS, base_ms + HOUR_MS, "TGECOIN", s0["H9"]),
        FlowCalendarEntry("cal_h10", "H10", base_ms - HOUR_MS, base_ms + HOUR_MS, "DELISTCOIN", s0["H10"]),
        FlowCalendarEntry("cal_h11", "H11", base_ms - HOUR_MS, base_ms + HOUR_MS, "IDXCOIN", s0["H11"]),
        FlowCalendarEntry("cal_h12", "H12", base_ms, base_ms + 7 * DAY_MS, "BTC", s0["H12"]),
        FlowCalendarEntry("cal_h13", "H13", base_ms - 300, base_ms + HOUR_MS, "BTC", s0["H13"]),
        FlowCalendarEntry("cal_h10_later", "H10", base_ms + 20_000, base_ms + HOUR_MS, "LATECOIN", s_late["H10"]),
    ]
    flow_proof = prove_flow_calendar_h9_h13_causality(cal_entries, cal_times, cutoff_ms=cal_cutoff)

    all_passed = all(p["prefix_verified"] for p in per_hole.values()) and flow_proof["passed"]
    return {
        "all_passed": all_passed,
        "holes_verified": sum(1 for p in per_hole.values() if p["prefix_verified"]),
        "holes_total": len(ALL_HOLES),
        "per_hole": per_hole,
        "flow_calendar_h9_h13_proof": flow_proof,
    }


def build_detective_h1_h16_snapshot(*, now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build a viewer-safe, zero-float, cryptographically sealed snapshot across H1–H16."""
    samples = build_sample_inputs(now_ms)
    evaluations = {hole: evaluate_hole(hole, samples[hole], now_ms=now_ms) for hole in ALL_HOLES}

    cal = UnifiedFlowCalendar([
        FlowCalendarEntry("cal_h9", "H9", now_ms - HOUR_MS, now_ms + HOUR_MS, "TGECOIN", samples["H9"]),
        FlowCalendarEntry("cal_h10", "H10", now_ms - HOUR_MS, now_ms + HOUR_MS, "DELISTCOIN", samples["H10"]),
        FlowCalendarEntry("cal_h11", "H11", now_ms - HOUR_MS, now_ms + HOUR_MS, "IDXCOIN", samples["H11"]),
        FlowCalendarEntry("cal_h12", "H12", now_ms, now_ms + 7 * DAY_MS, "BTC", samples["H12"]),
        FlowCalendarEntry("cal_h13", "H13", now_ms - 300, now_ms + HOUR_MS, "BTC", samples["H13"]),
    ])
    flow_cal_snap = cal.evaluate_at(now_ms)
    causality = prove_all_h1_h16_causality(now_ms)

    contents = _wire({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "hard_line_1_clean": HARD_LINE_1_CLEAN,
        "prohibits_wash_bundling_and_price_pushing": PROHIBITS_WASH_BUNDLING_AND_PRICE_PUSHING,
        "now_ms": now_ms,
        "families": FAMILIES,
        "holes_implemented": len(ALL_HOLES),
        "hole_descriptions": HOLE_DESCRIPTIONS,
        "evaluations": evaluations,
        "unified_flow_calendar": flow_cal_snap,
        "causality_summary": {
            "all_passed": causality["all_passed"],
            "holes_verified": causality["holes_verified"],
            "holes_total": causality["holes_total"],
            "flow_calendar_prefix_sha256": causality["flow_calendar_h9_h13_proof"]["prefix_sha256"],
        },
    })
    content_sha = _sha256_wire(contents)
    envelope = {**contents, "content_sha256": content_sha}
    return {**envelope, "snapshot_sha256": _sha256_wire(envelope)}


def verify_detective_h1_h16_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify canonical ``content_sha256`` and ``snapshot_sha256`` in constant time."""
    try:
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("hard_line_1_clean") is not True
            or doc.get("holes_implemented") != 16
        ):
            return False
        snap_sha = doc.get("snapshot_sha256")
        cont_sha = doc.get("content_sha256")
        if not (isinstance(snap_sha, str) and len(snap_sha) == 64 and isinstance(cont_sha, str) and len(cont_sha) == 64):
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


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "HARD_LINE_1_CLEAN",
    "PROHIBITS_WASH_BUNDLING_AND_PRICE_PUSHING",
    "SCHEMA",
    "FAMILIES",
    "ALL_HOLES",
    "FLOW_CALENDAR_HOLES",
    "FORBIDDEN_HARD_LINE_1_ACTIONS",
    "RISK_REDUCTION_ACTIONS",
    "HOLE_DESCRIPTIONS",
    "SAMPLE_NOW_MS",
    "DetectiveFileError",
    "FlowCalendarEntry",
    "UnifiedFlowCalendar",
    "enforce_hard_line_1_intent",
    "evaluate_hole",
    "evaluate_h1_wash_radar",
    "evaluate_h1_raw_wash_window",
    "evaluate_h2_bundler_exit",
    "evaluate_h3_real_mm",
    "evaluate_h4_hip3_venue_economics",
    "evaluate_h5_settlement_drift",
    "evaluate_h6_schedule_mismatch_carry",
    "evaluate_h7_funding_cap_convergence",
    "evaluate_h8_new_listing_carry",
    "evaluate_h9_tge_airdrop_dump",
    "evaluate_h10_spot_delisting",
    "evaluate_h11_index_rebalance",
    "evaluate_h12_deribit_expiry_pin",
    "evaluate_h13_korea_upbit_premium",
    "evaluate_h14_jito_backrun",
    "evaluate_h15_cross_chain_gap",
    "evaluate_h16_slow_prediction_market",
    "build_sample_inputs",
    "prove_flow_calendar_h9_h13_causality",
    "prove_all_h1_h16_causality",
    "build_detective_h1_h16_snapshot",
    "verify_detective_h1_h16_snapshot",
]
