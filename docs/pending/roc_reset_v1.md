# `roc_reset_v1`: the 50-day rate-of-change reset inside a rising 200-day trend (two books, two trials)

**Registered 2026-11-29, before any real-data run.** Source: APEX master strategy file v3 (2026-11-28), section 1 ("V1: the rate-of-change
reset"), operating stance and section 6 (shared verification standard); `docs/GROUND_TRUTH.md` sections 0, 5 and 6. Module
`apex/roc_reset.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`), tests `tests/test_roc_reset_and_breakers.py`.
Agents do not edit `docs/HL_EDGE.md` or `apex/trials.py`: the main agent merges this draft and raises the count.

No return of this rule has been computed on any data when this file is written. Every constant below is fixed here; the code reads them
from `apex/roc_reset.py`, and a constant that differs from this file is a bug in the code, not a choice.

## What it tests

Whether buying an instrument whose 50-day rate of change has reset close to zero after being well above it, while price is above a
rising 200-day average, earns more than holding the same instrument for the same time on random dates, net of costs and funding.

The clip's mechanism: in an established uptrend a 50-day consolidation lets momentum decay to zero without breaking the trend; the entry
buys the pause at a lower price than the breakout. The counterparties are short-horizon profit takers after the run and mean-reversion
traders fading the earlier strength.

## What APEX already knows (prior knowledge, stated so it is not mistaken for a result)

- **Cluster 80 `index_dip`** (RSI(2) dip above the 200-day, held at most 10 days) failed: Sharpe 0.04. Same family (buy weakness above the
  200-day), different and slower entry. Its long-side bar and spell-matched control are used here.
- **Cluster 59 `majors_trend`** failed; **`ma50_trend`** (HL_EDGE 93, cluster 264) is forward-only for that reason; **`bayes_band`**
  (cluster 231) is the trend book in the stack. A copy of a trend book APEX already holds adds nothing: correlation with both is reported.
- The ETF stand-in dates (development 2007..2018, holdout 2019..2026-09) are the dates clusters 79/80 and 181 used. **Declared:** those
  ETF closes have been read by other long-only rules (index_dip, tom, cot_pressure); no ROC-reset return has been computed on them.

## The rule (one rule, two books, every number a constant)

Bars are daily. Crypto: UTC days, Binance USD-M daily klines. ETFs: exchange sessions. `t` is a bar; a value at `t` uses bars up to and
including `t`'s close.

- `ROC50[t] = close[t] / close[t-50] - 1`
- `ROC_PEAK[t] = max(ROC50[t-59..t])` (60 bars, all 60 present)
- `MA200[t] = mean(close[t-199..t])` (all 200 present); `MA200_SLOPE[t] = MA200[t] / MA200[t-20] - 1`
- `ATR20[t]` = simple mean of the true range over bars `t-19..t`, true range `max(high - low, |high - close[t-1]|, |low - close[t-1]|)`

**Volatility units (one rule, per-instrument thresholds, no per-coin tuning).** `SIGMA_ROC[t]` = standard deviation (ddof 1) of the
instrument's own `ROC50` over its trailing one year, bars `t-Y+1..t` with `Y = 365` (crypto) or `252` (ETF), at least `Y/2` values
(183 / 126). Strictly past and present data only. The scale is `k[t] = SIGMA_ROC[t] / SIGMA_REF` with
`SIGMA_REF = 0.16 * sqrt(50/252) = 0.071270`: the 50-session return sd of an equity index at the textbook long-run 16 % annual
volatility, the market the clip's percentage bands were written for. Fixed literal, not fitted to any data. Every ROC threshold is
multiplied by `k`: `PEAK = PEAK_MIN * k[t]`, `BAND = RESET_BAND * k[t]`, `STOP = STOP_ROC * k[t_entry]` (the stop is fixed at entry).

**Entry (long only), decided at the close of `t`, all true:** no open position in the instrument; the instrument is eligible (below);
`close > MA200`; `MA200_SLOPE > 0`; `ROC_PEAK >= PEAK`; `|ROC50| <= BAND`; every input above finite and `SIGMA_ROC > 0`.

**Exit, decided at the close of `s > t`, at the first of:**
1. `close[s] < MA200[s]`;
2. `ROC50[s] <= -STOP`;
3. `s - t >= MAX_HOLD = 63` bars (the "three months");
4. if `TRAIL_ATR` is set: `close[s] < max(close[t+1..s]) - TRAIL_ATR * ATR20[s]`;
5. no bar at `s` (data stops, a delisting or a gap): the position is closed at the last close it had, paying the exit cost.

A new entry in the same instrument can be decided from the close after the exit decision onward.

**Fill.** Decision at the close, fill at the **next bar's open** (crypto: the next UTC day's 00:00 open from
`data/universe_ohlcv`; ETFs: the next session's open from `data/etf_live`). Accounting is exact: on bar `t` the weight held overnight
(`w` decided at `t-2`) earns `open[t]/close[t-1] - 1` and the weight filled at the open (`w` decided at `t-1`) earns
`(open[t]/close[t-1]) * (close[t]/open[t] - 1)`; a constant weight therefore earns exactly `close[t]/close[t-1] - 1`. A missing open is
taken as the previous close.

**Grid, fixed:** `PEAK_MIN in {0.10, 0.20}`, `RESET_BAND in {0.02, 0.05}`, `TRAIL_ATR in {3, none}`, `STOP_ROC = 0.10`, `MAX_HOLD = 63`.
Eight cells. **The judged book is the equal-weight blend of all eight cells** (each cell a complete book on 1/8 of capital). No cell is
selected after the run; per-cell results are reported, with PBO by CSCV (16 blocks) across the eight cells as information. A cell that
passes inside a failed blend is not a pass.

## Sizing (inverse volatility, book vol-targeted to 10 %, per-instrument cap)

At each decision close `d`, for the set `S` of instruments each cell will hold over the next bar: `Sigma` = sample covariance (ddof 1)
of daily close-to-close simple returns over the 90 bars ending at `d` (a missing return counts as 0); `sigma_i = sqrt(Sigma_ii)`;
`u_i = 1 / sigma_i`; scale `c = (0.10 / sqrt(A)) / sqrt(u' Sigma u)` with `A = 365` (crypto) or `252` (ETF); `w_i = min(CAP, c * u_i)`
with `CAP = 0.50` of the cell's capital; if `sum(w) > GROSS_MAX = 2.0` every weight is scaled by `GROSS_MAX / sum(w)`. Weights are
re-set at every open; the turnover `|w_new - w_old|` pays the cost. An instrument whose `sigma_i` is zero or not finite cannot be entered.
Capping is not re-levered: a capped book runs below 10 %.

## Universes (each its own trial)

1. **Crypto:** every Binance USD-M perp in `data/universe` (900 files on the PC, delisted included; `apex/hl_multi.py`'s source and
   dates). Eligible for entry on day `t` when `broad.eligible(P, Q, 100)` ranks it in the top 100 by trailing 30-day median quote
   volume with at least 60 days of history (`apex/broad.py`; the 100 is the largest rank broad's slippage table names). Eligibility gates
   entries only; an open position exits by the exit rules. **Development 2022-03-01..2024-12-31, holdout 2025-01-01..2026-09-30.**
   `data/universe` starts 2022-01-01, so the first possible entry is about 2022-08 (200 bars for MA200, 20 more for its slope, 50 + 183
   for `SIGMA_ROC`): stated now, not a reason to move dates.
2. **HL xyz stand-ins (ETFs):** the ten of cluster 181's eleven ETF stand-ins that have an HL xyz twin: SPY (SP500), QQQ (XYZ100),
   EWJ (EWJ), GLD (GOLD), SLV (SILVER), CPER (COPPER), USO (CL), UNG (NATGAS), FXE (EUR), FXY (JPY); TLT has no xyz twin and is left out.
   Closes from `data/etf_live/<NAME>_D1.csv` (`apex/hl_more.ETF_ROOT`). Every instrument is eligible while it has a bar.
   **Development 2007-01-03..2018-12-31, holdout 2019-01-01..2026-09-30** (clusters 79/80's dates).
3. **MT5 (IC Markets) indices, metals and FX majors:** not run in this PR. The terminal's daily history is not under `data/` in a form
   this module reads (MT5 is read-only on this PC, demo trading only per the 2026-11-28 owner decision). It stays registered as its own
   later trial; unblock: export the demo terminal's D1 history for the instruments to `data/mt5_d1/<SYMBOL>.csv` with time, open, high,
   low, close, and the broker's swap rates.

## Costs and funding

- **Crypto:** per unit of turnover, 4.5 bp taker (`hl_edge.PERP_TAKER_BP`) plus `hl_multi._net`'s volume-rank slippage: rank 1-20 2 bp,
  21-50 5 bp, otherwise 10 bp (`broad.eligible(P, Q, 10000)`'s rank on the decision day; no rank pays 10 bp). Funding as paid: the day's
  Binance sum in `data/universe` on the weight held through that day (a long pays a positive rate), as `hl_multi`.
- **ETFs:** 10 bp a side (`hl_more.ETF_SIDE_BP`: the xyz standard taker 9 bp plus 1 bp slippage) and 10 % a year of financing on long
  notional held, pro-rated by calendar days between sessions (`hl_more.ETF_FUNDING`, cluster 80's charge, which also covers the dividends
  in the ETF closes that a perp does not pay).
- **Double cost:** crypto doubles fees and slippage (funding as paid); ETFs double the side cost and the financing (cluster 80's rule).
- **One day late:** every decision moved one bar later (the weight decided at `t` is filled at the open of `t+2`).

## The control (the long-side bar)

**Spell-matched random dates** (cluster 80's long-side control, `hl_more.random_spells`' idea, at trade level): for every cell and every
round trip it entered in the period (instrument `i`, entry decision `t`, length `L` bars to its exit decision), the same instrument
held for `L` bars from a random decision bar `t'` drawn uniformly among the period's bars at which `i` is eligible and has a close on
every bar `t'..t'+L+1`. Same sizing, costs and funding. Spells may overlap (they merge). 100 draws, seed 20261129, each cell's draw from
`(seed, draw, cell)`. The control statistic is the blend's Sharpe per draw over the same days as the rule's record (below).

## The bar

**Development (each book on its own):**
1. blend Sharpe (daily net, annualised `sqrt(365)` crypto, `sqrt(252)` ETF) **> 0.75**;
2. Sharpe **> 0 one day late** and **> 0 at double cost**;
3. Sharpe **above the control's mean + 2 sd**;
4. maximum drawdown of the blend's compounded daily record **< 25 %**;
5. **at least 100 trades**: the median over the eight cells of round trips entered in the period.

The record runs from the first day in the period on which any cell holds a position to the period's end.

**Holdout, opened once, only for a book that passed development:** Sharpe **> 0.5**, one day late **> 0**, double cost **> 0**. Opened
through `apex/validation/holdout.open_once` (`reports/roc_reset_holdouts_opened.txt`, the name `roc_reset_crypto` or `roc_reset_etf`),
recorded before the holdout is read; a second opening is refused. If development fails, the holdout is not read, not counted and not
recorded as opened.

Also reported, not gated: PSR, DSR at `apex.trials.REGISTRY_TRIALS` read at run time with the firm's cross-trial Sharpe sd 0.91
(`hl_edge.FIRM_SR_SD`), the block-bootstrap 95th-percentile drawdown, annual return and volatility, Sharpe by year, the average number
of positions, per-cell figures and PBO.

**Correlation (crypto, development, daily net):** with an `ma50_trend` replay (the 20 estate lab coins' Binance daily closes, 1/20 a
coin, long while the close is above its 50-day average, 4.5 bp a switch, Binance funding while long; `apex/fund/ma_trend.signal`) and a
`bayes_band` replay (`bayes_v2.positions(..., "band_vt", n, "4h")` for n in 30/60/120 on `data/lab` hourly bars of the lab coins present,
`bayes_v2.continuous_daily` with `bayes_v2.funding`, fixed slots). Reported only; a correlation above 0.7 with either is called a copy.

## Causality proof (GROUND_TRUTH 6.5)

`prefix_sha256`: a SHA-256 over the decision frames (entries, exits, weights per cell) through a cut date. On the real crypto panel the
run permutes every input after the cut (closes, opens, highs, lows, volumes, funding, each column's future rows shuffled) and recomputes:
the hashes through the cut must be identical, or the run refuses. Unit tests check the same on synthetic panels, and that a permuted
future does change the frames after the cut.

## If development fails

The verdict is recorded, the holdout stays locked, and no grid value, band, stop, hold, universe or date is changed. The couplings of
section 1 are registered next, each as its own trial and only after this solo verdict:
- **ROC-reset x carry** (trend gate for the carry: carry longs only in coins in the "uptrend consolidating" state);
- **ROC-reset x weekend fade** (fade only weekend moves against the ROC-reset trend);
- **ROC-reset x wallet_book** (entries only when vetted large wallets net-lean long);
- **ROC-reset x BTC-MA200 regime switch** (`apex/regime_gate.py`: trade only while BTC is above a rising MA200).

## What a pass would and would not justify

A holdout pass earns a forward paper sleeve, then the owner's decision. Nothing here sends an order or changes a live book.

## Weak points known now

- Long only: drift is the main thing it can earn by chance; the spell-matched control is there for that.
- Crypto development is short after warm-up (about 2022-08..2024-12) and opens in a bear market; trades cluster in alt-season months.
- Vol-unit thresholds for crypto are wide (a coin at 80 % vol has `k` near 5: a 10 % peak becomes ~50 %); that is the rule's intent.
- Daily vol targeting re-sizes positions every bar; the turnover is charged, but the covariance is noisy with few positions.
- The ETF list is today's, so it holds survivors; the stand-ins' dividends are covered only roughly by the 10 % financing.

## Trials

Two trials (crypto book, ETF book). `REGISTRY_TRIALS` is 320 at this writing; the main agent raises it when merged.

## Data on the PC

`data/universe/*.parquet` (close, qvol, funding; 2022-01-01..2026-09-30), `data/universe_ohlcv/*.parquet` (open, high, low, close),
`data/etf_live/*_D1.csv` (2007-01-03..2026-11-27), `data/lab/{test,build}` and `data/funding*` for the bayes_band replay.

## Build notes (2026-11-29, written with the code, before any real-data run; clarifications and tightenings only)

- **Exit, fail closed (tightening).** An exit input that is not finite on a bar that has a close (MA200, ROC50, and ATR20 in a trailing
  cell) exits the position (`not_finite`), so a position is never held blind.
- **Entry (tightening).** An entry also needs the sizing volatility (the 90-bar sd of returns) above zero and, in a trailing cell, a
  finite ATR20, so every exit can be evaluated from the first bar.
- **Control spells inside the period (clarification).** A random spell's last held row is at most the period's last row, so a spell is
  never cut short at the edge; a spell with no valid start is left out. Spells are the round trips holding inside the period, clipped to it.
- **Fill (clarification, as written above).** The weight filled at the open of `t` earns `(open/close[t-1]) * (close/open - 1)`; a
  constant weight earns exactly `close/close[t-1] - 1`. The open is taken as the previous close where missing.
- **What each period reads (clarification).** Development runs on the panel cut at development's last day: nothing later exists. The
  holdout runs on the panel through the holdout's last day with development as warm-up; positions carried in from development count in the
  holdout record, and the holdout's control uses the round trips holding inside the holdout.
- **Causality proof on real data (clarification).** Run on the development panel with the cut at the middle of development, before any
  figure is scored; the run refuses if the hashes differ.
- **Reported only.** The block-bootstrap 95th-percentile drawdown is of the blend's daily record at its own size.

## Results

Appended after the run, below this line, with the time of the run. Nothing above this line is edited after the run.

### First development read, 2026-11-29 12:05 UTC (code 476ad4e6): crypto PASSES; the ETF figure is a data bug, not a result

- **Crypto** (`data/universe`, 900 files; record 2022-09-07..2024-12-31, 847 days): blend Sharpe **1.059**, one day late **1.037**,
  double cost **0.995**; spell-matched control mean **0.817**, sd **0.086** (mean + 2 sd 0.989, p95 0.935); max drawdown **10.99 %**;
  trades (median cell) **285** (cells 164..542). Passes every development condition. Causality proof (cut 2023-08-01): prefix hashes equal.
- **ETF** (record 2007-11-15..2018-12-31): blend Sharpe 0.30, "annual return" 2,371x, seven cells at an identical 0.30. **Invalid**:
  `data/etf_live/GLD_D1.csv` row 2010-04-15 carries the day's volume (10,952,100) in its close column (high 113.71), a +9.7 million % bar,
  and CPER has 329 zero-volume stale prints (2014-12-04 at 13.05 between trades near 19.5; 2015-02-02 at 11.90 between ~17.3). No verdict
  is drawn from this read. Saved as `reports/roc_reset_first_read_2026-11-29.json` on the PC.

**Amendment 2026-11-29 (after this read, before any holdout): bar hygiene, one rule for both books** (`roc_reset.clean_bars`). A bar
whose close or open lies more than 0.5 % outside its own [low, high], or whose traded volume is zero (crypto: Binance quote volume in
`data/universe`), is no bar: every field NaN, so the rule treats it as missing (no entry; a held position exits at its last close). No
rule constant, grid value, cost, control or date changes. Measured before re-running: crypto development has 0 corrupted rows and
10,729 zero-volume coin-days (halted or delisted coins: BTCST, FTT, CVC, BTS, ...); the ETFs have 1 corrupted row (GLD 2010-04-15)
and 329 zero-volume bars (all CPER). Both books are re-run on development under the amendment; the crypto holdout is opened only if the
crypto book still passes, and both reads are reported.

### Development re-run under the amendment, 2026-11-29 12:11 UTC (code cfbc575f)

Bar hygiene removed 0 corrupted and 56,251 zero-volume crypto coin-days (whole file span), and 1 corrupted (GLD 2010-04-15) and 329
zero-volume (CPER) ETF bars. Causality proof (prefix_sha256, every input after the cut permuted): equal on both books (cuts 2023-08-01 and
2012-12-31).

| development | crypto 2022-03-01..2024-12-31 | ETF 2007-01-03..2018-12-31 |
|---|---|---|
| record | 2022-09-07..2024-12-31 (847 days) | 2007-11-15..2018-12-31 (2,800 sessions) |
| blend Sharpe (bar > 0.75) | **1.059** | **-0.202** |
| one day late (> 0) | 1.037 | -0.238 |
| double cost (> 0) | 0.995 | -1.058 |
| control mean / sd (Sharpe > mean + 2 sd) | 0.822 / 0.087 (bar 0.996) | -0.585 / 0.124 (bar -0.337) |
| max drawdown (< 25 %) | 10.99 % | 20.98 % |
| trades, median cell (>= 100) | 285 (164..542) | 103 (41..266) |
| annual return / vol | 9.58 % / 9.04 % | -1.25 % / 6.18 % |
| gross / cost / funding a year (mean cell) | 10.99 % / 0.58 % / 0.83 % | 4.06 % / 0.95 % / 4.35 % |
| Sharpe by year | 2022 -2.08, 2023 2.23, 2024 0.68 | negative in 8 of 12 years |
| PSR / DSR (320 trials) | 0.948 / 0.007 | 0.25 / 0.00 |
| block-bootstrap 95 % drawdown | 17.3 % | 43.5 % |
| PBO by CSCV over the 8 cells (information) | 0.72 | 0.07 |
| correlation with ma50_trend / bayes_band replays | **0.699** / 0.046 (copy threshold 0.7) | not computed (crypto books) |
| **verdict** | **PASSES development** | **FAILS** (holdout stays locked) |

Crypto cells, development Sharpe: peak 0.10 x band 0.02: 0.47 (trail 3) / 0.86 (none); 0.10 x 0.05: 1.07 / 1.07; 0.20 x 0.02: 1.16 / 1.17;
0.20 x 0.05: 1.04 / 0.92. ETF cells: -0.27 / -0.33, -0.33 / -0.43, 0.24 / 0.17, -0.00 / -0.05. The ETF book loses to its own 10 %/yr
financing charge (4.35 %/yr against 4.06 %/yr gross); it does beat its control (-0.585), which pays the same charge.

### Crypto holdout, opened once 2026-11-29 12:15:11 UTC (open_once, `reports/roc_reset_holdouts_opened.txt`, commit cfbc575f, code hash `9cbd503f...7088f8e`): **FAILS**

| holdout 2025-01-01..2026-09-30 (638 days) | value | bar |
|---|---|---|
| blend Sharpe | **-0.401** | > 0.5: fails |
| one day late | -0.599 | > 0: fails |
| double cost | -0.477 | > 0: fails |
| spell-matched control mean / sd | -0.005 / 0.174 | (reported) the rule is below its control |
| annual return / vol, total | -3.40 % / 8.48 %, -6.36 % | |
| max drawdown / bootstrap 95 % | 16.76 % / 24.5 % | |
| gross / cost / funding a year (mean cell) | -4.14 % / 0.65 % / -1.39 % (longs were paid funding) | |
| Sharpe by year | 2025 -1.48, 2026 (to 09-30) 0.94 | |
| trades, median cell | 158 (88..317) | |
| PSR / DSR (320 trials) | 0.30 / 0.00 | |
| PBO by CSCV (information) | 0.86 | |

All eight cells lose on the holdout (Sharpe -0.15 to -0.67). **Verdict: `roc_reset_crypto` FAILS ITS HOLDOUT; `roc_reset_etf` FAILS
development.** The development pass looks like the 2023 alt-season trend beta, not a reset effect: the blend's correlation with an
`ma50_trend` replay was 0.70, its Sharpe sat only 0.06 above the control's mean + 2 sd, and PBO across the cells was 0.72. Nothing earns
paper. No grid value, band, stop, hold, universe or date is changed and re-run.

**Registered next (section 1's couplings, each its own trial, forward or fresh data only, not run here):** ROC-reset x carry (trend gate
for the carry's longs); ROC-reset x weekend fade (fade only against the ROC-reset trend); ROC-reset x wallet_book (entries only when
vetted large wallets lean long); ROC-reset x BTC-MA200 regime switch (`apex/regime_gate.py`). Stated so no one registers the regime
switch on a false premise: BTC closed above a rising 200-day average on 75 % of 2023's days, 74 % of 2024's, **73 % of 2025's** (the rule's
-1.48 year) and 10 % of 2026's to 09-30 (its +0.94 stretch), so a BTC-MA200 gate would not have removed 2025's loss on these dates. The
carry and wallet couplings ask a different question (a second, non-price reason to be long) and are the stronger candidates. MT5
(universe 3) stays unrun until its D1 history is exported.

Reports on the PC: `reports/roc_reset_first_read_2026-11-29.json`, `reports/roc_reset_dev_rerun_2026-11-29.json` (both books'
development under the amendment), `reports/roc_reset_crypto_holdout_2026-11-29.json` (crypto development + holdout).
