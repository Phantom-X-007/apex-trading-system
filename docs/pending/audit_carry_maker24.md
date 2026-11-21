# DRAFT registration: `carry_maker24`, the weekly carry rebalance worked as resting orders over the 24 hours after the decision

Status: **draft from the audit of 2026-11-21 (idea 4). One cluster when registered. Not run.**

## Why

- The carry trades about 42-64 times its capital a year on the pilot's limits: cap_study development, `turnover_annual` 46-65, and
  carry_timing's 42-58.
- Each trade pays the taker fee of 4.5 bp plus 2 or 6 bp of slippage. Real testnet slippage was about 6 bp against the 2 bp assumed
  (audit brief).
- At 50x a year, every bp saved a side is about 0.5 % a year. The carry's whole-record live form makes perhaps 5-10 % a year at 1x, so
  execution is a first-order part of its edge.
- The carry tolerates delay. The registered "one day late" check scored better (cluster 45; CAUSALITY_PARITY P4), and live already fills
  6-26 hours after the decision (audit S02).
- Not dead. `maker_exec_251` found resting orders did not lower cost for the **stack's hourly orders**: patience of minutes, adverse
  selection, 214 orders over 1.7 days. `twin_maker` (259) rests both legs of a gap trade. No study gave a slow, weekly rebalance a whole day
  of patience at a price behind the touch. `rebalance_clock` (123, failed) timed orders by hour-of-day drift, not by resting.

## Mechanism and counterparty

Takers who need immediacy pay the spread to a resting order. The risk is adverse selection: being filled just before the price moves
through the order. The test measures both sides.

## Data

The recorded tape: `data/hl/tape/{book,trades,bbo}`, 20 levels every 10 s, every trade. It has run since 2026-11-05 on the stack's coins.
The queue model is `maker_exec`'s.

## The rule

- At each Monday decision (as live), the trade list is the change from the drifted weights to the new targets, per coin.
- For each coin, a post-only order rests at the touch on its side for 24 hours. It is re-priced to the touch each hour, never crossing.
- Whatever is unfilled at 24 hours crosses as an IOC at the then-mid ± `MAX_SLIPPAGE`, as live.
- Fills follow `maker_exec`'s queue model on the recorded trades: queue position at entry, with the trades through the price consuming it.
- **Cost of the order:** maker fee 1.5 bp on the filled part, plus the taker cost on the rest, plus the **implementation shortfall** against
  the decision mid. That is the price drift over the waiting time times the unfilled-then-filled quantity. Adverse selection is in the
  shortfall.

## Control

- The same trade list sent as live does it: one IOC sweep at the decision, at the recorded book's cost (`hl_capacity`'s walk).
- And the same sweep delayed by a random 0-24 h, to separate patience from waiting.

## Bar

On every Monday rebalance the tape covers (at least 8, from 2026-11-09), the dollar-weighted cost of `carry_maker24` is below the
immediate sweep's by at least 2 bp a side, with a t of at least 2 across rebalances (cluster-robust by Monday). It must also be no worse
than the random-delay sweep.

## What a pass would justify

A wiring note for the runner: resting orders for carry legs only, OFF behind a flag. It needs the OMS review's ALO path (stack_testnet's
resting closes) and the owner's go. On the testnet, books are too thin to judge (HL_EDGE 94), so this is a mainnet-tape study.

## Weak points

- Only 8-12 Mondays of tape exist before a reading, so the estimate is noisy.
- The queue model is a model.
- The live order's own footprint is not on the tape.
