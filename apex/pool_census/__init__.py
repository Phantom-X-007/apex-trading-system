"""Extraction and market-structure pool census (2026-12-09): how many dollars a day each legal pool moves, who takes them, and what
APEX could take at a realistic win rate. Rules and bars: docs/pending/extraction_pool_census_2026_12.md (registered before any replay
ran). Report: docs/research/extraction/POOL_CENSUS_2026-12.md.

    python -m apex.pool_census fetch  --out <dir>      public data only (HL info, Bybit/OKX public REST, data.binance.vision)
    python -m apex.pool_census run    --data <dir>     every measured row + the R1..R5 replays, as JSON
    python -m apex.pool_census table  --data <dir>     the ranked census table (markdown)

Offline research only: PAPER_SHADOW_ONLY. Nothing here signs, holds a key, reads state/ or sends an order. Network calls take an
injectable post/get so tests run on fixtures. Floats are research statistics (GROUND_TRUTH 0.2); nothing here reconciles to the cent.
"""
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
