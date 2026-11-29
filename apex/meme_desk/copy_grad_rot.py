"""Causal wallet-copy, migration, listing and supply-pressure trade signals."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from apex.meme_desk.sniper_engine import TradeSignal
from apex.meme_shield import (
    D, ZERO, BundlerReport, Buy, Instrument, Observation, ShieldSnapshot, Stamp,
    WashReport, copy_excluded_wallets, evaluate_exit_triggers, number, require_causal,
)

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
    kol_roster: KOLRoster | None = None,
) -> TradeSignal | None:
    decision = view.decision
    require_causal(decision, buy, *((kol_roster,) if kol_roster else ()))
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
