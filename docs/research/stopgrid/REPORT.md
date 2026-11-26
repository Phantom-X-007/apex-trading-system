# Stop-grid EA (thenovaquant clip): verdict and report

Research and paper only. Nothing here can place an order. The spec is in [SPEC.md](SPEC.md); every generated table is in [RESULTS.md](RESULTS.md).

## Verdict

**The clip's EA has no edge on any venue APEX can trade, and it loses badly once costs are paid. No variant of it survives walk-forward selection. Do not build a paper-shadow sleeve.**

### The EA as shown

The shown settings are: 0.5 bp step, 19 levels a side, lots doubling every two levels, a +2-step take-profit, and no stop.

- It lost on every stream tested. It also lost before fees on every HL venue, and on the CFD model, which has no fees.
- On Hyperliquid core perps, every cycle lost: each take-profit earns about +1 bp, against 4.5 bp in and 1.5 bp out. Over 22 days that is −45 % to −79 % of one side's ladder notional.
- On `xyz:XYZ100`, the closest analogue of USTEC, it lost 8.9 % of the ladder in 21 days, even at 0.9 bp growth-mode fees.
- On the CFD broker model (1-point spread on the XYZ100 path) it lost 5.4 %. That model wins 56 % of cycles and still loses money.

### The full 567-configuration grid

The grid covers: 9 steps, 3 ladder depths, doubling vs flat sizing, 9 exit families, and random-anchor controls.

| | Count |
|---|---|
| Tick-level runs on HL, Binance and the CFD model | 7,938 |
| Net-positive runs | 314 (4 %) |
| Positive before fees | 697 (9 %) |

- **Walk-forward.** Choosing the configuration each day from earlier days only lost out of sample on every venue. The one exception was SP500 on HL, at +0.02 % of the ladder over 14 days: noise.
- **PBO.** It is near zero only because the least-losing configurations stay least-losing. When the in-sample winner is taken forward, it loses out of sample in 31–100 % of CSCV splits.

### Why the clip looks good

The clip is cut to the winning moment:

- the recording is sped up about 4× or edited;
- it ends on a +45-point spike that fills the 2.56- and 5.12-lot orders;
- it never shows the 6–9-point drawdown on stuck positions that it passes through at 24–40 s;
- it never shows what happens when the spike reverses.

The mechanism cannot pay on venues we can reach:

- Short-horizon moves on HL BTC, ETH and HYPE **mean-revert**. The chance a 1-step move is followed by another in the same direction is 0.30–0.47, against 0.50 for a random walk. SOL and SP500 sit at about 0.50.
- On XYZ100 it is only 0.53–0.58.
- The pre-fee edge per fill is negative or a fraction of a basis point at the clip's step. Every entry is a taker fill.

## 1. What the clip shows vs what we assumed

The full frame log and the observed/assumed table are in [SPEC.md §1](SPEC.md#1-source-and-what-it-shows).

**Observed:**
- a straddle of buy stops above and sell stops below the price;
- 1.5-point steps on USTEC at about 29,100 (0.5 bp);
- 19–20 levels a side, sized 0.01 → 5.12 lots, doubling every two levels;
- a 2-step gap at the anchor;
- every order cancelled once the book is flat, then a fresh grid at the new price;
- consumed levels are not re-placed;
- positions left 6–9 points under water with no stop;
- a +45-point spike at the very end.

**Inferred:** a per-position take-profit of +2 steps, which fits 5 of the 6 frames where it can be checked. The sixth conflicts unless the chart redraws late, and that lag is visible at 55.5 s.

**Not knowable from the clip:**
- the broker's contract size for `USTEC_x100`;
- whether the TP is held at the server or by the EA;
- what the EA does on a reversal of the spike.

**The clip's "0:55 → 0:01" counter is the video's remaining time**, not an M1 candle timer. The chart's time axis advances about 4 minutes over 54 s of video.

**Sensitivity.** TP at 3 steps instead of 2, and a taker instead of a maker TP fee, change nothing at the clip's step: every venue still loses (`reports/stopgrid/tp_sensitivity.parquet`).

## 2. Data coverage

| Venue / instrument | Data | Fidelity | Span |
|---|---|---|---|
| HL core BTC, ETH, HYPE, SOL | repo recorder tape: every trade, BBO ≤ 1/s | tick | 2026-11-05 → 26. 22 days, 13–24 h recorded per day; 56–138 gap splits per coin. |
| HL HIP-3 `xyz:XYZ100`, `xyz:SP500` | same tape | tick | 2026-11-06 → 26, 21 days |
| HL HIP-3 XYZ100 de-bounced mid | each trade's price ∓ the causal BBO half spread, by aggressor side | tick mid | 21 days |
| CFD broker model | XYZ100 tick mid with a USTEC spread of 0.5 / 1 / 2 points | tick mid | 21 days |
| CFD model on 1-second quotes | BBO tape mid | lower | 21 days |
| Binance UM BTCUSDT, ETHUSDT | data.binance.vision aggTrades | tick | 2026-11-05 → 24 (20 days, same window as HL). 37.4M and 30.7M events after collapsing same-price repeats. |
| Binance UM, extreme days | aggTrades | tick | 3 high-vol days (02-05, 02-06, 08-19) + 3 low-vol days (01-10, 08-15, 10-03) |
| HL 1m candles | `candleSnapshot` (HL keeps the last 5,000 bars) | lower | 2026-11-22 → 26, compared against tick on the same window |
| Binance 1m bars BTC/ETH/SOL | repo `data/m1` | lower | 2024-01 → 2026-09. Reported but **not evidence** (§6). |

- **HIP-3 fees** were checked on 2026-11-26 against the HL fees page and the live `meta(dex="xyz")`. XYZ100 and SP500 are in growth mode with `deployerFeeScale` 1.0, giving 0.9 bp taker and 0.3 bp maker.
- **Opening hours.** HIP-3 markets trade 24/7. The underlying index sets the price only in NYSE hours, so a large share of the XYZ100 and SP500 tape is HL's own book drifting off-hours.
- **USTEC itself is untested.** No USTEC tick data is reachable from this PC (Dukascopy is blocked), so the XYZ100 path stands in for it.

## 3. Key results (base costs, tick fidelity)

| Venue | Stream | The clip's EA: net (% of ladder) | Its fees ($) | Pre-fee $ | Runs net > 0 | Best in-sample (net $) | Walk-forward out of sample | P(in-sample winner loses OOS) |
|---|---|---|---|---|---|---|---|---|
| HL core | BTC | −50.2 % | 7,050 | −3,206 | 2 / 567 | `video` 16 bp ($179) | −0.15 % | 0.31 |
| HL core | ETH | −56.2 % | 6,574 | −4,915 | 0 / 567 | n/a | −1.46 % | 0.99 |
| HL core | HYPE | −79.4 % | 11,313 | −4,927 | 1 / 567 | `video` 16 bp ($40) | −3.47 % | 0.78 |
| HL core | SOL | −45.1 % | 6,253 | −2,978 | 0 / 567 | n/a | −4.26 % | 1.00 |
| HL HIP-3 | XYZ100 | −8.9 % | 567 | −1,261 | 19 / 567 | `video` 4 bp, jitter ($102) | −2.03 % | 0.59 |
| HL HIP-3 | XYZ100 de-bounced mid | −8.3 % | 535 | −1,152 | 17 / 567 | `video` 8 bp ($79) | −3.04 % | 0.79 |
| HL HIP-3 | SP500 | −3.3 % | 224 | −460 | 31 / 567 | 5-level, 16 bp ($2.35) | +0.02 % | 0.69 |
| Binance UM | BTCUSDT | −1.4 % | 301 | +5 | 5 / 567 | `video` 2σ, jitter ($136) | −0.03 % | 0.79 |
| Binance UM | ETHUSDT | −2.1 % | 444 | +5 | 12 / 567 | `video` 2σ, jitter ($70) | −0.02 % | 0.98 |
| CFD model | USTEC, 1-pt spread | −5.4 % | 0 | −1,111 | 59 / 567 | `video` 4 bp ($250) | −1.16 % | 0.38 |

**Units and normalisation:**
- Ladder = $20,450 (one side's 19-level ladder with $10 per 0.01 lot).
- The best in-sample result is shown in dollars because the flat-sizing ladders are tiny, so their percentage returns mislead.
- The walk-forward column is the sum of out-of-sample daily returns on the ladder.

**Why the clip's EA trades so little on Binance:** it holds stuck positions with no stop. The longest cycle ran 473 hours, so only 12–17 cycles fit in 20 days.

**Break-even fee per fill:**

| Venue | Configs whose pre-fee edge per fill clears the taker fee | Detail |
|---|---|---|
| HL core | 2 / 2,268 | |
| Binance | 4 + 10 / 1,134 | |
| XYZ100 at the 0.9 bp HIP-3 taker | 19 | All at 4–16 bp steps: 8 with the clip's no-stop exit, 7 `basket_cancel` and 4 `pos_maxloss`. |

**At the clip's 0.5 bp step,** the pre-fee edge is **−0.7 to −1.1 bp per fill on every HL stream** and +0.06 bp on Binance BTC. No fee level makes it pay.

**Frictionless control** (no fee, spread or slippage; 19-level configurations):
- The median edge per fill is negative on every HL stream (−0.3 to −1.3 bp).
- On Binance it is about zero (+0.04 bp BTC, −0.27 bp ETH).

The rules have no path edge to pay costs from.

## 4. Mandatory controls

**Flat sizing vs doubling** (4,131 matched pairs; same stream, exit, step and depth):
- Doubling has the higher Sharpe in 68 % of pairs, but both are deeply negative (median −15.4 vs −17.1).
- Doubling does not create an edge. It concentrates exposure in the deep levels and fattens the left tail. On HL ETH the clip's worst cycle was −$1,041 with doubling against −$2.22 flat: 470× worse on a ladder 107× bigger.

**Random anchor vs anchor at the current price** (1,377 pairs, jitter ±0.9 step): anchoring at the price wins only 55 % of pairs, and the median Sharpe is −13.15 vs −13.35. Re-anchoring after a flat book carries no timing information.

**Mechanism.** First-passage run continuation, with 0.5 meaning a random walk:

| Stream | Continuation |
|---|---|
| HL BTC | 0.30–0.38 |
| HL HYPE | 0.30–0.39 |
| HL ETH | 0.35–0.47 |
| HL SOL | 0.46–0.54 |
| SP500 | 0.47–0.53 |
| **XYZ100** | **0.53–0.58** at 0.5–4 bp |

- A breakout grid needs continuation well above 0.5 at its own step, by more than its round-trip cost over the step.
- XYZ100's mild momentum (HL's index perp catching up to the underlying) is the only tailwind anywhere. It is worth about (2·0.577 − 1) × step ≈ 0.15 steps per move: 0.3 bp at a 2 bp step, against 1.5–2 bp of round-trip cost.
- Binance raw prints read 0.62–0.84 below 1 bp because of same-millisecond sweeps. A stop cannot be filled inside a sweep, so the simulator fills at the end of the sweep.

## 5. Tail risk (the clip's EA, account = one side's full ladder)

| Stream | Worst cycle | Worst day | Tick-level max DD | Peak gross ÷ ladder | P(1-year DD ≥ 20 % of ladder) | P(1-year DD ≥ 100 %) |
|---|---|---|---|---|---|---|
| HL BTC | −1.9 % | −14.5 % | 50.3 % | 1.53 | 1.00 | 1.00 |
| HL HYPE | −2.1 % | −15.6 % | 79.8 % | 1.62 | 1.00 | 1.00 |
| HL XYZ100 | −1.3 % | −3.4 % | 9.0 % | 1.49 | 1.00 | 1.00 |
| CFD model, 1 pt | −1.3 % | −1.5 % | 5.6 % | 1.25 | 1.00 | 0.27 |
| Binance ETH | −0.1 % | −2.1 % | 2.2 % | 0.88 | 0.99 | 0.00 |

**Peak gross exposure reaches 1.25–1.73× one side's full ladder** on HL and the CFD model, and 0.6–1.1× on Binance (both ladders fill in whipsaws). At the clip's size that is 20.45 lots a side, about $595k of USTEC per side at a contract size of 1. A retail account running it at high leverage is a bet against a reversal after the deep 2.56–5.12-lot fills. The clip ends before that reversal.

**Position holds.** Stuck positions are held for up to 39–473 hours (longest cycle per stream), with no stop.

**Risk of ruin.** By bootstrap of the observed days, a 5×-levered account (20 % of the ladder) is ruined with certainty within a year on every HL stream.

## 6. Fidelity findings (worth keeping for any future grid study)

1. **Same-millisecond sweeps.** Filling stops at the print that triggered them overstates breakout edges. Before the fix, `trail_cancel` at 0.5 bp with no fees showed +0.54 bp per fill on Binance BTC; filling at the end of the burst cut it to +0.33 bp. HL BTC went from −0.76 to −1.29 bp. The simulator now always fills at the adverse end of the burst, plus 100 ms on HL.
2. **1-second quotes overstate momentum.** At a 1-point spread, the XYZ100 CFD model on the BBO tape (≤ 1/s) shows 135 of 567 configs net-positive and continuation of 0.60–0.64. The tick mid of the same market shows 59 of 567 and 0.48–0.58: thinning hides the whipsaws inside each second.
3. **1-minute bars invert the sign for breakout pyramids.** On the same 3.5 days, `trail_cancel` at 4 bp makes −1.1 to −2.2 bp per fill pre-fee on the tick tape. On bar replay it makes +3 to +10 bp with the "adverse" intrabar order and +1 to +7 bp with the "favorable" one, with 4× the fills.
   - Straight-line legs between the bar's open, high, low and close are perfect trends.
   - The long-history Binance 1m run (2024-01 → 2026-09, BTC/ETH/SOL) therefore shows trailing pyramids up 3–27× the ladder. **That is the artefact, not evidence** ([RESULTS.md](RESULTS.md), last section).
   - Even so, its DSR is 0.000 against the study-wide trial count.
   - **The "adverse" bar path is only adverse for strategies that lose on whipsaw; for momentum strategies it is optimistic.**
4. **A trailing stop anchored to the last fill freezes once the ladder is used up.** One Binance BTC cycle rode an 80,300 → 59,800 slide for 19 days and alone produced the apparent +21 bp per fill. The spec now trails the best price once the ladder is exhausted (unit-tested).

## 7. The one in-sample island, and why it is not a sleeve

The clip's own exit (TP +2 steps, no stop, doubling) at **4–8 bp** on **XYZ100** is the only family that is positive in several streams of the same market:

| Stream | Result over 21 days on the $20,450 ladder |
|---|---|
| HL HIP-3 trades | −$15 / +$102 (4 bp; plain anchor / jittered anchor); +$98 / +$122 (8 bp) |
| De-bounced mid | +$70 to +$90 |
| CFD model | +$110 to +$355 |

It fails every test that matters:
- **Walk-forward.** It loses out of sample once its step is chosen from earlier days: −1.4 % (trades), −2.0 % (mid), −0.7 % to −0.9 % (CFD).
- **Anchor jitter.** A random-anchor jitter alone swings the result from −$15 to +$102.
- **Neighbouring steps** lose: −$400 to −$730 at 2 bp on HIP-3, and −$11 to −$67 at 16 bp.
- **Cycle count.** It rests on about 2 cycles a day, with positions held up to 128 h.
- **Selection bias.** Its in-sample DSR of 0.67–0.78 against the per-stream trial count is selection; walk-forward refutes it.
- **Fee dependence.** It depends entirely on growth-mode fees. At standard HIP-3 fees (9 bp taker) its 2.8–6.7 bp break-even per fill is gone, and growth mode can end with 30 days' notice.

What it can be is a pre-registered forward observation at zero capital, replayed on the recorder tape that already captures XYZ100. See [`docs/pending/stopgrid_trial.md`](../../pending/stopgrid_trial.md). It is **not a sleeve**.

## 8. What could not be done

**USTEC itself.**
- No USTEC or NQ tick data is reachable (Dukascopy, broker feeds and CME are out of reach), so the CFD verdict uses the XYZ100 path.
- `USTEC_x100`'s contract size, the broker's spread schedule, and its swap and commission are unknown. The model runs 0.5 / 1 / 2-point spreads, no commission and no swap. Intraday holds are short, but the no-stop EA held positions 47–128 h on XYZ100, so real swap would make it worse.

**History depth.**
- Tick history is 20–22 days per instrument. HL serves only the last 5,000 candles of 1m history, and no older tick history.
- DSR on 20 days of data has little power; walk-forward and the frictionless and break-even analysis carry the verdict.

**Recorder gaps.** HL tape days 17–19 and 22–25 November have recorder gaps (13–18 h recorded per day). They are split, not filled: everything is force-closed at the last price and restarted.

**HL stop triggers.** HL triggers stops on the mark price. The simulator triggers on prints (or the de-bounced mid), then fills at the adverse end of the next 100 ms. The mark is smoother than prints, but the de-bounced-mid stream, which is closer to the mark, gives the same verdict.

**Out of reach (blocked here; not worked around):** Binance futures live API, OKX and Bybit.

**REST recorder.** `scripts/record_hip3_tape.py` was written but **not run or scheduled**. The existing WebSocket recorder already captures XYZ100 and SP500 trades and BBO in `data/hl/tape`; the REST script is a fallback for when that recorder is off. Its budget is about 288 info weight per minute, and it refuses to start above 300.

## 9. Reproduce

```
python scripts/stopgrid_fetch_binance.py --start 2026-11-05 --end 2026-11-24 --extra 2026-02-05 2026-02-06 2026-08-19 2026-08-15 2026-01-10 2026-10-03
python scripts/stopgrid_run.py extract-hl --src <main checkout>/data/hl/tape
python scripts/stopgrid_run.py candles
python scripts/stopgrid_run.py sweep --workers 12            # 567 configs x 35 streams; resumable
python scripts/stopgrid_run.py sweep --workers 12 --frictionless
python scripts/stopgrid_run.py m1 --m1-root <main checkout>/data/m1
python scripts/stopgrid_run.py continuation
python scripts/stopgrid_run.py report                         # -> docs/research/stopgrid/RESULTS.md
python -m pytest tests/test_stopgrid_sim.py tests/test_stopgrid_causality.py tests/test_stopgrid_data.py
```

Raw data and run outputs stay under the git-ignored `data/stopgrid/` and `reports/stopgrid/`.
