
## 99. Five explainer videos: what each teaches, what was already tested, and three new clusters (267 to 269, registered 2026-11-19 before any of them ran)

The owner sent five explainer videos and asked for each to be built and tested, for their parts to be combined where they might find an
edge, and for anything that checks out to go into the stack. What each teaches, read against the estate first:

| Video | What it teaches | Already in the estate | New here |
|---|---|---|---|
| Positioning (CFTC Commitments of Traders, prime-brokerage books) | Price lags; who holds what leads. Crowded trades and forced sellers | All failed: `cot_pressure` (181, the CFTC report on commodity stand-ins), Binance's long/short ratios, open interest and taker flow (`positioning.py`: oi_crowd, ls_contra, top_follow, taker_mom, flush_follow), `smart_gap` (84), HLP's book (`hlp_follow`, `hlp_fade`), `oi_div` (242), the liquidation-cascade fade (244, failed its holdout) | Positioning as a condition on another rule: `move_fade_crowd` below. Prime-brokerage books are private; nothing public stands in for them on this venue beyond what failed |
| A day as a market maker | Stop picking direction; expected daily move = implied volatility / 16; levels at 1.5 to 2 sd; provide liquidity there | Not tested as taught. The weekend fade (running) fades thin moves at the weekly scale | Cluster 267, `move_fade` |
| Volume, delta, time profiles | Line up a thin zone (low volume), single prints (little time) and a delta outlier: the level price rejects on return | `vp_absorption` (210) at the point of control failed: before cost the side was a coin flip | Cluster 268, `lvn_reject` (the thin zone, not the busiest price); and as a condition: `move_fade_lvn` |
| Alternative data (cars from space, oil tanks, weather) | See the numbers before they are numbers | Token unlocks (pass, running), stablecoin supply and chain flows (failed, 157) | Cluster 269, `hl_inflow`: the dollars parked on Hyperliquid itself |
| Statistical arbitrage | Hedge ratio, spread z-score, in at 2, out at 0 | `pairs_arb` (245), `xa_pairs` and `xa_pairs_gated` (254, 255), the twin gaps (75): all failed after cost. The video's own run is on simulated, cointegrated-by-construction prices with no trading costs | Nothing new: the rule as taught is what 245 and 254 tested |

Combinations registered (the owner: "use each strategy's elements in different combinations"): positioning gating the dealer fade, and
the volume profile's thin zone gating it. Others were weighed and not registered: the dealer levels as targets for the trend sleeves would
change running strategies, which needs its own test and the owner's go; flow_mm's informed-flow model gating the fade waits for 97's result.

**Cluster 267: `move_fade`** (`apex/move_fade.py`; tests/test_video_concepts.py). Three readings, rules in the module's docstring: the
dealer's fade at the open plus or minus 1.5 expected daily deviations (implied volatility over the square root of 365 for BTC and ETH,
30-day realised for the other eight of data/m1's ten coins), maker in, out at the open, a stop 1.5 deviations further, or the day's close;
`move_fade_crowd` only when Binance's all-account long/short ratio leans the move's way (z above 1 or below -1); `move_fade_lvn` only at a
thin zone of the last three days' profile. Development 2024-01-02 to 2025-12-31; the 2026 minutes (never opened: 210 failed) are the
holdout. Gates per reading: Sharpe above 0.75, positive a minute late as a taker and at double cost, 100 trades or more, above the mean
plus 2 sd of 20 coin-flip-side controls on the same days.

**Cluster 268: `lvn_reject`** (`apex/lvn_reject.py`). Zones rebuilt daily from the last three days: adjacent bins under a fifth of the
average bin's dollars, covered by at most two 30-minute periods, between busier bins, crossed with taker imbalance of 0.3 or more. The first
return into a zone the same day fills a resting order at its edge in the crossing side's direction; stop the zone's width plus 2 bp (at
least 10 bp), target 2R, out at 24 hours. Same periods and gates as 267.

**Cluster 269: `hl_inflow`** (`apex/hl_inflow.py`). Hyperliquid's daily total value locked (DefiLlama), its 7-day log change z-scored over
90 days, a day late. `inflow_majors`: long BTC, ETH and SOL after a positive reading, flat otherwise, at 10 % vol, against the basket
always held and random timings. `inflow_carry`: the running carry sleeve at 1.5x after a positive reading and 0.5x after a negative one,
read as the overlay on the sleeve at 1x. Development 2023-09-01 to 2025-06-30, holdout 2025-07-01 to 2026-10-31. Gates as above.

What "goes into the stack" means if one passes: its holdout first, then a paper book scored forward like every other part; the dynamic
stack admits a part on its own forward record (28 days, Sharpe 1 or more, under 5 % drawdown) and stack_combo's half of it follows. Nothing
is added to stack_max, the testnet copy or the mainnet pilot's shares by a backtest alone.

Run order (the Control Center's research queue, apex/research_jobs.py): flow_mm, move_fade, lvn_reject, hl_inflow, then the daily bars and
factor_zoo. Three clusters: the firm-wide count rises by one for each when it runs.
