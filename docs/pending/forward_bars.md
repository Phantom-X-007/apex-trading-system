# Amendment (stricter only): a forward CANDIDATE also needs PSR at three looks (audit S07; for HL_EDGE when the owner accepts it)

Written 2026-11-21. No study is run and no trial is added: this changes when the existing forward verdicts may read CANDIDATE, never
when they read FAILED. Code: `apex/forward_bars.py` (the numbers, the owner's to set), `scripts/forward_bar_odds.py` (the seeded
simulation), `tests/test_forward_bars.py`.

## The rule

A forward book that meets its registered bar reads CANDIDATE only if its probabilistic Sharpe ratio against zero (Bailey and Lopez de
Prado, `apex.backtest.metrics.probabilistic_sharpe`), on its record as it stood at the latest of the looks at 12, 26 and 52 weeks, is
at least 1 - 0.05 / 3 = 0.983. Otherwise it stays COLLECTING with the reason in `bar_note`. Applies to `hl_shadow.verdict_core`,
`verdict_turbo`, `verdict_floor`, `verdict_yield`, `xyz_shadow.verdict`, `statarb_shadow.verdict`, `profit_lock.verdict`, and the
book review (`apex/fund/review.py`, NOT YET instead of PASS).

Why looks and not a daily PSR: the verdicts are read again every hour. A fixed PSR of 0.95 read daily from week 12 to week 52 still
lets about 19 % of no-edge books read CANDIDATE on some day; three looks at 0.983 keep it at 5 % or under (union bound, and measured).

## Measured (python scripts/forward_bar_odds.py, 1,000 draws a cell, seed 251121)

P(CANDIDATE), registered bar alone -> with this amendment. "ever" = at any weekly reading from the bar's date to week 52.

| Bar (daily sd) | no edge, at date | no edge, ever | Sharpe 1, ever | Sharpe 2, ever | Sharpe 3, ever |
|---|---|---|---|---|---|
| verdict_core (0.30 %) | 0.35 -> 0.01 | 0.61 -> 0.04 | 0.85 -> 0.20 | 0.98 -> 0.50 | 1.00 -> 0.83 |
| verdict_turbo (0.91 %) | 0.43 -> 0.01 | 0.72 -> 0.03 | 0.91 -> 0.18 | 0.99 -> 0.50 | 1.00 -> 0.82 |
| verdict_floor (0.30 %) | 0.47 -> 0.02 | 0.78 -> 0.04 | 0.92 -> 0.16 | 0.97 -> 0.46 | 0.98 -> 0.79 |
| verdict_yield (0.30 %) | 0.36 -> 0.02 | 0.60 -> 0.04 | 0.83 -> 0.16 | 0.95 -> 0.50 | 0.98 -> 0.81 |
| xyz 12 weeks (1 %) | 0.37 -> 0.02 | 0.45 -> 0.04 | 0.66 -> 0.13 | 0.82 -> 0.39 | 0.90 -> 0.68 |
| xyz 26 weeks (1 %) | 0.19 -> 0.01 | 0.20 -> 0.01 | 0.41 -> 0.11 | 0.62 -> 0.34 | 0.79 -> 0.67 |
| statarb_shadow (1 %) | 0.39 -> 0.02 | 0.47 -> 0.04 | 0.64 -> 0.14 | 0.82 -> 0.39 | 0.92 -> 0.71 |
| profit_lock (1 %) | 0.39 -> 0.02 | 0.48 -> 0.03 | 0.67 -> 0.14 | 0.82 -> 0.39 | 0.91 -> 0.70 |

The price: within a year a real Sharpe-2 book reads CANDIDATE about half the time, against nearly always before. A 12-week record cannot
tell a Sharpe-2 book from luck; this says so instead of guessing.

## Not changed, and why

- dynamic admission (`apex/live/dynamic.py`, 28 days, Sharpe >= 1, DD < 5 %): 0.36 for a no-edge sleeve. It decides what the dynamic
  stack holds, a live decision, so it is the owner's to change.
- whale_exit: 0.07 on two events, 0.01 on 30 (the audit's 0.15 left out that leg a must also be positive). Near the intended rate.
- `verdict_carry`, macro_shadow (t >= 2 on weekly returns over 52 weeks): not in the audit's table; not measured here.
- The forward ledger's own verdict (`apex/fund/ledger_verify.py`, shown in the track record) for hl_core and full_stack_b: not gated, so
  once those books meet their rule the book review can say NOT YET while the track record says CANDIDATE. Gating it is a ledger change.
- The audit's other proposals (scored rows instead of calendar weeks, 20-event minimum, "P(pass | no edge)" on the dashboard): the PSR is
  computed on the scored rows themselves, which covers the first; the second is not needed by the numbers above.
