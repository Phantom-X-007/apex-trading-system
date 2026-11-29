# Registration: `lead_lag_maker_c243`, cluster 243's chosen variant re-costed at maker fees on the real hourly panel (one study; the main agent merges it and raises the count)

Written 2026-11-29, **before any maker-cost number of this study was computed on real data.** Track F #7 (`docs/APEX_MASTER_STRATEGY.md` section 14C, row C `lead_lag`: "real before cost,
negative after; **(5)+(6)** same cure: maker-only alt entries on a BTC move"). Code: `apex/lead_lag_maker_study.py`; tests `tests/test_trackf_bugs_leadlag_archives.py` (synthetic data only).
Research only: `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. It places nothing and reads no key.

## What it tests

Whether cluster 243's BTC -> alt lead-lag, which was positive before cost and negative after 4.5 bp a side, survives when each side costs the **Hyperliquid base-tier maker fee**
(1.5 bp, GROUND_TRUTH section 1.2) instead of the taker fee. The signal, sizing, hold and replacement rule are **not touched**: only the per-side cost on turnover changes.

## What is already known (disclosed before the run, so nobody can say it was a surprise)

`reports/lead_lag_243.json` (cluster 243, FAIL) chose **k = 3, H = 6** on build (2024-25) and read it once on the held periods:

| period | gross Sharpe (no cost, no funding) | net at 4.5 bp a side + funding | net at 9 bp |
|---|---|---|---|
| test (2020-23) | +0.565 | -0.007 | -0.56 |
| y2026 (2026-01..10) | **-0.095** | -0.843 | -1.595 |

So the held data is **not fresh** for this variant: it has been read once at taker cost. This study re-reads the same dates at lower cost. That is allowed by 14C move (5) ("fix
execution where the book keeps less of the edge than the research"), but it means the result can only ever be a *licence to measure fills*, never evidence to trade (see "What a pass would mean").

**Prediction, written before the run:** y2026 FAILS at every fee, because its gross Sharpe is already -0.095 (no fee, including a negative one, can lift it to the 0.5 bar), and funding
is paid whatever the order type. test (2020-23) may improve but is not expected to reach 0.75: its entire gross edge is a Sharpe of 0.565 before funding.

## Data

- **Panel:** `data/lab/build` (2024-01..2025-12), `data/lab/test` (2020-01..2023-12), `data/lab/y2026` (2026-01..2026-10, warmed on build's last three months, scored from 2026-01-01 as
  `strat_lab.load_scored` does): Binance USDT-M perpetual hourly bars, BTC plus the alts each period holds (the run read 31, 14 and 20 files; this line first said "19 alts", which was wrong and is corrected after the run, see "Result"; no
  rule depends on the count). This is the panel cluster 243 itself used. `data/hourly/hours/` holds only BTCUSDT and ETHUSDT
  closes, which cannot carry a BTC -> alts study, so it is **not** the panel; it is named here so the choice is on the record.
- **Funding:** Binance per-settlement funding as `bayes_v2.funding` reads it (`data/funding_early`, `data/funding`), charged on what is held at each settlement, in every scenario but "gross".
- The data root is a parameter (`--data-root`); the run records the root and the hash of the first and last bar it read.

## The rule (nothing new in the signal)

`apex.lead_lag`'s own pure functions, imported and not copied: `features` (BTC hourly move vs the 720 h before it; beta and expected catch-up per alt; 40 % vol scale capped 2x),
`trigger_hours` (|BTC move| > k x the 720 h sd, itself excluded), `book_weights` (hold H hours, a new trigger replaces the book), `daily_pnl` (decided at close t, filled at open t+1, turnover cost,
funding). **k = 3.0, H = 6.** No grid, no other k or H, no other fee. The other five variants of 243's grid are not run.

## Scenarios (per side, on turnover; funding charged in all but the first)

| Name | bp / side | Funding | Role |
|---|---|---|---|
| `gross` | 0 | no | the signal's raw edge (reproduces 243's "gross" column) |
| `taker` | 4.5 | yes | 243's own cost: reproduces 243's reported Sharpe, as a check on this code |
| `maker` | **1.5** | yes | **the verdict scenario** |
| `vip_maker` | 0.0 | yes | information only: needs a volume tier APEX does not have (GROUND_TRUTH: only the base tier is used) |

Also reported for each scenario, on each period: Sharpe, annual %, max drawdown, annual turnover (x capital), and the **break-even fee**: the per-side bp at which net P&L (funding included)
is exactly zero (`(gross P&L after funding) / (turnover)`), which says how much adverse selection a maker order can afford before the idea is dead.

## Cost-model limit (stated before the run, binding on how the answer is read)

The fee-only model fills every resting order at the open of the bar after the decision, as the taker model did. Hourly bars cannot show queue position, missed fills, or the drift while a
post-only order waits; and orders sent right after a 3-sigma BTC move are exactly the ones passive fills are most adverse for (docs/pending/maker_46_243.md). So **`maker` and `vip_maker`
are upper bounds on the net result.** A real maker fill rate below 100 % can only lower them.

## The bar (the verdict scenario is `maker`)

All of, on **both** test and y2026 (cluster 243's own bar, plus lateness):
1. Sharpe >= 0.75 on test and >= 0.5 on y2026;
2. above the random-time control's 95th percentile on each;
3. Sharpe > 0 at **double the maker cost** (3 bp a side) on each;
4. Sharpe > 0 with the decision **one bar late** (weights shifted one hour) on each.

**Control:** 200 draws per period, each placing as many trigger hours as the real rule has in the scored window at random hours (with a 360-hour history), and taking the same residual trade with
the same sizing, hold, maker cost and funding. Seed `243_100 + i` (+ 10,000 for y2026). Same construction as cluster 243's control.
**Build (2024-25)** is where the variant was chosen; it is reported for information and is not part of the bar.

## What a pass would mean, and what a fail does

- **A pass** (not expected) would mean only: the signal's edge is large enough relative to a maker fee to justify measuring real maker fills, i.e. running the already-registered tape study
  `maker_46_243` (docs/pending/maker_46_243.md) once the tape has 56 days (about 2027-01). It would **not** be evidence to trade, because the held dates are not fresh and the fill model is an upper bound.
- **A fail** closes the fee route for k = 3, H = 6. It does not reopen the grid: no other threshold, hold, fee or venue is tried under this registration, and 243's own registration
  (HL_EDGE, "no other threshold, rank cut, hold, entry delay or sign is tried") stays standing. The H3 market-making route (Hyperliquid maker rebates as the edge, not the cost) is a different
  question with a different registration (`leadlag_mm`, cluster 273).
- Whatever prints is written to `reports/lead_lag_maker_c243.json` and `.md` unedited.

## One study

One study, one re-registration of an existing cluster's cost (not a new signal). Trial count: unchanged by this file; the main agent decides whether it raises `REGISTRY_TRIALS`
(`apex/trials.py` is protected and is not touched here).

---

## Result (appended 2026-11-29, after the run; everything above this line was written before it, bar the one corrected panel-size sentence)

Command: `python -m apex.lead_lag_maker_study run --data-root C:/Users/User/apex-trading-system/data` (the PC's `data/`; the run took 12 s). 200 control draws per judged period.
Data read (`data` block of the report): build 2024-01-01..2025-12-31, 17,544 BTC bars, 31 files (BTC close sha256 `b1c35c0d...e9df6`); test 2020-01-01..2023-12-31, 35,064 bars, 14 files
(`c37c956c...c51137`); y2026 2025-10-01..2026-10-31 (warm-up from 2025-10-01, scored from 2026-01-01), 9,480 bars, 20 files (`af571b2d...139cd9`).

**Reproduction check passed:** the `taker` scenario gives test -0.007 and y2026 -0.843, equal to `reports/lead_lag_243.json` (and build -0.37 = its recorded -0.374). This code is cluster 243's.
**Causality check passed:** the decision weights through 2021-12-31 12:00 hash identically (`a7e96cc1...a0b84d`) after every later bar is shuffled in time, and the weights after the cut changed.

| Sharpe | gross (0 bp, no funding) | taker 4.5 | **maker 1.5** | vip_maker 0 | maker, 2x cost (3 bp) | maker, 1 bar late | control p95 / median (maker) | break-even fee (bp/side) | turnover x capital / yr |
|---|---|---|---|---|---|---|---|---|---|
| build 2024-25 (information only) | +0.11 | -0.37 | -0.06 | +0.10 | -0.21 | +0.17 | not run | 0.98 | 130 |
| **test 2020-23** | +0.56 | -0.01 | **+0.36** (+4.18 %/yr, max DD -13.4 %) | +0.55 | +0.18 | **-0.47** | 0.56 / -0.26 | **4.44** | 142 |
| **y2026** | -0.10 | -0.84 | **-0.34** (-3.75 %/yr) | -0.09 | -0.59 | -0.66 | 0.95 / -0.76 | **-0.55** | 183 |

**Verdict: FAIL, 1 of 8 checks.** Only "test: Sharpe > 0 at double the maker cost" holds. Test: 0.36 is below the 0.75 bar, below the control's 95th percentile (0.56), and negative one bar late (-0.47).
y2026: negative at every fee including zero, so the prediction made above stands; its break-even fee is **negative (-0.55 bp)**: before any fee, price plus funding on what this rule held lost money in 2026.

What it says, without softening:
- A maker fee recovers about **+0.37 Sharpe on 2020-23** (taker -0.01 to maker +0.36) and **+0.50 on 2026** (-0.84 to -0.34). That is the whole size of the fee route, and it is an **upper bound** (fee-only model, every order filled).
- On test the real maker Sharpe (0.36) is above the random-time control's median (-0.26) but **below its 95th percentile**: at maker cost, random trigger hours reach as high as the rule's. The timing does not show an edge beyond the residual trade itself.
- The break-even fee on test is 4.44 bp a side, essentially the taker fee: the rule earns what a taker pays and nothing more, so a maker fill rate or adverse selection costing more than about 2.9 bp of the 4.44 would erase the maker gain (4.44 - 1.5).
- One bar late flips the sign (-0.47 test): the catch-up is an hour-scale effect that a resting order that waits for its fill would partly miss.
- Nothing here is evidence to trade. The held dates were already read once at taker cost. The fee route for k = 3, H = 6 is closed; no other threshold, hold, fee or venue is tried under this registration.
  The `maker_46_243` tape study is not triggered by this result (a pass was the licence for it).
