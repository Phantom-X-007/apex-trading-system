# DRAFT registration: `futures_delist_unwind`, short a coin into Binance's compulsory close of its USD-M perpetual (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `futures_delist_unwind`; source ideas `perp_delist_unwind` and
`delist_squeeze`). **Nothing is built and nothing has been run.** No count of these events and no return around them has been read.
Code, when built: `apex/futures_delist.py`, tests `tests/test_futures_delist.py` (synthetic data only).

## What it tests

Whether a coin falls, against BTC, between Binance's notice that it will delist the coin's USD-M perpetual and the stated time of that
delisting.

## Why it is new, and what was done before

- **C204 `warned_short`** (HL_EDGE s30) shorted coins after a monitoring tag or a **spot** delisting notice, for 14 days. It failed on its
  control: a hedged short on any thin coin over the same floor on the same days earned 0.51 against its 0.82. Its registration left
  **futures** delisting notices out, because the ones sampled gave 2 to 3 days of warning, "too short to trade" on a 14-day daily book.
- **C207 `leverage_cut`** (s32) shorted coins whose maximum leverage Binance cut. It failed the same way (control 0.63).
- **C246 `bn_listing_long`** found that a Binance listing notice is priced before the first full hour after release.

A perpetual delisting differs from both failed notices in one way that matters. The notice does not only warn and does not only cut
leverage: every open position on that contract must be closed by a stated time, or Binance settles it. Holders of the cheapest and
deepest derivatives market for the coin, and carry traders who are long spot and short the perp, all have to act in a window of a
few days. That is a forced counterparty. Whether it moves the price, and which way, is the question. The sign is fixed here as
**short**, because in a coin losing its main perp the hedges and longs that leave sell spot and perp. The opposite is not tried.

## The rule

- **Events.** Binance's CMS delisting catalog (161), every article released 2022-01-01 on, as `apex/data/notices.fetch` already reads
  it. A new parser takes titles of the form "Binance Futures Will Delist USDⓈ-M XYZUSDT Perpetual Contract(s)" (one or more tickers,
  any 1000/1M prefix as `notices.to_perp` maps it) and reads the stated delisting time from the article body
  (`notices.cached_detail`). USDC-margined, delivery, pre-market and TradFi contracts are left out. An article whose body gives no
  time is left out and counted.
- **Eligible.** The coin's USDT perp has 60 days of daily bars and a 30-day median of at least $2M a day to the day before release
  (C204's floor, `hl_notice.floor_mask`). One event per coin, its first eligible notice. A coin with a spot delisting notice or a
  monitoring tag within 14 days before is still taken, and flagged.
- **Entry.** Short the coin's perp at the open of the first full hour after `release` (floor to the hour, plus one hour), as C246
  enters.
- **Exit.** At the open of the hour that is 2 hours before the stated delisting time, or after 72 hours, whichever is first. Nothing
  is held into the settlement.
- **Hedge and size.** Fixed risk per position and a BTC hedge at its 90-day beta (limits 0.1 and 3), as `hl_more.spike_weights` sizes
  `funding_spike` and C204. The book caps at `broad.RISK_UNIT`.
- **Prices.** Binance's 1-hour USD-M klines for the event symbol and BTCUSDT from the public archive (the URL `apex/data/hourly.py`
  uses; delisted symbols are kept there). Hourly bars are open-labelled; a position entered at the open of hour H earns from H.
- **Costs.** C204's: twice `hl_multi._net`'s per-side cost on the coin (its slippage is flat outside the top 50, which flatters coins
  this thin), `_net`'s on BTC. Funding is charged as paid: the settlement-level Binance record (`data/funding_raw`, from
  `python -m apex.cap_switch download`, which starts 2023-01) for every settlement after entry and up to exit; before 2023 the day's sum
  in `data/universe`, pro-rated by hours held, on the rule and its controls alike.
- **Net per event.** -(coin return - beta x BTC return) over the hold, plus funding received by the short, less costs, at the fixed
  risk.

## Before any return is read

`python -m apex.futures_delist count` prints eligible events by period and the share of articles with no parsable time, and reads no
price. **If development has fewer than 20 events, the test stops there** and records "too few", with no trial result. The parser's
sample of titles and the count are written to `reports/futures_delist_count.txt` before any run.

## The controls

1. **C204's control, which killed both earlier notice rules.** The same number of shorts in the same hours, on other coins over the
   same floor with no notice of any kind within 14 days, with the same hold length, sized and hedged the same way. 100 draws, seed
   20261124, the draw fixed by (seed, draw, event) only.
2. **The same coin earlier.** For each event, 20 start hours drawn at random 30 to 180 days before its notice, same hold length and
   costs. This asks whether a coin heading for delisting was simply drifting down.

## The bar, on development (events released 2022-03-01 to 2024-12-31, `hl_multi`'s dates)

All of:
1. at least 20 events;
2. mean net per event above zero with t of 2 or more, events released on the same day pooled into one (notices batch coins);
3. above control 1's mean plus 2 sd, and above control 2's mean;
4. above zero with entry and exit one hour later;
5. above zero at double cost (four times `_net` on the coin);
6. scaled to 10 % annual volatility on the daily record, the block-bootstrap 95th-percentile drawdown under 25 %
   (`PORTFOLIO_GATES`), and the realised maximum drawdown under 15 %.

## The holdout (events released 2025-01-01 to 2026-09-30, opened once)

Opened only after development passed, by `python -m apex.futures_delist run --open-holdout`, which writes
`futures_delist <time>` to `reports/futures_delist_holdout_opened.txt` before reading it and refuses a second opening. Judged on
conditions 2 to 6 with no minimum count. **Which dates are clean:** these dates have been read by C204, C207 and C246 for other
notices, and by every Binance-list book; no return around a futures delisting has been computed on any date.

## Deflated Sharpe

Computed at `apex/trials.py`'s `REGISTRY_TRIALS` read at run time (302 at this writing; this draft adds one, and other drafts in
flight add more) with `hl_edge.FIRM_VAR_SR`, and recorded with the count it used. An event book of a few dozen trades cannot reach the
firm's 0.90 gate; that is stated now, so the holdout can earn at most paper.

## What a pass would and would not justify

- **A holdout pass** justifies a forward paper record, nothing else: the same rule on **Hyperliquid's** perp of the coin where
  Hyperliquid lists it (Hyperliquid candles, its own taker fee and funding), scored from the first notice after it is switched on,
  verdict at 20 forward events. Binance cannot be traded from this PC.
- **Nothing here** sends an order, changes a live book or limit, or arms anything.
- **A fail** closes Binance's notice catalog as a source of event shorts for this system (with C204 and C207). No other window, hold,
  floor, sign or crowding filter is tried.

## Weak points known now

- **Thin coins.** These are dying contracts; the cost model is C204's doubled flat slippage, not a measured book. A real exit near the
  delisting time may be worse.
- **The control may bite again.** On C204's and C207's days a hedged short on any thin coin earned; if that is a property of the period,
  this rule will fail for the same reason, and that would be the finding.
- **Release times** are the catalog's and could have been edited later. **The delisting time** is parsed from prose.
- **Hyperliquid overlap is small.** Many coins Binance delists are not listed on Hyperliquid, so a pass may leave few tradable events.
  The Hyperliquid share is reported, not gated.
- **Hourly archive coverage** for delisted symbols has not been checked on this PC.

## One cluster

One cluster, one trial. Trial count 302 at this writing (`apex/trials.py`); it goes up by one when merged.

## Data on the PC

- `data/notices/` (catalog rows and article cache from `apex/data/notices.py`); a new title parser is needed.
- `data/universe/<SYM>.parquet` (daily bars and volume, for the floor), `data/funding_raw/` (settlement-level funding).
- Binance 1-hour klines for event symbols and BTCUSDT: downloaded from the public archive (not on file for alts; BTC is in
  `data/hourly/hours`).
- `data/hl/d1/` for the Hyperliquid-listed share (reported only).
