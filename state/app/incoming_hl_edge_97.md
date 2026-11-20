
## 97. Flow-gated market making: `flow_mm` (cluster to be numbered on the PC at registration, registered 2026-11-19 before any result)

The owner sent a video ("How to build a HFT trading bot with Jev", raycfu): summarise the live feed into a small snapshot (buyer share,
trend, depth within 1 %, spread, the gap to another venue), ask a hosted model whether the incoming flow is informed, then quote with
Avellaneda-Stoikov, check the account's limits and cancel or post. The model's claimed speed (70 to 500 ms) and its calibration are the
vendor's; the video shows no trading result. What can be tested here is the idea underneath: can a gate on informed flow turn resting
quotes, which reports/maker_exec_251 and section 31 found lose to adverse selection at the base maker fee, into a gain?

Code: `apex/flow_mm.py` (tests: tests/test_flow_mm.py, which plant a gate in synthetic tape and find it, and find none where none is).
- Coins, fixed now: BTC, ETH, SOL, HYPE, XRP, DOGE, SUI, BNB, AVAX, LINK. Every recorded day.
- Every 5 s a decision; the snapshot uses the tape up to then only. The model: ridge on the eight snapshot readings predicting the mid's
  move over the next 30 s, each coin refitted each day on its earlier days; a coin's first three days train only.
- Quotes: Avellaneda-Stoikov with apex/micro/mm.py's form, gamma 0.1, kappa 1.5, tau 60 s, $1,000 a side, at most 5 orders of inventory.
  Fills as the module's docstring says (better than the touch: first in line; at the touch: last in line; behind it: through only).
  Maker fee 1.5 bp on every fill, no rebate; flat at each day's end across the spread at 4.5 bp.
- Variants: `as` (plain), `gate` (pulls the side a predicted move beyond the training days' 80th percentile of |prediction| would run
  over), `random` (pulls sides at random at the gate's rate: the control), `skew` (moves the reservation by the prediction).
- Bar, on the first two thirds of the scored days (development): `gate` makes money after fees in total, with t of 2 or more over
  coin-days; it beats `random` paired by coin-day with t of 2 or more; and its fills' 30-second markout is at least 0.5 bp better than
  `as`'s. Only then is the last third opened, and it must make money too. Passing earns a paper book, not orders.
- Limits stated now: the tape has 1-second quotes and 10-second books, so nothing here can speak to the video's 100 ms; queue position
  is assumed, not known; the PC's network drops (four on 2026-11-19) would stop any live quoting. A hosted LLM in place of the ridge
  would be a second test, run only if this one shows the gate matters.
- One trial, added to the firm-wide count when it runs.
