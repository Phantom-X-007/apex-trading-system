# Autopsy amendments to docs/HL_EDGE.md (2026-11-20; same rules fixed, no new trial)

For the main agent to merge, one amendment per affected cluster. Each is the registered rule with a bug removed, so **none adds to the trial
count**. Nothing here moves a bar, a threshold, a date or a holdout. Written in the cloud, which has no data: no figure below was re-run.

## Amendment to cluster 241, `hour_season` (ESTATE_LEDGER task 24; module apex/hour_season.py)

**The bug.** Funding was counted at the wrong interval. `bar_funding` charged a held bar only when it ended at 00, 08 or 16 UTC. Binance runs
many perps on 4-hour or 1-hour funding, as `apex/venue_profiles.py` now records (venue default 8 h, "some symbols 4h/1h"). On those coins a
long held over a bar ending at 04, 12 or 20 UTC (or any hour, on a 1-hour coin) paid nothing, and a short received nothing, although the
settlement is in the coin's own record (`bayes_v2.funding`, per settlement). The `funding_covered` share was measured on the same 8-hour grid.
BTC and ETH settle every 8 hours, so the BTC and ETH books are unchanged. Only the basket book (31 build coins, 14 test coins, 20 in 2026)
could change, and only on its 4-hour and 1-hour coins.

**The fix.** `hour_season.settles_at`: a bar ends at a settlement when it ends on the 8-hour grid (a missing rate there stays unknown, as
before) or at any time the coin's record shows a settlement. `bar_funding` and the coverage share both use it. The learned hours do not
change: `learn` reads returns only. A `--dev-only` mode learns on build and scores test (2020-23) only, so 2026 is not read again.

**The test.** `tests/test_hour_season.py`: `test_four_hour_coin_pays_the_04_settlement` and
`test_one_hour_coin_pays_every_held_hour_and_short_receives` fail on the code before the fix (cost only, no funding) and pass after it;
`test_eight_hour_coin_unchanged_by_the_fix` shows an 8-hour coin is charged exactly as before; `test_dev_only_rerun_never_reads_2026` shows
the rerun reads build and test only.

**The verdict.** Reopened for the development rerun only: `python -m apex.hour_season --dev-only` (research job `hour_season_autopsy`),
reported in `reports/hour_season_241_autopsy_dev.json`. The 2026 period was read with the original result and stays as recorded. The
registered pass needs test and 2026 both, so a development pass on the rerun cannot by itself change the cluster's FAIL: it would only say
the basket's test-period figure was mis-stated. Expected sign: the basket's long hours pay more funding on 4-hour coins in a market that
mostly pays longs, so the rerun most likely confirms the FAIL. No trial count change.

## Amendment to clusters 99, 101, 104 and 142 (holdout figures only), and to the known weaknesses of 117 and 119

**The bug.** A unit error at the seam of `hl_search3.extended_panel`, the loader of every "this venue's coins" book. After the bulk statistics
end (2026-04-03, `hl_edge.BULK_END`), daily dollar volume came from candles as `v x (open + close)`, which is twice `v x price`. Every other
reader in the repo takes candle dollars as `v x c` (`hl_xyz.load`, `hl_search3.venue_volume`, `hl_cross.tf_load`), and nothing showed that the
bulk file counts both sides. So unless the bulk file double counts, every $1M floor (`hl_edge.universe`) was half as strict after the seam,
the 10-largest slippage tier and the top-50 or top-100 lists mixed two scales inside the 30-day mean that straddles it, and `hl_amihud` and
`hl_turnover` read a jump. `meme_perps` (117) and `cap_study` (119) wrote this down as a known weakness, "unverified; not changed, as the loader
is shared".

**The fix.** Candle dollars are `v x c`, then put on the bulk file's own scale by `seam_scale`: the median ratio of bulk to candle dollars
over the last 90 days the two overlap (clipped to 0.25 to 4; 1.0 if they never overlap). If the bulk file does count both sides the measured
ratio is about 2 and nothing jumps either way. The scale is measured, not assumed.

**The test.** `tests/test_hl_search3_seam.py`: `test_volume_has_no_jump_at_the_seam[1.0]` fails on the code before the fix (the 30 days
after the seam read about twice the 30 days before) and passes after it; `[2.0]` passes on both, which is the case the old formula
happened to fit; `test_seam_scale_falls_back_to_one_without_overlap` covers the fallback.

**The verdicts.** No development period of a failed cluster reaches the seam: every `HL_DEV` ends 2025-06-30 and `XC_DEV_END` is the same.
So there is no development rerun to make; the dev figures in sections 15 to 29 are unchanged by construction. The holdouts of 99 (`hl_low_vol`),
101 (`hl_resid_mom`), 104 (`hl_pool`), 142 (`hl_trend100`, 0.48 against its 0.5 bar), 89 and 90 (`x_carry`, `x_carry_all`) run past the seam,
were each opened once, and are not reopened: by the registry's rule a second look after a fix is not new evidence. Written beside each: "its
holdout's last six months used a looser volume floor; not re-read". For 117 and 119, which have not run, the weakness is withdrawn: they read
the corrected loader from their first run. No trial count change.

## Checked and not changed (no amendment; written so the next audit does not repeat them)

1. **The long-side control (`hl_more.random_spells`) places each coin's spells apart**, so BTC and ETH, which the timing books hold
   together, are not held together in the control, and spells may overlap. Simulated in the cloud on a correlated pair with no-skill
   spells, 120 paths of 30 controls: the control's mean equals the rule's (0.415 against 0.407) and a no-skill rule clears mean + 2 sd 5 %
   of the time. So the control is if anything lenient, and it did not wrongly fail `stable_flow` (95), `vrp_timing` (109), `etf_flow`
   (202) or `absorb_low` (209).
2. **`overnight` (63) uses fixed UTC hours, 20:00 to 12:00**, which match the US cash close only in summer: from November to March the first
   hour is still a cash-session hour. The registration fixed those UTC hours, so this is the rule as registered, not a code fault. A
   DST-aware window would be a new rule and a new trial; on a development Sharpe of -0.55 against 0.99 held it is not proposed.
3. **Outside HL_EDGE's numbering.** `apex/edges.py funding_clock` (MASTER_PLAN, before cluster 37) reads "hot" funding as more than 1 bp a
   settlement and trades the 00/08/16 hours only, so on 4-hour coins its threshold is twice as loose and half the settlements are missing.
   Its verdict (49 times daily turnover) does not rest on that. `fund/hl_shadow.rebuild_funding` (the live `hl_core` signal's same-day
   estimate) uses the 8-hour formula on every coin, as its docstring says (0.72 to 0.85 tracking on 4-hour coins); that is a running
   book's documented approximation, not a failed verdict.
4. **`vol_band` (249) failed on max drawdown, -20.3 % against -19.6 %.** Its scaler `median / variance` is not normalised, so its mean
   is above 1 and the scaled book carries more average risk; the drawdown check compares books at different risk. That is how the bar was
   registered, so it stands. New angle 9 is the matched version, as a new trial.
5. **`leg_exits` (277, 279) random-exit control**: draws that land on a day already flat are skipped, so the control makes fewer exits
   than the rule. That makes the control closer to the held book, not easier; every rule failed first on its own negative daily difference.
6. **`hl_flow.window_book` (189)** counts a funding stamp at either end of the window; with 6-hour windows at most one can fall inside,
   and BTC and ETH settle every 8 hours, so it is right for the two coins it trades.
7. Shared engines read for sign, timing, units, annualisation and splits with nothing found: `hl_edge.xs_book`/`report`/`balanced`,
   `hl_multi._net`/`weights`, `broad.eligible`/`run`, `portfolio.vol_target`/`risk_parity`, `backtest.metrics`, `hl_more.spike_weights`,
   `hl_angles.hl_weights`/`hl_net`, `hl_pool.stagger_weights`/`trade_slowly`/`har_signal`, `hl_xyz` (fade, carry, gaps, premium,
   overnight), `hl_cross` (`xc_book`, `tf_book`, `tff_book`), `hl_wallets.daily_book`, `hl_term.spread_return`. Funding is charged to
   longs when positive everywhere; costs are in bp times 1e-4 once per unit traded; Sharpe uses 365 on daily crypto and 252 on ETF sessions.
