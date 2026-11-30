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

    def apply_wave33_infra_overlay(self, signal, context=None, *, strict=False, max_age_ms=3_600_000):
        """Opt-in Wave 33 infrastructure overlay, inherited by every Throne strategy.

        Delegates to the module-level `apply_wave33_infra_overlay` (see it for the `context` keys): 4 x ATR(20)
        stop cap, BTC-MA200 / R2 box-stress throttle, BOCPD / conformal sizing, O4 / Drift / Kamino 0 bp safety
        vetoes, `reduce_only` / `HALT` / `FLATTEN` immunity, and STANDALONE / STACKED_FEDERATED pod metadata.
        Pure and advisory: returns a decision record and never mutates `signal` or this strategy. Nothing calls
        it unless a caller asks, so existing strategies behave exactly as before."""
        return apply_wave33_infra_overlay(signal, context, strict=strict, max_age_ms=max_age_ms)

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


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. Rates, fees and bp
# thresholds are exact `Decimal`; see the helper docstring for the module-specific telemetry blocks.
# ===========================================================================
from decimal import Decimal as _W33_N, InvalidOperation as _W33InvalidOp  # noqa: E402

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.throne_base_strategy.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_HUNDRED = _W33_N("100")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_MIN_SIZE_MULT = _W33_N("0.15")  # floor of the BOCPD / conformal engines' size multiplier
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})
from dataclasses import replace as _w33_replace  # noqa: E402

_W33_ATR_STOP_MULT = _W33_N("4")


def _w33_val(value):
    """Strict finite `Decimal` or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, _W33_N):
            out = value
        elif isinstance(value, int):
            out = _W33_N(value)
        elif isinstance(value, float):
            out = _W33_N(repr(value))
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 64:
                return None
            out = _W33_N(text)
        else:
            return None
    except (_W33InvalidOp, ValueError):
        return None
    return out if out.is_finite() and out.copy_abs() <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_result(module, symbol, risk_reducing, reasons, multiplier, components, **extra):
    """Uniform decision record. Any reason blocks a risk-adding request (size 0); risk reductions pass at 1."""
    reasons = () if risk_reducing else tuple(dict.fromkeys(reasons))
    allowed = not reasons
    if risk_reducing:
        size = _W33_ONE
    elif not allowed:
        size = _W33_ZERO
    else:
        size = min(max(multiplier, _W33_ZERO), _W33_ONE)
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": module,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "symbol": symbol,
        "risk_reducing": risk_reducing,
        "allowed": allowed,
        "size_multiplier": size,
        "reasons": reasons,
        "components": components,
    }
    out.update(extra)
    return out

_W33_BOX_TIERS = (
    (_W33_N("130"), _W33_N("0.25"), "CRISIS"),
    (_W33_N("100"), _W33_N("0.50"), "STRESS"),
    (_W33_N("60"), _W33_N("0.75"), "ELEVATED"),
)
_W33_BOX_NO_FINANCE_BP = _W33_N("100")


def _w33_box(ctx, now_ms, max_age_ms, strict, reasons, require_european=False):
    """R2 box-stress throttle (`box_stress` block) -> (multiplier, stress_bp, tier, financing_allowed).
    stress = (box rate - T-bill rate) in bp: >= 60 -> 0.75x, >= 100 -> 0.50x (no new box financing),
    >= 130 -> 0.25x. A block that names a non-European exercise style, or omits it when
    `require_european`, is refused; a malformed one yields a zero multiplier."""
    block = _w33_block(ctx, "box_stress", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None, None, True
    style = _w33_get(block, "exercise_style")
    venue = _w33_get(block, "venue")
    if isinstance(venue, str) and "drift" in venue.strip().lower():
        reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
        return _W33_ZERO, None, None, False
    if (style is not None or require_european) and not (
        isinstance(style, str) and style.strip().upper() == "EUROPEAN"
    ):
        reasons.append("W33_BOX_NOT_EUROPEAN")
        return _W33_ZERO, None, None, False
    stress = _w33_val(_w33_get(block, "stress_bp"))
    if stress is None:
        rate = _w33_val(_w33_get(block, "box_rate_ann_pct"))
        bill = _w33_val(_w33_get(block, "tbill_rate_ann_pct"))
        stress = None if rate is None or bill is None else (rate - bill) * _W33_HUNDRED
    if stress is None:
        reasons.append("W33_INVALID_BOX_STRESS")
        return _W33_ZERO, None, None, False
    for floor, mult, tier in _W33_BOX_TIERS:
        if stress >= floor:
            return mult, stress, tier, stress < _W33_BOX_NO_FINANCE_BP
    return _W33_ONE, stress, "NORMAL", True

_W33_BTC_MULT = {
    "BULL_CALM": _W33_ONE,
    "BULL_VOLATILE": _W33_N("0.85"),
    "BULL_STALLING": _W33_N("0.70"),
    "BEAR_CALM": _W33_N("0.50"),
    "BEAR_VOLATILE": _W33_N("0.25"),
}


def _w33_btc(ctx, now_ms, max_age_ms, strict, reasons):
    """BTC-MA200 regime throttle for LONG risk (`btc_regime` block) -> (long_multiplier, regime).
    Needs `btc_close_usd` and `btc_ma200_usd`; `btc_ma200_slope`, `realized_vol_30d_ann` and
    `median_vol_365d_ann` refine the regime and, when absent, the gate is the plain MA200 test
    (above 1.00, below 0.50). Shorts are not throttled."""
    block = _w33_block(ctx, "btc_regime", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    close = _w33_val(_w33_get(block, "btc_close_usd"))
    ma200 = _w33_val(_w33_get(block, "btc_ma200_usd"))
    if close is None or ma200 is None or close <= _W33_ZERO or ma200 <= _W33_ZERO:
        reasons.append("W33_INVALID_BTC_REGIME")
        return _W33_ZERO, None
    slope = _w33_val(_w33_get(block, "btc_ma200_slope"))
    vol = _w33_val(_w33_get(block, "realized_vol_30d_ann"))
    median = _w33_val(_w33_get(block, "median_vol_365d_ann"))
    high_vol = vol is not None and median is not None and median > _W33_ZERO and vol > median
    if close > ma200:
        regime = "BULL_STALLING" if slope is not None and slope <= _W33_ZERO else (
            "BULL_VOLATILE" if high_vol else "BULL_CALM")
    else:
        regime = "BEAR_VOLATILE" if high_vol else "BEAR_CALM"
    return _W33_BTC_MULT[regime], regime

_W33_BOCPD_STATE_MULT = {
    "STABLE": _W33_ONE,
    "TRANSITION_WATCH": _W33_N("0.75"),
    "POST_SHOCK_STABILIZING": _W33_HALF,
    "CHANGEPOINT_TRIGGER": _W33_N("0.25"),
}


def _w33_unc(ctx, name, now_ms, max_age_ms, strict, reasons, veto_on_trigger=False):
    """BOCPD / adaptive-conformal uncertainty sizing (`name` block) -> (multiplier, state). The engine's own
    `recommended_size_multiplier` (bounded [0.15, 1.00]) wins; a bare BOCPD `state` falls back to a fixed
    table. An unknown state or an out-of-range multiplier fails closed; with `veto_on_trigger` a
    CHANGEPOINT_TRIGGER state blocks risk-adding requests."""
    block = _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    state = _w33_get(block, "state")
    state = state.strip().upper() if isinstance(state, str) else None
    mult = _w33_val(_w33_get(block, "recommended_size_multiplier"))
    if mult is None:
        mult = _W33_BOCPD_STATE_MULT.get(state)
    if mult is None or not (_W33_MIN_SIZE_MULT <= mult <= _W33_ONE):
        reasons.append("W33_INVALID_" + name.upper())
        return _W33_ZERO, state
    if veto_on_trigger and state == "CHANGEPOINT_TRIGGER":
        reasons.append("W33_" + name.upper() + "_CHANGEPOINT_TRIGGER")
        return _W33_ZERO, state
    return mult, state

_W33_POD_MODES = ("STANDALONE", "STACKED_FEDERATED")


def _w33_pod_ticket(ctx, strategy, symbol, side, size, reasons):
    """Pod metadata for the Center Book: `pod_mode` STANDALONE (strictly isolated, default) or
    STACKED_FEDERATED (joins the shared veto bus and internal netting). Metadata only; places nothing."""
    mode = _w33_get(ctx, "pod_mode")
    mode = "STANDALONE" if mode is None else mode
    if not isinstance(mode, str) or mode.strip().upper() not in _W33_POD_MODES:
        reasons.append("W33_INVALID_POD_MODE")
        mode = "STANDALONE"
    mode = mode.strip().upper()
    pod_id = _w33_get(ctx, "pod_id")
    if not isinstance(pod_id, str) or not pod_id.strip() or len(pod_id) > 64:
        pod_id = "POD_" + strategy.upper()
    federated = mode == "STACKED_FEDERATED"
    return {
        "pod_mode": mode,
        "pod_id": pod_id.strip(),
        "strategy": strategy,
        "symbol": symbol,
        "side": side,
        "size_multiplier": size,
        "center_book_eligible": federated,
        "veto_bus_member": federated,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
    }


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a Throne `Signal` (or None). Pure and advisory: returns a decision record whose
    `signal` is a COPY with the stop capped and the confidence scaled (the input is never mutated); it places
    nothing.

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `atr20` (> 0): the stop is capped at 4 x ATR(20) from entry, never loosened; a missing (0 / None) stop is
        replaced by that cap, and a stop on the wrong side of entry makes the `Signal` invalid, which blocks it.
        Prices cross the float `Signal` boundary unrounded: round to the venue's own tick before use;
      * `btc_regime`: BTC-MA200 LONG throttle; `box_stress`: R2 throttle (0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp);
      * `bocpd` and `conformal`: the SMALLER of the two uncertainty multipliers scales confidence;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes;
      * `pod_mode` (STANDALONE default | STACKED_FEDERATED), `pod_id`: pod ticket under `decision["pod_ticket"]`.
    `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) returns the signal unchanged and unblocked."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    strategy = _w33_get(signal, "strategy_id")
    strategy = strategy if isinstance(strategy, str) and strategy.strip() else "throne"
    if _w33_risk_reducing(ctx):
        return _w33_result("throne_base_strategy", symbol, True, (), _W33_ONE, {}, signal=signal, pod_ticket=None)
    reasons = []
    if signal is None:
        reasons.append("W33_NO_SIGNAL")
        return _w33_result("throne_base_strategy", symbol, False, reasons, _W33_ONE, {}, signal=None, pod_ticket=None)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons += _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    direction = _w33_get(signal, "direction")
    side = 1 if getattr(direction, "value", direction) == "LONG" else -1 if getattr(direction, "value", direction) == "SHORT" else 0
    entry = _w33_val(_w33_get(signal, "entry_price"))
    stop = _w33_val(_w33_get(signal, "stop_loss"))
    confidence = _w33_val(_w33_get(signal, "confidence"))
    if side == 0 or entry is None or entry <= _W33_ZERO or confidence is None or _w33_get(signal, "_invalid") is True:
        reasons.append("W33_INVALID_SIGNAL")
    box_mult, stress, tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons)
    btc_mult, regime = _w33_btc(ctx, now_ms, max_age_ms, strict, reasons)
    bocpd_mult, _state = _w33_unc(ctx, "bocpd", now_ms, max_age_ms, strict, reasons)
    conformal_mult, _ = _w33_unc(ctx, "conformal", now_ms, max_age_ms, strict, reasons)
    size = box_mult * (btc_mult if side == 1 else _W33_ONE) * min(bocpd_mult, conformal_mult)
    atr = _w33_get(ctx, "atr20")
    new_stop = None
    if atr is not None or strict:
        atr = _w33_val(atr)
        if atr is None or atr <= _W33_ZERO:
            reasons.append("W33_INVALID_ATR20")
        elif entry is not None and side != 0:
            cap = atr * _W33_ATR_STOP_MULT
            distance = (entry - stop) * side if stop is not None else None
            new_stop = entry - side * (cap if distance is None or distance <= _W33_ZERO else min(distance, cap))
    ticket = _w33_pod_ticket(ctx, strategy, symbol, side, min(max(size, _W33_ZERO), _W33_ONE), reasons)
    comps = {"box_stress": {"stress_bp": stress, "tier": tier}, "btc_regime": regime,
             "stop_cap": None if new_stop is None else {"atr_multiple": _W33_ATR_STOP_MULT, "stop_loss": new_stop}}
    res = _w33_result("throne_base_strategy", symbol, False, reasons, size, comps, signal=None, pod_ticket=ticket)
    if res["allowed"]:
        changes = {"confidence": float(confidence * res["size_multiplier"])}
        if new_stop is not None:
            changes["stop_loss"] = float(new_stop)
        res["signal"] = _w33_replace(signal, **changes)
    return res
