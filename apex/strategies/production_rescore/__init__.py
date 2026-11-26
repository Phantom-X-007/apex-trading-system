"""Production re-score research (Lane A, offline only).

Re-scores the 2026-11-26 extraction/arbitrage tracks (docs/research/mev/A-G) as if APEX ran on
co-located production servers. Nothing in this package places, signs or cancels orders, holds keys,
or is imported by the live path (apex/live/*, apex/desk/execution.py). See
docs/research/production/README.md.
"""
