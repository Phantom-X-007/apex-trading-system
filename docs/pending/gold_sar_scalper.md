# Registration: `gold_sar`, the gold "stop-and-reverse trailing scalper" from a marketing video, tested on every venue we can reach (one cluster, one firm trial; the main agent merges it and raises the count)

Written 2026-11-26, **before any backtest on real data**. Only metadata had been read when this was written: archive file lists and sizes, the date range of each
file, MT5 tick-cache file names, and which coins the HL recorders hold. No price, spread or return of any instrument had been looked at. Build brief: the owner's
T3 brief "gold stop-and-reverse trailing scalper" (sections 0-6), with the owner's overrides: build it separately from the `research/stopgrid` project (no shared
code, so the two can cross-check each other), MT5 read-only (Strategy Tester and demo only), Lane A only, and test it on every venue and instrument reachable from
this PC.

Code: `apex/gold_sar/` (engine, fill model, cost model, tick loaders, controls, study), `scripts/gold_sar_fetch.py` (downloads), `mt5/GoldSAR.mq5` (the EA),
tests `tests/test_gold_sar.py` (synthetic data only). `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`. Nothing here places, modifies or cancels a real order.

## Mechanism and counterparty

Short-horizon momentum in gold around liquidity events (London open, New York open, US data). The rule is always in the market with one fixed-size position and a
same-size stop order resting on the other side. A small reversal stops the position out and the opposite stop opens the reverse. It earns when a burst runs well
past the stop distance and pays about the stop distance plus costs every time price chops. The counterparty on a winning burst is the passive quote that is run
over and the late stop-runs behind it. On a chop the counterparty is the market maker earning the bid-ask bounce from us.

**The evidence is a 33-second marketing video** ("Work Smart Not Hard / Telegram @EK99_Admin"), showing a few minutes of one session, a $2.4 trend leg (+$24 on
0.1 lot) and a handful of small losses. It has no account history, so it is the best case by construction. The prior is that this fails after costs: at tick scale,
bid-ask bounce and mean reversion usually beat tight trailing stops, and stop orders fill worse than they look in fast markets.

**Arithmetic, written now.** A chop flip on the ECN costs about init_stop 0.30 + spread about 0.10 + commission 0.07 (two sides at $3.50 a lot) + stop slippage,
about $0.50 an ounce or $5 per 0.1 lot. On percentage-fee venues, the fee alone is larger than the whole stop: at gold near $4,000, Binance USD-M taker 5 bp is
about $2.00 an ounce a side, Hyperliquid core taker 4.5 bp (PAXG) about $1.80, `xyz:GOLD` (standard HIP-3, 9 bp) about $3.60, and a growth-mode HIP-3 market
(0.9 bp) about $0.36 at the same price. The prediction,
written now, is that every percentage-fee venue fails on fees alone at the video's stop sizes and at stops scaled to the same volatility. They are still run,
because the owner asked for every venue, and the gross-of-cost result shows whether the mechanism has any edge before costs.

## The rule (brief section 2, as built)

One instrument, one position, fixed size. Prices in the instrument's quote currency; gold defaults are in USD an ounce.

- **FLAT:** if the spread is at or under `max_spread` and the time is inside the session, place the first entry. `first_entry = both_stops`: a buy stop at
  ask + `init_stop` and a sell stop at bid - `init_stop`; the first fill cancels the other.
- **LONG at fill E:** SL = E - `init_stop`; a SELL STOP at SL - `rev_gap`, carrying its own SL `rev_sl` above its entry. With `best` = the highest bid since entry,
  once best - E >= `trail_start` the candidate SL is best - `trail_dist`; if it beats the current SL by at least `trail_step`, the SL moves there and the SELL STOP
  moves to newSL - `rev_gap`. In `trail_mode = bar_close`, this check runs only on the first tick after each M5 bar (UTC clock) closes.
- **SL hit while LONG:** the position closes at the triggering tick. If the SELL STOP fills, go SHORT with E = that fill. If price turns back before the SELL STOP
  (possible only when `rev_gap > 0`), go FLAT; `rearm_after_stopout = true` (fixed now) cancels the resting stop and re-arms both sides from the current price on
  the next eligible tick.
- **SHORT:** mirror image on the ask.
- **Guards:** never two opposite positions: if a reverse stop fills before the SL closes the old leg, the old leg closes at the same tick and the event is logged
  (`guard_close`). A modify that would put a level inside `stops_level` of the price, or touch a level inside `freeze_level`, is skipped. At most
  `max_mods_per_sec = 2` modifications a second per order (the EA's throttle). Optional `max_flips_per_hour`, `daily_loss_cap_usd`, `daily_profit_lock_usd`: present,
  off in every run below.
- **Sessions:** `all` trades whenever the venue quotes. `london_ny` trades Monday to Friday 07:00-20:00 UTC only; at 20:00 UTC, and whenever a session ends, the
  position is closed at market (taker) and both stops cancelled. Positions held across a quote gap (a venue's daily break, a weekend, a data hole) are closed or
  reversed at the first tick after the gap, at that tick's price.
- **Fixed in every run:** `lots` 0.10 (10 oz) on the ECN; on other venues the size that gives about $40,000 notional at the start of the cell's development data,
  rounded to the venue's lot step; `rev_sl = init_stop`; `trail_step` 0.05; `max_spread` 0.25; `news_blackout_min` 0; latency 0 for orders resting at the venue
  (stops trigger server-side) and for modifications (as the Strategy Tester assumes), with a 250 ms modification-latency stress reported for the selected setting.

## Fill model and costs (fixed now, before any data is read)

The simulator reads bid/ask ticks. A sell stop or a long's SL triggers at the first tick whose bid is at or through the level; a buy stop or a short's SL at the
first tick whose ask is at or through it. The fill is that tick's bid (sells) or ask (buys), so a gap through a stop fills at the gap price, plus a slippage model
that widens with tick speed: extra adverse slippage = tick x min(10, 0.25 x max(0, n - 4)), where n is the number of quote updates in the 1 s up to and including
the triggering tick. Every stop fill and SL fill is a taker fill. Session-end closes and the controls' market orders fill at the touch with the same slippage.

| Venue | Fee a side | Spread | Other |
|---|---|---|---|
| IC Markets Raw (MT5, ECN) | $3.50 per lot (100 oz) per side, so $0.035 an ounce | from the broker's real ticks | swap charged per night held through the 17:00 New York rollover, from the symbol's `swap_long`/`swap_short` when the terminal gives them read-only; otherwise reported as an omitted cost with its sensitivity |
| Binance USD-M | taker 5.0 bp (VIP 0; the fee page did not render its table when read on 2026-11-26, so this is `venue_profiles.py`'s unverified figure) | reconstructed (below) | funding not charged: holding times are minutes and the book alternates long and short; the report shows the share of time held across settlements |
| Binance spot (PAXGUSDT) | taker 10.0 bp (verified 2026-11-26, binance.com/en/fee/schedule, regular user; 7.5 bp with BNB, not used) | reconstructed (below) | none |
| Hyperliquid core perps (PAXG, BTC, ETH, SOL, HYPE) | taker 4.5 bp (verified 2026-11-26, HL docs trading/fees, tier 0) | real bbo | funding not charged, same reason |
| Hyperliquid HIP-3 `xyz:` in growth mode (SILVER, CL, NATGAS, PLATINUM, XYZ100, SP500, EUR, JPY) | taker 0.9 bp (verified 2026-11-26, docs.trade.xyz perpetuals/mechanics/fees, growth-mode tier 0) | real bbo | same |
| Hyperliquid HIP-3 `xyz:GOLD` | taker **9.0 bp**, standard mode: trade.xyz excludes gold-tracking perps from growth mode ("because PAXG-USDC already tracks gold price"), and the PC's HL universe file (read 2026-11-26) has `growthMode` empty for `xyz:GOLD` and `enabled` for the others above | real bbo | same |

Each figure's source is written above. The IC Markets metals commission is the brief's $3.50 a lot a side; `venue_profiles.py` verifies that rate for FX only,
and the IC Markets pages failed to load when checked on 2026-11-26, so for metals it is unverified. A changed figure is a cost input, not a rule change, and is
recorded before results are read.

**Spread where the data has none (Binance aggTrades).** An aggTrade whose buyer was the maker hit the bid, so the bid is that price; otherwise the ask is that price.
The opposite side is set from the trade-sign bounce: the median, over the last 50 consecutive opposite-sign trade pairs less than 1 s apart, of their price
difference, floored at one tick. Before it is used, the estimator is checked against a venue where both trades and the true book are recorded (HL full-rate bbo
and HL trades for `xyz:GOLD` and BTC), and the check is reported.

**Stresses, all on the same ticks:** double costs (every fee doubled, and every fill pays an extra half spread, so each round trip pays one more spread); one extra
tick of slippage on every stop and SL fill; 250 ms modification latency (selected setting only).

## Parameter grid (small, fixed now: 216 points a cell)

- `init_stop` in {0.20, 0.30, 0.50} and, independently, `trail_dist` in {0.20, 0.30, 0.50};
- `rev_gap` in {0, 0.10, 0.20};
- `trail_start` in {0, 0.30};
- `trail_mode` in {tick, bar_close};
- `sessions` in {all, london_ny}.

Every grid point counts as a trial toward the deflated Sharpe. The DSR uses n = `REGISTRY_TRIALS` (from `apex.trials`) + 216 x the number of cells run, and the
firm's cross-trial variance `hl_edge.FIRM_VAR_SR`; the report also gives it with the cells' own cross-grid variance and uses the stricter of the two.

**Scaling to other instruments.** For gold cells (MT5 XAUUSD, Binance XAUUSDT, PAXGUSDT on Binance and Hyperliquid, `xyz:GOLD`) the dollar values are used as they
are. For every other instrument, all price-distance parameters (`init_stop`, `trail_dist`, `rev_gap`, `trail_start`, `trail_step`, `max_spread`) are multiplied by
k = sigma_inst / sigma_gold, where sigma is the median over development days of the daily standard deviation of 1-minute mid changes, both measured over the
instrument's own development dates (gold from Binance XAUUSDT over the same dates), and then rounded to the instrument's tick. The slippage model stays in ticks.
The report lists each k and the resulting stop in price and in bp.

## Data, development and holdout

One calendar cut for every source, so no gold source's development period overlaps another's holdout: **holdout = 2026-07-01 00:00 UTC to the last full UTC day
in the archive when downloaded; development = everything before 2026-07-01.** The first 7 days after a market's listing are dropped. The holdout is never read
before it is opened. It is opened once per cell, by `python -m apex.gold_sar.study holdout --cell <cell>`, which goes through
`apex.validation.holdout.open_once` (`reports/gold_sar_holdouts_opened.txt` and `reports/holdout_openings.jsonl`) and records the opening before any holdout tick is
read. A cell's holdout is opened only if the cell passes the development bar below. Otherwise it stays unopened and the cell has failed.

| Cell | Data | Development | Holdout |
|---|---|---|---|
| `mt5_icm_xauusd` (primary) | IC Markets XAUUSD real ticks via `MetaTrader5.copy_ticks_range`, read-only, no credentials passed; bid, ask, time in ms | first tick available (cache from 2025-01) to 2026-06-30 | 2026-07-01 on, if the terminal returns it |
| `bnum_xauusdt` | Binance USD-M XAUUSDT aggTrades (data.binance.vision) | 2025-12-18 to 2026-06-30 | 2026-07-01 to 2026-11-24 |
| `bnum_paxgusdt` | Binance USD-M PAXGUSDT aggTrades | 2025-04-03 to 2026-06-30 | same |
| `bnspot_paxgusdt` | Binance spot PAXGUSDT aggTrades | 2024-07-01 to 2026-06-30 | same |
| `bnum_<sym>` for XAGUSDT, XPTUSDT, CLUSDT, NATGASUSDT, QQQUSDT, SPYUSDT | Binance USD-M aggTrades | listing + 7 days to 2026-06-30 | same |
| `bnum_<sym>` for BTCUSDT, ETHUSDT, SOLUSDT, HYPEUSDT | Binance USD-M aggTrades | 2026-04-01 to 2026-06-30 (download budget) | same |
| `mt5_icm_<sym>` for XAGUSD, US500, USTEC, EURUSD | IC Markets ticks, if the terminal returns them | as the primary | as the primary |
| `hl_<coin>` for `xyz:GOLD`, `PAXG`, `xyz:SILVER`, `xyz:CL`, `xyz:NATGAS`, `xyz:PLATINUM`, `xyz:XYZ100`, `xyz:SP500`, `xyz:EUR`, `xyz:JPY`, BTC, ETH, SOL, HYPE | the PC's HL recorders: `data/fullrate/hl` (every bbo change, 2026-11-19 on) and `data/hl/tape/bbo` (one a second on change, 2026-11-05 on) | none | descriptive only (below) |

**Hyperliquid cells are descriptive only.** The PC's HL quote record starts 2026-11-05, which is inside the holdout window, and is about three weeks long, too short
for any bar. They are run once, after every holdout decision above is made, with each cell's frozen selection (or the gold default where nothing was selected),
to show what the venue's fees and spread do to the same rule. They cannot pass. The run is recorded as a read of the holdout window for HL.

Bars of lower fidelity (1-minute klines or HL candles) are used only where no ticks exist, are labelled as such, and walk each bar adversely (for a long: open,
low, high, close; for a short: open, high, low, close).

## Selection: plateau, inside development only

On each cell's development data, all 216 points are run. The setting is chosen by plateau, not peak: `apex.validation.overfit.plateau_select` on development
net daily Sharpe with k = 10 nearest neighbours in normalised parameter space (categoricals coded 0/1). The selected point and its 10 neighbours are written to
`docs/research/gold_sar/selection.json` and committed before any holdout is opened. Purged walk-forward inside development: 4 expanding folds on calendar days
(the first 30 % training only), a 1-day embargo, plateau-selected on each fold's past and scored on the next block; the concatenated out-of-sample daily Sharpe is
reported. PBO by CSCV (`apex.validation.overfit.pbo_cscv`, 16 blocks) on the 216-column matrix of development daily P&L.

**Development bar (all of):** net Sharpe of the selected point at least 0.75; the median Sharpe of its 10 neighbours at least 0.5; positive at double costs and
with +1 tick of stop slippage; walk-forward out-of-sample Sharpe above 0; PBO at most 0.5.

Sharpe is on daily P&L (UTC days), annualised by the square root of 252 for sources that close at weekends (MT5) and of 365 for 24/7 venues; `london_ny` runs use
weekdays only, annualised by the square root of 252.

## Controls the rule must beat (same engine, same ticks, same costs)

- **C1 random first entry:** the first entry, and every re-entry from FLAT, is a market order in a seeded random direction instead of `both_stops`; then the same
  SAR engine. 20 seeds (20261126 + i).
- **C2 no reversal:** no opposite stop. A stop-out goes FLAT and waits for the next `both_stops` breakout. Deterministic; its spread is a day-block bootstrap of its
  daily P&L (1,000 draws, seed 20261126).
- **C3 time-matched random entry:** entries at random times inside the same session mask at the rule's own trade rate, random direction, holding time drawn from
  the rule's own holding-time distribution, entry and exit as market orders at the touch with the same fees and slippage. 20 seeds.

The statistic is total net P&L over the window. The rule must exceed each control's mean by 2 SD.

## Pass bar (fixed now), all on the holdout after real costs

- Sharpe above 1.0 on daily P&L;
- positive at double costs and with +1 tick of stop slippage;
- maximum drawdown under 10 % of allocated capital. Allocated capital is $10,000 a cell (about 4x leverage on the $40,000 notional);
- at least 300 trades (a trade is one closed position; a flip closes one and opens the next);
- beats every control's mean by 2 SD;
- profit not concentrated in fewer than 10 days: total net P&L minus the 10 best days must still be positive (the top-10-day share is reported);
- DSR above 0.90 at the trial count above.

The report gives, per cell, by session (Asia 22-07, London 07-12, overlap 12-16, New York 16-21, rollover 21-22 UTC) and by month: win rate, average win and loss,
payoff ratio, flips an hour, costs as a share of gross, stop-fill slippage against the trigger, the effect of `max_spread` and of the session filter, and the
double-cost and +1-tick results.

## What a pass earns

An 8-week forward record on paper: the EA on an IC Markets **demo** account (VPS or this PC) logging every order event to CSV, compared weekly with the simulator
on the same ticks to measure live slippage; for a non-MT5 cell, a paper shadow on the venue's recorded ticks. Then the owner decides. Nothing goes live on a
backtest, and nothing is ever attached to a live MT5 account.

## Parity with the EA and with the other implementation

`mt5/GoldSAR.mq5` implements the same state machine. The simulator in parity mode (no extra slippage, the tester's fill rule) must agree trade by trade with the
Strategy Tester ("every tick based on real ticks") on a sample week; any difference is explained before research results are trusted. If the tester cannot be run
from this PC without credentials or a live attach, the report says so and gives the owner the exact steps. The `research/stopgrid` project is built separately;
`docs/research/gold_sar/PARITY_INTERFACE.md` states the tick and fill interface for a later cross-check between the two.

## Caution, written now

Marketing clips show the best case. A tight trailing stop on tick data is the textbook way to pay the bid-ask bounce. The Binance gold perp is young (listed
2025-12-11), the other TradFi perps younger still, and the HL record is three weeks. A pass on four or five months of holdout earns a demo, nothing more.

## One cluster

One cluster, one firm trial (`REGISTRY_TRIALS` 320 at this writing; it goes up by one when merged). Inside the cluster every grid point of every cell deflates the
result as stated above.

## Addendum 1 (2026-11-26, before any MT5 tick was read): the MT5 source

- The PC's terminal refused to log in without credentials (`MetaTrader5.initialize()`: "Authorization failed"), and the Strategy Tester cannot run offline: it
  stops when it cannot synchronise history with a server. No IC Markets tick was read, so `mt5_icm_xauusd` stays registered and unrun.
- The owner then supplied a **MetaQuotes-Demo demo account**. The study logs in with its **investor (read-only) password**, which cannot place, modify or
  cancel an order. The password is held in T3's secret store and passed only to the export command; it is never written to the repo, a log or a report.
- New MT5 cell `mt5_mqdemo_xauusd`: MetaQuotes-Demo XAUUSD real ticks (the server's bid and ask), development from the first tick the server returns (not
  before 2025-01-01) to 2026-06-30, holdout as registered (2026-07-01 on, opened once, only after a development pass). Costs as registered for the ECN:
  $3.50 a lot a side, spread from the ticks, the server's own stops and freeze levels and swaps. MetaQuotes-Demo is the platform vendor's demo feed, not an ECN
  broker, so its spread and tick rate are not IC Markets'; the report states that. It counts as a cell in the trial count.
- The broker's clock is checked before use: the offset of the server clock from UTC is measured month by month against Binance XAUUSDT's exchange clock
  (minute returns, lags -4 h to +4 h), and the measured offset is used if it differs from the New York + 7 h rule.
- The tester parity sample uses the same MetaQuotes-Demo week in the Strategy Tester and the simulator (the EA dumps the ticks it saw).

## Addendum 2 (2026-11-26, written after the parity week and before any full development grid on the MT5 cell or any holdout)

What the parity work showed, on development data only (2026-02-02 to 2026-02-06, the video's default setting, gross of fees, 10 oz):
- The Strategy Tester and the simulator agree fill for fill (376,049 fills). Both fill a triggered stop at the triggering tick.
- On that rule both feeds show a large gross profit: MetaQuotes-Demo +$279,108 after spread, Binance XAUUSDT +$258,049 after spread (before fees).
  The simulator shows no such profit on random walks, so this is not an engine bias.
- The profit lives in the first milliseconds after a trigger. If a triggered stop fills at the first tick at least L ms later, MetaQuotes-Demo gives
  +$10,012 at 1 ms, +$2,626 at 10 ms, -$67,155 at 50 ms and -$196,576 at 250 ms; Binance gives +$277,623, +$32,627, -$37,306 and -$97,883. A real
  server-side stop is an order sent after the triggering print has finished matching, so it cannot fill at the triggering tick inside a sweep.

Two changes, both stricter, fixed now:
1. **Execution realism is part of both bars.** The development bar and the holdout pass bar also require the selected setting to be net positive with a
   **50 ms fill latency** (`fill_latency_ms = 50`: a triggered stop or SL fills at the bid/ask of the first tick at least 50 ms after the trigger, with the
   registered slippage model on top). 1, 10 and 250 ms are reported as well. The registered zero-latency rule stays the base case (it is the tester's rule).
2. **Both stops on one tick.** When one tick triggers both resting stops (a spread wider than the two stops apart), a one-way venue (Binance, Hyperliquid)
   fills both and ends flat; an MT5 hedging account fills both and the EA closes the leg with the smaller overshoot at market on the same tick (the EA does
   exactly this). Earlier runs filled only one leg; every cell is rerun with this rule.

## Addendum 3 (2026-11-26, before any of these symbols' ticks was read): more MT5 cells and the combined book

The owner asked for the rule on everything MT5 can reach, one by one and combined. Added as cells, same rule, grid, controls and bars:
`mt5_mqdemo_<sym>` for XAGUSD, XPTUSD, EURUSD, GBPUSD (commission $3.50 a lot a side, the lot from the symbol's contract size) and US500, USTEC, US30
(index CFDs: no commission, spread only, as at an ECN broker). Only USD-quoted symbols, so P&L needs no currency conversion; MetaQuotes-Demo's names
that look like stock tickers (BTC, ETH, SOL, CL, WTI) are not crypto or oil CFDs and are left out. Development from the first tick the server returns
(not before 2025-01-01) to 2026-06-30. Price distances are scaled by k = sigma_inst / sigma_gold with **MetaQuotes-Demo XAUUSD** as the gold reference on
the same dates (Binance gold starts only on 2025-12-11). Size about $40,000 notional, rounded to the symbol's volume step. Each counts in the trial count.

**Combined book (descriptive):** the sum of every cell's daily P&L at its own selected setting, each cell on $10,000, reported with its Sharpe,
drawdown and the cells' daily-P&L correlation. It is not a pass cell: a combination chosen after seeing the cells is selection.
