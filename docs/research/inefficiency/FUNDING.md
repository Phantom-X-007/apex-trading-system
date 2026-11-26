# Study 1: funding-settlement mechanics, Hyperliquid vs Binance

Cluster `ineff-funding-2026-11-26`. Research and paper only; read-only public data, no keys, no orders.

**Registration:** [docs/pending/inefficiency_funding_mechanics.md](../../pending/inefficiency_funding_mechanics.md), committed in `dc89bb4a` before any data was downloaded.

**Code:**
- Pure study maths: [apex/strategies/funding_mechanics.py](../../../apex/strategies/funding_mechanics.py).
- I/O: [apex/strategies/inefficiency_data.py](../../../apex/strategies/inefficiency_data.py).
- Runner: [scripts/inefficiency_funding.py](../../../scripts/inefficiency_funding.py).
- Fetcher: [scripts/inefficiency_fetch.py](../../../scripts/inefficiency_fetch.py).
- Tests: [tests/test_inefficiency_studies.py](../../../tests/test_inefficiency_studies.py).

**Results files:** `reports/inefficiency/funding_{dev,holdout}.json`. Both are gitignored and live in the main checkout.

This study does not redo D (persistent carry) or E (price dislocations). It is about the settlement clock itself.

## Verdict

| Part | Result | Verdict |
|---|---|---|
| **M1: predictability** | Both venues' settlements are known before they happen, from public data. **Binance**, rebuilt from the archive's 1-minute premium index: MAE 0.04–0.10 bp per settlement on the 8 h coins; U20 pooled MAE 0.50 bp in development and 0.15 bp in the holdout, R² 0.76, sign right 96 % of the time and 100 % when the rate is off the interest floor. **HL**, from the venue's own predicted rate: MAE 0.002 bp one minute before, 0.04 bp thirty minutes before, R² 0.98. | **Confirmed, and priced.** The rate is public, so knowing it is not an edge. One gap: on the 4 h small caps (VVV, TRUMP, MON, ZRO) the published formula over-forecasts negative rates by 2–5 bp on 10–50 % of settlements. |
| **M2: settlement drift** | **The payer's Binance basis compresses into the settlement, and this replicates.** Signed by the predicted rate, ln(perp / index) falls 0.3–0.5 bp (all coins; holdout t −5.0, −3.5, −3.1 over the last hour) and 1.2–2.9 bp when the rate is ≥ 1.5 bp (holdout t −3.3 to −5.4). The post-settlement rebound (+2.2 bp, t 3.9 in development) did not replicate (+1.3 bp, t 1.2). The perp price itself, and HL perps around Binance's clock, show nothing significant in the holdout. | **Real, not tradable.** 1–5 bp in total, against a production taker round trip of 8–12 bp on one venue. It is an execution-timing fact for carry books. |
| **M3: settlement capture** | Development picked x30 y30 θ2.0: 15 captures in 8 months (13 VVV), Sharpe 1.33, carried by a single MON listing-week capture (+554 bp). PBO 0.68. **Holdout: 0 captures** (across all 27 variants, a single settlement was ever entered: XMR on 2026-08-22, at −20.5 / −23.2 bp). A U20 settlement grosses +0.8 to +1.4 bp per capture, against a four-leg cost of 21–30 bp at production fees. | **Fails** (fewer than 100 holdout captures, DSR 0, PBO 0.68). Top-20 funding is pinned near the 1 bp interest rate. The rare large settlements are 4 h small caps, where the formula overstates the rate by about 2×. |
| **M4: caps and clamps** | 29 interval switches to 1 h across 173 overlap symbols in 12 months: 26 in development, 3 in the holdout. Development 8 h follow: +65 bp net (n 25, t 1.6), all from the premium-convergence price term (+112 bp). The funding leg was **negative** (−5 bp; positive in 44 % of events). Holdout: 3 events, −126 bp. | **Fails** (fewer than 20 holdout events). The cap does not leave a predictable funding spread: after a cap, the sign of HL vs Binance funding was right less than half the time. |

**No paper-shadow sleeve is earned.** What is worth keeping is in section 7: the settlement forecaster and the basis-compression timing note, for APEX's existing carry book.

## 1. Data

| Source | What | Window | Notes |
|---|---|---|---|
| `data.binance.vision` USD-M | `fundingRate` (with `funding_interval_hours`), 1 m `premiumIndexKlines`, `markPriceKlines`, `indexPriceKlines`, `klines` | 2025-11 → 2026-10 monthly; 2026-11-01 → 11-25 daily klines | Nov `fundingRate` is not yet published (monthly file), so realised Binance funding ends 2026-10-31 |
| same | `fundingRate` + 1 h premium for **173** HL/Binance overlap symbols (M4) | 2025-11 → 2026-10 | |
| HL `fundingHistory` | hourly rate + premium, U20 | 2025-11-01 → 2026-11-25 | 7,552–9,361 hours per coin |
| HL `candleSnapshot` | 15 m (≈52 days, the venue's 5,000-bar limit) | to 2026-11-25 | |
| HL recorded tape | `ctx` (60 s: mark, oracle, mid, predicted funding, premium), `bbo` | 2026-11-05 → 11-25, recorded hours | the check window |
| Binance spot `USDCUSDT` 1 d | collateral FX | 2025-11 → 2026-11 | |

**U20** (fixed at registration): BTC, ETH, HYPE, ZEC, SOL, VVV, NEAR, XRP, XMR, PUMP, ENA, AAVE, kPEPE, MON, ADA, ZRO, BIGTIME, BNB, TRUMP, LINK.
- 8 h symbols: BTC, ETH, ZEC, SOL, NEAR, XRP, XMR, AAVE, kPEPE, ADA, BNB, LINK.
- 4 h symbols: HYPE, VVV, PUMP, ENA, MON, ZRO, BIGTIME, TRUMP.
- None of U20 switched to 1 h in the year.
- The list is today's top 20, so it is survivorship-biased toward currently active coins.

**Split:**
- Development: 2025-11-01 → 06-30.
- Holdout: 2026-07-01 → 10-31. Opened once, recorded in `reports/inefficiency_holdouts_opened.txt` and `holdout_openings.jsonl` (commit `6b67df28`).

## 2. M1: how predictable each settlement is

**Binance.** F̂ = P̄ + clamp(I − P̄, −c, c).
- P̄ is the 1..n weighted mean of the 1 m premium closes, using only bars closed by S − lead − 1 min.
- Constant set A (I = 1e-4·h/8, c = 5e-4) beat B (c scaled by h/8) on development MAE, 0.50 vs 1.45 bp, so A was used throughout.
- Baseline: the previous settlement's rate.

| Lead | Development MAE bp | Development R² | Development sign hit | Holdout MAE bp | Holdout R² | Holdout sign hit | Holdout active MAE bp (n 326) |
|---|---|---|---|---|---|---|---|
| 0 (bars to S − 1 min) | 0.50 | 0.22 | 0.94 | **0.15** | **0.76** | 0.96 | 1.26 |
| 5 min | 0.51 | 0.19 | 0.93 | 0.16 | 0.74 | 0.95 | 1.29 |
| 15 min | 0.56 | 0.18 | 0.91 | 0.19 | 0.65 | 0.94 | 1.39 |
| 60 min | 0.93 | −0.44 | 0.81 | 0.40 | −0.23 | 0.85 | 1.94 |
| baseline (last rate) | 0.64 | | | 0.34 | | | |

n = 20,216 settlements in development and 10,332 in the holdout. "Active" means |rate| > 1.5 bp.

Per coin (development, lead 0):
- The 8 h coins are near-exact: BTC 0.04, ETH 0.05, SOL 0.05, XRP 0.05, XMR 0.05, NEAR 0.08 and ADA 0.08 bp MAE.
- The pooled R² is dragged down by the 4 h small caps: VVV 2.13 bp (554 of 1,451 settlements off by > 1 bp), TRUMP 1.57, ZRO 0.67 and MON 0.65.
- On those, **95–100 % of the large misses are negative forecasts that come out 2–5 bp less negative than predicted.** That is consistent with a per-symbol cap/floor or with constants that differ from the published formula on 4 h symbols. Neither is in the public archive, and `fapi` (`fundingInfo`) is unreachable from this PC.
- BNB is the exception: its realised rate never exceeded 2.2 bp, while the formula went higher 32 times.

**Hyperliquid** (tape window): the ctx `funding` field read before the hour, against the hour's `fundingHistory` rate. n ≈ 7,000 coin-hours.

| Lead | 1 min | 5 min | 15 min | 30 min | 59 min | baseline (last hour) |
|---|---|---|---|---|---|---|
| MAE bp | 0.002 | 0.007 | 0.021 | 0.039 | 0.110 | 0.081 |
| R² | 0.9999 | 0.9994 | 0.995 | 0.985 | 0.925 | |

## 3. M2: drift around Binance's settlement

All figures are signed by the predicted rate (positive = against the payer), in bp per window. The t-statistic is across settlements: equal-weight across coins inside a settlement.

**Binance basis ln(perp / index).** This is the hedge term of any cross-venue carry.

| Bucket | Period | n settlements | −60:−30 | −30:−10 | −10:−1 | −1:0 | 0:+1 | +1:+10 | +10:+30 |
|---|---|---|---|---|---|---|---|---|---|
| all | development | 1,444 | −0.77 (−9.4) | −0.73 (−9.4) | −0.23 (−3.1) | −0.06 | +0.25 (3.4) | −0.12 | −0.13 |
| all | **holdout** | 738 | **−0.47 (−5.0)** | **−0.33 (−3.5)** | **−0.31 (−3.1)** | +0.12 | −0.10 | +0.25 (2.1) | −0.05 |
| 1.5–5 bp | development | 1,214 | −0.98 (−4.7) | −1.29 (−6.1) | −0.22 | −0.34 | +0.79 (4.0) | −0.45 | −0.11 |
| 1.5–5 bp | **holdout** | 480 | **−1.71 (−5.4)** | **−1.21 (−3.3)** | **−1.57 (−3.5)** | +0.17 | +0.30 | +0.52 | +0.09 |
| > 5 bp | development | 870 | −4.03 (−7.7) | −3.30 (−5.9) | −1.31 (−1.9) | +0.14 | +2.17 (3.9) | −0.34 | −0.50 |
| > 5 bp | **holdout** | 126 | **−2.94 (−3.4)** | −0.60 | −2.42 (−1.9) | +0.29 | +1.28 (1.2) | +0.78 | −2.46 |

**Binance perp price.** Development > 5 bp, 0:+1: **+6.83 bp (t 6.0)**; holdout +2.89 (t 1.2). In the holdout no window reaches |t| ≥ 2 in any bucket, except +2.54 bp (t 2.2) at +10:+30 among pinned settlements, where the sign is uninformative.

**HL perps:**
- Around Binance's clock (tape, 1 m mids, 90 settlements): nothing above |t| 1.9.
- 15 m candles (161 settlements): nothing above |t| 1.4.

**HL's own hour** (tape window, information only, not registered as a test). When HL's predicted rate is off its floor, the 10 minutes after the hour move **+5.1 bp (t 3.0, 376 hours)** in the direction of sign(rate − floor). This is the one new lead in the study, and it is untested out of sample (section 7).

**Tradability (registered bar).**
- Development |t| ≥ 3 holds for the basis windows.
- But the effect is 0.3–4 bp a window and at most about 5 bp over the last hour. One production taker round trip on Binance is 8–12 bp (3.0 bp fee + 1–3 bp slippage, per side).
- The perp-price rebound (+6.8 bp) did not replicate.
- **Real, not tradable on its own.**

## 4. M3: settlement capture (27 variants)

**Trade:**
- Delta-neutral in coin units.
- d = sign(F̂_B · n_sched − F̂_HL · n_h).
- Enter at S − x when |predicted spread| ≥ θ × the coin's PRODUCTION four-leg cost; exit at S + y.
- All legs are taker.
- P&L = funding difference + basis terms − cost.

**Costs (four legs):**
- PRODUCTION: HL 2.55 bp (tier 3 + Silver) and Binance 3.0 bp (**UNVERIFIED**), plus slippage. That comes to 21.1 bp round trip on liquid coins and 29.1 bp on the rest.
- BASE: 31–41 bp.

### Development grid

The full table is in `funding_dev.json`.

| Variant | Captures | Sharpe | Net bp/capture | Funding bp | Basis bp |
|---|---|---|---|---|---|
| x30 y30 θ2.0 (**selected**) | 15 | 1.33 | +44.0 | +36.3 | +29.8 |
| x30 y10 θ2.0 | 15 | 1.21 | +44.4 | +36.3 | +30.2 |
| x30 y30 θ1.5 | 24 | 1.07 | +22.5 | +29.2 | +15.4 |
| x10 y30 θ2.0 | 15 | 1.03 | +38.2 | +37.2 | +23.1 |
| x60 y60 θ2.0 | 13 | −0.46 | −15.5 | +21.1 | −15.5 |
| x60 y30 θ1.0 | 76 | −0.45 | −1.8 | +16.0 | +4.5 |

**The selected variant's 15 development captures:**
- 13 were in VVV, 1 in MON and 1 in TRUMP.
- The MON capture on 2025-11-24, in MON's listing week, made +554 bp, almost all of it basis. Without it the mean is +5 bp.
- On VVV, the realised funding collected was about **0.45×** the predicted spread (the 4 h over-forecast in section 2).
- PBO (CSCV, 16 blocks, 27 series) is **0.68**.

### Holdout (opened once)

| | Value |
|---|---|
| Captures | **0** |
| Sharpe, PSR, DSR (n = 347) | — / 0 / 0 |
| C1 placebo (mid-interval) | 0 captures |
| All 27 variants, information only | one settlement entered in total (XMR 2026-08-22 08:00, by x60 y10 and y30 at θ1.0), −20.5 / −23.2 bp |

**Why.** In the holdout the largest predicted spread on any U20 settlement was **22 bp**, and the 99th percentile was 4.4 bp. Against a 21–30 bp cost, the rule could not trade.

**Economics without a threshold** (x30 y30, every settlement):

| | Development | Holdout |
|---|---|---|
| Mean gross per capture | +1.39 bp (funding +0.68, basis +0.72) | +0.76 bp (funding +0.45, basis +0.31) |
| Share of settlements whose gross beats the PRODUCTION cost | 1.8 % | 0.5 % |
| Zero-fee slippage alone (6–18 bp) | exceeds the mean gross | exceeds the mean gross |

**The terms the long window cannot see** (tape window, 1,036 holds, with d from the capture's own rule):

| Term | Mean (bp) | sd (bp) |
|---|---|---|
| HL premium (ln mid/oracle) | −0.50 | 6.4 |
| Binance index vs HL oracle | −0.10 | 12.5 |

The combined −0.6 bp is applied as a haircut line. It changes nothing.

**USDC/USDT.** Binance spot `USDCUSDT` went from 1.0002 (2025-11-01) to 1.00112 (06-30) to 1.00126 (10-31). Its range was 0.9994 to 1.00225 (2026-11-20), with a daily sd of 2.3 bp. USDT collateral worth half the capital therefore cost about −4.6 bp of total capital over development and −0.7 bp over the holdout, in USDC terms. That is small next to costs, but it is of the same order as a year of pinned-rate settlement gross. This repeats the rule in `docs/pending/hl_vs_cex_usdc_usdt_basis.md`.

## 5. M4: caps and clamps

**Clamps.** Pinned settlements (|F − I| < 0.05 bp) are the median symbol's case **46 %** of the time across the 173 overlap symbols. Binance's interest clamp is the normal state, and HL's floor (0.00125 %/h, the 8 h-equivalent of 1 bp) matches it. When both are pinned, the spread is zero.

**Caps.**
- **29 interval switches to 1 h** in 12 months: 26 in development and 3 in the holdout. HL funding was found for 24 and 3 of them.
- Follow rule: long the lower per-hour-rate venue and short the other, entering 1 min after detection. Costs are PRODUCTION fees plus squeeze slippage, 41.1 bp round trip.
- The price term comes from the Binance hourly premium index and HL's hourly premium. The index-oracle term is taken as zero; its sd on the tape window is 12.5 bp.

| Period | Hold | n | Net bp | Funding bp | Price bp | Funding leg positive | t (days) |
|---|---|---|---|---|---|---|---|
| Development | 8 h | 25 | +65.3 | −5.1 | +111.5 | 44 % | 1.6 |
| Development | 24 h | 25 | +58.2 | −12.6 | +111.9 | 36 % | 1.2 |
| **Holdout** | 8 h | 3 | **−126.3** | −11.6 | −73.5 | 67 % | −0.9 |
| **Holdout** | 24 h | 3 | **−98.4** | −15.9 | −41.4 | 33 % | −0.6 |

**Answer to the brief's question.**
- In a squeeze, the cap binds, and Binance answers by moving to 1 h settlements.
- This does **not** leave a predictable funding spread: the funding leg lost on average, and its sign held in under half the events.
- What moved in development was premium convergence, a price bet on the capped perp's discount or premium closing. It reversed in the holdout's three events.
- On U20 the cap shows only as the 4 h over-forecast (section 2). During those settlements the HL − Binance per-hour spread was −0.05 to −0.3 bp/h: negligible.

## 6. Controls, statistics and what was not done

**Controls:**
- C1 placebo, C2 random direction (200 draws) and C3 double cost were all computed.
- In the holdout C1 and C2 are empty because no capture was entered.
- In development, the mid-interval placebo on BTC, VVV and TRUMP earned +34.6 bp of basis per capture (25 captures). That is as large as the selected variant's +29.8 bp across U20, so the basis gains in M3's development numbers are not specific to the settlement.

**Statistics:** DSR used n = `REGISTRY_TRIALS` (320) + 27 and `FIRM_SR_SD` 0.91; PBO used CSCV with 16 blocks.

**Not done:**
- No live Binance `fapi` reads (unreachable from this PC), so Binance settlement times and intervals come from the archive and HL `predictedFundings`.
- Bybit funding was not used. HL `predictedFundings` gives only today's value, so it has no history.
- HL 1 m prices exist only on the 22-day tape; the long window decomposes the HL leg (see registration).
- Maker legs were not simulated, only reported as break-even. All four legs at production maker fees (0.34 / 1.0 bp) plus 1–6 bp slippage still exceed the +0.8–1.4 bp mean gross.

## 7. What to build next (Lane A, paper only; each needs its own registration)

1. **Settlement forecaster as a shared helper for the carry book** (`fund/carry-forward-book`).
   - A pure function: Binance F̂(S, lead) from the premium stream, and HL from ctx.
   - It is accurate to about 0.1 bp at T − 1 min on 8 h coins. It fails closed on 4 h small caps, where the forecast over-states negative rates.
   - Use: sizing and entry and exit decisions in the existing carry sleeve, not a new sleeve.
2. **Basis-compression timing note for any short-the-payer Binance leg.**
   - The perp's basis moves 0.3–3 bp toward the payer's side over the hour before settlement, so a carry book should open a receive-funding Binance leg before that hour, not inside it.
   - It should close one after the settlement, once the compression is in.
   - This is cost avoidance on existing flow. Register it as an execution study on the carry book's own rebalances.
3. **HL own-hour drift** (+5.1 bp, t 3.0 over 10 min after the hour when HL's rate is off its floor). It was seen only on the 22-day tape and never tested. Register it as a fresh hypothesis with the recorder's forward days as the holdout.
