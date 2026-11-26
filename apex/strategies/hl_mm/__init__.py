"""Hyperliquid market-making engine: research, simulation and paper shadow only (Lane A).

Registration: docs/pending/hl_mm_engine.md (fixed before any result). Report: docs/research/mm/REPORT.md.

Modules:
- `fees`    maker/taker fee per market family and the HL fee-tier path (base tier only is verified; GROUND_TRUTH 1.1, 8)
- `policy`  the pure quoting policy: fair value (HL microprice + Binance lead + inventory skew), quote prices, pulls
- `risk`    inventory caps and the hourly/daily loss limits with a kill switch (a pure state machine)
- `sim`     the queue-aware event simulator: price-time priority, pessimistic queue, latency, fees, markouts
- `lead`    Binance mid proxy, the lead gap and the lead-lag measurement
- `data`    every loader (HL full-rate quotes, the 1 s tape, data.binance.vision aggTrades); the only I/O
- `study`   the registered grid, controls, dev/holdout, DSR/PBO, and the CLI
- `paper`   the live public-feed adapter for scripts/run_hl_mm_paper.py (virtual quotes, would-fills, markouts)

Nothing in this package places, signs or cancels an order, holds a key, or is imported by the live path.
"""
from __future__ import annotations

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
