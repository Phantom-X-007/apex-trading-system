# DRAFT registration: `outcome_xvenue`, the same event priced on Hyperliquid's HIP-4 outcome markets and on Polymarket

Status: **draft from the audit of 2026-11-21 (idea 9). It may run only after the server move and the owner's written legal decision on
Polymarket (HL_EDGE 17: "Polymarket and Kalshi do not connect from here, and that is not to be worked around"). Recording only. Not run.**

## Why

- HL_EDGE 17 found no free money inside one HIP-4 book ("Yes and No are one book").
- `outcome_fair`, `maker_edge` (127, 139), `outcome_taker` (70) and `outcome_basis` (114) are all single-venue, or one venue against its own
  perp.
- The same events trade on Polymarket: BTC, ETH and index price binaries with the same strike and expiry, and policy-rate events. The two
  books have different crowds, fees and collateral.
- Not dead: never recorded. The multi-venue plan (FULL_AUDIT_PROMPT section 9) names Polymarket.

## Mechanism and counterparty

Retail on each venue pays for impatience. Sometimes the same contract is priced apart by more than the two venues' costs.

- The trade: buy Yes on one venue and No on the other. It locks the gap until settlement, if the contracts settle on the same source.
- The counterparty is whoever crossed the spread to make the gap.

## Data needed (none on the PC)

- A read-only Polymarket CLOB book recorder (public endpoints, no key, no order code) on the server.
- A hand-checked map of matching contracts (event, source, strike, expiry).
- The HIP-4 books are already recorded (`apex/hl_outcomes.py`).

## The rule (recording first)

- Every 10 minutes, for each matched pair, record both books' best bids, asks and depth.
- Compute the locked gap net of both venues' fees (Polymarket's taker fee and HIP-4's fee "zero during initial testing", recorded as found).
- Count the gaps above 2 cents that hold at least $100 of depth on both sides.

## Bar (forward, after 8 weeks of recording)

- At least 30 distinct settled events with a net locked gap above zero at $100.
- The **per-event** mean gap above zero, with a cluster-robust t (by event) of at least 2. This is the fix to `outcome_taker`'s shared-outcome
  t that QUANT_SWEEP found.

## What a pass would justify

A registration for paper trading on the server, and the owner's legal and entity decision for any real order. Settlement-source mismatch
is the main risk: a pair that settles on different sources is excluded by hand, and any doubt excludes it.

## Weak points

- Capacity is small (tens of thousands of dollars).
- Withdrawals and collateral are on two chains, and capital is locked to expiry.
- Jurisdiction (section 10.6 of the audit prompt).
