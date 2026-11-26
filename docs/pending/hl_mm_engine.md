# Pending trial: `hl_mm_engine`, a queue-aware Hyperliquid market maker pulled on Binance's lead

A proposal for the main agent to merge into `docs/HL_EDGE.md` and to raise `apex/trials.py`. Agents never edit those files.
Research and paper only: nothing here signs, sends or cancels an order, or holds a key.

**Registered 2026-11-26, before any P&L, markout or lead-lag number was computed.** What was looked at before writing this:
the data's layout (which days and hours exist, columns, the trade `side` convention, tick sizes, median spreads and touch sizes in
one hour of 2026-11-20) and the HL dollars traded per market on the development days, which the market rule below uses. Also read
before writing it: the earlier maker results on this venue, all failures, which this design answers:
- `flow_mm`, cluster 265: −3.14 bp per dollar on the crypto majors at 1.5 bp;
- `xyz_mm`, cluster 274: −1.73 bp per dollar on 74 growth-mode markets; the 30 s markout was about −1.9 bp on every variant;
- `maker_exec_251` and HL_EDGE section 31: resting orders lose to adverse selection.

Those studies re-quoted every 5 s on 1-second quotes, so a quote could stand stale for seconds. `leadlag_mm`, cluster 273, was
registered but never read, because the PC cannot reach Binance's live feed.

## Hypothesis

A market maker on Hyperliquid can make money after maker fees if it does three things:
- prices off the HL microprice plus the part of Binance USD-M's recent move that HL has not yet followed;
- skews its quotes for inventory;
- pulls the side Binance is about to run over.

The test fills by price-time priority with conservative queue rules, at the HL order-completion floor (~200 ms). It asks whether this
holds out of sample on HIP-3 growth-mode markets (0.3 bp maker) and, separately, what maker fee the crypto majors would need.

## Markets (fixed now)

| Family | Markets | Binance twin (USD-M) | Maker / taker bp | Data |
|---|---|---|---|---|
| **A1 growth-mode HIP-3** (primary) | `xyz:NVDA`, `xyz:SILVER`, `xyz:GOOGL`, `xyz:CL`, `xyz:BRENTOIL`, `xyz:AAPL`, `xyz:TSLA`, `xyz:CRCL` | NVDA, XAG, GOOGL, CL, BZ, AAPL, TSLA, CRCL `USDT` | 0.3 / 0.9 | full rate |
| **A2 standard-fee HIP-3** | `xyz:GOLD` | XAUUSDT | 3.0 / 9.0 | full rate |
| **A3 HL core majors** | BTC, ETH, SOL, HYPE, XRP, DOGE | `<coin>USDT` | 1.5 / 4.5 | full rate |
| **B growth-mode HIP-3, 1 s tape** | `xyz:XYZ100`, `xyz:SP500` | QQQUSDT, SPYUSDT | 0.3 / 0.9 | 1-second tape |

**A1 rule.** The eight growth-mode builder markets with the most HL dollars traded on the development days in `data/fullrate`,
among those with a Binance USD-M twin:
- NVDA $248M, SILVER $122M, GOOGL $63M, CL $61M, BRENTOIL $58M, AAPL $39M, TSLA $35M and CRCL $31M over 52 recorded hours;
- SKHX, SNDK and DRAM trade more, but have no twin.

**`xyz:GOLD` is not in growth mode.** The brief listed it with the growth-mode markets. `data/hl/xyz/universe.json` and the live
`meta` (dex `xyz`, read 2026-11-26) both show no `growthMode`, and STRUCTURE_MAP §4.2 also says so. It is run at its real
3.0 / 9.0 bp.

**Fees.** HL_EDGE 11 and GROUND_TRUTH §1.1 give 0.3 / 0.9 bp for growth mode and 4.5 / 1.5 bp for the core perps, both at the base
tier. Every reading also reports the maker fee at which the net is zero.

## Data and the split

**Tier A** (`data/fullrate/hl`):
- every best bid/offer change and every trade, on HL block time (`exch_ms`), from 2026-11-19 12:00 to 2026-11-25;
- 91 recorded hours, only while the PC was up;
- it is cut into connected segments at the recorder's connect and disconnect rows;
- nothing is quoted outside a segment, and inventory is carried and marked across the hole.

**Split for tier A:**
- development: 2026-11-19 to 2026-11-22, 52 h;
- holdout: 2026-11-23 to 2026-11-25, 39 h;
- 2026-11-26 has no Binance file yet and is not used.

**Tier B** (`data/hl/tape`):
- bbo at most once a second, a 20-level book every 10 s, every trade;
- development: 2026-11-05 to 2026-11-19;
- holdout: 2026-11-20 to 2026-11-25.

**Binance.** USD-M `aggTrades` from data.binance.vision, on Binance transaction time `T`. The Binance price is a mid proxy: the mean of
the last buyer-initiated and the last seller-initiated trade prices, each no older than 1 s, else the last trade.

**Holdout opening.** The holdout is opened once, through `apex.validation.holdout.open_once("hl_mm_engine",
reports/hl_mm_holdouts_opened.txt)`, and only after the configuration has been chosen on the development days.

## Engine (math spec; code `apex/strategies/hl_mm/`)

**Units.** Prices are in the venue's quote currency; bp is 1e-4 of the reference price; the clock is the venue's ms.

**Fair value.**
- `micro = (bid·ask_sz + ask·bid_sz) / (bid_sz + ask_sz)`, from the HL best bid and offer as last seen.
- The lead gap is `g = r_bn(W) − r_hl(W)` in bp. `r_bn(W)` is the Binance mid proxy's log return over the last `W` ms as last seen;
  `r_hl(W)` is the HL mid's over the same window.
- `fair = micro · (1 + β·g/1e4) · (1 − k_inv·inv/inv_max/1e4)`, with β = 1 (0 in the controls) and `k_inv = 1.0` bp.

**Quote prices.** For the bid:
- `bid = min(round_down(fair·(1 − e/1e4)), best_bid + tick·[spread ≥ 3 ticks], best_ask − tick)`, where `e` is the minimum edge to
  fair at which the quote may rest;
- so the quote joins the touch or improves it by one tick when fair supports it, and backs off behind the touch when fair does not;
- the ask is the mirror;
- the tick is read from the recorded prices (the venue's five significant figures; GROUND_TRUTH §1.1).

**Pulls.** While `g ≥ θ` the ask is not quoted; while `g ≤ −θ` the bid is not quoted.

**Size.** $5,000 a side on BTC and ETH and $2,000 elsewhere. Partial fills are allowed. The $10 venue minimum is never binding.

**Inventory and risk.**
- `|inv| ≤ inv_max = 4` quote sizes. At the cap, only the reducing side is quoted.
- A loss limit trips at 50 bp of `inv_max` notional in a UTC hour, or 150 bp in a UTC day. A trip cancels both quotes and flattens at
  the touch, paying the taker fee plus one full spread on any quantity past the displayed touch size. Quoting stops to the end of
  the hour or the day.
- A quote stream silent for more than 2 s (5 s on tier B) pulls both sides. A stale Binance price (no trade for 2 s) sets `g = 0`.

**Re-quoting.** A side is re-sent only when its target price differs from the working one, or when it should be pulled.

**Latency.** All three delays are in venue time:
- an HL event is seen `π_hl = 100` ms after its block time;
- a Binance trade is seen `π_bn = 10` ms after `T`;
- an action, place or cancel, takes effect `L = 200` ms after the decision.

HL processes cancels and post-only orders before IOC orders inside a block. So an action that is in effect by a block's time acts
before that block's trades.

**Fill rule (pessimistic queue, price-time priority).** For a resting bid at `p`; the ask is the mirror:
1. **Joining.** At its effective time, the queue ahead is the larger of the displayed size at `p` just before and just after it,
   so a same-block joiner counts as ahead. A price better than the touch has queue 0. A price behind the touch has an unknown queue
   (∞) until `p` becomes the touch; then the queue is the whole displayed size at that moment.
2. **Trades at `p`** consume the queue ahead first. Only the excess fills us, partially if smaller than our size.
3. **Trades through `p`** (a sell printing below `p`) fill us in full at `p`.
4. **The book crossing us.** The best ask at or below `p` is treated as a full fill at `p`: a seller would have hit us. Fills that are
   bad for us are assumed whenever plausible; good fills need the queue to be seen consumed.
5. **Shrinking display.** A displayed size at `p` that shrinks without trades never moves us forward, except that the queue ahead is
   capped at the displayed size.
6. **Post-only rejection.** A post-only order that would cross at its effective time is rejected, not filled.

**Cost and P&L.**
- Every fill pays the maker fee on its notional.
- Inventory is marked to the HL mid.
- At each UTC day's end in the record, inventory is flattened at the touch with the taker fee, as on a trip.

**Markouts.** `m_h = s·(mid(t+h) − p)/p·1e4` bp at h = 1, 5, 30 and 60 s, with `s` = +1 for a buy. `mid` is the HL mid in effect
at `t+h` on the venue clock.

## Grid and controls (fixed now)

**Grid: 18 configurations per family.**
- edge `e` ∈ {0.0, 0.3, 1.0} bp;
- pull threshold `θ` ∈ {1.0, 2.0, 4.0} bp;
- lead window `W` ∈ {200, 500} ms.

**Controls, run on the same days.**
- **`no_lead`.** The same quoter with β = 0 and no pulls, at each `e`.
- **`random_pull`.** β = 0, with the lead variant's own pull intervals per side moved to random times. Each interval is shifted by
  one uniform circular offset within its segment, so the count and the durations are kept and the timing is destroyed. Five draws,
  averaged; seeds fixed.

## Selection, statistics and the bar

**Selection.** One configuration per family: the one with the largest development net P&L summed over the family's markets, at
the base latency. The holdout runs only that configuration and its two controls.

**Statistics.**
- The unit is the market-hour: net P&L in $, and in bp of the hour's filled notional.
- DSR comes from `apex.fund.benchmark_certifier.compute_psr_dsr` on the family's hourly net P&L, with `n_trials` =
  `apex.trials.REGISTRY_TRIALS` + 72 (4 families × 18), never a literal copy of the count.
- PBO is `apex.validation.overfit.pbo_cscv` on the development matrix of hourly net P&L (hours × 18 configurations).

**The bar, per family. A1 is the primary verdict.** A pass needs all of:
1. **Development.** Net P&L after fees > 0 with t ≥ 2 over market-hours.
2. **Development.** It beats `no_lead` and `random_pull`, each paired by market-hour with t ≥ 2.
3. **Development.** It is still net > 0 at `L = 300` ms.
4. **Development.** PBO < 0.5.
5. **Holdout.** Net > 0 with t ≥ 2 over market-hours; beats `no_lead` paired with t ≥ 2; net > 0 at `L = 300` ms.
6. **Holdout.** DSR > 0.90.

**Reported, never gates:**
- markouts at 1, 5, 30 and 60 s, gross and net of the maker fee;
- fills per hour and filled notional;
- orders and cancels per fill (the venue's address-based request budget is not in the repo; GROUND_TRUTH §8);
- inventory use, trips, each market;
- the break-even maker fee;
- latency `L` ∈ {100, 200, 300, 500} ms; `π_hl` ∈ {50, 250} ms; the Binance clock shifted ±50 ms.

**Measurement registered with the trial (no gate).** The HL-vs-Binance lead per market:
- the cross-correlation of 50 ms mid returns at lags of −1,000 to +1,000 ms, with the peak lag;
- the share of HL mid moves of 1 bp or more that a same-direction Binance move of 1 bp or more preceded within 500 ms.

**Fidelity stated now.**
- Tier A has the top of book at every change but no depth, so a quote behind the touch can only fill on a trade through it.
- Tier B has quotes thinned to one a second. The trades are complete, but the queue at joining is up to 1 s stale and fast
  re-pricing is invisible, so a tier B pass needs the full-depth Tokyo tape to confirm it.
- The recorded L2 book is 10 s apart on the main tape, not the 30 s the brief feared. It is not used in the fill rule, because
  mixing it with the full-rate stream would mix two recorders' receipt paths. The rule is built to need only the best bid and offer
  plus trades.
- Neither tier shows HL's queue order, hidden cancels or our own market impact. The server collector (`scripts/collect_venue_tape.py`,
  `l2Book` and `trades`) is what can measure the real queue.

**What a pass earns.** A paper-shadow forward run of `scripts/run_hl_mm_paper.py` on the Tokyo server, scored at 28 days. Not capital.

**Trial count.** Proposal: **+1 cluster** (`hl_mm_engine`, four readings). Inside the study, DSR is deflated by REGISTRY_TRIALS + 72.

## Result (2026-11-26, development days; appended after the run, rules above unchanged)

**FAIL on every family. The holdout was not opened.** Development fails bar item 1 everywhere, so the holdout stays clean for a
re-registered variant. Full report: [docs/research/mm/REPORT.md](../research/mm/REPORT.md).

**Changes made after the registration commit, before or while reading development.** None alters a registered rule:
- The engine's own equity check used cash it had already updated against inventory it did not yet know of. It tripped the loss
  limit on the first fill. Fixed before any reported run.
- The engine now learns of a fill or a rejection `π_hl` later, as registered, instead of at once.
- A missing Binance day skips the market-day, so a lead variant never runs silently without its lead. No day was missing.
- The diagnostic queue models, extra edges and clock shift in REPORT §4 are post-hoc and never gate.

| Family | Chosen (e, θ, W) | Net $ | t | bp/fill | Break-even maker | vs `no_lead` t | vs `random_pull` t | L = 300 ms | PBO | DSR |
|---|---|---|---|---|---|---|---|---|---|---|
| A1 growth HIP-3 | 1.0, 1, 500 | −2,384 | −8.86 | −0.72 | −0.42 | **3.96** | **3.65** | −2,858 | 0.64 | 0 |
| A2 gold | 1.0, 2, 500 | −413 | −3.92 | −4.15 | −1.15 | 0.34 | 0.31 | −417 | 0.90 | 0 |
| A3 HL core | 1.0, 1, 500 | −3,878 | −7.85 | −2.34 | −0.84 | 0.79 | 0.76 | −3,874 | 0.37 | 0 |
| B XYZ100/SP500 (1 s) | 1.0, 4, 500 | −2,918 | −12.45 | −0.70 | −0.40 | −0.81 | −0.80 | −2,947 | 0.01 | 0 |

**The Binance lead is real.**
- On venue clocks it leads by 200–250 ms (500 ms on BTC and GOLD).
- On growth-mode HIP-3 it cuts adverse selection by about 0.33 bp a fill against both controls.
- The remaining gross loss of −0.42 bp a fill on HIP-3 (−0.84 bp on the majors) is below any fee tier Hyperliquid publishes.
- Being always first in line, and a 50 ms latency, also fail; see REPORT §4.

**Trial count.** Proposal: **+1 cluster** (320 → 321). Inside the study, DSR was deflated by REGISTRY_TRIALS + 72.
