# Hyperliquid market making with a Binance lead: `hl_mm_engine` report (2026-11-26)

**Verdict: FAIL on all four families. The holdout was not opened. There is no paper book and no capital.**

The registered quoter loses on every market, and at every fee tier Hyperliquid publishes, once fills follow price-time priority with a
conservative queue and the ~200 ms order floor. The Binance lead is real: on growth-mode HIP-3 it removes about a third of the adverse
selection, with paired t of about 4 against both controls. But what is left is larger than the half-spread a maker at HL's one-tick
touch can earn. Volume does not fix this. Even a zero maker fee leaves the gross loss.

- Registration: [`docs/pending/hl_mm_engine.md`](../../pending/hl_mm_engine.md), committed in `40c481c6` before any P&L, markout or lead-lag
  number was computed. Results are appended there too.
- Code: `apex/strategies/hl_mm/`:
  - `policy`: the pure quoting function;
  - `risk`: inventory and loss limits, the kill switch;
  - `sim`: the queue-aware event simulator;
  - `lead`: the Binance mid proxy, the lead gap and the lead-lag measurement;
  - `data`: every loader and cache;
  - `study`: grid, controls, statistics;
  - `paper`: the live adapter.
- Paper runner: `scripts/run_hl_mm_paper.py`.
- Tests: `tests/test_hl_mm.py`, 34 tests, offline.

## 1. What was tested

| Family | Markets | Maker / taker (base tier) | Data | Connected market-hours (development) |
|---|---|---|---|---|
| **A1** growth-mode HIP-3 (primary) | xyz: NVDA, SILVER, GOOGL, CL, BRENTOIL, AAPL, TSLA, CRCL | 0.3 / 0.9 bp | every quote change + every trade | 222.6 (27.8 h × 8) |
| **A2** standard-fee HIP-3 | xyz:GOLD (**not** in growth mode: `universe.json` and live `meta`) | 3.0 / 9.0 | same | 27.8 |
| **A3** HL core | BTC, ETH, SOL, HYPE, XRP, DOGE | 1.5 / 4.5 | same | 167.0 |
| **B** growth-mode HIP-3, 1 s tape | xyz:XYZ100, xyz:SP500 | 0.3 / 0.9 | 1 s quotes, all trades | 547.8 |

**The Binance twin.** Each market's Binance twin is the USD-M perp: `XAGUSDT` for silver, `CLUSDT` for crude, `BZUSDT` for Brent,
`QQQUSDT` for XYZ100, `SPYUSDT` for SP500, and so on. Its `aggTrades` come from data.binance.vision, about 0.5 GB cached in
`data/hl_mm/binance`.

**Data quality.** The PC's recorder dropped its socket hundreds of times. 2026-11-20 alone has 474 reconnects, and only 7.6 of its
23.5 hours are connected. Everything is cut into connected segments, and nothing is quoted or filled outside them.

**The quoter.**
- Fair value is the HL microprice plus the part of Binance's move over the last `W` ms that HL has not yet followed, minus an
  inventory skew.
- Each side joins or pennies the touch when fair value leaves at least `e` bp of edge; otherwise it leans back behind the touch.
- It pulls the side Binance is about to run over when the gap passes `θ`.
- Inventory is capped at 4 quote sizes; quotes are $2,000 a side, or $5,000 on BTC and ETH.
- Loss limits trip at 50 bp of the inventory cap's notional per hour and 150 bp per day. A trip cancels, flattens as a taker and
  stands the quoter down to the end of the hour or day.

**Latency.**
- An HL event is seen 100 ms after its block, and a Binance trade 10 ms after its `T`.
- Every place or cancel takes effect 200 ms after the decision.
- An action that is in effect by a block's time acts before that block's trades: HL runs cancels and post-only orders before IOC
  orders within a block.

**Fill rule (pessimistic queue).**
- Joining at the touch puts us behind the whole displayed size, and a same-block joiner counts as ahead.
- A trade at our price must eat the queue ahead before it fills us.
- A trade through our price, or the opposite touch reaching our price, fills us in full.
- Displayed size that shrinks without trades never moves us forward, except that the queue is capped at what is displayed.
- So good fills need evidence, and bad fills are assumed whenever the data allows.

**Grid and controls.**
- The grid has 18 configurations: `e` ∈ {0, 0.3, 1.0} bp, `θ` ∈ {1, 2, 4} bp, `W` ∈ {200, 500} ms.
- One configuration is chosen per family, on development net P&L.
- `no_lead` is the same quoter with no Binance input.
- `random_pull` moves the chosen run's own pull intervals to random times (5 draws).

## 2. Binance's lead over HL (registered measurement, development days)

| Market | Peak lag (Binance first) | Peak corr. of 50 ms returns | Corr. at 0 / +100 ms | HL ≥ 1 bp moves preceded by Binance within 500 ms |
|---|---|---|---|---|
| BTC | 500 ms | 0.149 | 0.030 / 0.048 | 47 % |
| ETH | 250 ms | 0.169 | 0.031 / 0.052 | 59 % |
| SOL | 250 ms | 0.113 | 0.039 / 0.052 | 58 % |
| HYPE | 250 ms | 0.135 | 0.032 / 0.071 | 50 % |
| XRP | 250 ms | 0.145 | 0.044 / 0.059 | 65 % |
| DOGE | 250 ms | 0.109 | 0.039 / 0.050 | 43 % |
| xyz:NVDA | 250 ms | 0.163 | 0.021 / 0.035 | 55 % |
| xyz:SILVER | 250 ms | 0.080 | 0.022 / 0.031 | 55 % |
| xyz:GOOGL | 250 ms | 0.140 | 0.014 / 0.016 | 54 % |
| xyz:CL | 200 ms | 0.112 | 0.014 / 0.025 | 55 % |
| xyz:BRENTOIL | 250 ms | 0.115 | 0.012 / 0.017 | 57 % |
| xyz:AAPL | 250 ms | 0.175 | 0.015 / 0.000 | 56 % |
| xyz:TSLA | 200 ms | 0.168 | 0.015 / 0.022 | 45 % |
| xyz:CRCL | 250 ms | 0.172 | 0.026 / 0.038 | 54 % |
| xyz:GOLD | 500 ms | 0.110 | 0.018 / 0.025 | 33 % |
| xyz:XYZ100 (1 s tape) | 800 ms | 0.038 | 0.016 / 0.021 | 12 % |
| xyz:SP500 (1 s tape) | 900 ms | 0.034 | 0.014 / 0.015 | 8 % |

**The lead is real, and it agrees with the brief's 0–470 ms.**
- On venue clocks (HL block time against Binance `T`), Binance leads by 200–250 ms on almost every full-rate market, including the
  HIP-3 commodities and stocks against Binance's TradFi perps.
- The correlation is near zero at lag 0 and peaks sharply at +250 ms. That is about HL's own order-to-block floor, so the fastest
  HL takers trade on Binance's move a block or three later.

**Caveat.** The two venue clocks were not cross-checked here. If part of the 250 ms were a clock offset, the lead would be shorter
than it looks. Section 4 (`clk+200`) shows what that would cost.

On the 1 s tape the lead is blurred: peak correlation 0.03–0.04.

## 3. Results on the development days (registered bar)

The base case is L = 200 ms, π_hl = 100 ms, the registered queue and base-tier fees. "bp/fill" is net P&L over filled notional,
including the maker fee, inventory marking, trips and flattening. "Break-even maker" is the maker fee at which the net would be zero.

| Family | Chosen | Net $ | t (market-hours) | bp/fill | Break-even maker | vs `no_lead` (paired t) | vs `random_pull` (paired t) | L = 300 ms | PBO |
|---|---|---|---|---|---|---|---|---|---|
| A1 growth HIP-3 | e 1.0, θ 1, W 500 | **−2,384** | −8.86 | **−0.72** | **−0.42 bp** | +$799 (**3.96**) | +$748 (**3.65**) | −2,858 | 0.64 |
| A2 gold (standard) | e 1.0, θ 2, W 500 | −413 | −3.92 | −4.15 | −1.15 | +$20 (0.34) | +$19 (0.31) | −417 | 0.90 |
| A3 HL core | e 1.0, θ 1, W 500 | −3,878 | −7.85 | −2.34 | −0.84 | +$161 (0.79) | +$149 (0.76) | −3,874 | 0.37 |
| B XYZ100/SP500, 1 s | e 1.0, θ 4, W 500 | −2,918 | −12.45 | −0.70 | −0.40 | −$87 (−0.81) | −$86 (−0.80) | −2,947 | 0.01 |

**Every family fails bar item 1** (net > 0). DSR is 0 everywhere. A1 passes item 2: it beats both controls. That is the one positive
finding, and it is not enough.

**Markouts.** Weighted by notional, in bp, with + good for us. "Capture" is the edge against the mid at the moment of the fill.

| Family | Variant | Capture | 1 s | 5 s | 30 s | 60 s |
|---|---|---|---|---|---|---|
| A1 | chosen | −0.12 | −0.38 | −0.42 | −0.49 | −0.47 |
| A1 | `no_lead` | −0.28 | −0.72 | −0.77 | −0.80 | −0.76 |
| A1 | `random_pull` | −0.29 | −0.73 | −0.78 | −0.82 | −0.81 |
| A3 | chosen | −0.21 | −0.75 | −0.88 | −1.10 | −0.94 |
| A3 | `no_lead` | −0.28 | −1.04 | −1.24 | −1.26 | −1.17 |
| A2 | chosen | −0.15 | −0.68 | −0.77 | −0.75 | −0.69 |
| B | chosen | +0.22 | −0.22 | −0.36 | −0.37 | −0.39 |

**Why it loses.**
- Of the filled notional, 96–99 % fills because the level was taken out: "cross" 48–74 %, "through" 25–48 %.
- Only 1–4 % fills by the queue in front being consumed. HL's touch is one tick wide on these books, and the displayed size is many
  times a $2,000 quote.
- So a new joiner is filled mostly when the price is about to move through it.
- The lead pulls the quote out of the way of about half of those moves (1 s markout −0.72 → −0.38 bp on A1), but not the rest.

### $/day per market, at the registered size

These are per 24 connected hours, on the development days. The loss limits capped many days: a trip on 17 of 32 A1 market-days and
on 22 of 24 A3 market-days. Without the limits, the loss would be larger.

| Market | Fills / h | Notional / h | bp/fill | Break-even maker | $ / 24 h |
|---|---|---|---|---|---|
| xyz:AAPL | 71 | $134k | −0.27 | +0.03 | **−85** |
| xyz:BRENTOIL | 85 | $167k | −0.48 | −0.18 | −192 |
| xyz:CL | 80 | $158k | −0.56 | −0.26 | −214 |
| xyz:TSLA | 63 | $119k | −0.72 | −0.42 | −206 |
| xyz:GOOGL | 87 | $166k | −0.71 | −0.41 | −283 |
| xyz:NVDA | 74 | $135k | −1.03 | −0.73 | −335 |
| xyz:CRCL | 66 | $127k | −1.19 | −0.89 | −363 |
| xyz:SILVER | 92 | $180k | −0.88 | −0.58 | −378 |
| xyz:GOLD (3 bp maker) | 18 | $36k | −4.15 | −1.15 | −356 |
| BTC ($5k quotes) | 30 | $142k | −2.58 | −1.08 | −878 |
| ETH ($5k quotes) | 31 | $147k | −2.44 | −0.94 | −860 |
| SOL | 36 | $72k | −2.27 | −0.77 | −393 |
| HYPE | 55 | $108k | −1.53 | −0.03 | −397 |
| XRP | 40 | $80k | −2.04 | −0.54 | −389 |
| DOGE | 23 | $46k | −3.82 | −2.32 | −426 |
| xyz:SP500 (1 s) | 39 | $72k | −0.66 | −0.36 | −115 |
| xyz:XYZ100 (1 s) | 42 | $80k | −0.73 | −0.43 | −141 |

xyz:AAPL was gross-positive before fees, at +0.03 bp, on 4 days. That is below the 0.3 bp fee, and choosing a market after the fact
is selection, not evidence.

**Orders and cancels.** There are 36–151 actions per fill, about 1,400–12,900 an hour per market. Hyperliquid's address-based request
budget is not in the repo (GROUND_TRUTH §8), so it would have to be checked before anything like this ran live.

### Fee-tier path: there is no tier at which this makes money

Gross per fill, before the maker fee, is −0.42 bp on A1 and −0.84 bp on A3. The tiers are from STRUCTURE_MAP §4 and are unverified;
growth mode scales the protocol fee by 0.1.

| Tier (what it needs) | Core maker | A3 net bp/fill | Growth-mode maker | A1 net bp/fill |
|---|---|---|---|---|
| Base | 1.5 | −2.34 | 0.3 | −0.72 |
| Silver staking −15 % (1,001 HYPE, hedged) | 1.275 | −2.12 | 0.255 | −0.68 |
| Tier 4, 0 maker (> $500M per 14 days) | 0 | −0.84 | 0 | −0.42 |
| MM1 rebate (> 0.5 % maker share, ~$40M a day) | −0.1 | −0.74 | −0.01 | −0.41 |
| MM3 rebate (> 3 % maker share, ~$240M a day) | −0.3 | −0.54 | −0.03 | −0.39 |

These figures re-price the fee on the same fills. A different fee would change when the loss limits trip, which is second-order.

## 4. How far the verdict rests on the assumptions (post-hoc diagnostics, never gates)

Each row is the chosen configuration on the development days, with one assumption changed. Cells are bp/fill, with the break-even
maker fee in brackets.

| Change | A1 | A2 | A3 | B |
|---|---|---|---|---|
| Registered (base) | −0.72 (−0.42) | −4.15 (−1.15) | −2.34 (−0.84) | −0.70 (−0.40) |
| Proportional queue: an unexplained shrink moves us up pro rata | −0.73 (−0.43) | −4.15 (−1.15) | −2.34 (−0.84) | −0.70 (−0.40) |
| **Always first in line at the touch (upper bound)** | −0.63 (−0.33) | −3.92 (−0.92) | −2.24 (−0.74) | −0.67 (−0.37) |
| `no_lead`, first in line | −1.03 (−0.73) | −4.30 (−1.30) | −2.76 (−1.26) | −0.77 (−0.47) |
| **L = 50 ms, π_hl = 20 ms** (below HL's floor) | −0.36 (−0.06) | −4.11 (−1.11) | −2.16 (−0.66) | −0.65 (−0.35) |
| Edge 2 bp | −0.96 (−0.66) | −4.91 (−1.91) | −3.15 (−1.65) | −1.14 (−0.84) |
| Edge 5 bp | −2.20 (−1.90) | −3.05 (−0.05) | −7.12 (−5.62) | −0.67 (−0.37) |
| Binance clock +200 ms (lead mostly offset) | −0.89 (−0.59) | −4.22 (−1.22) | −2.59 (−1.09) | −0.71 (−0.41) |

**Reading the diagnostics.**
- A queue that moves faster changes nothing: almost no fills are queue fills.
- Even being always first in line, which no newcomer gets, leaves every family negative before fees.
- Only a latency far below Hyperliquid's ~0.2 s floor brings A1 near zero before fees (−0.06 bp), and that is still below the
  0.3 bp fee.
- Quoting further back fills less, but each fill is worse.
- If 200 ms of the measured lead were clock offset, most of the lead's benefit would go.

## 5. The industry +0.56 bp

The brief cites an industry figure of +0.56 bp before fees for filtered maker fills on HL majors. This study does not reproduce it.
The same filtering on the majors gives −0.75 bp at 1 s and −0.94 bp at 60 s, and −0.38 / −0.47 bp on growth-mode HIP-3, all before
the fee.

What such a figure needs is what this data says a newcomer lacks:
- standing queue priority, from orders left resting across touch changes;
- a reaction path faster than HL's public floor;
- possibly a different markout reference.

None of these can be granted in a simulation without evidence.

## 6. Fidelity: what this data can and cannot say

| Limit | Effect | Handled by |
|---|---|---|
| Top of book only on the full-rate tape, no depth | A quote behind the touch can fill only on a print through it | The rule needs only the best bid/offer plus trades; the post-hoc queue models bracket it |
| L2 book every **10 s** on the main tape, not the 30 s the brief feared | Too coarse for a queue, and a different recorder's receipt path | Not used in the fill rule |
| Family B quotes thinned to 1 per second | Re-pricing faster than 1 s is invisible, and the queue at joining is up to 1 s stale | Reported as lower fidelity; its lead is blurred |
| HL's queue order, hidden cancels and our own impact are not observable | The true queue position is unknown | Pessimistic rule; the front-of-queue upper bound still fails |
| The two venue clocks were not cross-checked | The 200–250 ms lead could include an offset | The ±50 ms registered and +200 ms post-hoc checks |
| The PC's disconnects (2026-11-20: 474) | Fewer usable hours | Connected segments only; inventory carried across holes |
| Sizes are floats, not the venue's lot | A few-percent size error | Research statistic only (GROUND_TRUTH §0.2) |

## 7. What the Tokyo full-depth tape must confirm before any re-test

`scripts/collect_venue_tape.py` records HL `l2Book`, `bbo` and `trades`, and Binance USD-M `bookTicker`, `depth5` and `aggTrade`.
It also takes REST clock probes.

1. **The two venues' clock alignment.** Measure the offset of HL block time and Binance `T` against the collector's monotonic
   clock, from the same host. If the 250 ms lead survives, the pull has a real window. If it shrinks, the lead's value goes with it.
2. **The true lead on Binance's book, not a trade proxy,** from `bookTicker` mids at venue time.
3. **Queue dynamics from `l2Book` at every block:**
   - how often the touch level is consumed by trades against how often it is cancelled;
   - the size a newcomer actually stands behind;
   - whether priority can be held by leaving orders resting.
   The policy here re-quotes, and so loses priority, on every touch change. A queue-holding ladder is the untested design that
   section 5 points to.
4. **Our own feed and order latency from the server.** How far HL's book reaches us after the block, and the send-to-block time of
   a cancel. That needs a few real orders, which need the owner's approval and a Lane B path; neither exists.
5. **Full-rate quotes for xyz:XYZ100 and xyz:SP500,** the two largest growth-mode markets, which the full-rate recorder never
   followed.
6. **The request budget for 1,400–12,900 actions an hour per market** (GROUND_TRUTH §8).

## 8. The live-promotion spec, had it passed (it did not)

This section records what promotion would have needed. It is not a proposal.

**Bar.**
- Pass the registered bar, holdout included, on the Tokyo tape and not the PC tape.
- Then a 28-day paper-shadow run of `scripts/run_hl_mm_paper.py` on the server, with its would-fills' markouts net of the maker
  fee above zero (t ≥ 2).

**Capital per market.**
- The inventory cap is 4 quotes: $8k on HIP-3 and $20k on BTC and ETH.
- At ≤ 5× effective leverage that is $1.6k–4k of margin, plus the day's 150 bp loss buffer.
- Plan on about **$10k per HIP-3 market and $25k per BTC/ETH market**, under a unified account. That is about $80k for the eight A1
  markets.
- Growth-mode markets are cross margin only on mainnet, and the builder-market rules in `apex/live/mainnet.py` apply.

**Risk limits.**
- |inventory| ≤ 4 quotes.
- Stand down after a loss of 50 bp of the cap in an hour or 150 bp in a day.
- Pull everything on a quote stream silent for 2 s or a Binance feed silent for 2 s.
- HL's dead-man's switch (`scheduleCancel`) at ≤ 5 s.
- A kill switch if a market leaves growth mode (10× the fee).
- HALT and FLATTEN as for every book, with reductions never blocked.

**Fee path.** Section 3's table shows that no published tier rescues the measured gross. A pass would therefore have to come from
the gross markout itself: queue priority, or a faster pull. Fees alone cannot supply it.

**Order path.** A Lane B build is needed:
- deterministic `cloid`s;
- ALO orders;
- cancel-by-cloid;
- reconciliation against fills;
- one focused review, and the owner's approval and arming.

Nothing in this PR can send an order.

## 9. Reproduce

```bash
export APEX_DATA_ROOT=<main checkout>/data          # this PC: C:/Users/User/apex-trading-system/data
python -m apex.strategies.hl_mm.study fetch         # Binance aggTrades, cached (data.binance.vision is reachable from the PC)
python -m apex.strategies.hl_mm.study prep          # per-market caches of the HL tape
python -m apex.strategies.hl_mm.study leadlag --phase dev
python -m apex.strategies.hl_mm.study dev           # ~5 min on 24 workers
python -m apex.strategies.hl_mm.study diag          # post-hoc diagnostics
# holdout: `study holdout` opens it once (apex.validation.holdout.open_once). It is left closed: development failed.
```

Outputs (gitignored, main checkout):
- `reports/hl_mm/{dev.json, dev_diagnostics.json, leadlag_dev.json, chosen.json, runs_dev_*.jsonl}`;
- `data/hl_mm/` (caches).

**Paper shadow.** A live check ran on the PC on 2026-11-26 for 2.5 minutes, on HL only, so with the no-lead control:
- 83 would-fills on NVDA, SILVER and BTC, each written with its markouts once 60 s had passed;
- the feed delay median was 313 ms.

```bash
python scripts/run_hl_mm_paper.py --coins xyz:NVDA,xyz:SILVER,BTC --minutes 10                     # PC: HL only (site rule)
APEX_TAPE_SITE=server python scripts/run_hl_mm_paper.py --coins xyz:NVDA,xyz:SILVER,xyz:CL --hours 24   # Tokyo: with Binance
```
