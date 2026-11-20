## `outcome_basis`: an outcome market against its own perp, the gap hedged with that perp (cluster 285 provisional, registered 2026-11-20 before any of it was run)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/outcome_basis.py`, tests `tests/test_outcome_basis.py`. Written in the cloud, which has no data, so nothing has been run and no value of it has been seen. The cluster number is the next free one after 284 if no other registration takes it first.

**What was done before.** Cluster 127 (`outcome_fair`, section 17) uses the same signal, a lognormal chance of finishing above the strike against the outcome's price, and holds the cheap side to expiry **unhedged**. It is scored forward by `hl_outcomes` and has no result recorded in this file. Cluster 128 (question sums), 139 (who earns as maker) and section 70 (`outcome_taker`, net taker flow) ask other questions. No study hedged an outcome with its perp, so this is not a repeat. It is also not a second chance at 127: the signal and its 5-cent bar are 127's and are not changed, 127 keeps its own verdict, and this module never reads 127's scored file.

**What it tests.** Whether the price an outcome market quotes differs enough from what its own perp's price and volatility imply to pay after a delta hedge in that perp. 127's result is mostly the perp's direction over the hold. Hedging leaves the gap, less what the hedge costs.

**The rule** (`apex/outcome_basis.py`, every number a named constant there):
- **Data.** Only what `hl_outcomes` has recorded since 2026-11-07: snapshots under `data/hl/outcomes/<date>.parquet` (books, perp price, strike, expiry). There are no venue reads and no candles.
- **Signal.** `hl_outcomes.candidates` at each recorded snapshot (binary price contracts, 2 to 168 hours to expiry, spread 8 cents or under, $100 or more at the touch, the model 5 cents or more beyond the price), first qualification per outcome only. Volatility comes from the recorded perp price's hourly returns over the 45 days before, at least 72 of them, with shut and open sessions apart as `hl_outcomes.bucket_variance` does. Only hours closed by the snapshot are used.
- **Outcome leg.** $100 of the cheap side: Yes at the ask, or No at one less the bid. The fee per share is `outcome_taker.FEE`, zero while the venue charges none. The payoff is 1 a share if the books read it settled for that side: the last mid was 0.9 or above, or 0.1 or below, and the outcome had been gone for an hour, as `outcome_taker` reads it. An unread result is not scored.
- **Hedge.** The binary's delta under the same model, in perp dollars: minus shares x delta x price for Yes, plus for No, capped at 50 times the stake.
  - Set at entry, then re-set at the first snapshot at or after each whole UTC hour (within 15 minutes), until an hour before expiry. A change under 10 % of the stake is not traded.
  - Closed at the last recorded perp price at or before expiry within 20 minutes, else the first after it within 20 minutes. With neither, the position is not scored.
  - Why 50: a 24-hour binary near its strike needs about 30 to 40 times its stake in perp at 2.5 % daily volatility. At 20x leverage that is about $250 of margin for each $100 stake.
- **Costs.** Perp per side: Hyperliquid taker from `apex/venue_profiles.py` (4.5 bp) for crypto perps. Builder markets pay `hl_xyz`'s standard 9 bp, as growth mode's history is not recorded and its tenth is not assumed. Both add 2 bp of slippage. The hedge's funding is not in the snapshots, so |hedge| pays the floor, 0.00125 % an hour, as a cost on either side.
- **Net** per position: (payoff x shares - stake + hedge P&L - perp costs - funding) / stake.

**The control.** Random entry times. For each scored position there are 20 draws, seeded by SHA-256 of the outcome and the draw, of a snapshot of the same outcome that passes every filter but the 5-cent gap. Each draw takes the same side at that snapshot's price and is hedged and closed the same way. Draws never fall past the window being judged.

**The bar, on the development two thirds.**
- At least 60 settled positions over 15 (perp, expiry) groups.
- The mean net is above 0 with t of 2 or more. t is over group means, since strikes on one perp and one expiry are one bet.
- The mean of (net less its control) is above 0 with t of 2 or more, computed the same way.
- The mean net stays above 0 at double cost: perp costs twice, and the outcome bought half a spread worse.

Reported and never gated: the unhedged return of the same positions (127 is the judge of that form), the hedge's cost, and the result by perp and by hours to expiry.

**The holdout.**
- The split is the span recorded on the first run whose development has the 60 positions and 15 groups: two thirds development, the last third locked.
- It is frozen in `reports/outcome_basis_split.json` and never moved. Snapshots after its end are not part of this study.
- Runs before then print counts only and freeze nothing.
- The locked third opens once, only after development passed and the record has gone 169 hours past its end, so every locked position has settled.
- It is judged the same way except that it has no minimum count.

**Known weaknesses.** Settlement is read from the books, a stand-in for the venue's record, as in 127, 139 and section 70. The hedge closes at a recorded mid, not the contract's settlement source, so a result near the strike can be scored wrongly either way. Hourly re-hedging of a high-gamma claim at taker cost may cost more than the gap, and that is part of what is tested. Recorded volatility starts 2026-11-07, so the first three days give no entries.

**Passing changes nothing traded.** It earns a paper registration, and any order path is the owner's decision.

**One cluster.** Trial count +1.
