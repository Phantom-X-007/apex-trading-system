"""Section 14C B — Unified Hyperliquid + Solana `copy_book` (#284), `whale_exit` (#281), M3 & M9 Wallet Vetting Engine.

Pure Lane A research / shadow vetting & signal engine (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero `apex.live`, network, or key imports.

Background (`docs/APEX_MASTER_STRATEGY.md` Section 2B M3/M9, Section 11 O2 & Section 14C §B):
  - `copy_book` / `copy_random` (HL_EDGE Cluster 284) and `whale_exit` (HL_EDGE Cluster 281)
    share the exact same core problem as Solana Meme Desk M3 (Smart-Wallet Copy) and M9
    (KOL-Wallet Copy): identify genuinely skilled, followable wallets whose edge survives
    **at our real execution follow delay** (`follow_delay_s` on Hyperliquid, `follow_delay_slots`
    on Solana), while hard-excluding factory deployers, same-block bundlers, wash-traders,
    and single-lucky-lottery-ticket outliers.
  - Emits:
      1. `copy_book` target weights with weekly rotation (`7d`) + matched-delay
         `copy_random` control weights & spread statistics.
      2. `whale_exit` early-distribution exit triggers feeding both Hyperliquid O2 /
         `stack_core` overlay AND Solana M3/M9 instant exit ladders.
      3. Strict `prefix_sha256` causality invariance proofs & deterministic `snapshot_sha256`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

# --------------------------------------------------------------------------- safety flags
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.wallet_vetting_unified.v1"

# --------------------------------------------------------------------------- constants
D = Decimal
ZERO = D("0")
ONE = D("1")
HUNDRED = D("100")
WEIGHT_QUANT = D("0.00000001")
STAT_QUANT = D("0.000001")

CHAIN_HYPERLIQUID: str = "hyperliquid"
CHAIN_SOLANA: str = "solana"
VALID_CHAINS: frozenset[str] = frozenset({CHAIN_HYPERLIQUID, CHAIN_SOLANA})
VALID_SIDES: frozenset[str] = frozenset({"long", "short"})

MS_PER_SECOND: int = 1_000
MS_PER_HOUR: int = 3_600_000
MS_PER_DAY: int = 86_400_000
SOLANA_SLOT_SECONDS: Decimal = D("0.4")

DEFAULT_CONTROL_SEED: int = 20261129


# --------------------------------------------------------------------------- helpers
def _require_decimal(value: object, name: str, *, positive: bool = False, non_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite, got {value}")
    if positive and value <= ZERO:
        raise ValueError(f"{name} must be > 0, got {value}")
    if non_negative and value < ZERO:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _require_nonempty_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_nonneg_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _canonical_json(obj: object) -> str:
    def _encode(x: object) -> object:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError("non-finite Decimal cannot be hashed")
            return str(x)
        if isinstance(x, dict):
            return {str(k): _encode(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_encode(v) for v in x]
        return x

    return json.dumps(_encode(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(obj: object) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _median_decimal(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return ZERO
    s = sorted(values)
    m = len(s)
    mid = m // 2
    if m % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / D("2")


# --------------------------------------------------------------------------- data models
@dataclass(frozen=True)
class WalletVettingConfig:
    """Unified cross-chain vetting, follow-delay, rotation & whale-exit rules."""

    chain: str = CHAIN_HYPERLIQUID
    # Real execution follow delay requirements
    follow_delay_s: Decimal = D("3600")      # HL copy_book hourly snapshot delay (3600s); Solana ~0.8s
    follow_delay_slots: int = 0              # Solana Jito/gRPC slot delay (e.g. 1-2 slots); HL 0
    # Adversarial hard-exclusion gates
    factory_max_launches_30d: int = 20       # Master Strategy §2: >= 20 launches/30d -> factory
    max_wash_ratio: Decimal = D("0.10")
    # Anti-lottery & consistency gates
    min_distinct_trades: int = 12
    min_distinct_assets: int = 3
    max_single_trade_pnl_share: Decimal = D("0.35")
    # Realized + delayed performance gates
    min_realized_pnl_usd: Decimal = D("100")
    min_win_rate: Decimal = D("0.45")
    min_profit_factor: Decimal = D("1.20")
    min_delayed_return_bps: Decimal = D("5.0")
    min_delayed_profit_factor: Decimal = D("1.15")
    min_hold_s: Decimal = D("7200")          # Must hold longer than our follow delay!
    # Risk & history gates (copy_book #284 parity)
    min_equity_usd: Decimal = D("10000")
    min_history_days: Decimal = D("30")
    max_drawdown: Decimal = D("0.30")
    max_daily_turnover: Decimal = D("1.50")
    # Portfolio construction & weekly rotation
    max_ranked_wallets: int = 25
    rotation_period_days: int = 7
    max_coin_leverage: Decimal = D("3.0")
    max_gross: Decimal = D("3.0")
    equal_weight_copy_book: bool = True
    # Control (`copy_random`)
    control_draws: int = 20
    control_seed: int = DEFAULT_CONTROL_SEED
    # `whale_exit` (#281 & Solana M3/M9)
    whale_exit_min_hl_holders: int = 5
    whale_exit_hl_cut_fraction: Decimal = D("0.50")
    whale_exit_cooldown_hours: int = 24
    whale_exit_solana_cut_fraction: Decimal = D("0.25")
    # Lookback window for causal trade scoring
    lookback_days: int = 90

    def __post_init__(self) -> None:
        if self.chain not in VALID_CHAINS:
            raise ValueError(f"unsupported chain {self.chain!r}; expected one of {sorted(VALID_CHAINS)}")
        _require_decimal(self.follow_delay_s, "follow_delay_s", non_negative=True)
        _require_nonneg_int(self.follow_delay_slots, "follow_delay_slots")
        if type(self.factory_max_launches_30d) is not int or self.factory_max_launches_30d < 1:
            raise ValueError("factory_max_launches_30d must be int >= 1")
        wr = _require_decimal(self.max_wash_ratio, "max_wash_ratio", non_negative=True)
        if wr > ONE:
            raise ValueError("max_wash_ratio must be <= 1")
        if type(self.min_distinct_trades) is not int or self.min_distinct_trades < 2:
            raise ValueError("min_distinct_trades must be int >= 2")
        if type(self.min_distinct_assets) is not int or self.min_distinct_assets < 1:
            raise ValueError("min_distinct_assets must be int >= 1")
        st = _require_decimal(self.max_single_trade_pnl_share, "max_single_trade_pnl_share", positive=True)
        if st >= ONE:
            raise ValueError("max_single_trade_pnl_share must be < 1")
        _require_decimal(self.min_realized_pnl_usd, "min_realized_pnl_usd", non_negative=True)
        mwr = _require_decimal(self.min_win_rate, "min_win_rate", non_negative=True)
        if mwr > ONE:
            raise ValueError("min_win_rate must be <= 1")
        _require_decimal(self.min_profit_factor, "min_profit_factor", positive=True)
        _require_decimal(self.min_delayed_return_bps, "min_delayed_return_bps")
        _require_decimal(self.min_delayed_profit_factor, "min_delayed_profit_factor", positive=True)
        _require_decimal(self.min_hold_s, "min_hold_s", non_negative=True)
        _require_decimal(self.min_equity_usd, "min_equity_usd", non_negative=True)
        _require_decimal(self.min_history_days, "min_history_days", non_negative=True)
        mdd = _require_decimal(self.max_drawdown, "max_drawdown", positive=True)
        if mdd > ONE:
            raise ValueError("max_drawdown must be <= 1")
        _require_decimal(self.max_daily_turnover, "max_daily_turnover", positive=True)
        if type(self.max_ranked_wallets) is not int or self.max_ranked_wallets < 1:
            raise ValueError("max_ranked_wallets must be int >= 1")
        if type(self.rotation_period_days) is not int or self.rotation_period_days < 1:
            raise ValueError("rotation_period_days must be int >= 1")
        _require_decimal(self.max_coin_leverage, "max_coin_leverage", positive=True)
        _require_decimal(self.max_gross, "max_gross", positive=True)
        if type(self.control_draws) is not int or self.control_draws < 1:
            raise ValueError("control_draws must be int >= 1")
        if type(self.whale_exit_min_hl_holders) is not int or self.whale_exit_min_hl_holders < 1:
            raise ValueError("whale_exit_min_hl_holders must be int >= 1")
        hl_cut = _require_decimal(self.whale_exit_hl_cut_fraction, "whale_exit_hl_cut_fraction", positive=True)
        if hl_cut > ONE:
            raise ValueError("whale_exit_hl_cut_fraction must be <= 1")
        sol_cut = _require_decimal(self.whale_exit_solana_cut_fraction, "whale_exit_solana_cut_fraction", positive=True)
        if sol_cut > ONE:
            raise ValueError("whale_exit_solana_cut_fraction must be <= 1")
        if type(self.whale_exit_cooldown_hours) is not int or self.whale_exit_cooldown_hours < 0:
            raise ValueError("whale_exit_cooldown_hours must be int >= 0")
        if type(self.lookback_days) is not int or self.lookback_days < 1:
            raise ValueError("lookback_days must be int >= 1")

    @classmethod
    def hyperliquid_default(cls) -> "WalletVettingConfig":
        """Canonical config for HL `copy_book` (#284) & `whale_exit` (#281)."""
        return cls(
            chain=CHAIN_HYPERLIQUID,
            follow_delay_s=D("3600"),
            follow_delay_slots=0,
            min_hold_s=D("7200"),
            min_equity_usd=D("10000"),
            min_history_days=D("60"),
            max_daily_turnover=D("1.0"),
            max_coin_leverage=D("3.0"),
            max_gross=D("3.0"),
        )

    @classmethod
    def solana_meme_default(cls) -> "WalletVettingConfig":
        """Canonical config for Solana Meme Desk M3 (Smart-Wallet Copy) & M9 (KOL Copy)."""
        return cls(
            chain=CHAIN_SOLANA,
            follow_delay_s=D("0.8"),
            follow_delay_slots=2,
            min_distinct_trades=12,
            min_distinct_assets=4,
            min_hold_s=D("30"),              # Excludes 3-second factory dumps!
            min_equity_usd=D("2000"),
            min_history_days=D("14"),
            max_drawdown=D("0.40"),
            max_daily_turnover=D("10.0"),
            max_coin_leverage=D("1.0"),      # Spot DEX: 1x unlevered
            max_gross=D("1.0"),
            min_delayed_return_bps=D("25.0"),
        )


@dataclass(frozen=True)
class WalletTrade:
    """Single closed historical trade with real follow-delay net return measurement."""

    trade_id: str
    wallet: str
    chain: str
    asset: str
    side: str
    entry_ts_ms: int
    exit_ts_ms: int
    entry_slot: int
    exit_slot: int
    notional_usd: Decimal
    realized_pnl_usd: Decimal
    delayed_return_bps: Decimal
    measured_delay_s: Decimal
    measured_delay_slots: int = 0
    is_bundle_entry: bool = False
    is_circular_wash: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.trade_id, "trade_id")
        _require_nonempty_str(self.wallet, "wallet")
        if self.chain not in VALID_CHAINS:
            raise ValueError(f"invalid chain: {self.chain!r}")
        _require_nonempty_str(self.asset, "asset")
        if self.side not in VALID_SIDES:
            raise ValueError(f"invalid side: {self.side!r}")
        _require_nonneg_int(self.entry_ts_ms, "entry_ts_ms")
        _require_nonneg_int(self.exit_ts_ms, "exit_ts_ms")
        if self.exit_ts_ms < self.entry_ts_ms:
            raise ValueError("exit_ts_ms cannot precede entry_ts_ms")
        _require_nonneg_int(self.entry_slot, "entry_slot")
        _require_nonneg_int(self.exit_slot, "exit_slot")
        if self.exit_slot < self.entry_slot:
            raise ValueError("exit_slot cannot precede entry_slot")
        _require_decimal(self.notional_usd, "notional_usd", positive=True)
        _require_decimal(self.realized_pnl_usd, "realized_pnl_usd")
        _require_decimal(self.delayed_return_bps, "delayed_return_bps")
        _require_decimal(self.measured_delay_s, "measured_delay_s", non_negative=True)
        _require_nonneg_int(self.measured_delay_slots, "measured_delay_slots")
        if type(self.is_bundle_entry) is not bool or type(self.is_circular_wash) is not bool:
            raise ValueError("bundle/wash flags must be bool")

    @property
    def hold_seconds(self) -> Decimal:
        return D(self.exit_ts_ms - self.entry_ts_ms) / D(MS_PER_SECOND)


@dataclass(frozen=True)
class WalletIntegrityProfile:
    """Point-in-time risk, history, and adversarial-graph profile of one wallet."""

    wallet: str
    chain: str
    as_of_ts_ms: int
    account_equity_usd: Decimal
    history_days: Decimal
    max_drawdown: Decimal
    daily_turnover: Decimal
    tokens_deployed_30d: int = 0
    in_factory_network: bool = False
    same_block_bundle_count: int = 0
    bundler_cluster_linked: bool = False
    wash_trade_ratio: Decimal = ZERO
    martingale_or_dangerous: bool = False
    is_hlp_or_protocol_vault: bool = False
    is_kol_wallet: bool = False
    auto_stopped: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.wallet, "wallet")
        if self.chain not in VALID_CHAINS:
            raise ValueError(f"invalid chain: {self.chain!r}")
        _require_nonneg_int(self.as_of_ts_ms, "as_of_ts_ms")
        _require_decimal(self.account_equity_usd, "account_equity_usd", non_negative=True)
        _require_decimal(self.history_days, "history_days", non_negative=True)
        mdd = _require_decimal(self.max_drawdown, "max_drawdown", non_negative=True)
        if mdd > ONE:
            raise ValueError("max_drawdown must be <= 1")
        _require_decimal(self.daily_turnover, "daily_turnover", non_negative=True)
        _require_nonneg_int(self.tokens_deployed_30d, "tokens_deployed_30d")
        _require_nonneg_int(self.same_block_bundle_count, "same_block_bundle_count")
        wr = _require_decimal(self.wash_trade_ratio, "wash_trade_ratio", non_negative=True)
        if wr > ONE:
            raise ValueError("wash_trade_ratio must be <= 1")
        for flag_name in (
            "in_factory_network",
            "bundler_cluster_linked",
            "martingale_or_dangerous",
            "is_hlp_or_protocol_vault",
            "is_kol_wallet",
            "auto_stopped",
        ):
            if type(getattr(self, flag_name)) is not bool:
                raise ValueError(f"{flag_name} must be bool")


@dataclass(frozen=True)
class WalletPositionSnapshot:
    """Causal point-in-time open position for a wallet on one asset."""

    wallet: str
    chain: str
    asset: str
    ts_ms: int
    slot: int
    signed_notional_usd: Decimal
    account_equity_usd: Decimal
    is_dex_sell_event: bool = False
    perp_listed_on_hl: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.wallet, "wallet")
        if self.chain not in VALID_CHAINS:
            raise ValueError(f"invalid chain: {self.chain!r}")
        _require_nonempty_str(self.asset, "asset")
        _require_nonneg_int(self.ts_ms, "ts_ms")
        _require_nonneg_int(self.slot, "slot")
        _require_decimal(self.signed_notional_usd, "signed_notional_usd")
        _require_decimal(self.account_equity_usd, "account_equity_usd", positive=True)
        if type(self.is_dex_sell_event) is not bool or type(self.perp_listed_on_hl) is not bool:
            raise ValueError("boolean flags must be bool")


@dataclass(frozen=True)
class VettedWalletScore:
    wallet: str
    chain: str
    route_tag: str
    is_kol_wallet: bool
    distinct_trades: int
    distinct_assets: int
    realized_pnl_usd: Decimal
    realized_pnl_ex_best_usd: Decimal
    top1_pnl_share: Decimal
    win_rate: Decimal
    profit_factor: Decimal
    median_hold_s: Decimal
    mean_delayed_return_bps: Decimal
    delayed_return_ex_best_bps: Decimal
    delayed_profit_factor: Decimal
    consistency_score: Decimal
    vet_score: Decimal

    def to_dict(self) -> Dict[str, object]:
        return {
            "wallet": self.wallet,
            "chain": self.chain,
            "route_tag": self.route_tag,
            "is_kol_wallet": self.is_kol_wallet,
            "distinct_trades": self.distinct_trades,
            "distinct_assets": self.distinct_assets,
            "realized_pnl_usd": str(self.realized_pnl_usd),
            "realized_pnl_ex_best_usd": str(self.realized_pnl_ex_best_usd),
            "top1_pnl_share": str(self.top1_pnl_share),
            "win_rate": str(self.win_rate),
            "profit_factor": str(self.profit_factor),
            "median_hold_s": str(self.median_hold_s),
            "mean_delayed_return_bps": str(self.mean_delayed_return_bps),
            "delayed_return_ex_best_bps": str(self.delayed_return_ex_best_bps),
            "delayed_profit_factor": str(self.delayed_profit_factor),
            "consistency_score": str(self.consistency_score),
            "vet_score": str(self.vet_score),
        }


@dataclass(frozen=True)
class VettingResult:
    chain: str
    decision_ts_ms: int
    follow_delay_s: Decimal
    follow_delay_slots: int
    eligible_universe: Tuple[str, ...]
    vetted: Tuple[VettedWalletScore, ...]
    excluded: Dict[str, Tuple[str, ...]]
    snapshot_sha256: str


@dataclass(frozen=True)
class CopyBookAllocation:
    chain: str
    decision_ts_ms: int
    rotation_due: bool
    active_cohort: Tuple[str, ...]
    cohort_routes: Dict[str, str]
    wallet_weights: Dict[str, Decimal]
    target_asset_weights: Dict[str, Decimal]
    gross_exposure: Decimal
    control_random_cohorts: Tuple[Tuple[str, ...], ...]
    control_asset_weights: Dict[str, Decimal]
    vetted_mean_delayed_bps: Decimal
    control_mean_delayed_bps: Decimal
    alpha_vs_random_bps: Decimal
    snapshot_sha256: str


@dataclass(frozen=True)
class WhaleExitTrigger:
    trigger_id: str
    chain: str
    asset: str
    ts_ms: int
    side: str                     # "long_exit" or "short_cover"
    distribution_fraction: Decimal
    active_holders_prev: int
    triggering_wallets: Tuple[str, ...]
    severity: str                 # "HIGH" or "CRITICAL"
    action_recommendation: str
    downstream_targets: Tuple[str, ...]

    def to_dict(self) -> Dict[str, object]:
        return {
            "trigger_id": self.trigger_id,
            "chain": self.chain,
            "asset": self.asset,
            "ts_ms": self.ts_ms,
            "side": self.side,
            "distribution_fraction": str(self.distribution_fraction),
            "active_holders_prev": self.active_holders_prev,
            "triggering_wallets": list(self.triggering_wallets),
            "severity": self.severity,
            "action_recommendation": self.action_recommendation,
            "downstream_targets": list(self.downstream_targets),
        }


# --------------------------------------------------------------------------- core vetting engine
def _profit_factor(values: Sequence[Decimal]) -> Decimal:
    gross_win = sum((v for v in values if v > ZERO), ZERO)
    gross_loss = sum((-v for v in values if v < ZERO), ZERO)
    if gross_win <= ZERO:
        return ZERO
    if gross_loss == ZERO:
        return D("10.000000")  # Finite cap when all trades win
    return min(D("10.000000"), (gross_win / gross_loss).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN))


def _route_tag_for(chain: str, is_kol: bool) -> str:
    if chain == CHAIN_HYPERLIQUID:
        return "HL_COPY_BOOK_284"
    return "SOLANA_M9_KOL_COPY" if is_kol else "SOLANA_M3_SMART_COPY"


def vet_wallets(
    profiles: Sequence[WalletIntegrityProfile],
    trades: Sequence[WalletTrade],
    *,
    decision_ts_ms: int,
    config: WalletVettingConfig = WalletVettingConfig.hyperliquid_default(),
    strict_causal: bool = True,
) -> VettingResult:
    """Causally vet and rank wallets for `config.chain` as of `decision_ts_ms`."""
    _require_nonneg_int(decision_ts_ms, "decision_ts_ms")

    # Deduplicate & validate profiles
    profile_map: Dict[str, WalletIntegrityProfile] = {}
    for prof in profiles:
        if prof.chain != config.chain:
            continue
        if prof.as_of_ts_ms > decision_ts_ms:
            if strict_causal:
                raise ValueError(f"future profile for wallet {prof.wallet}: {prof.as_of_ts_ms} > {decision_ts_ms}")
            continue
        if prof.wallet in profile_map:
            raise ValueError(f"duplicate profile for wallet {prof.wallet}")
        profile_map[prof.wallet] = prof

    # Deduplicate & group causal trades within lookback window
    lookback_start_ms = max(0, decision_ts_ms - config.lookback_days * MS_PER_DAY)
    seen_trade_ids: Set[str] = set()
    trades_by_wallet: Dict[str, List[WalletTrade]] = defaultdict(list)
    for tr in trades:
        if tr.trade_id in seen_trade_ids:
            raise ValueError(f"duplicate trade_id: {tr.trade_id}")
        seen_trade_ids.add(tr.trade_id)
        if tr.chain != config.chain:
            continue
        if tr.exit_ts_ms > decision_ts_ms:
            if strict_causal:
                raise ValueError(f"future trade {tr.trade_id} exit {tr.exit_ts_ms} > {decision_ts_ms}")
            continue
        if tr.exit_ts_ms < lookback_start_ms:
            continue
        trades_by_wallet[tr.wallet].append(tr)

    # Eligible control universe: active non-protocol wallets meeting equity floor
    eligible_universe = sorted(
        w
        for w, prof in profile_map.items()
        if not prof.is_hlp_or_protocol_vault and prof.account_equity_usd >= config.min_equity_usd
    )

    vetted_list: List[VettedWalletScore] = []
    excluded: Dict[str, Tuple[str, ...]] = {}

    for wallet in sorted(profile_map):
        prof = profile_map[wallet]
        w_trades = sorted(trades_by_wallet.get(wallet, []), key=lambda t: (t.exit_ts_ms, t.trade_id))
        reasons: List[str] = []

        # 1. Hard adversarial exclusions (factory, bundler, wash, dangerous/protocol)
        if prof.is_hlp_or_protocol_vault:
            reasons.append("EXCLUDED_PROTOCOL_OR_HLP_VAULT")
        if prof.martingale_or_dangerous:
            reasons.append("EXCLUDED_DANGEROUS_MARTINGALE")
        if prof.auto_stopped:
            reasons.append("EXCLUDED_AUTO_STOPPED")
        if prof.tokens_deployed_30d >= config.factory_max_launches_30d or prof.in_factory_network:
            reasons.append("EXCLUDED_FACTORY_DEPLOYER")
        has_bundle_trade = any(t.is_bundle_entry for t in w_trades)
        if prof.same_block_bundle_count > 0 or prof.bundler_cluster_linked or has_bundle_trade:
            reasons.append("EXCLUDED_BUNDLER")
        wash_trade_frac = (
            D(sum(1 for t in w_trades if t.is_circular_wash)) / D(len(w_trades)) if w_trades else ZERO
        )
        if prof.wash_trade_ratio > config.max_wash_ratio or wash_trade_frac > config.max_wash_ratio:
            reasons.append("EXCLUDED_WASH_TRADER")

        # 2. Risk, equity, history & turnover floors
        if prof.account_equity_usd < config.min_equity_usd:
            reasons.append("EXCLUDED_LOW_EQUITY")
        if prof.history_days < config.min_history_days:
            reasons.append("EXCLUDED_SHORT_HISTORY")
        if prof.max_drawdown > config.max_drawdown:
            reasons.append("EXCLUDED_EXCESS_DRAWDOWN")
        if prof.daily_turnover > config.max_daily_turnover:
            reasons.append("EXCLUDED_EXCESS_TURNOVER")

        # 3. Minimum distinct trades & distinct assets (anti-sample-of-one)
        n_trades = len(w_trades)
        distinct_assets = len({t.asset for t in w_trades})
        if n_trades < config.min_distinct_trades:
            reasons.append("EXCLUDED_INSUFFICIENT_TRADES")
        if distinct_assets < config.min_distinct_assets:
            reasons.append("EXCLUDED_INSUFFICIENT_ASSETS")

        if reasons:
            excluded[wallet] = tuple(reasons)
            continue

        # 4. Real follow-delay measurement adequacy (fail-closed if measured delay < our real delay!)
        if config.chain == CHAIN_HYPERLIQUID:
            if any(t.measured_delay_s < config.follow_delay_s for t in w_trades):
                reasons.append("EXCLUDED_DELAY_UNMEASURED_FOR_REAL_LAG")
        else:
            if any(
                t.measured_delay_slots < config.follow_delay_slots or t.measured_delay_s < config.follow_delay_s
                for t in w_trades
            ):
                reasons.append("EXCLUDED_DELAY_UNMEASURED_FOR_REAL_LAG")

        # 5. Compute exact realized & delayed performance metrics
        pnls = [t.realized_pnl_usd for t in w_trades]
        delayed_bps = [t.delayed_return_bps for t in w_trades]
        holds_s = [t.hold_seconds for t in w_trades]

        total_pnl = sum(pnls, ZERO)
        pos_pnl_sum = sum((p for p in pnls if p > ZERO), ZERO)
        best_pnl = max(pnls)
        pnl_ex_best = total_pnl - best_pnl
        top1_share = (best_pnl / pos_pnl_sum) if pos_pnl_sum > ZERO else ONE

        wins = sum(1 for p in pnls if p > ZERO)
        win_rate = (D(wins) / D(n_trades)).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        pf = _profit_factor(pnls)
        med_hold_s = _median_decimal(holds_s).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)

        mean_del_bps = (sum(delayed_bps, ZERO) / D(n_trades)).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        best_del_bps = max(delayed_bps)
        del_ex_best_bps = ((sum(delayed_bps, ZERO) - best_del_bps) / D(n_trades - 1)).quantize(
            STAT_QUANT, rounding=ROUND_HALF_EVEN
        )
        del_pf = _profit_factor(delayed_bps)

        # 6. Anti-lottery outlier checks (single lucky ticket MUST NOT pass!)
        if top1_share > config.max_single_trade_pnl_share or pnl_ex_best <= ZERO or del_ex_best_bps <= ZERO:
            reasons.append("EXCLUDED_LOTTERY_OUTLIER")

        # 7. Realized & delayed edge gates
        if total_pnl < config.min_realized_pnl_usd:
            reasons.append("EXCLUDED_LOW_REALIZED_PNL")
        if win_rate < config.min_win_rate:
            reasons.append("EXCLUDED_LOW_WIN_RATE")
        if pf < config.min_profit_factor:
            reasons.append("EXCLUDED_LOW_PROFIT_FACTOR")
        if med_hold_s < config.min_hold_s:
            reasons.append("EXCLUDED_HOLD_TOO_SHORT")
        if mean_del_bps < config.min_delayed_return_bps or del_pf < config.min_delayed_profit_factor:
            reasons.append("EXCLUDED_DELAY_DEGRADED")

        if reasons:
            excluded[wallet] = tuple(reasons)
            continue

        # 8. Deterministic composite score in exact Decimal
        consistency = max(ZERO, ONE - top1_share).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        # Normalize components to bounded [0, 100] scale
        delay_edge_term = min(D("40"), mean_del_bps / D("5"))
        pf_term = min(D("25"), del_pf * D("10"))
        wr_term = win_rate * D("20")
        cons_term = consistency * D("15")
        vet_score = (delay_edge_term + pf_term + wr_term + cons_term).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)

        vetted_list.append(
            VettedWalletScore(
                wallet=wallet,
                chain=config.chain,
                route_tag=_route_tag_for(config.chain, prof.is_kol_wallet),
                is_kol_wallet=prof.is_kol_wallet,
                distinct_trades=n_trades,
                distinct_assets=distinct_assets,
                realized_pnl_usd=total_pnl.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
                realized_pnl_ex_best_usd=pnl_ex_best.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
                top1_pnl_share=top1_share.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
                win_rate=win_rate,
                profit_factor=pf,
                median_hold_s=med_hold_s,
                mean_delayed_return_bps=mean_del_bps,
                delayed_return_ex_best_bps=del_ex_best_bps,
                delayed_profit_factor=del_pf,
                consistency_score=consistency,
                vet_score=vet_score,
            )
        )

    vetted_list.sort(
        key=lambda row: (-row.vet_score, -row.mean_delayed_return_bps, -row.realized_pnl_usd, row.wallet)
    )
    vetted_capped = tuple(vetted_list[: config.max_ranked_wallets])

    payload = {
        "schema": SCHEMA,
        "chain": config.chain,
        "decision_ts_ms": decision_ts_ms,
        "follow_delay_s": config.follow_delay_s,
        "follow_delay_slots": config.follow_delay_slots,
        "eligible_universe": eligible_universe,
        "vetted": [v.to_dict() for v in vetted_capped],
        "excluded": {k: list(v) for k, v in sorted(excluded.items())},
    }
    return VettingResult(
        chain=config.chain,
        decision_ts_ms=decision_ts_ms,
        follow_delay_s=config.follow_delay_s,
        follow_delay_slots=config.follow_delay_slots,
        eligible_universe=tuple(eligible_universe),
        vetted=vetted_capped,
        excluded=dict(sorted(excluded.items())),
        snapshot_sha256=_sha256_canonical(payload),
    )


# --------------------------------------------------------------------------- copy_book & copy_random control
def _aggregate_cohort_weights(
    cohort: Sequence[str],
    wallet_weights: Mapping[str, Decimal],
    snapshots: Sequence[WalletPositionSnapshot],
    *,
    decision_ts_ms: int,
    config: WalletVettingConfig,
) -> Dict[str, Decimal]:
    """Compute causal, delay-aligned, leverage-clipped aggregate asset weights for `cohort`."""
    if not cohort:
        return {}
    delay_ms = int(config.follow_delay_s * D(MS_PER_SECOND))
    max_allowed_ts = decision_ts_ms - delay_ms
    cohort_set = set(cohort)

    # Latest causal position snapshot per (wallet, asset) strictly at or before `decision_ts_ms - delay_ms`
    latest: Dict[Tuple[str, str], WalletPositionSnapshot] = {}
    for snap in snapshots:
        if snap.chain != config.chain or snap.wallet not in cohort_set:
            continue
        if snap.ts_ms > decision_ts_ms:
            raise ValueError(f"future position snapshot for {snap.wallet} at {snap.ts_ms} > {decision_ts_ms}")
        if snap.ts_ms > max_allowed_ts:
            continue  # Strictly enforce real follow delay!
        key = (snap.wallet, snap.asset)
        prev = latest.get(key)
        if prev is None or snap.ts_ms > prev.ts_ms or (snap.ts_ms == prev.ts_ms and snap.slot > prev.slot):
            latest[key] = snap

    # Per-wallet leverage clipping + gross scaling
    per_wallet_assets: Dict[str, Dict[str, Decimal]] = defaultdict(dict)
    for (w, asset), snap in latest.items():
        lev = snap.signed_notional_usd / snap.account_equity_usd
        if lev > config.max_coin_leverage:
            lev = config.max_coin_leverage
        elif lev < -config.max_coin_leverage:
            lev = -config.max_coin_leverage
        if lev != ZERO:
            per_wallet_assets[w][asset] = lev

    agg: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    for w in cohort:
        alloc = wallet_weights.get(w, ZERO)
        if alloc <= ZERO:
            continue
        legs = per_wallet_assets.get(w, {})
        if not legs:
            continue
        gross_w = sum((abs(v) for v in legs.values()), ZERO)
        scale = min(ONE, config.max_gross / gross_w) if gross_w > ZERO else ZERO
        for asset, lev in legs.items():
            agg[asset] += alloc * lev * scale

    out = {
        asset: val.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
        for asset, val in sorted(agg.items())
        if val.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN) != ZERO
    }
    return out


def build_copy_book_targets(
    vetting: VettingResult,
    snapshots: Sequence[WalletPositionSnapshot],
    trades: Sequence[WalletTrade],
    *,
    decision_ts_ms: int,
    config: WalletVettingConfig,
    previous_cohort: Optional[Sequence[str]] = None,
    last_rotation_ts_ms: Optional[int] = None,
) -> CopyBookAllocation:
    """Emit `copy_book` target weights with weekly rotation + `copy_random` matched-delay control."""
    _require_nonneg_int(decision_ts_ms, "decision_ts_ms")
    if vetting.chain != config.chain:
        raise ValueError("vetting chain does not match config chain")
    if vetting.decision_ts_ms > decision_ts_ms:
        raise ValueError("vetting result is from the future relative to decision_ts_ms")

    rotation_due = (
        last_rotation_ts_ms is None
        or previous_cohort is None
        or (decision_ts_ms - last_rotation_ts_ms) >= config.rotation_period_days * MS_PER_DAY
    )

    vetted_map = {v.wallet: v for v in vetting.vetted}
    if rotation_due:
        active_cohort = tuple(v.wallet for v in vetting.vetted)
    else:
        # Keep previous cohort between weekly rotations, immediately dropping any newly excluded wallet
        excluded_set = set(vetting.excluded.keys())
        active_cohort = tuple(w for w in (previous_cohort or ()) if w not in excluded_set)

    # Wallet-level capital share
    wallet_weights: Dict[str, Decimal] = {}
    if active_cohort:
        if config.equal_weight_copy_book:
            share = ONE / D(len(active_cohort))
            wallet_weights = {w: share.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN) for w in active_cohort}
        else:
            scores = {w: vetted_map[w].vet_score if w in vetted_map else ONE for w in active_cohort}
            tot = sum(scores.values(), ZERO)
            wallet_weights = {
                w: (scores[w] / tot).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN) for w in active_cohort
            }

    target_asset_weights = _aggregate_cohort_weights(
        active_cohort, wallet_weights, snapshots, decision_ts_ms=decision_ts_ms, config=config
    )
    gross = sum((abs(v) for v in target_asset_weights.values()), ZERO).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)

    # Matched-delay `copy_random` control: K draws of size `len(active_cohort)` from same eligible universe
    k = len(active_cohort)
    universe = list(vetting.eligible_universe)
    rng = random.Random(config.control_seed + int(decision_ts_ms // MS_PER_HOUR))
    draws: List[Tuple[str, ...]] = []
    ctrl_asset_sum: Dict[str, Decimal] = defaultdict(lambda: ZERO)

    # Precompute causal mean delayed bps per wallet for matched-delay alpha comparison
    lookback_start_ms = max(0, decision_ts_ms - config.lookback_days * MS_PER_DAY)
    w_delay_bps: Dict[str, List[Decimal]] = defaultdict(list)
    for tr in trades:
        if tr.chain == config.chain and lookback_start_ms <= tr.exit_ts_ms <= decision_ts_ms:
            w_delay_bps[tr.wallet].append(tr.delayed_return_bps)
    w_mean_del = {
        w: (sum(vals, ZERO) / D(len(vals))) for w, vals in w_delay_bps.items() if vals
    }

    draw_del_means: List[Decimal] = []
    if k > 0 and len(universe) >= k:
        for _ in range(config.control_draws):
            sample = tuple(sorted(rng.sample(universe, k)))
            draws.append(sample)
            eq_w = {w: ONE / D(k) for w in sample}
            draw_assets = _aggregate_cohort_weights(
                sample, eq_w, snapshots, decision_ts_ms=decision_ts_ms, config=config
            )
            for asset, val in draw_assets.items():
                ctrl_asset_sum[asset] += val
            sample_dels = [w_mean_del[w] for w in sample if w in w_mean_del]
            if sample_dels:
                draw_del_means.append(sum(sample_dels, ZERO) / D(len(sample_dels)))

    ctrl_asset_weights = {
        asset: (val / D(len(draws))).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
        for asset, val in sorted(ctrl_asset_sum.items())
        if draws and (val / D(len(draws))).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN) != ZERO
    }

    vetted_dels = [w_mean_del[w] for w in active_cohort if w in w_mean_del]
    vetted_mean_del = (
        (sum(vetted_dels, ZERO) / D(len(vetted_dels))).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        if vetted_dels
        else ZERO
    )
    control_mean_del = (
        (sum(draw_del_means, ZERO) / D(len(draw_del_means))).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        if draw_del_means
        else ZERO
    )
    alpha_vs_rand = (vetted_mean_del - control_mean_del).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)

    cohort_routes = {
        w: (vetted_map[w].route_tag if w in vetted_map else _route_tag_for(config.chain, False))
        for w in active_cohort
    }

    payload = {
        "schema": SCHEMA,
        "chain": config.chain,
        "decision_ts_ms": decision_ts_ms,
        "rotation_due": rotation_due,
        "active_cohort": list(active_cohort),
        "cohort_routes": cohort_routes,
        "wallet_weights": wallet_weights,
        "target_asset_weights": target_asset_weights,
        "gross_exposure": gross,
        "control_random_cohorts": [list(d) for d in draws],
        "control_asset_weights": ctrl_asset_weights,
        "vetted_mean_delayed_bps": vetted_mean_del,
        "control_mean_delayed_bps": control_mean_del,
        "alpha_vs_random_bps": alpha_vs_rand,
    }
    return CopyBookAllocation(
        chain=config.chain,
        decision_ts_ms=decision_ts_ms,
        rotation_due=rotation_due,
        active_cohort=active_cohort,
        cohort_routes=cohort_routes,
        wallet_weights=wallet_weights,
        target_asset_weights=target_asset_weights,
        gross_exposure=gross,
        control_random_cohorts=tuple(draws),
        control_asset_weights=ctrl_asset_weights,
        vetted_mean_delayed_bps=vetted_mean_del,
        control_mean_delayed_bps=control_mean_del,
        alpha_vs_random_bps=alpha_vs_rand,
        snapshot_sha256=_sha256_canonical(payload),
    )


# --------------------------------------------------------------------------- whale_exit triggers (HL O2 & Solana M3/M9)
def detect_whale_exit_triggers(
    vetted_wallets: Sequence[VettedWalletScore],
    prev_snapshots: Sequence[WalletPositionSnapshot],
    curr_snapshots: Sequence[WalletPositionSnapshot],
    *,
    decision_ts_ms: int,
    config: WalletVettingConfig,
    last_trigger_ts_by_asset: Optional[Mapping[str, int]] = None,
) -> Tuple[WhaleExitTrigger, ...]:
    """Detect early-distribution `whale_exit` triggers for HL (#281/O2) & Solana (M3/M9)."""
    _require_nonneg_int(decision_ts_ms, "decision_ts_ms")
    last_trig = dict(last_trigger_ts_by_asset or {})
    vetted_map = {v.wallet: v for v in vetted_wallets if v.chain == config.chain}
    if not vetted_map:
        return ()

    for snap in list(prev_snapshots) + list(curr_snapshots):
        if snap.ts_ms > decision_ts_ms:
            raise ValueError(f"future snapshot at {snap.ts_ms} > {decision_ts_ms}")

    prev_by_wallet: Dict[str, Dict[str, WalletPositionSnapshot]] = defaultdict(dict)
    curr_by_wallet: Dict[str, Dict[str, WalletPositionSnapshot]] = defaultdict(dict)
    for snap in prev_snapshots:
        if snap.chain == config.chain and snap.wallet in vetted_map:
            prev_by_wallet[snap.wallet][snap.asset] = snap
    for snap in curr_snapshots:
        if snap.chain == config.chain and snap.wallet in vetted_map:
            curr_by_wallet[snap.wallet][snap.asset] = snap

    triggers: List[WhaleExitTrigger] = []

    if config.chain == CHAIN_HYPERLIQUID:
        # Strict intersection of wallets observed in BOTH snapshots (prevents rotation/unread false exits!)
        common_wallets = sorted(set(prev_by_wallet.keys()) & set(curr_by_wallet.keys()))
        if not common_wallets:
            return ()
        n_common = D(len(common_wallets))
        all_assets = sorted({a for w in common_wallets for a in prev_by_wallet[w].keys()})
        cooldown_ms = config.whale_exit_cooldown_hours * MS_PER_HOUR

        for asset in all_assets:
            if asset in last_trig and (decision_ts_ms - last_trig[asset]) < cooldown_ms:
                continue
            prev_tilt = ZERO
            curr_tilt = ZERO
            holders_prev = 0
            sellers: List[str] = []

            for w in common_wallets:
                p_snap = prev_by_wallet[w].get(asset)
                c_snap = curr_by_wallet[w].get(asset)
                p_lev = ZERO
                c_lev = ZERO
                if p_snap is not None:
                    p_lev = max(
                        -config.max_coin_leverage,
                        min(config.max_coin_leverage, p_snap.signed_notional_usd / p_snap.account_equity_usd),
                    )
                if c_snap is not None:
                    c_lev = max(
                        -config.max_coin_leverage,
                        min(config.max_coin_leverage, c_snap.signed_notional_usd / c_snap.account_equity_usd),
                    )
                if p_lev != ZERO:
                    holders_prev += 1
                prev_tilt += p_lev
                curr_tilt += c_lev
                if (p_lev > ZERO and c_lev < p_lev) or (p_lev < ZERO and c_lev > p_lev):
                    sellers.append(w)

            prev_tilt = prev_tilt / n_common
            curr_tilt = curr_tilt / n_common
            if holders_prev < config.whale_exit_min_hl_holders or prev_tilt == ZERO:
                continue

            cut_keep = ONE - config.whale_exit_hl_cut_fraction
            if prev_tilt > ZERO and curr_tilt <= cut_keep * prev_tilt:
                side = "long_exit"
                dist_frac = min(ONE, (prev_tilt - curr_tilt) / prev_tilt)
                action = "CUT_CLUSTER_LONG_50PCT_AND_ALERT_O2"
            elif prev_tilt < ZERO and curr_tilt >= cut_keep * prev_tilt:
                side = "short_cover"
                dist_frac = min(ONE, (curr_tilt - prev_tilt) / abs(prev_tilt))
                action = "CUT_CLUSTER_SHORT_50PCT_AND_ALERT_O2"
            else:
                continue

            severity = "CRITICAL" if dist_frac >= D("0.75") else "HIGH"
            trig_id = _sha256_canonical([config.chain, asset, decision_ts_ms, side, sellers])[:16]
            triggers.append(
                WhaleExitTrigger(
                    trigger_id=f"wexit_hl_{trig_id}",
                    chain=CHAIN_HYPERLIQUID,
                    asset=asset,
                    ts_ms=decision_ts_ms,
                    side=side,
                    distribution_fraction=dist_frac.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
                    active_holders_prev=holders_prev,
                    triggering_wallets=tuple(sorted(sellers)),
                    severity=severity,
                    action_recommendation=action,
                    downstream_targets=(
                        "HL_WHALE_EXIT_281",
                        "HL_O2_LIQ_CASCADE_MAGNET_OR_VETO",
                        "HL_STACK_CORE_OVERLAY",
                    ),
                )
            )
    else:
        # Solana M3 / M9: instant exit trigger when ANY followed smart/KOL wallet dumps or cuts >= threshold
        all_assets = sorted(
            {a for d in prev_by_wallet.values() for a in d.keys()}
            | {a for d in curr_by_wallet.values() for a in d.keys()}
        )
        for asset in all_assets:
            sellers: List[str] = []
            max_cut = ZERO
            kol_selling = False
            perp_listed = False
            holders_prev = 0

            for w in sorted(vetted_map):
                p_snap = prev_by_wallet.get(w, {}).get(asset)
                c_snap = curr_by_wallet.get(w, {}).get(asset)
                p_notional = p_snap.signed_notional_usd if p_snap is not None else ZERO
                c_notional = c_snap.signed_notional_usd if c_snap is not None else ZERO
                if p_notional > ZERO:
                    holders_prev += 1
                if (p_snap and p_snap.perp_listed_on_hl) or (c_snap and c_snap.perp_listed_on_hl):
                    perp_listed = True

                dex_sell = bool(c_snap is not None and c_snap.is_dex_sell_event)
                cut_frac = ZERO
                if p_notional > ZERO and c_notional < p_notional:
                    cut_frac = min(ONE, (p_notional - c_notional) / p_notional)
                elif dex_sell:
                    cut_frac = ONE

                if dex_sell or cut_frac >= config.whale_exit_solana_cut_fraction:
                    sellers.append(w)
                    if cut_frac > max_cut:
                        max_cut = cut_frac
                    if vetted_map[w].is_kol_wallet:
                        kol_selling = True

            if not sellers:
                continue

            downstream = ["SOLANA_M3_INSTANT_EXIT"]
            if kol_selling:
                downstream.append("SOLANA_M9_KOL_INSTANT_EXIT")
            if perp_listed:
                downstream.append("HL_M5_SHORT_THE_ROT")
            severity = "CRITICAL" if (kol_selling or max_cut >= D("0.50") or len(sellers) >= 2) else "HIGH"
            trig_id = _sha256_canonical([config.chain, asset, decision_ts_ms, sellers])[:16]
            triggers.append(
                WhaleExitTrigger(
                    trigger_id=f"wexit_sol_{trig_id}",
                    chain=CHAIN_SOLANA,
                    asset=asset,
                    ts_ms=decision_ts_ms,
                    side="long_exit",
                    distribution_fraction=max_cut.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
                    active_holders_prev=max(holders_prev, len(sellers)),
                    triggering_wallets=tuple(sorted(sellers)),
                    severity=severity,
                    action_recommendation="INSTANT_FULL_EXIT_SOLANA_COPY",
                    downstream_targets=tuple(downstream),
                )
            )

    return tuple(triggers)


# --------------------------------------------------------------------------- causality proof
def verify_wallet_vetting_causality(
    profiles: Sequence[WalletIntegrityProfile],
    trades: Sequence[WalletTrade],
    *,
    cut_ts_ms: int,
    config: WalletVettingConfig,
) -> Dict[str, object]:
    """Prove prefix_sha256 invariance: injecting/mutating future trades after `cut_ts_ms` changes nothing at `cut_ts_ms`."""
    _require_nonneg_int(cut_ts_ms, "cut_ts_ms")
    base_res = vet_wallets(profiles, trades, decision_ts_ms=cut_ts_ms, config=config, strict_causal=False)

    # Inject adversarial future trades strictly after `cut_ts_ms` (including bundle & huge loss!)
    future_trades = list(trades)
    sample_wallets = sorted({p.wallet for p in profiles if p.chain == config.chain})
    for idx, w in enumerate(sample_wallets):
        future_trades.append(
            WalletTrade(
                trade_id=f"__future_perturbed_{idx}_{cut_ts_ms}",
                wallet=w,
                chain=config.chain,
                asset="FUTURE_PERTURB",
                side="long",
                entry_ts_ms=cut_ts_ms + 1_000,
                exit_ts_ms=cut_ts_ms + 10_000,
                entry_slot=9_999_000 + idx,
                exit_slot=9_999_010 + idx,
                notional_usd=D("50000"),
                realized_pnl_usd=D("-25000"),
                delayed_return_bps=D("-500"),
                measured_delay_s=config.follow_delay_s,
                measured_delay_slots=config.follow_delay_slots,
                is_bundle_entry=True,
                is_circular_wash=True,
            )
        )

    pert_res = vet_wallets(profiles, future_trades, decision_ts_ms=cut_ts_ms, config=config, strict_causal=False)
    later_base = vet_wallets(
        profiles, trades, decision_ts_ms=cut_ts_ms + 60_000, config=config, strict_causal=False
    )
    later_pert = vet_wallets(
        profiles, future_trades, decision_ts_ms=cut_ts_ms + 60_000, config=config, strict_causal=False
    )

    prefix_identical = hmac.compare_digest(base_res.snapshot_sha256, pert_res.snapshot_sha256)
    future_changed = not hmac.compare_digest(later_base.snapshot_sha256, later_pert.snapshot_sha256)
    return {
        "ok": bool(prefix_identical and (future_changed or not sample_wallets)),
        "cut_ts_ms": cut_ts_ms,
        "prefix_sha256_before": base_res.snapshot_sha256,
        "prefix_sha256_after": pert_res.snapshot_sha256,
        "prefix_identical": prefix_identical,
        "later_changed_after_perturbation": future_changed,
    }
