# Profit census, 2026-12-09: where APEX actually makes money (forward records only)

Lane A research, `PAPER_SHADOW_ONLY`. Tool: `apex/profit_census.py` (tests `tests/test_profit_census.py`). Read-only on the PC's
`state/` and `data/`; adds no trial. Machine-readable result: `profit_census_2026-12-09.json` in this folder
(sha256 of the file as committed, LF line endings: `03e325c465d57a543d78b8778b7484241a839e5aa3b051242e5e8da01d95af28`).

**Proof command** (from any checkout of this branch; `--root` is the PC checkout that holds `state/` and `data/`):

```
python -m apex.profit_census --root C:/Users/User/apex-trading-system --as-of 2026-12-09 --json census.json --md census.md
```

Only days that closed by 2026-12-09 00:00 UTC are read, so a later run with the same `--as-of` reads the same days (a
restated store, such as a re-simulated hl_shadow day, would change; the T2 ledger part is pinned by its chain head
`d2a615a75f0b8364...` at 828 lines). Run 2026-12-09 ~04:30 UTC.

## The answer in six lines

1. **Nothing APEX runs has a forward profit that is statistically distinguishable from zero.** 120 books, 92 of them positive;
   101 regular books with 8+ days fall into 49 correlation clusters; after Holm across clusters (Bonferroni inside each), 0 books
   are distinguishable on their mean and 0 on their alpha after BTC beta. The best single alpha t is 2.90 (hl_shadow `carry`,
   33 days), which needs about 3.3 to survive 49 clusters.
2. **The window is one regime: BTC fell 41.2 % (2026-11-05 to 12-08)**, including -10 %, -14 % and -5 % on Dec 3-5. Every trend
   book's profit (bayes_band +$1,216, chassis_* +$1,770, ts_trend +$684 on $10k) is BTC beta (beta -0.17 to -0.47, alpha <= 0).
3. **The carry engine is the only family with positive alpha after beta** (beta ~0, alpha t 1.9 to 2.9 in every tier), and it
   is where the strongest record sits: the hash-chained ledger's `full_stack_b` +$761, `pilot_core` +$370, `hl_core` +$369 on
   $10k each (30 days; pilot_core 16).
4. **But that alpha is mostly one trade.** In the ledger (same window), one coin, WLFI, made $501 of full_stack_b's $503
   crypto-perp profit (**$2 without it**), $140 of hl_core's $259 ($119 without it) and $287 of pilot_core's $368 ($81 without
   it). The rest of the stacks' money is the HYPE spot/perp hedge (+$253 in full_stack_b, +$109 in hl_core), which earned
   funding plus a basis move in the crash (perp short +$2,612 against spot -$2,358 in full_stack_b).
5. **Most of the stack has been frozen since 2026-11-30.** hl_shadow refuses HYPE, Hyperliquid's own native token, as a
   "non-canonical wrapped spot token" (`state/fund/hl_shadow/summary.json` `spot_pairs_refused`), so `hl_core_targets.json`
   has not been rebuilt since 2026-12-02 and every stack runner holds a 9-day-old book (37 hl_shadow books flagged STALLED;
   the 38th, estate's superatr_breadth, is held back by its own open trades). The 5x
   `stack_core` paper book held its stale book into the crash and tripped its 8 % day stop on 2026-12-05 (peak $12,235 to
   $10,537, -13.9 %).
6. **Execution realism differs by tier and it matters at size.** The ledger walks recorded L2 books (5.6-6.1 bp of turnover
   at $10k). The stack runners fill at the mid plus a flat 6.5 bp and trade 26x to 588x a year; with square-root impact on
   their own fills, `stack_core` (391x) and `stack_omni` (588x) would lose 13 % and 21 % a year to impact at $10k.

## Claims and their status

| # | Claim | Status | Evidence / how to check |
|---|---|---|---|
| C1 | The forward ledger verifies: 828 lines, chain and every number recompute, 0 problems | **verified** | `python apex/fund/ledger_verify.py <copy of state/ledger>` (PASS, run on a scratch copy, nothing written to `state/`) |
| C2 | 0 of 101 testable books is distinguishable from zero after Holm across 49 clusters (mean and alpha) | **verified** | proof command above; `mean_test` / `alpha_test` per book in the JSON |
| C3 | BTC -41.2 % over 2026-11-05..12-08 | **verified** | `data/live_hl/BTC_1h.parquet`, close of the 23:00 bar per UTC day |
| C4 | Trend books' forward profit is BTC beta (alpha <= 0) | **verified** (on this window) | `beta_btc`, `alpha_bp`, `t_alpha` columns |
| C5 | Carry family alpha t 1.9-2.9, beta ~0 | **verified**; not significant after multiple testing | same columns |
| C6 | WLFI concentration in the ledger books' crypto-perp profit | **verified** | `python -m apex.edge_scaling capacity --ledger <copy> --until 2026-12-09T00:00:00Z` prints legs and the without-largest net |
| C7 | hl_shadow stall cause = HYPE refused as non-canonical spot | **verified** (state read) | `state/fund/hl_shadow/summary.json` `not_scored`; also documented in `docs/pending/W62_FORWARD_BOOKS_FIX.md` A |
| C8 | stack_core tripped its day stop on 2026-12-05 after holding a stale book | **verified** | `state/hl_core_exec/stack_core/journal.jsonl`, `risk.json` |
| C9 | Runner fills are at the mid + flat 6.5 bp | **verified** in journals (avg_px == mid); cost model from the explorer's read of `apex/desk/execution.py:48,209-210,264` and `apex/live/stack_exec.py:404` | not re-run |
| C10 | Impact drag numbers (square-root law, Y = 0.7) | **not verified** (a model) | `capacity` per book in the JSON; the recorded-book replay in EDGE_SCALING_2026-12-09.md is the measured version |
| C11 | Testnet real fills lost $8,496.60 on $857,572 traded (2026-11-22..25), 4.35 bp fee a fill | **verified** (venue records in the ledger's fills lines) | testnet economics, not an edge estimate |
| C12 | Rounding to tick/lot is charged | **could not check** | no forward store except the testnet rounds to the venue's lot; `szDecimals` is not in the repo (GROUND_TRUTH 8) |
| C13 | 30 of 108 lab cells cannot pay their own turnover even at the best gross any cell has shown (167.8 bp/day) | **verified** (arithmetic on the labs' own summaries) | `labs` in the JSON |
| C14 | live_edge_book's +$15.4k on $200k (since 2026-12-02) is an edge | **not verified** | funding accrued from snapshot rates; external-venue legs not executable; 4 scored days |

## How each tier prices a fill (read before comparing rows)

- **T2 ledger** (3 books): hash-chained, outside-time-stamped, fills walked through the 20-level book recorded at that hour,
  taker fee by tier, HL funding on the units held, USDC borrow. The strictest record. Its books: `hl_core` (registered
  2026-11-05), `full_stack_b` (2026-11-07), `pilot_core` (2026-11-22).
- **T3 paper venues** (20 books): live quotes, flat cost, no book walk. Stack runners: mid + 6.5 bp, settled funding (`paper`
  pays none). crypto_book: mid less 6.5 bp, hourly funding. carry_book: spot/perp at the touch with fees and funding (internal
  hash chain). live_edge_book: half-spread + fee, funding accrued from snapshot rates. twin_exec: xyz pairs at 9 bp.
- **T4 shadow books** (97 books): daily-close accounting with modelled taker + tiered slippage + funding. desk_books and the
  pilot twins' daily files have rows covering several days and are not tested (`IRREGULAR_NOT_TESTED`).
- **T1 testnet**: real order path, testnet funding and books. **T5 labs**: signal cells, not books, never ranked.

## Kill list (evidence only; the proposal and its owner/main-agent steps are in `docs/pending/profit_census_edge_scaling.md`)

| Candidate | Evidence | What it burns |
|---|---|---|
| 30 structurally dead lab cells (all 1-hour and most 4-hour holds in `tape_lab` and `fwd_desk`) | cost alone (turnover x 7 bp) above the best gross of any of 108 cells; t_net -6 to -16 | hourly feature builds and scoring; 1,096 registered looks dilute the t 3.9 bar for the cells that could pass |
| Duplicates: `weekend_nh` = `weekend_fade`, `full_stack_n` = `full_stack_m`, `pm_core_n` = `pm_core_m`, `pm_core_slow` = `pm_core_b`; near-duplicates (rho > 0.99): `chassis_robot_breakout` ~ `chassis_refined_gold`, `twin_maker` ~ `twin_tape`, `stack_guard` ~ `full_stack`, `multi_10/20/30` and `core_turbo_20/30` (scalings) | identical or scaled series | compute, and they inflate "N books positive" |
| twin statarb family (`twin_exec` loop + 7 shadow variants + `twin_gap`, `lever_gap`) | 0 of 8 positive; `paper:twin_exec` -$102 in 20 days, t -2.14; LOSING flags | a websocket paper loop (5,000 reconnects) and 7 daily scorers |
| `premium_fade` | -21.3 % in 31 days, max DD 21.3 %, t -1.44; worst book in the census | risk budget in any stack that includes it |
| `stack_omni` / high-gear `stack_core` turnover | 588x / 391x a year; modelled impact 21 % / 13 % a year at $10k; stack_core -13.9 % peak-to-trough and a tripped stop | testnet margin and attention; it is the testnet copy's book |
| `xs_ml_net`, `lab_robot_momentum`, `superatr_breadth`, `lab_scalper_dd`, `xyz_carry`, `night_fade` | LOSING (n >= 20, net < 0, alpha t < 0); xs_ml_net already "fails the gates" in its registration | daily scoring |

Not on the list (no edge yet but cheap, or still owed a registered look): `unlock_hl` / `unlock_30_hl` (-3.1 %, -4.5 %, t ~ -1;
research said survives; watch), `weekend_fade` (5 traded days), the controls (`ma50_trend_hold`, `overnight_held`,
`carry_glide_late_monday`), and the 14 desk books (blocked by the tape recorder outage, not by a verdict).

## Generated tables (verbatim output of the proof command)

Command: `python -m apex.profit_census --root <checkout with state/ and data/> --as-of 2026-12-09` (schema `apex.profit_census.v1`, read-only, `PAPER_SHADOW_ONLY`). Every book is put on $10,000. BTC over 2026-11-05..2026-12-08: -41.2% (one regime: a crash). 101 regular books with >= 8 days fall in 49 clusters (|rho| >= 0.9); family-wise 5% Holm across clusters, Bonferroni inside each. Forward ledger: 828 lines, 0 problems, head `d2a615a75f0b8364`.

Tiers: T1 testnet venue fills; T2 hash-chained ledger, fills walked through the recorded L2 book; T3 paper venue on live quotes, flat costs; T4 daily shadow books, modelled costs; T5 signal-lab cells (no capital, not ranked).

Distinguishable from zero after Holm: 0 books (mean), 0 books (alpha after BTC beta).

### By family (representative = strongest evidence tier, then longest record; never the best result)

| family | books (positive) | representative | tier | days | $/day | Sharpe | t | beta BTC | alpha bp/d | t alpha | max DD | verdict |
|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| multi_desk | 1 (1) | paper:live_edge_book | T3 | 4 | +110.2 | 12.13 | 3.08 | - | - | - | 1.3% | TOO_SHORT |
| flow_desk | 9 (9) | desk_books:informed_flow | T4 | 9 | +25.1 | 5.95 | 1.30 | 0.40 | +61.6 | 1.71 | 2.1% | IRREGULAR_NOT_TESTED |
| carry_stack | 32 (31) | ledger:full_stack_b | T2 | 30 | +24.5 | 3.61 | 1.75 | 0.05 | +32.9 | 1.90 | 2.8% | POSITIVE_NOT_DISTINGUISHABLE |
| trend | 9 (6) | hl_shadow:trend | T4 | 31 | +22.1 | 5.16 | 1.96 | -0.17 | -2.3 | -0.46 | 1.1% | POSITIVE_NOT_DISTINGUISHABLE |
| pilot | 5 (5) | ledger:pilot_core | T2 | 16 | +21.8 | 4.02 | 0.96 | 0.06 | +31.6 | 1.57 | 3.4% | POSITIVE_NOT_DISTINGUISHABLE |
| carry_core | 18 (18) | ledger:hl_core | T2 | 30 | +11.9 | 5.63 | 2.17 | -0.00 | +11.6 | 2.25 | 1.1% | POSITIVE_NOT_DISTINGUISHABLE |
| carry | 7 (6) | hl_shadow:carry | T4 | 33 | +8.9 | 7.98 | 2.43 | 0.00 | +9.1 | 2.90 | 0.7% | POSITIVE_NOT_DISTINGUISHABLE |
| multi_factor | 1 (1) | paper:crypto_book | T3 | 37 | +2.7 | 1.16 | 0.47 | -0.05 | -3.0 | -0.60 | 2.1% | POSITIVE_NOT_DISTINGUISHABLE |
| macro | 1 (1) | macro_shadow:macro | T4 | 33 | +1.4 | 0.69 | 0.18 | -0.01 | -0.5 | -0.07 | 2.6% | POSITIVE_NOT_DISTINGUISHABLE |
| model_desk | 3 (2) | desk_books:gbm_day | T4 | 9 | +1.3 | 0.54 | 0.21 | -0.15 | +9.8 | 0.33 | 4.4% | IRREGULAR_NOT_TESTED |
| pairs | 2 (2) | statarb_shadow:xa_pairs | T4 | 22 | +1.0 | 0.29 | 0.06 | 0.08 | +11.8 | 0.66 | 4.8% | POSITIVE_NOT_DISTINGUISHABLE |
| xyz | 2 (1) | hl_shadow:dex_gap | T4 | 31 | -0.5 | -0.94 | -0.43 | 0.01 | +0.3 | 0.24 | 0.5% | NEGATIVE_NOT_DISTINGUISHABLE |
| hedged_carry | 3 (1) | carry_book:CC_BX | T3 | 11 | -1.7 | -3.51 | -0.79 | 0.00 | -1.5 | -0.57 | 0.3% | NEGATIVE_NOT_DISTINGUISHABLE |
| session | 2 (0) | hl_shadow:overnight | T4 | 31 | -3.6 | -0.77 | -0.26 | 0.06 | +5.7 | 0.44 | 4.7% | NEGATIVE_NOT_DISTINGUISHABLE |
| twin_statarb | 8 (0) | paper:twin_exec | T3 | 20 | -5.1 | -7.36 | -2.14 | 0.01 | -3.9 | -1.85 | 1.1% | NEGATIVE_NOT_DISTINGUISHABLE |
| ml | 1 (0) | hl_shadow:xs_ml_net | T4 | 31 | -8.5 | -2.85 | -0.59 | -0.02 | -10.7 | -0.70 | 6.3% | NEGATIVE_NOT_DISTINGUISHABLE |
| fade | 9 (5) | hl_shadow:night_fade | T4 | 31 | -12.2 | -1.19 | -0.45 | 0.06 | -1.8 | -0.07 | 8.8% | NEGATIVE_NOT_DISTINGUISHABLE |
| unlocks | 2 (0) | hl_shadow:unlock_30_hl | T4 | 31 | -14.6 | -3.35 | -1.18 | 0.13 | +4.1 | 0.51 | 6.0% | NEGATIVE_NOT_DISTINGUISHABLE |
| lab_rules | 5 (3) | estate:lab_robot_momentum | T4 | 30 | -17.7 | -4.95 | -1.40 | -0.05 | -24.6 | -1.61 | 6.2% | NEGATIVE_NOT_DISTINGUISHABLE |

### Every book, ranked by net $ per calendar day on $10,000

| # | book | tier | days | net $ | $/day | own capital | own net $ | Sharpe | t | beta BTC | alpha bp/d | t alpha | max DD | DSR | verdict | flags |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| 1 | paper:live_edge_book | T3 | 4 | +772 | +110.2 | 200,000 | +15,434 | 12.13 | 3.08 | - | - | - | 1.3% | - | TOO_SHORT |  |
| 2 | hl_shadow:core_turbo_30 | T4 | 26 | +1,780 | +68.5 | 10,000 | +1,780 | 12.70 | 3.57 | -0.24 | +36.3 | 1.84 | 1.8% | 0.996 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 3 | estate:chassis_refined_gold | T4 | 30 | +1,770 | +59.0 | 10,000 | +1,770 | 5.01 | 1.70 | -0.47 | -11.2 | -1.16 | 3.4% | 0.792 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 4 | estate:chassis_robot_breakout | T4 | 30 | +1,768 | +58.9 | 10,000 | +1,768 | 4.98 | 1.74 | -0.47 | -11.0 | -1.11 | 3.6% | 0.785 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 5 | hl_shadow:multi_30 | T4 | 24 | +1,105 | +46.0 | 10,000 | +1,105 | 9.36 | 3.05 | -0.32 | +12.8 | 0.92 | 1.7% | 0.966 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 6 | hl_shadow:core_turbo_20 | T4 | 26 | +1,167 | +44.9 | 10,000 | +1,167 | 12.77 | 3.59 | -0.16 | +24.5 | 1.85 | 1.2% | 0.996 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 7 | estate:bayes_band | T4 | 30 | +1,216 | +40.5 | 10,000 | +1,216 | 3.80 | 1.41 | -0.41 | -18.6 | -1.61 | 3.6% | 0.645 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 8 | hl_shadow:full_stack | T4 | 24 | +873 | +36.4 | 10,000 | +873 | 9.93 | 2.49 | -0.17 | +18.8 | 1.23 | 1.4% | 0.971 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 9 | hl_shadow:stack_guard | T4 | 24 | +862 | +35.9 | 10,000 | +862 | 9.85 | 2.45 | -0.17 | +18.5 | 1.21 | 1.3% | 0.971 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 10 | runner:stack_combo | T3 | 22 | +818 | +35.6 | 10,000 | +818 | 5.35 | 1.67 | 0.03 | +40.0 | 1.79 | 2.3% | 0.756 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 11 | hl_shadow:full_stack_c2 | T4 | 24 | +833 | +34.7 | 10,000 | +833 | 6.49 | 1.67 | -0.15 | +18.9 | 0.77 | 2.7% | 0.845 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 12 | runner:stack_dyn | T3 | 22 | +789 | +34.3 | 10,000 | +789 | 5.06 | 1.57 | 0.02 | +38.0 | 1.65 | 2.4% | 0.730 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 13 | runner:stack_lab | T3 | 30 | +1,013 | +32.7 | 10,000 | +1,013 | 7.64 | 2.86 | -0.00 | +32.4 | 2.29 | 0.9% | 0.948 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 14 | paper_ideas:netted_pilot_twin | T4 | 9 | +512 | +32.0 | 10,000 | +512 | 3.97 | 0.70 | 0.19 | +81.0 | 1.04 | 5.0% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 15 | hl_shadow:full_stack_w | T4 | 24 | +766 | +31.9 | 10,000 | +766 | 7.95 | 2.11 | -0.19 | +12.4 | 0.79 | 1.3% | 0.936 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 16 | paper_ideas:pilot_twin | T4 | 9 | +542 | +31.9 | 10,000 | +542 | 5.16 | 1.14 | 0.02 | +63.4 | 1.16 | 3.9% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 17 | hl_shadow:full_stack_u | T4 | 24 | +763 | +31.8 | 10,000 | +763 | 7.52 | 1.73 | -0.07 | +24.6 | 1.40 | 1.5% | 0.926 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 18 | hl_shadow:full_stack_c | T4 | 24 | +742 | +30.9 | 10,000 | +742 | 7.83 | 2.04 | -0.18 | +12.5 | 0.78 | 1.4% | 0.930 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 19 | runner:pilot_twin | T3 | 16 | +525 | +30.9 | 5,000 | +263 | 4.10 | 1.32 | 0.01 | +34.6 | 1.40 | 3.9% | 0.599 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 20 | runner:netted_pilot_twin | T3 | 15 | +490 | +30.6 | 5,000 | +245 | 3.94 | 0.85 | 0.12 | +51.9 | 1.58 | 5.7% | 0.593 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 21 | hl_shadow:multi_20 | T4 | 24 | +735 | +30.6 | 10,000 | +735 | 9.43 | 3.07 | -0.22 | +8.8 | 0.94 | 1.2% | 0.967 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 22 | hl_shadow:full_stack_7 | T4 | 24 | +715 | +29.8 | 10,000 | +715 | 8.85 | 2.25 | -0.15 | +14.0 | 1.00 | 1.1% | 0.952 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 23 | runner:stack_max | T3 | 30 | +889 | +28.7 | 10,000 | +889 | 4.76 | 1.89 | 0.02 | +32.5 | 1.98 | 2.6% | 0.728 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 24 | hl_shadow:full_stack_m | T4 | 24 | +672 | +28.0 | 10,000 | +672 | 7.16 | 1.64 | -0.02 | +25.7 | 1.57 | 1.4% | 0.892 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 25 | hl_shadow:full_stack_n | T4 | 24 | +672 | +28.0 | 10,000 | +672 | 7.16 | 1.64 | -0.02 | +25.7 | 1.57 | 1.4% | 0.892 | POSITIVE_NOT_DISTINGUISHABLE | DUPLICATE of hl_shadow:full_stack_m; STALLED since 2026-11-30 |
| 26 | hl_shadow:full_stack_b | T4 | 24 | +663 | +27.6 | 10,000 | +663 | 7.04 | 1.61 | -0.01 | +26.3 | 1.61 | 1.5% | 0.883 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 27 | runner:stack_c | T3 | 29 | +883 | +27.6 | 10,000 | +883 | 7.67 | 2.49 | 0.01 | +30.7 | 2.25 | 0.9% | 0.965 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 28 | runner:stack_core | T3 | 18 | +518 | +27.2 | 10,000 | +518 | 1.61 | 0.36 | 0.10 | +50.9 | 0.49 | 13.4% | 0.409 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 29 | runner:stack_best | T3 | 22 | +626 | +27.2 | 10,000 | +626 | 4.86 | 1.60 | 0.01 | +30.1 | 1.71 | 2.4% | 0.701 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 30 | hl_shadow:full_stack_max | T4 | 24 | +652 | +27.2 | 10,000 | +652 | 4.30 | 1.23 | -0.34 | -6.2 | -0.29 | 3.3% | 0.669 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 31 | hl_shadow:full_stack_u30 | T4 | 24 | +617 | +25.7 | 10,000 | +617 | 6.55 | 1.50 | -0.01 | +24.4 | 1.48 | 1.4% | 0.857 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 32 | desk_books:informed_flow | T4 | 9 | +652 | +25.1 | 10,000 | +652 | 5.95 | 1.30 | 0.40 | +61.6 | 1.71 | 2.1% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 33 | estate:lab_bayesian_trend | T4 | 27 | +670 | +24.8 | 10,000 | +670 | 5.48 | 1.45 | -0.14 | -2.2 | -0.29 | 0.7% | 0.912 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 34 | ledger:full_stack_b | T2 | 30 | +761 | +24.5 | 10,000 | +761 | 3.61 | 1.75 | 0.05 | +32.9 | 1.90 | 2.8% | 0.619 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 35 | hl_shadow:full_stack_90 | T4 | 24 | +579 | +24.1 | 10,000 | +579 | 6.46 | 1.51 | -0.02 | +22.1 | 1.45 | 1.6% | 0.847 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 36 | runner:stack_all | T3 | 22 | +535 | +23.3 | 10,000 | +535 | 3.90 | 1.23 | 0.05 | +30.4 | 1.52 | 2.4% | 0.619 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 37 | hl_shadow:combo_ratchet_40 | T4 | 19 | +463 | +23.2 | 10,000 | +463 | 3.80 | 1.00 | 0.00 | +24.8 | 0.96 | 2.3% | 0.609 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 38 | hl_shadow:hl_core | T4 | 26 | +580 | +22.3 | 10,000 | +580 | 12.92 | 3.65 | -0.08 | +12.6 | 1.90 | 0.6% | 0.996 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 39 | hl_shadow:trend | T4 | 31 | +684 | +22.1 | 10,000 | +684 | 5.16 | 1.96 | -0.17 | -2.3 | -0.46 | 1.1% | 0.824 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 40 | ledger:pilot_core | T2 | 16 | +370 | +21.8 | 10,000 | +370 | 4.02 | 0.96 | 0.06 | +31.6 | 1.57 | 3.4% | 0.590 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 41 | runner:stack_omni | T3 | 13 | +295 | +21.1 | 10,000 | +295 | 1.47 | 0.36 | 0.02 | +31.6 | 0.37 | 5.1% | 0.413 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 42 | estate:superatr_stop_1h | T4 | 30 | +625 | +20.8 | 10,000 | +625 | 3.72 | 1.21 | -0.00 | +20.5 | 1.41 | 1.3% | 0.673 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 43 | hl_shadow:pm_core_20 | T4 | 24 | +493 | +20.6 | 10,000 | +493 | 11.58 | 3.25 | -0.08 | +11.9 | 1.72 | 0.6% | 0.990 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 44 | hl_shadow:pm_core_15 | T4 | 24 | +491 | +20.5 | 10,000 | +491 | 11.66 | 3.26 | -0.08 | +11.9 | 1.73 | 0.6% | 0.991 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 45 | hl_shadow:pm_core_10 | T4 | 24 | +489 | +20.4 | 10,000 | +489 | 11.72 | 3.26 | -0.08 | +11.9 | 1.74 | 0.6% | 0.991 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 46 | runner:stack | T3 | 30 | +663 | +20.1 | 10,000 | +663 | 5.02 | 1.79 | 0.04 | +26.3 | 2.18 | 2.6% | 0.727 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 47 | hl_shadow:pm_core_c2 | T4 | 24 | +471 | +19.6 | 10,000 | +471 | 7.19 | 1.89 | -0.08 | +11.9 | 0.96 | 1.3% | 0.885 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 48 | hl_shadow:pm_core_w | T4 | 24 | +438 | +18.2 | 10,000 | +438 | 9.18 | 2.55 | -0.09 | +8.7 | 1.11 | 0.6% | 0.968 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 49 | runner:stack_max_1k | T3 | 10 | +447 | +17.9 | 10,000 | +447 | 9.17 | 1.46 | 0.17 | +59.0 | 4.18 | 1.0% | 0.852 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 50 | hl_shadow:pm_core_c | T4 | 24 | +426 | +17.7 | 10,000 | +426 | 9.07 | 2.47 | -0.09 | +8.8 | 1.10 | 0.6% | 0.964 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 51 | hl_shadow:pm_core_7 | T4 | 24 | +412 | +17.2 | 10,000 | +412 | 10.33 | 2.87 | -0.08 | +9.5 | 1.46 | 0.4% | 0.977 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 52 | hl_shadow:pm_core_m | T4 | 24 | +392 | +16.3 | 10,000 | +392 | 8.18 | 1.88 | -0.01 | +15.4 | 1.87 | 0.7% | 0.931 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 53 | hl_shadow:pm_core_n | T4 | 24 | +392 | +16.3 | 10,000 | +392 | 8.18 | 1.88 | -0.01 | +15.4 | 1.87 | 0.7% | 0.931 | POSITIVE_NOT_DISTINGUISHABLE | DUPLICATE of hl_shadow:pm_core_m; STALLED since 2026-11-30 |
| 54 | hl_shadow:pm_core_band | T4 | 24 | +388 | +16.2 | 10,000 | +388 | 8.13 | 1.79 | 0.00 | +16.1 | 1.91 | 0.8% | 0.930 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 55 | hl_shadow:pm_core_b | T4 | 24 | +388 | +16.2 | 10,000 | +388 | 8.10 | 1.82 | -0.00 | +15.7 | 1.89 | 0.8% | 0.926 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 56 | hl_shadow:pm_core_slow | T4 | 24 | +388 | +16.2 | 10,000 | +388 | 8.10 | 1.82 | -0.00 | +15.7 | 1.89 | 0.8% | 0.926 | POSITIVE_NOT_DISTINGUISHABLE | DUPLICATE of hl_shadow:pm_core_b; STALLED since 2026-11-30 |
| 57 | hl_shadow:multi_10 | T4 | 24 | +372 | +15.5 | 10,000 | +372 | 9.60 | 3.13 | -0.11 | +4.7 | 0.99 | 0.6% | 0.969 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 58 | hl_shadow:pm_core_90 | T4 | 24 | +347 | +14.4 | 10,000 | +347 | 7.36 | 1.71 | -0.01 | +13.5 | 1.68 | 0.8% | 0.893 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 59 | desk_books:whale_fresh | T4 | 7 | +359 | +14.4 | 10,000 | +359 | 7.15 | 1.30 | - | - | - | 0.6% | - | IRREGULAR_NOT_TESTED |  |
| 60 | hl_shadow:multi_fade_25 | T4 | 24 | +337 | +14.1 | 10,000 | +337 | 10.74 | 2.77 | -0.06 | +7.8 | 1.42 | 0.5% | 0.984 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 61 | hl_shadow:multi_fade_50 | T4 | 24 | +310 | +12.9 | 10,000 | +310 | 9.22 | 2.26 | -0.06 | +6.6 | 1.08 | 0.6% | 0.952 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 62 | runner:stack_n | T3 | 29 | +405 | +12.7 | 10,000 | +405 | 2.31 | 0.72 | 0.17 | +34.8 | 2.23 | 4.5% | 0.462 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 63 | runner:paper | T3 | 31 | +409 | +12.0 | 10,000 | +409 | 6.50 | 1.92 | 0.03 | +16.6 | 2.50 | 1.3% | 0.817 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 64 | ledger:hl_core | T2 | 30 | +369 | +11.9 | 10,000 | +369 | 5.63 | 2.17 | -0.00 | +11.6 | 2.25 | 1.1% | 0.786 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 65 | hl_shadow:multi_fade_100 | T4 | 24 | +254 | +10.6 | 10,000 | +254 | 6.02 | 1.42 | -0.06 | +4.3 | 0.52 | 1.1% | 0.775 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 66 | statarb_shadow:xa_pairs_gated | T4 | 22 | +204 | +9.3 | 10,000 | +204 | 2.02 | 0.58 | 0.02 | +11.8 | 0.63 | 4.2% | 0.442 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 67 | hl_shadow:carry | T4 | 33 | +292 | +8.9 | 10,000 | +292 | 7.98 | 2.43 | 0.00 | +9.1 | 2.90 | 0.7% | 0.911 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 68 | paper_ideas:carry_glide_late_seven | T4 | 16 | +136 | +8.5 | 10,000 | +136 | 8.75 | 2.02 | 0.00 | +9.0 | 2.22 | 0.2% | 0.904 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 69 | desk_books:twap_follow | T4 | 9 | +208 | +8.0 | 10,000 | +208 | 4.11 | 1.00 | 0.03 | +22.5 | 0.87 | 1.9% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 70 | paper_ideas:carry_glide_late | T4 | 16 | +116 | +7.3 | 10,000 | +116 | 8.28 | 1.85 | 0.00 | +7.5 | 1.92 | 0.2% | 0.895 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 71 | desk_books:desk_blend | T4 | 8 | +184 | +7.1 | 10,000 | +184 | 4.45 | 0.63 | 0.21 | +37.1 | 1.33 | 2.0% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 72 | hl_shadow:combo_lock_40 | T4 | 19 | +141 | +7.0 | 10,000 | +141 | 1.26 | 0.31 | -0.02 | +5.6 | 0.20 | 3.5% | 0.375 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 73 | paper_ideas:carry_glide_late_monday | T4 | 16 | +112 | +7.0 | 10,000 | +112 | 5.61 | 1.13 | 0.02 | +9.4 | 1.88 | 0.7% | 0.698 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 74 | carry_book:CC_HL | T3 | 11 | +83 | +6.9 | 100,000 | +827 | 6.05 | 1.31 | -0.02 | +3.1 | 0.84 | 0.1% | 0.842 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 75 | hl_shadow:xyz_crowd | T4 | 30 | +192 | +6.4 | 10,000 | +192 | 1.38 | 0.47 | -0.01 | +5.9 | 0.54 | 4.0% | 0.365 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 76 | desk_books:whale_follow | T4 | 8 | +139 | +5.3 | 10,000 | +139 | 3.95 | 0.45 | 0.10 | +23.8 | 0.65 | 1.8% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 77 | desk_books:twap_abort | T4 | 8 | +118 | +4.6 | 10,000 | +118 | 2.57 | 0.53 | 0.10 | +14.8 | 0.67 | 1.5% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 78 | desk_books:kronos_day | T4 | 8 | +116 | +4.5 | 10,000 | +116 | 2.45 | 0.50 | 0.10 | +21.9 | 0.66 | 2.4% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 79 | desk_books:whale_edge | T4 | 8 | +93 | +3.6 | 10,000 | +93 | 2.17 | 0.34 | -0.05 | +8.9 | 0.22 | 2.7% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 80 | paper:crypto_book | T3 | 37 | +103 | +2.7 | 99,957 | +1,033 | 1.16 | 0.47 | -0.05 | -3.0 | -0.60 | 2.1% | 0.322 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 81 | hl_shadow:weekend_fade | T4 | 31 | +67 | +2.2 | 10,000 | +67 | 1.09 | 0.32 | 0.01 | +4.0 | 0.47 | 1.6% | 0.315 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 82 | hl_shadow:weekend_nh | T4 | 31 | +67 | +2.2 | 10,000 | +67 | 1.09 | 0.32 | 0.01 | +4.0 | 0.47 | 1.6% | 0.315 | POSITIVE_NOT_DISTINGUISHABLE | DUPLICATE of hl_shadow:weekend_fade |
| 83 | desk_books:kronos_whale | T4 | 8 | +42 | +1.6 | 10,000 | +42 | 0.99 | 0.18 | 0.04 | +8.3 | 0.24 | 2.9% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 84 | macro_shadow:macro | T4 | 33 | +47 | +1.4 | 10,000 | +47 | 0.69 | 0.18 | -0.01 | -0.5 | -0.07 | 2.6% | 0.282 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 85 | estate:lab_scalp_slayer | T4 | 30 | +43 | +1.4 | 10,000 | +43 | 2.04 | 0.59 | 0.00 | +2.0 | 0.68 | 0.3% | 0.412 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 86 | desk_books:gbm_day | T4 | 9 | +35 | +1.3 | 10,000 | +35 | 0.54 | 0.21 | -0.15 | +9.8 | 0.33 | 4.4% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 87 | estate:lab_blend | T4 | 27 | +32 | +1.2 | 10,000 | +32 | 0.91 | 0.25 | -0.04 | -6.5 | -1.66 | 1.2% | 0.314 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 88 | hl_shadow:hype_carry | T4 | 26 | +29 | +1.1 | 10,000 | +29 | 5.66 | 2.18 | -0.00 | +0.9 | 1.29 | 0.1% | 0.782 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 89 | statarb_shadow:xa_pairs | T4 | 22 | +21 | +1.0 | 10,000 | +21 | 0.29 | 0.06 | 0.08 | +11.8 | 0.66 | 4.8% | 0.287 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 90 | hl_shadow:floor_carry | T4 | 26 | +19 | +0.7 | 10,000 | +19 | 4.87 | 1.70 | 0.00 | +0.8 | 1.60 | 0.1% | 0.709 | POSITIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30 |
| 91 | estate:lab_super_volume | T4 | 30 | +17 | +0.6 | 10,000 | +17 | 3.49 | 1.02 | 0.00 | +0.7 | 1.02 | 0.0% | 0.676 | POSITIVE_NOT_DISTINGUISHABLE |  |
| 92 | desk_books:whale_breadth | T4 | 8 | +7 | +0.3 | 10,000 | +7 | 0.38 | 0.07 | -0.03 | -1.0 | -0.07 | 1.3% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 93 | estate:ma50_trend | T4 | 20 | +0 | +0.0 | 10,000 | +0 | - | - | 0.00 | +0.0 | - | 0.0% | 0.000 | ZERO |  |
| 94 | hl_shadow:rotation_calm | T4 | 6 | +0 | +0.0 | 10,000 | +0 | - | - | - | - | - | 0.0% | - | TOO_SHORT |  |
| 95 | hl_shadow:dex_gap | T4 | 31 | -14 | -0.5 | 10,000 | -14 | -0.94 | -0.43 | 0.01 | +0.3 | 0.24 | 0.5% | 0.154 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 96 | estate:lab_scalper_dd | T4 | 30 | -31 | -1.0 | 10,000 | -31 | -5.05 | -1.67 | -0.00 | -1.3 | -1.82 | 0.3% | 0.000 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 97 | carry_book:CC_BX | T3 | 11 | -20 | -1.7 | 100,000 | -202 | -3.51 | -0.79 | 0.00 | -1.5 | -0.57 | 0.3% | 0.105 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 98 | statarb_shadow:lever_gated | T4 | 22 | -40 | -1.8 | 10,000 | -40 | -2.42 | -0.74 | -0.00 | -2.1 | -0.85 | 0.6% | 0.105 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 99 | statarb_shadow:twin_tape | T4 | 22 | -44 | -2.0 | 10,000 | -44 | -2.44 | -0.55 | 0.00 | -1.5 | -0.44 | 1.0% | 0.089 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 100 | statarb_shadow:twin_maker | T4 | 22 | -44 | -2.0 | 10,000 | -44 | -2.40 | -0.54 | 0.00 | -1.5 | -0.45 | 1.0% | 0.088 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 101 | statarb_shadow:twin_gated | T4 | 22 | -56 | -2.6 | 10,000 | -56 | -3.30 | -0.77 | -0.01 | -4.2 | -1.34 | 1.0% | 0.074 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 102 | hl_shadow:overnight | T4 | 31 | -110 | -3.6 | 10,000 | -110 | -0.77 | -0.26 | 0.06 | +5.7 | 0.44 | 4.7% | 0.163 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 103 | statarb_shadow:twin_tight | T4 | 22 | -101 | -4.6 | 10,000 | -101 | -6.00 | -1.25 | 0.01 | -3.0 | -0.99 | 1.4% | 0.009 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 104 | paper:twin_exec | T3 | 20 | -102 | -5.1 | 10,000 | -102 | -7.36 | -2.14 | 0.01 | -3.9 | -1.85 | 1.1% | 0.000 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 105 | hl_shadow:lever_gap | T4 | 31 | -211 | -6.8 | 10,000 | -211 | -5.34 | -1.42 | -0.00 | -7.2 | -1.32 | 2.5% | 0.016 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 106 | hl_shadow:xyz_carry | T4 | 30 | -244 | -8.1 | 10,000 | -244 | -1.59 | -0.54 | 0.00 | -7.2 | -0.64 | 3.2% | 0.128 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 107 | hl_shadow:xs_ml_net | T4 | 31 | -264 | -8.5 | 10,000 | -264 | -2.85 | -0.59 | -0.02 | -10.7 | -0.70 | 6.3% | 0.053 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 108 | hl_shadow:overnight_held | T4 | 31 | -269 | -8.7 | 10,000 | -269 | -0.91 | -0.28 | 0.15 | +14.4 | 0.56 | 9.8% | 0.152 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 109 | hl_shadow:unlock_hl | T4 | 31 | -311 | -10.0 | 10,000 | -311 | -3.33 | -0.94 | 0.09 | +3.2 | 0.45 | 4.1% | 0.035 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 110 | hl_shadow:night_fade | T4 | 31 | -378 | -12.2 | 10,000 | -378 | -1.19 | -0.45 | 0.06 | -1.8 | -0.07 | 8.8% | 0.136 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 111 | hl_shadow:twin_gap | T4 | 31 | -380 | -12.2 | 10,000 | -380 | -6.61 | -2.53 | 0.01 | -10.3 | -1.98 | 4.3% | 0.001 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 112 | hl_shadow:unlock_30_hl | T4 | 31 | -453 | -14.6 | 10,000 | -453 | -3.35 | -1.18 | 0.13 | +4.1 | 0.51 | 6.0% | 0.031 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 113 | estate:superatr_breadth | T4 | 22 | -330 | -15.0 | 10,000 | -330 | -3.29 | -0.96 | -0.16 | -31.3 | -3.33 | 5.4% | 0.121 | NEGATIVE_NOT_DISTINGUISHABLE | STALLED since 2026-11-30; LOSING |
| 114 | estate:lab_robot_momentum | T4 | 30 | -532 | -17.7 | 10,000 | -532 | -4.95 | -1.40 | -0.05 | -24.6 | -1.61 | 6.2% | 0.002 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 115 | desk_books:lever_fade | T4 | 8 | -463 | -17.8 | 10,000 | -463 | -16.11 | -2.20 | 0.03 | -56.8 | -1.95 | 4.6% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 116 | hl_shadow:combo_lock_25 | T4 | 19 | -414 | -20.7 | 10,000 | -414 | -5.29 | -1.23 | -0.04 | -26.9 | -1.52 | 5.0% | 0.031 | NEGATIVE_NOT_DISTINGUISHABLE |  |
| 117 | desk_books:learner_day | T4 | 9 | -582 | -22.4 | 10,000 | -582 | -3.44 | -0.84 | -0.44 | -48.8 | -0.95 | 9.2% | 0.000 | IRREGULAR_NOT_TESTED |  |
| 118 | desk_books:fresh_fade | T4 | 2 | -130 | -64.9 | 10,000 | -130 | -21.33 | -3.16 | - | - | - | 1.3% | - | IRREGULAR_NOT_TESTED |  |
| 119 | hl_shadow:premium_fade | T4 | 31 | -2,128 | -68.7 | 10,000 | -2,128 | -3.88 | -1.44 | 0.05 | -63.5 | -1.18 | 21.3% | 0.038 | NEGATIVE_NOT_DISTINGUISHABLE | LOSING |
| 120 | estate:ma50_trend_hold | T4 | 20 | -1,865 | -93.2 | 10,000 | -1,865 | -4.35 | -1.09 | 0.78 | +8.5 | 0.34 | 23.5% | 0.026 | NEGATIVE_NOT_DISTINGUISHABLE |  |

### T2 ledger books: where the dollars came from (own capital, $)

| book | price | funding | cost | borrow | net | turnover a year | capacity @1% ADV (P90) | impact drag $10k / $100k / $1M / $10M |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| ledger:full_stack_b | +719 | +103 | 50 | 12 | +761 | 69x | $1,814,386 | 1.1% / 3.4% / 10.7% / 34.0% |
| ledger:pilot_core | +342 | +42 | 13 | 0 | +370 | 49x | $612,073 | 1.2% / 3.8% / 11.9% / 37.8% |
| ledger:hl_core | +331 | +50 | 12 | 0 | +369 | 22x | $2,068,300 | 0.2% / 0.7% / 2.3% / 7.4% |

### Capacity of the paper runners (fills at the mid, so turnover is real but cost is not)

| book | fills used | turnover a year | capacity @1% ADV (P90) | impact drag $10k / $100k / $1M / $10M |
|---|---:|---:|---:|---|
| runner:stack_combo | 1216 | 181x | $1,923,912 | 2.6% / 8.1% / 25.6% / 81.1% |
| runner:stack_dyn | 1299 | 197x | $1,902,629 | 2.9% / 9.2% / 29.2% / 92.4% |
| runner:stack_lab | 886 | 88x | $2,916,677 | 0.8% / 2.6% / 8.3% / 26.4% |
| runner:pilot_twin | 212 | 84x | $790,076 | 2.4% / 7.7% / 24.5% / 77.4% |
| runner:netted_pilot_twin | 280 | 87x | $786,446 | 2.5% / 7.8% / 24.6% / 77.8% |
| runner:stack_max | 1224 | 131x | $1,999,640 | 1.7% / 5.5% / 17.4% / 55.0% |
| runner:stack_c | 595 | 70x | $2,428,726 | 0.8% / 2.5% / 7.9% / 24.8% |
| runner:stack_core | 878 | 391x | $1,011,830 | 13.2% / 41.8% / 132.1% / 417.9% |
| runner:stack_best | 1096 | 162x | $2,145,998 | 2.0% / 6.4% / 20.3% / 64.1% |
| runner:stack_all | 1033 | 144x | $2,452,121 | 1.9% / 6.1% / 19.1% / 60.5% |
| runner:stack_omni | 2140 | 588x | $455,734 | 21.1% / 66.8% / 211.3% / 668.1% |
| runner:stack | 250 | 66x | $1,311,394 | 0.9% / 2.8% / 9.0% / 28.4% |
| runner:stack_max_1k | 541 | 256x | $1,863,466 | 3.7% / 11.8% / 37.3% / 117.8% |
| runner:stack_n | 733 | 85x | $1,709,968 | 1.2% / 3.8% / 12.0% / 37.9% |
| runner:paper | 171 | 26x | $2,081,552 | 0.3% / 0.8% / 2.6% / 8.4% |

### T1 testnet account (real order path, testnet economics)

2143 fills from 2026-11-22 to 2026-11-25: realised $-8,496.60 (fees $-372.69, funding $-1,117.93) on $857,572 traded, 4.346 bp fee a fill. testnet economics: funding and books differ from mainnet (GROUND_TRUTH 1.1); dollars are not an edge estimate

### T5 signal labs (not books)

108 cells; bar t >= 3.9 at the 28/56/112/182-day looks (next look at day 28); 0 at the bar; 30 cells whose cost alone (turnover x 7 bp) is above the best gross edge any cell has shown (167.8 bp a day).

| lab | source | universe | signal | hold h | days | gross bp/d | net bp/d | t net | turnover/d |
|---|---|---|---|---:|---:|---:|---:|---:|---:|
| tape_lab | tape_lab | xyz | premium | 24 | 17 | 48.8 | 31.0 | 1.27 | 2.55 |
| fwd_desk | wallet | crypto | ranked_chg | 24 | 12 | 64.0 | 50.6 | 1.21 | 1.91 |
| tape_lab | tape_lab | xyz | funding | 24 | 17 | 46.8 | 29.0 | 1.12 | 2.53 |
| tape_lab | tape_lab | crypto | premium | 24 | 19 | 59.4 | 46.5 | 0.97 | 1.85 |
| tape_lab | tape_lab | crypto | spread_bp | 24 | 19 | 64.3 | 56.2 | 0.95 | 1.16 |
