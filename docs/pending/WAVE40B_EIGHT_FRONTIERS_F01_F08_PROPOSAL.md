# Wave 40-B: Eight Missed Legal Frontiers `F01`-`F08` - Math Specs, Cost Models, Hard Lines Check and Honest Real-Data Results

**Status:** DRAFT proposal, Pure Lane A, shadow only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`). This is **NOT a registration**: `docs/HL_EDGE.md` and `apex/trials.py` (`REGISTRY_TRIALS = 320`) are untouched, and the firm trial count only moves when the main agent merges a registration. Nothing here earns capital; a pass of any bar below would earn a forward paper run.

- **Implementation:** [`apex/missed_frontiers_f01_f08_engine.py`](../../apex/missed_frontiers_f01_f08_engine.py) (`SCHEMA = "apex.missed_frontiers_f01_f08.v1"`, `build_missed_frontiers_snapshot(*, data_dir, state_dir, now_ms, offline_only=True)`, `verify_missed_frontiers_snapshot(doc)`).
- **Verification:** [`tests/test_wave40b_missed_frontiers_f01_f08.py`](../../tests/test_wave40b_missed_frontiers_f01_f08.py).
- **Source of the eight specs:** `apex/estate_verticals_gap_auditor.py` (`_FRONTIERS`). Wave 40-D wires this engine and the auditor in one pass; this PR touches neither the auditor nor `refresh_live_master_app.py`.
- **Measured:** 2026-11-30 on this PC's `data/` lake, the R1 rate map replayed one minute after its own timestamp (`now_ms = 1796038920192`). Snapshot `snapshot_sha256 = 557200e701d75c6d214be8bc6eaa93d01026a36adef861cf859535e88a845e40`, `verify_missed_frontiers_snapshot = True`, 45 KB, zero floats on the wire.

## Headline (read this first)

| | Result |
|---|---|
| Frontiers built, each with an exact engine and a causal proof | **8 of 8**, `causal_proofs_passed = 8` |
| Backtested on real local series | **5**: `F01` (funding history), `F02` (1m tape), `F04` (hourly), `F06` (daily events), `F07` (BVOL index) |
| Real-data premise test, no P&L | **1**: `F05` (floating-yield mean reversion) |
| Priced models with assumed or too-short inputs | **2**: `F03` (9 live premium samples), `F08` (no auction history) |
| Cleared a pre-registered development bar | **0 of 5**. `positive_oos_edges = []` |

The finding is as useful as a pass would have been: none of the five real-data backtests clears its bar. `F04` shows a calendar effect that decays out of sample, `F06` shows a drift that a placebo reproduces, `F01` shows that chasing the top funding loses to a diversified basket, `F02` shows real reset-hour volume with no directional edge, and `F07` shows the wing hedge cutting drawdown while turning the sleeve's Sharpe negative. Every number below is read from the snapshot, not written by hand.

## 0. Ground-truth invariants and study discipline

1. **Exact decimal on the wire (`docs/GROUND_TRUTH.md` section 0.2).** Research statistics use floats inside numpy; every value that leaves the module is a `Decimal` string and `canonical_json` raises on any float. Inputs that are `bool`, `None`, `float`, NaN, Inf, non-positive where positivity is required, stale, future-dated, crossed or malformed fail closed (`FrontierInputError`). The module never changes the process-wide decimal context.
2. **Parameters fixed before the run.** Nothing is fitted. The in-sample and out-of-sample halves are stability checks, not a fit-then-validate split. One variant is declared **primary** per frontier before the run, and its pass bar is never relaxed afterwards.
3. **Variants and deflation.** Declared variant evaluations: `F01` 1, `F02` 4, `F04` 3, `F06` 3, `F07` 6 = **17**. Every reported DSR is deflated at `REGISTRY_TRIALS + variants`. If the main agent registers these, the firm count rises by at most 17.
4. **Holdouts stay unopened.** `docs/GROUND_TRUTH.md` section 5: a holdout read for one signal is not clean for its variants. Bars after each family's end are never read (enforced in the loaders and tested).

   | Frontier | Last bar read | Why |
   |---|---|---|
   | `F02`, `F04` | **2026-08-31** | study window; `2026-09-01` onward and `data/m1_oos` are never read |
   | `F01`, `F05`, `F06` | **2024-12-31** | the Binance-record carry, unlock and listing families (`docs/HL_EDGE.md` clusters 57, 149) have their holdout `2025-01-01` to `2026-09-30` already opened for them |
   | `F07` | **2025-06-30** | `docs/pending/vol_premium_deribit_wing_hedge.md` locks the `vol_premium` family holdout from `2025-07-01` |

   "Out of sample" below therefore means the later part of the development window, labelled `LATE_DEVELOPMENT_NOT_THE_REGISTERED_HOLDOUT` where it matters.
5. **Costs (`docs/GROUND_TRUTH.md` section 1.1).** Hyperliquid base tier: perp taker 4.5 bp, maker 1.5 bp; slippage 2 bp on the ten largest, 6 bp otherwise. No mid fills. `2x` stress doubles fees and slippage.
6. **Causal proof (`prefix_sha256`).** For each signal the harness permutes every value after a cut in every input and requires the output before the cut to be bit-identical. It cuts at 60 % of the series and at up to eight event rows (cut = event row + 1), so a decision that peeks even one bar ahead of a sparse event is exposed. A deliberately leaky one-row look-ahead is run through the same harness and must be detected, and a proof where the signal never fires is **vacuous and counts as a failure**. Six proofs run on real arrays (`F01`, `F02`, `F04`, `F05`, `F06`, `F07`); `F03` and `F08` have no real series and use a seeded fixture, labelled `SYNTHETIC_FIXTURE`. No performance number is ever taken from a fixture.

   | | prefix_sha256 (60 % cut) | active rows | cuts | input |
   |---|---|---:|---:|---|
   | `F01` | `5c6c8010cf32d5dd755783818ea5bba2997422d67aa7d46652ad894d7c5a6cc3` | 1800 | 9 | real funding |
   | `F02` | `645f1eff2b3a309f13534cc6675cc583f5f7a1d6414c21707d9b58e019e768c5` | 143 | 9 | real 1m BTC |
   | `F03` | `359307f206bd10311e2aec55aa514909070ec2c54644699e9f1cf7ef0bf2cd80` | 290 | 9 | fixture |
   | `F04` | `5530ba4f7eb859e7545c5d49dee89dac345db2af0c7311e3e7dac3c0fe992cc6` | 36 | 9 | real hourly BTC |
   | `F05` | `59cdc0acba8c49a8db01762e1e9049c3011da532d82a14aa404a5fafca868476` | 1433 | 9 | real funding |
   | `F06` | `51725ecffa84962090ee4b8d2ac4af64458eb7b21fe2a51efe84d8a7f4d5fc1e` | 36 | 9 | real unlocks + volume |
   | `F07` | `f87b367a9d1e395842c9feb0e9925a58f27852afa87abf4b96a6fd4e32e63a1f` | 1067 | 9 | real BTC daily |
   | `F08` | `337b7cf58e7de9c461c5f635ea00c4059243904799c1ff7f9208fe9d09ea97c2` | 264 | 9 | fixture |

## 1. Hard Lines 1-5 verification

Every frontier is a public structural or calendar inefficiency. None involves spoofing, layering, wash volume, quote stuffing, price pushing, non-public information or self-dealing, and the module sends no order (zero `apex.live` imports, read-only, tested by AST scan).

| | Verdict | Note |
|---|---|---|
| `F01` | CLEAN | Accounts and funding are owner acts (Hard Line 2); counterparty concentration is capped at 40 % per venue in the router. |
| `F02` | CLEAN | Observes public flow; maker orders rest at the touch and are real liquidity. |
| `F03` | **CONDITIONAL** | Price differential is Hard Line 1 clean, but Korean KYC, AML and foreign-exchange rules need owner and counsel sign-off. No rail, account or route exists, and none is built. |
| `F04` | CLEAN | Public calendar effect; the regulated-futures leg is a measurement only. |
| `F05` | CLEAN | On-chain fixed income; wallet and keys remain owner acts. |
| `F06` | CLEAN | Public announcements only; any non-public information would break Hard Line 1. |
| `F07` | CLEAN | Listed-options account and regional availability are owner acts. |
| `F08` | CLEAN | Only genuine user intents; self-dealing would break Hard Line 1. Solver permission is an owner decision. |

## 2. `F01` Cross-venue portfolio-margin capital efficiency and collateral router (lifts `P10`, `P03`)

**Math.** Per 1 of delta-neutral notional (spot long plus perp short on one venue): isolated capital `1 + 1/min(L, 5)`; portfolio or unified capital `1 + max(0, max(basis_shock, floor) - LTV)`, because delta nets and spot counts as collateral at its LTV; multiplier = isolated / portfolio; spare collateral `LTV - stress`. A perp long on one venue against a perp short on another **cannot** net (`pm_lift_multiplier = 1`). The router fills best return-on-capital first, bounded by 2 % of quoted liquidity, 40 % of capital per venue, and capital; transfer drag is 2 bp x 12 rebalances = 0.24 % a year. Collateral stacking borrows `0.5 x` the headroom (capped by the borrow quote's liquidity) and recycles it at `max(0, carry - borrow - drag)`. All exact `Decimal`.

**Parameters.** Hyperliquid unified is from `docs/GROUND_TRUTH.md` section 4 (spot 65 % LTV, perps 5x; portfolio margin is refused on mainnet). The OKX, Bybit and Deribit rows are **assumed public-rule parameters, not recorded tables** and the snapshot says so (`param_source`). Every portfolio venue therefore shows the same `1.2x`: the multiplier is a model output, not a venue measurement.

**Allocation on the live R1 rate map** (`state/usd_rate_map.json`, fresh, $100,000): portfolio margin deploys Hyperliquid `ETH-PERP` $40,000 at 10.11 % and Bybit `ETHUSDT-PERP` $40,000 at 4.97 % (carry **$6,033.80 / yr**, notional $80,000); isolated deploys $66,667 (**$5,028.17**). Portfolio margin adds **+100.56 bp / yr** on capital. Stacking at the cheapest borrow (Deribit box 0.58 %, $50,000 liquidity) adds a modelled **+184.20 bp / yr**, with offshore-counterparty and transfer risk. A stale map returns no allocation (tested).

**Real-data backtest** (18 coins of Binance 8h funding, `2020-01-01` to `2024-12-31`; hold the top 3 by trailing 14-day mean funding above a hurdle; one-way turnover cost 15.5 bp):

| | n | Sharpe | t | CAGR | MaxDD | DSR (`320+1`) |
|---|---:|---:|---:|---:|---:|---:|
| full | 1827 | 4.17 | 9.33 | +9.86 % | 10.60 % | 1.0000 |
| in sample `2020-2022` | 1096 | 6.36 | 11.01 | +18.41 % | 6.20 % | 1.0000 |
| late development `2023-2024` | 731 | **-1.47** | -2.08 | -1.82 % | 5.18 % | 0.0047 |
| control: equal-weight all coins, `2023-2024` | 731 | 12.34 | 17.46 | +8.14 % | 0.29 % | |

Selection uplift versus the control, `2023-2024`: **-2.65 bp / day**. Mechanical portfolio-margin scaling adds +157 bp / yr over the full window (+282 in sample, -30 late, because the carry itself turned negative).

**Honest read.** The capital-efficiency lift is real arithmetic but only as good as the margin table behind it. Chasing the highest trailing funding fails out of sample and loses to a plain diversified carry basket after turnover costs; the carry basket itself earned 2.14 bp / day. Funding-only Sharpe ignores basis, borrow and liquidation risk, so 12 is not a tradable Sharpe. **Blockers:** recorded per-venue margin and haircut tables, owner-opened accounts, a reconciled collateral transfer rail.

## 3. `F02` Intraday 1m taker flow and funding-reset-hour micro-edge (lifts `P02`, `P07`)

**Math.** At the bar before each 8h funding reset (`00:00`, `08:00`, `16:00` UTC), `imb` = (taker-buy minus taker-sell quote flow) / quote volume over 5 minutes; `z` = 5-minute return / (60-minute one-minute volatility x sqrt 5). Trade only if `|imb| >= 0.10`, `|z| >= 1` and the move agrees with the flow; `REV` fades it, `CONT` follows it. One-bar latency, 15-minute hold, 1x notional. `taker`: pay taker plus slippage both ways (13 bp round trip). `maker`: rest a limit 1 bp inside the touch for 3 bars; it fills **only if price trades strictly through it** (every fill is an adverse-selection fill), exit is a taker order (8 bp). Control: the same rule at `04:00`, `12:00`, `20:00`. `L2_PROXY`: no tick L2 exists on disk, so taker flow is the proxy; the exact multi-level `microprice_skew_bp` Decimal function is built and tested for the day an L2 recorder exists.

**Real data** (`data/m1` BTC and ETH, `2024-01-01` to `2026-08-31`, pooled half and half; IS = to `2025-06-30`, late development = from `2025-07-01`):

| variant | BTC trades | gross bp / trade | full Sharpe | IS | OOS | OOS at 2x cost | control OOS |
|---|---:|---:|---:|---:|---:|---:|---:|
| `REV_maker` (primary) | 339 | -1.84 | -3.36 | -4.21 | **-2.16** | -4.47 | -3.32 |
| `REV_taker` | 436 | -0.37 | -4.98 | -5.86 | -3.75 | -7.56 | -5.58 |
| `CONT_maker` | 359 | -1.49 | -3.58 | -3.42 | -3.77 | -5.83 | -3.44 |
| `CONT_taker` | 436 | +0.37 | -5.22 | -5.14 | -5.32 | -8.47 | -5.39 |

Reset-hour profile (BTC, versus an ordinary minute): quote volume **2.01x** in the first minute after a reset and 1.4x five minutes on; absolute return only 1.19x. Coarse depth skew (about every fifth day, one-day lagged) has Spearman +0.154 with the next-day return on BTC (approx. t 2.17, n 195) and +0.052 on ETH: context only, two coins, no trade rule.

**Honest read.** The reset-hour volume surge is real and measurable; a directional edge in it is not. Gross edge per trade sits within about 2 bp of zero against an 8-13 bp round-trip cost, matching the earlier minute studies (`docs/HL_EDGE.md` clusters 22-28, 210, 212, 213). **Blocker:** a tick-level L2 recorder; only then can microprice and queue position be tested.

## 4. `F03` KRW/USD regulated rail model for Upbit kimchi premium (lifts `P15`)

**Math.** One loop: buy BTC globally (hedged with a perp short), move it to the Korean venue, sell at the premium, repatriate the KRW. `net_bp = premium - (9 spot + 13 hedge round trip + 5 exchange + 25 FX + 10 stablecoin ramp + fixed fees / notional) + hedge funding earned in transit`. At a $10,000 loop the fixed $45 is 45 bp, so **total cost 107 bp**. Cycle 56 hours, 156 loops a year if uncapped; the assumed annual remittance cap of $50,000 allows **5**. All rail parameters are `ASSUMED_NOT_MEASURED_OWNER_AND_COUNSEL_MUST_REPLACE`.

**Live measurement** (9 hourly public samples, `2026-11-29` to `2026-11-30`): last 127.86 bp, mean 141.39, range 113.49 to 177.05; entry band q85 165.08, exit band q35 127.22 (n < 30: indicative only).

| premium | net bp / loop | annualised return on capital (cap-bound) | max profit / yr |
|---:|---:|---:|---:|
| 50 | -57 | -2.85 % | $0 |
| 100 | -7 | -0.35 % | $0 |
| **127.86 (last)** | **+20.86** | **+1.04 %** | **$104.32** |
| 141.39 (mean) | +34.39 | +1.72 % | $171.96 |
| 250 | +143 | +7.15 % | $715.00 |
| 400 | +293 | +14.65 % | $1,465.00 |

**Honest read.** A 1.3-1.8 % gross premium is a 0.2-0.7 % net one, and the remittance cap, not the spread, bounds the profit at about $100-$200 a year. No history exists to backtest a band (`need_data data/kimchi_history`), so none is claimed. **Blockers:** an owner and counsel decision on a lawful rail, and a recorded hourly premium history.

## 5. `F04` CME weekend gap and Monday convergence (lifts `P01`, `P06`)

**Calendar.** CME Globex crypto closes Friday 17:00 ET and reopens Sunday 18:00 ET: Fri 21:00 to Sun 22:00 UTC in US daylight time, Fri 22:00 to Sun 23:00 UTC otherwise, with the transition-Sunday cases handled per date (weekends are 48, 49 or 50 hours; tested for 2020-2026).

**Signal.** `g = ln(P_reopen / P_close)`; `z = g / (168h hourly vol x sqrt(hours across the weekend))`. `FADE_Z1` (primary): if `|z| >= 1` trade against the gap. `FADE_ALL`: every weekend. `MOMENTUM_Z1` is the sign-flipped control. Entry one hour after the reopen, exit 16 hours after it, real Binance funding charged, 13 bp round trip, BTC and ETH half each. CME prices are **proxied by Binance spot**: no CME settlement history is on disk.

**Real data** (`BTCUSDT_H1.csv`, `ETHUSDT_H1.csv`, 347 weekends, `2020-01-01` to `2026-08-31`; IS to `2022-12-31`, late development from `2023-01-01`):

| variant | traded | mean net bp / traded weekend | hit | t | IS Sharpe | OOS Sharpe | OOS at 2x |
|---|---:|---:|---:|---:|---:|---:|---:|
| `FADE_Z1` (primary) | 65 | **-110.4** | 0.32 | -2.67 | -1.59 | **-0.40** | -0.47 |
| `FADE_ALL` | 347 | -21.8 | 0.48 | -1.48 | -0.41 | -0.82 | -1.27 |
| `MOMENTUM_Z1` (control) | 65 | +92.0 | 0.66 | +2.24 | +1.44 | +0.24 | +0.16 |

Gap statistics: mean absolute gap 176 bp (BTC) and 287 bp (ETH); price revisits the Friday close within 24 hours in 47 % (BTC) and 49 % (ETH) of weekends with a gap of at least 50 bp. That is a coin flip, not a "gap fill".

**Honest read.** The fade the folklore suggests loses. The control that continues the gap looked good in sample (t +2.24, Sharpe +1.44) and decays to Sharpe +0.24 in late development; it was **not pre-registered**, so it is reported as a post-hoc observation and is not a result. `monday_basis_convergence_bp` (exact Decimal, monotone in the hold) is a model for when a regulated-futures basis is recorded. **Blocker:** CME weekend settlement history.

## 6. `F05` Pendle PT/YT fixed-yield engine and DeFi vault rotator (lifts `P10`)

**Math (exact Decimal).** `fixed_apy = (1/PT)^(365/days) - 1`; `implied_apy_zscore` against trailing history (sample std, fails closed under 20 observations or a flat history); hold-to-maturity net APY = gross - gas amortised over the term - entry slippage - depeg haircut, **refused outright** if the underlying trades below a 0.995 floor; the maturity roll fires only inside a 14-day window and only if the next market beats the current one by roll gas (annualised over the new tenor) plus hysteresis; the vault rotator moves capital only if the extra yield over the horizon repays two gas payments, slippage and a hysteresis margin, excludes depegged vaults, and holds (fails closed) if the current vault is not quoted.

**Worked example (HYPOTHETICAL inputs, no Pendle data exists on disk):** PT 0.975, 90 days, $50,000: gross **10.813428 %**, gas drag 0.097333 %, slippage drag 0.202778 %, depeg haircut 2.027778 %, net **8.485539 %**; with the underlying at 0.99 the position is refused.

**Live quotes** (R1 rate map): Kamino USDC 6.3242 % versus Aave v3 USDC 3.036 %. The rotator **holds**: the extra $135.13 over 30 days does not repay the $170.00 switch cost. The quote with 0 % yield (a dead market) is dropped.

**Real-data premise** (non-overlapping 30-day samples, BTC and ETH funding as the floating-yield analogue, to `2024-12-31`): the causal 365-day z-score of the 30-day mean floating yield predicts its forward change with **-0.74** correlation in sample (n 46, t -7.2) and **-0.37** in late development (n 46, t -2.62); BTC and ETH are highly correlated, so the effective sample is smaller. This supports "a rich floating yield mean-reverts, so locking a fixed rate is attractive". It is a premise, **not a Pendle P&L**. **Blocker:** a daily Pendle implied-APY and pool-depth recorder, and an owner-funded wallet.

## 7. `F06` Unlock, new-listing decay and pre-market convergence (lifts `P05`)

**Events.** `UNLOCK`: a day on which newly unlocked tokens are at least 1 % of the cumulative unlocked so far and the prior 30-day median quote volume is at least $2M (14-day cooldown). `POST_H7`: short at that day's close, cover 7 days later (primary, no foreknowledge needed). `PRE_T3_T1`: short 3 days before, cover 1 day after (assumes the schedule was public 3 days ahead). `LISTING_DECAY_D3_H7`: first Binance perp launch notice per coin, short at the close of the third trading day, cover 7 days later. All hedged long `beta x BTC` (beta from 60 prior days, default 1), real Binance funding on both legs, 21 bp on the coin and `13 x beta` bp on the hedge. Placebo: the same trade shifted 37 days. Unlock schedules are DefiLlama's **current** version, not point in time (`docs/HL_EDGE.md` section 22 flags the same flaw).

**Real data** (95 coins with unlocks, prices and funding, `2022-01-01` to `2024-12-31`; late development from `2023-07-01`; book = events / 10 on their exit day):

| variant | events | mean net bp (all / IS / late) | t (all) | median bp | late at 2x | **placebo mean bp** | book OOS Sharpe |
|---|---:|---|---:|---:|---:|---:|---:|
| `UNLOCK_POST_H7` (primary) | 370 | +64.8 / +131.5 / +55.6 | 0.74 | +257.9 | +19.2 | **+114.8** | **0.45** |
| `UNLOCK_PRE_T3_T1` | 368 | +65.0 / +27.9 / +70.3 | 1.26 | +164.0 | +34.1 | -54.7 | 0.82 |
| `LISTING_DECAY_D3_H7` | 170 | +198.4 / +544.2 / +98.8 | 0.94 | +716.7 | +64.8 | +58.7 | 0.31 |

**Honest read.** The primary variant fails: its placebo (a random later window on the same coins) earns **more** than the events, so the drift is the 2022-2024 altcoin decline, not the unlock. The pre-unlock variant is the only one whose placebo is negative, with a late book Sharpe of 0.82, but its t is 1.26 and it leans on the non-point-in-time schedule, so it is the lead to register, not a result. Listing decay has a large typical gain (median +717 bp) and fat-tailed squeezes (t 0.94), and decays from IS to late development. **Pre-market leg:** `premarket_convergence_bp` is exact Decimal (hypothetical: perp 1.20 against first spot 1.10, 3 days, funding 10 %: gross 833.33 bp, net 820.55 bp) and there is no recorder. **Blockers:** a pre-market perp versus first-print recorder, and point-in-time unlock schedules.

## 8. `F07` Wing-hedged VRP, 25-delta skew, calendar spread and gamma scalp (lifts `P04`)

**Structure.** Seven-day tranches opened daily at the prior day's BVOL (one-day lag, conservative), weight 1/7 each, BTC and ETH half each. Strikes by exact zero-rate Black-Scholes delta inversion. Shorts are sold at `IV x skew - 1.5 vol points`, wings bought at `IV x skew + 2.5 points`; skew multipliers (25-delta put 1.05, call 1.02; 10-delta wing put 1.15, call 1.10) are **assumed**, not measured. Deribit fees: opening `min(0.03 % of spot, 12.5 % of premium)` per leg, delivery `min(0.015 %, 12.5 % of intrinsic)` on in-the-money legs. Gate: BTC above its 200-day mean with that mean rising over 20 days. Gamma scalp: long ATM straddle bought at the ask, delta-hedged daily at the entry IV, hedging costs charged. Calendar spread: exact Decimal and vega-neutral, **model only** (no term-structure data). The optional read-only Deribit chain probe (`public/get_book_summary_by_currency`, skew from the 25-delta-equivalent strikes) is **skipped when `offline_only=True`** (the default and the only mode used here) and degrades softly when unreachable.

**Real data** (`data/binance_bvol` as a 7-day IV proxy, `2023-06-20` to `2025-06-30`, 735 daily book returns; IS to `2024-06-30`, late development from `2024-07-01`; expiry-settled, no intraday mark to market):

| variant | Sharpe full | CAGR | MaxDD | Sharpe IS | Sharpe late | worst week |
|---|---:|---:|---:|---:|---:|---:|
| `STRADDLE_1X` naked | 3.15 | +49.7 % | 20.94 % | 4.06 | 2.42 | -16.06 % |
| `STRANGLE25_1X` naked (**before**) | 2.91 | +32.4 % | **14.40 %** | 3.91 | 2.15 | -13.91 % |
| `CONDOR_HALF_GATED` (**after**, primary) | -1.11 | -1.9 % | **7.55 %** | -0.78 | **-1.69** | -2.10 % |
| `CONDOR_1X_UNGATED` | -1.51 | -6.9 % | 21.05 % | -0.72 | -2.23 | -4.36 % |
| `GAMMA_SCALP_1X` | -10.40 | -54.0 % | 79.07 % | -16.34 | -6.97 | -5.63 % |
| `CONDOR_HALF_GATED_PLUS_GAMMA_25PCT` | -11.07 | -19.2 % | 34.88 % | -14.68 | -8.33 | -2.07 % |
| control, realised-vol priced | -3.21 | -5.0 % | 11.65 % | -2.75 | -4.05 | -1.78 % |
| stress: 2x cost / skew +25 % +20 % / IV one day stale | -4.71 / -4.44 / -1.10 | | 16.46 / 15.98 / 7.49 % | | -4.83 / -4.56 / -1.67 | |

**Before versus wing-hedged.** Max drawdown falls from **14.40 % to 7.55 % (-6.85 pp)** and the worst week from -13.9 % to -2.1 %, with the gate open 60 % of days; but the sleeve's Sharpe goes from +2.15 to **-1.69** in late development. The naked Sharpe of 2-4 is a calm-regime artifact of a short-vol sale priced off a smooth index, with a -16 % worst week; it is not an edge to take. Wings alone at full size do not cure the drawdown (21.05 %): the gate and the half size do the work, and every stress variant of the primary is negative too.

This reproduces the finding in `docs/pending/vol_premium_deribit_wing_hedge.md`: the tail is curable, but the net edge is decided by the **real wing skew and combo spread**, which an index cannot show. **Blocker:** real Deribit option-chain quotes (the probe is built; the owner account is not).

## 9. `F08` Bridge liquidity imbalance and intent-solver fill economics (lifts `P09`, `P15`)

**Math (exact Decimal).** Per fill: `net_bp = fee - rebalance - cost_of_capital x inventory_days / 365 - P(fail) x loss`, then minus destination and source gas. Bridge fee under imbalance: `base + slope x max(0, 1 - ratio)^2` (4 bp at balance, 19 bp at ratio 0.5, 33.4 bp at 0.3). The planner fills best net bp first, bounded by per-chain inventory x a 3x daily turnover cap, and skips any fill whose net is below a $0.25 floor (atomic-failure guard). The imbalance signal is a causal EWMA of the destination pool ratio.

**All protocol parameters are ASSUMED, not measured** (`ASSUMED_NOT_MEASURED_NO_AUCTION_FILL_OR_FEE_HISTORY_RECORDED`). Under them: Across and Stargate are negative before gas at any size (-1.90 and -3.09 bp); CoW and UniswapX are +2.87 and +3.37 bp before gas, with break-even fills of $12,177.68 and $8,891.23. An illustrative eight-intent scenario with $30,000 of inventory on each of three chains fills two intents for **$6.25** against an assumed $40 a day of fixed cost: **-$33.75 a day**, a 0.16 coverage ratio.

**Honest read.** Not an edge claim. It shows the shape of the problem: thin per-fill bp, fixed gas and engineering cost, and the need for large inventory. **Blockers:** solver whitelisting or bonding (permissioned), pre-funded multichain inventory, and a recorded auction, fill and fee history.

## 10. Pillar lifts, and what is not lifted

| Frontier | Pillars | What this adds (evidence, not maturity) |
|---|---|---|
| `F01` | `P10`, `P03` | exact margin and router engine, funding-selection backtest |
| `F02` | `P02`, `P07` | 1m reset-hour study, exact microprice function |
| `F03` | `P15` | priced rail model on the live premium |
| `F04` | `P01`, `P06` | DST-exact CME calendar and a 347-weekend study |
| `F05` | `P10` | exact PT, roll and rotator engine, floating-yield premise |
| `F06` | `P05` | unified unlock, listing and pre-market event engine |
| `F07` | `P04` | wing-hedged options engine, before/after drawdown |
| `F08` | `P09`, `P15` | exact solver economics, no measured edge |

**`P11` (prediction markets and weather), `P12` (on-chain flow and meme shield) and `P14` (stat-arb) are not lifted by any F01-F08 specification**, and this module does not pretend otherwise: the snapshot lists them under `pillars_not_addressed`. No pillar's maturity score should rise from this PR on the strength of a failed bar; the auditor should record that the engines now exist and what the evidence says. Wave 40-D owns that wiring.

## 11. Known weaknesses (flagged once)

- Margin rates for OKX, Bybit and Deribit, all `F03` rail costs, all `F08` protocol parameters and all `F07` skew multipliers are assumptions; `F03` has 9 samples; `F08` has no data.
- Funding is Binance 8h funding used as a proxy for perp carry on a venue we cannot reach (`F01`, `F04`, `F05`); BTC and ETH moves are correlated, so effective sample sizes are smaller than `n`.
- Daily-book Sharpe on sparse events (`F04`, `F06`) is dominated by few observations; the t-statistics above are the sturdier read.
- `F07` settles at expiry and understates intraday drawdown; BVOL is an ATM index, not a chain.
- Unlock schedules are not point in time.

## 12. Reproduce

```text
python -m apex.missed_frontiers_f01_f08_engine --now-ms 1796038920192          # summary + sha, fully offline
python -m apex.missed_frontiers_f01_f08_engine --now-ms 1796038920192 --full   # whole snapshot
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 pytest -q tests/test_wave40b_missed_frontiers_f01_f08.py tests/test_live_reachability.py tests/test_lane_guard.py
python -m apex.security_audit --root .
python scripts/check_lane_guard.py --base feat/agent-desk --head HEAD
```

The data lake lives in the main checkout; `data_dir=None` finds it from a worktree through the `.git` pointer, or set `APEX_DATA_DIR` / `APEX_STATE_DIR`. Without the lake every frontier degrades to its engine-and-proof-only form and reports `NO_LOCAL_*`; no number is ever invented.

**Verified at commit time:** see the PR description for the exact test counts, security-audit result and lane-guard verdict.
