"""
Throne OS — Universal Type Definitions.

Every strategy in the system — from Cluster 1 technical strategies to Cluster 5
MiroFish swarm intelligence — uses these shared types.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
import uuid


# ═══════════════════════════════════════════════════════
# ENUMS
# ═══════════════════════════════════════════════════════

class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class MarketType(str, Enum):
    CRYPTO = "crypto"
    FOREX = "forex"
    GOLD = "gold"


class Broker(str, Enum):
    BINANCE = "binance"
    BYBIT = "bybit"
    MT5 = "mt5"
    PAPER = "paper"


class Regime(str, Enum):
    TRENDING_UP = "TRENDING_UP"
    TRENDING_DOWN = "TRENDING_DOWN"
    RANGING = "RANGING"
    VOLATILE = "VOLATILE"
    LOW_LIQUIDITY = "LOW_LIQUIDITY"
    UNKNOWN = "UNKNOWN"


class StrategyStatus(str, Enum):
    ACTIVE = "active"          # Running and generating signals
    PAUSED = "paused"          # Manually paused by user
    KILLED = "killed"          # Auto-disabled by health monitor
    COOLDOWN = "cooldown"      # Temporarily paused after consecutive losses
    PAPER = "paper"            # Running in paper trading mode
    DISABLED = "disabled"      # Fully disabled


class HealthStatus(str, Enum):
    HEALTHY = "healthy"        # All metrics within bounds
    DEGRADING = "degrading"    # Some metrics declining
    CRITICAL = "critical"      # Kill switch threshold reached
    RECOVERING = "recovering"  # Was killed, backtest showing edge recovery


class TraceAction(str, Enum):
    SIGNAL_GENERATED = "SIGNAL_GENERATED"
    SIGNAL_REJECTED = "SIGNAL_REJECTED"
    RISK_GATE_PASSED = "RISK_GATE_PASSED"
    RISK_GATE_BLOCKED = "RISK_GATE_BLOCKED"
    TRADE_OPENED = "TRADE_OPENED"
    TRADE_CLOSED = "TRADE_CLOSED"
    STRATEGY_KILLED = "STRATEGY_KILLED"
    STRATEGY_RESUMED = "STRATEGY_RESUMED"
    PARAMETER_UPDATED = "PARAMETER_UPDATED"


# ═══════════════════════════════════════════════════════
# PARAMETER RANGE
# ═══════════════════════════════════════════════════════

@dataclass
class ParameterRange:
    """Defines a tunable parameter's bounds for optimization."""
    name: str
    min_val: float
    max_val: float
    step: Optional[float] = None
    current: Optional[float] = None
    param_type: str = "float"   # "float", "int", "bool"
    description: str = ""


# ═══════════════════════════════════════════════════════
# MARKET DATA
# ═══════════════════════════════════════════════════════

@dataclass
class MarketData:
    """Normalized market data fed to strategies."""
    pair: str                      # "BTC/USDT", "EUR/USD", "XAU/USD"
    timeframe: str                 # "15m", "1h", "4h", "1d"
    market: MarketType = MarketType.CRYPTO
    broker: Broker = Broker.BINANCE
    # OHLCV arrays (most recent last)
    opens: List[float] = field(default_factory=list)
    highs: List[float] = field(default_factory=list)
    lows: List[float] = field(default_factory=list)
    closes: List[float] = field(default_factory=list)
    volumes: List[float] = field(default_factory=list)
    timestamps: List[datetime] = field(default_factory=list)
    # Optional enrichment
    order_book: Optional[Dict[str, Any]] = None
    tick_data: Optional[List[Dict]] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def last_close(self) -> float:
        return self.closes[-1] if self.closes else float("nan")

    @property
    def last_high(self) -> float:
        return self.highs[-1] if self.highs else float("nan")

    @property
    def last_low(self) -> float:
        return self.lows[-1] if self.lows else float("nan")

    @property
    def bar_count(self) -> int:
        return len(self.closes)


# ═══════════════════════════════════════════════════════
# SIGNAL (Universal)
# ═══════════════════════════════════════════════════════

@dataclass
class Signal:
    """
    Universal signal output from any strategy.
    Every strategy — technical, LSTM, HFT, MiroFish — outputs this format.
    """
    strategy_id: str
    direction: Direction
    pair: str
    entry_price: float
    stop_loss: float
    take_profit: float
    confidence: float              # 0.0 to 1.0
    regime: Regime = Regime.UNKNOWN
    parameters_snapshot: Dict[str, Any] = field(default_factory=dict)
    reasoning: Dict[str, Any] = field(default_factory=dict)
    market: MarketType = MarketType.CRYPTO
    broker: Broker = Broker.BINANCE
    signal_id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self):
        # Clamp confidence to [0, 1]
        self.confidence = max(0.0, min(1.0, self.confidence))
        # Validate SL is on correct side of entry — flag invalid instead of
        # clamping to entry, which creates zero-risk-distance signals
        self._invalid = False
        if self.entry_price > 0 and self.stop_loss > 0:
            if self.direction == Direction.LONG and self.stop_loss >= self.entry_price:
                self._invalid = True
            elif self.direction == Direction.SHORT and self.stop_loss <= self.entry_price:
                self._invalid = True

    @property
    def risk_reward(self) -> float:
        sl_dist = abs(self.entry_price - self.stop_loss)
        tp_dist = abs(self.take_profit - self.entry_price)
        return tp_dist / sl_dist if sl_dist > 0 else 0.0

    @property
    def sl_distance_pct(self) -> float:
        return abs(self.entry_price - self.stop_loss) / self.entry_price * 100 if self.entry_price > 0 else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "strategy_id": self.strategy_id,
            "direction": self.direction.value,
            "pair": self.pair,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "confidence": round(self.confidence, 4),
            "risk_reward": round(self.risk_reward, 2),
            "regime": self.regime.value,
            "market": self.market.value,
            "broker": self.broker.value,
            "reasoning": self.reasoning,
            "parameters_snapshot": self.parameters_snapshot,
            "timestamp": self.timestamp.isoformat(),
        }


# ═══════════════════════════════════════════════════════
# DECISION TRACE
# ═══════════════════════════════════════════════════════

@dataclass
class DecisionTrace:
    """
    Complete decision trace for every signal/trade event.
    Non-negotiable: every trade must have a complete trace.
    """
    trace_id: str = field(default_factory=lambda: str(uuid.uuid4())[:16])
    strategy_id: str = ""
    action: TraceAction = TraceAction.SIGNAL_GENERATED
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Signal context
    signal: Optional[Dict[str, Any]] = None
    parameters_at_time: Dict[str, Any] = field(default_factory=dict)
    regime_at_time: str = "UNKNOWN"
    confidence_at_time: float = 0.0
    confidence_components: Dict[str, float] = field(default_factory=dict)
    # Risk gate
    risk_gate_results: Dict[str, Any] = field(default_factory=dict)
    # Backtest context
    backtest_metrics_at_time: Dict[str, float] = field(default_factory=dict)
    health_status_at_time: str = "healthy"
    # Execution
    fill_price: Optional[float] = None
    slippage: Optional[float] = None
    # Outcome (filled post-close)
    outcome: Optional[Dict[str, Any]] = None
    # Memory state
    memory_state: Dict[str, Any] = field(default_factory=dict)
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "strategy_id": self.strategy_id,
            "action": self.action.value,
            "timestamp": self.timestamp.isoformat(),
            "signal": self.signal,
            "parameters_at_time": self.parameters_at_time,
            "regime_at_time": self.regime_at_time,
            "confidence_at_time": round(float(self.confidence_at_time or 0), 4),
            "confidence_components": {k: (round(float(v), 4) if isinstance(v, (int, float)) else v) for k, v in self.confidence_components.items()},
            "risk_gate_results": self.risk_gate_results,
            "backtest_metrics_at_time": {k: (round(float(v), 4) if isinstance(v, (int, float)) else v) for k, v in self.backtest_metrics_at_time.items()},
            "health_status_at_time": self.health_status_at_time,
            "fill_price": self.fill_price,
            "slippage": round(float(self.slippage), 6) if self.slippage else None,
            "outcome": self.outcome,
            "memory_state": self.memory_state,
            "notes": self.notes,
        }


# ═══════════════════════════════════════════════════════
# ROLLING METRICS (per strategy)
# ═══════════════════════════════════════════════════════

@dataclass
class RollingMetrics:
    """Rolling performance metrics for a strategy (20-trade window)."""
    strategy_id: str = ""
    window_size: int = 20
    # Computed from trade history
    sharpe_ratio: float = 0.0
    sortino_ratio: float = 0.0
    win_rate: float = 0.0
    expectancy: float = 0.0      # avg_win * win_rate - avg_loss * loss_rate
    profit_factor: float = 0.0
    max_drawdown_pct: float = 0.0
    avg_r_multiple: float = 0.0
    consecutive_losses: int = 0
    consecutive_wins: int = 0
    trade_count: int = 0
    # Raw data
    recent_r_multiples: List[float] = field(default_factory=list)
    # Timestamps
    last_updated: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "sharpe_ratio": round(self.sharpe_ratio, 3),
            "sortino_ratio": round(self.sortino_ratio, 3),
            "win_rate": round(self.win_rate, 3),
            "expectancy": round(self.expectancy, 4),
            "profit_factor": round(self.profit_factor, 3),
            "max_drawdown_pct": round(self.max_drawdown_pct, 2),
            "avg_r_multiple": round(self.avg_r_multiple, 3),
            "consecutive_losses": self.consecutive_losses,
            "consecutive_wins": self.consecutive_wins,
            "trade_count": self.trade_count,
            "last_updated": self.last_updated.isoformat(),
        }


# ═══════════════════════════════════════════════════════
# STRATEGY INFO (for dashboard)
# ═══════════════════════════════════════════════════════

@dataclass
class StrategyInfo:
    """Full strategy state exposed to the dashboard."""
    strategy_id: str
    cluster: str                   # "cluster1", "cluster2", etc.
    name: str
    description: str = ""
    status: StrategyStatus = StrategyStatus.DISABLED
    health: HealthStatus = HealthStatus.HEALTHY
    regime: Regime = Regime.UNKNOWN
    mode: str = "paper"            # "paper" or "live"
    metrics: Optional[RollingMetrics] = None
    parameters: Dict[str, Any] = field(default_factory=dict)
    parameter_ranges: Dict[str, Dict] = field(default_factory=dict)
    last_signal: Optional[Dict[str, Any]] = None
    last_trade: Optional[Dict[str, Any]] = None
    kill_reason: Optional[str] = None
    cooldown_until: Optional[datetime] = None
    trades_today: int = 0
    pnl_today: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "cluster": self.cluster,
            "name": self.name,
            "description": self.description,
            "status": self.status.value,
            "health": self.health.value,
            "regime": self.regime.value,
            "mode": self.mode,
            "metrics": self.metrics.to_dict() if self.metrics else None,
            "parameters": self.parameters,
            "parameter_ranges": self.parameter_ranges,
            "last_signal": self.last_signal,
            "last_trade": self.last_trade,
            "kill_reason": self.kill_reason,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "trades_today": self.trades_today,
            "pnl_today": round(self.pnl_today, 2),
        }
