## `vol_premium`: a short 7-day straddle with a 10 % out-of-the-money put, on Binance's BVOL index (a PROXY; one cluster; registered 2026-11-20 before any result existed)

The owner asked for a volatility-premium and tail-hedge study for APEX 2.0. **This is a proxy, not real option prices.** Every option is a Black-Scholes value (zero rate) at an implied volatility read from Binance's BVOL index (`apex/data/bvol.py`, last reading of each UTC day, BTC and ETH), settled on Binance's daily spot close. There is no skew, no term structure (the index's own horizon is not 7 days and has not been checked), no real bid-ask beyond fixed haircuts, no margin and no mark-to-market between sale and expiry. A pass justifies one thing: paying for Deribit option data and opening an account to run the real test. **It never justifies trading, sizing or wiring anything.** The module prints this on every run.

**What was already tested here, and is not repeated.** Searched `docs/HL_EDGE.md` for "bvol", "vol", "straddle", "short vol". BVOL appears in cluster 109 `vrp_timing` (implied less 30-day realised above its median: hold BTC and ETH long; failed, mostly the long market, control mean 0.50 sd 0.50), cluster 117 `spy_vrp` (the VIX version, failed) and cluster 267 `move_fade` (BVOL over the square root of 365 as the expected daily move, for levels). The idea mill's "volatility" lens only generates hypotheses. Nobody has priced an option structure or sold volatility: the premium is tested here for the first time, and only as a proxy.

**What it tests.** Whether implied volatility, as BVOL reports it, exceeds what BTC and ETH then deliver by more than a hedged seller's costs, in a form (sell the 7-day at-the-money straddle, hedge with a 10 % out-of-the-money put, settle on spot) whose bad days are known.

**The rule** (`apex/vol_premium.py`; every number is a named constant there):
- Each day a seventh of the notional enters (seven weekday tranches, as `hl_angles`), BTC and ETH half each, notional equal to capital, no leverage.
- Sell a 7-day at-the-money straddle (strike = the day's spot close) priced by Black-Scholes at BVOL less 1 vol point (a half-spread). Buy a put struck 10 % below spot at BVOL plus 2 vol points (flat BVOL: no skew in the base case). T = 7/365, zero rate.
- Settle seven days later on the spot close: the straddle pays |S - K|, the put max(0.9 K - S, 0). Result is realised on the settlement day. Opening fee per leg: the Deribit taker rate in `venue_profiles` (5 bp of spot, unverified there) capped at 12.5 % of the leg's price (the published rule as known, unverified).
- The put hedges the downside only. A rise in spot leaves the short call unhedged; the loss is not capped, and the output prints the worst and best weeks and the weeks lost over 5 %.
- Periods: development 2023-06-01 to 2025-06-30 (the BVOL archive starts mid 2023); holdout 2025-07-01 to 2026-09-30.

**The control.** The same trades priced at the 30-day realised volatility to the entry close instead of BVOL (what the same sale earns with no implied-volatility information; it should sit near cost).

**The bar.** Development, all of: net Sharpe above 1.0 on the daily record (annualised at 365); the book less the control has t of 2 or more on weekly sums (the tranches overlap, so daily t would be too large); Sharpe above 0 at double cost (haircuts and fees), with the put priced at BVOL x 1.25 (a stand-in for skew), and priced from the previous day's BVOL; the block-bootstrap 95th-percentile drawdown under 25 % (`hl_edge.report`). A pass opens the holdout once, only after a development pass: Sharpe above 0.5, above 0 at double cost and with the put skew, drawdown gate as before. A pass at either step is a proxy result only (see above).

**Known weaknesses, stated before the run.** Skew makes a real 10 % put cost more than BVOL prices it, which flatters the hedge. The record is realised at expiry, so drawdown and Sharpe look better than the marked book would. BVOL is thinner than Deribit's and may sit at a different horizon. Two years of development is one or two volatility regimes: a short-volatility record is the kind that looks good until the tail arrives, so a high Sharpe here is weak evidence. Notional-equals-capital hides real margin.

**One cluster.** The trial count goes up by one.
