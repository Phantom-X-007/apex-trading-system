# DRAFT registration: `carry_glide_late`, cluster 130's daily rebuild and 25 % glide on the live, one-day-late signal (forward only)

Status: **draft from the audit of 2026-11-21 (idea 7). Forward only, because every historical date has been seen for carry. One cluster.
Not run.**

## Why

- `carry_daily` (cluster 130, HL_EDGE 18) rebuilt the carry target every close and traded 25 % of the way each day. Its premise: "a forecast
  of funding decayed fast when late, so the signal may be worth acting on sooner".
- It scored 1.49 in development against `carry_wide`'s 1.60 on the **same-day** signal, so it failed its must-beat.
- The live signal is a day late (HL_EDGE 119). On that signal, cap_study's weekday table, which is not evidence, swung from Sharpe 0.01
  (Monday) to 1.42 (Tuesday). That much sensitivity to the rebalance day points to noise around a slow signal, which a daily glide averages
  away by construction.
- carry_timing (132) tested the other smoothing, seven 1/7 weekday tranches. It failed its holdout on one condition only: maximum drawdown
  10.11 % against 10 %.
- After that failure no weekday rule may be tried on these dates, so this is **forward only**. It is not a single-weekday pick.
- Not dead in its live form: cluster 130 was never run on the late signal.

## Mechanism

As the carry. The glide spreads the entry over about four days, so the book never holds a single day's stale ranking in full.

## The rule (forward, from the first UTC day after the main agent wires it)

- Signal: `hl_shadow.refresh_carry`'s, unchanged (one day late).
- Target at each close: `hl_shadow.carry_weights(signal, P, V, days=tuple(range(7)))`, which gives the full target every day.
- Held: `h_t = h_{t-1} + 0.25 * (target_t - h_{t-1})`, `hl_pool.trade_slowly`'s rule at 0.25.
- Scored by `hl_shadow.carry_score` at 1x, and by `sleeve_scale` for a 10 % vol copy.

## Comparisons (same days, same inputs)

- The live Monday form.
- The seven-tranche book (`pm_core_7`'s carry, or carry_timing's wiring).

## Bar

- Read at 26 weeks; it decides nothing then.
- **At 52 weeks:** `verdict_carry` passes (weekly t >= 2, mean above zero), and the Sharpe is above the Monday form's.
- The paired difference has a Newey-West t (lag 7) of at least 2.

## Weak points

- It overlaps with carry_timing's forward record (HL_EDGE 132 part 2) if that is wired. Both run, and the reading compares them, so neither
  is chosen after looking.
- 52 weeks.
