# DRAFT registration: `fade_cross_only`, the weekend fade on the builder markets the mainnet pilot can actually open

Status: **draft from the audit of 2026-11-21 (idea 5). One cluster when registered. Not run.**

## Why

- The weekend fade (cluster 62, HL_EDGE 11) is scored on every `xyz` market with $1M of 30-day median volume.
- The mainnet pilot opens only cross-margin builder markets under a unified account (`mainnet.builder_markets`, `MainnetVenue.openable`,
  mainnet.py:1069-1105). The isolated-only ones are refused as `NOT_OPENABLE`. 98 of 120 `xyz` markets were isolated-only on 2026-11-08
  (HL_EDGE 36), and HL_EDGE 86 names the cross set that day as CL, SILVER, SP500 and XYZ100.
- So the fade the pilot would trade is a **different, much smaller universe** than the one scored. The refused legs still count in the risk
  officer's gross, because review runs before the venue refuses them.
- Not dead: the fade has never been scored on this subset. `stack_guard` (74), the `multi_fade` levels and `weekend_nh` (73) change size,
  guard or holidays, not the universe.

## Mechanism and counterparty

- While the underlying market is shut, the builder perp's price is set by its own thin book.
- Weekend traders push it, and when the home exchange reopens the oracle snaps to the real price.
- The fade sells that pressure and is paid by those who traded the weekend move.
- On the cross-margin index and commodity markets this pressure is probably smaller (deeper books, more arbitrage through CME futures),
  which is why the subset needs its own number.

## Data

`data/hl/xyz/{universe.json, <coin>_{d1,h4,funding}.parquet}` and `state/hl_core_exec/margin_modes.json`.

Each market's margin mode on past dates is **not** recorded (only today's). So the subset is today's cross list, applied to all dates. That
is a look-ahead on the universe and is stated as such.

## The rule

- `hl_xyz.weekend_fade`, unchanged (entry Sunday 20:00, exit Monday 04:00, move of at least 1 %, inverse vol, growth or standard fee as
  recorded, slippage by rank, funding charged, `delist_exit=True`).
- The universe is restricted to markets in cross mode in `margin_modes.json` at registration (frozen into the registration file).

Two books:

- **(a)** at the fade's research size (gross 1);
- **(b)** at the size the pilot holds: `stack_exec.fade_stress_scale`, then `net_caps` at `NET_XYZ_CAP` 0.10.

## Control

The same subset with sides drawn at random each weekend, 200 draws (seeded), as cluster 62's control.

## Bar

**Development:** every weekend before 2026-07-01, the `hl_xyz` dev period. Book (a):

- Sharpe above 0.75 on weekly returns annualised;
- positive at double cost;
- positive with the move measured at 16:00 (the `stale_info` variant);
- above the control's 95th percentile.

**Holdout:** 2026-07-01 to 2026-11-06, opened once. These dates have been read for the full-universe fade, so the holdout is weak evidence.
Sharpe above 0.5. Then forward from the first Sunday after wiring, read at 26 weekends.

## What a pass would justify

Keeping the fade in the pilot's book. A fail says the pilot's fade is an untested remnant and should be switched off (`builder: false`),
which is the owner's decision.

## Weak points

- Few markets and about 50 weekends of history.
- Margin modes on past dates are unknown.
- Growth-mode history is unknown (HL_EDGE 11).
