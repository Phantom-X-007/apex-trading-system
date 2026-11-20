## `copy_book`: vetted wallets and vaults mirrored an hour late, against random wallets (one cluster; registered 2026-11-20 before any vet or return was computed)

The owner asked for a copy layer for APEX 2.0. What was already tested here and is not rebuilt: wallets ranked by past PnL skill (cluster 39, missed t; its beat over random wallets was noise), the top vaults by past return over volatility (cluster 40, dropped), mirroring one wallet's fills (section 43: a sample of one), and the ranked cohort's mean tilt as a daily rank book (`whale_follow`, `whale_edge`, section 46, running). Nothing here ranks accounts by return.

**What it tests.** Whether following every account that passes risk rules which do not look at return, as a position mirror at each account's own leverage, an hour late, with a stop on each account, beats following the same number of accounts picked at random from the same universe, after costs.

**The rule** (`apex/copy_book.py`, every number a named constant there):
- Universe at a vet: every account read in the wallet book's newest snapshot (ranked and big) and the vault book's (user vaults; HLP left out) with account value of $10,000 or more.
- Vet every 7 days, on what is known then: PnL history (portfolio, allTime) at least 60 days old with 10 points; worst drawdown of PnL over account value in the last 365 days at most 30 %; turnover seen between consecutive recorded hours at most 1.0 times account value a day over the last 168 hours, with 72 pairs; the median hour's largest coin at most 50 % of gross notional, and not flat in every hour; `apex/provider_audit.py` on its fills since 60 days before the vet not DANGEROUS, and fills that reach back. Every account that passes is followed at equal weight.
- Each hour t, each followed account's sub-book trades to that account's position value over account value per coin from the snapshot of hour t-1 (each coin clipped at 3, gross scaled to 3), at the snapshot marks of hour t. 6.5 bp on every dollar traded (taker 4.5 plus 2 of slippage); changes under 0.1 % of the sub-book not traded. Funding not charged (both books alike).
- Auto-stop: an account is dropped for good when its sub-book's return since it was followed trails its record's pace (geometric daily PnL return over the 60 days before the vet, compounded over the days followed) by more than 10 points; its equity is shared among the rest.
- At each vet the equity is shared equally across the new set; leaving, joining and resizing pay the cost.

**The control.** `copy_random`: 20 books of the same number of accounts drawn at random (seeded) from the same universe at each vet, run the same way without the stop; its daily record is their mean.

**The bar.** After 8 weeks forward, the daily difference `copy_book` less `copy_random`, both after costs, has a mean above zero with t of 2 or more: CANDIDATE. Otherwise FAILED. CANDIDATE changes nothing by itself: any traded copy is a new registration and the owner's decision.

**The holdout.** None: forward only. Scored from the first whole UTC day after the first vet and never before 2026-11-21. No backtest exists or is possible (positions are recorded from 2026-11-11 only).

**Record.** `state/fund/hl_shadow/copy_book_daily.parquet` and `copy_random_daily.parquet` (one `net` per finished UTC day, never rewritten), verdict in `copy_book_summary.json` there, vets in `state/copy_book/vets/`. Paper only: no order path.

One cluster. Trial count goes up by one.
