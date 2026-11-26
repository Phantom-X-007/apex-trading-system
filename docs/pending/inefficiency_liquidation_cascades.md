# Pending trial: liquidation cascades, forced flow and a forward liquidation map (Study 2)

This is a proposal for the main agent to merge into `docs/HL_EDGE.md` and to raise `apex/trials.py`. Agents never edit those files. Research and paper only. Read-only public data. No keys, no orders.

**The liquidation map is for positioning and for providing liquidity only.** Pushing price to trigger other people's liquidations is manipulation and is out of scope.

## Cluster `ineff-cascades-2026-11-26`

**Registered 2026-11-26, before any event was detected or any forward return was computed.** Before this point only the tape layout, its hour coverage and the coin lists were inspected.

**Prior evidence:**
- C244 `cascade_fade` (hourly Binance bars) failed its holdout: "cascades CONTINUE" (HL_EDGE).
- This study works at 1 s–30 min. It asks whether resting liquidity *inside* the cascade is paid, which an hourly fade cannot see.
- It does not reuse C244's events or parameters.

## Hypotheses

- **H1 (overshoot).** Forced flow overshoots. After a cascade, the signed forward return at 10 s, 1 min, 5 min and 30 min is negative (reversion). It is more negative than at random times matched for volatility, and more negative than after equally large moves on ordinary volume.
- **H2 (depth).** Book depth on the side the cascade hits collapses and recovers within minutes.
- **H3 (liquidity provision).** Resting limits at k × ATR beyond the price earn money net of fees, adverse selection and conservative queue fills. Either they rest at all times, or they are armed only after a detected cascade.
- **H4 (map).** Clusters of public liquidation prices on HL predict where cascades stop or accelerate. This is tested out of sample on the forward window only.

## Data

| Source | Use | Window |
|---|---|---|
| HL tape `data/hl/tape` `trades` (exchange ms, px, sz, side, buyer, seller) | 1 s bars, events, fills | 2026-11-05 → 2026-11-26, recorded hours only. Gaps are split, never filled. |
| HL tape `bbo` (≤ 1/s), `book` (20 levels / 10 s), `ctx` (60 s OI) | mid, exits, depth, OI | same |
| Binance USD-M `aggTrades` daily (data.binance.vision), reduced to 1 s bars | replication venue | 2026-11-05 → 2026-11-25 |
| Binance USD-M `metrics` daily (5 min OI) | OI label | same |
| Binance 1 m bars `data/m1` (repo cache) | **lower-fidelity** long window | 2024-01 → 2026-09 |
| HL `clearinghouseState` / `candleSnapshot` 1 m | liquidation map / forward evaluation | from the first snapshot on |

**Coins, fixed now** (top HL volume, each with a Binance perp, all in the HL `book` recorder): BTC, ETH, HYPE, SOL, ZEC, XRP, NEAR, ENA, DOGE, SUI.

The long window uses the `data/m1` coins: BTC, ETH, SOL, XRP, DOGE, ADA, AVAX, LINK, SUI, BNB.

## Event definition (causal, per coin, on a 1 s grid)

- P(t) is the last trade price at or before t.
- r60(t) = ln P(t) − ln P(t − 60 s).
- σ60(t) is the sd of non-overlapping 60 s log returns over the 24 h ending at t − 60 s. It needs at least 12 h of recorded data.
- V60(t) is the notional traded in (t − 60 s, t]. Vmed is the median 60 s notional over the same trailing 24 h.
- **A cascade** is |r60| ≥ z · σ60 and V60 ≥ m · Vmed, with direction D = sign(r60).
- After an event the coin is blocked for 30 min.
- Detection time is t_d = t + L, with latency L = 250 ms (production server). A stress run uses 1 s.
- OI is a **label, never an input**: an event is "OI-confirmed" if HL ctx OI (Binance: 5 min metrics) falls ≥ 0.3 % from the last reading before t − 60 s to the first reading after t + 60 s.
- Detector grid: z ∈ {5, 8} × m ∈ {5, 10}. The forward-return tables show all four. H1 is judged on z = 5, m = 5, the loosest, which gives the most events.

## H1: forward returns

- fr_h = D · ln(P(t_d + h) / P(t_d)), for h ∈ {10 s, 1 min, 5 min, 30 min}.
- The price is the HL `bbo` mid and the Binance last trade.
- **Controls:**
  - **C1:** 20 random seconds per event on the same coin within ±12 h, at least 30 min from any event. Their trailing 30-min realised vol, ending 60 s before, must be in the same quintile as the event's. They are signed by their own sign(r60).
  - **C2:** |r60| ≥ z · σ60 with V60 < 2 · Vmed (a big move on ordinary volume), signed the same way.
- **Statistics:** the mean and a t-statistic across event days (the clustering unit), and event minus control.
- **H1 holds** when fr_5m and fr_30m are negative with t ≤ −2 on the HL tape, the event-minus-C1 difference has t ≤ −2, and the sign repeats on Binance.

## H2: depth

- Depth is notional within b ∈ {10, 25, 50} bp of the mid, on the hit side and on both sides, from the 10 s `book`.
- The baseline is the median over [t − 10 min, t − 1 min].
- Reported: the depth ratio at t, +10 s, +30 s, +1 min, +5 min and +30 min, and the median time back to 80 % of baseline.
- Compared against C1. This is descriptive and has no pass bar.

## H3: liquidity provision (the strategy; 18 variants per venue)

**Orders.**
- Every 10 s the coin's resting orders are re-pegged around the mid P_ref, read at the re-peg time: a buy at P_ref · e^(−k·A) and/or a sell at P_ref · e^(+k·A).
- A is the mean 1 min high-low log range over the trailing 60 min.
- An order is live from re-peg + L.
- Size: $10,000 notional per order.
- Modes:
  - **always**: both sides rest at all times.
  - **armed**: only for 5 min after a detected cascade (z = 5, m = 5), and only on the side against it, i.e. a buy below price in a down cascade.

**Fill rule (conservative queue).**
- A buy fills only from trades printed **strictly below** its limit while it is live. A sell fills only from trades strictly above.
- It fills at the limit, for a fraction min(1, through-notional / $10,000).
- Volume at the limit price itself is assumed to be queued ahead of us and gives no fill.
- There is no fill at the triggering print's own millisecond: a print counts only if its exchange time is ≥ the order's live time.

**Exit.** A taker exit H ∈ {1 min, 5 min, 30 min} after the fill time, plus L.
- HL exits at the opposite `bbo` side (the last quote at or before that time, at most 30 s old, otherwise the next quote), plus 1 bp extra slippage on BTC/ETH and 3 bp on the others.
- Binance exits at the last trade ± a half-spread of 1 bp (BTC/ETH) or 3 bp, plus the same extra slippage.
- One position per coin and side; no new order on a side while it is filled.

**Costs.**

| Tier | HL maker / taker (bp) | Binance maker / taker (bp) |
|---|---|---|
| BASE | 1.5 / 4.5 | 2.0 / 5.0 |
| PRODUCTION | 0.34 / 2.55 (tier 3 + Silver) | 1.0 / 3.0 (**UNVERIFIED**) |

HL hourly funding is charged when a settlement falls in (fill, exit].

**Grid.** k ∈ {3, 6, 10} × H ∈ {1, 5, 30} min × mode ∈ {always, armed} = 18, run on HL and on Binance separately.

**Split.**
- Development: 2026-11-05 → 2026-11-16.
- Holdout: 2026-11-17 → 2026-11-26, opened once and recorded in `reports/inefficiency_holdouts_opened.txt` before it is read.

**Book and selection.**
- Daily P&L is the sum over coins, as a return on $100,000 of capital (10 coins × $10,000).
- Sharpe is taken on recorded days × √365.
- On development, the best Sharpe at PRODUCTION per venue is selected. That variant is run once on the holdout.

**Controls.**
- The armed mode is compared with "armed at C1 times": the same orders, at random volatility-matched times.
- Double cost.
- Latency 1 s.

**Statistics.**
- PSR.
- DSR with n = `REGISTRY_TRIALS` (320) + 36 and `FIRM_SR_SD` 0.91.
- PBO by CSCV (16 blocks) over the 18 development daily series. Development days are few, so PBO uses hourly P&L blocks, and the report says so.

**Pass (HL; Binance must agree in sign).** All of the following on the holdout:
- Net mean > 0 at PRODUCTION and at double PRODUCTION cost.
- ≥ 100 fills.
- t ≥ 2 across holdout days.
- Above the armed-at-C1 control (armed mode).
- DSR > 0.90.
- PBO < 0.5.

**Long window (lower fidelity, Binance 1 m bars).**
- The event is the same rule on 1 m bars: z · σ over the trailing 1,440 bars, volume ≥ m × median.
- Forward returns run from the event bar's close.
- The armed LP buy is live from the next bar. It fills if a later bar's low is < the limit, at the limit, and exits at the close of the bar H minutes after the fill bar.
- Development: 2024-01 → 2025-06. Holdout: 2025-07 → 2026-09.
- Reported as replication only. One-minute bars are known to flatter (stop-grid report §6), so this window can only weaken a tape result, never rescue one.

## H4: forward liquidation map (`scripts/hl_liq_map.py`)

**Snapshot.** Hourly, written to gitignored `state/liq_map/<UTC>.json.gz`.
- Collect the addresses seen as buyer or seller in the last 24 h of recorded HL trades on the study coins. Rank them by notional and keep the top 2,000.
- Read each `clearinghouseState` through `apex.ratelimit` at research priority (weight 2 each). Never faster than the shared budget allows.
- Per coin, sum position notional by `liquidationPx`, in 0.25 %-of-mark bins out to ±15 %. Long liquidations sit below the mark and short liquidations above it.

**Forward test (out of sample only; snapshots are never revised).**
- For each snapshot and coin, the "map level" is the bin within 5 % of the mark with the largest liquidation notional on each side.
- Over the next 24 h (HL 1 m `candleSnapshot` and the live tape), a hit is price reaching that level and then travelling ≥ 0.5 % further within 10 min (acceleration through a cluster). It is compared with the same test at the mirrored level on the other side and at levels drawn at random from the bins with no cluster.
- Also reported: the rank correlation between the mapped notional in each traversed bin and the 1 min volume while price crossed it.

**Pass.** Hit rate above both nulls, with a binomial p < 0.05, over ≥ 30 snapshot-coin-sides. **The forward window available in one session is hours, not weeks, so H4 is expected to be undecided.** The report says how short it was.

## Verdict rule

- H1 and H2 are measurements, with the bars above.
- H3 is the only strategy, and it passes only on its own bar.
- H4 needs its forward sample.
- One trial cluster: 36 judged variants (18 per venue).
- Passing earns a paper-shadow sleeve spec, not capital.

Code: `apex/strategies/cascade_study.py` (pure), `apex/strategies/inefficiency_data.py` (I/O), `scripts/hl_liq_map.py`. Report: `docs/research/inefficiency/CASCADES.md`.

## Result (appended after the run; the registration above is unchanged)

- **Run:** development 2026-11-26. The holdout was opened once, recorded in `reports/inefficiency_holdouts_opened.txt` before it was read.
- **H1:** failed, in the opposite direction. HL cascades *continue*: holdout fr 10 s +3.8 bp (t 3.9), fr 1 min +11.9 bp (t 2.7), event − C1 +10.6 bp (t 2.8). Binance is not significant.
- **H2:** hit-side depth falls to 0.72–0.81 and is back to 80 % in about 45 s.
- **H3:** failed.
  - HL `k10_H60_armed` made 0 holdout fills.
  - Binance `k3_H60_armed` made 57 fills at −48.5 bp each (−$2,751), with DSR 0.01 and development PBO 0.67.
  - On the 1 m-bar long window, all 9 holdout cells are negative.
- **H4:** undecided. The forward window was 0.5 h.
- **Trial count:** this cluster adds 36 judged variants.
- **Report:** `docs/research/inefficiency/CASCADES.md`.
