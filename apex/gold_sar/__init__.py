"""gold_sar: the gold "stop-and-reverse trailing scalper" reverse-engineered from a marketing video, as an honest research engine.

Registration: docs/pending/gold_sar_scalper.md (written before any real-data run). Research and paper only: nothing in this package signs, sends,
modifies or cancels an order, and nothing here is imported by the live order path (tests/test_live_reachability.py).

Built separately from the `research/stopgrid` project on purpose, so the two implementations can cross-check each other later. The seams for that check
are the tick arrays (`ticks.Ticks`), the fill rule (`fills.fill_price`) and the cost rule (`costs.VenueCost`), described in
docs/research/gold_sar/PARITY_INTERFACE.md.

Modules:
  params   the rule's parameters, the registered 216-point grid, per-instrument scaling
  fills    where a stop, SL or market order fills (tick price plus a tick-speed slippage model)
  costs    each venue's fee and swap model, kept apart from the fill model
  engine   the order state machine over bid/ask ticks (numba kernel; runs as plain Python without numba)
  controls the registered controls (random first entry, no reversal, time-matched random entry)
  ticks    tick loaders: Binance aggTrades (quotes rebuilt from the trade-sign bounce), MT5 ticks, Hyperliquid bbo
  stats    daily P&L, Sharpe, drawdown, the report's tables
  study    the registered study: development grid, plateau, walk-forward, PBO, DSR, controls, holdout opened once
"""
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
