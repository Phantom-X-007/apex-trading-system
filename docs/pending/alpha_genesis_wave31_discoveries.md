# Wave 31-E — APEX Alpha-Genesis Meta-Engine Discoveries & 7-Killer Pre-Mortem Report

> **Deterministic Engine Output** — Generated directly by running `python -X specialize=0 -m apex.alpha_genesis_meta_engine --root .` against this live repository checkout (zero LLM hallucinations, zero live order paths, zero mutations to `docs/HL_EDGE.md` or `apex/trials.py`).
> **Governance Posture:** `PAPER_SHADOW_ONLY = True` | `LIVE_ORDER_CAPABLE = False` | `REGISTRY_TRIALS = 320` | `Control Center Target = v21.12.0`
> **Deterministic Fingerprints:** `inventory_sha256 = 34e524193686a110...` | `snapshot_sha256 = 2f7240978229c40b...`

---

## 1. Real Repository Universe Scan Summary

| Scanned Estate Layer | Count | Notes |
|---|---:|---|
| `apex/strategies/*.py` | 70 | Offline research/alpha strategy modules (AST read-only scan) |
| `apex/fund/*.py` | 58 | Fund allocators, certifiers, shadow runners & tamper-evident ledger metadata |
| `docs/pending/*.md` | 184 | Pre-registered trial drafts, math specs & audit documents |
| Closed / Settled Registry (`apex/idea_generator_guard.py`) | 21 | Canonical closed verdicts guarded against redundant re-proposals |
| Curated Master Strategy Synthesis Seeds | 20 | Documented failures, cost-rejects, TradFi twins & Hard Line 1 boundary seeds |
| **Total Scanned Inventory Records** | **353** | `inventory_sha256`: `34e524193686a110e91b6ccf640504b8ae0ca435009a9dd71bbc27f59bdf1977` |

### Operator & Pre-Mortem Verdict Distribution

| 5-Operator Breakdown | Synthesized | | 7-Killer Pre-Mortem Verdicts | Count |
|---|---:|---|---|---:|
| `INVERSE_COUNTERPARTY_MIRROR` | 3 | | `PROMOTE_TO_REGISTERED_TRIAL` | 18 |
| `CLEANUP_BACKSTOP_TWIN` | 9 | | `FIX_EXECUTION_FIRST` | 1 |
| `MAKER_FEE_TIER_REROUTE` | 7 | | `COUPLE_BEFORE_RETRY` | 13 |
| `CROSS_DOMAIN_TWIN` | 4 | | `PARK_NO_EDGE` | 5 |
| `ORTHOGONAL_MULTI_DESK_COUPLING` | 14 | | **Hard Line 1 Blocked -> Legal Twin Flips** | **4** |

---

## 2. Ranked Newly Discovered Clean Meta-Edges & 7-Killer Survival Scores

| Rank | Candidate ID | Operator | Desk | Net bps (RT) | Coupled SR | DSR@320 | Survival Score | Killers Passed | Verdict |
|---:|---|---|---|---:|---:|---:|---:|---:|---|
| 1 | `couple_c09_c10_rate_box_x_o1_crisis_hedge` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Rate | 94.41 | 2.8256 | 0.5240 | **98.40** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 2 | `couple_weather_ensemble_x_carry_max_enb` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Weather | 130.00 | 2.0086 | 0.2164 | **97.46** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 3 | `couple_c14_o1_liquidator_x_meme_collapse` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Liq & Oracle | 150.00 | 1.9522 | 0.2147 | **96.56** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 4 | `cleanup_o1_multichain_flash_liquidator` | `CLEANUP_BACKSTOP_TWIN` | Liq & Oracle | 175.00 | 1.6696 | 0.0996 | **96.05** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 5 | `cleanup_hl1_twin_o4_manip_radar_and_o1_liquidator` | `CLEANUP_BACKSTOP_TWIN` | Liq & Oracle | 140.00 | 1.4397 | 0.1170 | **95.51** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 6 | `couple_weekend_fade_x_c04_twap_c11_o2_veto` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Fade & Shocks | 57.54 | 2.6823 | 0.5056 | **95.50** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 7 | `twin_g2_onchain_thermal_camera_perps` | `CROSS_DOMAIN_TWIN` | Ground-Truth | 84.41 | 1.4311 | 0.2247 | **94.36** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 8 | `couple_carry_sameday_x_o1_liq_and_c09_rate` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Carry | 50.41 | 3.2500 | 0.7169 | **94.24** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 9 | `couple_c06_depeg_redemption_x_extreme_funding` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Flow/Detective | 159.00 | 1.3388 | 0.3203 | **91.87** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 10 | `couple_seed_dex_lvr_backrun_h14_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Flow/Detective | 24.00 | 1.6066 | 0.0470 | **91.27** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 11 | `cleanup_i2_depeg_redemption_psm_backstop` | `CLEANUP_BACKSTOP_TWIN` | Flow/Detective | 139.00 | 0.9171 | 0.2680 | **89.15** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 12 | `twin_c05_weather_ensemble_to_xyz_energy` | `CROSS_DOMAIN_TWIN` | Weather | 41.04 | 1.0133 | 0.2108 | **87.82** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 13 | `cleanup_hl1_twin_h2_bundler_exit_and_shield_c08` | `CLEANUP_BACKSTOP_TWIN` | Meme | 49.00 | 1.2404 | 0.1635 | **86.72** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 14 | `cleanup_h14_atomic_lvr_backrun_searcher` | `CLEANUP_BACKSTOP_TWIN` | Flow/Detective | 24.00 | 1.2713 | 0.0133 | **86.36** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 15 | `couple_catbond_vrp_x_carry_combo2` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Fade & Shocks | 31.41 | 1.1931 | 0.2211 | **84.79** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 16 | `couple_seed_same_asset_hip3_twins_c256_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Flow/Detective | 14.74 | 1.5457 | 0.1390 | **82.90** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 17 | `cleanup_hl1_twin_h1_wash_radar_and_h3_real_mm` | `CLEANUP_BACKSTOP_TWIN` | Flow/Detective | 37.00 | 1.1373 | 0.1463 | **82.05** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 18 | `inv_o2_cascade_follow_magnet` | `INVERSE_COUNTERPARTY_MIRROR` | Liq & Oracle | 15.50 | 0.7148 | 0.0826 | **74.78** | 7/7 | `PROMOTE_TO_REGISTERED_TRIAL` |
| 19 | `couple_seed_round_numbers_maker_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Fade & Shocks | 5.41 | 1.7537 | 0.1549 | **57.35** | 5/7 | `FIX_EXECUTION_FIRST` |
| 20 | `twin_r2_deribit_usdc_box_vs_hl_carry` | `CROSS_DOMAIN_TWIN` | Rate | 100.41 | 1.0257 | 0.3085 | **65.92** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 21 | `couple_c15_g1_thermal_x_s1_overnight` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Ground-Truth | 93.04 | 1.0495 | 0.2296 | **65.92** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 22 | `maker_reroute_seed_carry_sameday_137` | `MAKER_FEE_TIER_REROUTE` | Carry | 47.17 | 2.1547 | 0.3289 | **65.60** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 23 | `maker_reroute_seed_weekend_fade_ramp` | `MAKER_FEE_TIER_REROUTE` | Fade & Shocks | 54.88 | 1.1737 | 0.2225 | **64.85** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 24 | `cleanup_hlp_bounded_inventory_absorber` | `CLEANUP_BACKSTOP_TWIN` | Liq & Oracle | 23.41 | 1.1942 | 0.1314 | **63.39** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 25 | `couple_seed_overnight_tug_of_war_v10_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Session | 11.34 | 1.6616 | 0.1254 | **62.46** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 26 | `inv_s1_xyz_overnight_vs_intraday_alo` | `INVERSE_COUNTERPARTY_MIRROR` | Session | 13.74 | 1.2767 | 0.0548 | **62.22** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 27 | `cleanup_catbond_wing_hedged_vrp` | `CLEANUP_BACKSTOP_TWIN` | Fade & Shocks | 25.41 | 0.8749 | 0.1740 | **62.03** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 28 | `inv_buy_the_breakers_alo_forward` | `INVERSE_COUNTERPARTY_MIRROR` | Fade & Shocks | 27.91 | 0.7721 | 0.2047 | **61.57** | 5/7 | `COUPLE_BEFORE_RETRY` |
| 29 | `maker_reroute_seed_same_asset_hip3_twins_c256` | `MAKER_FEE_TIER_REROUTE` | Flow/Detective | 14.27 | 1.1355 | 0.0678 | **61.28** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 30 | `maker_reroute_seed_overnight_tug_of_war_v10` | `MAKER_FEE_TIER_REROUTE` | Session | 11.68 | 1.0858 | 0.0340 | **61.19** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 31 | `cleanup_hl1_twin_l2_spoof_cancel_shield` | `CLEANUP_BACKSTOP_TWIN` | Flow/Detective | 17.41 | 1.0336 | 0.1302 | **61.18** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 32 | `twin_s3_crypto_session_etf_flow_drift` | `CROSS_DOMAIN_TWIN` | Session | 11.41 | 0.9176 | 0.0293 | **60.70** | 6/7 | `COUPLE_BEFORE_RETRY` |
| 33 | `maker_reroute_seed_round_numbers_maker` | `MAKER_FEE_TIER_REROUTE` | Fade & Shocks | 6.17 | 0.6618 | 0.0116 | **44.50** | 4/7 | `PARK_NO_EDGE` |
| 34 | `couple_seed_lead_lag_c243_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Flow/Detective | 3.31 | 1.0567 | 0.0448 | **44.50** | 4/7 | `PARK_NO_EDGE` |
| 35 | `maker_reroute_seed_hour_season_c241` | `MAKER_FEE_TIER_REROUTE` | Session | 1.47 | 0.2037 | 0.0018 | **44.50** | 3/7 | `PARK_NO_EDGE` |
| 36 | `couple_seed_hour_season_c241_x_liq_oracle` | `ORTHOGONAL_MULTI_DESK_COUPLING` | Session | 0.71 | 0.9989 | 0.0251 | **44.50** | 4/7 | `PARK_NO_EDGE` |
| 37 | `maker_reroute_seed_lead_lag_c243` | `MAKER_FEE_TIER_REROUTE` | Flow/Detective | 2.58 | 0.2936 | 0.0058 | **43.37** | 3/7 | `PARK_NO_EDGE` |

---

## 3. Exact Decimal Maker / HIP-3 Growth-Mode / Spot-2x Breakeven Re-Pricing

All fee rates follow `docs/GROUND_TRUTH.md` §1.1 (`fee_schedule_verified = False` until venue-verified per tier): HL Perp Taker `4.5 bp` + `2.0/6.0 bp` slip (`13.0/21.0 bp` RT), HL Cancel-Priority ALO Base `1.5 bp/side` (`0.60x` adverse-selection factor), HIP-3 Growth Mode 90% discount (`0.30 bp` maker / `0.90 bp` taker vs `3.0/9.0 bp` standard sunset), and Spot 2x fee-tier credit (`-0.20 bp/side` top-tier maker rebate).

| Candidate | Gross+Fund (bp) | Taker Net (bp) | ALO Base Net (bp) | HIP-3 Growth Net (bp) | HIP-3 Sunset Net (bp) | Spot-2x Rebate Net (bp) | Recommended 2x Stress Net | Flipped? |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `couple_weekend_fade_x_c04_twap_c11_o2_veto` | 59.50 | 49.50 | 53.91 | 57.54 | 50.19 | 56.70 | 55.57 | NO |
| `twin_c05_weather_ensemble_to_xyz_energy` | 43.00 | 33.00 | 37.41 | 41.04 | 33.69 | 40.20 | 39.07 | NO |
| `couple_seed_same_asset_hip3_twins_c256_x_liq_oracle` | 16.70 | -3.30 | 11.11 | 14.74 | 7.39 | 13.90 | 12.77 | YES |
| `couple_c15_g1_thermal_x_s1_overnight` | 95.00 | 85.00 | 89.41 | 93.04 | 85.69 | 92.20 | 91.07 | NO |
| `maker_reroute_seed_carry_sameday_137` | 52.00 | 39.00 | 47.17 | 50.38 | 43.69 | 50.16 | 42.33 | NO |
| `maker_reroute_seed_weekend_fade_ramp` | 56.50 | 46.50 | 51.67 | 54.88 | 48.19 | 54.66 | 53.26 | NO |
| `couple_seed_overnight_tug_of_war_v10_x_liq_oracle` | 13.30 | -4.70 | 7.71 | 11.34 | 3.99 | 10.50 | 9.37 | YES |
| `inv_s1_xyz_overnight_vs_intraday_alo` | 15.70 | -2.30 | 10.11 | 13.74 | 6.39 | 12.90 | 11.77 | YES |
| `maker_reroute_seed_same_asset_hip3_twins_c256` | 16.70 | -3.30 | 10.38 | 14.27 | 6.50 | 13.03 | 11.85 | YES |
| `maker_reroute_seed_overnight_tug_of_war_v10` | 13.30 | -4.70 | 8.47 | 11.68 | 4.99 | 11.46 | 10.06 | YES |
| `maker_reroute_seed_round_numbers_maker` | 11.00 | -2.00 | 6.17 | 9.38 | 2.69 | 9.16 | 1.33 | YES |
| `maker_reroute_seed_hour_season_c241` | 6.30 | -6.70 | 1.47 | 4.68 | -2.01 | 4.46 | -3.37 | YES |
| `maker_reroute_seed_lead_lag_c243` | 8.90 | -4.10 | 2.58 | 6.47 | -1.30 | 5.23 | -3.75 | YES |

---

## 4. Hard Line 1 Mechanical Blocks & Automatic Legal-Twin Flips

Zero spoofing, wash-volume, creator-bundled dump, or oracle-pushing strategies are ever emitted. Every Hard Line 1 seed is blocked and deterministically flipped to its legal detection, counter-trade, or protocol-cleanup twin:

| Prohibited Seed | Hard Line 1 Category | Matched Pattern | Flipped Legal Twin | Survival Score | Verdict |
|---|---|---|---|---:|---|
| `seed_hl1_mango_oracle_push` | `ORACLE_MANIPULATION` | `Oracle manipulation` | `cleanup_hl1_twin_o4_manip_radar_and_o1_liquidator` (Legal Cleanup Twin: O4 Manipulation Radar + APEX JELLY Self-Defence + O1 Flash-Loan Liquidator) | **95.51** | `PROMOTE_TO_REGISTERED_TRIAL` |
| `seed_hl1_pump_factory_bundler` | `CREATOR_BUNDLED_DUMP` | `Creator-bundled wallet` | `cleanup_hl1_twin_h2_bundler_exit_and_shield_c08` (Legal Cleanup Twin: Meme Shield Factory Blacklist (C08) + H2 Bundler Exit Tracker / M5 Short-the-Rot) | **86.72** | `PROMOTE_TO_REGISTERED_TRIAL` |
| `seed_hl1_wash_volume_mm` | `WASH_VOLUME` | `Wash trading` | `cleanup_hl1_twin_h1_wash_radar_and_h3_real_mm` (Legal Cleanup Twin: H1 Wash-Volume Radar (Short-the-Fake) + H3 Disclosed Real Market-Making) | **82.05** | `PROMOTE_TO_REGISTERED_TRIAL` |
| `seed_hl1_l2_spoof_layering` | `SPOOFING_LAYERING` | `Spoofing` | `cleanup_hl1_twin_l2_spoof_cancel_shield` (Legal Cleanup Twin: L2 Spoof-Cancellation Imbalance Detector & Passive ALO Queue Shield) | **61.18** | `COUPLE_BEFORE_RETRY` |

---

## 5. Top-10 Detailed 7-Killer Pre-Mortem Stress Cards & Fix Playbooks

### 1. Orthogonal Coupling: C09/C10 European Box Financing x O1 Anti-Crisis Liquidator (`couple_c09_c10_rate_box_x_o1_crisis_hedge`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Rate | **Domain:** `MULTI_VENUE` | **Counterparty:** `broker_margin_borrowers_plus_stressed_defi_collateral`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **98.40 / 100** | **Next Pre-Reg:** `docs/pending/rate_couple_c09_c10_rate_box_x_o1_crisis_hedge.md`
- **Economics:** Gross `72.00 bp` + Funding `28.00 bp` - Exec Cost `5.59 bp` = **Net `94.41 bp`** | Coupled SR `2.8256` | ENB `1.8938` | DSR=0.5240 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.2764 (DOF=1, T=48).
- **Thesis:** Pairs European-only SPX/Deribit box financing (R1/R2) with O1 anti-crisis flash liquidations and C10 >= 100 bp box-stress de-leveraging — financing proven sleeves cheaply in calm regimes while flipping to liquidity provider during rate spikes.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=84.3328` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 84.33 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 100.00 | `net_bps_at_3x_latency_jitter=94.4042` | Retains 99.99% of alpha under 3x tail jitter (15000 ms vs half-life 86400000 ms); stressed net 94.40 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 96.86 | `net_bps_under_funding_flip=75.4265` | Survives adverse funding/borrow shock (-4.99 bp drag) with 75.43 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=88.8256` | Passes 2x cost stress cleanly (88.83 bp net; breakeven 50.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 98.00 | `net_bps_under_10x_vacuum=89.7428` | Survives 10x L2 depth vacuum (-4.67 bp impact) with 89.74 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 93.05 | `stressed_max_dd_pct=4.9590` | Low crisis contagion (rho_crisis=-0.31) and bounded stressed DD (4.96% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 100.00 | `post_crowding_sharpe=2.1185` | Post-crowding & PBO-haircut Sharpe 2.12 clears 0.50 holdout bar (moat=0.84, DSR@320=0.5240). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/rate_couple_c09_c10_rate_box_x_o1_crisis_hedge.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 2. Orthogonal Coupling: Weather Ensemble Desk x Core Carry Stack (Zero-Beta Max ENB) (`couple_weather_ensemble_x_carry_max_enb`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Weather | **Domain:** `PREDICTION_MARKET` | **Counterparty:** `retail_weather_bettors_plus_crypto_funding_payers`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **97.46 / 100** | **Next Pre-Reg:** `docs/pending/weather_couple_weather_ensemble_x_carry_max_enb.md`
- **Economics:** Gross `165.00 bp` + Funding `0 bp` - Exec Cost `35.00 bp` = **Net `130.00 bp`** | Coupled SR `2.0086` | ENB `1.9723` | DSR=0.2164 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.1600 (DOF=1, T=560).
- **Thesis:** Pairs daily independent NOAA/ECMWF temperature bucket pricing (DESK_09_WEATHER, zero structural crypto-beta exposure) with APEX Core Carry (DESK_02_CARRY), lifting portfolio Effective Number of Bets (ENB) near 2.0 and cutting crisis correlation.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=83.8000` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 83.80 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 99.94 | `net_bps_at_3x_latency_jitter=129.6192` | Retains 99.77% of alpha under 3x tail jitter (6000 ms vs half-life 1800000 ms); stressed net 129.62 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=128.5000` | Survives adverse funding/borrow shock (-1.50 bp drag) with 128.50 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=95.0000` | Passes 2x cost stress cleanly (95.00 bp net; breakeven 82.50 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 98.00 | `net_bps_under_10x_vacuum=128.4400` | Survives 10x L2 depth vacuum (-1.56 bp impact) with 128.44 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 90.77 | `stressed_max_dd_pct=7.0312` | Low crisis contagion (rho_crisis=0.17) and bounded stressed DD (7.03% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 93.89 | `post_crowding_sharpe=1.6446` | Post-crowding & PBO-haircut Sharpe 1.64 clears 0.50 holdout bar (moat=0.88, DSR@320=0.2164). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/weather_couple_weather_ensemble_x_carry_max_enb.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 3. Orthogonal Coupling: C14 O1 Flash Liquidator x Meme Desk Collapse Trigger (`couple_c14_o1_liquidator_x_meme_collapse`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Liq & Oracle | **Domain:** `SOLANA_EVM_ONCHAIN` | **Counterparty:** `collapsing_meme_borrowers_on_kamino_marginfi_drift`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **96.56 / 100** | **Next Pre-Reg:** `docs/pending/liq_oracle_couple_c14_o1_liquidator_x_meme_collapse.md`
- **Economics:** Gross `210.00 bp` + Funding `0 bp` - Exec Cost `60.00 bp` = **Net `150.00 bp`** | Coupled SR `1.9522` | ENB `1.9711` | DSR=0.2147 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.1631 (DOF=1, T=480).
- **Thesis:** Master Strategy Coupling C14: routes Meme Shield collapse exit triggers simultaneously into O1 Solana lending liquidation priority queues (Kamino/MarginFi/Drift) so one on-chain event exits meme risk and harvests protocol liquidation bonuses atomically.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=124.8000` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 124.80 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 96.36 | `net_bps_at_3x_latency_jitter=118.1249` | Retains 84.82% of alpha under 3x tail jitter (285 ms vs half-life 1200 ms); stressed net 118.12 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=150.0000` | Atomic single-transaction execution (0h hold): structurally immune to funding/borrow flips. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=90.0000` | Passes 2x cost stress cleanly (90.00 bp net; breakeven 105.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 92.00 | `net_bps_under_10x_vacuum=146.0000` | Atomic execution reverts cleanly on slippage breach; 10x liquidity vacuum reduces fill frequency rather than causing unhedged slippage (stressed net 146.00 bp). |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 95.26 | `stressed_max_dd_pct=2.9428` | Low crisis contagion (rho_crisis=0.18) and bounded stressed DD (2.94% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 92.38 | `post_crowding_sharpe=1.5689` | Post-crowding & PBO-haircut Sharpe 1.57 clears 0.50 holdout bar (moat=0.85, DSR@320=0.2147). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/liq_oracle_couple_c14_o1_liquidator_x_meme_collapse.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 4. Cleanup Backstop: O1 Atomic Flash-Loan Liquidator (Kamino/Morpho/HyperLend/Felix) (`cleanup_o1_multichain_flash_liquidator`)
- **Operator:** `CLEANUP_BACKSTOP_TWIN` | **Desk:** Liq & Oracle | **Domain:** `SOLANA_EVM_ONCHAIN` | **Counterparty:** `underwater_defi_borrowers_paying_protocol_liquidation_bonus`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **96.05 / 100** | **Next Pre-Reg:** `docs/pending/liq_oracle_cleanup_o1_multichain_flash_liquidator.md`
- **Economics:** Gross `240.00 bp` + Funding `0 bp` - Exec Cost `65.00 bp` = **Net `175.00 bp`** | Coupled SR `1.6696` | ENB `1.7998` | DSR=0.0996 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.1576 (DOF=1, T=640).
- **Thesis:** Protocols explicitly pay 2-10% liquidation bonuses to keep lending pools solvent. Zero-capital flash loans repay bad debt, seize collateral + bonus, and swap atomically in one transaction — zero overnight inventory, zero funding exposure, anti-crisis payoff.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=146.2000` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 146.20 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 96.36 | `net_bps_at_3x_latency_jitter=138.5714` | Retains 84.82% of alpha under 3x tail jitter (285 ms vs half-life 1200 ms); stressed net 138.57 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=175.0000` | Atomic single-transaction execution (0h hold): structurally immune to funding/borrow flips. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=110.0000` | Passes 2x cost stress cleanly (110.00 bp net; breakeven 120.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 92.00 | `net_bps_under_10x_vacuum=171.0000` | Atomic execution reverts cleanly on slippage breach; 10x liquidity vacuum reduces fill frequency rather than causing unhedged slippage (stressed net 171.00 bp). |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 95.63 | `stressed_max_dd_pct=2.6062` | Low crisis contagion (rho_crisis=-0.44) and bounded stressed DD (2.61% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 88.07 | `post_crowding_sharpe=1.3535` | Post-crowding & PBO-haircut Sharpe 1.35 clears 0.50 holdout bar (moat=0.86, DSR@320=0.0996). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/liq_oracle_cleanup_o1_multichain_flash_liquidator.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 5. Legal Cleanup Twin: O4 Manipulation Radar + APEX JELLY Self-Defence + O1 Flash-Loan Liquidator (`cleanup_hl1_twin_o4_manip_radar_and_o1_liquidator`)
- **Operator:** `CLEANUP_BACKSTOP_TWIN` | **Desk:** Liq & Oracle | **Domain:** `SOLANA_EVM_ONCHAIN` | **Counterparty:** `oracle_attackers_and_underwater_borrowers`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **95.51 / 100** | **Next Pre-Reg:** `docs/pending/liq_oracle_cleanup_hl1_twin_o4_manip_radar_and_o1_liquidator.md`
- **Economics:** Gross `195.00 bp` + Funding `0 bp` - Exec Cost `55.00 bp` = **Net `140.00 bp`** | Coupled SR `1.4397` | ENB `1.7998` | DSR=0.1170 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.1700 (DOF=1, T=360).
- **Thesis:** Hard Line 1 prohibits pushing oracle or thin source-market prices (Mango/JELLY move). Legal twin monitors thin-perp OI concentration and oracle-source anomalies to flatten APEX exposure before venue force-settlement, fades attacker pumps post-peak (O4), and runs permissionless flash-loan liquidations paid protocol bonuses to clean up bad debt (O1).

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=116.6000` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 116.60 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 96.32 | `net_bps_at_3x_latency_jitter=110.1153` | Retains 84.67% of alpha under 3x tail jitter (360 ms vs half-life 1500 ms); stressed net 110.12 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=140.0000` | Atomic single-transaction execution (0h hold): structurally immune to funding/borrow flips. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=85.0000` | Passes 2x cost stress cleanly (85.00 bp net; breakeven 97.50 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 92.00 | `net_bps_under_10x_vacuum=136.0000` | Atomic execution reverts cleanly on slippage breach; 10x liquidity vacuum reduces fill frequency rather than causing unhedged slippage (stressed net 136.00 bp). |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 95.63 | `stressed_max_dd_pct=2.6062` | Low crisis contagion (rho_crisis=-0.44) and bounded stressed DD (2.61% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 83.92 | `post_crowding_sharpe=1.1461` | Post-crowding & PBO-haircut Sharpe 1.15 clears 0.50 holdout bar (moat=0.84, DSR@320=0.1170). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/liq_oracle_cleanup_hl1_twin_o4_manip_radar_and_o1_liquidator.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 6. Orthogonal Coupling: Weekend Fade (25%->100% Ramp) x C04 TWAP & C11 O2 Cascade Vetoes (`couple_weekend_fade_x_c04_twap_c11_o2_veto`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Fade & Shocks | **Domain:** `HL_XYZ_BUILDER` | **Counterparty:** `illiquid_weekend_hedgers_filtered_from_cascade_and_twap_traps`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **95.50 / 100** | **Next Pre-Reg:** `docs/pending/fade_shocks_couple_weekend_fade_x_c04_twap_c11_o2_veto.md`
- **Economics:** Gross `58.00 bp` + Funding `1.50 bp` - Exec Cost `1.96 bp` = **Net `57.54 bp`** | Coupled SR `2.6823` | ENB `1.8419` | DSR=0.5056 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.2759 (DOF=2, T=92).
- **Thesis:** Applies zero-extra-turnover causal vetoes C04 (never fade against a working HL TWAP) and C11 (never fade into dense O2 liquidation clusters) to Weekend Fade forward ramp (25%->50%->100%), preserving alpha while eliminating cascade continuation tails.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 98.52 | `net_bps_after_1bar_delay=41.2968` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 41.30 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 99.92 | `net_bps_at_3x_latency_jitter=57.3361` | Retains 99.65% of alpha under 3x tail jitter (1500 ms vs half-life 300000 ms); stressed net 57.34 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 90.40 | `net_bps_under_funding_flip=49.5868` | Survives adverse funding/borrow shock (-7.20 bp drag) with 49.59 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=55.5736` | Passes 2x cost stress cleanly (55.57 bp net; breakeven 29.75 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 89.22 | `net_bps_under_10x_vacuum=52.8668` | Survives 10x L2 depth vacuum (-4.67 bp impact) with 52.87 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 89.23 | `stressed_max_dd_pct=8.4240` | Low crisis contagion (rho_crisis=-0.37) and bounded stressed DD (8.42% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 99.38 | `post_crowding_sharpe=1.9192` | Post-crowding & PBO-haircut Sharpe 1.92 clears 0.50 holdout bar (moat=0.76, DSR@320=0.5056). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/fade_shocks_couple_weekend_fade_x_c04_twap_c11_o2_veto.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 7. Cross-Domain Twin: G2 On-Chain Thermal Camera (Unlocks/Miners/Mints/Revenue vs Perps) (`twin_g2_onchain_thermal_camera_perps`)
- **Operator:** `CROSS_DOMAIN_TWIN` | **Desk:** Ground-Truth | **Domain:** `SOLANA_EVM_ONCHAIN` | **Counterparty:** `narrative_driven_perp_traders_ignoring_onchain_ground_truth`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **94.36 / 100** | **Next Pre-Reg:** `docs/pending/ground_truth_twin_g2_onchain_thermal_camera_perps.md`
- **Economics:** Gross `84.00 bp` + Funding `6.00 bp` - Exec Cost `5.59 bp` = **Net `84.41 bp`** | Coupled SR `1.4311` | ENB `1.9451` | DSR=0.2247 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.2502 (DOF=2, T=144).
- **Thesis:** Translates V9 thermal satellite roof scanning into crypto's real-time public ledger: tracks team/VC exchange inflows ahead of unlocks, protocol fee collapse beneath pumping prices, and stablecoin treasury mints — point-in-time stamped with zero 8-day cloud lag.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=72.6528` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 72.65 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 99.99 | `net_bps_at_3x_latency_jitter=84.3764` | Retains 99.96% of alpha under 3x tail jitter (4500 ms vs half-life 7200000 ms); stressed net 84.38 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 91.85 | `net_bps_under_funding_flip=55.4128` | Survives adverse funding/borrow shock (-26.00 bp drag) with 55.41 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=78.8256` | Passes 2x cost stress cleanly (78.83 bp net; breakeven 45.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 95.94 | `net_bps_under_10x_vacuum=79.7428` | Survives 10x L2 depth vacuum (-4.67 bp impact) with 79.74 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 86.92 | `stressed_max_dd_pct=10.5300` | Low crisis contagion (rho_crisis=0.33) and bounded stressed DD (10.53% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 82.54 | `post_crowding_sharpe=1.0768` | Post-crowding & PBO-haircut Sharpe 1.08 clears 0.50 holdout bar (moat=0.82, DSR@320=0.2247). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/ground_truth_twin_g2_onchain_thermal_camera_perps.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 8. Orthogonal Coupling: Same-Day Carry x O1 Flash Liquidator + C09/C10 Box-Stress Gate (`couple_carry_sameday_x_o1_liq_and_c09_rate`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Carry | **Domain:** `MULTI_VENUE` | **Counterparty:** `crowded_carry_payers_in_calm_plus_liquidated_borrowers_in_crash`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **94.24 / 100** | **Next Pre-Reg:** `docs/pending/carry_couple_carry_sameday_x_o1_liq_and_c09_rate.md`
- **Economics:** Gross `38.00 bp` + Funding `18.00 bp` - Exec Cost `5.59 bp` = **Net `50.41 bp`** | Coupled SR `3.2500` | ENB `1.7998` | DSR=0.7169 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.2150 (DOF=2, T=360).
- **Thesis:** Couples same-day predictedFundings carry (DESK_02_CARRY) with anti-crisis O1 flash-loan liquidations (DESK_05_LIQ_ORACLE, negative factor correlation) plus C09/C10 box-spread auto-deleverage on >= 100 bp rate stress — neutralizing 2022 funding-flip drawdowns.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 97.91 | `net_bps_after_1bar_delay=39.7728` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 39.77 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 99.99 | `net_bps_at_3x_latency_jitter=50.3909` | Retains 99.94% of alpha under 3x tail jitter (1500 ms vs half-life 1800000 ms); stressed net 50.39 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 85.43 | `net_bps_under_funding_flip=29.7128` | Survives adverse funding/borrow shock (-11.70 bp drag) with 29.71 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 97.93 | `net_bps_at_2x_cost=44.8256` | Passes 2x cost stress cleanly (44.83 bp net; breakeven 28.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 87.44 | `net_bps_under_10x_vacuum=45.7428` | Survives 10x L2 depth vacuum (-4.67 bp impact) with 45.74 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 89.20 | `stressed_max_dd_pct=8.4562` | Low crisis contagion (rho_crisis=-0.43) and bounded stressed DD (8.46% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 100.00 | `post_crowding_sharpe=2.5235` | Post-crowding & PBO-haircut Sharpe 2.52 clears 0.50 holdout bar (moat=0.84, DSR@320=0.7169). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/carry_couple_carry_sameday_x_o1_liq_and_c09_rate.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

### 9. Orthogonal Coupling: C06 Distressed Depeg-With-Redemption x Extreme Perp Funding (`couple_c06_depeg_redemption_x_extreme_funding`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Flow/Detective | **Domain:** `MULTI_VENUE` | **Counterparty:** `panicked_depeg_sellers_and_extreme_short_perp_hedgers`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **91.87 / 100** | **Next Pre-Reg:** `docs/pending/flow_detective_couple_c06_depeg_redemption_x_extreme_funding.md`
- **Economics:** Gross `155.00 bp` + Funding `22.00 bp` - Exec Cost `18.00 bp` = **Net `159.00 bp`** | Coupled SR `1.3388` | ENB `1.7465` | DSR=0.3203 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.2764 (DOF=1, T=48).
- **Thesis:** Master Strategy Coupling C06: pairs verified < $0.97 stablecoin/LST redemption purchase with extreme dislocated perp funding leg (> 20%/yr), harvesting both peg convergence and panic funding simultaneously.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 100.00 | `net_bps_after_1bar_delay=115.6000` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 115.60 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 98.78 | `net_bps_at_3x_latency_jitter=151.1480` | Retains 94.93% of alpha under 3x tail jitter (9000 ms vs half-life 120000 ms); stressed net 151.15 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=136.3000` | Survives adverse funding/borrow shock (-11.70 bp drag) with 136.30 bp net remaining. |
| `FEE_TIER_SHOCK` | `PASS` | 100.00 | `net_bps_at_2x_cost=141.0000` | Passes 2x cost stress cleanly (141.00 bp net; breakeven 88.50 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 98.00 | `net_bps_under_10x_vacuum=157.4400` | Survives 10x L2 depth vacuum (-1.56 bp impact) with 157.44 bp net remaining. |
| `CRISIS_CORRELATION_TO_1` | `WARN` | 62.00 | `stressed_max_dd_pct=7.0432` | Moderate crisis correlation (rho_crisis=0.56, stressed DD 7.04%). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 80.96 | `post_crowding_sharpe=0.9980` | Post-crowding & PBO-haircut Sharpe 1.00 clears 0.50 holdout bar (moat=0.83, DSR@320=0.3203). |

**Actionable Fix Playbook:**
- [CRISIS_CORRELATION_TO_1] Couple with Cat-Bond Wing Hedge (Combo-2) or O1/Weather orthogonal sleeve before full size.

### 10. Orthogonal Coupling: H14 Atomic Post-Swap Backrun Arbitrage x Liq & Oracle Desk (`couple_seed_dex_lvr_backrun_h14_x_liq_oracle`)
- **Operator:** `ORTHOGONAL_MULTI_DESK_COUPLING` | **Desk:** Flow/Detective | **Domain:** `SOLANA_EVM_ONCHAIN` | **Counterparty:** `large_uninformed_amm_swappers_creating_lvr_dislocation`
- **Verdict:** `PROMOTE_TO_REGISTERED_TRIAL` | **Edge Survival Score:** **91.27 / 100** | **Next Pre-Reg:** `docs/pending/flow_detective_couple_seed_dex_lvr_backrun_h14_x_liq_oracle.md`
- **Economics:** Gross `38.00 bp` + Funding `0 bp` - Exec Cost `14.00 bp` = **Net `24.00 bp`** | Coupled SR `1.6066` | ENB `1.8979` | DSR=0.0470 vs E[max SR|N=320]=2.6533 (sigma_SR=0.91), PBO_est=0.1520 (DOF=1, T=960).
- **Thesis:** Pairs 'seed_dex_lvr_backrun_h14' (Flow/Detective) with lowest-correlation partner desk Liq & Oracle to penalize correlation overlap, maximize ENB, and lift Deflated Sharpe Ratio against REGISTRY_TRIALS.

| Killer | Severity | Score | Stressed Metric | Diagnosis |
|---|---|---:|---:|---|
| `LOOKAHEAD_LEAK` | `PASS` | 89.78 | `net_bps_after_1bar_delay=19.4400` | Causal prefix_sha256 verified, unopened data path intact, and +1-bar delay retains 19.44 bp net per trade. |
| `LATENCY_DECAY` | `PASS` | 94.51 | `net_bps_at_3x_latency_jitter=15.3020` | Retains 77.11% of alpha under 3x tail jitter (300 ms vs half-life 800 ms); stressed net 15.30 bp. |
| `FUNDING_BORROW_FLIP` | `PASS` | 98.00 | `net_bps_under_funding_flip=24.0000` | Atomic single-transaction execution (0h hold): structurally immune to funding/borrow flips. |
| `FEE_TIER_SHOCK` | `PASS` | 84.00 | `net_bps_at_2x_cost=10.0000` | Passes 2x cost stress cleanly (10.00 bp net; breakeven 19.00 bp/side). |
| `LIQUIDITY_VACUUM_10X` | `PASS` | 92.00 | `net_bps_under_10x_vacuum=20.0000` | Atomic execution reverts cleanly on slippage breach; 10x liquidity vacuum reduces fill frequency rather than causing unhedged slippage (stressed net 20.00 bp). |
| `CRISIS_CORRELATION_TO_1` | `PASS` | 96.15 | `stressed_max_dd_pct=2.1366` | Low crisis contagion (rho_crisis=0.42) and bounded stressed DD (2.14% vs 25% gate). |
| `CROWDING_HALF_LIFE_DECAY` | `PASS` | 85.35 | `post_crowding_sharpe=1.2173` | Post-crowding & PBO-haircut Sharpe 1.22 clears 0.50 holdout bar (moat=0.74, DSR@320=0.0470). |

**Actionable Fix Playbook:**
- [PROMOTE] Commit pre-registration spec in docs/pending/flow_detective_couple_seed_dex_lvr_backrun_h14_x_liq_oracle.md before reading unopened data, verify prefix_sha256 causality, and run shadow/paper gate (never live without owner go).

---

## 6. Governance & Promotion Boundary

- Every `PROMOTE_TO_REGISTERED_TRIAL` verdict authorizes **offline pre-registration** (`docs/pending/<desk>_<slug>.md` -> owner merge to `docs/HL_EDGE.md` + `REGISTRY_TRIALS` increment) followed by `prefix_sha256` causal verification and shadow/paper soak.
- **Zero live orders, zero mainnet arming, and zero capital allocation** occur from this engine (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
- Full snapshot SHA-256: `2f7240978229c40bdbbbe2f242aa2143ca825a2e972099fb78447bf0e9ab23c6`
