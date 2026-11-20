## `meme_perps`: the carry, trend and weekend-fade families on meme coins only, under meme caps (one cluster; registered 2026-11-20 before any result existed)

The owner asked for a meme book on Hyperliquid perps for APEX 2.0. Research only: no order path, no sleeve, nothing a stack reads.

**What was already tested here, and is not repeated.** Searched `docs/HL_EDGE.md` for "meme", "kPEPE", "FARTCOIN", "bvol" and "vol". "meme" and "kPEPE" appear nowhere; FARTCOIN, PENGU and PUMP appear only inside cluster 49's list of coins with a spot pair (a spot-perp carry), and FARTCOIN among stuck testnet legs. So no meme-only universe has been tested. What has been tested, always on the 50 largest coins by volume (memes a handful of names among them), with flat 2 or 6 bp slippage and no per-coin cap:
- funding carry: `native_carry` 0.07 Sharpe on development (cluster 38), `binance_carry` 1.25 then 0.69 on its holdout (clusters 41 to 43), `carry_rotation` (49, 50);
- trend: `native_trend` (cluster 42), whose 0.95 came from 2023 when 2 coins were eligible, and which is 0 after;
- the crypto weekend fade: `alt_weekend` (cluster 83), -0.25, cost takes it; `bn_fade` (112) did not replicate the stock-perp fade on Binance; `hl_lottery` (99), which ranks lottery-like coins, failed development at 0.70.
The core book's weekend fade (`hl_xyz.weekend_fade`, `stack_exec.fade_targets`) holds stock perps while the stocks' own market is shut, so it has no meaning on a coin that never closes. It is not reused; the weekend family here is cluster 83's rule restricted to memes. If the main agent judges the top-50 results enough to settle the question, skip this registration: the new content is the meme-only universe, the caps and the liquidity-scaled cost.

**What it tests.** Whether the three families that have worked on the core book earn a net edge on meme perps, where retail lottery demand and crowded funding are concentrated, after meme-specific caps and a cost that rises as liquidity falls, against the same rules on random signs.

**The rule** (`apex/meme_perps.py`; every number is a named constant there):
- **Universe.** Hyperliquid perps in the sector map's meme categories (`data/events/sectors.json`, CoinGecko, key containing "meme"; `kPEPE` is read as PEPE), plus the hand-made list `HAND_MEMES` (made 2026-11-20: kPEPE, FARTCOIN, WIF, POPCAT, kBONK, kSHIB, MEW, BRETT, TRUMP, PENGU, USELESS, PUMP, DOGE, kFLOKI, kNEIRO, GOAT, MOODENG, PNUT, CHILLGUY, TURBO, BOME, PEOPLE, SPX, MELANIA, VINE). If the map is absent the hand list alone is used. A run prints which, and which hand-list names the venue does not list.
- **Daily bars.** `hl_search3.extended_panel` (the repo's Hyperliquid perp loader): close, dollar volume and daily funding.
- **Eligibility each day.** 7-day median of daily dollar volume to the previous close at least $5M, and more than 60 priced days.
- **Carry** (reused: `hl_edge.balanced`, native_carry's signal): short the third paying longs the most 7-day funding, long the third paying shorts most; at least 6 eligible coins or flat; set on Mondays, held to the next Monday.
- **Trend** (reused: `fund/hl_shadow.trend_weights`, direction only): sign of the 20, 60 and 120-day moves in the book's own form; daily.
- **Weekend fade** (reused: `hl_more.weekend_signal`): at Sunday's close long the worst third of Saturday and Sunday's move, short the best, out at Monday's close; at least 6 eligible coins.
- **Sizing.** Inverse 30-day volatility, summed |w| = 1 per family, each coin clipped at 5 %; a third of the book to each family; weights netted by coin; coin cap 5 % and gross cap 1x applied again to the sum. Clipped, not redistributed: with fewer than 20 tradable coins the book sits under 1x.
- **Cost.** `venue_profiles` Hyperliquid taker fee (4.5 bp a side) plus slippage of 2 bp x ($100M / 7-day median volume), between 2 and 30 bp a side; delisting exit and penalty as HL_EDGE 95; funding charged as paid.
- **Periods.** Development 2023-06-13 to 2025-06-30. Holdout 2025-07-01 to 2026-09-30.

**The control.** The same coins, days, spells and sizes with a random sign per spell, for each family (timing, selection and turnover kept, direction not), 30 draws, seed 37. Reported with the one-day-late and double-cost books and each family alone (not gated).

**The bar.** Development: net Sharpe above 0.75, above 0 with entry one day late and at double cost, and above the control's mean plus 2 sd. A pass opens the holdout once (`--open-holdout`, only after a development pass; the file `reports/meme_perps_holdouts_opened.txt` notes a repeat): Sharpe above 0.5, above 0 late and at double cost. A pass earns a forward paper record and a later registration for any traded sleeve; it changes nothing by itself.

**Known weaknesses, stated before the run.** (1) The meme tag is today's: coins that grew into the list are in, coins delisted untagged are out. The control is sign-symmetric, so the remaining bias favours trend. (2) The meme list is short (about 10 to 20 tradable names), so the 5 % cap binds and the book is under-invested; its Sharpe is of a small book. (3) `extended_panel` values volume after the bulk stats end (2026-04-03) as candle volume x (open + close), about twice dollar volume (unverified; not changed, as the loader is shared); the $5M filter is about half as strict there. (4) The slippage curve is an assumption, not a measurement of meme depth: the recorded tape could replace it.

**One cluster.** The trial count goes up by one.
