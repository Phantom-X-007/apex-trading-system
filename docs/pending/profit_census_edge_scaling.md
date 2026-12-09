# Pending: forward trials for the profit census's top three edges, and the kill list (written 2026-12-09, before any forward data for them exists)

Status: proposal for the main agent and the owner. Lane A, docs only. Nothing here is wired, enabled or run; `docs/HL_EDGE.md`,
`apex/trials.py`, runners, targets, limits and `apex/live/oms_switches.py` are untouched. Evidence:
`docs/research/profit_census/PROFIT_CENSUS_2026-12-09.md` and `EDGE_SCALING_2026-12-09.md` (tools `apex/profit_census.py`,
`apex/edge_scaling.py`, `apex/edge_sleeves.py`).

Trial count: FT-1 and FT-2 are measurements of cost and capacity on the same targets (no new signal, no trial). FT-3 is one
cluster, one trial: **320 to 321** when the main agent merges it into HL_EDGE.

## FT-1 `pilot_core_capital_tiers`: the mainnet pilot's book at $100,000 and $1,000,000 on the forward ledger (measurement)

- **Why.** The census's capacity replay (`edge_scaling capacity`, ledger to 2026-12-09 00:00) found pilot_core makes x9.9 net
  dollars a day at $100k with the same 3.37 % max drawdown, every fill inside the recorded 20-level depth, and x95.6 at $1M with
  14.1 % of notional past it. The $1M figure is extrapolation. A forward record at size turns it into a measurement.
- **Rule.** The main agent adds two books by one ledger `registry` line (`ledger_verify.registry_problems`: add only), with the
  same `kind`, `targets` and `rule` as `pilot_core` and `equity` $100,000 and $1,000,000: `pilot_core_100k`, `pilot_core_1m`.
  They start flat at that line. The no-trade band and fees are the registry's.
- **Reported every week:** net $/day of each tier over pilot_core's on the same hours (the multiple), walked cost in bp of
  traded notional, the share of traded notional past the recorded depth, max drawdown, worst day.
- **Bar (fixed now, read once at 8 weeks and again at 26):** `pilot_core_100k`: multiple >= 9.0 and walked cost <= 10 bp;
  `pilot_core_1m`: multiple >= 8.0, walked cost <= 20 bp, past-depth share <= 15 %. A tier that misses its bar sets the honest
  ceiling one tier down. Passing says the book can hold that size; it says nothing about whether the book has an edge.
- **Weak points.** The ledger's walk past the recorded depth prices the rest at the last level (optimistic), so the past-depth
  share is reported beside the cost; no permanent impact of our own orders on later hours; the venue's `perpMaxPositionRejected`
  is not simulated. A larger book on paper does not move the market; a real one would.

## FT-2 `hype_hedge_sliced_entry`: the HYPE spot/perp hedge entered in 24 hourly slices (measurement)

- **Why.** On 542 recorded hours (2026-11-05..12-09), a $1M hedge (buy spot `@107`, sell perp `HYPE`) costs a median 55.1 bp one-shot
  (86 % past recorded depth) and 15.6 bp in 24 hourly slices (1.7 % past it), fees included. The hedge is built once, so entry
  cost is its capacity.
- **Rule.** `python -m apex.edge_scaling hedge-entry --tape data/hl/tape --days-from 2026-12-10` (tape days from 2026-12-10 only,
  none of which exists as this is written), sizes $100k / $1M / $5M, slices 1 / 6 / 24, the code at this commit.
  The child-order plan is `apex/edge_sleeves.sliced_entry` (24 children an hour apart, deterministic ids, a reduction at once).
- **Bar (read at 28 recorded days):** $1M in 24 slices: median <= 20 bp and p90 <= 30 bp, past-depth share <= 5 %. $5M in 24 slices
  is reported, not judged.
- **Weak points.** The book is assumed to refill between slices (HL re-quotes within seconds; not measured here); a hedge on mainnet
  needs the unified account (GROUND_TRUTH 1.1), and today hl_shadow refuses HYPE as non-canonical spot (owner step 1 below).

## FT-3 `carry_trend_equal_risk`: trend as the crash leg of the carry core (one cluster, one trial, forward only)

- **Why.** Every trend book's forward profit was BTC beta in a 41 % fall (alpha <= 0), and bayes_band lost in 2025 with no causal
  gate curing it, so trend is not registered here as an alpha. Its forward correlation with the hl_shadow carry book was -0.41
  (15 common days; a measurement, not evidence). The question is whether it lowers the carry core's drawdown at a small cost in
  Sharpe. Every historical date of both has been seen, so the test is forward only.
- **Rule (math spec in `apex/edge_sleeves.py`):** two sleeves, the hl_shadow `carry` book (binance_carry, `carry_daily.parquet`) and
  `ts_trend` (`trend_daily.parquet`), each at its own recorded daily net. Weight of sleeve i on day t = (1 / s_i) / sum_j (1 / s_j),
  s_i the sd of sleeve i's daily net over the 30 days ending t - 1 (at least 10), equal weights before that
  (`equal_risk_weights`). Combined daily return = sum_i w_i r_i (`combine`). No extra cost: each sleeve's own trades already pay.
  The record starts on the first UTC day after the main agent wires it; days before are not part of it.
- **Control.** The same combination with ts_trend's daily series replaced by a block-shuffled copy (block 7, 20 draws), same weights
  rule.
- **Bar (read once at 26 weeks):** combined max drawdown below carry's alone on the same days, AND combined Sharpe >= carry's alone
  minus 0.2, AND combined Sharpe above the control's 80th percentile. DSR at `REGISTRY_TRIALS` (321 after merge) reported.
- **Weak points.** Both sleeves are scored by hl_shadow, which today is frozen for the HYPE-dependent books (not for `carry` or
  `ts_trend`, which kept scoring); a regime with no crash gives trend nothing to hedge and the bar will likely fail on Sharpe.
- **Prefix proof.** `tests/test_edge_sleeves.py`: rewriting or shuffling every row after day k leaves the weights through day k + 1
  and the combined returns through day k bit-for-bit unchanged (`prefix_sha256`).

## Kill list (for the main agent; each item names what to switch off and what it saves)

Evidence: `PROFIT_CENSUS_2026-12-09.md`, as of 2026-12-09. A kill stops scoring or running a book; it never deletes its record.

1. **30 structurally dead lab cells** (`state/tape_lab`, `state/fwd_desk`: every 1-hour hold and the 4-hour holds whose turnover
   x 7 bp exceeds 167.8 bp a day, the best gross any of the 108 cells has shown). No signal seen could pay their cost; their t_net is
   -6 to -16. Stop scoring them at their next tick; keep the 24-hour cells to their registered 28/56/112/182-day looks (fewer looks
   also keeps the lab's t 3.9 family bar honest for the cells that remain).
2. **Duplicates:** `weekend_nh` (= `weekend_fade`), `full_stack_n` (= `full_stack_m`), `pm_core_n` (= `pm_core_m`), `pm_core_slow`
   (= `pm_core_b`), identical day for day; and the scalings `multi_20`/`multi_30` (of `multi_10`), `core_turbo_20`/`core_turbo_30`
   (of `hl_core`). Keep one per series; they add nothing but count as "more books positive".
3. **The twin statarb family:** the `twin_exec` paper loop (a websocket loop with 5,000 reconnects; -$102 on $10k in 20 days, t -2.14)
   and its 7 shadow variants (`twin_tape`, `twin_maker`, `twin_tight`, `twin_gated`, `lever_gated`, `twin_gap`, `lever_gap`): 0 of 8
   positive. Stop the loop; keep scoring one variant (`twin_tape`) if its registration owes a look.
4. **`premium_fade`:** -21.3 % in 31 days, max drawdown 21.3 %, the census's worst book. Take it out of any stack that sizes it; keep
   scoring it to its registered verdict.
5. **High-gear turnover:** `stack_omni` (588x a year, Sharpe 1.47 on paper at mid + 6.5 bp, modelled impact 21 % a year at $10k)
   and the 5x carry of `stack_core` (391x, -13.9 % from peak, a tripped day stop on 2026-12-05). Retire `stack_omni`'s paper runner;
   for `stack_core`, the owner decides whether the testnet copy keeps 5x (14C already said: right-size to evidence).
6. **LOSING books owed a verdict, not killed here:** `xs_ml_net` (already fails its gates), `lab_robot_momentum`, `superatr_breadth`,
   `lab_scalper_dd`, `xyz_carry`, `night_fade`: n >= 20, net < 0, alpha t < 0. Read them at their registered looks; no new variant of
   them on these dates.

## Owner asks (decision-ready; the numbers are in EDGE_SCALING_2026-12-09.md)

1. **Unfreeze the books (no money, P0).** HL's native HYPE is refused as "non-canonical wrapped spot" (W53 rule,
   `CANONICAL_SPOT_ONLY`), so 37 hl_shadow books and every stack runner's targets have been frozen since 2026-11-30. Approve
   treating HYPE as canonical for the spot identity check (Lane B, `apex/risk_guardrails.py`) or letting hl_shadow's paper scoring
   skip the rule. `docs/pending/W62_FORWARD_BOOKS_FIX.md` section A has the code path.
2. **An always-on recorder (no money).** The Tokyo server approved in principle on 2026-11-28, or the PC kept on. It unblocks
   `carry_sameday`, whose same-day signal is the largest Sharpe lever found (x4.2 dollars a day at a fixed drawdown on seen dates).
3. **Approve FT-1 and FT-2 (paper, no money)** and the ledger registry line for FT-1 (main agent).
4. **Real capital: wait.** No book is distinguishable from zero; pilot_core has already failed its registered worst-day rule
   (-3.18 % < -3 %). If the owner arms anyway at $100,000: this window's record is +$220 a day, max drawdown $3,370, worst day
   -$3,180, t 0.96, most of the profit from one coin (WLFI).
