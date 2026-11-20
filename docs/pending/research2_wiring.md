## Wiring for `meme_perps` and `vol_premium` (owned by the main agent: apex/research_jobs.py, apex/trials.py, docs/HL_EDGE.md)

Neither module is wired anywhere. Both are research only: stdout, plus one line in `reports/<name>_holdouts_opened.txt` when a holdout is opened. Neither places an order, reads a key, or writes a file any book reads. Merge `docs/pending/meme_perps.md` and `docs/pending/vol_premium.md` into HL_EDGE.md as new sections (the section numbers and cluster numbers are the main agent's to assign at merge) and raise the trial count by 2.

Add to `RESEARCH` in `apex/research_jobs.py` (the holdout form follows `command()`'s `NAME holdout READING`: both modules accept `--open-holdout READING` with the reading equal to the module name, and refuse the holdout unless development passed):

```python
    "meme_perps": (["-m", "apex.meme_perps", "run"], ["--open-holdout"]),            # docs/pending/meme_perps.md, development; "meme_perps holdout meme_perps" opens the holdout once
    "vol_premium": (["-m", "apex.vol_premium", "run"], ["--open-holdout"]),          # docs/pending/vol_premium.md, a PROXY (Black-Scholes at BVOL); "vol_premium holdout vol_premium"
```

Data jobs, only if the files are not already on the PC (`hl_angles` read the same BVOL and spot files, so they may be). Check for `data/binance_bvol/BTC.parquet`, `data/binance_bvol/ETH.parquet`, `data/binance_spot/BTCUSDT.parquet`, `data/binance_spot/ETHUSDT.parquet`, `data/hl/d1/` and `data/hl/stats/`; if missing:

```python
    "bvol_download": (["-m", "apex.data.bvol"], None),                               # data for vol_premium: BTC and ETH BVOL, public archive
    "spot_download": (["-m", "apex.data.cross", "spot"], None),                      # data for vol_premium (and hl_cross): Binance spot daily candles
```
`python -m apex.hl_data market` fills `data/hl` for `meme_perps`. `data/events/sectors.json` (written by `apex.hl_supply`'s download, CoinGecko, rate-limited) is optional: without it the hand list alone is the universe, and the run says so.

Queue lines: `meme_perps`, `vol_premium`. Each runs in minutes (30 random-sign draws for the meme book).

Nothing else to change: no fund_tick step, no scoreboard book, no app page. A pass at any stage earns a further registration, not a wire-in; `vol_premium` in particular can only justify obtaining Deribit data.
