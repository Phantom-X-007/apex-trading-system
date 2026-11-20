## `factor_loop`: a model proposes factor formulas, cluster 266's harness scores them, the scores go back (provisional cluster per round, registered 2026-11-20 before any of it was run)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/factor_loop.py`, tests `tests/test_factor_loop.py`. Written in the cloud, which has no data and no network, so nothing has been run against real prices and no model has been called.

**What was done before.** Cluster 266 (`factor_zoo`, section 98) scored the vendored libraries' fixed formulas on the Binance perp universe. The idea mill (`apex/idea_mill.py`) proposes strategy ideas in words and runs no test. Neither lets a model write a formula, see how it scored and write a better one. This is the loop Microsoft's RD-Agent runs, on APEX's own harness. It is not a second pass at 266: no vendored formula is re-scored, and 266 keeps its verdict.

**What it tests.** Whether a model that sees only development scores can propose formulas that clear the same bar as the vendored libraries, after paying for every formula it tried.

**The rule** (`apex/factor_loop.py`, every number a named constant there):
- **Proposer.** The idea mill's client (abliteration.ai, key from `idea_mill._key()`, never printed or logged). Each round asks for N factors (default 8, at most 12) as `{name, expr}`. At most 4 rounds (`MAX_ROUNDS`; a larger request is cut to 4). The brief holds formulas and development Sharpe figures only: no position, wallet, key or holdout figure. Rounds after the first send the 8 best and 3 worst scored formulas and the last refusals, and ask the model to mutate the best.
- **Language.** A formula is parsed with `ast.parse(mode="eval")`, checked against a node whitelist (BinOp + - * /, unary minus, Call, Name, numeric Constant), a column whitelist (open, high, low, close, volume, funding, and oi only if cached daily open interest exists) and an operator whitelist (`ts_mean`, `ts_std`, `ts_rank`, `delta`, `rank`, `zscore`, `corr`, `log`, `abs`, `sign`), then evaluated by a walker over those nodes. There is no eval, exec, compile or getattr. Windows are whole-number literals, 2 to 60 (`delta` from 1, so a formula cannot read the future); at most 240 characters, 60 nodes, depth 9. Operators are the vendored `apex/vendor/vibe_zoo/base.py` functions that the alpha101 files call; `log`, `abs`, `sign` are numpy's as those files use them (`zscore` is base's own and alpha101 does not call it).
- **Harness.** Cluster 266's, unchanged: `factor_zoo.sized` (long the top third and short the bottom third of the 50 most traded perps, inverse volatility, costs and funding as cluster 57, the book at 10 % volatility), development 2022-03-01 to 2024-12-31. The panel is cut at that date before any formula sees it. Every factor rebalances every 5 days (the model does not choose a horizon).
- **Pass, in development.** Sharpe above 0.75, still above zero one day late and at double cost, the random-signal control at or below zero, the firm's gates with the deflated Sharpe, and the Bonferroni test below.

**Trials and the multiple-testing correction.**
- A factor is a trial when it reaches the harness (scored, under 200 days of returns, or failed while evaluated). A formula refused as text, or a repeat of one already tried (compared after `ast.unparse`), never ran and is not counted.
- Each round is **one cluster** with its own line in the report (`clusters`: factors scored that round, the running count, the best formula). Its deflated Sharpe uses `FIRM_TRIALS` plus **every factor scored so far in the run**, this round's and the earlier rounds', since a round mutates the last one's best and the rounds are not independent.
- **Bonferroni** on the same count: a factor's one-sided p for a positive daily mean must be under 0.05 over the factors scored in the run.
- The final verdict recomputes both at the final count, so a factor is judged at the count it earned after the last round. The run adds `rounds_run` clusters to the cluster count and `factors_scored` to the trial count used by the deflated Sharpe; the main agent should raise both by what `reports/factor_loop.json` records (`rounds_run`, `factors_scored`, `trials_counted`).

**The control.** The same random-signal placebo as 266 (30 seeded draws on the same book and rebalance days). A pass needs the factor above a random signal's Sharpe, which 266 states as the control at or below zero.

**The bar.** As above. Reported and never gated: the factor's maximum drawdown and PSR.

**The holdout.** 2025-01-01 to 2026-09-30, locked. `--open-holdout` opens it **once, for the one passing factor with the highest development deflated Sharpe, and for nothing else**; it refuses when nothing passed, and it refuses a second opening under this registration. The opening is recorded in `reports/factor_loop_holdout_opened.txt` before the holdout is read. Survival is 266's: Sharpe above 0.5, above zero one day late and at double cost. A second run of the loop on fresh model replies needs its own registration (the first run's factors stay in the trial count) and its own holdout decision; this registration does not authorise it.

**Known weaknesses.** A model with no memory of the holdout can still reproduce well-known factors it has seen published, so a pass is a reason to look, not an edge. Development reuse across rounds is what the count pays for, and a large count may leave nothing able to pass, which is a valid result. Open interest only enters if daily Binance metrics are cached under `data/metrics/`; otherwise the prompt does not offer it.

**Passing changes nothing traded.** A holdout survivor earns a paper registration, and any order path is the owner's decision. One cluster per round.
