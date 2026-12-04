# Pre-registration: `s3_session_selection` (S3 "trade only the sessions that carry the drift", selection-honest)

- **Status:** written and committed **before any real-data run of this study** (Wave 61 A6, Pure Lane A). Draft for the main agent: not in
  `docs/HL_EDGE.md`, `apex/trials.py` unchanged (`REGISTRY_TRIALS = 320`). Proposed on merge: **one cluster, three trials** (books `basket`,
  `BTC`, `ETH`).
- **Code:** `apex/sessions/s3_selection.py` (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`). **Tests:** `tests/test_s3_session_selection.py`.
- **Source:** `docs/APEX_MASTER_STRATEGY.md` section 13 S3 ("decompose ... by session; trade only the sessions that carry the drift") and
  section 14C Top-10 #7 (maker-only re-runs). The session definitions are `docs/pending/session_desk_s1_s3.md` section 1.1, unchanged.

## Why this registration exists (the gap it closes)

`apex/sessions/session_desk.run_s3_crypto_decomposition` scores each of the 11 registered sessions on the **whole sample**, with fills
certain at the bar open (a fee-only model) and no rule for which session to trade. S3's instruction, "trade only the sessions that carry
the drift", is a **selection among 22 candidates** (11 sessions, long or short). Picking the best of 22 on the same data it is judged on is
the textbook overfit. Nothing in the repo measured S3 with a selection-honest protocol (no PBO, no purged walk-forward), and none of it used
a fill model that can miss (Wave 40-G showed the fee-only bound flatters hourly session books by 0.2-1.0 Sharpe through adverse selection).

## Data, and what has been seen before

- Binance USD-M hourly bars: `data/lab/test` (14 coins, 2020-01..2023-12) and `data/lab/build` (31 coins, 2024-01..2025-12), joined per coin.
  Binance funding as paid from `data/funding_early` + `data/funding` (`lead_lag_maker_study.load_funding`), on `hour_season.bar_funding`'s
  convention (the settlement at a bar's end is paid by whoever holds that bar).
- `data/lab/y2026` is **not read** (cluster 241 and 243 already opened it); the module refuses the name.
- **Seen before, declared:** cluster 241 (`hour_season`) learned per-hour t-stats on `build` and was judged on `test`; cluster 243 read both;
  PR #286 may have run `run_s3_crypto_decomposition` on 2020-2026 BTC/ETH hourly. So **no window here is a clean holdout**. This study is a
  development measurement. **A pass earns only a forward paper record**, from the day it is switched on, never capital.

## The rule (fixed; no grid beyond the 22 registered candidates)

- **Books:** `basket` (equal weight 1/N over the coins present at each bar), `BTC`, `ETH`.
- **Candidates:** the 11 sessions of `session_desk.build_crypto_session_masks` on 1-hour bars (`asia_00_08_utc`, `europe_08_13_utc`,
  `us_13_21_utc`, `late_us_21_24_utc`, `hour_season_21_22_utc`, `us_cash_open_window`, `us_cash_close_window`, `funding_pre_settle_utc`,
  `funding_post_settle_utc`, `weekend_utc`, `weekday_utc`) times sign `{+1 long, -1 short}` = **22 candidate schedules**. A bar labelled by
  its open time `t` is held when its session mask is true at `t`. The mask is a function of the bar's own timestamp only.
- **Execution (no mid fills):** `apex.sweep_14c_closure_engine.maker_kernel` with `fill="bar_queue"`: post-only orders at the bar open
  `O(1 -/+ s)`, `s = 1 bp` half-spread, filled only on a strict trade-through (`L < level` for a buy, `H > level` for a sell) at the level;
  an unfilled entry is cancelled for the bar; an unfilled exit is a **forced taker exit at the bar close at 4.5 bp**. Maker fee `1.5 bp` a side
  (HL base tier, `docs/GROUND_TRUTH.md` section 1.1). Funding as paid. Daily P&L summed over every calendar day (zeros included), Sharpe
  `x sqrt(365)`.
- **Stresses:** double cost (maker 3.0 bp, taker 9.0 bp, half-spread unchanged); one bar late (every schedule shifted one bar later);
  taker-only (4.5 bp, certain fills) reported for information.
- **Selection metric:** annualised daily Sharpe of the net maker-queue P&L of the training window.

## Selection-honest evaluation

1. **Purged walk-forward (the judged number).** Expanding window. Refit dates `2022-01-01`, `2023-01-01`, `2024-01-01`, `2025-01-01`. At each
   refit `R`, the training window is every bar from the start up to `R - 2 days` (a **2-day embargo**: the longest held session, the weekend,
   spans 48 h, so no training label overlaps the traded year). The candidate with the best training Sharpe is traded for the year
   `[R, next R)`; if the best training Sharpe is `<= 0` the book is flat that year. The out-of-sample record is the concatenation
   `2022-01-01..2025-12-31` (4 years). The stresses apply the same yearly picks (the pick is not re-made under stress).
2. **CSCV PBO.** `apex.validation.overfit.pbo_cscv` on the `T x 22` matrix of daily net maker-queue returns over `2020-01-01..2025-12-31`,
   `S = 16` blocks.
3. **Random-pick control.** 200 draws (seed `61_300`); each draw picks one of the 22 candidates uniformly at random at each refit and trades it
   for the year, through the same kernel. The walk-forward Sharpe must beat the control's 95th percentile.
4. **Causality proof (`prefix_sha256`).** The SHA-256 of the walk-forward position schedule for every bar before a cut (`2023-07-01`) must be
   bit-for-bit unchanged after the future (bars and funding from the cut on) is re-scaled by a random walk; the shuffle must change the
   future's schedule (so equality is not vacuous). **Negative control:** a perfect-foresight selector that picks each year's candidate by that
   same year's Sharpe must change the prefix hash under the same perturbation, or the proof is reported as not discriminating.

## Pass bar (per book; every clause must hold)

| # | Clause | Bar |
|---|---|---|
| 1 | Walk-forward OOS Sharpe, maker queue | `>= 0.75` |
| 2 | Walk-forward OOS Sharpe, double cost | `> 0` |
| 3 | Walk-forward OOS Sharpe, one bar late | `> 0` |
| 4 | Beats the random-pick control | `> p95` of 200 draws |
| 5 | CSCV PBO | `< 0.5` |
| 6 | Max drawdown of the OOS record | `< 25 %` |
| 7 | Active days in the OOS record | `>= 100` |
| 8 | Causality proof | prefix equal under the shuffle, the shuffle touched the future, and the negative control detected |

DSR (firm `REGISTRY_TRIALS` from `apex.trials`, `FIRM_SR_SD = 0.91`) and PSR are reported, not gated (as in the session desk registration).
A gross edge (`t > 2` before cost) that turns non-positive net is reported as `REAL_BUT_UNTRADEABLE`.

**A FAIL closes S3 session selection on Binance hourly at the HL base maker tier** (the remaining routes are a cheaper fee tier, which is not
verified in the repo, or a different clock: S1 on HL xyz). No threshold, session list, refit date or fill parameter is changed after a result.

## Result, 2026-12-04 (appended after the run; nothing above was changed)

`s3_session_selection` **FAILS on all three books**; the full table and reading are in `docs/pending/W61_RESEARCH_GAP_AUDIT.md` section 4
(report: the PC's `reports/s3_session_selection.json`, sha256 `e9c2dafd6772ae443b0296f78f39ed0aba74040266dc48d5f3584e9e4f38db3f`).
Walk-forward maker-queue Sharpe: basket +0.08, BTC +0.58, ETH -0.08 (bar 0.75); max drawdown 47-79 % (bar 25 %); PBO 0.05-0.13; causality
proof passes and its negative control is caught. From 2023 every book picks `weekday_utc_long`, which is long market beta, not a session.
Per the registration, S3 session selection on Binance hourly at the HL base maker tier is closed.
