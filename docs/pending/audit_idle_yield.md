# DRAFT measurement: `idle_yield`, lending the pilot's unused USDC on Hyperliquid, and whether that cash still backs the perps

Status: **draft from the audit of 2026-11-21 (idea 6). A measurement, then an accounting record. No trial. Nothing here moves funds.**

## Why

- HL_EDGE cluster 140 ("idle cash") estimated +0.9 to +1.9 % a year from lending idle USDC at Hyperliquid's rate: 3.22 % on 2026-11-07,
  72 % used. It added nothing to any figure, because "cash needed for margin may not be free to lend, which only an account can show".
- The pilot's book (gross 1.53 at the 5 % cap, audit S01) uses about 0.12 of equity in maintenance margin (stress_committee: 0.1176), so
  most of its $5,000 sits idle.
- Under a unified account the dollars live in the spot wallet (GROUND_TRUTH 1.1). Whether lent USDC still counts as perp collateral is the
  open question.
- Not dead: never measured on an account. `stack_exec.idle_cash` and `usdc_rates` record the rate daily (`state/hl_core_exec/usdc_rates.json`).

## Mechanism and counterparty

Spot-margin borrowers on Hyperliquid pay interest to USDC lenders. The risks:

- the lending pool's bad debt;
- the withdrawal queue when the pool is fully used, the moment a margin call needs the cash;
- the venue's rules on whether lent balances back perp margin.

## Phase A: rules, read only (no funds moved)

Read the venue's documentation and the `borrowLendReserveState`, `spotClearinghouseState` and `clearinghouseState` replies for an account
that lends. Find out:

- whether a lent balance counts in the unified account's `accountValue` or perp margin;
- the time and conditions to withdraw from the pool at high usage;
- what happens to a lent balance on liquidation.

Write the answers into GROUND_TRUTH section 8 (main agent). If the answer is that lent USDC does not back the perps, stop here: idle yield
then needs a margin buffer kept un-lent, and phase B sizes the lend at equity less (maintenance margin x 3) less the 3 % day stop.

## Phase B: an accounting record

Only if the owner wants it, and only on the testnet if lending exists there. The **owner's act alone** on mainnet.

- Each day, the pilot twin (`docs/pending/audit_pilot_twin.md`) is credited with what lending its idle cash would have earned at the
  recorded supply rate, net of a 1-day withdrawal delay on every drawdown day.
- The record is kept apart from the book's own.

## Bar

None: it is a yield, not an edge. It is reported beside the pilot twin as "with idle yield".

## Weak points

The rate history starts 2026-11 (one regime). The pool's tail risk is not in any return series.
