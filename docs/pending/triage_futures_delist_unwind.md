# DRAFT registration: `futures_delist_unwind`, short a coin into Binance's compulsory close of its USD-M perpetual (one cluster, one trial; the main agent merges it and raises the count)

Written 2026-11-21 from the idea triage (docs/IDEA_TRIAGE.md, family `futures_delist_unwind`; source ideas `perp_delist_unwind` and
`delist_squeeze`). **Built 2026-11-21 (`apex/futures_delist.py`, tests `tests/test_futures_delist.py`, synthetic data only); nothing has
been run on data.** No count of these events and no return around them has been read. The build fixed no rule, date or bar; where the
text below left a choice open, the build's reading is under "Build notes" at the end, each marked as a clarification or a tightening.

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

## Build notes (2026-11-21; clarifications and tightenings only, before any data was read)

Commands: `python -m apex.futures_delist fetch` (network: catalog 161 and 49 titles to `data/notices/futures_delist_rows.json`, the
bodies of the 161 notices of the registered form to `data/notices/bodies`, and the hourly archive months the events, the late check and
both controls need, into `listing_long`'s cache `data/listing_long/h1/perp`), then `count`, then `run [--open-holdout]`.

- **Catalog 49 (tightening, premise check).** The rule reads catalog 161 only. The fetch also reads catalog 49's titles, and the count
  refuses if any notice of the registered form is in 49 and not in 161: the draft's source would then be incomplete and must be amended
  before a return is read. It also refuses if 161 holds no such title at all.
- **The title form (clarification).** A title must start "Binance Futures Will Delist", name USDⓈ-M (or USDS-M, USDT-M, -Margined) and
  "Perpetual". COIN-margined, USDC-only, delivery or quarterly, pre-market and TradFi or stock titles (`notices._NOT_CRYPTO`) are out.
  Tickers are the title's XYZUSDT names (a USDC ticker beside them is dropped). The older bare form ("USDT-Margined AMB, LEVER and TLM
  Perpetual Contracts") is read as `notices.listing_coins` reads it for C246. A title naming no ticker ("Multiple ...") is left out,
  counted and printed in the count file, as are excluded titles and other titles that look like futures delistings.
- **The delisting time (clarification).** Sentences about the settlement or closing all positions first; if none gives a time, sentences
  about the delisting. Per ticker, the time in the sentences that name it if they agree on one; else the article's single such time. More
  than one, none, or a time at or before the release: no time (left out, counted).
- **Parser and archive premises (tightening).** The count refuses, before any return, if more than half the notices give no parsable
  time (the parser does not fit the articles), if more than half the eligible events lack a 1-hour archive bar at entry or exit (the
  archive does not keep these symbols here), or if any notice body is not on disk (run `fetch`).
- **Too few (clarification).** The 20-event minimum counts eligible events with archive bars at entry, exit and the late exit (presence
  only, no return).
- **Age (clarification).** The daily panel is read from 2021-01-01 so the 60 bars are counted from the coin's real history;
  `broad.load_universe`'s default start of 2022-01-01 would fail every coin on age until March 2022.
- **Sizing time (clarification).** Volatility, beta and the liquidity rank are read from the daily bar that closed last before the entry
  (`spike_weights` reads the signal day's close; this entry is intraday). The late check keeps the base sizes.
- **Hold under one hour (clarification).** An exit at or before the entry (a delisting under three hours after the release) is left out
  and counted ("too little warning").
- **The book's cap (clarification).** Each position is scaled once, at its entry, so open risk stays within `broad.RISK_UNIT`;
  positions entering in the same hour share what is left equally. The per-event statistics (conditions 2 to 5) are at full risk; the cap
  applies to the daily record (condition 6).
- **Funding (clarification and tightening).** Charged on both legs: the short receives the coin's, the BTC hedge pays BTC's.
  Per hour bar (`shock_cross.hourly_funding`): inside the span the settlement record covers, its settlements in (entry, exit]; outside
  it, the day's sum in data/universe / 24. A leg with neither is charged nothing and counted; if more than 2 % of a period's legs have
  neither, the run refuses before any return (development) or before the opening is recorded (holdout).
- **Pooling (clarification).** "Released on the same day" is the UTC release day, pooled into the mean. The same pooled mean is the
  statistic for conditions 2 to 5 and for both controls.
- **Control 1 (clarification).** "No notice of any kind within 14 days" is a monitoring tag or spot delisting (`data/notices/notices.parquet`),
  a leverage change (`leverage.parquet`, when on file) or any parsed futures delisting, released within 14 days either side of the
  event. The pool is the floor's coins on the release day, sorted; the coin is drawn from (seed, draw, release second, crc32 of the symbol)
  alone, sized and costed by its own data. A drawn coin without archive bars drops out of that draw.
- **Control 2 (clarification).** 20 distinct start hours from the hours between 180 and 30 days before the release, drawn from (seed, 2,
  the event) alone; each sized at its own start; the event's value is its placebos' mean.
- **What each period reads (clarification).** Development: releases to 2024-12-31, daily bars to that day, hourly bars and funding to
  that day + 1 day + 74 h (December's exits and late exits), notice dates to 15 days after (control 1's exclusion). The holdout the same
  from its own end. Its premises and funding are checked before the opening is recorded.
- **Trial count.** `REGISTRY_TRIALS` is 308 at the build; the run reads it when it runs.

## Amendment 2026-11-21: the parsers fitted to the real catalog (made after the count's refusal, before any return was read)

**What happened.** On the PC, `fetch` read 3,247 titles (447 in catalog 161, 2,800 in 49). `count` found 438 catalog-161 articles since
2022-01-01, of which only 25 matched the first title parser. 24 of those 25 gave no parsable time (42 of 43 tickers), so development had
1 eligible event and the run refused: "96 % of notices give no parsable delisting time". The premise check did its job. No price or
return was read. The bodies and titles the PC fetched (218 bodies, the rows file) were then read as text to fit the parsers. This
amendment was written after that count and that refusal and before any return around a delisting was computed. The rule, the dates, the
controls and the bar are unchanged.

**Why the body parser failed.** The article JSON splits one paragraph into several text nodes. "Binance Futures will conduct an automatic
settlement on the USDT-Margined ANC Perpetual Contract and delist this contract at " and "2022-05-13 04:00 AM (UTC)" are separate nodes,
so no sentence ever held its time. The newer articles also give times in a list under "... conduct an automatic settlement on the
following perpetual contract(s) as below:" ("2026-07-24 06:30 (UTC): USDⓈ-M AERGOUSDT Perpetual Contract"), followed by a second list of
order-stop times that is not the settlement. Some sentences give two groups two times ("STPTUSDT, SNTUSDT and MBLUSDT ... at 2024-05-13
09:00 (UTC), and RADUSDT and CVXUSDT ... at 2024-05-14 09:00 (UTC)").

**The body parser now (clarification).** Text is joined within each paragraph or list item. Times may carry AM/PM. Only settlement text
counts: a sentence about closing all positions or the automatic settlement, where each time goes with the contracts named between it and
the time before; or the lines of a list introduced by such a sentence ("as below", "the following"). Sentences about bots, leverage and
margin tiers, and the order-stop lists are not the settlement. Per ticker (as XYZUSDT or its bare name), the time of the settlement text
naming it; else the article's single settlement time; else, as before, the same two steps on delisting sentences; else no time. On the
26 real bodies of registered-form notices on file (46 tickers), every ticker gets a time (0 failures). Each time was checked by hand against the
article, including the four saved as test fixtures (`tests/fixtures/futures_delist/`, pruned to the relevant paragraphs).

**The title parser now (clarification of "titles of the form ...", fitted to all 447 real titles).**
- Taken: "Binance Futures Will Delist [and Update the Leverage & Margin Tiers of] ..." naming USDT contracts. That includes the 2022
  forms "1000BTTC and YFII USDT-Margined Contracts", "USDT-Margined ANC Perpetual Contract" and "RAYUSDT and SRMUSDT Perpetual Futures
  Contracts", and bare names beside a ticker ("DEFIUSDT and MEMEFI"). A USDC, BUSD or COIN-M contract named beside them is dropped.
- "Multiple" titles: the tickers are the XYZUSDT contracts in the body's settlement text (C246's precedent for multi-contract notices).
  `fetch` now reads those bodies too.
- Still out:
  - the 27 BUSD-only, COIN-M-only and USDC-only titles (the 2023 BUSD wind-down closed BUSD-margined contracts while each coin's USDT
    perp kept trading, so no position in the coin's main perp was forced closed);
  - notices of postponement;
  - "Binance Futures to Suspend Trading on ...";
  - "Binance Futures to Delist Coin-Margined LUNA ...";
  - one notice of another form, "Binance Will Delist FTT Margin Pairs, USDⓈ-M Futures Contracts and Binance Flexible Products"
    (2022-11-13). It is left out because it is not the registered title form. It is listed in the count file for the main agent; adding
    it would be an amendment, not a clarification.
- Catalog 49 holds no notice of these forms, so the catalog-161 premise stands.

**A mapping fix (clarification).** A ticker written with its prefix maps to itself when that column exists (1000XUSDT is not XUSDT);
`notices.to_perp` alone tried the bare name first.

**Expected events, from titles and bodies only.** Every named ticker is taken as listed; the $2M floor, the 60-day age, the archive bars
and the first-notice-per-coin rule against earlier notices are not applied, since they need the PC's data/universe and klines.
- Development (released 2022-03-01 to 2024-12-31): 24 events with a parsed time, on 9 release days, every one held the full 72 hours.
  Another 10 tickers (1000BTTC, YFII, LUNA, AKRO, DODO, ICP, TLM, RAY, SRM, CVC, on 7 days in 2022) have no body on file yet; the next
  `fetch` reads them. So at most 34 events, on at most 16 release days. ANC (2022-05-13) is out: settlement 93 minutes after release.
- Holdout (released 2025-01-01 to 2026-09-30): 17 events with a parsed time, on 13 release days. To those add the USDT tickers of 11
  "Multiple" notices (2025-11-03 to 2026-04-24) whose bodies are not yet on file. PORT3 and AIA are out: settlement 32 and 31 minutes
  after release.

**Can development reach its registered minimum of 20?** Only if at least 20 of these at most 34 pass the $2M median-volume floor and the
60-day age. These are contracts Binance chose to close, many of them thin, so that is not assured. The PC's `count` decides it. Below 20,
the run records "too few" and gives no trial result, as registered. Even at 20 or more, the statistics pool same-day releases, so the
t-statistic rests on at most 16 release days.

## Build note 2026-11-21: funding for the legs data/funding_raw and data/universe miss (after the run's refusal, before any return was read)

**What happened.** With the fitted parsers, the PC's `fetch` read 3,247 titles and 3,304 symbol-months of bars. `count` found 42 event
articles, 92 tickers, 0 without a time, 27 excluded, 34 under the floor and 4 with too little warning. That left development with 33
eligible events on 14 release days (2022: 12, 2024: 21) and the holdout with 21 on 16 days (3 flagged), 14.8 % listed on Hyperliquid.
`run` then refused before any return: 2 of 66 development legs had no funding record in data/funding_raw or data/universe (over 2 %).

**The data fix (no rule change).** `fetch` now also downloads Binance's monthly fundingRate archive (data.binance.vision
`futures/um/monthly/fundingRate`, `cap_switch.URL`) for every symbol-month the bars need: events, late exits, both controls and BTC. The
files go to `data/futures_delist/funding/<SYM>/<YYYY-MM>.parquet` and are parsed by `cap_switch.parse_csv`, the parser data/funding_raw
is built with, into the same columns (t, rate). So the units and sign are identical by construction: a rate per settlement, and a long
pays it when positive. Tests hold the parsed rows equal to cap_switch's and the hourly charge equal to data/funding_raw's for the same
settlements. The run reads data/funding_raw and the fetched months together, each settlement once. A month the archive has no file for
(a 404) is stored as an empty month, so the count can say "the archive has none" rather than "not fetched". Every leg still lacking a
record is printed and written to the count file: its symbol and event, the bars it lacks, the settlement record's span, the data/universe
days missing, what the archive gave for each month of its hold, and whether the proposed rule below would close it. The refusal names
them too. The registered order is unchanged (the settlement record inside its span, else data/universe's day sum / 24), as is the 2 %
refusal.

**Proposed, NOT in force: the smallest amendment if the archive itself has nothing.** If, after this `fetch`, a leg still lacks a record
for some bars, and the archive has a file for each month of those bars that lists settlements but none in those bars, then the contract
did not settle in those hours, and those bars would be charged zero. A month with no archive file would stay missing, and the refusal
would stand. The code carries it as `ZERO_WHEN_ARCHIVE_LISTS_NONE = False`. It is to be turned on only by the main agent, in a commit
that moves this paragraph to "in force" with the date, before any return is read, and only if the printed legs show
`closed_by_the_proposed_zero_rule: true`.

## Amendment 2026-11-21: events with no funding record anywhere are dropped (the main agent's decision, before any return was read)

**What happened.** After the fundingRate archive fetch, the PC's count named the 2 development legs without funding: **ICPUSDT** and
**TLMUSDT**, both from the notice released 2022-06-02 ("Binance Futures Will Delist TLM and ICP USDT-Margined Contracts"; entry
2022-06-02 11:00, exit 2022-06-05 11:00). Each lacked a record for 72 of 72 bars. The archive has no fundingRate file for 2022-06 for
either symbol. Their settlement records begin only in 2022-11 (ICP) and 2023-03 (TLM), and data/universe has nothing for those days. So
`closed_by_the_proposed_zero_rule` was false: the archive shows nothing for the month, not a month without settlements. No return was
read.

**The amendment (decided by the main agent, recorded here before any return).** An event is dropped from the event book, and so from both
controls (which are drawn per event), if one of its legs has no funding record from any source for its whole hold. "No record from any
source" means: data/funding_raw, the fetched fundingRate archive and data/universe give nothing for any bar of the hold, and the archive
was fetched for every month of the hold and has no file for any of them. Dropped events are listed by name in the report, the run's
output and the count file. Not dropped, and still counted toward the 2 % refusal: a leg with a partial gap, or one whose months were not
fetched (missing data is not proof of no funding). Zero-charging stays off (`ZERO_WHEN_ARCHIVE_LISTS_NONE = False`). The first notice per
coin is still its event: a dropped coin is not replaced by a later notice.

**Effect.** Development goes from 33 to 31 events (still at least 20), and the 2022-06-02 release day leaves the pooled record.
Development now has 13 release days. The holdout is judged by the same rule; any holdout event dropped this way is listed under
`holdout_dropped_no_funding`.
