"""M1/M2/M7 paper entry plans and executable exit policies."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Mapping, Sequence

import apex.meme_desk as _desk
from apex.meme_shield import (
    D, ZERO, Authority, Buy, Holders, Instrument, Observation, Sell, ShieldSnapshot, Stamp,
    digest, evaluate_exit_triggers, evaluate_fast_gate, factory_identities, number, require_causal,
)

WAVE33_DESK_FUSED = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

LAUNCHPADS = frozenset({
    ("solana", "pump.fun"), ("solana", "letsbonk"),
    ("base", "zora"), ("base", "clanker"), ("bsc", "four.meme"),
})
_FACTORY_FLAGS = frozenset({"deployer_history", "network_membership", "same_block_bundle"})


@dataclass(frozen=True)
class TradeSignal:
    strategy: str
    market: Instrument
    decision: Stamp
    side: str = "long"
    last_entry_slot: int | None = None
    entry_timeout_ms: int = 5_000
    close_at_ms: int | None = None
    max_hold_ms: int | None = None
    stop_fraction: Decimal | None = None
    wallet: str | None = None
    size_multiplier: Decimal = D(1)
    tip_budget_sol: Decimal | None = None
    shield_exemptions: tuple[str, ...] = ()

    def __post_init__(self):
        if self.side not in {"long", "short"} or self.entry_timeout_ms < 0:
            raise ValueError("invalid trade side or entry timeout")
        if self.last_entry_slot is not None and self.last_entry_slot < self.decision.slot:
            raise ValueError("entry slot window has passed")
        if self.close_at_ms is not None and self.close_at_ms <= self.decision.ms:
            raise ValueError("scheduled exit must follow the decision")
        number(self.size_multiplier, positive=True)
        if self.tip_budget_sol is not None:
            number(self.tip_budget_sol)
        if self.stop_fraction is not None and number(self.stop_fraction, positive=True) >= 1:
            raise ValueError("invalid stop fraction")
        if self.shield_exemptions and (
            self.strategy != "M2" or set(self.shield_exemptions) - _FACTORY_FLAGS
        ):
            raise ValueError("invalid shield exemptions")


@dataclass(frozen=True)
class TipFloor(Observation):
    minimum_sol: Decimal


def _tip_budget(decision: Stamp, floor: TipFloor | None, ceiling: Decimal) -> Decimal:
    number(ceiling)
    if floor is None:
        return ceiling
    require_causal(decision, floor)
    return min(ceiling, number(floor.minimum_sol) * D("1.15"))


def normalize_launchpad(chain: str, venue: str) -> tuple[str, str]:
    chain, venue = chain.strip().lower(), venue.strip().lower()
    venue = {"bonk.fun": "letsbonk", "zora.co": "zora"}.get(venue, venue)
    if (chain, venue) not in LAUNCHPADS:
        raise ValueError("unsupported launchpad")
    return chain, venue


def plan_sniper(
    view: ShieldSnapshot, *, factory_blacklist: frozenset[str] = frozenset(),
    tip_floor: TipFloor | None = None, max_tip_sol: Decimal = D(".02"), sanctions: object | None = None,
) -> TradeSignal | None:
    """`sanctions` (W62 A8, an apex.sanctions_screen.SanctionsScreen): a deployer on the owner's OFAC SDN list earns creator
    fees from our buy, so the snipe is refused."""
    launch = view.launch
    if sanctions is not None and sanctions.is_sanctioned(launch.deployer):
        return None
    chain, venue = normalize_launchpad(launch.chain, launch.venue)
    report = evaluate_fast_gate(view)
    if (not report.allowed or launch.deployer in factory_blacklist or not launch.earlier_success
            or not launch.socials_present or number(launch.metadata_quality) < D(".70")
            or report.metrics["deployer_self_buy"] >= D(".08")
            or view.decision.slot > launch.at.slot + 1):
        return None
    tip = _tip_budget(view.decision, tip_floor, max_tip_sol) if chain == "solana" else None
    return TradeSignal(
        "M1" if venue == "pump.fun" else "M7",
        Instrument(chain, venue, launch.asset), view.decision,
        last_entry_slot=launch.at.slot + 1, tip_budget_sol=tip,
    )


@dataclass(frozen=True)
class FactoryLatency(Observation):
    exit_ms: tuple[int, ...]
    factory_dump_ms: tuple[int, ...]


def _median(samples: tuple[int, ...]) -> Decimal | None:
    if any(type(item) is not int or item <= 0 for item in samples):
        raise ValueError("latency samples must be positive integer milliseconds")
    if not samples:
        return None
    ordered = sorted(samples)
    middle = len(ordered) // 2
    return (D(ordered[(len(ordered) - 1) // 2]) + D(ordered[middle])) / 2


@dataclass(frozen=True)
class FactoryPlan:
    entry: TradeSignal | None
    blacklist: frozenset[str]
    median_exit_ms: Decimal | None
    median_factory_dump_ms: Decimal | None

    @property
    def speed_qualified(self) -> bool:
        return (self.median_exit_ms is not None and self.median_factory_dump_ms is not None
                and self.median_exit_ms < self.median_factory_dump_ms)


def plan_factory_ride(
    view: ShieldSnapshot, latency: FactoryLatency, *,
    tip_floor: TipFloor | None = None, max_tip_sol: Decimal = D(".02"),
) -> FactoryPlan:
    require_causal(view.decision, latency)
    exit_ms, dump_ms = _median(latency.exit_ms), _median(latency.factory_dump_ms)
    report = evaluate_fast_gate(view)
    launch = view.launch
    risks = set(report.flags) - {"social_timing"}
    factory = bool(risks & {"deployer_history", "network_membership"})
    bundled = any(
        isinstance(event, Buy) and event.bundle and not event.own_fill and event.at.slot == launch.at.slot
        for event in view.events
    ) and "same_block_bundle" in risks
    slower = exit_ms is None or dump_ms is None or exit_ms >= dump_ms
    blacklist = factory_identities(view) if factory and bundled and slower else frozenset()
    entry = None
    if (factory and bundled and not slower and not risks - _FACTORY_FLAGS and view.complete
            and any(isinstance(event, Authority) for event in view.events)
            and (launch.chain, launch.venue) == ("solana", "pump.fun")
            and view.decision.slot == launch.at.slot):
        entry = TradeSignal(
            "M2", launch.instrument, view.decision, last_entry_slot=launch.at.slot,
            tip_budget_sol=_tip_budget(view.decision, tip_floor, max_tip_sol),
            shield_exemptions=tuple(sorted(risks)),
        )
    return FactoryPlan(entry, blacklist, exit_ms, dump_ms)


@dataclass(frozen=True)
class ExitAction:
    fraction_of_original: Decimal
    reason: str
    peak: Decimal


def exit_ladder(
    signal: TradeSignal, view: ShieldSnapshot, *, entered: Stamp, entry_price: Decimal,
    mark: Decimal, peak: Decimal, half_taken: bool, graduated: bool = False,
    force_exit: str | None = None,
) -> ExitAction:
    """A fraction of one means flatten all remaining tokens."""
    require_causal(view.decision, view.launch, *view.events)
    number(entry_price, positive=True)
    number(mark, positive=True)
    number(peak, positive=True)
    if not entered.available_by(view.decision):
        raise ValueError("position entry is in the future")
    peak = max(peak, mark)
    if force_exit:
        return ExitAction(D(1), force_exit, peak)
    launch = view.launch
    age_ms = view.decision.ms - entered.ms
    if signal.side == "long":
        report = evaluate_exit_triggers(view)
        allowed_flags = set(signal.shield_exemptions)
        if set(report.flags) - {"social_timing"} - allowed_flags:
            return ExitAction(D(1), "shield", peak)
        sales = [
            sale for sale in view.events if isinstance(sale, Sell)
            and not sale.available.available_by(entered)
        ]
        frames = sorted((event for event in view.events if isinstance(event, Holders)), key=lambda frame: frame.at)
        for sale in sales:
            prior = next((frame for frame in reversed(frames) if frame.available.available_by(sale.at)), None)
            top_five = {wallet for wallet, _ in prior.ranked()[:5]} if prior else set()
            if sale.seller == signal.wallet:
                return ExitAction(D(1), "copied_wallet_sell", peak)
            if sale.seller == launch.deployer or sale.seller in top_five:
                return ExitAction(D(1), "dev_or_top5_sell", peak)
    if signal.strategy == "M2" and view.decision.slot >= launch.at.slot + 1:
        reason = "factory_exit_late" if view.decision.slot > launch.at.slot + 3 else "factory_exit"
        return ExitAction(D(1), reason, peak)
    if signal.close_at_ms is not None and view.decision.ms >= signal.close_at_ms:
        return ExitAction(D(1), "scheduled_exit", peak)
    if signal.max_hold_ms is not None and age_ms >= signal.max_hold_ms:
        return ExitAction(D(1), "holding_window", peak)
    if signal.stop_fraction is not None:
        move = (mark - entry_price) if signal.side == "short" else (entry_price - mark)
        if move >= entry_price * signal.stop_fraction:
            return ExitAction(D(1), "price_stop", peak)
    if signal.strategy in {"M1", "M3", "M7", "M9", "CONTROL"}:
        if not graduated and age_ms >= 600_000:
            return ExitAction(D(1), "time_stop", peak)
        if mark <= peak * D(".65"):
            return ExitAction(D(1), "trailing_stop", peak)
        if not half_taken and mark >= entry_price * 2:
            return ExitAction(D(".5"), "take_profit", peak)
    if signal.strategy == "M4" and mark <= peak * D(".65"):
        return ExitAction(D(1), "trailing_stop", peak)
    return ExitAction(ZERO, "hold", peak)


# Wave 33-G desk fusion: core_bridge Rust speed stack (Meme Shield + Jito EV) with an exact
# local twin, Jito-leader-only bundles, Drift hard-block and a strict disarmed assertion.
WAVE33_FUSION_SCHEMA = "apex.meme_desk.sniper_engine.wave33g_fusion.v1"
LAMPORTS_PER_SOL = 1_000_000_000
W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol"})
_W33_RISK_REDUCTION_ACTIONS = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})
# Exact twin of the apex/core_bridge.py speed-stack contract (speed_stack.rs CONTRACT_VERSION 2).
W33_MAX_TOP10_BPS = 3_000
W33_MAX_DEV_HOLD_BPS = 2_000
W33_MAX_BUNDLER_BPS = 1_000
W33_MIN_LIQUIDITY_USD_CENTS = 100_000
W33_MAX_TAX_BPS = 500
W33_BPS_DENOM = 10_000
W33_SHIELD_FAIL_BITS = (
    (1 << 0, "mint_authority_live"), (1 << 1, "freeze_authority_live"), (1 << 2, "lp_unsecured"),
    (1 << 3, "top10_concentration"), (1 << 4, "dev_hold"), (1 << 5, "bundler_share"),
    (1 << 6, "liquidity_low"), (1 << 7, "tax_high"), (1 << 8, "honeypot"), (1 << 9, "wash"),
    (1 << 31, "invalid_input"),
)
W33_FAIL_INVALID_INPUT = 1 << 31
W33_JITO_EV_INVALID = -(1 << 127)
_W33_U32, _W33_U64, _W33_I128 = (1 << 32) - 1, (1 << 64) - 1, (1 << 127) - 1
W33_SHIELD_FIELDS = (
    "mint_auth_revoked", "freeze_auth_revoked", "lp_burned_or_locked", "top10_bps", "dev_hold_bps",
    "bundler_bps", "liquidity_usd_cents", "tax_bps", "honeypot_flag", "wash_flag",
)
W33_JITO_FIELDS = (
    "gross_edge_lamports", "jito_tip_lamports", "priority_fee_lamports", "base_fee_lamports", "min_net_lamports",
)


def w33_is_drift_reference(value) -> bool:
    """True when an identifier names Drift / Drift V2 or carries the Drift program id."""
    if not isinstance(value, str) or not value.strip():
        return False
    norm = value.strip().lower()
    if W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens = "".join(ch if ch.isalnum() else " " for ch in norm).split()
    return any(tok in _W33_DRIFT_TOKENS for tok in tokens)


def _w33_int(value, lo: int, hi: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if lo <= value <= hi else None


def w33_meme_shield_twin(mint_auth_revoked, freeze_auth_revoked, lp_burned_or_locked, top10_bps, dev_hold_bps,
                         bundler_bps, liquidity_usd_cents, tax_bps, honeypot_flag, wash_flag) -> tuple[bool, int]:
    """Exact local twin of ``core_bridge.fast_meme_shield_eval`` (same bits, same refusals, never raises)."""
    flags = (mint_auth_revoked, freeze_auth_revoked, lp_burned_or_locked, honeypot_flag, wash_flag)
    amounts = (_w33_int(top10_bps, 0, _W33_U32), _w33_int(dev_hold_bps, 0, _W33_U32), _w33_int(bundler_bps, 0, _W33_U32),
               _w33_int(liquidity_usd_cents, 0, _W33_U64), _w33_int(tax_bps, 0, _W33_U32))
    if not all(isinstance(flag, bool) for flag in flags) or None in amounts:
        return False, W33_FAIL_INVALID_INPUT
    mint_ok, freeze_ok, lp_ok, honeypot, wash = flags
    top10, dev, bundler, liquidity, tax = amounts
    mask = ((0 if mint_ok else 1 << 0) | (0 if freeze_ok else 1 << 1) | (0 if lp_ok else 1 << 2)
            | (1 << 3 if top10 > W33_MAX_TOP10_BPS else 0) | (1 << 4 if dev > W33_MAX_DEV_HOLD_BPS else 0)
            | (1 << 5 if bundler > W33_MAX_BUNDLER_BPS else 0)
            | (1 << 6 if liquidity < W33_MIN_LIQUIDITY_USD_CENTS else 0) | (1 << 7 if tax > W33_MAX_TAX_BPS else 0)
            | (1 << 8 if honeypot else 0) | (1 << 9 if wash else 0)
            | (W33_FAIL_INVALID_INPUT if max(top10, dev, bundler, tax) > W33_BPS_DENOM else 0))
    return mask == 0, mask


def w33_jito_ev_twin(gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports,
                     min_net_lamports) -> tuple[bool, int]:
    """Exact local twin of ``core_bridge.fast_jito_ev_lamports``: (net > floor, net) in integer lamports."""
    values = tuple(_w33_int(x, -(1 << 127), _W33_I128) for x in (
        gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports, min_net_lamports))
    if None in values or min(values[1:]) < 0:
        return False, W33_JITO_EV_INVALID
    gross, tip, prio, base, floor = values
    net = gross - tip - prio - base
    if net <= W33_JITO_EV_INVALID:
        return False, W33_JITO_EV_INVALID
    return net > floor, net


def _w33_speed_stack():
    """(core_bridge module or None, engine label per kernel). A broken or absent bridge never blocks the exact twin."""
    try:
        from apex import core_bridge
        kernels = core_bridge.hot_path_status()["kernels"]
        return core_bridge, {k: f"core_bridge_{kernels.get(k, 'python')}" for k in ("meme_shield", "jito_ev")}
    except Exception:
        return None, {"meme_shield": "local_exact_twin", "jito_ev": "local_exact_twin"}


def _w33_fields(raw, names: tuple[str, ...], label: str) -> dict:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} must be a mapping")
    missing, extra = set(names) - set(raw), set(raw) - set(names)
    if missing or extra:
        raise ValueError(f"{label} fields mismatch: missing={sorted(missing)} extra={sorted(extra)}")
    return {name: raw[name] for name in names}


@dataclass(frozen=True)
class SniperFusion:
    allowed: bool
    action: str
    signal: TradeSignal | None
    reasons: tuple[str, ...] = ()
    shield_mask: int | None = None
    shield_failed_checks: tuple[str, ...] = ()
    shield_engine: str | None = None
    jito_net_lamports: int | None = None
    jito_engine: str | None = None
    tip_budget_lamports: int | None = None
    risk_reduction_immune: bool = False
    schema: str = WAVE33_FUSION_SCHEMA
    wave33_desk_fused: bool = WAVE33_DESK_FUSED
    paper_shadow_only: bool = True
    live_order_capable: bool = False

    @property
    def fusion_sha256(self) -> str:
        return digest(self)


def _w33_assert_disarmed() -> None:
    if _desk.MEME_DESK_LIVE_ARMED is not False or _desk.PAPER_SHADOW_ONLY is not True or _desk.LIVE_ORDER_CAPABLE is not False:
        raise RuntimeError("MEME_DESK_ARMED_REFUSED: the Meme Desk sniper fusion runs disarmed paper-shadow only")


def apply_wave33_desk_fusion(
    signal: TradeSignal | None, *, shield: Mapping, jito: Mapping | None = None,
    leader_is_jito: bool | None = None, leader_slot: int | None = None, venue_refs: Sequence[str] = (),
    action: str | None = None, reduce_only: bool = False,
) -> SniperFusion:
    """Wave 33-G Meme Desk sniper fusion over an M1/M2/M7 ``TradeSignal``.

    * Meme Shield hard rejections and the Jito bundle EV run through the ``apex.core_bridge``
      speed stack (Rust when built, its Python twin otherwise) and fall back to the exact local
      twins here when the bridge cannot load; every engine answers identically.
    * Solana entries go only to a Jito leader inside the signal's entry slot window (a
      non-Jito leader is refused, never routed to the public mempool), with the tip inside the
      signal's ``tip_budget_sol`` and net EV strictly above ``min_net_lamports``.
    * Drift references anywhere in the market, copied wallet or ``venue_refs`` are refused.
    * Risk reductions (``reduce_only`` / ``HALT`` / ``FLATTEN`` ...) return first, unblocked;
      every risk-increasing path asserts the desk is disarmed paper-shadow first.
    """
    if type(reduce_only) is not bool:
        raise ValueError("reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise ValueError("action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS or reduce_only:
        return SniperFusion(True, act if act in _W33_RISK_REDUCTION_ACTIONS else "REDUCE_ONLY", signal,
                            ("RISK_REDUCTION_NEVER_BLOCKED",), risk_reduction_immune=True)
    _w33_assert_disarmed()
    if signal is None:
        return SniperFusion(False, "NO_SIGNAL", None, ("NO_ENTRY_SIGNAL",))
    if not isinstance(signal, TradeSignal):
        raise ValueError("signal must be a TradeSignal or None")
    if isinstance(venue_refs, (str, bytes)):
        raise ValueError("venue_refs must be a sequence of identifiers")
    refs = (signal.market.chain, signal.market.venue, signal.market.asset, signal.wallet, *venue_refs)
    if any(w33_is_drift_reference(ref) for ref in refs):
        raise ValueError("DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference in sniper fusion")

    bridge, engines = _w33_speed_stack()
    shield_args = _w33_fields(shield, W33_SHIELD_FIELDS, "shield")
    shield_fn = bridge.fast_meme_shield_eval if bridge is not None else w33_meme_shield_twin
    passed, mask = shield_fn(*shield_args.values())
    failed = tuple(name for bit, name in W33_SHIELD_FAIL_BITS if mask & bit)
    if not passed:
        return SniperFusion(False, "REFUSED", None, ("MEME_SHIELD_FAST_REJECT",), mask, failed, engines["meme_shield"])

    if signal.market.chain != "solana":
        if jito is not None:
            raise ValueError("Jito bundles apply to Solana entries only")
        return SniperFusion(True, "ENTER_SHADOW", signal, (), mask, failed, engines["meme_shield"])

    if type(leader_is_jito) is not bool:
        raise ValueError("leader_is_jito must be a strict bool for Solana entries")
    if type(leader_slot) is not int or leader_slot < 0:
        raise ValueError("leader_slot must be a non-negative int for Solana entries")
    jito_args = _w33_fields(jito, W33_JITO_FIELDS, "jito")
    jito_fn = bridge.fast_jito_ev_lamports if bridge is not None else w33_jito_ev_twin
    ev_passed, net = jito_fn(*jito_args.values())
    budget = None
    if signal.tip_budget_sol is not None:
        budget = int((signal.tip_budget_sol * LAMPORTS_PER_SOL).to_integral_value(ROUND_FLOOR))
    reasons = []
    if not leader_is_jito:
        reasons.append("NON_JITO_LEADER_REFUSED")
    if leader_slot < signal.decision.slot or (signal.last_entry_slot is not None and leader_slot > signal.last_entry_slot):
        reasons.append("LEADER_SLOT_OUTSIDE_ENTRY_WINDOW")
    if not ev_passed:
        reasons.append("JITO_EV_BELOW_HURDLE")
    tip = jito_args["jito_tip_lamports"]
    if budget is not None and _w33_int(tip, 0, _W33_I128) is not None and tip > budget:
        reasons.append("TIP_ABOVE_SIGNAL_BUDGET")
    allowed = not reasons
    return SniperFusion(allowed, "ENTER_SHADOW" if allowed else "REFUSED", signal if allowed else None,
                        tuple(reasons), mask, failed, engines["meme_shield"], net, engines["jito_ev"], budget)
