# Pending registration: allocator in shadow mode (forward test)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/fund/alloc_shadow.py`, tests `tests/test_alloc_shadow.py`.

**What it tests.** Whether two account-level limits, applied across the live added sleeves (trend, ml, macro, bayes_band), lower drawdown without costing return, against the fixed shares stack_max uses now (1.0 each, bayes_band at STACK_BAND_WEIGHT 0.12).

**The rule.** Each tick, from the books' approved shares:
1. `clone_guard.guard`: books whose daily returns correlate 0.90 or more over 60 days (complete link, 10 shared days at least) count once: the group's gross share is cut to its largest member's.
2. Account net cap: sum each coin's signed weight across all books. If net crypto passes NET_CRYPTO_CAP or net xyz passes NET_XYZ_CAP (stack_exec, 0.10 each), the books pushing the net that way are scaled by one common factor until it sits at the cap. Books pulling the other way are left alone. It only ever lowers a share.

It writes `state/fund/alloc_shadow.json` and keeps each day's first tick in `state/fund/alloc_shadow_log.json`. Nothing trades differently: no live path reads either file.

**The control.** The fixed shares, scored on the same days from the same daily files: `python -m apex.fund.alloc_shadow score` (return, max drawdown, Sharpe on 365 days, worst day, for both series). A day's weights are the first tick logged that day, applied to that day's return.

**The bar.** After 8 weeks of logged days: PASS if the shadow's max drawdown is lower than fixed's, and its total return is no more than 10 % below fixed's (shadow >= fixed - 0.10 x |fixed|, a relative tolerance). Otherwise FAIL. Before 8 weeks the score reports NOT YET.

**The holdout.** The forward days only. No backtest of this allocator was read before registering; `replay()` exists for tests and holds today's legs fixed, so it is not evidence.

**One cluster.** One trial: shadow against fixed, 8 weeks. The guard and the cap are not scored apart; if the bar is missed no part is kept on a post-hoc look at which half helped.

Not decided here: promoting it. A pass would be a proposal for the owner to confirm, as with any other book.
