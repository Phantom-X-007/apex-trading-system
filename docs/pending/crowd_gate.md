## `crowd_gate`: the shared positioning of large wallets as a gate on bayes_band's BTC and ETH legs (one cluster; registered 2026-11-20 before any run)

Draft: docs/pending/autopsy_new.md idea 10. Code: `apex/crowd_gate.py`, tests `tests/test_crowd_gate.py`. Nothing has been run: the cloud has no data and no fills.

**What it tests.** Whether trend legs do better held only while large wallets as a group lean the same way. Cluster 39 found that the best, the worst and random large wallets were all right over seven months (2026-04-15 to 2026-11-04): the signal was their shared positioning, not skill. This uses that shared position as a gate on a trend book, not as a book to follow. Different from `copy_book` (284, mirrors vetted wallets) and `whale_exit` (281, exits when the best wallets leave a coin).

**The rule.**
- Wallets: cluster 39's eligible wallets (`hl_wallets.wallet_scores` on `data/hl/wallets.jsonl`: $25k of account value at T0 = 2026-04-15, 180 days of history and 20 PnL points before it; 373 in 39's run), frozen at the first download with each one's account value at T0.
- Fills: `hl_data.fills` from T0 into `data/hl/crowd_fills` (this study's own folder, so 39's registered later look on its own folder is not disturbed). A wallet whose fills since T0 overflow the venue's 10,000 is dropped, as 39 dropped them. Later downloads fetch only new fills and append; a wallet whose new fills overflow is marked stale from its last kept fill and counts zero after it. Coverage (listed, kept, dropped, stale) is reported every run.
- The crowd: per coin and hour, the mean over kept wallets of position value over account value at T0, each clipped at +/-3 (39's measure; positions rebuilt by `hl_wallets.positions`).
- The legs: bayes_band's BTC and ETH legs exactly as the paper record trades them (`estate_shadow.bayes_band_book` on Hyperliquid's 1-hour candles in `data/live_estate`, band_vt on complete 4-hour bars, lengths 30/60/120), 4.5 bp a side and Hyperliquid funding (`bayes_band_audit.components` and `net`), each of the six (coin, length) slots a sixth.
- The gate, **an hour late (tightened from the draft's "an hour late")**: a 4-hour bar stamped s decides at its close s + 4 h. It may use the crowd's position at the end of the hour stamped s + 2 h (that hour ends at s + 3 h, an hour before the close). The leg holds its weight only if that net position has the same sign; otherwise it is flat for the next bar. A crowd of exactly zero, or no reading, shares no side.

**The control.** The same share of the legs' held time shut, at random: for each slot, the gate's shut bars counted among the bars the leg holds, and the same number in spells of the same lengths placed at random among those held bars (`hl_more.random_spells` on the held bars only), so the control removes as much time in the market as the gate; 100 draws (seed 39284). *Tightened from the draft's "the same share of days gated at random spells": counted in held 4-hour bars, the unit the gate acts on.*

**The bar** (the draft's, unchanged), all of: daily Sharpe of the gated legs above the ungated legs' on the same days; maximum drawdown no larger; Sharpe above the control's 95th percentile.

**Development (added: a forward reading must follow a development step).** 2026-05-15 to 2026-11-20: the fills start at T0 (2026-04-15) and the Hyperliquid candles about 2026-04-22, so the legs get three weeks of bars first. The bar above, read once a download covers 2026-11-20 (the run refuses until the fills and bars are final through that day). These dates were read by cluster 39 for the wallets and by the paper record for the legs, so a development pass is weak and decides nothing by itself.

**The holdout, locked: the forward record**, from 2026-11-21, read once at 12 weeks of final days (`python -m apex.crowd_gate run --open-holdout`), only after development passed; before 12 weeks the code reports the weeks from bar, funding and fill dates and reads no return. A day is final once bars and funding are (`estate_shadow.final_from`, the paper record's rule) and the fills have been downloaded past it. The bar there is the same.

**Known weaknesses, stated before the run.** The crowd is cluster 39's 2026 list, so wallets that stopped trading still count with their last position and new large wallets never join. Fills overflow over time, so the crowd thins; coverage is reported. Two coins and twelve weeks give a small sample: one market move can decide it. The list is who the leaderboard showed in 2026, with the survivor bias 39 named.

**One cluster.** One trial. The main agent merges this, assigns the cluster number and raises the trial count by one.

Writes `data/hl/crowd_fills/` (fills, the frozen list, meta.json) and `reports/crowd_gate_<time>.json`. Data on the PC: `data/hl/wallets.jsonl` (cluster 39's wallet list), network access to the venue's info endpoint for `download`, `data/live_estate/BTC_1h.parquet` and `ETH_1h.parquet` (and their `_funding.parquet`), `data/live_hl/BTC_funding.parquet` and `ETH_funding.parquet`.
