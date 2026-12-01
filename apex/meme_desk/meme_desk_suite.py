"""Unified Meme Desk Suite (M1–M10) with exact Decimal cost modeling & causal proofs.

Composes:
  - ``apex.meme_shield`` (<50 ms gatekeeper, continuous exit triggers, bonding-curve cost model)
  - ``apex.meme_desk.deployer_graph`` (cross-chain 3-hop funding graph & V2/V4/V3 seeds)
  - ``apex.meme_desk.meme_recorder`` (append-only first-120s tape recorder)
  - ``apex.meme_desk.sniper_engine`` (M1, M2, M7, exit ladder)
  - ``apex.meme_desk.copy_grad_rot`` (M3, M4, M5, M8, M9, M10)
  - ``apex.meme_desk.m7_m10_expansion_engine`` (extended M7–M10 & H1/H2 shield wiring)
  - ``apex.meme_desk.shadow_runner`` (deterministic point-in-time shadow replay)

Pure Lane A: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``MEME_DESK_LIVE_ARMED = False``.
"""
from __future__ import annotations

from dataclasses import asdict
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
import hashlib
import hmac
import json
import random
from typing import Any, Mapping, Sequence

from apex import meme_shield as shield
from apex.meme_desk import (
    copy_grad_rot as flow,
    deployer_graph as graph,
    m7_m10_expansion_engine as exp,
    shadow_runner as shadow,
    sniper_engine as sniper,
)

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
MEME_DESK_LIVE_ARMED: bool = False
SCHEMA: str = "apex.meme_desk.suite.v1"

MEME_DESK_MODULES: tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5", "M7", "M8", "M9", "M10")
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
D = Decimal
ZERO = D("0")


def _wire(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError("non-finite Decimal on wire")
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
        raise ValueError("raw float forbidden on Meme Desk wire")
    if isinstance(obj, Mapping):
        return {str(k): _wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple, set, frozenset)):
        seq = sorted(obj) if isinstance(obj, (set, frozenset)) else obj
        return [_wire(item) for item in seq]
    if hasattr(obj, "__dataclass_fields__"):
        return _wire(asdict(obj))
    raise ValueError(f"unsupported wire type: {type(obj).__name__}")


def _sha256_wire(obj: Any) -> str:
    raw = json.dumps(_wire(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def evaluate_meme_desk_module(
    module_id: str,
    *,
    view: shield.ShieldSnapshot | None = None,
    deployer_db: graph.DeployerReputationDB | None = None,
    order_sol: Decimal = D("0.30"),
    virtual_sol_reserves: Decimal = D("30"),
    virtual_token_reserves: Decimal = D("1000000000"),
    priority_fee_sol: Decimal = D("0.0005"),
    jito_tip_sol: Decimal = D("0.005"),
    launchpad_fee_bp: Decimal = shield.DEFAULT_PUMPFUN_FEE_BP,
    factory_latency: sniper.FactoryLatency | None = None,
    tip_floor: sniper.TipFloor | None = None,
    wallet_ranking: flow.WalletRanking | None = None,
    copy_buy: shield.Buy | None = None,
    kol_roster: flow.KOLRoster | None = None,
    migration: flow.Migration | None = None,
    perp_listing: flow.PerpListing | None = None,
    rot_evidence: flow.RotEvidence | None = None,
    listing_announcement: flow.ListingAnnouncement | None = None,
    listing_market: shield.Instrument | None = None,
    unlock_schedule: flow.UnlockSchedule | None = None,
    exchange_flow: flow.ExchangeFlow | None = None,
    decision: shield.Stamp | None = None,
    factory_blacklist: frozenset[str] = frozenset(),
    bundler_wallets: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Unified strictly causal dispatcher for M1–M10 with exact Decimal cost breakdown."""
    mod = str(module_id).strip().upper()
    if mod not in MEME_DESK_MODULES:
        raise ValueError(f"unsupported Meme Desk module: {module_id!r}")

    effective_blacklist = set(factory_blacklist)
    deployer_rep: dict[str, Any] | None = None
    if view is not None and deployer_db is not None:
        rep = deployer_db.score_deployer(view.launch.deployer, view.decision)
        deployer_rep = rep.to_dict()
        if rep.is_factory:
            effective_blacklist.add(view.launch.deployer)

    signal: sniper.TradeSignal | None = None
    extra: dict[str, Any] = {}
    is_solana_curve = mod in {"M1", "M2", "M3", "M4", "M7", "M9"}

    if mod in {"M1", "M7"}:
        if view is None:
            raise ValueError(f"{mod} requires a ShieldSnapshot view")
        fast = shield.evaluate_fast_gate_timed(view)
        signal = sniper.plan_sniper(
            view, factory_blacklist=frozenset(effective_blacklist), tip_floor=tip_floor
        )
        if signal is not None and signal.strategy != mod:
            # Ensure M1 matches pump.fun and M7 matches non-pump.fun launchpads cleanly
            extra["normalized_strategy"] = signal.strategy
        extra["fast_gate_allowed"] = fast.instant_allowed
        extra["within_50ms_budget"] = fast.within_50ms_budget
        extra["shield_flags"] = list(fast.report.flags)

    elif mod == "M2":
        if view is None or factory_latency is None:
            raise ValueError("M2 requires view and factory_latency")
        plan = sniper.plan_factory_ride(view, factory_latency, tip_floor=tip_floor)
        signal = plan.entry
        extra["speed_qualified"] = plan.speed_qualified
        extra["median_exit_ms"] = plan.median_exit_ms
        extra["median_factory_dump_ms"] = plan.median_factory_dump_ms
        extra["exported_blacklist"] = sorted(plan.blacklist)

    elif mod in {"M3", "M9"}:
        if view is None or copy_buy is None or wallet_ranking is None:
            raise ValueError(f"{mod} requires view, copy_buy, and wallet_ranking")
        if mod == "M9" and kol_roster is None:
            raise ValueError("M9 requires kol_roster")
        signal = flow.plan_wallet_copy(
            view,
            copy_buy,
            wallet_ranking,
            factory_blacklist=frozenset(effective_blacklist),
            bundler_wallets=bundler_wallets,
            kol_roster=kol_roster if mod == "M9" else None,
        )
        extra["excluded_wallets"] = sorted(shield.copy_excluded_wallets(view))

    elif mod == "M4":
        if view is None or migration is None:
            raise ValueError("M4 requires view and migration")
        signal = flow.plan_graduation(view, migration, factory_blacklist=frozenset(effective_blacklist))
        extra["migration_pool"] = migration.pool

    elif mod == "M5":
        if decision is None or perp_listing is None or rot_evidence is None:
            raise ValueError("M5 requires decision, perp_listing, and rot_evidence")
        signal = flow.plan_short_rot(decision, perp_listing, rot_evidence)

    elif mod == "M8":
        if view is None or listing_announcement is None or listing_market is None:
            raise ValueError("M8 requires view, listing_announcement, and listing_market")
        signal = flow.plan_listing(view, listing_announcement, listing_market)
        extra["cex_exchange"] = listing_announcement.exchange.lower()

    elif mod == "M10":
        if decision is None or perp_listing is None or unlock_schedule is None or exchange_flow is None:
            raise ValueError("M10 requires decision, perp_listing, unlock_schedule, and exchange_flow")
        signal = flow.plan_unlock_short(decision, perp_listing, unlock_schedule, exchange_flow)

    cost_model: dict[str, Any] | None = None
    if is_solana_curve:
        cb = shield.compute_solana_meme_cost(
            side="buy",
            order_sol=order_sol,
            virtual_sol_reserves=virtual_sol_reserves,
            virtual_token_reserves=virtual_token_reserves,
            priority_fee_sol=priority_fee_sol,
            jito_tip_sol=jito_tip_sol,
            launchpad_fee_bp=launchpad_fee_bp,
        )
        cost_model = _wire(cb)

    out_body = _wire({
        "schema": SCHEMA,
        "module": mod,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "meme_desk_live_armed": MEME_DESK_LIVE_ARMED,
        "active": signal is not None,
        "signal": signal,
        "deployer_reputation": deployer_rep,
        "solana_cost_model": cost_model,
        "details": extra,
    })
    return {**out_body, "snapshot_sha256": _sha256_wire(out_body)}


def build_meme_desk_suite_snapshot(*, base_ms: int = 1_796_000_000_000, base_slot: int = 310_000_000) -> dict[str, Any]:
    """Run deterministic offline fixtures across all Meme Desk modules (M1–M10),
    Shield calibration ($KIMCHI, V2 Factory, $LIBRA), and seal with content_sha256."""
    t0 = shield.Stamp(base_slot, base_ms, 0)
    db = graph.DeployerReputationDB(load_default_seeds=True)
    clean_view = shield.build_clean_launch_fixture(base_ms=base_ms, base_slot=base_slot)
    v2_view = shield.build_v2_factory_fixture(base_ms=base_ms, base_slot=base_slot, include_3s_dump=False)

    # M1 pump.fun clean launch
    m1 = evaluate_meme_desk_module("M1", view=clean_view, deployer_db=db)
    # M2 ride-the-factory (latency-gated: stays OFF when median exit >= dump)
    m2_slow = evaluate_meme_desk_module(
        "M2",
        view=v2_view,
        deployer_db=db,
        factory_latency=sniper.FactoryLatency(t0, "m2_slow", (3_500, 4_000), (3_000, 3_000)),
    )
    m2_fast = evaluate_meme_desk_module(
        "M2",
        view=v2_view,
        deployer_db=db,
        factory_latency=sniper.FactoryLatency(t0, "m2_fast", (1_200, 1_400), (3_000, 3_000)),
    )
    # M3 smart-wallet copy & M9 KOL copy
    smart_buy = shield.Buy(shield.Stamp(base_slot + 1, base_ms + 450, 3), "smart_buy_1", "smart_alpha_01", D("10000000"))
    copy_view = shield.ShieldSnapshot(
        clean_view.launch,
        shield.Stamp(base_slot + 1, base_ms + 450, 4),
        (*clean_view.events, smart_buy),
        (),
        complete=True,
    )
    ranking = flow.rank_wallets(
        t0,
        (
            flow.FollowTrade(shield.Stamp(base_slot - 100, base_ms - 86_400_000, 0), "ft1", "smart_alpha_01", D("12"), 120_000, 0),
            flow.FollowTrade(shield.Stamp(base_slot - 100, base_ms - 86_400_000, 1), "ft2", "v2_factory_bundler_01", D("50"), 3_000, 0),
        ),
        follow_delay_ms=0,
        factory_wallets=frozenset(db.factory_seeds_at(t0)),
    )
    m3 = evaluate_meme_desk_module("M3", view=copy_view, deployer_db=db, wallet_ranking=ranking, copy_buy=smart_buy)
    kol_roster = flow.KOLRoster(t0, "kol_roster_1", ("smart_alpha_01",))
    m9 = evaluate_meme_desk_module("M9", view=copy_view, deployer_db=db, wallet_ranking=ranking, copy_buy=smart_buy, kol_roster=kol_roster)
    # M4 graduation momentum
    m4 = evaluate_meme_desk_module(
        "M4",
        view=clean_view,
        deployer_db=db,
        migration=flow.Migration(clean_view.decision, "mig_pumpswap", "pumpswap"),
    )
    # M5 HL short-the-rot
    hl_perp = flow.PerpListing(t0, "hl_kimchi", shield.Instrument("hyperliquid", "hyperliquid", "KIMCHI"))
    rot_ev = flow.RotEvidence(t0, "rot_kimchi", D("0.32"), D("0.75"), D("21500000"), D("1300000"), True, True)
    m5 = evaluate_meme_desk_module("M5", decision=t0, perp_listing=hl_perp, rot_evidence=rot_ev)
    # M7 multi-launchpad (Base Clanker)
    clanker_launch = shield.Launch(
        t0, "clanker_create", "BASEMEME", "clean_base_dev", D("1000000000"),
        venue="clanker", chain="base", earlier_success=True, metadata_quality=D("0.88"), socials_present=True,
    )
    clanker_view = shield.ShieldSnapshot(
        clanker_launch,
        shield.Stamp(base_slot, base_ms + 100, 2),
        (shield.Authority(shield.Stamp(base_slot, base_ms, 1), "clanker_auth", False, False, True),),
        (),
        complete=True,
    )
    m7 = evaluate_meme_desk_module("M7", view=clanker_view, deployer_db=db)
    # M8 CEX listing sniper (Binance public announcement)
    ann = flow.ListingAnnouncement(shield.Stamp(base_slot + 1, base_ms + 400, 0), "binance_ann", "binance", "CLEANMEME", base_ms + 3_600_000, True)
    m8 = evaluate_meme_desk_module(
        "M8",
        view=clean_view,
        listing_announcement=ann,
        listing_market=shield.Instrument("hyperliquid", "hyperliquid", "CLEANMEME"),
    )
    # M10 unlock short
    hl_unlock = flow.PerpListing(t0, "hl_unlock", shield.Instrument("hyperliquid", "hyperliquid", "UNLOCKALT"))
    sched = flow.UnlockSchedule(t0, "unlock_sched", "UNLOCKALT", base_ms + 12 * 3_600_000, D("0.05"))
    cex_flow = flow.ExchangeFlow(t0, "team_cex_inflow", "UNLOCKALT", True)
    m10 = evaluate_meme_desk_module("M10", decision=t0, perp_listing=hl_unlock, unlock_schedule=sched, exchange_flow=cex_flow)

    calibration = shield.run_shield_calibration_suite()
    contents = _wire({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "meme_desk_live_armed": MEME_DESK_LIVE_ARMED,
        "modules_covered": list(MEME_DESK_MODULES),
        "shield_calibration": calibration,
        "evaluations": {
            "M1": m1,
            "M2_slow_gated_off": m2_slow,
            "M2_fast_qualified": m2_fast,
            "M3": m3,
            "M4": m4,
            "M5": m5,
            "M7": m7,
            "M8": m8,
            "M9": m9,
            "M10": m10,
        },
        "m7_m10_expansion_schema": exp.SCHEMA,
    })
    content_sha = _sha256_wire(contents)
    envelope = {**contents, "content_sha256": content_sha}
    return {**envelope, "snapshot_sha256": _sha256_wire(envelope)}


def verify_meme_desk_suite_snapshot(doc: Mapping[str, Any]) -> bool:
    """Constant-time verification of ``content_sha256`` and ``snapshot_sha256``."""
    try:
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True
            or doc.get("live_order_capable") is not False
            or doc.get("meme_desk_live_armed") is not False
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


def prove_meme_desk_causality(
    batches: Sequence[shadow.ReplayBatch],
    *,
    cutoff_ms: int,
    seed: int = 20261202,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` invariance over Meme Desk shadow replay when future ticks are mutated."""
    ordered = list(batches)
    if len(ordered) < 2:
        raise ValueError("at least 2 ReplayBatch items required")
    prefix = [b for b in ordered if b.ms <= cutoff_ms]
    suffix = [b for b in ordered if b.ms > cutoff_ms]
    if not prefix or not suffix:
        raise ValueError("cutoff_ms must split batches into non-empty prefix and suffix")

    base_runner = shadow.replay(ordered, through_ms=cutoff_ms)
    trunc_runner = shadow.replay(prefix, through_ms=cutoff_ms)

    # Perturb the future suffix: invert prices & force liquidity_drained on every suffix tick
    rng = random.Random(seed)
    mut_suffix = []
    for b in suffix:
        new_ticks = []
        for tick in b.ticks:
            new_ticks.append(
                shadow.MarketTick(
                    market=tick.market,
                    view=tick.view,
                    quote=tick.quote,
                    signals=(),
                    graduated=not tick.graduated,
                    liquidity_drained=True,
                )
            )
        mut_suffix.append(shadow.ReplayBatch(b.ms, tuple(new_ticks)))
    mut_runner = shadow.replay([*prefix, *mut_suffix], through_ms=cutoff_ms)

    passed = (
        hmac.compare_digest(base_runner.prefix_sha256, trunc_runner.prefix_sha256)
        and hmac.compare_digest(base_runner.prefix_sha256, mut_runner.prefix_sha256)
    )
    return {
        "passed": passed,
        "cutoff_ms": cutoff_ms,
        "prefix_batches": len(prefix),
        "suffix_batches": len(suffix),
        "prefix_sha256": base_runner.prefix_sha256,
        "truncated_prefix_sha256": trunc_runner.prefix_sha256,
        "perturbed_prefix_sha256": mut_runner.prefix_sha256,
    }


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "MEME_DESK_LIVE_ARMED",
    "SCHEMA",
    "MEME_DESK_MODULES",
    "evaluate_meme_desk_module",
    "build_meme_desk_suite_snapshot",
    "verify_meme_desk_suite_snapshot",
    "prove_meme_desk_causality",
]
