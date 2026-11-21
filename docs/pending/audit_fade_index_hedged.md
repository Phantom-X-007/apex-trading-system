# DRAFT registration: `fade_index_hedged`, the weekend fade held at its stress size with its net exposure hedged in an index perp instead of cut

Status: **draft from the audit of 2026-11-21 (idea 10). One cluster when registered. Not run.**

## Why

- In `stack_core` the fade is stress-sized (x 0.267, `FADE_STRESS_LOSS / (FADE_STRESS_MOVE x gross)`). It is then cut by the 0.10 net-xyz
  cap (`stack_exec.net_caps`), because its legs are one-sided: 69 % of the book is sold after a rise (HL_EDGE 15).
- On 2026-11-15 the testnet's fade legs (`state/hl_core_exec/stack_core/testnet/fade_legs.json`) summed to about 0.07 gross. That is about
  7 % of the size scored, so the live fade is close to nothing.
- The net cap exists to bound the market exposure, which a hedge can do too, while keeping the idiosyncratic legs at size.
- Not dead. `stack_guard` (74) cut the fade by drawdown and the `multi_fade` levels scale it. Nothing hedges its net exposure.
  CAUSALITY_PARITY P2 / D2 asked for the book to be re-scored "as actually held". This is the alternative construction.

## Mechanism and counterparty

The fade's counterparties are as before. The hedge leg is a cross-margin index perp (`xyz:XYZ100` or `xyz:SP500`, openable on mainnet; HL_EDGE
86). It is held over the same window, sized to offset the fade's net dollar exposure in that market group.

## Data

`data/hl/xyz/*_h4.parquet`, including XYZ100 and SP500, and the funding files.

## The rule

- Each weekend, the fade's legs at stress size, as `stack_exec.fade_targets` sets them.
- One hedge leg in `xyz:XYZ100` equal to minus the net of the US-stock legs. Commodities and FX legs keep the 0.10 net cap, as there is no
  index perp for them.
- Same entry, exit, costs (fee and slippage on the hedge as on any leg) and funding.

## Control

- The fade as `stack_core` holds it (net-capped).
- The plain stress-sized fade with no cap and no hedge.

## Bar

**Development:** weekends before 2026-07-01. The hedged book must have:

- Sharpe above the capped book's at a matched worst weekend (scaled so that their worst development weekends are equal);
- a worst weekend no worse than the capped book's at that scale;
- a positive result at double cost.

**Holdout:** 2026-07-01 to 2026-11-06, once (weak evidence), with the same conditions. Then forward.

## What a pass would justify

A proposal to replace the fade's net cap with the index hedge in `stack_exec`, OFF behind a flag, with the owner's go.

## Weak points

- The hedge leg costs a round trip every weekend.
- Index and stock oracles both shut at the same time, so the hedge's own weekend move is part of what is faded.
