# Amendment to HL_EDGE 119 (`cap_study`): the holdout is decided on a fresh start (audit S03)

Status: code in this branch; the main agent merges this line into section 119 **before its holdout is ever opened** (it is still locked).
No holdout is rerun, no trial is counted, no past result changes.

- Section 119 line "The replay runs from 2024-02-01 so the throttle's path is continuous" becomes: the holdout is replayed twice.
  **Fresh start** (decides): a new account on 2025-11-11 at a fresh peak and the full 3x, as the pilot would be armed.
  **Continuous from development** (shown, decides nothing): the old replay, where the throttle enters the holdout cut by the development
  drawdown.
- Why: replayed continuously, every holdout day of `carry_timing` ran throttled (324 of 324; avg gross 0.68 and 1.04 against the pilot's
  ~1.5), so the holdout measured a smaller book than the one that would trade, and its drawdown looked smaller.
- The account's 10 % drawdown stop is not modelled in the replay. It does not change the verdict: the bar is max drawdown at most 10 %, so a
  book that would trip the stop fails the bar either way.
- `carry_timing` (132) is not changed: its holdout was opened once already, and a fresh-start reading of the same dates would be a second
  opening. Any future study that replays a path-dependent book (throttle, stops, equity-based sizing) reports both readings and decides on the
  fresh start (`cap_study.measure(..., fresh=True)`).
