# Study 2: liquidation cascades, forced flow and a forward liquidation map

Cluster `ineff-cascades-2026-11-26`. Research and paper only. Read-only public data, no keys, no orders.

**Registration:** [docs/pending/inefficiency_liquidation_cascades.md](../../pending/inefficiency_liquidation_cascades.md), committed in `dc89bb4a` before any event was detected.

**Code:**
- [apex/strategies/cascade_study.py](../../../apex/strategies/cascade_study.py): pure maths.
- [apex/strategies/liq_map.py](../../../apex/strategies/liq_map.py): pure maths.
- [apex/strategies/inefficiency_data.py](../../../apex/strategies/inefficiency_data.py): I/O.
- [scripts/inefficiency_cascades.py](../../../scripts/inefficiency_cascades.py): runner.
- [scripts/hl_liq_map.py](../../../scripts/hl_liq_map.py): liquidation map.
- [tests/test_inefficiency_studies.py](../../../tests/test_inefficiency_studies.py): tests.

**The liquidation map is for positioning and liquidity provision only.** Pushing price into a cluster to trigger it is manipulation and is out of scope.

## Verdict

| Hypothesis | Result | Verdict |
|---|---|---|
| H1: forced flow overshoots and reverts | **No.** On HL, cascades **continue** over 10 s to 1 min. In the holdout fr_10s was +3.8 bp (t 3.9) and fr_60s +11.9 bp (t 2.7); against vol-matched random times the gaps were +3.9 bp (t 3.7) and +10.6 bp (t 2.8). There is no reversion at 5 or 30 min on either venue. On Binance, development showed a −3.5 bp 10 s "reversion", which is consistent with last-trade bounce. It flipped to +2.7 bp in the holdout. | **Fails.** This agrees with C244 ("cascades CONTINUE"), now also at second resolution. |
| H2: hit-side depth collapses and recovers | Yes, but modestly. Depth within 10 bp falls to 0.72–0.81 of baseline at the event and 0.75 after 10 s. It is back to 0.9 within 1–5 min (median 45 s back to 80 %). Random times stay at 0.97–0.99. | Real and descriptive. It is short and shallow, and gives no edge on its own. |
| H3: resting limits at k × ATR into cascades | The development pick for HL (`k10_H60_armed`, 9 fills) had **0 holdout fills**. The Binance pick (`k3_H60_armed`) made **57 fills at −48.5 bp each net (−$2,751; gross −42 bp), t −1.0.** On the 1-minute-bar long window (21 k events, 2024–2026), the armed LP is negative in 15 of 18 cells, and in all 9 holdout cells. | **Fails.** Adverse selection: the order fills when the cascade has further to run. |
| H4: liquidation clusters predict cascade locations | The map is built and snapshotted hourly. The forward window so far is hours (section 6). | **Undecided.** The sample is far too short, as registered. |

**Nothing here earns a paper-shadow sleeve.**

What is real and usable:
- **The continuation itself.** It is a taker effect of a few bp at 10–60 s. It is smaller than a taker round trip at base fees (9 bp on HL) and roughly equal to one at production fees (5.1 bp). It would need its own registration, at a latency of ≤ 250 ms. See section 7.
- **The map**, as a risk overlay for APEX's own stops.

## 1. Data

| Venue | Source | Development (2026-11-05 → 11-16) | Holdout (2026-11-17 → 11-26) |
|---|---|---|---|
| HL | recorded tape: trades, `bbo` (≤ 1/s), `book` (20 levels), `ctx` (60 s OI) | 285 recorded hours; 18.0 M trades over 10 coins | 191 recorded hours (gaps 11-17 → 11-19 and 11-21 → 11-25), 6.5 M trades; 11-26 ends 06:50 UTC |
| Binance USD-M | `aggTrades`, trade by trade; `metrics` (5 min OI) | 288 hours, 86 M trades | 240 hours, 79 M trades |
| Binance 1 m bars (`data/m1`) | **lower fidelity** | 2024-01 → 2025-06 | 2025-07 → 2026-09 |

**Coins:** BTC, ETH, HYPE, SOL, ZEC, XRP, NEAR, ENA, DOGE, SUI. The long window uses BTC, ETH, SOL, XRP, DOGE, ADA, AVAX, LINK, SUI and BNB.

**Facts about the data that matter:**
- **HL `book` snapshots come about every 30 s per coin, not every 10 s** (BTC on 2026-11-20 has 2,505 snapshots a day). Depth is read with a 45 s staleness limit.
- **Binance has no quotes in the archive.** Its "price" is the last trade, so a 10 s forward return there includes bid-ask bounce. HL uses the `bbo` mid and has no bounce.
- **Tape gaps** are split, never filled. A forward return whose price is more than 30 s old is dropped. That is why HL holdout forward returns have n < events: for example, 244 of 319 at 10 s.

## 2. Method (as registered)

**Events.**
- An event is |r60| ≥ z · σ60 together with V60 ≥ m · Vmed, on a 1 s grid labelled by the second's end.
- σ60 and Vmed are trailing 24 h figures known at t − 60 s, with at least 12 h of data required.
- After an event, the coin is blocked for 30 min.
- Detection is at t + 250 ms.
- OI is a label only: an event counts as OI-confirmed when OI falls ≥ 0.3 % from the reading before t − 60 s to the reading after t + 60 s.

**Forward return.** fr_h = D · ln(P(t_d + h) / P(t_d)), where D is the event's direction. A positive value means continuation.

**Controls.**
- C1: 20 random seconds per event. They are matched to the event's quintile of pre-event 30 min realised volatility, lie ±12 h from it and at least 30 min from any event, and are signed by their own r60.
- C2: the same size of move on ordinary volume.

**Statistics.** t-statistics are taken across days (the clustering unit).

**LP.**
- Re-peg every 10 s. A buy rests at mid · e^(−kA) and/or a sell at mid · e^(+kA), where A is the trailing 60 min mean 1 min ln(high/low).
- An order is live after 250 ms. Size is $10 k.
- **Queue rule:** only prints *strictly through* the limit, after the order is live, fill it, at the limit price, in proportion to the through-notional.
- The exit is a taker H later, at the opposite quote (HL `bbo`; Binance last trade ± 1–3 bp), plus 1–3 bp of extra slippage.
- HL funding is charged when an exit crosses an hour.
- Fees:

  | Tier | HL maker / taker (bp) | Binance maker / taker (bp) |
  |---|---|---|
  | BASE | 1.5 / 4.5 | 2.0 / 5.0 |
  | PRODUCTION | 0.34 / 2.55 | 1.0 / 3.0 (Binance UNVERIFIED) |

## 3. H1: what follows a cascade (fr in bp; t across days)

### HL (`bbo` mid)

| Set | n events | fr 10 s | fr 1 min | fr 5 min | fr 30 min |
|---|---|---|---|---|---|
| Development z5 m5 | 531 | +0.9 (t −0.0) | +1.6 (t 0.3) | +2.7 (t 0.7) | +13.4 (t 0.7) |
| Development z8 m5 | 158 | +6.2 (t 1.8) | +4.2 (t 1.2) | +7.9 (t 1.0) | −3.7 (t −2.0) |
| Development, up cascades (squeezes) | 242 | +0.3 | +4.0 | **+10.1 (t 2.4)** | +12.9 |
| Development C1 (vol-matched random) | 10,588 | +0.0 | −0.0 | −0.2 | −0.8 |
| **Holdout z5 m5** | 319 | **+3.8 (t 3.9)** | **+11.9 (t 2.7)** | −2.9 (t −0.5) | +8.9 (t −1.0) |
| Holdout, OI-confirmed | 67 | +10.1 (t 2.9) | **+34.3 (t 3.6)** | +7.4 | +41.6 |
| Holdout event − C1 | 10 days | **+3.9 (t 3.7)** | **+10.6 (t 2.8)** | −0.4 | −13.4 (t −0.9) |
| Holdout C1 | 5,020 | +0.0 | −0.2 | −0.5 | +0.2 |

### Binance (last trade)

| Set | n events | fr 10 s | fr 1 min | fr 5 min | fr 30 min |
|---|---|---|---|---|---|
| Development z5 m5 | 551 | −3.5 (t −2.0) | −2.3 (t −0.7) | −1.2 (t −0.5) | +11.3 (t 0.8) |
| Development, down cascades | 316 | −2.7 (t −2.5) | −3.5 (t −2.5) | −6.1 (t −1.5) | +19.1 (t 1.1) |
| Development event − C1 | 12 days | −4.3 (t −2.0) | −2.1 | −1.3 | +11.0 |
| **Holdout z5 m5** | 472 | +2.7 (t 1.4) | +6.0 (t 0.9) | −1.6 (t 0.0) | −0.2 (t −0.3) |
| Holdout, OI-confirmed | 135 | +5.6 | +16.6 | +15.3 | +45.8 |
| Holdout event − C1 | 9 days | +2.7 (t 1.5) | +4.9 (t 0.9) | +0.9 | −2.7 |

**Long window, 1 m bars (lower fidelity)**, z5 m5, 10 coins.

| Window | n events | fr 1 min | fr 5 min | fr 30 min |
|---|---|---|---|---|
| Development | 10,163 | −3.3 (t −2.4) | −1.3 (t −0.1) | −0.1 (t −0.2) |
| Holdout | 10,999 | −1.9 (t −1.2) | −2.6 (t −0.9) | +1.5 (t −1.4) |

z8 has 2,365 events in development and 2,875 in the holdout.

The −3 to −8 bp at 1 min on bars is the bar-close artefact: the event bar closes on the extreme print, and a bar close is a last trade (stop-grid report §6).

**What this says.**
- On the tape with real quotes, a detected cascade keeps going for 10–60 s, and harder when OI confirms liquidations: +34 bp at 1 min on 67 holdout events.
- It does not reverse on average at 5 or 30 min. The 30 min means are large but are dominated by a few days, and their day-t is about 0.
- C2 (a large move on ordinary volume) almost never happens: 14 events in development, 3 in the holdout. In these coins, large one-minute moves are volume events, so C2 cannot separate "forced" from "large".

## 4. H2: depth (HL `book`, hit side)

Medians of depth relative to the [t − 10 min, t − 1 min] baseline.

| Band | Set | n | at t | +10 s | +30 s | +1 min | +5 min | +30 min | seconds to 80 % |
|---|---|---|---|---|---|---|---|---|---|
| 10 bp | events, development | 531 | 0.72 | 0.75 | 0.77 | 0.82 | 0.93 | 0.97 | 45 |
| 10 bp | events, holdout | 216 | 0.81 | 0.75 | 0.92 | 0.90 | 1.03 | 0.95 | 46 |
| 10 bp | C1, development | 5,304 | 0.97 | 0.98 | 0.99 | 0.99 | 1.00 | 1.01 | (rarely below 80 %) |
| 25 bp | events, development | 531 | 0.82 | 0.84 | 0.83 | 0.87 | 0.94 | 0.98 | 48 |

The book thins by a fifth to a quarter near the touch and refills within about a minute. That is faster than the 30 s snapshot cadence can resolve well.

## 5. H3: liquidity provision into cascades

### Development grid

Shown at the PRODUCTION tier: fills, net bp per fill, and Sharpe. The BASE tier is 3.1 bp (HL) / 4.0 bp (Binance) worse per fill.

| Variant | HL fills | HL net bp | HL Sharpe | Binance fills | Binance net bp | Binance Sharpe |
|---|---|---|---|---|---|---|
| k3 H1 min always | 1,025 | −7.0 | −11.8 | 483 | −4.7 | −5.4 |
| k3 H1 min armed | 99 | −0.7 | −2.2 | 72 | **+5.4** | **6.7** |
| k3 H30 min always | 713 | −8.0 | −11.2 | 367 | −2.8 | −2.2 |
| k6 H1 min armed | 20 | +12.5 | 8.2 | 19 | +5.2 | 2.2 |
| k6 H5 min armed | 19 | −55.9 | −4.2 | 19 | −63.8 | −5.4 |
| k10 H1 min armed | **9** | **+39.1** | **8.2** | 3 | −5.6 | −1.5 |
| k10 H30 min always | 33 | −2.3 | −1.2 | 20 | +1.3 | 0.5 |

The full 36-cell grid is in `reports/inefficiency/cascades_dev.json`.

**Always-on rests lose net in 17 of 18 cells across both venues.** The exception is Binance k10 H30 min, at +1.3 bp on 20 fills. Gross P&L before fees runs from −15 to +7.5 bp per fill, and is −1.5 to −15 bp in most HL cells: adverse selection.

The armed cells that look good are tiny samples. The registered rule selects the best development Sharpe, so it picked a 9-fill cell on HL.

PBO (CSCV, 16 hourly blocks) was 0.27 on HL and 0.67 on Binance.

### Holdout, opened once

The opening is recorded in `reports/inefficiency_holdouts_opened.txt`.

| Venue, variant | Fills | Net bp/fill | Gross bp | P&L $ | t (days) | PSR | DSR (n = 356) |
|---|---|---|---|---|---|---|---|
| HL `k10_H60_armed`, PRODUCTION | **0** | — | — | 0 | — | 0 | 0 |
| HL, same at 1 s latency | 3 | −0.0 | +5.2 | +25 | 0.9 | | |
| Binance `k3_H60_armed`, PRODUCTION | 57 | **−48.5** | −42.1 | **−2,751** | −1.0 | 0.06 | 0.01 |
| Binance, same at BASE / ×2 cost / 1 s latency | 57 / 57 / 61 | −51.5 / −55.0 / −48.4 | | −2,919 / −3,112 / −2,923 | | | |
| Binance armed at C1 times (control) | 9 | +0.5 | +6.9 | +5 | | | |

**Every pass condition fails:**
- 0 and 57 holdout fills, against the 100 required.
- Net P&L negative.
- DSR 0.01.
- PBO 0.67 on Binance.
- The control (armed at random vol-matched times) did better than the real armed rule.

**Long window, armed LP on 1 m bars** (lower fidelity; buy below / sell above after a z5 m5 bar event, PRODUCTION fees on Binance). The holdout is negative in all 9 k × H cells, from −1.0 to −44.6 bp per fill. Development is negative in 6 of 9. The only positive development row, k10, at +2.5 to +7.7 bp (361 fills), turns −1.7 to −44.6 bp in the holdout (572 fills).

**Why it fails.** The continuation in section 3 is exactly what a resting order against a cascade is selling into. The order fills only when price trades through it, and the data say the move has further to run when that happens. The queue rule here is conservative: no fill at the limit price, no fill before the order is live. A looser rule would book more fills of the same kind.

## 6. H4: forward liquidation map

**Built.** [scripts/hl_liq_map.py](../../../scripts/hl_liq_map.py) works as follows:
- It reads the addresses in the last 24 h of the recorded tape (buyer and seller of each trade) on the 10 coins.
- It keeps the top 2,000 by notional. Each `clearinghouseState` is read through `apex.ratelimit` at research priority, sharing the live machine's budget via `APEX_RATELIMIT_DIR`. One snapshot takes about 5 minutes.
- Per coin, it sums notional into 0.25 % liquidation-price bins out to ±15 % of the mark.
- It writes `state/liq_map/<UTC>.json.gz`, which is gitignored. **No addresses are stored.**

**First snapshot (2026-11-26 06:52 UTC).**

| | Value |
|---|---|
| Addresses read | 2,000 of 2,000 |
| Open positions | 8,969 |
| BTC | $370 M long / $567 M short covered; $202 M / $91 M of it with a liquidation price within ±15 % |
| ETH | $155 M long / $197 M short covered |
| Largest BTC long cluster within 5 % | $16.7 M at 57,548 (−4.9 %) |
| Largest BTC short cluster within 5 % | $4.5 M at 63,295 (+4.6 %) |

**Forward test.** The rule is a hit when price reaches the map level and travels 0.5 % further within 10 min. It is compared with the mirrored level and with a random empty bin, out of sample only.

**Forward result so far (`scripts/hl_liq_map.py evaluate`, 2026-11-26 07:24 UTC).**

| | Value |
|---|---|
| Snapshots | 1 |
| Forward window | **0.52 hours** |
| Snapshot-coin-sides | 14 (registered minimum: 30, with ≥ 24 h horizons) |
| Map levels reached | 0 of 14 |
| Mirrored levels reached | 0 |
| Random empty bins reached | 3 of 14 (21 %; random bins can sit next to the mark) |

**Undecided, as registered.** Half an hour cannot test a 24-hour horizon. The loop keeps writing one snapshot an hour at HH:40 while it runs. Here it was a session background job, so it stops with the session.

**To get a verdict:**
- Run `python scripts/hl_liq_map.py snapshot --loop --hours 720` from an always-on host, with `APEX_RATELIMIT_DIR` on the live budget. Each snapshot costs about 4,000 weight over 5 minutes.
- Run `evaluate` after at least 14 days: 10 coins × 2 sides × about 300 snapshots, well past the 30-row minimum.
- Every snapshot is scored only on 1-minute bars that open after it.

## 7. What would be worth a registration next (not done here; Lane A only)

1. **Cascade continuation, taker, HL.**
   - Signal: z5 m5 on the 1 s grid. Enter in D at t + 250 ms and exit at +60 s.
   - What the holdout suggests: about +12 bp gross at 1 min, against a taker round trip of 5.1 bp (PRODUCTION) or 9 bp (BASE), plus spread.
   - The OI-confirmed subset suggests more, but OI is known only after t + 60 s (`ctx` every 60 s). As used here it is a label and would have to become a causal input.
   - This is a fresh hypothesis, suggested by this holdout. It needs a new registration and a fresh forward window. These numbers cannot be reused.
2. **The liquidation map as an overlay for APEX's own exchange stops** (`exch_stops`, 20 % from the mid): avoid parking stops just beyond a large public cluster. That needs no alpha claim, only the forward hit-rate from H4.

## 8. Caveats

- The tape covers 22 days, the holdout 191 HL hours. These are short windows: an absence of edge here is evidence, but a positive cell would not have been.
- Binance has no quote history in the archive, so its forward returns use the last trade.
- Book snapshots are about 30 s apart.
- The HL ctx OI is sampled every 60 s, so a 0.3 % OI drop is coarse.
- The PRODUCTION Binance fee is an unverified assumption. Fees do not change any verdict: the gross P&L is already negative where it matters.
