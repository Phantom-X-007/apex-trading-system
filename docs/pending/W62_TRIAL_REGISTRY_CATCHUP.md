# W62 F3 / F10: catching up the firm trial count (proposal only)

This is a proposal for the owner and the main agent. It changes no protected file: `docs/HL_EDGE.md`, `apex/trials.py` and
`tests/test_evidence_laneD.py` are untouched, and no study was re-run to write it. Every number below is copied from the cited doc.

## F3: `REGISTRY_TRIALS` has been 320 since 2026-11-21 while real-data trials kept running

`apex/trials.py:8` still reads `REGISTRY_TRIALS = 320`. Its last change was commit `5b0d8e72` on 2026-11-21. Since then, every
pending registration has reported DSR "at 320 trials" and left the count for the main agent to raise on merge. None was merged. So
every deflated Sharpe the firm computes today is deflated by too few trials. That flatters DSR; it never hurts it.

The clearest sign: `docs/pending/WAVE34A_RETIRED_RESURRECTION_CANDIDATES.md:93` already deflates its own verdicts at
`n_trials_effective = 422` (320 + 19 engines x 5 configurations + 7 discarded pilot variants).

### What ran on real data after 2026-11-21, and the increment each doc proposes

"Proposed +N" is the increment the study's own doc states, under the registry's "one cluster, N judged trials" convention. Where the
doc's DSR was deflated by more variants internally, that is in the last column. It is not added to +N, because HL_EDGE has so far
counted a cluster's internal grid inside the cluster.

| # | Family | Doc (registration / result) | Verdict | Proposed +N | Internal deflation, not added |
|---|---|---|---|---:|---|
| 1 | Wave 34-A retired-strategy resurrection (19 engines x 5 configurations, 7 discarded pilots) | `docs/pending/WAVE34A_RETIRED_RESURRECTION_CANDIDATES.md:93`, `apex/retired_strategy_resurrection_lab.py` | no candidate resurrected | **+102** | the doc itself already uses 422 |
| 2 | S3 session selection, books `basket`, `BTC`, `ETH` | `docs/pending/s3_session_selection_wf_pbo.md:4`, `docs/pending/W61_RESEARCH_GAP_AUDIT.md` section 4 | FAIL on all three | **+3** | |
| 3 | `roc_reset_v1`, two books (Binance perps crypto; HL xyz ETF stand-ins) | `docs/pending/roc_reset_v1.md:1` ("two books, two trials"), `W61_RESEARCH_GAP_AUDIT.md` A1a/A1b | crypto holdout -0.40 (opened once, `roc_reset_crypto` in `reports/holdout_openings.jsonl`); xyz dev -0.20 | **+2** | 8 cells per book, judged as one blend |
| 4 | `buy_the_breakers` (inverse of HL_EDGE 141) | `docs/pending/buy_the_breakers_inv141.md:107` | FAIL (29 events, t 0.26) | **+1** | |
| 5 | `cascade_follow` (O2a front-run-the-magnet, O2b ride-the-chain; inverse of C244) | `docs/pending/WAVE40G_SWEEP_14C_TOP10_CLOSURE.md` section 3, `docs/pending/liq_cascade_o2_merged_registration.md:32` | FAIL (development) | **+2** | same pair as the O2 registration: count once |
| 6 | `hour_season` (241) maker re-run on the queue kernel | `WAVE40G_SWEEP_14C_TOP10_CLOSURE.md` section 4 | FAIL (basket -0.75) | **+1** | |
| 7 | `lead_lag` (C243) maker re-cost, k 3.0 / H 6 | `docs/pending/lead_lag_maker_c243.md:83`, `WAVE40G_SWEEP_14C_TOP10_CLOSURE.md` section 4 | FAIL | **+1** | the doc leaves the decision to the main agent; it re-reads held dates at a new cost, so it is proposed as a trial |
| 8 | `round_numbers` maker-only | `docs/pending/round_numbers_maker_only.md:3` ("One trial") | FAIL | **+1** | |
| 9 | Cost-rejected maker re-reads: `volume_jam`, `higher_moments`, `aftershock_decay`, `cme_settlement` | `docs/pending/W61_A15_COST_REJECTED_MAKER_REREAD.md:7` | all four FAIL (section 7) | **+4** | holds {3, 6, 12} h for V, M, A (PBO over three holds) |
| 10 | Stop / throttle regime study (3x ATR + throttle, 4x ATR + throttle; legacy and no-throttle control are baselines) | `docs/pending/stop_throttle_regime_study.md:86-93` | partial FAIL (throttle binds 86.7 % of holdout days vs < 35 %) | **+2** | the doc names no number; two candidate policies were judged |
| 11 | Stop-grid ("straddle pyramid") EA | `docs/pending/stopgrid_trial.md:44` | FAIL | **+1** | 320 + 567 per stream, 9,959 study-wide |
| 12 | `hl_mm_engine` (queue-aware HL market maker) | `docs/pending/hl_mm_engine.md:213`, `docs/research/mm/REPORT.md` | FAIL | **+1** | 320 + 72 (4 families x 18) |
| 13 | `gold_sar` stop-and-reverse scalper | `docs/pending/gold_sar_scalper.md:184`, `docs/research/gold_sar/REPORT.md` | FAIL | **+1** | 320 + 216 x cells run |
| 14 | Shizu-Plus low-turnover structural lab (Wave 37-A, PR #370, 2026-11-30) | `apex/shizu_plus_alpha_lab.py:85` ("DSR deflates by REGISTRY_TRIALS + 6") | no sleeve passes | **+6** | no `docs/pending` registration exists: the module docstring is the only record |
| 15 | G2 protocol revenue (stream d) | `docs/pending/W61_A15_G2_PROTOCOL_REALITY.md:10` | FAIL (DSR 0.00) | **+1** | +0 if `ground_truth_g1_g2.md`'s +6 is merged first (it is not) |
| | **Named families, subtotal** | | | **+129** | |

### Also found: holdout openings with judged variants, after 2026-11-21

These two opened their holdouts on 2026-11-26 (`reports/holdout_openings.jsonl`, names `ineff-funding-2026-11-26/M3+M4` and
`ineff-cascades-2026-11-26/H3`). Their docs count judged variants, not one trial per cluster.

| Family | Doc | Proposed +N |
|---|---|---:|
| Funding-settlement mechanics, HL vs Binance (M3 27 variants + M4 2) | `docs/pending/inefficiency_funding_mechanics.md:142` | **+29** |
| Liquidation cascades, H3 liquidity provision (18 per venue x 2) | `docs/pending/inefficiency_liquidation_cascades.md:168` | **+36** |

### Totals and the owner's choice

- Named families: 320 + 129 = **449**.
- With the two inefficiency clusters as variant counts: 449 + 65 = **514**.
- The Wave 34-A study already chose 422 for itself. Any figure below 422 would make the registry lower than a number a study has
  already deflated by.

What the owner decides:
1. **The convention for internal grids.** This table follows "one cluster, N judged trials". Counting every internal grid point
   instead (hl_mm +72, stopgrid +9,959, gold_sar +216 per cell) would push the count into the thousands. The registry has never
   done that, so it is not proposed.
2. **Whether to merge the variant counts of the two inefficiency clusters (+65).** Their docs ask for it.
3. **Order of merging.** The cascade pair (row 5) and the O2 registration are one pair. Row 15 becomes +0 if the G1/G2 +6 is merged
   first.

### What else changes when the count moves (mechanical, for the main agent)

- `apex/trials.py:8` and the registry line in `docs/HL_EDGE.md` (protected: the owner or the main agent only).
- `tests/test_evidence_laneD.py` holds the constant equal to the registry's latest count (protected).
- `tests/test_live_edge_validator.py:72` and `tests/test_tuesday_strategy_certifier.py:110` assert `== 320` literally
  (`docs/pending/WAVE40G_SWEEP_14C_TOP10_CLOSURE.md:49`); they need the same bump.
- `docs/pending/BENCHMARK_CERTIFICATION_SPEC.md:106` names 320 as the default.

## F10: the four MT5 alpha sleeves have no registration

`apex/config.py:21` builds `ALPHAS` from `FastHull, FramaRegime, SmcPullback, Confluence, AsiaBreakout, TrendVT`. The four early-Nov
paper-book sleeves named in `AGENTS.md` are:

- `apex/alpha/trend_vt.py`
- `apex/alpha/asia_breakout.py`
- `apex/alpha/fast_hull.py`
- `apex/alpha/frama_regime.py`

A read-only grep of `docs/HL_EDGE.md` for `trend_vt`, `asia_breakout`, `fast_hull`, `frama_regime` (and the class names) on
2026-12-04 finds **no match**. They have no cluster number, no development or holdout window, no pass bar and no trial count. The
only written traces:

- `docs/ESTATE_LEDGER.md:78`: FastHull and FRAMA were "ported earlier (MASTER_PLAN)" from the owner's MT5 EAs.
- `docs/FUND_PLAN.md:60`: a `trend_vt` (21/63/252) sleeve in the fund plan.
- `docs/IDEA_TRIAGE.md:292` quotes the MASTER_PLAN kill list: "breakout and confluence rules on short bars (asia_breakout PF
  0.60-0.83, frama/smc PF 0.36-0.93)". So two of the four were already measured, and failed, without a registration.
- `apex/max_profit_cherry_pick_allocator.py`: runs `CRYPTO_H1_ASIA_SESSION_BREAKOUT` and `CRYPTO_H1_FAST_HULL_MOMENTUM` as allocator
  rows. These are unregistered results.

Proposed:
- One registration per sleeve in `docs/pending/`, written **before** any further real-data run. Each should state:
  - the venue (MT5 demo or tester only, per the MT5 rule);
  - the development window, ending before every sealed window in `apex/holdout_guard.SEALED_WINDOWS` that its data folder falls in;
  - a holdout that has not been read;
  - the GROUND_TRUTH section 6 pass bar.
- **+4** trials when the four are merged, since their parameters were chosen on data the firm has already seen.
- Until they are registered, a number from any of the four, such as the cherry-pick allocator's rows, should be labelled
  "unregistered" in the app.
