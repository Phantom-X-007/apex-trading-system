# Pending trial: funding-settlement mechanics, Hyperliquid vs Binance (Study 1)

A proposal for the main agent to merge into `docs/HL_EDGE.md` and to raise `apex/trials.py`. Agents never edit those files. Research and paper only: no keys, no orders, read-only public data.

## Cluster `ineff-funding-2026-11-26`

**Registered 2026-11-26, before any of this data was downloaded or read.** Only the archive layout, the API reachability and the universe's archive availability were checked. The D report (`docs/research/mev/D_core_neutral_strategies.md`) already measured persistent HL–Binance funding carry over 7 days, and E measured price dislocations. This study is about the settlement clock itself, so it does not redo either of them.

## Hypotheses

- **H1 (predictability).** A Binance settlement is predictable before it happens from the premium index, because the published formula is a weighted average of the premium over the interval plus a clamp. A Hyperliquid hourly settlement is predictable from the venue's own predicted rate (ctx `funding`).
- **H2 (settlement drift).** Funding payers close before a Binance settlement and reopen after it. So, signed by the predicted rate, the perp drifts against the payer into the settlement and back after it, on Binance and on HL.
- **H3 (settlement capture).** A delta-neutral HL vs Binance position held only across a Binance settlement collects the advance-known Binance rate. It pays at most two HL hourly settlements. Net of four legs of costs, basis drift and the USDC/USDT basis, it earns money.
- **H4 (caps and clamps).** When Binance's funding cap or floor binds in a squeeze, Binance shortens the interval to 1 h. Funding then no longer closes the premium, and the HL–Binance funding spread that follows is predictable in sign.

## Data (all public, read-only)

| Source | What | Window |
|---|---|---|
| `data.binance.vision` USD-M monthly | `fundingRate` (`calc_time`, `funding_interval_hours`, `last_funding_rate`) | 2025-11 → 2026-10 |
| same, monthly 1m | `premiumIndexKlines`, `markPriceKlines`, `indexPriceKlines`, `klines` (perp trades) | 2025-11 → 2026-10 |
| same, daily 1m | the same four kline types | 2026-11-01 → 2026-11-25 (tape-window check only) |
| HL `info` | `fundingHistory` (hourly rate and premium) | 2025-11-01 → 2026-11-25 |
| HL `info` | `candleSnapshot` 15m (about 52 days back, the venue's 5,000-bar limit) | to 2026-11-25 |
| HL recorded tape (`data/hl/tape`, GROUND_TRUTH 3) | `ctx` every 60 s (mark, oracle, mid, predicted `funding`, premium, OI) and `bbo` | 2026-11-05 → 2026-11-25, recorded hours only |
| Binance spot daily klines | `USDCUSDT` 1d | 2025-11 → 2026-11 |

**Universe U20, fixed now.** The top 20 HL perps by 24 h notional on the 2026-11-26 06:30 UTC `metaAndAssetCtxs` snapshot. A coin counts only if a Binance USDT-M perp has a `fundingRate` archive for both 2025-11 and 2026-10 (the `k` prefix maps to `1000`). The result: BTC, ETH, HYPE, ZEC, SOL, VVV, NEAR, XRP, XMR, PUMP, ENA, AAVE, kPEPE (1000PEPEUSDT), MON, ADA, ZRO, BIGTIME, BNB, TRUMP and LINK. LIT, PONS, GRAM, PURR, CASHCAT, MEGA and CHIP were dropped for missing archives. A list taken today is survivorship-biased toward coins that are active now, and the report says so.

**Universe U_ovl (H4 only):** every HL perp with a Binance USDT-M `fundingRate` archive in the window. It uses funding and hourly premium only.

**Clocks.** Exchange time only. A Binance settlement is the `calc_time` floored to the minute; HL's is the `fundingHistory` `time` floored to the hour (the payment stamped T covers the hour ending at T). A 1m kline is labelled by its open and usable at open + 1 min. The receipt and PC clocks are never used.

## Split

- Development: 2025-11-01 → 2026-06-30.
- Holdout: 2026-07-01 → 2026-10-31, opened once, recorded in `reports/inefficiency_holdouts_opened.txt` before it is read.
- The tape window (2026-11-05 → 11-25) lies after both. It is a check that decides nothing.

## Method

### M1: predictability (descriptive; no strategy)

- **Binance.** `F̂(S, x) = P̄ + clamp(I − P̄, −c, +c)`. P̄ is the linearly weighted mean (weights 1..n) of the 1m premium-index closes in (S − h, S], with h the symbol's interval. It uses only minutes whose close is ≤ S − x − 1 min; the rest of the window is filled with the last value. Lead x ∈ {0, 5, 15, 60} min, plus h/2.
- **Two constant sets**, from the published formula, with no fitting:
  - A: I = 1e-4 · h/8, c = 5e-4.
  - B: I = 1e-4 · h/8, c = 5e-4 · h/8.
- The set with the lower development MAE is used from then on.
- **Reported:** MAE and RMSE in bp, R², sign hit rate, and the share within 0.1 bp. Results are split into "pinned" (|F| ≤ 1.5 bp) and "active" settlements. The baseline is the last settlement's rate.
- **HL.** The last ctx `funding` at or before S − x, against the `fundingHistory` rate at S, with x ∈ {1, 5, 15, 30, 59} min. The baseline is the previous hour's rate. Tape window only.

### M2: settlement drift

Log returns of the Binance perp (1m kline close) and of the Binance basis ln(perp/index) over these windows around each Binance settlement S:

- Before: [S−60, S−30], [S−30, S−10], [S−10, S−1], [S−1, S].
- After: [S, S+1], [S+1, S+10], [S+10, S+30], [S+30, S+60].

Each return is signed by sign(F̂(S, 5 min)) and bucketed by |F̂|: ≤ 1.5 bp, 1.5–5 bp, > 5 bp. The statistic is the equal-weight cross-coin mean per settlement, with a t-statistic across settlements, which handles cross-coin correlation.

HL perps are measured on the tape window at 1m from the `bbo` mid, and on the 15m candles for [S−15, S] and [S, S+15]. HL's own hourly boundary is also measured on the tape, signed by the ctx predicted rate.

**Tradability bar:** in development |t| ≥ 3 and |mean| > one taker round trip at production cost (below); in the holdout the same sign at |t| ≥ 2. Otherwise the drift is reported as "real, not tradable" or "absent".

### M3: settlement capture (the strategy; 27 variants)

**Trade.** At S − x, if the Binance predicted rate F̂_B(S, x) clears the threshold, open a delta-neutral position in coin units. Go short the leg that is paid, so you receive F_B, and long the other venue. Direction d = sign(F̂_B − F̂_HL · n_HL), where F̂_HL is the last settled HL hourly rate at or before entry and n_HL is the number of HL settlements in (S − x, S + y]. Close at S + y.

**P&L per unit notional.** d · (F_B(S) − Σ F_HL over (entry, exit]) − d · [Δ ln(B/I_B) − Δ ln(H/O_HL) + Δ ln(I_B/O_HL)] − costs.

- Over the full window, the Binance basis term Δ ln(B/I_B) comes from 1m klines.
- The HL-premium term Δ ln(H/O) and the index-oracle term Δ ln(I_B/O) have no long history. Their conditional mean and sd come from the tape window (ctx `mid`/`oracle` against Binance `indexPriceKlines`, 60 s). If the measured mean is adverse it is subtracted as a haircut, and the report shows both versions.
- An exact two-venue replay on the tape window (HL `bbo` bid/ask and Binance 1m klines) is reported as a check.

**Costs.** All four legs are taker.

| Tier | HL taker/maker (bp) | Binance taker/maker (bp) | Note |
|---|---|---|---|
| BASE | 4.5 / 1.5 | 5.0 / 2.0 | GROUND_TRUTH 1.1, 1.2 |
| PRODUCTION | 2.55 / 0.34 | 3.0 / 1.0 | HL tier 3 + Silver staking (D §1.1, venue `userFees` schedule). The Binance figure is an **UNVERIFIED** VIP-4-like assumption. |

- Slippage per side: Binance 1 bp for BTC, ETH, SOL, XRP and BNB, 3 bp for the rest; HL 2 bp for the ten largest by HL volume, 6 bp otherwise (GROUND_TRUTH 1.1).
- **USDC/USDT.** Positions are matched in coin units, so FX does not enter the P&L of a trade. The collateral on Binance (half the capital, in USDT) carries the USDCUSDT move over the period. That move is reported as a separate line from Binance spot `USDCUSDT` daily closes (`docs/pending/hl_vs_cex_usdc_usdt_basis.md`).

**Grid.**
- x ∈ {60, 30, 10} min.
- y ∈ {10, 30, 60} min.
- Threshold θ ∈ {1.0, 1.5, 2.0} × the coin's production round-trip cost: enter only if |F̂_B − F̂_HL · n_HL| ≥ θ · C_rt.

**Book.** 20 equal slots, one per coin, each at 1x notional per leg. Daily P&L is the sum of that day's captures divided by 20. Sharpe is taken on every calendar day (zeros included) × √365.

**Selection.** The best development Sharpe at the PRODUCTION tier. Only that variant is run on the holdout, once.

**Controls.**
- C1, placebo: the same rule at the mid-point between settlements (S − h/2), where no Binance funding is paid. This measures the pure drift and basis effect.
- C2: 200 random-direction draws, each with the same trades and d replaced by a fair coin.
- C3: double cost.

**Statistics.**
- PSR.
- DSR with n = `REGISTRY_TRIALS` (320) + 27 and `FIRM_SR_SD` 0.91.
- PBO by CSCV with 16 blocks over the 27 development daily series.

**Pass bar (all must hold).**
- Development Sharpe ≥ 0.75 net at PRODUCTION.
- Holdout Sharpe ≥ 0.5.
- Holdout mean > 0 at double PRODUCTION cost.
- ≥ 100 holdout captures.
- Above C2's 95th percentile.
- DSR > 0.90.
- PBO < 0.5.

### M4: caps and clamps (2 variants)

**Events** in U_ovl: the first Binance settlement after which a symbol's `funding_interval_hours` drops to 1 (Binance's response to a rate at its cap or floor). The event is known at that settlement's `calc_time`. Also reported: the share of settlements pinned at the interest clamp (|F − I| < 0.05 bp), on both venues.

**Measured.** The per-hour spread F_HL − F_B/h over the 1 h regime and the next 24 h. Also P(sign of the spread over the next 8 h = sign at detection).

**Follow rule.** Enter 1 min after detection. Go long the venue with the lower per-hour rate (receive) and short the other. Hold H ∈ {8 h, 24 h}.

- Costs: PRODUCTION fees with squeeze slippage of 5 bp per side on Binance and 10 bp on HL.
- Basis terms: from hourly `premiumIndexKlines` and HL `fundingHistory` premium, decomposed as in M3. The index-oracle term is assumed to have zero mean, and the tape window shows its size.

**Pass bar.**
- ≥ 20 holdout events.
- Holdout mean > 0 at double cost.
- t ≥ 2 across event days.

## Verdict rule

A component passes only on its own bar. Passing earns a paper-shadow sleeve spec, never capital (GROUND_TRUTH 5). One trial cluster: 27 + 2 judged variants. M1 and M2 are measurements.

Code: `apex/strategies/funding_mechanics.py` (pure) and `apex/strategies/inefficiency_data.py` (I/O). Report: `docs/research/inefficiency/FUNDING.md`.

## Result (appended after the run; the registration above is unchanged)

- **Run:** development 2026-11-26. The holdout was opened once, recorded in `reports/inefficiency_holdouts_opened.txt` at commit `6b67df28`.
- **M1:** confirmed and public. Binance MAE in the holdout was 0.15 bp, R² 0.76. HL MAE was 0.002 bp at T − 1 min.
- **M2:** the Binance basis compresses into the settlement (holdout t −3.1 to −5.4), by 0.3–3 bp. Real, but not tradable.
- **M3:** failed. Holdout captures: 0 (selected x30 y30 θ2.0; development PBO 0.68).
- **M4:** failed. 3 holdout events (−126 bp at 8 h); there is no predictable funding spread after a cap.
- **Trial count:** this cluster adds 29 judged variants.
- **Report:** `docs/research/inefficiency/FUNDING.md`.
