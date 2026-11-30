# Wave 34-A: can the 23 archived strategies be resurrected? Real-data results (pending owner review)

**Status:** pending. This is not a registration. `docs/HL_EDGE.md`, `apex/trials.py` and every sealed holdout were left untouched. Nothing here places an order or moves money.

- **Engine:** `apex/retired_strategy_resurrection_lab.py` (schema `apex.retired_resurrection_lab.v1`). Tests: `tests/test_wave34a_retired_strategy_resurrection_lab.py`.
- **Run:** 2026-11-30, on this PC's real `data/` directory: `python -m apex.retired_strategy_resurrection_lab --data-dir <apex-trading-system>/data --json`. Wall time 77 s.
- **Sealed snapshot:** `snapshot_sha256 = cd6c38ad2c879cb4a723099ea058efb6910153f3ae9475b930f5e02f651ae543`, `data_origin = LOCAL_REAL_PARQUET` for every panel. A re-run on the same data gives the same verdicts and metrics. The seal hashes the full payload.

## 1. Bottom line

| Verdict | Count | Modules |
|---|---|---|
| `RESURRECTED_PASS` | **0** | none |
| `PROMISING_BORDERLINE_SHADOW` | **1** | `strategies.funding_dispersion_carry` (HL_EDGE 150) |
| `STILL_FAILED_CONFIRMED` | **18** | every other core engine |
| `COMPANION_HARNESS_LINKED` | 4 | `strategies.hl_mm.paper`, `strategies.hl_mm.study`, `gold_sar.study`, `strategies.stopgrid_study` (inherit their engine's `STILL_FAILED_CONFIRMED`; never counted) |

The full Wave 26-34 stack was applied the same way to every engine, and nothing was tuned per strategy on results. It resurrects nothing to a pass.

**The one borderline lead, `funding_dispersion_carry`, is real but fragile.**
- On its registered development window (2022-03-01..2024-12-31), the upgraded book moves from Sharpe -0.0232 to 0.7730 (full) and from -0.3267 to 0.9168 (out-of-sample).
- Max drawdown falls from 21.81 % to 15.63 %.
- It survives double cost (0.5942 full / 0.7499 OOS) and a one-day lag (0.4808 / 0.5618).
- **But 74.5 % of its summed return comes from one quarter, 2024-Q4.** Without that quarter its out-of-sample Sharpe is **-0.3096**.
- It also fails DSR: 0.000416 at 422 trials, where about 3.23 annual Sharpe is needed. PBO is 0.4405 against a bar of 0.35.

It earns a paper shadow and a fresh registration, nothing more (section 5).

**Why the other 18 stay dead**, in five groups:

1. **Costs still exceed the gross edge, or there is no gross edge** (9 engines). This covers six Throne rules (all except momentum), the market maker, gold SAR and the stop grid. The stack cuts cost drag by 3,778 to 171,597 bp/yr, but the gross edge was never there. For those six Throne rules, OOS Sharpe improves by +2.6 to +11.0 and still ends at -0.49 to -5.56.
2. **Maker execution does not beat an immediate taker on HL core perps** (`carry_maker24`, `carry_maker_bounded`). Bar-level fills are about 3.7 bp optimistic against the real HL tape. Once that bias is removed, the toxicity-gated algorithms save -0.3188 and -0.3085 bp per window. The adverse-selection tail (CVaR-5 % around -39 bp) still beats the median saving of about +0.7 to +0.8 bp. For the same reason the ALO credit to every daily book is **0.00 bp**.
3. **No edge after the upgrade** (`funding_persistence`, `xyz_clientele_tug`, `l1_qp_optimizer`). The stack halves costs but exposes that the signal earns roughly nothing gross. The xyz clientele spread keeps its registered sign and still loses for 12 years, even at HIP-3 growth-mode fees.
4. **The in-sample edge decays out of sample** (`spot_perp_basis`, `low_turnover_blend`). The upgrade raises OOS Sharpe by +0.34 and +0.43, but OOS stays below zero.
5. **The upgrade hurt a positive legacy replica** (`throne.strategies.momentum_strategy`, `orthogonal_factors`).
   - Momentum, "closest of seven", has a legacy replica OOS of 0.70. Upgraded it falls to -0.16, because the 4x ATR trail and the toxicity veto remove the swing-stop / 1.5 R geometry its gross edge came from.
   - `orthogonal_factors` is discussed below.

**A separate observation, not a resurrection.** The `orthogonal_factors` replica on the Binance perp universe is the strongest raw signal in the lab: legacy Sharpe 1.0961 full / 2.1980 OOS. Upgraded it holds at 0.8225 / 1.7986, 1.7114 at double cost, 1.8498 one day late, and 1.4510 without its best quarter. It is `STILL_FAILED_CONFIRMED` by the fixed rule, because the stack *lowered* its OOS Sharpe by 0.3994, DSR is 0.0033 and PBO is 0.48. It is also flagged **replica gap**: the registered study recorded Sharpe 0.3973 on its HL-based panel. The gap must be explained before any new trial is registered (section 7).

## 2. What was run

### Data (all real, read-only, from this PC's `data/`)

| Panel | Origin | Source | Symbols | Bar | Bars | Start (UTC) | End (UTC) |
|---|---|---|---|---|---|---|---|
| `crypto_daily` | LOCAL_REAL_PARQUET | data/universe + data/binance_spot + data/funding/hyperliquid_* | 606 | 1d | 1,430 | 2022-01-01 | 2025-11-30 |
| `us_stocks_daily` | LOCAL_REAL_PARQUET | data/events/stocks (xyz single-stock perp proxy, HL_EDGE 147 data) | 39 | 1d | 3,020 | 2007-01-03 | 2018-12-31 |
| `throne_15m` | LOCAL_REAL_PARQUET | data/m1 (Binance 1m bars incl. taker-buy volume), resampled | 10 | 15m | 701,760 | 2024-01-01 00:00:00Z | 2025-12-31 23:59:59Z |
| `exec_5m` | LOCAL_REAL_PARQUET | data/m1 (Binance 1m bars incl. taker-buy volume), resampled | 8 | 5m | 1,684,224 | 2024-01-01 00:00:00Z | 2025-12-31 23:59:59Z |
| `gold_5m` | LOCAL_REAL_PARQUET | data/PAXGUSDT_M5.csv (Binance PAXG 5m) | 1 | 5m | 218,880 | 2024-06-01 00:00:00Z | 2026-06-30 23:59:59Z |
| `btc_daily` | LOCAL_REAL_PARQUET | data/BTCUSDT_H1.csv daily closes | 1 | 1d | 2,557 | 2019-01-01 | 2025-12-31 |

`data/m1` holds exactly the ten Throne-audit coins with Binance taker-buy volume (`tbq`), so VPIN uses real aggressor flow. PAXG has no `tbq`, so it uses bulk volume classification instead. In CI, with no `data/`, the same code runs on a deterministic multi-regime benchmark tagged `CI_DETERMINISTIC_BENCHMARK`.

### Holdout discipline (GROUND_TRUTH section 5)

Every engine runs only inside its **registered development window**. Each loader stops at the latest development end its users need:
- daily books: 2025-11-30;
- stocks: 2018-12-31;
- M1-derived panels: 2025-12-31 (Throne cluster 30 refuses 2026);
- PAXG: 2026-06-30 (gold_sar holdouts start 2026-07-01).

The chronological split happens *inside* the window: the first 60 % in-sample, a purge gap (max(5, 2 %) days), then the rest out-of-sample. No sealed holdout was opened.

Caveat: the upgrade stack was designed after these development failures were known. The out-of-sample segment is therefore **pseudo** out-of-sample, and only a fresh registration with its own sealed holdout can confirm a lead.

### The upgrade stack (fixed in advance; identical for every engine; each causal)

1. **`atr4x_vol_adaptive_stop`.** For intraday engines: an initial stop of `max(4x ATR(14), the rule's own stop)`, plus a trailing stop at the same ATR multiple. For daily books: a coin whose one-day adverse move exceeds 4x its ATR% is flattened for 7 days.
2. **`btc_ma200_macro_stress_regime_throttle`.** 0.50x below BTC's MA200 or under a 10d/180d vol-spike stress proxy; 0.25x when both hold. The R2 box-spread history is not on disk, so the proxy is labelled as such. Stocks use the equal-weight index; gold uses PAXG.
3. **`online_bocpd_adaptive_conformal_sizing`.** Adams-MacKay BOCPD (hazard 1/200, run length capped at 200) times a conformal `1.645 / q90(|z|)` scale, clamped to [0.15, 1]. Intraday engines apply it on completed hours; books apply it on their own shadow P&L.
4. **`hl_cancel_priority_alo_maker_hip3_growth`.**
   - Maker fills only when the price trades *through* the limit by 1 bp. A missed fill is skipped, never chased.
   - Every maker fill pays a 1 bp adverse-selection haircut on top of the 1.5 bp fee.
   - Stops and reversals stay takers.
   - HIP-3 growth mode (9 -> 0.9 bp taker) applies to xyz stocks only; `xyz:GOLD` is not in growth mode.
   - HL cancel-priority inside a block cannot be resolved from bars, so it earns **no** credit.
5. **`center_book_internal_crossing`.** 10 % of standalone turnover is credited as crossed. That is below the smallest cross-sleeve netting cut measured in the repo (13.29 %, HL_EDGE 151). **The brief's "-67.35 % fee-spread" figure is reproduced by no study in the repo, so it was not used.**
6. **`o2_o4_cascade_manipulation_vpin_veto`.** Entries are blocked when VPIN is above its trailing 90th percentile or a 5-sigma cascade is live. Books block risk increases on 4-sigma shock days. Reductions always pass.
7. **`strategy_specific_structural_fix`.** One named fix per engine, motivated by its recorded failure (the `structural_fix` field in the snapshot).

Each row also records which flags are not applicable and why. Examples: a market maker is already 100 % maker; a stop-entry ladder cannot rest as post-only.

### Cost model (exact `Decimal`, never zero-cost)

- **Legacy columns** use each study's own registered cost model: HL 4.5 bp taker plus a 2 / 6 bp slippage tier, HL funding as paid, a 100 bp delist penalty. Throne uses its 13 bp round trip, xyz 10 bp per side, gold Binance USD-M 5 + 2 bp.
- **Upgraded columns** use the explicit fill simulations described above.
- **Execution overlays are anchored to the real HL tape by difference-in-differences:** `anchored = real_tape_mean(legacy algo) + [sim(upgraded) - sim(legacy algo)]`. Measured bar-simulation bias: 3.7981 bp (`carry_maker24`) and 3.6927 bp (`carry_maker_bounded`). Real tape outranks bar simulation.

### Statistics and bars

- **DSR** (Bailey & Lopez de Prado, `apex.fund.benchmark_certifier`, firm Sharpe sd 0.91) at `n_trials_effective = 422`. That is `REGISTRY_TRIALS` 320, plus 19 engines x 5 new configurations, plus 7 discarded pilot variants (section 9).
- **PBO** by CSCV over 10 chronological blocks (252 splits) of the six-configuration family: legacy, upgraded, and four single-upgrade ablations.
- **Verdict bars:**
  - `RESURRECTED_PASS` needs: sharpe_oos >= 0.75, sharpe_full >= 0.65, DSR >= 0.80, PBO <= 0.35, max DD <= 25 %, >= 25 trades, causal proof ok, and sharpe_delta_oos > 0.25.
  - `PROMISING_BORDERLINE_SHADOW` needs: sharpe_oos >= 0.35, sharpe_delta_oos > 0.25, causal proof ok.
  - Execution overlays must also clear their own registered real-tape bar: mean saving > 1.5 bp, t >= 2, both sides positive.

## 3. Results: all 23 modules (BEFORE = legacy replica, AFTER = full stack)

| # | Module | Cohort | Verdict | Sharpe full (before -> after) | Sharpe OOS (before -> after) | Max DD % (before -> after) | Cost drag bp/yr (before -> after) | DSR after | PBO | Trades after |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `strategies.funding_persistence` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | 0.4285 -> -0.2546 | -0.6125 -> -1.7907 | 20.9548 -> 17.9163 | 521.3882 -> 269.2119 | 0.000027 | 0.2341 | 11,742 |
| 2 | `strategies.orthogonal_factors` (replica gap) | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | 1.0961 -> 0.8225 | 2.1980 -> 1.7986 | 20.6095 -> 17.0329 | 351.4744 -> 226.2086 | 0.003306 | 0.4802 | 6,299 |
| 3 | `strategies.carry_maker24` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | -0.8233 -> -1.5915 | 0.1871 -> -0.3841 | 0.3084 -> 0.3483 | 409.4500 -> 415.9420 | 0.000000 | 0.0278 | 11,680 |
| 4 | `strategies.spot_perp_basis` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | 0.1418 -> 0.3176 | -0.6460 -> -0.3065 | 13.4281 -> 9.4871 | 631.5473 -> 211.5563 | 0.000020 | 0.5119 | 16,807 |
| 5 | `strategies.xyz_clientele_tug` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | -0.6962 -> -0.1997 | -1.0547 -> -0.4986 | 40.6707 -> 15.8338 | 266.2033 -> 69.6730 | 0.000000 | 0.0000 | 75,246 |
| 6 | `strategies.l1_qp_optimizer` (replica gap) | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | 0.3241 -> -0.0142 | -1.2890 -> -2.2231 | 16.0290 -> 17.2313 | 67.9777 -> 106.3635 | 0.000002 | 0.6270 | 49,577 |
| 7 | `strategies.carry_maker_bounded` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | -1.5389 -> -1.5508 | -0.7155 -> -0.2076 | 0.4144 -> 0.3488 | 418.3000 -> 415.4233 | 0.000000 | 0.1071 | 11,680 |
| 8 | `strategies.funding_dispersion_carry` | HL_EDGE_142_151 | **PROMISING_BORDERLINE_SHADOW** | -0.0232 -> 0.7730 | -0.3267 -> 0.9168 | 21.8092 -> 15.6339 | 298.5809 -> 217.8326 | 0.000416 | 0.4405 | 14,650 |
| 9 | `strategies.low_turnover_blend` | HL_EDGE_142_151 | **STILL_FAILED_CONFIRMED** | 0.4341 -> 0.3947 | -0.4732 -> -0.0389 | 11.8841 -> 6.8681 | 133.1421 -> 77.6476 | 0.000026 | 0.5952 | 3,066 |
| 10 | `throne.strategies.breakout_strategy` | THRONE_7 | **STILL_FAILED_CONFIRMED** | -4.4696 -> -0.7936 | -5.0253 -> -0.4941 | 99.7790 -> 69.6299 | 36500.3210 -> 5320.5453 | 0.000001 | 0.5159 | 5,413 |
| 11 | `throne.strategies.liquidity_sweep` | THRONE_7 | **STILL_FAILED_CONFIRMED** | -8.0569 -> -3.3975 | -8.1280 -> -2.6680 | 99.9881 -> 78.4140 | 29263.4235 -> 3380.0838 | 0.000000 | 0.0278 | 5,148 |
| 12 | `throne.strategies.mean_reversion_strategy` (replica gap) | THRONE_7 | **STILL_FAILED_CONFIRMED** | -5.8951 -> -2.4524 | -5.6499 -> -1.5576 | 99.3290 -> 57.6009 | 16534.1658 -> 2086.3316 | 0.000000 | 0.4960 | 3,117 |
| 13 | `throne.strategies.momentum_strategy` | THRONE_7 | **STILL_FAILED_CONFIRMED** | 0.5491 -> 0.2920 | 0.7019 -> -0.1607 | 32.0526 -> 37.8373 | 3764.4407 -> 5153.7612 | 0.000236 | 0.4286 | 7,249 |
| 14 | `throne.strategies.scalping_strategy` | THRONE_7 | **STILL_FAILED_CONFIRMED** | -2.8984 -> -1.2367 | -3.9076 -> -1.2904 | 97.9230 -> 63.7894 | 25386.3581 -> 7283.4169 | 0.000000 | 0.0794 | 10,120 |
| 15 | `throne.strategies.sr_fibo_wrapper` | THRONE_7 | **STILL_FAILED_CONFIRMED** | -14.8659 -> -4.2984 | -16.5374 -> -5.5636 | 100.0000 -> 88.5159 | 105849.1236 -> 5729.4120 | 0.000000 | 0.0635 | 10,474 |
| 16 | `throne.strategies.trend_continuation` | THRONE_7 | **STILL_FAILED_CONFIRMED** | -6.5565 -> -0.2914 | -8.5257 -> -1.3605 | 99.7036 -> 44.0737 | 25475.6988 -> 3013.3693 | 0.000013 | 0.2103 | 3,352 |
| 17 | `strategies.hl_mm.policy` | HL_MM_3 | **STILL_FAILED_CONFIRMED** | -76.3824 -> -25.3768 | -76.1179 -> -24.0201 | 100.0000 -> 99.9993 | 110596.2067 -> 37697.8356 | 0.000000 | 0.0000 | 466,453 |
| 18 | `strategies.hl_mm.paper` | HL_MM_3 | COMPANION_HARNESS_LINKED (-> STILL_FAILED_CONFIRMED via `strategies.hl_mm.policy`) | - | - | - | - | - | - | - |
| 19 | `strategies.hl_mm.study` | HL_MM_3 | COMPANION_HARNESS_LINKED (-> STILL_FAILED_CONFIRMED via `strategies.hl_mm.policy`) | - | - | - | - | - | - | - |
| 20 | `gold_sar.engine` | GOLD_SAR_STOPGRID_4 | **STILL_FAILED_CONFIRMED** | -44.6360 -> -14.3263 | -38.3817 -> -11.4979 | 100.0000 -> 98.5008 | 185103.0263 -> 13505.6377 | 0.000000 | 0.7143 | 6,206 |
| 21 | `gold_sar.study` | GOLD_SAR_STOPGRID_4 | COMPANION_HARNESS_LINKED (-> STILL_FAILED_CONFIRMED via `gold_sar.engine`) | - | - | - | - | - | - | - |
| 22 | `strategies.stopgrid` | GOLD_SAR_STOPGRID_4 | **STILL_FAILED_CONFIRMED** | -12.4720 -> -2.7207 | -13.1851 -> -2.6478 | 98.3103 -> 80.0473 | 9522.4806 -> 5744.9202 | 0.000000 | 0.0833 | 18,832 |
| 23 | `strategies.stopgrid_study` | GOLD_SAR_STOPGRID_4 | COMPANION_HARNESS_LINKED (-> STILL_FAILED_CONFIRMED via `strategies.stopgrid`) | - | - | - | - | - | - | - |

Medians across the 19 core engines: OOS Sharpe change +1.2435, cost saving 419.99 bp/yr. The means (+6.50 and 24,219 bp/yr) are dominated by the catastrophic legacy rows. A market maker going from -76 to -24 Sharpe is still dead. The snapshot carries every metric in the brief for both columns: Sortino, Calmar, win rate, profit factor, turnover, annual return, and 12-point equity curves.

## 4. Findings by cohort

### Cohort 1: HL_EDGE 142-151 (9 engines). 1 borderline, 8 still failed

- **`funding_persistence` (142).** The stack halves turnover (54.9 -> 31.3x/yr) and cost drag (521 -> 269 bp/yr). That reveals the FIR book's gross edge is about 0.06 %/yr. Out of sample it falls from -0.61 to -1.79. The cross-venue (Binance + HL) consensus did not help.
- **`orthogonal_factors` (143).** See section 7. Its edge is out-of-sample heavy: in-sample Sharpe is 0.37 (legacy) and 0.05 (upgraded), and 2025-Q1 alone is 49.5 % of the upgraded summed return.
- **`carry_maker24` (145) and `carry_maker_bounded` (149).** Over 11,680 windows each, on 8 carry coins x 2 sides x 730 days:

  | Engine | Legacy anchored mean | Gated mean | Median | CVaR-5 % | Window t | Gated to taker | Maker fill |
  |---|---|---|---|---|---|---|---|
  | `carry_maker24` | -0.189 bp (the real-tape anchor, by construction) | -0.3188 bp | +0.7019 bp | -39.55 bp | -3.24 | 21.4 % | 94.4 % |
  | `carry_maker_bounded` | -0.366 bp (anchor) | -0.3085 bp | +0.8073 bp | -38.73 bp | -3.16 | 21.4 % | 91.7 % |

  Neither beats an immediate taker. The HL_EDGE 145/149 lesson stands: on HL core perps the adverse-selection tail beats the median maker saving.
- **`spot_perp_basis` (146).** The turnover cut is large (60.5 -> 22.7x/yr, cost 632 -> 212 bp/yr) and full Sharpe rises 0.14 -> 0.32. But OOS stays negative (-0.31), and 74 % of summed return is from 2023-Q2.
- **`xyz_clientele_tug` (147).** HIP-3 growth fees (10 -> 3 bp per side) cut cost drag 266 -> 70 bp/yr and drawdown 40.7 % -> 15.8 %. The registered sign still loses (OOS -0.50). Per discipline the sign was not flipped.
- **`l1_qp_optimizer` (148).** The diagonal-risk fix makes it worse (OOS -1.29 -> -2.22) and turnover rises 6.6 -> 12.3x/yr. Replica gap: the replica uses carry-only alpha (no unlock data), so its legacy Sharpe is 0.32 against the recorded -1.61.
- **`funding_dispersion_carry` (150).** Borderline; see section 5.
- **`low_turnover_blend` (151).** Drawdown falls 11.9 % -> 6.9 % and cost drag 133 -> 78 bp/yr, but OOS Sharpe ends at -0.04.

### Cohort 2: Throne 7 (15-minute bars, the 10 audit coins, 2024-2025). All 7 still failed

The replicas reproduce the audit closely. breakout_rr125 has 10,067 trades vs 10,079 recorded (win 46.0 % vs 45.0 %); scalping wins 51.5 % vs 51.5 %; sr_fibo 38.3 % vs 36.6 %; trend_continuation 39.3 % vs 39.9 %. mean_reversion is the exception (replica gap): the replica fires 4,447 trades where the audit's confluence scorer fired 59.

For six of the seven rules the stack cuts cost drag by 71-95 % and lifts OOS Sharpe by +2.6 to +11.0. Momentum's cost drag rose 37 %, because the trail roughly doubled its trade count. Every rule still ends between -0.16 and -5.56 OOS, with drawdowns of 38-89 %.

`momentum_strategy`, "closest of seven", is made **worse** (OOS 0.70 -> -0.16). Its swing-low stop and 1.5 R target were the source of its gross edge, and the 4x ATR trail plus the toxicity veto (4,289 vetoed entries) take that away. The Throne verdict stands.

### Cohort 3: HL market making (bar-level quoter on BTC/ETH/SOL 5m). Engine still failed; 2 companions linked

- At the one-tick touch the legacy quoter fills both sides almost every bar. It pays 2.5 bp per fill for about 0.5 bp of half-spread.
- The vol-scaled, VPIN-skewed upgrade halves fills (1.06M -> 0.47M) but still loses 585 %/yr net, and 208 %/yr even before fees.
- This matches the registered study: residual adverse selection beats the spread at every fee tier.
- Price source caveat: Binance bars stand in for the HL book. The HL-vs-Binance lead-lag gap cannot be rebuilt from one venue's bars.

### Cohort 4: gold SAR and stop grid. Both engines still failed; 2 companions linked

- **`gold_sar.engine`.** Moving from 1.5x to 4x ATR cuts reversals from 27,530 to 6,206 and cost drag from 185,103 to 13,506 bp/yr. A stop-and-reverse still flips about 8 times a day on 5-minute PAXG (6,206 segments in 760 days), and every reversal is a taker. Sharpe ends at -14.3.
- **`strategies.stopgrid`.** Vol-scaled spacing, flat sizing and a stack trail cut fills 66k -> 19k, but Sharpe ends at -2.7 with an 80 % drawdown.

## 5. The one borderline candidate: `funding_dispersion_carry` (Wave 34 variant)

The variant is HL_EDGE 150's 1-day-lagged 7-day funding carry with **the dispersion scaler removed**. That scaler was the defect diagnosed there: it anti-timed carry into crowded regimes. In its place come the regime / stress throttle, BOCPD/conformal sizing on the book's own P&L, the vol-adaptive coin stop, the cascade veto, a 14-tranche glide and a 0.25 % band. Universe: 392 Binance USD-M perps including delisted ones.

| Run (dev window 2022-03-01..2024-12-31, 1,037 days; IS 622, purge 21, OOS 394 from 2023-12-04) | Sharpe full | Sharpe OOS | Max DD % | Cost drag bp/yr | Turnover x/yr |
|---|---|---|---|---|---|
| Legacy (registered rule, replica) | -0.0232 | -0.3267 | 21.8092 | 298.5809 | 30.05 |
| **Upgraded (full stack)** | **0.7730** | **0.9168** | **15.6339** | **217.8326** | **24.33** |
| Upgraded at 2x cost | 0.5942 | 0.7499 | - | - | - |
| Upgraded, 1 day late | 0.4808 | 0.5618 | - | - | - |
| Upgraded OOS **without 2024-Q4** | - | **-0.3096** | - | - | - |

- **Concentration:** 2024-Q4 contributed 19.88 % of 26.68 % summed return (74.5 %). Equity was 1.036 at 2024-09-28 and 1.279 at 2024-12-31.
- **Marginal OOS Sharpe of each upgrade** (upgraded minus the ablation that drops it): regime +0.1677, BOCPD/conformal **-0.2304** (it hurts here), toxicity veto +0.0084, execution and center book +0.0184. Most of the lift comes from removing the scaler (the structural fix) plus the regime throttle.
- **DSR:** 0.000416. At 422 trials the expected maximum Sharpe is 2.7311, so DSR >= 0.80 would need about 3.23 annual Sharpe over this window. **PBO:** 0.4405; the in-sample-best configuration was `ablate_regime`.
- **Causality:** prefix_sha256 is identical under tail mutation (`28ac0d26...`), and the one-step leak is detected.

**Proposed next step (owner's call; for the main agent to register).** The main agent should register `funding_dispersion_carry_w34` as one cluster and one trial, using the rule above with no parameter changes. Proposed terms:
- **Paper shadow first:** a forward paper shadow on Hyperliquid funding, with verdicts only at day 28/56/112.
- **Development bar:** HL_EDGE 150's bar (net Sharpe >= 0.75, NW t >= 2, double-cost > 0, 1-day-late > 0, max DD < 15 %).
- **Extra condition:** OOS Sharpe excluding the best quarter must be > 0.

Before any holdout use, the main agent must check `reports/holdout_openings.jsonl` and the HL_EDGE 12/119 records. The 2025-01-01..2026-09-30 Binance perp record is HL_EDGE 150's sealed holdout, but it may not be clean for lagged-carry variants if an earlier lagged-carry study read it. Until a sealed holdout clears it, the honest reading is **"one strong regime, not yet a strategy"**.

## 6. What each upgrade contributed (OOS Sharpe, upgraded minus ablation)

| Module | regime | bocpd_conformal | toxicity_veto | execution (+ center) | Sharpe needed for DSR 0.80 |
|---|---|---|---|---|---|
| `strategies.funding_persistence` | 0.0501 | 0.0953 | -0.0035 | 0.0291 | 3.3532 |
| `strategies.orthogonal_factors` | 0.2408 | 0.2185 | 0.0009 | 0.0097 | 3.3190 |
| `strategies.carry_maker24` | -0.2609 | 0.5469 | 0.2089 | -0.3841 | 3.3266 |
| `strategies.spot_perp_basis` | -0.2751 | -0.0938 | 0.0033 | 0.0266 | 3.2307 |
| `strategies.xyz_clientele_tug` | 0.1652 | 0.0081 | -0.0109 | 0.5619 | 2.9743 |
| `strategies.l1_qp_optimizer` | -0.5100 | -0.2046 | 0.0000 | 0.0170 | 3.2307 |
| `strategies.carry_maker_bounded` | -0.0949 | 0.5571 | 0.2752 | -0.2076 | 3.3266 |
| `strategies.funding_dispersion_carry` | 0.1677 | -0.2304 | 0.0084 | 0.0184 | 3.2307 |
| `strategies.low_turnover_blend` | -0.3645 | 0.3669 | 0.0001 | 0.0134 | 3.2307 |
| `throne.strategies.breakout_strategy` | 0.1652 | 0.0441 | 0.4422 | -0.1705 | 3.3262 |
| `throne.strategies.liquidity_sweep` | -0.1203 | 0.2890 | 0.6200 | 1.2541 | 3.3262 |
| `throne.strategies.mean_reversion_strategy` | -0.2933 | 0.2339 | 1.2378 | 0.8858 | 3.3262 |
| `throne.strategies.momentum_strategy` | 0.4796 | -0.0119 | 0.3396 | 0.0700 | 3.3262 |
| `throne.strategies.scalping_strategy` | 0.5243 | -0.0619 | 0.9856 | 1.0952 | 3.3262 |
| `throne.strategies.sr_fibo_wrapper` | 0.3874 | 0.1911 | 0.4014 | 1.6671 | 3.3262 |
| `throne.strategies.trend_continuation` | 0.6401 | 0.0426 | 0.0772 | 0.3614 | 3.3262 |
| `strategies.hl_mm.policy` | 5.2484 | 1.4709 | -0.3127 | 0.0000 | 3.3262 |
| `gold_sar.engine` | 0.3076 | 0.2028 | -1.0041 | 1.5558 | 3.3147 |
| `strategies.stopgrid` | 0.4922 | 0.1404 | -0.2145 | 0.2423 | 3.3262 |

How to read it:
- No upgrade helps everywhere. The regime throttle and the toxicity veto help most of the intraday rules.
- Maker execution helps the high-turnover Throne rules most, which is where cost dominated. For the two maker engines it is negative, because the "execution" ablation is a pure taker and the taker wins.
- BOCPD/conformal sizing is mixed. Its sign flips across engines, so it is not a free improvement.

## 7. Replica fidelity, and the replica-gap rows

Most legacy replicas land close to the recorded studies:
- funding_dispersion: Sharpe -0.0232 vs -0.0381, turnover 30.0x vs 31.6x;
- xyz_clientele: -0.6962 vs -0.7514, 26.6x vs 26.6x;
- spot_perp_basis: turnover 60.5x vs 59.7x;
- the Throne trade counts and win rates, above.

Three rows are flagged `replica_gap_flag` and are evidence about the replica, not the original engine:

- **`orthogonal_factors`.** Replica Sharpe 1.0961 vs recorded 0.3973. The replica runs on the Binance perp universe including delisted coins, without the absorption-ratio gate. The study ran on its HL-based `cap_study` panel. Its upgraded numbers are also robust: 2x cost OOS 1.71, 1 day late 1.85, without its best quarter 1.45. This is the most interesting finding in the lab, but it is a *new* hypothesis on a different universe, not a resurrection. Recommendation: a registered replication on the original panel, to explain the gap, before any new trial.
- **`l1_qp_optimizer`.** Replica 0.3241 vs recorded -1.6074. The unlock-dilution alpha was not reloaded, so this replica is carry-only.
- **`throne.strategies.mean_reversion_strategy`.** 4,447 replica trades vs 59 recorded. Throne's confluence scorer is far stricter than the compact rule.

## 8. Causality proof (all 19 engines pass)

For each core engine the upgraded decision path is computed on a truncated panel: weights or exposures, plus the overlay inputs (sizing, changepoint probability, regime, VPIN, ATR, toxicity, cascade) and the execution action log. Every bar after `t_cut` (70 %) is then deterministically mutated. In all 19 engines, the `[0..t_cut]` prefix hash is bit-for-bit identical, the suffix hash changes, and a one-step-lookahead leak changes the prefix hash, so the negative control is detected (`causality_proof.all_ok = true`).

The test suite also injects a leaky builder that peeks one day ahead, and the harness rejects it (`causal_proof_ok = false`).

## 9. Honesty notes and limitations

- **The stop rule changed once.** A first pilot used a pure 4x ATR stop on the Throne rules. It *tightened* momentum's swing stops, contradicting the upgrade's stated intent, so the rule became `max(4x ATR, legacy stop)`. The 7 discarded pilot variants are counted in `n_trials_effective` (422).
- **One universe filter was removed.** It used full-window liquidity, which could leak future liquidity into early universes. The column set is now just "listed at some point before the window end", and all-NaN columns cannot change any output.
- **The repo's PBO helper could not be reused.** `apex.validation.overfit.pbo_cscv` raises in its diagnostic slope fit on degenerate in-sample metrics, so the same rank-logit CSCV was re-implemented in the lab without the slope.
- **The legacy columns are compact replicas**, not the archived modules themselves. The 1,000-line Throne bodies, the tick-level gold/stop-grid state machines and the HL queue simulator were not re-run. Each row's `replica_fidelity` says how close the replica lands.
- **Bar-level fills are optimistic.** The maker bias is measured and removed against the real tape. The market-maker and stop-grid rows have no real-tape anchor here, but both lose by orders of magnitude more than any plausible bias.
- **Proxies are labelled.** Binance bars stand in for HL microstructure; a vol-spike proxy stands in for R2 box stress; data/events/stocks stands in for xyz perps (as in HL_EDGE 147). Each is labelled in the snapshot.
- **Engineering verification on this PC.** One mandated pytest run died with a native `0xC0000409` fail-fast, and one more with a spurious numpy error, inside the snapshot fixture. Neither reproduced in 5 consecutive full runs or outside pytest. Both match this PC's recorded native-crash instability. The final runs were clean (section 10).

## 10. Reproduce

```powershell
$env:PYTHONMALLOC="malloc"; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"
python -X specialize=0 -m apex.retired_strategy_resurrection_lab --data-dir <path-to>\apex-trading-system\data          # summary
python -X specialize=0 -m apex.retired_strategy_resurrection_lab --data-dir <path-to>\apex-trading-system\data --json   # sealed snapshot
python -X specialize=0 -m pytest --assert=plain -q --basetemp .pytest_tmp_w34a tests/test_wave34a_retired_strategy_resurrection_lab.py tests/test_live_reachability.py tests/test_lane_guard.py
```

Without `--data-dir`, the lab reads `<repo>/data`. Where that is absent (CI, or a fresh worktree) it runs the deterministic benchmark and says so in `data_origin`.
