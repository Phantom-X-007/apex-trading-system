# DRAFT registration: extraction and market-structure pool census, plus three replay rules (2026-12-09)

Status: **DRAFT registration only.** It is not merged into `docs/HL_EDGE.md`, and the trial count is unchanged (`REGISTRY_TRIALS` = 320). It was written at 2026-12-09T04:14Z, **before** any replay result below was computed. Only the descriptive pool sizes (section 1) had been looked at.

## 1. Census (descriptive, not a trial)

A pool is money that changes hands every day because of a market-structure rule (funding, a liquidation backstop, a book that crosses another book). Its size is measured from public data, in USD per day, over a named window:

| Pool | Source (all public, read-only) | Size measured as |
|---|---|---|
| HL funding stream | `fundingHistory` (hourly, 30 d) and current `openInterest` (`metaAndAssetCtxs`) | sum of hourly rate x OI (USD). Current OI stands in for past OI. |
| HLP (backstop liquidations + MM) | `vaultDetails` HLP parent `0xdfc2…f303` and its 7 children | Change in the parent's `pnlHistory` per window. Child PnL is shown but not added. |
| Cross-venue funding spread | HL `fundingHistory`; Bybit `/v5/market/funding/history`; OKX `/api/v5/public/funding-rate-history`; Binance `data.binance.vision` monthly `fundingRate` | For each coin and venue pair, |hourly-equivalent rate gap| x a capacity cap |
| HIP-3 cross-dex book crossings | the full-rate recorder's BBO tape (`data/fullrate/hl`, 2026-11-29..12-08) for the 21 names on xyz plus io or para | Episodes where one listing's bid sits above the other's ask after two taker fees |

Competition is counted where the data shows it: who receives the pool (HLP depositors pro rata, the holders of the paying side, and the addresses that close crossings).

## 2. Replay rules (fixed now, before any replay was run)

### R1 `hip3_cross_touch`: crossed books on two builder dexes, taker-taker
- **Pairs.** The 21 names listed on xyz and on io or para (HL_EDGE 104's list). A pair is skipped if its mids differ by more than 5 %, since that means a different scale.
- **Quotes.** The recorder's BBO, exchange time. A quote older than 2 s is not a quote.
- **Entry.** At decision time t, with A the cheap listing and B the rich one, the edge is `e = (bid_B - ask_A) / mid - 2 f` (bp), where `f` is the taker fee per leg. Enter when e > 0.
- **Latency.** The fill uses the first quotes with exchange time ≥ t + 300 ms. If the books are no longer crossed by more than 2 f by then, there is no trade.
- **Size.** min(ask size of A, bid size of B, $25,000) per leg, at the touch only.
- **Exit.** At the first later time the reverse touch is non-negative, `bid_A - ask_B >= 0`, taking both legs as taker (2 f), again 300 ms late. If that never happens, the position is marked at the executable reverse touch at the end of the data.
- **Fees.** Growth mode 0.9 bp taker on every leg of these markets (GROUND_TRUTH 1.1; each listing's `growthMode` read from `meta`). A listing outside growth mode pays 9 bp.
- **Funding.** Each leg's recorded hourly funding (ctx tape), charged while held.
- **Stress tests.** Double fees; 1,000 ms latency.
- **Control.** The same entry times with a random side.
- **Bar (development read).** Net PnL > 0 at double fees and at 1,000 ms; above the random-side control; at least 20 closed round trips. The tape covers only 10 days (recorder retention), so this is evidence, not a verdict. A pass earns a forward paper record, not capital.

### R2 `xvenue_funding_spread`: HL perp against a CEX perp, persistence-filtered
- **Data.** Hourly-equivalent rates: a CEX rate is spread evenly over its own interval (GROUND_TRUTH 1.2; never compare raw rates).
- **Signal.** The gap is `g = r_HL - r_X`, per hour. At each UTC day close, take the trailing 72-hour mean of g. If |mean| x 8760 > 25 %/yr, hold the next day short the payer side and long the receiver side, for each coin and venue X in {Binance, Bybit, OKX}.
- **Costs.** On entry, exit and flip: HL taker 4.5 bp + 2 bp slippage, and CEX taker 5.5 bp + 2 bp, per leg, per side.
- **Capacity.** 1 % of the HL open interest per coin.
- **Stress tests.** One day late; double cost.
- **Control.** 200 day-shuffled signals.
- **Bar.** Net Sharpe ≥ 0.75 on the development window 2026-11-09..12-09; positive at one day late and at double cost; above the control mean + 2 sd. Not executable from this PC: the CEX perp leg needs a server abroad and the owner's venue-counsel answer (AGENT_HANDOFF go-live blocker 4).

### R3 `hlp_hold`: always in HLP, with the 4-day lockup
- **Returns.** The HLP parent's `pnlHistory` over `accountValueHistory`, per window, from 2023-05-10 to now.
- **Reported.** The annualised return, the worst 14-day window, and the correlation of 14-day HLP returns with HL funding received by a short (the carry book's leg), to measure HLP as a crash hedge for carry.
- **Bar.** A descriptive read only, with no trade rule to overfit. Depositing is the owner's call (it moves funds).

### R4 `hip3_tradfi_funding_spread` and R5 `hl_internal_funding_floor_spread` (added 2026-12-09T04:40Z, before either was run)

**Why added.** The descriptive census (section 1) showed the HIP-3 xyz dex holds $3.85B of open interest. Its funding sits far from the floor on commodities and some stocks: on the 04:30Z snapshot, BRENTOIL was −106 %/yr and CL −35 %/yr. Two rules test whether that gap can be held against a hedge. Both use R2's signal and decision clock unchanged: the trailing 72-hour mean gap, a 25 %/yr threshold, decided at the UTC day close and held the next day.

- **R4 pairs (HIP-3 against a CEX TradFi perp of the same underlying).** The mapping is fixed now and not extended after the read:
  - `xyz:GOLD` against OKX `XAU-USDT-SWAP` and Bybit `XAUUSDT`;
  - `xyz:SILVER` against OKX `XAG-USDT-SWAP` and Bybit `XAGUSDT`;
  - `xyz:CL` against OKX `CL-USDT-SWAP` and Bybit `CLUSDT`;
  - `xyz:BRENTOIL` against OKX `BZ-USDT-SWAP`;
  - `xyz:NVDA` against OKX `NVDA-USDT-SWAP` and Bybit `NVDAUSDT`;
  - `xyz:SKHX` against Bybit `SKHYNIXUSDT`;
  - `xyz:CRCL` against Bybit `CRCLUSDT`.

  The symbol `SPX` on both CEXs is a memecoin, not the index, and is excluded.
- **R4 costs.** HIP-3 leg: 0.9 bp taker + 1 bp slippage. CEX leg: 5.5 bp + 2 bp. Charged per leg per side.
- **R4 capacity.** 1 % of the smaller of the two listings' open interest.
- **R5 pairs (both legs on Hyperliquid, executable from this PC).** `xyz:GOLD` against the main-dex `PAXG` perp, and each xyz/io/para twin of R1.
- **R5 costs and capacity.** 0.9 bp + 1 bp on a HIP-3 leg; 4.5 bp + 2 bp on a main-dex leg. Capacity is 5 % of the smaller listing's open interest.
- **Stress tests, control and bar.** As R2: one day late, double cost, and 200 day-shuffled signals. The bar is net Sharpe ≥ 0.75 and both stress readings positive.
- **Window.** 30 days to 2026-12-09 for HL, Bybit and OKX. Binance TradFi perps are not reachable from this PC and are left out.

### R6 `hl_spot_perp_carry_ext` (added 2026-12-09T05:05Z, before it was run)

**Why added.** The census found HL spot pairs that hedge perps Binance spot cannot. The carry book's `CC_HL` (HYPE, UBTC) does not hold them.

- **Pairs (fixed now).** Spot first, then the perp it hedges:
  - `UZEC/USDC` against `ZEC`;
  - `HXMR/USDC` against `XMR`;
  - `USOL/USDC` against `SOL`;
  - `UETH/USDC` against `ETH`;
  - `XAUT0/USDC` against `xyz:GOLD`;
  - `NVDAX/USDC` against `xyz:NVDA`.

  HYPE and UBTC are not tested: they are `CC_HL`'s, scored forward there.
- **Rule.** At each UTC day close, hold long spot and short perp the next day if the perp's trailing 72-hour mean funding is above 8 %/yr; otherwise be flat. There is no short-spot side: HL spot cannot be shorted.
- **P&L per day.**
  - Funding received by the short: −rate x perp notional, summed over the hour's settlements.
  - Basis: the change of (spot close − perp close) on hourly candles x quantity.
- **Costs.** Spot taker 7 bp and perp taker 4.5 bp per side (HIP-3 growth mode 0.9 bp), plus each leg's measured impact at the position size. The impact walks the live L2 book read at 2026-12-09 ~05:10Z, which is applied to every day: a stated approximation, since the historical spot books are not public.
- **Size.** $100,000 of spot per pair, capped at 5 % of the spot pair's 24-hour volume.
- **Stress tests and control.** One day late; double cost; 200 day-shuffled signals.
- **Bar.** Net Sharpe ≥ 0.75; both stress readings positive; above the control mean + 2 sd.

One cluster per rule when registered. Nothing is armed, signed or sent by any of the six.
