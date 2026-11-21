# DRAFT registration: `pilot_twin`, a forward paper record of exactly the book the mainnet pilot would hold

Status: **draft from the audit of 2026-11-21 (idea 3; findings S01 and S03). Forward only, no trial (a record, not a search). Not run.**

## Why

The pilot's configuration (`state/mainnet/config.json`):

- runner `stack_core`;
- carry `MAINNET_CORE_CARRY_MULT` 3.0, behind the throttle;
- `MAX_COIN` 5 %, 2x gross;
- builder markets on;
- exchange stops by weight;
- no hedge.

Today's file, put through `desk/risk.review` with these limits:

- 27 of the 32 carry legs are clipped to the 5 % cap.
- Gross is 1.53 (net -0.003). The 2x gross cap does not bind.
- So the pilot's carry is in effect an **equal-weight, dollar-neutral** top-and-bottom-thirds book.

The testnet's `stack_core` is a different book:

- carry at 5x with inverse-vol weights;
- gross 4.17, net -0.46 (from the same file);
- 6x gross and 125 % a coin.

So the testnet's forward record is not a record of the pilot's book. Nor is cap_study's development run (or carry_timing's holdout): there
the throttle held the book at 0.6-0.9 gross on almost every day (630-647 of 649 development days and 324 of 324 holdout days), a path the
pilot cannot be on, because it stops at a 10 % drawdown.

The pilot therefore has **no record at its own size and shape**. The dry run (`state/mainnet/dry_run.json`, 2026-11-20 05:17) predates the
switch to `stack_core`: it shows "mainnet carry at 1.50x".

## The record (no new signal)

- Each hourly tick, call `mainnet.run_kwargs(cfg)` with the pilot's own `config.json`, through `stack_exec.run`, on a paper venue.
- The paper venue charges the tiered cost (4.5 bp + 2 or 6 bp, as `carry_score`), not the flat 6.5.
- It refuses what the live venue refuses: isolated-only and delisted markets (`MainnetVenue.openable`'s rule) and orders under $10. Equity
  starts at $5,000.
- Its own folder: `state/hl_core_exec/pilot_twin`, with its own `risk.json`. The throttle and the 10 % and 3 % stops act on it as they would
  live. A trip is recorded, the book stays flat for 24 hours, then restarts from a fresh peak, and every trip is counted.
- Stored daily from the journal's equity at the last pass before 00:00 UTC, never rewritten. This is the `xyz_shadow.append_days` contract.

## Reported

- Daily net and drawdown.
- Trips.
- Gross, net and legs at the cap.
- Turnover and skipped orders (under the minimum, not openable).
- The carry's realised multiplier after clipping.
- The paired daily difference against the testnet `stack_core` paper book, scaled to the same gross.

## Bar

A record, not a test, so there is no pass or fail. Its use: before the pilot is armed, the owner reads at least 8 weeks of it. Fewer than
90 % scored days counts as a short record, as in the copy_book fix S05. The owner also reads its trips beside the testnet book's.

## Weak points

- Paper fills at the mid plus a flat tiered cost. The `twin_exec` rehearsal (HL_EDGE 91) is the model for real books if wanted.
- Rounding at $5,000 is modelled only through the $10 minimum.

## Forward rules (registration, written 2026-11-21 before any run; code `apex/fund/pilot_twin.py`, tests `tests/test_paper_ideas.py`)

A record, not a trial: no pass or fail, and the trial count does not change.

- **Switch.** OFF until `python -m apex.fund.paper_ideas enable pilot_twin`, which writes `state/fund/paper_ideas/ENABLED_pilot_twin`
  holding the time it was switched on. The first pass afterwards writes `pilot_twin_start.json` once and never again. It holds:
  - when it was switched on;
  - the first scored day, the UTC day after the switch;
  - the read date, 8 weeks after the first scored day.

  Switching it off (deleting the file) and on again continues the same record.
- **The book.** Each hourly tick from the first scored day calls `mainnet.run_kwargs(mainnet.config())` through `stack_exec.run`,
  `built=(TwinVenue, mainnet.NoSpot)`, in `state/hl_core_exec/pilot_twin`, which has its own `risk.json`, journal and lock.
  - The only change from the pilot is the carry hook's book folder, so the drawdown throttle reads this book's peak, not
    `state/mainnet/book`.
  - Every limit is read from `mainnet.py` when the pass runs. Today that is runner `stack_core`, `MAX_GROSS` 2.0, `MAX_COIN` 0.05,
    `MAX_TURNOVER` 4.0, carry `MAINNET_CORE_CARRY_MULT` 3.0 times the throttle, no hedge, 10 % and 3 % stops. A test fails if any of
    them is copied.
  - A later change to config.json or mainnet.py is followed, because the record twins the pilot. Each mark names the runner.
- **The venue.** `stack_exec.FundedPaperVenue` with the following:
  - fills at the mid, at `execution.tiered_cost_bp`;
  - Hyperliquid's settled funding;
  - sized on min(equity, cap), with the uncapped value given to the limits (`limit_equity`);
  - it starts at `cap_usd` ($5,000).

  It refuses openings in isolated-only or delisted markets (`margin_modes`), in builder markets outside
  `mainnet.builder_markets(UNIFIED, ...)` (BUILDER_OFF is honoured), and openings under `mainnet.MIN_ORDER_USD`. Reductions always go.
- **Trips.** A 10 % or 3 % trip flattens the book and holds it flat. After 24 hours the trip is cleared and the book restarts from a
  fresh peak. Every trip and every clearing goes in `pilot_twin_trips.jsonl`.
- **The record.** Each pass appends a mark to `pilot_twin_marks.jsonl`:
  - equity;
  - gross, net, legs, and legs at the cap;
  - turnover;
  - orders not openable or under the minimum;
  - the carry note;
  - the testnet `stack_core` paper book, marked at the same prices.

  A day's close is the last mark before 00:00 UTC, if it is within 3 hours of midnight. `pilot_twin_daily.parquet` holds `net` against
  the previous close, which is $5,000 before the first day, so the entry is charged. `span` gives the days a move covers when a close is
  missing. A stored day is never rewritten.
- **Read.** At 8 weeks (`read_on`) the status is READ DUE if scored days are at least 90 % of calendar days, and SHORT RECORD if not.
  Before that it is RECORDING. Reported with it:
  - total, drawdown, Sharpe and trips;
  - the paired daily difference against the `stack_core` paper book, scaled by the previous day's gross ratio.
- **Changes from the draft, made now before any data.**
  - The daily close comes from the twin's own hourly marks. The journal records equity only when the book trades.
  - Builder markets are read as for a unified account.
  - HALT is ignored, as in the dry run.
- **Not modelled, stated now.** The 1 % price band and the IOC's 0.5 %, the 80 % real-margin ceiling, exchange stops, the 5-minute
  limit passes, and fills worse than the mid plus the tiered cost.
