"""
Throne OS — Universal Strategy Interface.

Every strategy in the system implements this interface:
- Cluster 1: Technical strategies (liquidity sweep, trend continuation, breakout, momentum)
- Cluster 2: Existing bot strategies (S/R + Fibonacci, confidence decay)
- Cluster 3: LSTM engine sub-strategies
- Cluster 4: HFT visual machine
- Cluster 5: MiroFish swarm intelligence

The interface provides:
- Signal generation from MarketData
- Parameter space definition for Bayesian optimization
- State persistence for decision tracing
- Health metric exposure for the kill switch
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from apex.throne.types import (
    Direction,
    MarketData,
    ParameterRange,
    Regime,
    Signal,
    StrategyStatus,
)


class BaseStrategy(ABC):
    """
    Abstract base for every strategy in Throne OS.

    Implement generate_signal(), get_parameter_space(), set_parameters(),
    and get_state(). The intelligence core wraps each implementation with
    health monitoring, decision tracing, regime detection, and optimization.
    """

    def __init__(self, strategy_id: str, name: str, cluster: str, description: str = ""):
        self._strategy_id = strategy_id
        self._name = name
        self._cluster = cluster
        self._description = description
        self._status = StrategyStatus.DISABLED
        self._parameters: Dict[str, Any] = {}

    @property
    def strategy_id(self) -> str:
        return self._strategy_id

    @property
    def name(self) -> str:
        return self._name

    @property
    def cluster(self) -> str:
        return self._cluster

    @property
    def description(self) -> str:
        return self._description

    @property
    def status(self) -> StrategyStatus:
        return self._status

    @status.setter
    def status(self, value: StrategyStatus) -> None:
        self._status = value

    @property
    def is_active(self) -> bool:
        return self._status in (StrategyStatus.ACTIVE, StrategyStatus.PAPER)

    # ──────────────────────────────────────────────
    # Abstract methods — every strategy MUST implement
    # ──────────────────────────────────────────────

    @abstractmethod
    def generate_signal(self, data: MarketData) -> Optional[Signal]:
        """
        Analyze market data and return a Signal or None.

        Return None when the strategy declines to trade this cycle.
        The intelligence core will log rejection traces automatically.
        """
        ...

    @abstractmethod
    def get_parameter_space(self) -> Dict[str, ParameterRange]:
        """
        Return the tunable parameter space for Bayesian optimization.

        Keys are parameter names, values are ParameterRange with bounds.
        The optimizer explores this space during continuous backtesting.
        """
        ...

    @abstractmethod
    def set_parameters(self, params: Dict[str, Any]) -> None:
        """
        Apply optimized or manually set parameters.

        Called by the optimizer after finding better parameters,
        or by the dashboard when the user manually adjusts.
        """
        ...

    @abstractmethod
    def get_state(self) -> Dict[str, Any]:
        """
        Return full internal state for persistence and decision tracing.

        Must include all data needed to reconstruct the strategy's
        current decision context. Stored in every DecisionTrace.
        """
        ...

    # ──────────────────────────────────────────────
    # Smart exit parameters (auto-added to all strategies)
    # ──────────────────────────────────────────────

    def get_full_parameter_space(self) -> Dict[str, ParameterRange]:
        """
        Returns the strategy's parameter space PLUS smart exit parameters.
        Called by the optimizer and dashboard instead of get_parameter_space().
        """
        space = self.get_parameter_space()

        # Add exit parameters from the smart exit profile
        try:
            from apex.throne.execution.smart_exit_manager import get_exit_params_for_optimizer
            exit_params = get_exit_params_for_optimizer(self._strategy_id)
            for name, cfg in exit_params.items():
                space[name] = ParameterRange(
                    name=name,
                    min_val=cfg["min"],
                    max_val=cfg["max"],
                    step=cfg["step"],
                    current=self._parameters.get(name, cfg["default"]),
                    param_type="float" if isinstance(cfg["default"], float) else "int",
                    description=f"Smart exit: {name.replace('exit_', '').replace('_', ' ')}",
                )
        except Exception:
            pass

        return space

    # ──────────────────────────────────────────────
    # Optional overrides
    # ──────────────────────────────────────────────

    def get_supported_pairs(self) -> List[str]:
        """Return pairs this strategy can trade. Empty = all pairs."""
        return []

    def get_supported_regimes(self) -> List[Regime]:
        """Return regimes this strategy performs best in. Empty = all."""
        return []

    def on_trade_closed(self, result: Dict[str, Any]) -> None:
        """Called when a trade from this strategy closes. Use for learning."""
        pass

    def on_regime_change(self, old: Regime, new: Regime) -> None:
        """Called when market regime changes. Strategies can adapt."""
        pass

    def reset(self) -> None:
        """Reset internal state to defaults. Called on strategy restart."""
        pass

    # ──────────────────────────────────────────────
    # Convenience
    # ──────────────────────────────────────────────

    def _make_signal(
        self,
        direction: Direction,
        pair: str,
        entry: float,
        sl: float,
        tp: float,
        confidence: float,
        regime: Regime = Regime.UNKNOWN,
        reasoning: Optional[Dict] = None,
        **kwargs,
    ) -> Signal:
        """Helper to construct a Signal with this strategy's ID."""
        return Signal(
            strategy_id=self._strategy_id,
            direction=direction,
            pair=pair,
            entry_price=entry,
            stop_loss=sl,
            take_profit=tp,
            confidence=confidence,
            regime=regime,
            parameters_snapshot=dict(self._parameters),
            reasoning=reasoning or {},
            **kwargs,
        )
