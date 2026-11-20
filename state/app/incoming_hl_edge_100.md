
## 100. Every venue, the hedged funding gap, CFD trend and per-market tuning (clusters 270 and 271, registered 2026-11-19 before running)

The owner: test the ideas on Binance, Bybit, OKX and IC Markets' CFDs as well, cross-asset and cross-venue; tune per market where markets
differ; find which strategies move together. Data added (`apex/venues.py`, research queue): Bybit's and OKX's USDT perps listed today
(daily bars and funding; OKX serves about three months of funding), and the daily bars and cost settings of every forex, metal, index and
energy symbol the PC's MetaTrader 5 terminal serves (read only; nothing in research calls an order function). Today's listings carry
survivorship that Binance's archive does not, so venues are compared on the coins they share.

**Cluster 270: `cross_venue`** (`apex/cross_venue.py`, rules in its docstring).
- `replication`: cluster 57's three daily sleeves on Binance, Bybit and OKX, on the coins all three list, each venue's own fee. A table and
  a correlation matrix, never a gate: a rule that failed on one venue is not given a second chance on another.
- `funding_gap`: the hedged cross-venue carry, new: per coin, short the venue whose last-7-day funding is higher and long the other, equal
  dollars, Mondays, only when the gap is at least twice the four legs' round trip. Pairs Binance-Bybit, Binance-Hyperliquid,
  Bybit-Hyperliquid. Earns the gap, pays the basis and the costs. Section 38's `venue_spread` was the unhedged, one-legged form.
- `cfd_trend`: `ts_trend`'s rule on the terminal's CFDs, inverse volatility at 10 %, the symbol's median spread plus 0.7 bp, 3 % a year of
  gross for financing (estimated: swap history is not served). Development 2015 to 2022, holdout 2023 on.
- Gates for `funding_gap` and `cfd_trend`: Sharpe above 0.75, positive a day late and at double cost, above 20 random-sign controls' mean
  plus 2 sd, deflated Sharpe above 0.90 at the firm's count. Crypto development 2022-06 to 2024-12, holdout 2025-01 to 2026-10.
- Also reported: the correlation of the new streams with Binance's three sleeves.

**Cluster 271: `per_market`** (`apex/per_market.py`). Does choosing trend's lookbacks per market help out of sample? Each year, per market
the best of three lookback sets over its previous two years, against the best single set pooled over all markets and against the running
(20, 60, 120), scored on the next year, on Binance's 50 most traded perps and on the CFDs. Gate: per-market beats both, paired over
market-years, with t of 2 or more. Failing, no running rule is tuned per market; passing, tuning a running sleeve is still its own test and
the owner's go.

Run order: venues_bybit, venues_okx, venues_mt5, cross_venue, per_market. Two clusters; the count rises by one for each when it runs.
