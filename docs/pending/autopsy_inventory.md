# Autopsy inventory: every failed, dropped, retired or not-traded cluster (2026-11-20)

For the main agent. Read only from docs/HL_EDGE.md (sections 2 to 119), docs/ESTATE_LEDGER.md (clusters 211 to 253, which HL_EDGE counts but
does not write out) and the modules' docstrings. Nothing was run on real data: the cloud has no data/ folder.

**Bars, as the registry uses them.** "Neutral bar": development Sharpe above 0.75, positive a day late and at double cost, random-signal
control mean at or below zero (`hl_more.passes_neutral`, `hl_multi.passes_dev`). "Long bar": the same, but above the control's mean plus 2 sd
of the same spells on random dates (`hl_more.passes_long`). "Holdout": Sharpe above 0.5, late and double cost positive (`survives`).
"Gates": `PORTFOLIO_GATES` (PF > 1.2, PSR > 0.95, DSR > 0.90, bootstrap 95 % DD < 25 %, 100+ trades). "Must beat X": development Sharpe
above the named book's on the same dates.

**Audit column.** `A` = module read line by line for the 13 bug classes in the task; `S` = only its shared engine read (the engine is `A`);
`N` = not read in this pass. `BUG` = a bug was found, fixed and tested (docs/pending/autopsy_amendments.md).

## Section 2 to 7: the venue's own edges (apex/hl_edge.py, hl_search2.py, hl_search3.py, hl_wallets.py)

| Section | Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|---|
| 4 | 37 | `floor_carry` as registered | hl_edge.py carry | fails | Sharpe -0.34 on UBTC/UETH placeholder prints (replaced by 44) | A |
| 4 | 38 | `venue_spread`, `native_carry`, `hlp_follow`, `hlp_fade`, `attention_fade` | hl_edge.py native | fails dev | 0.33, 0.07, -0.28, -1.41, -2.18 under 0.75 | A |
| 6 | 39 | `follow_smart`, `follow_control`, `fade_dumb` | hl_wallets.py | fails | t 1.64 under 2; beat over control t 0.83 | A |
| 5 | 40 | vault top five | hl_edge.py vaults | dropped | Sharpe -0.55; selection adds nothing | A |
| 4 | 41 | `hlp_slow`, `venue_spread_liquid` | hl_edge.py followups | fail holdout | 0.06 and -2.59 under 0.5 | A |
| 4 | 42 | `book_hybrid`, `book_native`, `native_mom`, `native_trend` | hl_edge.py crypto | fail | hybrid holdout 0.43, DSR 0.25 | A |
| 5 | 43/45 | `binance_carry` whole record | hl_edge.py, hl_search3.py | fails a gate, still traded in `hl_core` | DSR 0.59 under 0.90 | A |
| 4 | 44 | floor carry from first real trading | hl_edge.py carry | fails a gate | 57 position changes under 100 | A |
| 6 | 46 | `venue_gap` | hl_search2.py spread | fails holdout | -1.69 | A |
| 6 | 47 | `oi_growth_fade`, `liq_reversal` | hl_search2.py flows | fail dev | 0.45, -3.34 | A |
| 6 | 48 | `young_short` | hl_search2.py flows | fails holdout | -0.69 | A |
| 6 | 49 | `carry_rotation` | hl_search2.py rotation | fails, not scored forward | margin model: DSR 0.34, 68 trades under 100 | A |
| 6 | 50 | `rotation_calm`, `floor_carry`, `hype_carry` (margin charged) | hl_search2.py calm | fail a gate | under 100 trades; `hype_carry` kept as a sleeve | A |

## Section 8 to 12: books on the venue, builder markets, quant (hl_search3, hl_multi, hl_pm, hl_xyz, hl_quant)

| Section | Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|---|
| 8 | 52 | `hype_flow` | hl_search3.py flow | fails | beat over control t 0.14 | A |
| 8 | 53 | `weekly_reversal` | hl_search3.py reversal | fails dev | -0.95 | A |
| 8 | 54 | `core_turbo_20`, `core_turbo_30` | hl_search3 / fund | fail a gate, paper only | DSR 0.83, 0.78 | S |
| 9 | 55 | `hl_prime` | hl_search3 / perp_book | fails | DSR 0.73, replacement rule | S |
| 10 | 57 | `low_vol`, `lottery` | hl_multi.py anomalies | fail holdout | 0.28, 0.20 | A |
| 10 | 57 | `resid_mom` | hl_multi.py | fails dev | 0.30 | A |
| 10 | 58 | `hl_multi` 20 % and 30 % | hl_multi.py multi | fail a gate | DSR 0.76, 0.66 (10 % passes, not adopted) | A |
| 10 | 59 | `majors_trend` (60 not run) | hl_multi.py majors | fails dev | 0.65, and under its always-held control | A |
| 11 | 63 | `overnight` | hl_xyz.py | fails dev | -0.55 against held 0.99 (see note 2 in the amendments file) | A |
| 11 | 64 | `xyz_carry` | hl_xyz.py carry | fails dev | -3.06 | A |
| 11 | 65 | `dex_gap` | hl_xyz.py | fails | -0.05 whole record | A |
| 11 | 66 | `xyz_crowd` | hl_xyz.py carry(flip) | fails holdout | -2.65 | A |
| 11 | 68 | `night_fade` | hl_xyz.py | fails holdout | -0.01 | A |
| 11 | 70 | `twin_gap` | hl_xyz.py | fails | -2.49 (control exit not like-for-like; known, section 72) | A |
| 11 | 71 | `lever_gap` | hl_xyz.py | fails | -3.57 | A |
| 11 | 72 | `premium_fade` | hl_xyz.py | fails dev | -0.72 | A |
| 11 | 74 | `stack_guard` | hl_xyz.py | not adopted, paper | gave up a seventh of return for no smaller DD | A |
| 12 | 75 | `xs_ml` | hl_quant.py | fails holdout | 0.28 | A |
| 12 | 76 | `pca_statarb` | hl_quant.py | fails dev | 0.30 (1.21 before cost) | A |
| 12 | 77 | `regime_mix` | hl_quant.py | fails the gates, no conclusion | gates | A |
| 12 | 78 | `xs_ml_net` | hl_quant.py | survives its bar, fails gates, not in the stack | DSR 0.19 | A |

## Section 13 to 19: more sleeves (hl_more, hl_pool, hl_cross, hl_angles, hl_events, hl_plus)

| Section | Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|---|
| 13 | 79 | `tom` | hl_more.py | fails dev | -0.27 (long bar) | A |
| 13 | 80 | `index_dip` | hl_more.py | fails dev | 0.04 | A |
| 13 | 81 | `funding_spike` | hl_more.py | fails dev | 0.41 | A |
| 13 | 82 | `capitulation` | hl_more.py | fails dev | -0.07 | A |
| 13 | 83 | `alt_weekend` | hl_more.py | fails dev | -0.25 | A |
| 13 | 84 | `smart_gap` | hl_more.py | fails dev | 0.01 | A |
| 13 | 85 | `alpha_pool` | hl_pool.py | fails holdout | 0.10 | A |
| 13 | 86 | `alpha_online` | hl_pool.py | fails dev | 0.33 | A |
| 13 | 87 | `statarb_slow` | hl_pool.py | fails dev at the bar | 0.75, not above 0.75 | A |
| 13 | 88 | `carry_har` | hl_pool.py | survives, weekday luck, not adopted | holdout 0.77, DSR 0.23 | A |
| 14 | 89, 90 | `x_carry`, `x_carry_all` | hl_cross.py | fail holdout | +2.8 % a year under 6 % | A |
| 14 | 91 | `spot_led` | hl_cross.py | fails dev | -0.61 | A |
| 14 | 92 | `tradfi_gap` | hl_cross.py | fails dev | -0.29 | A |
| 14 | 93 | `tradfi_fund` | hl_cross.py | fails dev | -5.03 | A |
| 14 | 94 | `tvl_gap` | hl_cross.py | fails dev | -0.59 | A |
| 14 | 95 | `stable_flow` | hl_cross.py | fails dev | 1.00 under control mean + 2 sd (1.16) | A |
| 14 | 96, 97 | `carry_stagger`, `har_stagger` | hl_pool.py | fail holdout | -0.01, 0.03 | A |
| 15 | 99 | `hl_low_vol` | hl_angles.py | fails holdout | 0.06 (holdout crosses the volume seam, see BUG B) | A, BUG B (holdout only) |
| 15 | 100 | `hl_lottery` | hl_angles.py | fails dev | 0.70 | A |
| 15 | 101 | `hl_resid_mom` | hl_angles.py | fails holdout | 0.28 (seam, as above) | A, BUG B (holdout only) |
| 15 | 102 | `hl_reversal` | hl_angles.py | fails dev | -1.09 | A |
| 15 | 103 | `hl_statarb` | hl_angles.py | fails dev | -0.80 | A |
| 15 | 104 | `hl_pool` | hl_angles.py | fails holdout | -0.15 (seam, as above) | A, BUG B (holdout only) |
| 15 | 105 | `carry_beta0` | hl_angles.py | fails dev | 0.68, must beat plain 1.29 | A |
| 15 | 106 | `carry_calm` | hl_angles.py | fails dev | 1.24 under plain 1.29 | A |
| 15 | 107 | `binance_calm` | hl_angles.py | fails dev | 0.67 under plain 1.05 | A |
| 15 | 108 | `spot_debut` | hl_angles.py | fails dev | -0.52 | A |
| 15 | 109 | `vrp_timing` | hl_angles.py | fails dev | 1.19 under control + 2 sd (1.50) | A |
| 15 | 110 | `proxy_gap` | hl_angles.py | fails dev | -0.47 | A |
| 15 | 111 | `xyz_reversal` | hl_angles.py | fails dev, holdout never opened | -2.24, under its control -1.28 | A |
| 15 | 112 | `bn_fade` | hl_angles.py | does not replicate | t 0.96 under 1.5 | A |
| 15 | 113 | Binance move traded on `xyz` | hl_angles.py | not added | +0.083 % without the best three weekends | A |
| 16/17 | 114, 115 | `earn_premium`, `pead` | hl_events.py | fail dev | -0.09, 0.01 | A |
| 16 | 116 to 120 | `fomc_drift`, `spy_vrp`, `vix_curve`, `credit_timing`, `risk_on_btc` | hl_events.py | fail dev | 0.34, 0.05, -0.11, 0.07, 0.24 | A |
| 16 | 121, 122 | `carry_spread`, `hl_har7` | hl_events.py | survive their bar, add nothing | holdout under plain carry | A |
| 16 | 123, 125 | `carry_tight`, `venue_blend` | hl_events.py | fail dev | 0.11, 0.70 | A |
| 18 | 129, 130 | `carry_fill`, `carry_daily` | hl_plus.py | fail must-beat | 1.06, 1.49 under `carry_wide` 1.60 | A |
| 18 | 131 | `hl_spike` | hl_plus.py | fails dev | -0.48 | A |
| 19 | 132 to 136 | `hl_mom28`, `hl_amihud`, `hl_turnover`, `hl_quiet`, `hl_oi_fade` | hl_plus.py | fail dev | 0.00, -1.17, -2.75, -1.46, -0.60 | A |
| 19 | 137 | `pm_btc` | hl_plus.py | fails | later dates +2.4 % under cash | A |

## Section 20 to 35: sizing, supply, flow, notices, depth, term, absorption

| Section | Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|---|
| 21 | 142 | `hl_trend100` | hl_plus.py more | fails holdout | 0.48 under 0.5 (holdout crosses the volume seam, see BUG B) | A, BUG B (holdout only) |
| 21 | 143, 144 | `carry_agree`, `carry_seasoned` | hl_plus.py more | fail must-beat | 0.89, 1.03 under `carry_cap` 1.52 | A |
| 22 | 145, 146 | `carry_rank`, `carry_blend` | hl_size.py | fail must-beat | 1.24, 1.08 under 1.52 | A |
| 22 | 147 | `hype_dynamic` | hl_size.py | fails | Sharpe 6.19 under 7.55 | A |
| 22 | 151 | `unlock_insider` | hl_size.py | fails must-beat | 0.73 under 0.82 | A |
| 23 | 153 | `low_float` | hl_onchain.py | survives, not added, not scored forward | lowers the netted book's holdout Sharpe | A |
| 23 | 154 to 157 | `holder_yield`, `revenue_yield`, `fee_growth`, `chain_flow` | hl_onchain.py | fail dev | no book; 0.02; -0.96; -0.52 | A |
| 23 | 158 | `composite` | hl_onchain.py | fails must-beat | under "both, netted" | A |
| 24 | 161 to 166 | `unlock_usd`, `unlock_ex_insider`, `unlock_cliff`, `sector_mom`, `mcap_size`, `hack_short` | hl_supply.py | fail dev | 0.14, 0.86, 1.08 (must beat 1.28), -0.10, -1.55, 7 events under 20 | A |
| 25 | 170 to 172 | `market_unlock`, `fear_buy`, `hash_ribbon` | hl_supply.py more | fail dev | -0.20, 0.06, 0.45 (long bar) | A |
| 26 | 173, 174, 175, 178 | `unlock_180`, `unlock_365`, `dilution_past`, `near_high` | hl_crowd.py | pass alone, fail the netted test | lower holdout Sharpe than the base | A |
| 26 | 176, 179, 180, 181 | `dilution_turn`, `wiki_surge`, `wiki_quiet`, `cot_pressure` | hl_crowd.py | fail dev | -0.52, -1.18, -0.38, -0.80 | A |
| 26 | 177 | `token_age` | hl_crowd.py | fails holdout | 0.23 | A |
| 27 | 182 to 188 | `trade_size`, `taker_fade`, `us_tug`, `hour_skew`, `smooth_mom`, `us_share`, `leverage_share` | hl_flow.py | fail dev | -0.28, -1.53, 0.21, -0.64, 0.63, -1.07, -0.05 | A |
| 27 | 189 | `best_hours` | hl_flow.py | fails dev | -1.67 (long bar) | A |
| 28 | 191 | `net_band_wide` | hl_turnover.py | fails holdout at $1M | 1.86 under base 1.87 | N |
| 28 | 192 | `net_glide` | hl_turnover.py | fails dev | 1.62 under base 2.14 | N |
| 29 | 194 to 196, 198 to 203 | `kimchi_rel`, `korea_surge`, `kimchi_market`, `mvrv_low`, `active_growth`, `tff_managers`, `net_liquidity`, `etf_flow`, `basis_low` | hl_wide.py | fail dev | 0.50, -0.69, 0.02, -0.34, 0.74 (by 0.01), 0.00, 0.50, 1.30 under 1.90, 0.07 | A |
| 29 | 197 | `upbit_listing` | hl_wide.py | survives on Binance's list, fails the written test | lowers the netted book's Sharpe; 21 events on this venue | A |
| 30 | 204 | `warned_short` | hl_notice.py | fails dev | random-short control mean 0.51 above zero | A |
| 31 | 205, 206 | `mm_exit`, `depth_skew` | hl_depth.py | fail dev | -0.35, -2.20 | A |
| 32 | 207 | `leverage_cut` | hl_notice.py | fails dev | control mean 0.63 above zero | A |
| 33 | 208 | `term_carry` | hl_term.py | fails dev | -3.75 | A |
| 34 | 209 | `absorb_low` | hl_absorb.py | fails dev | 0.81 under control + 2 sd (1.12) | S |
| 35 | 210 | `vp_absorption` | vp_delta.py | fails dev | -29.82 | N |

## Clusters 211 to 253 (docs/ESTATE_LEDGER.md; the owner's estate and round four)

| Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|
| 211, 214 to 218 | SuperATR 5m, gold slower, TTrades, Scalp Slayer, V2, eight screened | tv_gold.py | fail | net of cost | N |
| 212, 213 | Throne LSTMs, lstm_v2 | throne_lstm.py, lstm_v2.py | fail | real but tiny, untradeable | N |
| 219, 220, 223 | `superatr_breadth` (fresh coins 0.38), beside carry | tv_gold.py, estate_shadow | fails the bar on fresh coins | 0.38 | N |
| 221 | Throne exits | throne_exits.py | fails | net -0.001 R | N |
| 224 to 227 | Scalper + DD on BTC, strategy lab, lab on gold, lab on 2026 | strat_lab.py | fail a bar or 2026 | per ledger | N |
| 228 | Throne's seven in the lab | throne_lab.py | none passes | | N |
| 229 | `regime_gate` | regime_gate.py | fails | random-gate p95 | N |
| 230 | Bayesian Trend rebuilt (18 variants) | bayes_v2.py | fails | | N |
| 237 | last bot rules | bot_rules.py | none passes | | N |
| 239 | cross-venue funding spread | - | stopped, not run, not counted | | - |
| 240 | `meta_alloc` | meta_alloc.py | fails | fixed weights stay | S |
| 241 | `hour_season` (basket, BTC, ETH) | hour_season.py | fails | late-US drift 4 to 8 bp, under one round trip | **A, BUG A** |
| 242 | `oi_div` | oi_div.py | fails | test 0.60, 2026 -1.25 | N |
| 243 | `lead_lag` | lead_lag.py | fails | negative after cost | N |
| 244 | `cascade_fade` | cascade_fade.py | fails | 2026 0.00 | S |
| 245 | `pairs_arb` | pairs_arb.py | fails | 2 of 55 pairs cointegrated | N |
| 246 | `bn_listing_long` | listing_long.py | fails | 20 and 1 held events | N |
| 247, 248 | alt/BTC trend, BTC-residual trend | trend_spread.py | fail | lose in 2026 | N |
| 249 | `vol_managed_band` | vol_band.py | fails one check | max DD -20.3 % against -19.6 % (see new angle 9) | A |
| 254, 255 | `xa_pairs`, `xa_pairs_gated` | statarb.py | fail dev, paper | -1.99, -0.47 | S (fixed and tested 2026-11-16) |
| 256, 257 | `twin_gated`, `lever_gated` | statarb.py / hl_xyz | fail | -0.20, -2.77 | S |

## Sections 97 to 107 (the newest)

| Section | Cluster | Name | Module | Verdict | Bar missed | Audit |
|---|---|---|---|---|---|---|
| 97 | 265 | `flow_mm` | flow_mm.py | fails, no paper book | -3.14 bp per dollar quoted; markout 0.05 bp under 0.5 | N |
| 98 | 266 | `factor_zoo` (438 formulas) | factor_zoo.py | none passes dev | DSR 0.01 or less | S |
| 99 | 267 | `move_fade`, `move_fade_crowd`, `move_fade_lvn` | move_fade.py | fail dev | -0.93, -0.71, -0.51 | A |
| 99 | 268 | `lvn_reject` | lvn_reject.py | fails dev | -2.41 | N |
| 99 | 269 | `inflow_majors`, `inflow_carry` | hl_inflow.py | fail dev | 0.78 under always-on 1.60; 0.20 | A |
| 100 | 270 | `cross_venue` | cross_venue.py | not run (no venue data) | - | - |
| 100 | 271 | `per_market` | per_market.py | fails | t -0.60 and -1.93 | A |
| 105 | 277 | `leg_exits` tp4, trail2, trail3 | leg_exits.py | fail | every sleeve worse than holding | A |
| 106 | 278 | `vwap_ema` (three exits) | vwap_ema.py | fail | Sharpe -34 to -32 | N |
| 106 | 279 | `exit_suite` (five exits) | leg_exits.py suite | fail | every daily difference negative | A |
| 107 | 280 | `exit_learn` (four readings) | exit_learn.py | fail | AUC 0.503 / costs | S |

## Retired or not traded, outside a cluster's verdict

- `stack_max_1k`'s hourly paper runs retired (commit 817c8fa; records kept). Not a research verdict.
- HQ_REVIEW_2026-11-16: the Plug OS Gemini bot (-0.22 R a call), ai-trading-robot, the polymarket bot and enigma retired with their records.
- MASTER_PLAN clusters 1 to 36 (its kill list, including `funding_clock` in apex/edges.py) predate HL_EDGE's numbering and are outside this pass; see note 3 in the amendments file.
- Clusters 281 to 290 are registered and have no result yet; 258 to 264, 272 to 276 are forward or not yet run. None is a failure.

**Count.** 131 rows covering 192 cluster numbers (ranges counted in full) in HL_EDGE and the estate ledger. The shared engines under
all of them were audited (`hl_edge.xs_book`/`balanced`/`report`, `hl_multi._net`/`weights`, `broad.eligible`/`run`, `portfolio.vol_target`,
`backtest.metrics`, `hl_more.Sleeve`/`random_spells`/`spike_weights`, `hl_angles.hl_weights`/`hl_net`, `hl_pool.stagger_weights`,
`hl_search3.extended_panel`); 28 cluster modules were read in full (`A`), 7 through their engine only (`S`), and 16 not read (`N`, mostly the estate's TradingView, Throne and lab rules, whose verdicts are net-of-cost failures by wide margins).
