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
