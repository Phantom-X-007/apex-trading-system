"""Symbol presets. Defaults approximate IC Markets Raw (MT5) and Binance USDⓈ-M. Override in config,
or pull live values with `apex.data.loaders.mt5_symbol_spec`."""
from __future__ import annotations

from .types import SymbolSpec

PRESETS = {
    # gold: 100 oz/lot, raw spread ~0.10-0.20, $7 round-trip commission per lot
    "XAUUSD": SymbolSpec("XAUUSD", contract_size=100, vol_min=0.01, vol_step=0.01, vol_max=100, tick_size=0.01,
                         spread=0.15, commission_per_lot=7.0, slippage=0.05, swap_long=-50.0, swap_short=20.0),
    # PAXG as a 24/7 gold proxy on Binance spot: 1 unit = 1 oz, 0.1 % taker each side
    "PAXGUSDT": SymbolSpec("PAXGUSDT", contract_size=1, vol_min=0.001, vol_step=0.001, vol_max=1000, tick_size=0.01,
                           spread=0.5, commission_per_lot=0.0, slippage=0.3),
    "BTCUSD": SymbolSpec("BTCUSD", contract_size=1, vol_min=0.01, vol_step=0.01, vol_max=100, tick_size=0.01,
                         spread=15.0, commission_per_lot=0.0, slippage=5.0, swap_long=-25.0, swap_short=-25.0),
    "BTCUSDT": SymbolSpec("BTCUSDT", contract_size=1, vol_min=0.001, vol_step=0.001, vol_max=100, tick_size=0.1,
                          spread=0.1, commission_per_lot=0.0, slippage=3.0),
    "ETHUSD": SymbolSpec("ETHUSD", contract_size=1, vol_min=0.1, vol_step=0.1, vol_max=1000, tick_size=0.01,
                         spread=1.5, commission_per_lot=0.0, slippage=0.5),
    "ETHUSDT": SymbolSpec("ETHUSDT", contract_size=1, vol_min=0.001, vol_step=0.001, vol_max=1000, tick_size=0.01,
                          spread=0.01, commission_per_lot=0.0, slippage=0.2),
}


def spec_for(preset: str, /, **overrides) -> SymbolSpec:
    # positional-only so overrides may include `symbol` (e.g. XAUUSD costs on a PAXGUSDT feed)
    base = PRESETS.get(preset.upper(), SymbolSpec(preset))
    if not overrides:
        return base
    d = base.__dict__.copy()
    d.update(overrides)
    return SymbolSpec(**d)


def taker_fee_as_slippage(spec: SymbolSpec, price: float, fee_rate: float) -> SymbolSpec:
    """Exchanges charge % fees; fold them into per-fill slippage at a reference price."""
    return spec_for(spec.symbol, slippage=spec.slippage + price * fee_rate)
