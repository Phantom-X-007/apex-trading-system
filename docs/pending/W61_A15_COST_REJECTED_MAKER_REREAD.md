# W61 A15: maker-only re-read of the idea families rejected for cost (F7b), pre-registration

- **Wave / track:** Wave 61 A15, Pure Lane A. Closes audit item F7b of `docs/pending/W61_RESEARCH_GAP_AUDIT.md` ("no code or registration
  enumerates the REJECT families whose rejection reason was cost, or re-runs any on the maker kernel").
- **Status of this file:** committed **before** any real-data run of the rules below. Nothing in sections 1-6 may change after the run; the
  result is appended in section 7 only.
- **Proposed trials:** 4 (one per re-run family, section 3). `REGISTRY_TRIALS` stays 320 in this PR; the main agent raises it on merge
  (`docs/HL_EDGE.md` and `apex/trials.py` are not edited here).
- **Code:** `apex/cost_rejected_maker_reread.py`; tests `tests/test_cost_rejected_maker_reread.py` (synthetic only).

## 1. Which families: a machine-read filter, not a hand pick

`docs/idea_triage.csv` has 39 `REJECT` families. A family counts as **cost-named** when its `reason` cell matches, case-insensitively,
`\bcosts?\b | \b13 bp\b | \btaker\b | \bslippage\b | cost wall` (`COST_PATTERN` in the module). That gives 9 families. Each is then put in
one of four buckets, fixed here before any price is read:

| Family | Triage reason (cost words in bold) | Bucket | What this PR does |
|---|---|---|---|
| `round_numbers` | "1-24 h holds against **13 bp** ..." | `ALREADY_MAKER_RERUN` | Cites `docs/pending/round_numbers_maker_only.md` (Wave 26-A, post-only adverse-selection fills): **FAIL**, gross test Sharpe -4.16, maker -4.74. Not re-run: that registration was read. |
| `volume_jam` | "nothing forces the release, and **costs** come first" | `RERUN_ON_MAKER_KERNEL` | Rule V below |
| `higher_moments` | "the hourly forms add the **cost wall**" | `RERUN_ON_MAKER_KERNEL` | Rule M below |
| `aftershock_decay` | "4-12 h holds at **13 bp**; thresholds chosen freely" | `RERUN_ON_MAKER_KERNEL` | Rule A below (parameter-free Omori threshold, answering "chosen freely") |
| `cme_settlement` | "a one-hour trade on BTC at **13 bp**" | `RERUN_ON_MAKER_KERNEL` | Rule C below. `docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md` folded it into S3, but none of S3's 11 sessions is the CF BRR window, so it was never measured |
| `delist_last_minutes` | "**cost and slippage** take any bounce, and a halted market cannot be exited" | `NOT_RERUNNABLE` | The trade is spot, 30 minutes before a halt: an hourly perp bar cannot place it, and a bar trade-through fill on a book that halts is not a fill. Blocker: minute spot tape around delisting halts (none in `data/`). |
| `contract_spec_changes` | "effects are below **cost**; the notices are not parsed" | `NOT_RERUNNABLE` | No event list exists (notices for tick/lot/fee changes are not parsed). Blocker: a notice parser for spec changes over `data/notices`. Cost is also not the binding reason (no counterparty). |
| `margin_rules_misread` | "Contradicts the rules ...; the trades are 4-24 h **taker** trades" | `COST_NOT_BINDING` | The premise contradicts Binance's tier rules; a cheaper fill cannot repair a false premise. |
| `builder_vol_spill` | "No mechanism, 5x leverage on a 4 h **taker** trade" | `COST_NOT_BINDING` | No mechanism; the generator's own review called it spurious. |

The 30 other REJECT families name no cost; they are out of scope ("re-read only those rejected for cost", 14C E).

## 2. Data, fills, costs (shared by every rule)

- **Bars:** Binance USDT-M perp 1-hour bars, `data/lab/test` (2020-01-01..2023-12-31, 14 coins: the **judged** period) and `data/lab/build`
  (2024-01-01..2025-12-31, 31 coins: information, and the sign check of clause 2). `data/lab/y2026` is refused by name and never read
  (`ClosureError`), as in Wave 40-G and the S3 study. No holdout is opened by this PR.
- **Funding:** `data/funding_early` + `data/funding`, charged to whoever holds the bar ending at the settlement (`hour_season.bar_funding`).
- **Fill model:** the Wave 40-G post-only kernel `apex.sweep_14c_closure_engine.maker_kernel(fill="bar_queue")`, unchanged: a buy rests at
  `open x (1 - half spread)` and fills only if the bar **trades through** it (low below the level); a touch is not a fill; an entry that does
  not fill is cancelled and re-posted next bar while the target holds; an exit that does not fill is a **forced taker exit at the close**.
  No mid fills. Half spread 1 bp.
- **Fees (per side):** verdict scenario `maker_queue` = HL base-tier maker **1.5 bp**, taker 4.5 bp on forced exits
  (`docs/GROUND_TRUTH.md` 1.1). Reported, never judged: `gross` (certain fill, 0 bp), `taker` (certain fill, 4.5 bp, the original rejection),
  `maker_upper_bound` (certain fill, 1.5 bp: the fee-only bound), `maker_queue_double` (3.0 bp maker, 9.0 bp forced taker), and
  `maker_queue_zero_fee_HYPOTHETICAL` (0 bp maker). **No cheaper HL perp tier is verified in the repo** (GROUND_TRUTH 1.1: "Per-tier schedules
  are not in the repo"; `venue_profiles.py` marks hyperliquid fees unverified), so the 0 bp line is hypothetical and never a verdict.
- **Book:** each coin's position is `sign x 1` while its rule holds it; the book divides by the number of coins present that bar (the
  `hour_season` 1/N convention). Daily P&L by UTC day of the bar open; Sharpe annualised `sqrt(365)` over every day of the period.
- **Timing:** a rule reads bar `t` only after it closes; the position it sets is held from bar `t+1`'s open. "One bar late" holds it from
  `t+2`.

## 3. The four rules (every constant fixed here)

Notation per coin: `r_t = C_t / C_{t-1} - 1`; trailing windows end at `t` and include it unless marked `t-1`.

- **Rule V, `volume_jam` (traffic_bottleneck).** Jam at bar `t` if `V_t >= 2.0 x median(V_{t-168..t-1})` **and**
  `(H_t - L_t) / O_t <= q20(range_{t-168..t-1})` (20th percentile). Direction `d = sign(C_t / C_{t-24} - 1)` (the trend the jam releases
  into); `d = 0` skips. Hold `d` for bars `t+1..t+HOLD`. A new jam on the same coin restarts the hold with its own sign.
- **Rule M, `higher_moments` (skew_collapse / kurtosis_shock).** Over the last 24 returns `r_{t-23..t}`: sample skew `S`, excess kurtosis `K`.
  Event if `|S| >= 1.5` **and** `K >= 3.0`. Position `-sign(S)` (lottery fade: a right-skewed tail is sold, a crash tail is bought) for bars
  `t+1..t+HOLD`.
- **Rule A, `aftershock_decay` (omori_tail).** Shock at bar `s` if `|r_s| >= 4 x std(r_{s-168..s-1})`. At the close of `s+3`, activity ratio
  `A = mean(|r_{s+1}|, |r_{s+2}|, |r_{s+3}|) / |r_s|`. Omori's law with `p = 1, c = 1` expects `K_omori = mean(1/2, 1/3, 1/4) = 0.3611`.
  If `A > K_omori` (decaying slower than Omori: the shock continues) hold `sign(r_s)` for bars `s+4..s+3+HOLD`. No free threshold.
- **Rule C, `cme_settlement` (cme_settlement_convergence, re-stated).** BTC only. Event bar: the 1-hour bar that starts at **15:00
  Europe/London** on the **last Friday** of each month (14:00 UTC in BST, 15:00 UTC in GMT): the CF Bitcoin Reference Rate window CME
  futures settle to. Direction is the sign of BTC's mean open-to-open return over the event bars of `build` (the learn window); on `test`
  the book holds that sign for the event bar only. Build is the learn window here, so clause 2 does not apply to C.

`HOLD = 6` hours is the verdict variant for V, M and A (the middle of the 4-12 h the triage named). Holds `{3, 6, 12}` are run only for
PBO (clause 7); the verdict never switches to the best of them.

## 4. Pass bar (verdict scenario `maker_queue`; a rule passes development only if every clause holds)

1. Test Sharpe `>= 0.75`.
2. Build Sharpe `> 0` (sign holds on the second sample; V, M, A only).
3. Test Sharpe `> 0` at `maker_queue_double`.
4. Test Sharpe `> 0` one bar late.
5. Test Sharpe `>` the 95th percentile of 40 random-timing controls (each coin's same number of events at uniformly random bars it is
   present, its own signs shuffled, same hold and fills). Run only when clause 1 holds; otherwise clause 5 fails (a book under the bar fails,
   and controls cannot change that).
6. At least 100 events on test (`PORTFOLIO_GATES` minimum). Rule C has about 48 test events, so **C cannot pass clause 6 by construction**:
   it is measured because the stance asks for the re-read, and its number is information only.
7. PBO (CSCV, 16 blocks, over the three holds, daily `maker_queue` P&L on test) `< 0.5`. Not defined for C (one variant).

Reported with every verdict: DSR at the firm `REGISTRY_TRIALS` (`apex.trials`) and the firm cross-trial Sharpe variance (the S3 study's
`FIRM_VAR_SR_365`), PSR, gross and break-even maker fee, entry fill rate, forced-exit share, adverse-selection markout. A development pass is
**not** a promotion: it would earn a separate holdout registration (y2026) and a forward record.

## 5. Causality proof (every rule)

`prefix_sha256` of every decision made at bars up to a cut (event signs through the cut, positions through cut + 1, the position the cut's
close sets) equals itself after every bar after the cut is **mirrored** (prices reflected about the cut's close, `P' = P_cut^2 / P`, so
every later return changes sign; volume x 3); the post-cut decisions must change; and the perfect-foresight negative control (sign of the
next bar's return, decided at this bar) must change its prefix hash (the proof catches a leak). The rule fed the next bar is also run and
reported. Rule C's direction uses `build` only and is a constant on `test`.

*Amended before any real-data run (same PR, second commit): the first draft hashed positions only through the cut, which cannot see a
one-bar leak (the position at the cut is set at the previous close), and rescaled prices x 1.37, which does not flip a return that was
already up. Neither change touches a rule, a constant or a bar.*

## 6. Run

`python -m apex.cost_rejected_maker_reread run --data-root C:/Users/User/apex-trading-system/data --out C:/Users/User/apex-trading-system/reports/cost_rejected_maker_reread.json`

## 7. Result (appended 2026-12-04, after the run; sections 1-6 were committed at `0252a1be` and amended pre-run at `a99c65ab`)

Run from this branch on the PC data; report saved to the PC's `reports/cost_rejected_maker_reread.json` (gitignored; sha256
`8eff7275b841f910caefbb4d390f2f78f375b920be70ec2e0c1b73fd6c662cad`). Test = `data/lab/test` 2020-01..2023-12, 14 coins; build =
`data/lab/build` 2024-01..2025-12, 31 coins. `y2026` not read. DSR at 320 trials is 0.00 for every book.

**Causality proof (test, cut 2021-12-31 12:00): passes for V, M and A.** Prefix equal after mirroring the future; post-cut decisions
changed; the perfect-foresight control changed its prefix every time. The rule fed the next bar changed its prefix for V, not for M or A at
this cut (reported; not a clause).

Sharpe (daily, `sqrt(365)`), verdict scenario in bold:

| Rule | period | gross | taker 4.5 | maker fee-only bound | **maker queue 1.5** | queue 2x cost | queue 0 bp (HYPOTHETICAL) | one bar late | events (entries) | break-even maker fee |
|---|---|---|---|---|---|---|---|---|---|---|
| V `volume_jam` | test | -0.56 | -0.74 | -0.62 | **-0.76** | -0.82 | -0.70 | -0.60 | 122 (109) | -17.9 bp |
| | build | +0.27 | -0.01 | +0.18 | +0.06 | -0.03 | +0.16 | -0.11 | 144 (138) | +2.5 bp |
| M `higher_moments` | test | +0.61 | +0.25 | +0.49 | **+0.37** | +0.25 | +0.49 | -0.13 | 62,438 (5,792) | +6.2 bp |
| | build | -0.75 | -1.06 | -0.85 | -0.97 | -1.08 | -0.87 | -0.43 | 47,155 (4,870) | -13.0 bp |
| A `aftershock_decay` | test | +0.81 | +0.65 | +0.76 | **+0.72** | +0.66 | +0.77 | +0.64 | 748 (659) | +20.9 bp |
| | build | -0.73 | -0.86 | -0.77 | -0.83 | -0.87 | -0.78 | -0.77 | 698 (624) | -26.1 bp |
| C `cme_settlement` (BTC) | test | -0.19 | -0.48 | -0.28 | **-0.40** | -0.49 | -0.31 | +0.09 | 48 event bars | -5.1 bp |

Fill model on test (maker queue): entry fill rate 0.96 / 0.97 / 0.98 / 0.98, forced taker exits 3.7 % / 2.6 % / 1.5 % / 4.3 %, adverse
selection of filled entries 7.1 / 2.5 / 2.5 / 1.3 bp (V / M / A / C). PBO over holds {3, 6, 12} h on test: V 0.80, M 0.95, A 0.62. Hold
Sharpes on test: V -0.47 / -0.76 / -0.83; M +0.39 / +0.37 / +0.07; A +0.24 / +0.72 / +0.98. Rule C learned **short** on build (24 event
bars, mean -30.7 bp) and the test event bars averaged **+6.5 bp** (t 0.42): the sign did not carry.

| Rule | clauses failed | Verdict |
|---|---|---|
| V `volume_jam` | 1, 3, 4, 5, 7 | **FAIL** (gross negative on test: no fee fixes it) |
| M `higher_moments` | 1, 2, 4, 5, 7 | **FAIL** (test +0.37 < 0.75; build -0.97; one bar late negative; PBO 0.95) |
| A `aftershock_decay` | 1, 2, 5, 7 | **FAIL** (test +0.72, just under 0.75; **build -0.83**: the sign does not hold on the second sample) |
| C `cme_settlement` | 1, 3, 5, 6 | **FAIL** (learned sign reversed on test; 48 events, information only as registered) |

**How to read it, without flattering it.**

- **The maker fill did what it can, and it is not enough anywhere.** Going from taker to the maker queue added +0.07 (A), +0.12 (M) and
  lost -0.02 (V) on test: the 3 bp saved per side is mostly paid back as adverse selection (2.5-7.1 bp on filled entries) and forced taker
  exits. The 1-hour bar trades through a 1 bp level 96-98 % of the time, so the queue model here is close to "fills on the adverse side
  almost always": that is the adverse case the kernel is built to charge.
- **A is the only near miss, and it is not one.** +0.72 on 2020-2023 with a positive one-bar-late and double cost, but -0.83 on 2024-2025:
  the two samples disagree in sign, and the 12-hour hold reading +0.98 on test is a pick from three (PBO 0.62), not evidence. Its usable half
  (cascades continue) is already the O2 cascade-follow item (Track F #6, measured fail on development).
- **Cost was not the binding reason for any of the four.** V and C lose gross on test; M and A have gross edges on one sample that reverse on
  the other. Together with `round_numbers` (gross -4.16 under the same physics, Wave 26-A), **every cost-rejected family that can be placed
  on an hourly bar has now been re-read at the maker queue and fails.** The two that cannot (`delist_last_minutes`, `contract_spec_changes`)
  stay blocked on data named in section 1; `margin_rules_misread` and `builder_vol_spill` stay closed on their premises.
- **No cheaper tier changes this.** The 0 bp line (hypothetical: no cheaper HL perp tier is verified in the repo) is below 0.75 for all
  four on test, and the break-even maker fees on build are negative for M and A.

Nothing in sections 1-6 was changed after the run. No holdout was opened.
