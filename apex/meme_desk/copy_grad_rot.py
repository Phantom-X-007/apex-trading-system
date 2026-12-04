"""Causal wallet-copy, migration, listing and supply-pressure trade signals."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Sequence

from apex.meme_desk.sniper_engine import TradeSignal, w33_is_drift_reference
from apex.sanctions_screen import SanctionsScreen
from apex.meme_shield import (
    D, ZERO, BundlerReport, Buy, Instrument, Observation, ShieldSnapshot, Stamp,
    WashReport, copy_excluded_wallets, digest, evaluate_exit_triggers, number, require_causal,
)

WAVE33_DESK_FUSED = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

_DAY = 86_400_000
_CEXES = frozenset({"binance", "upbit", "coinbase", "bybit", "okx"})


@dataclass(frozen=True)
class FollowTrade(Observation):
    wallet: str
    net_pnl_sol: Decimal
    hold_ms: int
    delay_ms: int


@dataclass(frozen=True)
class RankedWallet:
    wallet: str
    net_30d_sol: Decimal
    net_90d_sol: Decimal
    win_rate_90d: Decimal
    average_hold_ms: Decimal


@dataclass(frozen=True)
class WalletRanking:
    decision: Stamp
    follow_delay_ms: int
    wallets: tuple[RankedWallet, ...]


def rank_wallets(
    decision: Stamp, trades: tuple[FollowTrade, ...], *, follow_delay_ms: int,
    factory_wallets: frozenset[str] = frozenset(), bundler_wallets: frozenset[str] = frozenset(),
    limit: int = 25,
) -> WalletRanking:
    require_causal(decision, *trades)
    if not 20 <= limit <= 50 or follow_delay_ms < 0:
        raise ValueError("invalid wallet rank configuration")
    samples = defaultdict(list)
    refs = set()
    for trade in trades:
        if trade.ref in refs or not trade.wallet or trade.hold_ms < 0 or trade.delay_ms < 0:
            raise ValueError("invalid or duplicate follow sample")
        refs.add(trade.ref)
        number(abs(trade.net_pnl_sol))
        if (trade.wallet not in factory_wallets and trade.wallet not in bundler_wallets
                and trade.delay_ms == follow_delay_ms and decision.ms - trade.at.ms < 90 * _DAY):
            samples[trade.wallet].append(trade)
    ranked = []
    for wallet, history in samples.items():
        pnl_30d = sum((trade.net_pnl_sol for trade in history if decision.ms - trade.at.ms < 30 * _DAY), ZERO)
        pnl_90d = sum((trade.net_pnl_sol for trade in history), ZERO)
        if pnl_30d > ZERO and pnl_90d > ZERO:
            wins = sum(trade.net_pnl_sol > ZERO for trade in history)
            average_hold = D(sum(trade.hold_ms for trade in history)) / len(history)
            ranked.append(RankedWallet(wallet, pnl_30d, pnl_90d, D(wins) / len(history), average_hold))
    ranked.sort(key=lambda row: (-row.net_30d_sol, -row.net_90d_sol, -row.win_rate_90d,
                                 row.average_hold_ms, row.wallet))
    return WalletRanking(decision, follow_delay_ms, tuple(ranked[:limit]))


@dataclass(frozen=True)
class KOLRoster(Observation):
    wallets: tuple[str, ...]


def plan_wallet_copy(
    view: ShieldSnapshot, buy: Buy, ranking: WalletRanking, *,
    factory_blacklist: frozenset[str] = frozenset(), bundler_wallets: frozenset[str] = frozenset(),
    kol_roster: KOLRoster | None = None, sanctions: SanctionsScreen | None = None,
) -> TradeSignal | None:
    """Copy a ranked wallet's buy. `sanctions` (W62 A8): a copied wallet or token deployer (who earns creator fees) on the
    owner's OFAC SDN list refuses the copy."""
    decision = view.decision
    require_causal(decision, buy, *((kol_roster,) if kol_roster else ()))
    if sanctions is not None and sanctions.is_sanctioned(buy.buyer, view.launch.deployer):
        return None
    if not ranking.decision.available_by(decision):
        raise ValueError("future wallet ranking")
    report = evaluate_exit_triggers(view)
    if (not report.allowed or buy not in view.events or buy.own_fill
            or view.launch.deployer in factory_blacklist
            or buy.buyer in factory_blacklist | bundler_wallets or buy.bundle
            or decision.ms - ranking.decision.ms >= 7 * _DAY
            or not ranking.decision.available_by(buy.at)
            or buy.at.slot != decision.slot or decision.ms - buy.at.ms < ranking.follow_delay_ms
            or (kol_roster and (buy.buyer not in kol_roster.wallets or not kol_roster.available.available_by(buy.at)))
            or buy.buyer not in {wallet.wallet for wallet in ranking.wallets}
            or buy.buyer in copy_excluded_wallets(view)):
        return None
    return TradeSignal("M9" if kol_roster else "M3", view.launch.instrument, decision,
                       last_entry_slot=decision.slot, wallet=buy.buyer)


@dataclass(frozen=True)
class Migration(Observation):
    pool: str


def plan_graduation(
    view: ShieldSnapshot, migration: Migration, *, factory_blacklist: frozenset[str] = frozenset(),
) -> TradeSignal | None:
    require_causal(view.decision, migration)
    report = evaluate_exit_triggers(view)
    if (not report.allowed or view.launch.deployer in factory_blacklist
            or migration.pool not in {"pumpswap", "raydium"}
            or not view.launch.at.available_by(migration.at) or migration.at.slot != view.decision.slot
            or report.metrics.get("cluster_share", ZERO) > ZERO
            or report.metrics.get("concentration", D(1)) >= D(".30")):
        return None
    return TradeSignal("M4", view.launch.instrument, view.decision,
                       last_entry_slot=view.decision.slot, max_hold_ms=1_800_000)


@dataclass(frozen=True)
class PerpListing(Observation):
    market: Instrument
    active: bool = True


@dataclass(frozen=True)
class RotEvidence(Observation):
    top10_prior: Decimal
    top10_now: Decimal
    fdv: Decimal
    real_liquidity: Decimal
    whale_distributing: bool
    team_to_cex: bool


def _short_signal(
    decision: Stamp, listing: PerpListing, strategy: str, *,
    delta_multiplier: Decimal = D(1), close_at_ms: int | None = None,
) -> TradeSignal | None:
    require_causal(decision, listing)
    if not listing.active or listing.market.venue != "hyperliquid":
        return None
    return TradeSignal(strategy, listing.market, decision, side="short", max_hold_ms=_DAY,
                       stop_fraction=D(".05"), close_at_ms=close_at_ms,
                       size_multiplier=number(delta_multiplier, positive=True))


def plan_short_rot(
    decision: Stamp, listing: PerpListing, evidence: RotEvidence, *, delta_multiplier: Decimal = D(1),
) -> TradeSignal | None:
    require_causal(decision, listing, evidence)
    prior, current = number(evidence.top10_prior), number(evidence.top10_now)
    if max(prior, current) > 1:
        raise ValueError("holder shares exceed one")
    fdv = number(evidence.fdv)
    liquidity = number(evidence.real_liquidity, positive=True)
    if (evidence.whale_distributing and evidence.team_to_cex and current > max(prior, D(".35"))
            and fdv > 15 * liquidity):
        return _short_signal(decision, listing, "M5", delta_multiplier=delta_multiplier)
    return None


@dataclass(frozen=True)
class ListingAnnouncement(Observation):
    exchange: str
    asset: str
    opening_ms: int
    official: bool = True


def plan_listing(
    view: ShieldSnapshot, announcement: ListingAnnouncement, market: Instrument,
) -> TradeSignal | None:
    decision = view.decision
    require_causal(decision, announcement)
    if (announcement.exchange.lower() not in _CEXES or not announcement.official
            or announcement.asset != market.asset or market.asset != view.launch.asset
            or decision.ms - announcement.available.ms > 5_000
            or decision.ms >= announcement.opening_ms
            or not evaluate_exit_triggers(view).allowed):
        return None
    return TradeSignal("M8", market, decision, close_at_ms=announcement.opening_ms,
                       entry_timeout_ms=min(5_000 - (decision.ms - announcement.available.ms),
                                            announcement.opening_ms - decision.ms - 1))


@dataclass(frozen=True)
class UnlockSchedule(Observation):
    asset: str
    unlock_ms: int
    share_of_float: Decimal


@dataclass(frozen=True)
class ExchangeFlow(Observation):
    asset: str
    team_or_vc_to_cex: bool


def plan_unlock_short(
    decision: Stamp, listing: PerpListing, schedule: UnlockSchedule, flow: ExchangeFlow,
) -> TradeSignal | None:
    require_causal(decision, listing, schedule, flow)
    share = number(schedule.share_of_float)
    if share > 1:
        raise ValueError("unlock share exceeds one")
    if (listing.market.asset == schedule.asset == flow.asset and share >= D(".01")
            and 0 < schedule.unlock_ms - decision.ms <= _DAY and flow.team_or_vc_to_cex
            and 0 <= decision.ms - flow.at.ms <= _DAY):
        return _short_signal(decision, listing, "M10", close_at_ms=schedule.unlock_ms)
    return None


def plan_forensic_short(
    decision: Stamp, listing: PerpListing, evidence: WashReport | BundlerReport,
) -> TradeSignal | None:
    require_causal(decision, listing)
    if evidence.decision != decision:
        raise ValueError("forensic report must match decision watermark")
    if evidence.short_signal:
        if isinstance(evidence, WashReport):
            return _short_signal(decision, listing, "H1")
        return _short_signal(decision, listing, "H2", close_at_ms=evidence.estimated_exit_ms)
    return None


# Wave 33-G desk fusion: Bubblemap cluster share x G2 team/VC exchange inflow rot-short
# confluence (Coupling #12), wallet hit-rate exponential decay and the O4 self-defence veto.
WAVE33_FUSION_SCHEMA = "apex.meme_desk.copy_grad_rot.wave33g_fusion.v1"
W33_BUBBLEMAP_CLUSTER_TRIGGER = D(".30")       # strictly above 30% of supply in one wallet cluster
W33_G2_MIN_INFLOW_USD = D("250000")            # apex/fund/bubblemap_cluster_alpha.py FUSION_G2_* gates
W33_G2_MIN_INFLOW_VOL_RATIO = D(".05")
W33_G2_ROLES = frozenset({"TEAM", "VC"})
W33_EVIDENCE_MAX_AGE_MS = _DAY
W33_WALLET_HALF_LIFE_MS = 7 * _DAY
W33_MIN_DECAYED_HIT_RATE = D(".50")
_W33_WEIGHT_Q = D("1e-30")
_W33_RATE_Q = D("1e-18")
_W33_RISK_REDUCTION_ACTIONS = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})


@dataclass(frozen=True)
class BubblemapCluster(Observation):
    asset: str
    max_cluster_share: Decimal      # largest connected holder cluster, fraction of supply


@dataclass(frozen=True)
class TeamVcInflow(Observation):
    asset: str
    role: str
    exchange: str
    inflow_usd: Decimal
    daily_volume_usd: Decimal


def decayed_wallet_hit_rate(
    decision: Stamp, trades: tuple[FollowTrade, ...], wallet: str, *, half_life_ms: int = W33_WALLET_HALF_LIFE_MS,
) -> tuple[Decimal | None, Decimal]:
    """(hit rate, total weight) with each sample weighted ``0.5 ** (age_ms / half_life_ms)``.

    Ages are measured on the source clock of each trade against the decision; a future sample
    fails closed. ``None`` hit rate means the wallet has no causal samples.
    """
    require_causal(decision, *trades)
    if type(half_life_ms) is not int or half_life_ms <= 0:
        raise ValueError("half_life_ms must be a positive int")
    refs = set()
    weight_sum = win_weight = ZERO
    with localcontext() as ctx:
        ctx.prec = 50
        for trade in trades:
            if trade.ref in refs:
                raise ValueError("duplicate follow sample")
            refs.add(trade.ref)
            number(abs(trade.net_pnl_sol))
            if trade.wallet != wallet:
                continue
            # Fixed 1e-30 weights keep every sum exact, so equal-age wins and losses give exactly 1/2.
            weight = (D(".5") ** (D(decision.ms - trade.at.ms) / D(half_life_ms))).quantize(_W33_WEIGHT_Q)
            weight_sum += weight
            if trade.net_pnl_sol > ZERO:
                win_weight += weight
        if not weight_sum:
            return None, weight_sum
        return (win_weight / weight_sum).quantize(_W33_RATE_Q), weight_sum


@dataclass(frozen=True)
class RotFusion:
    allowed: bool
    action: str
    rot_short: TradeSignal | None
    reasons: tuple[str, ...] = ()
    cluster_share: Decimal | None = None
    cluster_over_30pct: bool = False
    g2_team_vc_inflow: bool = False
    inflow_to_volume: Decimal | None = None
    coupling_12_confluence: bool = False
    decayed_hit_rate: Decimal | None = None
    copy_size_multiplier: Decimal | None = None
    o4_veto: bool = False
    risk_reduction_immune: bool = False
    schema: str = WAVE33_FUSION_SCHEMA
    wave33_desk_fused: bool = WAVE33_DESK_FUSED
    paper_shadow_only: bool = True
    live_order_capable: bool = False

    @property
    def fusion_sha256(self) -> str:
        return digest(self)


def apply_wave33_desk_fusion(
    decision: Stamp, listing: PerpListing, *, cluster: BubblemapCluster, inflow: TeamVcInflow,
    delta_multiplier: Decimal = D(1), copy_wallet: str | None = None,
    wallet_samples: tuple[FollowTrade, ...] = (), half_life_ms: int = W33_WALLET_HALF_LIFE_MS,
    o4_self_defence_no_hold: bool = False, o4_vetoed_tokens: Sequence[str] = (),
    action: str | None = None, reduce_only: bool = False,
) -> RotFusion:
    """Wave 33-G rot-short fusion on a Hyperliquid meme/alt perp (Coupling #12: G2 x M5).

    * Confluence = Bubblemap max holder-cluster share strictly above 30% AND a G2 team/VC
      transfer to a listed CEX of at least $250k and 5% of daily volume, both on the listed
      asset and stamped within one day before the decision. Confluence emits an M5 short.
    * ``copy_wallet`` + ``wallet_samples`` price a copy trade by its exponentially decayed hit
      rate (half-life 7 days); below 50% the copy multiplier is zero.
    * O4: an APEX self-defence no-hold on this asset blocks every new position (no size in an
      attacked HL market). Drift references are refused. Risk reductions return first.
    """
    if type(reduce_only) is not bool:
        raise ValueError("reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise ValueError("action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS or reduce_only:
        return RotFusion(True, act if act in _W33_RISK_REDUCTION_ACTIONS else "REDUCE_ONLY", None,
                         ("RISK_REDUCTION_NEVER_BLOCKED",), risk_reduction_immune=True)
    if not isinstance(cluster, BubblemapCluster) or not isinstance(inflow, TeamVcInflow):
        raise ValueError("cluster and inflow must be BubblemapCluster and TeamVcInflow")
    if type(o4_self_defence_no_hold) is not bool:
        raise ValueError("o4_self_defence_no_hold must be a strict bool")
    if isinstance(o4_vetoed_tokens, (str, bytes)):
        raise ValueError("o4_vetoed_tokens must be a sequence of assets")
    if not isinstance(inflow.role, str) or not isinstance(inflow.exchange, str) or not isinstance(cluster.asset, str):
        raise ValueError("inflow role/exchange and cluster asset must be strings")
    refs = (listing.market.chain, listing.market.venue, listing.market.asset, inflow.exchange, copy_wallet)
    if any(w33_is_drift_reference(ref) for ref in refs):
        raise ValueError("DRIFT_PROTOCOL_HARD_BLOCKED: refused Drift reference in rot fusion")
    require_causal(decision, listing, cluster, inflow)
    asset = listing.market.asset
    if cluster.asset != asset or inflow.asset != asset:
        raise ValueError("cluster and inflow evidence must describe the listed asset")
    for evidence in (cluster, inflow):
        if decision.ms - evidence.at.ms > W33_EVIDENCE_MAX_AGE_MS:
            raise ValueError(f"stale evidence at decision: {evidence.ref}")
    share = number(cluster.max_cluster_share)
    if share > 1:
        raise ValueError("cluster share exceeds one")
    inflow_usd = number(inflow.inflow_usd)
    volume = number(inflow.daily_volume_usd, positive=True)
    number(delta_multiplier, positive=True)
    with localcontext() as ctx:
        ctx.prec = 50
        ratio = inflow_usd / volume
    over_30 = share > W33_BUBBLEMAP_CLUSTER_TRIGGER
    g2 = (inflow.role.upper() in W33_G2_ROLES and inflow.exchange.lower() in _CEXES
          and inflow_usd >= W33_G2_MIN_INFLOW_USD and ratio >= W33_G2_MIN_INFLOW_VOL_RATIO)
    confluence = over_30 and g2

    hit_rate = copy_mult = None
    if copy_wallet is not None:
        hit_rate, _ = decayed_wallet_hit_rate(decision, wallet_samples, copy_wallet, half_life_ms=half_life_ms)
        copy_mult = hit_rate if hit_rate is not None and hit_rate >= W33_MIN_DECAYED_HIT_RATE else ZERO

    o4 = o4_self_defence_no_hold or asset in set(o4_vetoed_tokens)
    reasons = []
    if o4:
        reasons.append("O4_APEX_SELF_DEFENCE_NO_HOLD")
        copy_mult = None if copy_mult is None else ZERO
    if not confluence:
        reasons.append("NO_COUPLING_12_CONFLUENCE")
    short = None if reasons else _short_signal(decision, listing, "M5", delta_multiplier=delta_multiplier)
    if not reasons and short is None:
        reasons.append("HL_PERP_NOT_ACTIVE")
    allowed = short is not None
    return RotFusion(allowed, "ENTER_ROT_SHORT_SHADOW" if allowed else ("BLOCKED_O4" if o4 else "NO_TRADE"), short,
                     tuple(reasons), share, over_30, g2, ratio, confluence, hit_rate, copy_mult, o4)
