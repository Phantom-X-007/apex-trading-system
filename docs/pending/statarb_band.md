## `statarb_band`: cluster 87's slow statarb with cluster 190's no-trade band (one cluster; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 7. Code: `apex/statarb_band.py`, tests `tests/test_statarb_band.py`. Nothing has been run: the cloud has no data. **Chosen after seeing 87's near miss** (development Sharpe exactly 0.75 against a bar of "above 0.75"), and written as such.

**What it tests.** Whether two cost cuts that each worked, combined on the one signal with a real return before cost, carry it past its bar. `pca_statarb` (76) made 1.21 before cost and 0.30 after, on 20,939 trades. `statarb_slow` (87) traded it a quarter of the way each day and reached 0.75 (1.23 before cost). The no-trade band (`net_band`, 190) passed on the netted book by skipping small trades.

**The rule.** Nothing new in the signal, and every piece is the module that ran it:
- Score: cluster 76's s-score (`hl_quant.s_scores`, 60 days, five components removed, 10-day time constant), read through `hl_pool`'s cache so it is the score 87 traded. Sides: `hl_quant.statarb_sides` (short above +1.25, long below -1.25, out inside 0.5 or when the score is lost). Target: `hl_quant.statarb_weights` (equal risk a side, flat with under 3 a side). Glide: `hl_pool.statarb_slow`, a quarter of the way each close, a coin with no price tomorrow closed in full. That is 87 exactly.
- Band: `hl_turnover.band_path` at `BAND_NARROW`, 0.25 % of capital: a coin moves only when its target is more than 0.25 % of capital from what it holds, and then all the way to the target; a target of zero always trades.
- **The joint (tightened from the draft).** 87 is sized by scaling its daily return to 10 % volatility (`portfolio.vol_target`), so its positions in capital are the glide weights times that day's scale. The band is in capital, so it applies there: each close's capital target is the glide weight times the scale `vol_target` sets for the next day, read from `vol_target`'s own output for 87's standard-cost record (it uses the record through that close, so it is known then). The banded book is not scaled again; it is charged for everything it trades, re-sizing included, which 87's return scaling never charged. A stress (late, double cost) changes the costs or the timing, never the size rule.
- Costs and funding: `hl_multi._net`, 5 bp taker plus 2, 5 or 10 bp of slippage by liquidity rank, funding as paid, on Binance's long record (`broad.load_universe`, the 50 most liquid).

**The control.** As 87's: random side at each entry (`statarb_sides` with a generator), 20 runs from one generator seeded 85, through the same glide, the same scale rule (each control sized from its own record) and the same band.

**The bar on development, 2022-03-01 to 2024-12-31**, all of:
- 87's neutral bar (`hl_more.passes_neutral`): Sharpe above 0.75, one day late positive, double cost positive, control mean at or below zero;
- above 87's recorded 0.75 (the draft's "must beat 87's 0.75");
- *added here, a further condition:* above 87 recomputed on these dates two ways, as scored (`hl_pool._sized_w`) and on this module's accounting (glide and scale, no band), so any gain is the band's and not the change of accounting.

**The holdout, locked.** 2025-01-01 to 2026-09-30, never opened for 76 or 87. Opened once, only after development passed (`python -m apex.statarb_band run --open-holdout`; the code refuses otherwise and records each opening in `reports/statarb_band_holdouts_opened.txt`). Bar there: 87's holdout bar (`hl_more.survives`: Sharpe above 0.5, late and double cost positive) and, *added here*, above the glide without the band on the same dates. A survivor earns a forward paper book, nothing more.

**Known weaknesses, stated before the run.** 76, 87 and 190 together have been read on these development dates, and this combination was chosen after 87 missed by nothing, so a development pass is weak; the holdout is the test. 190's own gain was mostly unexplained price return, not the cost saving it was meant to give (HL_EDGE section 28); the same may happen here. Reported beside the verdict: before-cost Sharpe, turnover a year against the glide's, the random-side mean, sd and best.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `reports/statarb_band_<time>.json`. Data on the PC: `data/universe/*.parquet` (Binance perps, close, quote volume and funding, as `broad.load_universe` reads them) and the cache `data/hl/quant/s_scores.parquet` (made by `hl_pool`; made here if absent).
