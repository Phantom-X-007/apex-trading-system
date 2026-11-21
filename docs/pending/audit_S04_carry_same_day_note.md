# Note for HL_EDGE: carry studies before 2026-11-21 scored the same-day signal (audit S04)

Status: for the main agent to add to HL_EDGE as a note (no study rerun, no trial counted, no past result edited).

- Every carry study before 2026-11-21 used the registered same-day Binance funding signal (`-binance_funding(...).rolling(7).sum()`, no
  shift) unless it says otherwise: `stress_committee.carry_record`, `hl_plus`, `hl_size`, `hl_turnover`, `hl_angles`, `meta_alloc`,
  `hl_hold` and `event_blacklist` (HL_EDGE 128's 1.583 against 1.580 is on that signal); `grep -n "rolling(7, min_periods=5).sum()" apex/` lists them.
- The live book reads that signal one day late (`hl_shadow.refresh_carry`, `cap_study.carry_signal`), and HL_EDGE 119 puts its development
  Sharpe at about 0.01. None of those verdicts is evidence for the live form; "the pause changes nothing" (`event_blacklist`) and the
  must-beat failures of clusters 129-146 are verdicts on the same-day book.
- The risk committee (`apex/stress_committee.py`) now scores both: `carry_hl` (registered, same-day) and `carry_hl_live_form` (one day
  late), with the bug probe `carry_sharpe_live_form`, the PBO family `carry_family_live_form` (every variant's signal one day late) and the
  carry-multiplier walk-forward on the live form. Its next run shows them side by side.
