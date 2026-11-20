
### Clusters 267 to 269 results (development, run 2026-11-19 11:43 UTC; holdouts stay locked)

| Rule | Trades | Sharpe | A minute / day late | Double cost | Before cost | Control mean / bar | Result |
|---|---|---|---|---|---|---|---|
| `move_fade` (267) | 1,873 | -0.93 | -1.19 | -1.26 | -0.60 | coin-flip -0.79 / 0.56 | fails |
| `move_fade_crowd` | 309 | -0.71 | -0.91 | -0.94 | -0.48 | coin-flip -0.26 / 1.29 | fails |
| `move_fade_lvn` | 763 | -0.51 | -0.72 | -0.77 | -0.24 | coin-flip -0.34 / 0.83 | fails |
| `lvn_reject` (268) | 443 | -2.41 | -3.49 | -3.89 | -0.63 | coin-flip -2.26 / -0.91 | fails |
| `inflow_majors` (269) | 43 % of days | 0.78 | 0.97 | 0.71 | | always on 1.60; random timing 0.75 / 1.50 | fails |
| `inflow_carry` | 43 % of days | 0.20 | -0.57 | 0.20 | | always on 0.00; random timing 0.12 / 1.58 | fails |

Read: fading a move to the expected-move band loses before cost as well (-0.60, -0.48, -0.24), so on these ten coins a day's move to
1.5 expected sd tends to keep going, not come back; crowding and thin-volume zones do not change that. Rejection at thin-volume zones loses
mostly to the stop shape (coin-flip sides lose almost as much). Inflows into Hyperliquid time nothing: holding the majors all the time
beat the signal (1.60 against 0.78) and random timing is as good. No opposite rule is tried: none was registered. All three clusters are
closed; nothing goes to paper. Logs: reports/research/move_fade_20261119T114347Z.log, lvn_reject_..., hl_inflow_.... Trial count 256 to 259.
