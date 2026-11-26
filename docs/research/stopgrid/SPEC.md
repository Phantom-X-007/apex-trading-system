# Stop-grid ("straddle pyramid") EA: reverse-engineered spec

Research and paper only. Nothing here places, signs or routes an order (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`).
The code is in [`apex/strategies/stopgrid.py`](../../../apex/strategies/stopgrid.py): a pure simulator. The data loaders are in `stopgrid_data.py` and the study in `stopgrid_study.py`.
The results are in [REPORT.md](REPORT.md).

## 1. Source and what it shows

- **Source:** a 56-second MT5-mobile screen recording carrying the vendor watermark "thenovaquant.si".
- **Instrument:** `USTEC_x100`, "US Tech 100 Index" (a Nasdaq-100 CFD), on the M1 chart.
- **Frames read:** one every 2 s, plus full-resolution crops at 16, 17.5, 19, 21, 24, 40 and 55.5 s.
- **Audio:** music only.
- **Price convention:** levels are read from the order labels on the right axis.

| Time in clip | Observed (verified on frames) |
|---|---|
| 0–16 s | **Grid 1.** Buy stops at 29111.75, 29113.25, 29114.75, 29116.25, … (step **1.50 points**), sized 0.01, 0.02, 0.02, 0.04, 0.04, 0.08, 0.08, … up to 5.12. Sell stops run from 29107.25 down the same way. |
| 16 s | Price is 29115.50. The two lowest buy levels show as open BUY positions (0.01 and 0.0x). |
| 17.5 s | Every pending order and every position line is gone. Price is 29119.99. |
| 18–21 s | **Grid 2.** Buy stops at 29120.99 … 29147.99: 19 levels sized 0.01, 0.02, 0.02, …, 2.56, 2.56, 5.12, 5.12. Sell stops at 29117.99 … 29089.49: 20 levels sized 0.01, 0.01, 0.02, 0.02, …, 5.12, 5.12. The first buy and first sell are **3.0 points = 2 steps** apart. |
| 21 s | Buys fill from 0.01 at 29120.99 through 0.04 at 29126.99 (five fills). A green **"SL"** label sits at 29122.49, the entry of the 0.02 position. |
| 24–40 s | Only BUY 0.04 at 29126.99 and BUY 0.08 at 29128.49 remain; the four lower buys are gone. The consumed buy levels are **not re-placed**. Price falls back to 29119.5–29121. The two buys sit 6–9 points under water with no visible stop. |
| 55.5 s | A spike to **29167.22** (+45 points, about +15 bp). Buy stops up to 5.12 lots are shown filling, while some 5.12 buy stops are still drawn as pending about 20 points under the price (the mobile chart redraws late). **The clip ends on the spike.** |
| Whole clip | The chart's time axis moves from "12:01 … 12:49" to "12:05 … 12:53": about **4 minutes of market time in 54 s of video**, so the clip is sped up or cut. The "0:55 → 0:01" counter drops 2 s every 2-s frame. That is the video's remaining-time display, **not** an M1 candle countdown. |

### Observed vs assumed

| Element | Status | Value used |
|---|---|---|
| Two-sided stop grid (buy stops above, sell stops below) | **observed** | both ladders live (`opposite = hedge`) in the video model |
| Step | **observed** 1.5 points at ~29,100 (0.515 bp) | `step_bp = 0.5`, plus a sweep (section 3) |
| Levels per side | **observed** 19 buy / 20 sell | `n_levels = 19`, plus 10 and 5 |
| Gap at the anchor | **observed** first levels at ±1 step (3.0 points apart) in grid 2; grid 1 looked like 3 steps | `gap_steps = 1` |
| Lot progression | **observed**: ×2 every two levels, 0.01 → 5.12. Buy side `0.01·2^ceil(k/2)`; grid-2 sell side `0.01·2^floor(k/2)` | `ratio 2, every 2, ceil` on both sides (symmetric, so the model carries no built-in drift; the difference is one level's size) |
| Re-anchor | **observed**: everything cancelled once flat, then a new grid around the current price | `reset when flat` |
| Consumed levels re-placed? | **observed**: no | no |
| Exit | **inferred**: a per-position take-profit 2 steps (3 points) above the level fits 5 of 6 observations. The t=21 frame conflicts unless it is redraw lag (proven at 55.5 s). No TP lines are drawn, so the TP may be EA-side ("virtual"). On an exchange that would be a taker exit; the model uses a maker limit, which is cheaper. | `tp_mode = POS, tp_steps = 2` |
| Stop loss | **not observed** except one breakeven-style "SL" at a position's own entry. Positions sat 6–9 points under water unprotected. | none in the video model; loss overlays tested as variants |
| Trailing stop | **assumed** (the lead's hypothesis) | `trail` variants |
| Contract size of `USTEC_x100` | **unknown** (this is the broker's own symbol) | results quoted per $10 unit and as returns on the ladder notional; everything scales linearly |

## 2. Model (named parameters)

**Grid.** Anchor `a` is the price at the reset, rounded to the tick. The step `s` is `step_bp × 1e-4 × a`, or `vol_k × σ` (see below), rounded to the tick and at least one tick.

```
buy stop  k : a + (gap + k)·s      sell stop k : a − (gap + k)·s      k = 0 … N−1
size k      : m[k] units,  m[k] = ratio^ceil(k/every)  (flat control: ratio = 1)
one unit    : unit_usd / a base units  (unit_usd = $10, HL's minimum order; one unit ≙ 0.01 lot)
```

- **σ (vol-scaled steps):** the standard deviation of 1-minute log returns over the 60 minutes that closed before the event's minute. It is causal.
- **One side's full ladder:** `Σm × $10`. That is $20,450 for N=19 with doubling, and $190 with flat sizing. This is the account normaliser for returns.

**Fills (the hard rules).**

- **Stop entries.** A stop triggers on the first event that reaches the level. A buy triggers on `px + trig ≥ L`, where `trig` is the half spread on quote streams and 0 on trade streams.
- **Fill price.** A triggered stop fills as a taker at the adverse extreme of the prints from the trigger through `t + fill_delay_ms`, plus the half spread, plus slippage. It never fills at the level when price gapped through.
  - With a 0 ms delay, that window is the rest of the same-millisecond sweep: a stop-market executes after the aggressive order that triggered it.
  - Every level that one event crosses fills at that event's price.
- **Take-profits.** These are maker limits held server-side, live from the event after the fill. A trade must print through the limit by one tick on exchange tapes; on quote streams the bid or ask must reach it.
- **Client-side actions.** Re-anchoring, basket closes, cancelling the opposite ladder, stop-and-reverse closes and time stops happen `lat_ms` after the decision, at the first event after that.
- **Trailing stop.** It is server-side and fills at the triggering event.

**Costs per venue.** The base costs are below. The stress case doubles slippage. Break-even fees are reported separately.

| Venue | Taker / maker (bp) | Half spread | Extra slippage | Fill delay | Latency | Funding |
|---|---|---|---|---|---|---|
| HL core perps (BTC, ETH, HYPE, SOL) | 4.5 / 1.5 (GROUND_TRUTH 1.1) | causal BBO from the tape (≤30 s old), else half a tick | 0.5 bp | 100 ms | 250 ms | 0.00125 %/h, hourly |
| HL HIP-3 `xyz:XYZ100`, `xyz:SP500` | **0.9 / 0.3** (see note) | causal BBO | 0.5 bp | 100 ms | 250 ms | 5.48 %/yr, hourly |
| Binance USDⓈ-M (BTCUSDT, ETHUSDT) | 5.0 / 2.0 (base tier, unverified in repo) | half a tick | 0.5 bp | 0 ms (rest of the same-ms burst) | 150 ms | 0.01 % / 8 h |
| CFD broker model (USTEC) | 0 / 0, no commission | spread 0.5 / **1.0** / 2.0 points at 29,100 (0.17 / 0.34 / 0.69 bp) | 0.1 bp | 0 | 300 ms | swap ignored (intraday) |

**Note on HIP-3 fees.** These were verified 2026-11-26.

- **HL fees page:** a HIP-3 fee equals the base fee × `scaleIfHip3` (= `deployerFeeScale × 2` when the scale is ≥ 1) × 0.1 in growth mode.
- **Live `meta(dex="xyz")`:** XYZ100 and SP500 have `growthMode: enabled` and `deployerFeeScale: 1.0`.
- **Result:** 4.5 × 2 × 0.1 = 0.9 bp taker and 0.3 bp maker. No maker rebate applies at the base tier.

## 3. Variants (the registered configuration grid, 567 per stream)

**Steps (9).** Fixed at 0.5 (the video), 1, 2, 4, 8 or 16 bp of the anchor; or vol-scaled at 0.5σ, 1σ or 2σ.

**Ladder (3).** 19, 10 or 5 levels per side.

**Sizing (2).** Video doubling (`ratio 2`) or the **flat-sizing control** (`ratio 1`).

**Exits (9).** All variants re-anchor after the cycle ends.

| Name | Rule |
|---|---|
| `video` | Per-position TP at +2 steps; both ladders live; no stop; re-anchor when flat (the clip's EA). |
| `pos_maxloss` | `video` plus a per-cycle max loss of 64 unit-steps (closes everything). |
| `pos_time10m` | `video` plus a 10-minute time stop after the first fill. |
| `basket_hedge` | Basket TP at 8 unit-steps, with the max-loss overlay; both ladders live. |
| `basket_cancel` | Basket TP at 8 unit-steps, with the max-loss overlay; the opposite ladder is cancelled on the first fill. |
| `trail_cancel` | Trailing basket stop 2 steps behind the last fill. Once that side's ladder is used up, it trails the best price. The opposite ladder is cancelled on the first fill. |
| `trail_hedge` | The same trailing stop with both ladders live. A net-zero basket uses the first-fill direction. |
| `sar_trail` | Stop-and-reverse: the first opposite fill closes the old side and cancels its ladder; the trailing stop then runs on the new side. |
| `minute_reset` | Close everything and re-anchor at every new UTC minute, with the `video` TP. |

A *unit-step* is one unit moving one step: `q0 × s` dollars.

**Random-anchor control.** Every 19-level doubling configuration is also run with the anchor jittered by U(−0.9, 0.9) steps, using a fixed seed. That adds 81 configurations, for 567 in total.

**Mechanism check.** First-passage run continuation on a price lattice: from the last level touched, does price reach the next level up or down first? A martingale gives 0.5. A breakout grid needs it materially above 0.5.

## 4. Data and fidelity

| Stream | Fidelity | Source |
|---|---|---|
| `HL_{BTC,ETH,HYPE,SOL}` | tick (every trade) | repo recorder tape `data/hl/tape`, 2026-11-05 → 26 (partial days split at gaps > 2–5 min) |
| `HL_XYZ100`, `HL_SP500` | tick | same tape, 2026-11-06 → 26 (gaps > 15 min split) |
| `HL_XYZ100_TMID` | tick, de-bounced mid | each trade's price ∓ the causal half spread by aggressor side (the tape's side B = buyer, checked against BBO: 86–88 %) |
| `CFD_XYZ100_TMID_S{0.5,1,2}` | tick mid + CFD spread | the HL XYZ100 path as a proxy for USTEC (no USTEC tick data is reachable) |
| `CFD1S_XYZ100_S*` | 1-second quotes (**lower**) | the BBO tape is thinned to ≤ 1/s, so it cannot see whipsaws inside a second |
| `BIN_{BTC,ETH}` | tick (aggTrades, same-price repeats collapsed) | data.binance.vision, 2026-11-05 → 24 (20 days, the same window as HL) |
| `BIN_{BTC,ETH}_X` | tick | 3 high-vol days (2026-02-05, 02-06, 08-19) and 3 low-vol days (2026-01-10, 08-15, 10-03) |
| `BAR1M_HL_*_{adverse,favorable}` vs `TICKWIN_HL_*` | 1m bars (**lower**) vs tick, same window | HL `candleSnapshot` (the last 5,000 bars) |
| `M1_{BTC,ETH,SOL}` | 1m bars (**lower**), 2024-01 → 2026-09 | repo `data/m1` (Binance 1m) |

**Bar paths.** Bars are replayed with an explicit intrabar path.

- *Adverse*: the extreme on the close's side first. This is the longest path, so the most whipsaw.
- *Favorable*: the other order, the shortest path.

Legs are interpolated every 0.25 bp (1 bp for the long history). Bars are always labelled lower-fidelity.

## 5. Statistics

**Returns.** Daily P&L ÷ one side's ladder notional, annualised with √365.

**DSR.** Deflated Sharpe from `apex.fund.benchmark_certifier.compute_psr_dsr` (firm σ_SR 0.91), with trials = `REGISTRY_TRIALS` (320) + every configuration evaluated here (study-wide).

**PBO.** CSCV via `apex.validation.overfit.pbo_cscv` (16 blocks) on each stream's hourly P&L matrix.

**Walk-forward.** An expanding window: on each day from day 8, pick the configuration with the best Sharpe over all earlier days and book its next-day return.

**Tail.** Reported for each configuration:
- worst cycle, worst day and tick-level max drawdown;
- peak gross exposure ÷ ladder;
- P&L concentration (P&L without the top 1 % of cycles).

**Causality.** `tests/test_stopgrid_causality.py` changes the future and checks that nothing before it moves:
- fills, equity, vol steps and bar paths;
- the repo's `assert_no_lookahead` is also applied to the vol step.
