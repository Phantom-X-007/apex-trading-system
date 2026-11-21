# Idea triage: every queued idea from APEX's AI idea generator (2026-11-07 to 2026-11-21)

Written 2026-11-21. Input: the 13 files in `state/ideas/` (read only), 530 queued entries, 294 distinct names, plus the two
`notes_20261120*.md` briefs and the 32 generator-rejected entries. Read against CLAUDE.md, GROUND_TRUTH sections 1 to 5, SYSTEM.md
("What the evidence has taught the system"), docs/HL_EDGE.md (cited as `C<n>` for clusters and `s<n>` for sections), the cluster
inventory in docs/pending/autopsy_inventory.md, ESTATE_LEDGER.md (clusters 211 to 253), MASTER_PLAN.md's kill list and DATA_CONTRACTS.md.
**Nothing was built or run, and no price or return was read.** Machine-readable form: `docs/idea_triage.csv` (one row per family).

## Summary

The 530 entries reduce to **98 families** (same mechanism and signal, different name or wording).

| Class | Families | Names | Queued entries |
|---|---|---|---|
| BUILD | 2 | 3 | 7 |
| DATA | 2 | 5 | 8 |
| IN PROGRESS (another agent is building it) | 6 | 21 | 41 |
| DONE (tested, registered, or a trivial variant of a failed test) | 40 | 163 | 296 |
| VENUE (needs another venue or a legal decision) | 9 | 25 | 47 |
| REJECT | 39 | 77 | 131 |
| **Total** | **98** | **294** | **530** |

The generator mostly reproduces closed questions. 56 % of entries (296) are already settled in HL_EDGE, and another 25 % (131) are
wrong, unusable at our costs, or not strategies. Only **four families** are new and sound enough to score, and only **two** of those
can be tested on data the repo already has.

**Ranked BUILD and DATA families** (each criterion scored 1 to 5; total out of 30):

1. `index_change_flow` (DATA, 21). Passive funds must trade at an S&P 500 / Nasdaq-100 change, and the xyz single-stock perps follow
   the stock. As written, the four source ideas are wrong: Hyperliquid has no constituent indices. The restated version needs the
   dated index-change list (free, not recorded).
2. `futures_delist_unwind` (BUILD, 19). Binance forces every position in a delisted USD-M perp closed by a stated time. Short the coin
   into that time. HL_EDGE s30 left these notices out of C204.
3. `shock_cross_section` (BUILD, 18). After a BTC hour of -2.5 % or worse, go long the alts that held and short the ones that broke,
   for 12 h. Continuation, in line with the finding that cascades continue.
4. `deposit_gate_premium` (DATA, 18). When an exchange suspends a coin's deposits or withdrawals, the arbitrage stops and a premium
   opens. gate_recorder has recorded this only since 2026-11-11; its count is due 2026-12-09.

**Registration drafts: two, not eight.** Only `futures_delist_unwind` and `shock_cross_section` qualify as BUILD and are not already
in progress. Their drafts are `docs/pending/triage_futures_delist_unwind.md` and `docs/pending/triage_shock_cross_section.md`.
Drafting six more from DONE or REJECT families would register tests whose verdict is already known or whose mechanism is wrong. Each
registration also raises the firm trial count (302 now), which deflates every result in the book. The two DATA families cannot run
until their data exists.

**In progress elsewhere.** Six families overlap work another agent is already doing; they are marked IN PROGRESS, not duplicated:

- `funding_cap_fade` (funding_cap_decay)
- `new_perp_funding` (perp_launch_cap / listing_funding_revert; nine names)
- `quarter_end_delever` (q_end_oi_cap)
- `ex_dividend_perps` (builder_ex_div)
- `idle_cash_vault_yield` (idle_yield)
- `maker_by_activity` (carry_maker24)

The family table gives that agent the related failed clusters and the premises to check first. These include the "24 h funding
holiday" on new Binance perps, which four ideas assume and the repo does not establish.

## Scores

| Rank | Family | Class | Total | mechanism | novelty | capacity | cost robustness | data readiness | fit with stack_core |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `index_change_flow` | DATA | 21 | 3 | 5 | 3 | 4 | 2 | 4 |
| 2 | `futures_delist_unwind` | BUILD | 19 | 3 | 4 | 2 | 3 | 3 | 4 |
| 3 | `shock_cross_section` | BUILD | 18 | 2 | 3 | 3 | 3 | 4 | 3 |
| 4 | `deposit_gate_premium` | DATA | 18 | 4 | 4 | 2 | 3 | 1 | 4 |

## In-progress families: what the builder should carry

| Family | Related evidence the builder should not re-learn |
|---|---|
| `funding_cap_fade` | C81 funding_spike fails (0.41), C131 hl_spike (-0.48), C282 cap_switch fails (t 1.13); caps differ by symbol and over time |
| `new_perp_funding` | C48 young_short fails holdout, C108 spot_debut (-0.52), C246 notice priced within the first hour; "funding holiday" premise unverified |
| `quarter_end_delever` | About 16 quarter-ends 2022-2026: judge on events, not days; C79 tom fails |
| `ex_dividend_perps` | Nothing in HL_EDGE; ex-dates need Yahoo's dividend events (not on file); Binance TradFi version is VENUE |
| `idle_cash_vault_yield` | No USDC perp exists to short; HLP returns are MM P&L with a lock-up; C140 measured lending at 3.22 % on one day |
| `maker_by_activity` | Maker-first replay loses to adverse selection (reports/maker_exec_251); C294 rebalance_clock registered |

## Patterns

### What the generator over-produces

- **Binance's announcement catalog.** 75 names (123 entries) depend on a Binance notice: leverage tiers, tags, collateral, tick
  sizes, Launchpool, Earn, burns, listings and delistings. These notices have failed three times (C204 and C207 failed on their
  control; C246 found the notice priced within the hour). Most of the rest are administrative changes with nobody forced to trade.
- **Holds shorter than a day.** About 85 names (about 160 entries) hold for under 24 hours. SYSTEM.md lesson 1 (13 bp a round trip
  decides short horizons) kills them before the signal is read. Most are hourly forms of signals that already failed weekly.
- **Delisting.** 20 names in 7 families (24 names mention delisting): C204 seven times over, C204's ruled-out opposite, C286's two signs, Binance-only basis
  trades, two sign errors and one new idea (the futures delisting).
- **Attention and positioning data that already failed:**
  - Wikipedia views and edits: 15 names (C179, C180)
  - CFTC COT: 10 names (C181, C200)
  - macro series as BTC timers: 11 names (C201, C116-120)
  - stablecoin supply: 9 names (C95, C157)
  - ETF flows: 8 names (C202)
  - trade size and trade count: 11 names (C182)
  - open interest: 8 names (C47, C136, C242, C244)
- **Unlock event-day cuts.** 9 names, after s26 wrote "the unlock family is now mapped; another horizon or cut of it adds a trial
  and no new return".
- **Re-sending its own output.** 294 names over 530 entries:
  - 2026-11-21's tandem file holds 88 entries and **no** new name.
  - 2026-11-20's tandem file adds 18 new names in 106 entries.
  - The 11-07 tandems repeat the plain files they follow.
  - Name-level de-duplication misses near-duplicates: there are 13 wiki and 11 trade-count wordings.

### Already dead (do not let it propose these again)

- carry restated on one coin or a pair (C38, C43/45, C121-125, C141)
- the cross-venue funding gap (C46, with C270, C287 and C293 registered)
- venue price gaps (C38, C92, C70, C272)
- the Korean premium as a signal (C194-196)
- attention (C179, C180, C38)
- COT (C181, C200)
- macro timing of BTC (C116-120, C201, C138)
- stablecoin supply (C95, C157)
- ETF flows (C202)
- on-chain valuation (C198, C199, C94, C172)
- trade size, taker flow and the spot/perp share (C182, C183, C91, C188)
- open interest (C47, C136, C242, C244)
- BTC-alt lead-lag (C243, MASTER btc_lead)
- reversal (C53, C102)
- pairs (C245, C254)
- vol timing (C109, C249)
- exits (C277-280)
- the dated-future premium (C208)
- unlock cuts (C149-176)
- Binance warning and leverage notices (C204, C207)
- interval switches (C282)
- settlement timing (MASTER funding_clock)
- listing jumps (C246, C48, C108, C197)

### What it misses (against the owner's notes of 2026-11-20)

- **Options.** No idea prices an option. BVOL appears only as a directional timer, although the notes ask for premium selling, tail
  protection for the carry book and term structure. C289 vol_premium was written by hand.
- **Meme coins, launch to listing.** Zero ideas on Solana or Base, bonding-curve graduation, DEX pool creation, or a perp listing of
  a meme already trading on-chain.
- **Prediction markets against public models** such as weather: zero ideas. The four outcome ideas all key off the perp.
- **Public positioning that APEX already records:**
  - wallet_book (300 ranked wallets)
  - vault_book
  - declared TWAPs (s47)
  - the fresh-wallet and levered-wallet cohorts (s56)

  No idea reads any of them. The notes' own example, a skilled-wallet cohort against a high-leverage cohort as a neutral spread, was
  never produced.
- **Propagation from informed exits** (C281 whale_exit, written by hand) and **capital rotation across venues and books**: zero ideas.
- **Builder markets as information.** Hyperliquid's weekend index and stock prices as a lead for Monday's cash or CFD open: zero
  ideas (only the fade). Asian builder stocks during home holidays: zero (C302 holiday_fade was written by hand).
- **Hyperliquid's own rule events:** zero ideas. Examples are HL perp delistings, a HIP-3 market leaving growth mode, open-interest
  caps, and mark-bound hits on weekends. Binance's rule events, by contrast, are mined 75 ways.
- **Combining two live systems**, which the notes ask for explicitly. "Breed" ideas mostly stack one filter (funding, wiki) on one
  dead signal.
- **A stated bad day.** The notes require each idea's bad day. The schema has a statistical falsifier, and a loss scenario is
  rarely given.

### Generator quality, for whoever tunes it

- **Factual errors**, each of which makes the idea impossible as written:
  - a simultaneous 1 h and 8 h funding rate on one Binance symbol
  - VIP tiers reset on 24 h volume
  - margin tiers set by price
  - Launchpool locking the new token
  - shorting a "USDC perp" or stablecoin perp as a hedge
  - shorts "earning" negative funding (2 ideas)
  - Hyperliquid index constituents and index trackers
  - vault deposits forcing the leader to buy
  - futures prices in the COT report
  - CME bitcoin settling on the 7th business day
- **Look-ahead built in:**
  - daily Wikipedia views used hourly
  - ETF flows used before they are published
  - "first non-null funding" taken as the listing time
  - MVRV used at T+0
- **Its own review is not acted on.** 195 of the 530 queued entries carry a `review` that names a fatal flaw, and they remain in the
  queue.
- **The rejection filter is unreliable** (32 entries, 20 names).
  - It labels `month_rebal` and `vol_entropy_flow` "prohibited: front-run", and `unlock_clock_short`, which uses public schedules,
    "prohibited: Insider".
  - It catches only exact-name repeats. One wiki idea was rejected as repeating attention_fade while thirteen others passed.
  - Of the 20 rejected names, the rejections stand on the merits for all but one: `hl_gold_btc_corr` was rejected only for a missing
    cost field and would be REJECT here anyway (a 1 h, 3 % gap trade). `delist_peer_fade` (OKX) is VENUE, as its rejection says.


## Method and definitions

- **Family.** Entries with the same mechanism and the same signal, whatever the name. Exact duplicates (the same name; every repeated
  name carries an identical signal in every file) are merged first; near duplicates are merged by reading each mechanism and signal.
- **n_duplicates** (CSV) = queued entries folded into the family, less one.
- **source_files** (CSV) lists every file that contributed an entry.
- **Classes.**
  - DONE: tested, registered (C285, C286, s47), or a variant of a failed test whose failure reason still applies. Where it does not,
    the reason says so (`weekend_fade_exit`).
  - BUILD: new, with a counterparty who is forced or paid to trade, and testable on data the repo holds or already fetches.
  - DATA: sound, but needs data not recorded.
  - VENUE: needs Binance, Upbit, OKX, IC Markets trading or DeFi.
  - REJECT: wrong or weak mechanism, look-ahead, cost, contradicts a known fact, or not a strategy.
  - IN PROGRESS: overlaps the other agent's builds (audit fade_cross_only, fade_index_hedged, fade_residual, carry_maker24,
    carry_rebuild_4h, idle_yield, and the four 2026-11-21 ideas).
- **Scores** (BUILD and DATA only), each 1 to 5:
  - mechanism strength
  - novelty against HL_EDGE
  - capacity at $100k-$250k
  - cost robustness (holding period against the 13 bp round trip)
  - data readiness
  - fit with stack_core (diversifies carry, bayes_band and the weekend fade)

  Rank is by total, with ties broken by data readiness.

## Not verified here

These facts come from venue documentation or memory, not from the repo:

- Binance VIP tiers use 30-day volume and BNB balance.
- Launchpool stakes BNB or FDUSD.
- CME bitcoin futures settle to the CF reference rate on the last Friday.
- The US has no wash-sale rule for crypto (affects `tax_loss_december`).
- A Hyperliquid vault deposit does not resize the leader's positions.
- Hyperliquid spot lists a USDT0/USDC pair.
- Wikipedia hourly views are available only from bulk dumps.

These are unknown until counted, and no count has been made: the number of Binance futures delistings and their Hyperliquid overlap,
the number of BTC -2.5 % shock hours, the number of xyz names that changed index, and whether Binance perp-delisting articles state
a parsable time. `data/lab`'s bar label is unestablished (GROUND_TRUTH s8); the shock draft checks it before running.

## Family table

Ordered by class, then by rank or number of entries. Source names with their entry counts follow in the next table; file names are
in the CSV.

| Family | Class | Score | Rank | Mechanism (one line) | HL_EDGE reference | Reason | Names / entries |
|---|---|---|---|---|---|---|---|
| `futures_delist_unwind` | BUILD | 19 | 2 | When Binance announces it will delist a USD-M perpetual, every open position must be closed by a stated time; the impatient side and spot-hedged carry holders unwind into the 1-3 days before it. | Not tested. HL_EDGE s30 (C204) left futures delisting notices out because their 2-3 days of warning were 'too short to trade' on its 14-day daily book. C204 and C207 failed because a hedged short on any thin coin earned as much on those days. | New: the closure is compulsory for every holder (C204's notices only warned; C207's only cut leverage). Testable on public data the repo already fetches: the notices catalog (needs a title parser for perpetual delistings and their close time), Binance daily and hourly klines (delisted symbols kept), metrics for the long/short tilt, Hyperliquid candles where HL lists the coin. The bar must beat C204's random thin-coin short control, which killed both earlier notice rules. | 2 / 4 |
| `shock_cross_section` | BUILD | 18 | 3 | After an hour in which BTC falls 2.5 % or more, coins that held up are the less levered ones and keep outperforming the ones that collapsed over the next 12 hours, as liquidations in the levered coins continue. | Not tested as a cross-section. Nearest: C243 lead_lag (BTC leads alts, negative after cost), C244 cascade_fade (fading cascades fails; MASTER_PLAN: cascades continue), C82 capitulation (long after market falls, -0.07). | New: the cross-section after a shock hour, traded in the direction the cascade evidence points (continuation), market-neutral. Hourly bars for 14 coins 2020-23 and 31 coins 2024-25 are in data/lab; a 12 h hold is long enough to face 13 bp a leg. Weak points: the mechanism is a story about leverage, not a named forced trader after the hour; events cluster in crashes. | 1 / 3 |
| `index_change_flow` | DATA | 21 | 1 | Passive index funds must trade a stock at the close of its index add or drop date; the stock's xyz perp follows the oracle, so the announcement-to-effective-date drift and its reversal can be traded on xyz at builder fees. | Not tested. As written the four ideas are wrong: Hyperliquid has no constituent indices or index trackers (xyz index perps are oracle-priced), so there is nothing to rebalance on the venue. | Restated on the real mechanism (S&P 500 / Nasdaq-100 changes), which has a forced counterparty (index funds). Needs the dated change list (free: S&P DJI and Nasdaq press releases; Wikipedia's S&P 500 changes table) and prices for every added name (Yahoo, free; only the ~70 xyz names are on file). Few xyz names change index each year, so a stand-in test on all changes since 2007 is the only way to get events; the post-2010 literature shows the effect shrank. | 4 / 5 |
| `deposit_gate_premium` | DATA | 18 | 4 | When an exchange suspends a coin's deposits or withdrawals the arbitrage tying its price across venues stops, so a premium opens and closes when the gate reopens. | Not tested. HL_EDGE s47: gate_recorder records Binance deposit/withdrawal switches and Upbit wallet states hourly from 2026-11-11 (no history is served); events are counted on 2026-12-09 before any rule, and a candidate rule (HL premium after Binance shuts every deposit network of a coin) is already fixed in apex/gate_recorder.py. | Sound (blocked arbitrage is a real reason for a gap) but the record starts 2026-11-11. The idea's own form (long the perp 24 h after 'withdrawals resumed', price below its 50-hour mean) should be added to the 2026-12-09 count as a second candidate, not built now. | 1 / 3 |
| `new_perp_funding` | IN PROGRESS |  |  | A newly launched perp opens with a crowded long premium (and high or suppressed early funding) that fades as the book deepens. | In progress (perp_launch_cap / listing_funding_revert). Related done: C48 young_short (fails holdout -0.69), C108 spot_debut (-0.52), C246 bn_listing_long perp arm (fails; the jump is over before the first full hour). | Overlaps the 2026-11-21 new-perp build. Nine names, one mechanism. Premises that must be checked against the funding archive before anything is read: a 24 h 'funding holiday' or 0 % cap on new Binance perps (stated by four ideas, not established in the repo); 'first non-null funding' as listing time (look-ahead if the archive back-fills). | 9 / 17 |
| `funding_cap_fade` | IN PROGRESS |  |  | Fade the crowded side when a perp's funding sits at (or near) its venue cap, because the capped rate under-pays the carry that would otherwise close the premium. | In progress (funding_cap_decay). Closest done: C81 funding_spike (fails dev 0.41), C131 hl_spike (-0.48), C282 cap_switch (fails dev, t 1.13 under 2). | Overlaps the 2026-11-21 funding_cap_decay build. The builder should carry three facts: the daily-sum spike (C81) and the interval-cut alarm (C282) on the same event already failed; Binance caps differ by symbol and changed over time (read per symbol, not 0.075 % or 0.1 % as the ideas assume); and 4-8 h holds meet the 13 bp wall. | 4 / 8 |
| `idle_cash_vault_yield` | IN PROGRESS |  |  | Park idle USDC in a Hyperliquid vault/HLP for yield, hedged by a perp short. | In progress (audit idle_yield). C140 idle cash (3.22 %/yr lending rate, one day's read). C40 vault selection fails (-0.55). | Overlaps idle_yield (what idle USDC earns on Hyperliquid). As written the ideas are wrong in two ways that idle_yield should not inherit: there is no USDC perp to short, and HLP's return is market-making P&L with a lock-up, not a hedgeable yield. | 4 / 8 |
| `ex_dividend_perps` | IN PROGRESS |  |  | A stock perp's oracle drops by the dividend at the ex-date open while perp funding does not pay it, so the perp short earns the drop unless the book pre-discounts it. | In progress (builder_ex_div). Nothing in HL_EDGE (grep 'dividend': only ETF closes used as stand-ins). | Overlaps the 2026-11-21 build. tradfi_div_adj is the same mechanism on Binance TradFi perps (Binance is VENUE); fold it into the builder version. | 2 / 4 |
| `quarter_end_delever` | IN PROGRESS |  |  | Institutions cut leverage into fiscal quarter-ends, so crowded high-OI, high-funding perps fall in the last days of a quarter. | In progress (q_end_oi_cap). Nearest done: C79 tom (month-end equities, -0.27). | Overlaps the 2026-11-21 build. Note for it: about 16 quarter-ends 2022-2026 on Binance's list, a few independent events, so the bar must be on events, not days. | 1 / 3 |
| `maker_by_activity` | IN PROGRESS |  |  | Send the rebalance as maker orders in quiet hours and taker in busy ones. | In progress (audit carry_maker24). SYSTEM.md open items: maker-first replay on the tape loses to adverse selection (reports/maker_exec_251). C294 rebalance_clock registered. | An execution rule, not a strategy; carry_maker24 already asks whether resting the carry rebalance pays. | 1 / 1 |
| `macro_btc_timing` | DONE |  |  | Time BTC (or ETH) on a macro series: AUD/JPY, copper, M2, T-bills, the Fed's balance sheet, DXY, oil, VIX, the 2s10s curve, 10-year yields. | C201 net_liquidity (Treasury cash + reverse repo) fails (0.50 under control + 2 sd); C116-120 fomc_drift, spy_vrp, vix_curve, credit_timing, risk_on_btc all fail; the macro perp book scored -0.15 (C138). | Every BTC timing rule here has failed the long-side bar (C95, C109, C120, C171, C172, C180, C196, C200-203, C209); a new macro series adds no forced counterparty, and weekly or monthly series give a few dozen independent bets. | 11 / 24 |
| `wiki_attention` | DONE |  |  | Wikipedia page-view spikes (or drops) as an attention signal, faded or followed. | C179 wiki_surge fails dev (-1.18); C180 wiki_quiet fails (-0.38 under random spells 0.36); C38 attention_fade (-2.18). | Thirteen wordings. The hourly ones need hourly views, which the repo's loader (daily REST series) does not have, so as written they read a daily number intraday (look-ahead). | 13 / 24 |
| `trade_size_churn` | DONE |  |  | Average trade size or trades per dollar as a retail-vs-institution signal. | C182 trade_size fails dev (-0.28; this venue -0.90). SYSTEM.md lesson 1 for the hourly forms. | Eleven wordings of C182. The hourly versions (1-12 h holds) pay 13 bp a round trip for a signal that had no edge at a week; the repo keeps only daily features of Binance hourly bars, so they also need a re-download. | 11 / 19 |
| `unlock_event` | DONE |  |  | Trade around a token unlock date, filtered by funding, volume, OI or sector. | C149 unlock_short and C152 unlock_30 survive; C161-176 map the family; s26: 'the unlock family is now mapped. Another horizon or cut of it adds a trial and no new return'; s25: the effect fits slow dilution, not a selling event near the date. | Event-day cuts of a signal whose evidence says the date itself is not where it pays; the netted unlock book already runs in stack_max. | 9 / 19 |
| `oi_price_patterns` | DONE |  |  | Open-interest change against price, funding, volume or market value (build-ups, flushes, divergences). | C47 oi_growth_fade (0.45) and liq_reversal (-3.34); C136 hl_oi_fade (-0.60); C242 oi_div (test 0.60, 2026 -1.25); C244 cascade_fade (2026 0.00); C165 mcap_size (-1.55). | Every OI form at daily and weekly scale failed; the hourly ones (4-8 h) add the cost wall. | 8 / 17 |
| `stablecoin_supply` | DONE |  |  | Stablecoin minting, burning or chain-level supply growth as a buy signal for BTC or a chain's token. | C95 stable_flow fails (1.00 under control + 2 sd 1.16); C157 chain_flow fails (-0.52). | Same series (DefiLlama / Coin Metrics), same lag problem; per-chain versions are C157. | 9 / 17 |
| `cot_positioning` | DONE |  |  | CFTC Commitments of Traders positioning (commercials, managed money, gold) as a BTC timing or direction signal. | C181 cot_pressure fails dev (-0.80); C200 tff_managers (asset managers in CME BTC) fails (0.00 under random spells 0.45). | CME bitcoin has no 'commercial' hedgers of the kind the ideas describe (TFF splits dealers, asset managers, levered funds); the report is Tuesday's positions released Friday. | 9 / 15 |
| `dated_futures_term` | DONE |  |  | Trade the dated-future premium against the perp or spot, including into expiry. | C208 term_carry fails dev (-3.75: the median premium 6.3 %/yr on BTC equals funding 6.5 %; held spread loses); registration: 'the opposite is not tried'. C203 basis_low fails. | The market prices the two as one thing; the expiry-window forms need Binance dated futures, which cannot be traded from here (VENUE as well), and a 0.5 % gap with three days left is what arbitrageurs remove. | 7 / 15 |
| `carry_restated` | DONE |  |  | Short what pays high funding (or long what pays negative), on one coin, a pair, or scaled by volatility. | Carry family: C38 native_carry, C43/45 binance_carry, C81 funding_spike, C105-107, C121-125 (carry_spread, carry_tight 0.11), C141 carry_cap (in the running book); cash-and-carry C37/44, C49/50, C89/90. | Each is a cut of the carry the book already runs; C123 found fewer names worse, C121 found scaling adds nothing. funding_duration's long-the-payer side contradicts the carry record. | 7 / 14 |
| `delist_notice_short` | DONE |  |  | Short a coin after Binance announces its spot delisting (or a monitoring tag), held into the delisting date. | C204 warned_short fails dev: 0.82 against a random hedged thin-coin short control of 0.51 (sd 0.47); a day late 0.35. C246: Binance notices are priced inside the first hour. | Seven wordings of C204. Earlier entry (30 min to 2 h) answers C204's decay but not its control failure, and C246 says the move is over before an hourly entry; the funding filter (notice_funding_trap) is a cut C204 ruled out ('no other floor, hold or split'). | 7 / 14 |
| `leverage_notice` | DONE |  |  | Trade a Binance leverage, margin-tier or position-limit change (short cuts, long raises). | C207 leverage_cut fails dev (control mean 0.63 above zero); registration: 'raises are not tried as a long, and neither is another floor, hold or cut size'. | Eight wordings; cuts are C207, raises were ruled out before it ran, maintenance-margin and limit changes come in the same tier tables. | 8 / 14 |
| `etf_flows` | DONE |  |  | Spot bitcoin ETF net flows as a signal for BTC, its basis or its funding. | C202 etf_flow fails on its own dates (1.30 under 1.90, random spells 0.42 sd 0.74). | Flows are published after the US close, so next-day and intraday rules (etf_inflow_lag at 10:00 UTC, etf_fund_timing within 4 h) are late or read the future; 'long funding' is not an instrument. | 6 / 10 |
| `onchain_valuation` | DONE |  |  | On-chain valuation or usage (MVRV, realised value, miner revenue, active addresses, TVL) against price. | C198 mvrv_low (-0.34); C199 active_growth (0.74, fails by 0.01, bar not lowered); C94 tvl_gap (-0.59); C172 hash_ribbon (0.45). | Same Coin Metrics and DefiLlama series; data is two days old. | 7 / 9 |
| `lead_lag` | DONE |  |  | Trade lags between BTC and ETH or alts (who leads, who decoupled). | C243 lead_lag (BTC leads alts: real before cost, negative after); MASTER_PLAN btc_lead (-6.26: harvestable only at maker or latency cost); C76 pca_statarb for the residual form. | The lag is real and is a latency trade, not a 4-48 h taker trade. | 4 / 8 |
| `exit_rules` | DONE |  |  | Exit rules (oldest-first, stale stops, volatility normalisation). | C277 leg_exits, C279 exit_suite, C280 exit_learn: every exit worse than holding. | Twelve exits failed on the same sleeves; vol_regime_exit and stop_stale name no direction. | 3 / 7 |
| `delist_peers` | DONE |  |  | Trade the sector peers of a coin Binance delists (contagion short or rotation long). | C286 delist_peers registered 2026-11-20 (both signs, two trials), not yet run. | Already registered with the sign chosen on development; a third copy adds a trial. | 4 / 6 |
| `funding_interval_change` | DONE |  |  | Trade a Binance perp whose funding interval is shortened (8 h to 4 h or 1 h). | C282 cap_switch fails dev (mean +3.1 %, t 1.13 under 2; control +0.26 %). | The same event read from the same funding record; following the trend instead of fading the crowd (funding_freq_carry) is the opposite, which a failed rule does not license. | 3 / 6 |
| `venue_price_gap` | DONE |  |  | Trade the price gap between Hyperliquid and Binance for the same coin. | C38 venue_spread fails dev (0.33); C92 tradfi_gap (-0.29); C70 twin_gap (-2.49); C272 venue_twins registered on full-rate quotes (s101). | A gap between candle closes is mostly the premium and asynchronous prints; a real gap closes in seconds, which C272 measures on quotes. Daily ranking of it restates venue_spread. | 4 / 6 |
| `binance_listing_jump` | DONE |  |  | Trade the first hours or days after a Binance listing notice (follow OI build-up, or fade the first-hour pop). | C246 bn_listing_long fails (the jump is over before the first full hour; 20 and 1 held events); C197 upbit_listing survives on Binance's list, fails on this venue (21 events); C48. | C246 measured that a Binance notice is priced within the first hour; a 1-2 h fade (binance_list_fade) would pay 13 bp into that and an OI-conditioned long waits past it. | 3 / 5 |
| `spot_vs_perp_volume` | DONE |  |  | Rank coins by spot against perp activity (leverage share). | C91 spot_led fails dev (-0.61); C188 leverage_share fails dev (-0.05). | Both signs and both forms already run. | 2 / 5 |
| `venue_funding_gap` | DONE |  |  | Short the venue paying more funding and long the other, hedged. | C46 venue_gap fails holdout (-1.69: costs take more than the gap); C239 stopped as a repeat; C270 cross_venue (not run), C287 funding_exits and C293 maker_46_243 registered. | Exactly C46; the maker and exit versions are already registered. | 2 / 5 |
| `builder_vs_binance` | DONE |  |  | Trade the funding or price gap between an xyz market and the same underlying's Binance TradFi perp. | C93 tradfi_fund fails dev (-5.03); C92 tradfi_gap fails dev (-0.29). | Exactly the two Binance-vs-xyz rules already run; Binance cannot be traded from here either. | 2 / 4 |
| `reversal_xs` | DONE |  |  | Cross-sectional reversal (gated by dispersion, or of recovery order after drawdowns). | C53 weekly_reversal (-0.95); C102 hl_reversal (-1.09); C85 alpha_pool reversal member. | Reversal had no edge after cost; a dispersion gate trades less of nothing. | 2 / 4 |
| `vol_timing` | DONE |  |  | Time BTC on implied (BVOL) or realised volatility against its own history. | C109 vrp_timing fails (1.19 under 1.50, 'mostly the long market'); C249 vol_managed_band fails one check; C289 vol_premium registered (sells the premium as a proxy). | Directional use of the vol premium failed; the premium itself is C289's question. | 2 / 4 |
| `korea_signal_on_binance` | DONE |  |  | Use Upbit volume or volatility as a retail-overheating signal for a Binance perp. | C195 korea_surge fails dev (-0.69); C194 kimchi_rel 0.50; C196 kimchi_market 0.02. | Same data and idea at daily scale failed; the hourly forms add 13 bp a round trip. | 2 / 3 |
| `margin_pair_removal` | DONE |  |  | Binance removing a coin's margin pairs forces margin borrowers to close. | Variant of C207 leverage_cut (fails dev: 1.16 against a thin-coin control of 0.63) and C204. | Same kind of event: an exchange notice that forces deleveraging on a thin coin. Margin loans are a small fraction of perp OI, so the forced flow is smaller than C207's and the same control would bite; would not change the verdict. margin_leak_capture's basis leg also needs Binance spot. | 3 / 3 |
| `taker_flow` | DONE |  |  | Fade (or follow) aggressive taker buying, or spot-vs-perp taker demand. | C183 taker_fade fails dev (-1.53); MASTER_PLAN taker_mom -1.34; registration: 'if this fails, the opposite is not tried'. | Same data and sign question, already closed. | 2 / 3 |
| `builder_thin_fade` | DONE |  |  | Fade an hour's 0.5 % move on a builder market that traded on thin volume. | C68 night_fade fails holdout (-0.01); C72 premium_fade fails dev (-0.72); C267 move_fade fails dev (-0.93, -0.71, -0.51). | While the stock trades, the oracle is the stock, so a thin-volume move is the stock's move; while it is shut, C68 tested the same fade on weeknights and it failed. Only the weekend form (C62) survived. | 1 / 2 |
| `dao_treasury_sales` | DONE |  |  | Short a token on a DAO's scheduled treasury sale. | HL_EDGE s34 'Sources read and not registered': Snapshot governance, 171 supply votes, about 16 in the holdout years, too few. | Same source, already counted and found too thin. | 1 / 2 |
| `young_perp_decay` | DONE |  |  | Short perps younger than 14 days, long seasoned ones. | C48 young_short fails holdout (-0.69); C177 token_age fails holdout (0.23). | Same bet as young_short with a fixed 14-day cut; the holdout failure is not about the cut. | 1 / 2 |
| `absorption_eigen` | DONE |  |  | When one principal component explains most variance, short the leaders and long the laggards. | C209 absorb_low fails dev (0.81 under control + 2 sd 1.12); registration: no other window, threshold or use of the share. | Same measure; C209 ruled out using the share to size or time another book. | 1 / 1 |
| `delist_fade_long` | DONE |  |  | Buy a coin whose price overshot on a delisting notice. | C204 registration: 'the opposite is not tried'. | The opposite of a failed rule, chosen after its result; ruled out in advance. | 1 / 1 |
| `funding_settlement_timing` | DONE |  |  | Enter 30 minutes before a funding settlement on the side that receives, exit 30 minutes after. | MASTER_PLAN funding_clock (around 00/08/16 UTC): +2.7 % gross, Sharpe -2.15, '49x daily turnover kills it'. | The effect exists and costs take it; hourly HL settlement makes turnover worse, not better. | 1 / 1 |
| `hl_listing_premarket` | DONE |  |  | Short a pre-market perp until its spot lists. | C48 young_short (fails holdout); C108 spot_debut (short the perp at the first spot listing, -0.52). | As written it is Binance's pre-market product (VENUE); Hyperliquid's own pre-launch perps are the young_short / spot_debut bet. | 1 / 1 |
| `liquidation_levels` | DONE |  |  | Rest limit orders where estimated liquidation levels cluster, to be paid by forced flow. | C244 cascade_fade and MASTER_PLAN cascade_fade ('cascades CONTINUE; fading them is wrong'); maker replay loses to adverse selection (reports/maker_exec_251). | A resting order inside a cascade is a fade of the cascade, and the fill comes exactly when it is adverse. The idea's liquidation formula is arbitrary; a Hyperliquid version from public positions would need far more than the 300 wallets recorded. | 1 / 1 |
| `ls_ratio_signal` | DONE |  |  | Binance long/short ratio change as a lead for Hyperliquid funding. | C84 smart_gap (top-trader ratio, 0.01); HL_EDGE s99 table: Binance long/short ratios in positioning.py (ls_contra, top_follow) all failed. | Same ratios; 'long Hyperliquid funding' is not an instrument without the carry book. | 1 / 1 |
| `outcome_hedged` | DONE |  |  | An outcome market against its own perp, the gap hedged with the perp. | C285 outcome_basis registered 2026-11-20 (not yet run); C127 outcome_fair forward; s70 outcome_taker forward. | Registered exactly; the generator's version adds nothing. | 1 / 1 |
| `pairs_btc_eth` | DONE |  |  | ETH/BTC ratio mean reversion at 2 sd from its 200-day mean. | C245 pairs_arb (2 of 55 pairs cointegrated, negative everywhere); C254 xa_pairs (-1.99). | A one-pair case of a failed family. | 1 / 1 |
| `volume_attention` | DONE |  |  | Buy a coin whose volume rank fell while its price held. | C38 attention_fade (-2.18); C133 hl_turnover (-2.75). | The volume-surge sign failed below its control; its opposite was considered and not tried (C133). | 1 / 1 |
| `weekend_fade_exit` | DONE |  |  | Short stock perps that rose over the weekend into Monday's US session (Sunday 23:00 to Monday 16:00 UTC). | C62 weekend_fade (passes; in stack_core). HL_EDGE s11: a later exit (Monday 12:00) looked better on seen dates and 'may be tested as its own trial on forward data'. | The running fade with a later exit and a volume filter chosen after seeing it. Flag: the later exit is a variant HL_EDGE itself allows forward only; three other fade variants (fade_cross_only, fade_index_hedged, fade_residual) are being built now, so add it there if at all. | 1 / 1 |
| `kimchi_arb_upbit` | VENUE |  |  | Trade the Korean (Upbit KRW) premium over Binance directly. | C194 kimchi_rel, C195 korea_surge, C196 kimchi_market fail as signals on Binance; Upbit not tradable from here. | Needs an Upbit (Korean bank-linked) account and cross-border KRW settlement: a legal and venue decision. As signals traded elsewhere they are already dead. | 7 / 13 |
| `product_yield_hedged` | VENUE |  |  | Earn an exchange or protocol yield (Simple Earn, staking, Launchpool) and hedge the price with a perp short. | C140 idle cash (only Hyperliquid lending measured). | Needs Binance Earn/Launchpool or staking access; 'short the stablecoin perp' does not hedge anything and 'risk-free' is wrong. Launchpool rewards are real income, but the account and venue are a decision for the owner. | 4 / 10 |
| `delist_basis_binance` | VENUE |  |  | Trade the Binance spot-perp (or futures-spot) basis on a delisting. | C204 (direction form fails); no basis test. | Both legs are Binance (spot short or spot long against a Binance perp or future); Binance cannot be traded from here. Thin, dying books. | 4 / 8 |
| `stable_peg` | VENUE |  |  | Buy the stablecoin trading below parity against the other (USDC/USDT). | Not tested. | Mechanism is real (mint/redeem arbitrage) but needs Binance spot or a stablecoin perp; edges are a few bp with a depeg tail. A Hyperliquid spot USDT0/USDC version is possible in principle (spot 7 bp taker, 4 bp maker) but no pair history is on file. | 3 / 5 |
| `token_migration` | VENUE |  |  | Arbitrage a token's legacy and new ticker through a 1:1 migration. | Not tested. | Convergence is forced by the swap contract, but both legs trade on Binance; few events a year. | 2 / 5 |
| `binance_spot_basis` | VENUE |  |  | Trade the Binance spot-perp basis when it flips sign or when depth is lopsided. | C203 basis_low (basis as a timing signal) fails; C205/206 depth fail. | The trade needs a Binance spot leg; as a directional signal it is dead. | 2 / 2 |
| `okx_binance_gap` | VENUE |  |  | Fade a 0.5 % Binance-OKX price gap that persisted three days. | C46 (funding-gap form fails); SYSTEM.md: OKX hosts resolve to the Internet Positif filter from this connection. | Needs OKX and Binance trading; a three-day 0.5 % gap on one ticker usually means two tokens, not a mispricing. | 1 / 2 |
| `cfd_triple_swap` | VENUE |  |  | Short gold/index CFDs before IC Markets' Wednesday triple swap. | Not tested; GROUND_TRUTH 1.2: IC Markets access is read-only, swap weekday and hour unverified. | Needs an MT5 trading decision; the triple swap pays for the weekend, so a priced cost is not a forced trade. | 1 / 1 |
| `staked_discount` | VENUE |  |  | Buy a liquid staking token at a discount to its underlying. | Not tested; HL_EDGE s47 checked the HYPE unstaking queue (under 10 events a month). | A real closed-end-fund discount, but trading it means DeFi or Binance spot and smart-contract risk; the Hyperliquid version (kHYPE/stHYPE) lives on HyperEVM. | 1 / 1 |
| `contract_spec_changes` | REJECT |  |  | Trade tick-size, lot-size, quote-asset or fee changes on Binance. | — | Administrative changes with no forced counterparty; effects are below cost; the notices are not parsed. | 7 / 12 |
| `round_numbers` | REJECT |  |  | Fade price (or market value) near round numbers. | SYSTEM.md lesson 1. | 1-24 h holds against 13 bp for an effect of a few bp at best; no forced counterparty. | 4 / 9 |
| `volume_jam` | REJECT |  |  | High trade count or volume with a narrow range is a 'jam' that releases in the trend direction. | C209 absorb_low fails; MASTER_PLAN kill list: breakout and confluence rules on short bars (asia_breakout PF 0.60-0.83, frama/smc PF 0.36-0.93). | Volatility-compression breakouts, hourly, with 4-12 h holds; nothing forces the release, and costs come first. | 3 / 7 |
| `airdrop_snapshot` | REJECT |  |  | Hold (or short the perp against) a token into an airdrop, fork or snapshot. | — | Snapshot times are often unannounced or random; holding to receive an airdrop is not a priced edge; few events. | 3 / 5 |
| `higher_moments` | REJECT |  |  | Skew, kurtosis or counts of small moves in hourly returns predict the next move. | C185 hour_skew fails dev (-0.64); C57 lottery. | Already tested on finer data at a weekly book; the hourly forms add the cost wall. | 3 / 5 |
| `margin_rules_misread` | REJECT |  |  | Margin tiers or initial margin change at price levels or volatility thresholds, forcing deleveraging there. | C207 for the real tier notices. | Contradicts the rules: Binance tiers are by position notional (the tier tables apex/data/notices.py parses start '0 < Position'), not by price, and margin does not step up at a 12 % daily move; the trades are 4-24 h taker trades. | 3 / 5 |
| `not_a_strategy` | REJECT |  |  | Venue switching, delisting exits and pre-unlock deleveraging rules. | C299 event_blacklist registered (risk filter on carry from failed event shorts). | Risk or execution overlays with no return of their own; ob_spread_switch also needs Binance. | 3 / 5 |
| `outcome_as_signal` | REJECT |  |  | Use an outcome market's price or open-interest skew to trade the perp, or fade the crowded side into settlement. | C127 outcome_fair, s70 outcome_taker, C285 outcome_basis. | A binary on a perp is priced from the perp, so information flows the other way; Yes and No share one book, so 'OI skew' is not a crowd measure. | 3 / 5 |
| `wiki_edits` | REJECT |  |  | Wikipedia edit counts (not views) as an information signal. | C179/C180 (views) fail. | Edits on coin pages are vandalism and housekeeping as much as news; no counterparty; the view series already failed. | 2 / 5 |
| `aftershock_decay` | REJECT |  |  | After a large hourly move, activity decaying slower than Omori's law means the shock continues. | C244 cascade_fade, C82 capitulation (nearest). | An analogy, not a mechanism; 4-12 h holds at 13 bp; thresholds chosen freely. | 2 / 4 |
| `tag_changes` | REJECT |  |  | Buy a coin when Binance removes a Seed or Monitoring tag. | C204 (tags added: fails on control). | Removals are rare, often silent (the generator's own review says titles are unreliable), and name no forced buyer; C204's registration closed further cuts of the tag source. | 4 / 4 |
| `bnb_burn` | REJECT |  |  | Buy BNB into its quarterly burn. | — | Four scheduled, pre-announced events a year; priced. | 1 / 3 |
| `collateral_status` | REJECT |  |  | Buy (sell) a coin added to (removed from) Binance's futures collateral list. | — | Holders swap collateral rather than buy or sell the coin; the demand shift is tiny (the generator's own review said so). | 3 / 3 |
| `crash_recovery_order` | REJECT |  |  | After a 10 % BTC drawdown, short small caps leading the recovery and long large caps. | C82 capitulation fails (-0.07 on 60 position changes). | Fewer than 20 BTC 24 h drawdowns over 10 % in the record; folds into shock_cross_section if that passes. | 1 / 3 |
| `delist_last_minutes` | REJECT |  |  | Buy spot 30 minutes before a delisting halt. | C204. | A 1-hour trade on a dying book; cost and slippage take any bounce, and a halted market cannot be exited. | 1 / 3 |
| `earn_lockup_float` | REJECT |  |  | An Earn or Launchpool listing locks up the token's float, so buy it. | — | Contradicts the product: Launchpool stakes BNB or FDUSD, not the new token (Binance's product page; not in the repo), and Earn uptake is small; notices come after the leak. | 3 / 3 |
| `etf_nav` | REJECT |  |  | Trade BTC when the spot ETF's close differs from NAV or spot. | C202. | Mixes clocks (ETF close 21:00 UTC against a 00:00 UTC spot close); authorised participants remove real gaps inside the day. | 2 / 3 |
| `funding_cap_change_notice` | REJECT |  |  | Trade a Binance announcement that widens a funding cap. | Related: in-progress funding cap study; C282. | A wider cap matters only when rates reach the old cap, which the in-progress cap study conditions on directly; the long version names no forced buyer; announcements are not parsed and are rare. | 3 / 3 |
| `hack_halt_security` | REJECT |  |  | Trade chain halts and exchange security incidents. | C166 hack_short (7 events, under the 20 required). | Too few events, news arrives after the move, and BTC/ETH move together in exchange events. | 3 / 3 |
| `maintenance_events` | REJECT |  |  | Fade the 24 h trend into a long Binance maintenance window. | — | Rare, short events with no forced flow; the futures engine rarely stops. | 1 / 3 |
| `month_end_passive` | REJECT |  |  | Passive index funds rebalance crypto at month-end, pulling the perp to spot. | C79 tom fails (-0.27) where the month-end flow is real. | Crypto index funds are too small to move Binance's basis, and the spot ETFs are single-asset. | 1 / 3 |
| `spot_delist_funding_sign` | REJECT |  |  | Short the perp into a spot delisting to collect negative funding. | C204 for the direction. | Contradicts the funding sign: when funding is negative the short pays. | 1 / 3 |
| `spot_perp_yield_sign` | REJECT |  |  | Long spot and short perp when spot is at a premium and funding is negative. | C37/44 cash-and-carry. | Contradicts the funding sign: a short pays negative funding; the trade pays both the basis and the carry. | 1 / 3 |
| `token_split` | REJECT |  |  | Trade a perp that strays from spot times the split ratio after a redenomination. | — | Redenomination is mechanical and the venues adjust both legs at once. | 1 / 3 |
| `vault_aum_flow` | REJECT |  |  | Hyperliquid vaults must buy their holdings when AUM crosses round numbers or receives inflows. | C40 vault selection; s60 vault_book (recorded from 2026-11-12). | Contradicts how vaults work: a deposit adds equity and does not resize the leader's positions; there is no rebalance rule and no 00:00 UTC rebalance. | 2 / 3 |
| `vip_volume` | REJECT |  |  | Traders buy volume before 00:00 UTC to reach the next VIP tier. | — | Contradicts the rule: Binance VIP tiers use 30-day volume and BNB balance (Binance's published schedule; not in the repo), and no trader's cumulative volume is public. | 1 / 3 |
| `cme_settlement` | REJECT |  |  | Trade Binance spot toward the CME bitcoin futures settlement price on the 7th business day of the month. | C208 (dated premium priced as funding). | Mis-states the contract: CME bitcoin futures settle to the CF Bitcoin Reference Rate on the last Friday of the month (CME's contract terms; not in the repo), and a settled price is past, so there is nothing to converge to on day 7. The real settlement-window flow (15:00-16:00 London) is a one-hour trade on BTC at 13 bp. | 1 / 2 |
| `defi_yield_funding` | REJECT |  |  | Trade perps when 'chain yield' and funding disagree. | Carry family. | An aggregate 'chain yield' is not a price anyone arbitrages against funding. | 1 / 2 |
| `funding_two_clocks` | REJECT |  |  | Trade the spread between a perp's 1-hour and 8-hour funding rates. | GROUND_TRUTH 1.2: each Binance symbol settles on one interval (8 h, 4 h, or 1 h after hitting its cap). | Contradicts a known fact: a Binance symbol settles on one interval, so there is no simultaneous 1 h and 8 h rate to compare. | 2 / 2 |
| `gas_fees` | REJECT |  |  | Ethereum gas spikes mark tops or move users to L2s. | — | Gas rises with demand (often in rallies); no forced trade. | 2 / 2 |
| `monday_oi` | REJECT |  |  | Institutions re-lever on Mondays; go long when Monday OI rises. | C98 weekday table (carry); oi family (C47, C136). | No limit 'resets' on Monday; a follow-the-OI long is the oi family's failed sign. | 1 / 2 |
| `tax_loss_december` | REJECT |  |  | Tax-loss selling pushes the year's worst coins down in late December; short them to January 5. | C79 tom (calendar flows, fails). | One independent event a year (about seven Decembers in the record), so no bar can be passed; and US crypto has no wash-sale rule (as far as is known; not verified here), so a harvester can sell and rebuy the same day and the forced absence behind the equity effect is missing. | 1 / 2 |
| `tether_attestation` | REJECT |  |  | Trade BTC on Tether's monthly reserve ratio. | — | Twelve readings a year that have never shown under 1.0; nothing to trade. | 1 / 2 |
| `builder_market_delist` | REJECT |  |  | Short a builder market on its delisting notice. | HL_EDGE s11 'Survivorship': delisted xyz markets are missing from the data. | Few events, no recorded history of delisted markets, and positions settle at the oracle. | 1 / 1 |
| `builder_vol_spill` | REJECT |  |  | A volume spike on builder markets predicts BTC; go long BTC 5x for 4 h. | — | No mechanism, 5x leverage on a 4 h taker trade, and the generator's own review called it spurious. | 1 / 1 |
| `cftc_prices` | REJECT |  |  | Short CME futures when their basis over spot, read from the CFTC report, exceeds 2 %. | C208. | The COT report has no futures prices, and CME futures cannot be traded here. | 1 / 1 |
| `exchange_inflow` | REJECT |  |  | Exchange inflows of BTC precede selling; short funding. | HL_EDGE s56: exchange netflows are paid. | Paid data, a weak lead, and 'short funding' is not an instrument. | 1 / 1 |
| `okx_leverage_gap` | REJECT |  |  | Short OKX coins whose max leverage exceeds Binance's. | — | Static configuration (a filter, not a signal) on a venue this PC cannot reach. | 1 / 1 |
| `tail_copula` | REJECT |  |  | Buy the coins with the worst tails when tail dependence is low. | — | 60-hour Kendall tau on the worst 10 % of returns is about six points; there is nothing to estimate. | 1 / 1 |

## Source names per family

| Family | Source names (queued entries of each; files are in the CSV) |
|---|---|
| `futures_delist_unwind` | perp_delist_unwind (1), delist_squeeze (3) |
| `shock_cross_section` | shock_resilience (3) |
| `index_change_flow` | hl_index_reweight (2), hl_constituent_add (1), hl_constituent_drop (1), builder_rebalance (1) |
| `deposit_gate_premium` | wdr_resume_long (3) |
| `new_perp_funding` | listing_funding_delay (2), perp_lag_entry (2), new_perp_funding_cap (1), listing_funding_revert (3), listing_funding_peak (3), perp_launch_cap (1), perp_inception_fade (3), announce_fade (1), perp_debut_basis (1) |
| `funding_cap_fade` | funding_cap_fade (2), funding_cap_streak (2), funding_cap_decay (3), cap_bind_fade (1) |
| `idle_cash_vault_yield` | hl_vault_spread (3), hl_vault_stable (1), hl_vault_funding_offset (1), announce_vault_park (3) |
| `ex_dividend_perps` | builder_ex_div (3), tradfi_div_adj (1) |
| `quarter_end_delever` | q_end_oi_cap (3) |
| `maker_by_activity` | maker_split_by_vol (1) |
| `macro_btc_timing` | aud_jpy_risk (2), copper_btc_lag (2), m2_stable_div (2), tb_supply_oi (2), fed_assets_price (2), fed_asset_drain (3), dxy_vol_lag (3), oil_inflation_lag (3), macro_vix_gap (3), curve_steepness_btc (1), treasury_fund_lag (1) |
| `wiki_attention` | wiki_velocity_reversal (2), wiki_view_decay (1), wiki_oi_leverage (3), wiki_lag_sell (3), wiki_vov_ratio (3), attention_basis_rev (3), wiki_impulse_timer (3), wiki_fund_lag (1), wiki_volume_lead (1), wiki_unlock_fade (1), vol_normalized_wiki (1), wiki_vol_div (1), wiki_vol_lead (1) |
| `trade_size_churn` | trade_micro_fragmentation (2), trade_size_slope_rank (2), trade_atomization (2), dollar_trade_drift (2), trade_freq_reversal (1), trade_count_volume_div (1), trade_churn_short (3), queue_churn (1), queue_micro (3), trade_count_fade (1), freq_oi_mismatch (1) |
| `unlock_event` | unlock_funding_trap (2), unlock_funding_greed (2), unlock_leverage_trap (3), vest_volume_shock (3), unlock_vol_fade (3), unlock_vol_lead (1), unlock_vol_absorb (1), supply_oi_div (3), unlock_sector_echo (1) |
| `oi_price_patterns` | oi_sweep_reversal (2), mm_inventory_delta (2), oi_fund_flow (3), funding_oi_div (1), grid_load (3), grid_load_ratio (1), oi_vol_squeeze (3), small_oi_tail (2) |
| `stablecoin_supply` | stable_supply_inject (2), stablecoin_mint_lag (2), usdt_supply_delta (3), stable_burn_signal (1), usdc_redemption_spike (2), stable_supply_cascade (1), chain_stable_growth (2), stable_chain_drift (3), chain_stable_native (1) |
| `cot_positioning` | cot_commercial_shift (2), basis_cot_confirm (2), cot_commercial_flip (1), cot_fund_div (3), cot_extreme (3), cot_commercial_delta (1), cot_crypto_leak (1), cftc_gold_btc (1), cot_gold_crypto (1) |
| `dated_futures_term` | q_future_convergence (2), quarterly_convergence (3), quarterly_settle (1), coin_m_delivery_basis (3), future_perp_basis (2), term_structure_vol (1), dated_basis_vol (3) |
| `carry_restated` | funding_duration (2), funding_duration_short (3), fund_decay (1), funding_vol_ratio (3), bvol_realized_gap (1), corr_margin_offset (3), l1_l2_fund_drift (1) |
| `delist_notice_short` | delist_countdown (1), delist_notice (2), bn_delist_sell (3), delist_immediate (3), binance_delist_fade (1), delist_overhang (1), notice_funding_trap (3) |
| `leverage_notice` | lev_cap_cut (2), leverage_cap_fade (2), maint_margin_raise (1), limit_restriction (3), leverage_tier_increase (1), leverage_tier_bump (1), leverage_cap_up (3), vol_margin_stress (1) |
| `etf_flows` | etf_basis_drift (1), etf_oi_div (3), etf_inflow_lag (3), etf_basis_lag (1), etf_fund_timing (1), etf_fund_diverge (1) |
| `onchain_valuation` | mrv_flip_signal (1), miner_rev_lag (1), active_addr_mom (1), epi_r0 (1), addr_vol_div (3), rv_momentum_drift (1), tvl_price_div (1) |
| `lead_lag` | epi_herd (3), predator_lag (1), precedence_flip (3), eth_btc_lead_swap (1) |
| `exit_rules` | momentum_oldest_exit (3), stop_stale (2), vol_regime_exit (2) |
| `delist_peers` | peer_delist_contagion (1), alt_beta_delist (1), delist_peer_rotation (3), delist_liquidity_flip (1) |
| `funding_interval_change` | fund_interval_swap (2), funding_freq_change (1), funding_freq_carry (3) |
| `venue_price_gap` | hl_binance_premium (2), hl_premium_decay (1), hyper_bin_price_gap (2), hype_bin_price_div (1) |
| `binance_listing_jump` | binance_list_oi (3), binance_list_fade (1), auction_curse (1) |
| `spot_vs_perp_volume` | spot_perp_vol_ratio (2), spot_perp_leverage (3) |
| `venue_funding_gap` | hl_binance_fund_spread (2), hyper_funding_div (3) |
| `builder_vs_binance` | builder_oracle_drift (3), hl_syn_basis (1) |
| `reversal_xs` | return_spread_rev (3), recovery_rank_stable (1) |
| `vol_timing` | vol_term (1), bv_rv_spread (3) |
| `korea_signal_on_binance` | upbit_retail_diverge (2), korea_vol_lead (1) |
| `margin_pair_removal` | margin_pair_drop (1), margin_pair_removal_short (1), margin_leak_capture (1) |
| `taker_flow` | taker_imbalance (1), taker_net_flow_rank (2) |
| `builder_thin_fade` | builder_liquidity_fade (2) |
| `dao_treasury_sales` | foundation_sale_cliff (2) |
| `young_perp_decay` | contract_age (2) |
| `absorption_eigen` | eigen_compression (1) |
| `delist_fade_long` | delist_panic_revert (1) |
| `funding_settlement_timing` | funding_micro (1) |
| `hl_listing_premarket` | pre_market_basis (1) |
| `liquidation_levels` | liq_zone_limit (1) |
| `ls_ratio_signal` | ratio_fund_lead (1) |
| `outcome_hedged` | outcome_basis (1) |
| `pairs_btc_eth` | pair_div (1) |
| `volume_attention` | rank_drift_catchup (1) |
| `weekend_fade_exit` | hl_stock_weekend_drift (1) |
| `kimchi_arb_upbit` | upbit_premium_revert (1), korea_night_isolation (3), krw_parity_spread (3), upbit_settle (3), basis_vol_regime (1), listing_kimchi_delay (1), upbit_q4_tax (1) |
| `product_yield_hedged` | stable_earn_hedge (3), supply_yield_spike (3), launchpool_hedge (3), lp_staking_yield (1) |
| `delist_basis_binance` | delist_basis_drift (3), spot_delist_spread (3), delist_spot_drift (1), future_delist_convergence (1) |
| `stable_peg` | stable_spread_hedge (1), stable_gap (1), stable_basis_roll (3) |
| `token_migration` | token_swap_arb (3), contract_swap_basis (2) |
| `binance_spot_basis` | basis_flip_signal (1), spot_perp_depth (1) |
| `okx_binance_gap` | binance_okx_fade (2) |
| `cfd_triple_swap` | ic_swap_wed (1) |
| `staked_discount` | staked_premium (1) |
| `contract_spec_changes` | tick_size_widen (2), tick_step_signal (3), tick_vol_ratio (2), contract_basis_drift (1), contract_spec_fade (1), quote_swap (2), trading_fee_hike (1) |
| `round_numbers` | round_number_trap (2), round_anchor_fade (3), round_oi_revert (1), market_cap_rounding (3) |
| `volume_jam` | traffic_density (1), traffic_bottleneck (3), silence_duration_long (3) |
| `airdrop_snapshot` | snapshot_spot_premium (3), fork_credit (1), launchpool_snap (1) |
| `higher_moments` | seismic_stress (1), kurtosis_shock (1), skew_collapse (3) |
| `margin_rules_misread` | binance_margin_tier (2), margin_tier_fade (1), margin_schedule_flush (2) |
| `not_a_strategy` | ob_spread_switch (1), delist_notice_exit (1), token_supply_margin (3) |
| `outcome_as_signal` | hl_pred_signal (3), outcome_fund_hedge (1), hyper_outcome_res (1) |
| `wiki_edits` | wiki_edit_velocity (2), wiki_edit_bias (3) |
| `aftershock_decay` | omori_tail (3), omori_decay (1) |
| `tag_changes` | seed_tag_graduation (1), seed_tag_removal_long (1), seed_risk_offload (1), monitoring_tag_lift (1) |
| `bnb_burn` | bnb_burn (3) |
| `collateral_status` | collateral_addition (1), collateral_addition_long (1), collateral_removal (1) |
| `crash_recovery_order` | recovery_order_rev (3) |
| `delist_last_minutes` | delisting_liquidation_recovery (3) |
| `earn_lockup_float` | earn_product_launch (1), earn_float_drain (1), launchpool_vote_start (1) |
| `etf_nav` | etf_nav_gap (2), etf_nav_arb (1) |
| `funding_cap_change_notice` | funding_cap_expand (1), funding_cap_increase_long (1), funding_cap_relax (1) |
| `hack_halt_security` | chain_halt_event (1), security_incident (1), exchange_security_fade (1) |
| `maintenance_events` | maint_fade (3) |
| `month_end_passive` | passive_rebal_month (3) |
| `spot_delist_funding_sign` | spot_delist_fund (3) |
| `spot_perp_yield_sign` | spot_perp_yield_split (3) |
| `token_split` | token_split_adjust (3) |
| `vault_aum_flow` | vault_aum_step (2), hl_vault_flow (1) |
| `vip_volume` | vip_volume_grind (3) |
| `cme_settlement` | cme_settlement_convergence (2) |
| `defi_yield_funding` | defi_yield_funding (2) |
| `funding_two_clocks` | fund_term_spread (1), fund_curve_inv (1) |
| `gas_fees` | gas_fee_short (1), gas_l2_fund (1) |
| `monday_oi` | monday_oi_reset (2) |
| `tax_loss_december` | tax_harvest_laggards (2) |
| `tether_attestation` | tether_audit_ratio (2) |
| `builder_market_delist` | builder_market_delist (1) |
| `builder_vol_spill` | builder_vol_spill (1) |
| `cftc_prices` | cftc_basis_contango (1) |
| `exchange_inflow` | realised_inflow_fade (1) |
| `okx_leverage_gap` | okx_lev_gap (1) |
| `tail_copula` | tail_copula_gap (1) |
