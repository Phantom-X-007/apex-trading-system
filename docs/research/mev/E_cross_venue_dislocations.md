# E — Cross-venue price dislocations: Hyperliquid vs Binance (OKX not measurable from here)

**Research track:** E — executable price gaps between Hyperliquid (perps + spot) and Binance, net of fees and depth
**Mode:** read-only, public market data only. No keys, no accounts, no orders, no proxies, VPNs, mirrors or alternate hosts.
**Date (UTC):** 2026-11-26. Live sample **01:03:13 → 02:03:13 UTC** (3,600 s, one uninterrupted run); history 2026-11-23 → 2026-11-25.
**Data and code:** [`research_data/E_cross_venue/`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/)
([`E_sampler.mjs`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_sampler.mjs),
[`E_analyze.py`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_analyze.py),
[`E_hist.py`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_hist.py),
[`E_repr.py`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_repr.py),
[`E_leadlag_venue.py`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_leadlag_venue.py),
[`E_tables.py`](file:///C:/Users/User/apex-wt/mev-research/research_data/E_cross_venue/E_tables.py); raw JSONL in `raw/` (≈ 120 MB);
results in `E_results.json`, `E_hist_out.json`, `E_repr_out.json`, `E_leadlag_venue_out.json`, `E_tables.md`).

## Verdict

**Do not build an HL ↔ Binance-spot dislocation arbitrage.** The answer is "no" at every size, fee variant and latency.

* **The visible gap is a currency effect, not a dislocation.** HL perps quote 4–19 bp above Binance spot in USDC value. On Binance,
  USDC trades **12.2 bp above USDT** (`USDCUSDT` 1.00122; HL's own USDT0/USDC pair implies the same 12.4 bp). HL perp oracles are
  built from USDT-quoted exchange prices and treated as USDC, so HL perps track Binance's USDT price *as a number* (within about
  ±1 bp, plus the HL premium). HYPE is the exception: its oracle tracks USDC value. HL spot books (UBTC, UETH, HYPE, USOL, UZEC)
  trade at Binance's USDC value, −0.6…+1.2 bp. A naive monitor would "find" up to $34k/day on ZEC and $10k/day on BTC
  (table T7). Every one of those events points the same way, and in one hour they would pile up $1.7–4.7M of one-way inventory
  that only unwinds if USDT/USDC moves.
* **Net of the basis, the executable edge is ≤ 0.** Edge = transient vs a trailing 5-minute median gap, after HL + Binance taker
  fees (12.0 bp perp / 14.5 bp spot, BNB on) and VWAP slippage. Across 28 pairs and 1.0M merged book states, it was positive in
  **3 events** in the hour: ZEC +1.5 and +3.1 bp, PUMP +1.9 bp at $1k. Each lasted 100–200 ms, **none survived 250 ms**, and only
  one was confirmed by a fresh Binance poll. HL-spot vs Binance-spot never came closer than −0.9 bp. Re-entering at the basis
  (round trip) was never positive.
* **$/day.** Zero-latency theoretical value ≈ **$64/day** (raw), **≈ $32/day** after the 50 % competition haircut. At 250 ms or
  slower, **$0/day**. This PC's view is 130–300 ms old. The HL-maker / Binance-taker variant filled 3 times in the hour, net
  negative (−18 and −10 bp adverse moves on PUMP and ENA, +0.3 bp on ZEC).
* **Break-even.** The fee-free executable transient exceeds 6 bp only 0.00–0.14 % of the time, and 12 bp ≤ 0.006 %. At top fee
  tiers on both venues (≈ 2–4 bp crossing cost), what is left is ≈ 300 windows per hour above 4 bp across all 28 pairs. Fewer
  than a third survive a fresh Binance poll; they last ~0.1–0.5 s, are worth a few bp on $1k–$10k, and are contested by
  colocated firms.
* **What to build instead** (section 12): nothing on the live money path. Two cheap research items: (1) an **FX convention rule**
  for APEX — HL perps = USDT numbers (except HYPE), HL spot = USDC value — for any dashboard, risk check or strategy that compares
  HL with Binance or OKX; (2) a Binance-reference **execution guard** study for APEX's own HL orders, since Binance moves 0–250 ms
  before HL.
* **Not measured here:** HL perp ↔ Binance USDⓈ-M perp live (fapi unreachable). It is the cheapest leg pair (6–9 bp), but the
  1-minute history shows no exploitable level gap (−0.4…+2 bp in raw numbers). And all of OKX (blocked).

---

## 1. What could and could not be measured from this connection

| Source | Status here | Used for |
|---|---|---|
| Hyperliquid `POST api.hyperliquid.xyz/info` | reachable | `spotMeta`, `metaAndAssetCtxs`, `predictedFundings`, 1m `candleSnapshot` (history) |
| Hyperliquid WebSocket `wss://api.hyperliquid.xyz/ws` | connected for the whole hour, 0 reconnects | `l2Book` (fast 5-level + default 20-level), `bbo`, `trades`, `activeAssetCtx` |
| Binance spot REST `api.binance.com` | reachable; 151 of 24,740 requests (0.6 %) got a TCP reset (logged, not retried) | `ticker/bookTicker`, `depth`, `time`, `exchangeInfo` |
| Binance WebSocket `wss://stream.binance.com:9443` | **does not connect**: TCP connect to 9443 times out, and DNS returns `::1` / `202.3.218.137` (a filter-style answer) | not used; REST polling instead. No other port or host was tried. |
| Binance futures `fapi.binance.com` | not reachable (per brief) | **live HL-perp vs Binance-perp not measured**; 1-minute archives only |
| `data.binance.vision` | reachable | UM-futures and spot 1m klines, sha256-checked against `.CHECKSUM`. The 2026-11-25 files were not yet published, so the history overlap is 2,880 minutes (11-23, 11-24). |
| All `okx.com` hosts | blocked by the national filter | **nothing measured on OKX** (section 10) |

Consequences that bound every number below:
* Binance is seen through **REST polls**: top of book for all 19 symbols every 500 ms (median gap 506 ms); 20-level depth every 2 s
  for the 8 core USDT pairs (≈ 1,730 snapshots each) and every 10 s for the rest (≈ 355 each). A colocated WebSocket client would
  see Binance about 10× more often.
* The Binance side is about 64 ms old (half the 128 ms median round trip) when it arrives, and up to 500 ms more between polls.
  Short HL-side moves can look like dislocations that a fresh Binance quote would not confirm. Every event is tagged "confirmed"
  only if it is still positive after a **new** Binance poll.
* Politeness: the Binance IP-wide used-weight header read **415–435 per minute** for the whole run (7 % of the 6,000/min limit).
  One peak of 2,180 came in the first minutes, when another job on this PC was also refreshing. HL REST use was about
  30 weight/min (limit 1,200); everything else on HL was WebSocket. No 429 or 418 responses; other processes were untouched.

## 2. Fees (official schedules, base tier)

| Venue / product | Maker | Taker | Source |
|---|---|---|---|
| HL perps, tier 0 | 0.015 % (1.5 bp) | 0.045 % (4.5 bp) | [HL docs, trading/fees](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees), matching the live `userFees.feeSchedule` (`cross 0.00045`, `add 0.00015`) |
| HL spot, tier 0 | 0.040 % (4.0 bp) | 0.070 % (7.0 bp) | same (`spotCross 0.0007`, `spotAdd 0.0004`) |
| HL discounts | HYPE staking 5–40 % (Wood ≈ $0.6k staked → 5 %); volume tiers from $5M/14 d; top tier perps 2.4 bp taker / 0 maker, spot 2.5 / 0 | | same page |
| Binance spot, Regular | 0.100 % | 0.100 % | [binance.com/en/fee/trading](https://www.binance.com/en/fee/trading) |
| Binance spot, Regular, BNB fee deduction (−25 %) | 0.075 % | 0.075 % | same; BNB discount "valid until further notice" |
| Binance spot USDC pairs, Regular | "Standard" (no number shown) | 0.095 % (0.07125 % with BNB) | same table |
| Binance spot USDC/FDUSD zero-fee promotion | none current found | | announcements list, newest 2026-11-24 |
| Binance USDⓈ-M futures, Regular (not sampled here) | 0.020 % | 0.050 % | [Binance futures fee FAQ](https://www.binance.com/en/support/faq/360033544231), updated 2026-05-01, which calls these example rates; `fee/futureFee` would not load (TCP reset) |
| Binance USDⓈ-M futures, BNB (−10 %) | 0.018 % | 0.045 % | same FAQ |
| Binance USDC-M perps promotion (maker 0 / taker 0.0275 %) | expired 2025-12-10 | | Binance announcement 2025-09-02 |

Cost per crossing (one fill on each venue, base tier, BNB on):

| Leg pair | Taker + taker | HL maker + Binance taker | Binance maker + HL taker |
|---|---|---|---|
| HL perp ↔ Binance spot USDT | **12.0 bp** | 9.0 bp | 12.0 bp |
| HL perp ↔ Binance spot USDC | 11.625 bp | 8.625 bp | 12.0 bp |
| HL spot ↔ Binance spot USDT | **14.5 bp** | 11.5 bp | 14.5 bp |
| HL perp ↔ Binance USDⓈ-M perp (not measurable live) | 9.0 bp | 6.0 bp | 6.3 bp |

## 3. Method

**Sampler** (`E_sampler.mjs`, one run of 3,600 s, ended by itself):
* HL perps: BTC, ETH, SOL, HYPE, XRP, DOGE, plus the four highest-volume other HL perps at start, which were ZEC ($317M/24 h),
  NEAR, VVV and XMR. VVV and XMR have no Binance spot pair and were recorded on the HL side only. PUMP and ENA (next by HL volume,
  both listed on Binance) were added so four extra coins are comparable. HYPE is listed on Binance spot (HYPEUSDT, HYPEUSDC).
* HL `l2Book` with `fast:true` pushes about every 0.54 s but carries only 5 levels a side. The default subscription carries 20 levels
  but pushes only every ~12.4 s. Both were subscribed, and the analysis splices the fast top 5 onto the latest 20-level book.
  `bbo` pushes per block (median 80–180 ms for most books; XMR 353 ms) and replaces the top whenever it is newer in HL time `T`. `trades`
  and `activeAssetCtx` (mark, oracle, premium, funding) were also subscribed.
* HL spot: `@142` UBTC/USDC, `@151` UETH/USDC, `@107` HYPE/USDC, `@156` USOL/USDC, `@272` UZEC/USDC, and `@166` USDT0/USDC for the
  HL-side USDT rate. Ids were resolved from `spotMeta` by token name.
* Binance spot: the same coins against USDT and USDC (PUMP and ENA against USDT only), plus `USDCUSDT`.
* Clocks are kept apart (GROUND_TRUTH): `t`/`ts`/`tr` are the PC monotonic receipt clock, `T` is the HL exchange clock, and `st` is
  Binance server time. All book alignment uses the PC receipt clock only, i.e. what a trader on this PC knows at that instant.
  Within HL, bbo and l2 are ordered by HL `T`. Venue clocks appear only in the clock-skew check and the labelled venue-clock
  lead-lag check.

**Sample counts:** 342,593 HL bbo pushes; 124,920 HL l2 books (5,274 of them 20-level); 42,184 HL ctx pushes; 59,678 HL trade prints;
7,095 Binance bookTicker polls (× 19 symbols); 17,412 Binance depth snapshots; 233 Binance time probes. Each pair has
26,000–49,000 merged book states and 0.94–1.00 valid hours.

**Analysis** (`E_analyze.py`), per (HL instrument, Binance pair):
* Event-driven merged timeline, one row per book update on either side. A row is valid if the HL top is ≤ 2 s old and the Binance
  top is ≤ 1.5 s old. Binance depth beyond the top comes from the latest depth snapshot, ≤ 30 s old; the HL deep part is ≤ 20 s old.
  A late, older Binance response never overwrites a newer one.
* USDT prices are converted to USDC with the `USDCUSDT` mid from the same poll. Both legs use the same base quantity
  Q = S / reference price, for S = $1k, $10k, $50k.
* Gap A = sell HL / buy Binance = VWAPbid_HL(Q) / VWAPask_BN(Q) − 1. Gap B = buy HL / sell Binance = VWAPbid_BN(Q) / VWAPask_HL(Q) − 1.
  Both pay the full spread and the slippage through the book.
* Slow basis = trailing (causal) 5-minute median of the mid gap; a 60 s version is the sensitivity case. Transient = gap − slow basis.
  For perps, the gap is also split into perp − oracle (premium, which drives funding), oracle − Binance price number, and the
  USDC/USDT FX part.
* Edge variants: `rawlevel` (gap − fees; includes the persistent basis, so it is **not** an arbitrage), the headline `basisadj`
  (transient − fees, with BNB), `basisadj` without BNB, the 60 s basis, and `roundtrip` (transient − 2× fees, i.e. exit at the basis).
  The headline uses inventory-toggle accounting: one taker fill per venue per event, which assumes the next opposite event unwinds
  it. That is optimistic, and `roundtrip` is the conservative bound.
* Events are runs of positive $1k edge. For each event we record its duration, whether a fresh Binance poll confirmed it, and its
  value if acted on after a latency L ∈ {0, 100, 250, 500, 1000, 2000} ms. Value = max over sizes of edge × size at t0 + L, one
  capture per event. $/day = that sum × 24 / valid hours; the haircut version halves it.
* Maker-taker: (i) quote level — the share of time a resting quote at the touch would be in the money if filled (an upper bound);
  (ii) HL-maker fill simulation from real HL taker prints. The HL quote sits at the Binance $10k VWAP × (1 + basis + fees + θ) and
  must be passive (not crossing HL). It counts as filled at its own price when a print trades through it (front of queue,
  optimistic), at most $10k per block and side. It is hedged at the first Binance poll **sent after** the print arrived. A
  Binance-maker fill simulation is impossible without a Binance trade feed.
* Lead-lag: correlation of 250 ms mid returns at lags −2 s … +2 s, on the receipt clock (T8) and, separately, on venue clocks.
* History (`E_hist.py`): 1-minute closes of HL perp, Binance UM perp and Binance spot. These are last-trade prices, so they show the
  basis level and minute-scale drift only, not executable edge. `E_repr.py` places the sample hour in the 72-hour volatility
  distribution.

## 4. The gap level is FX plus premium, not dislocation

**USDT/USDC.** Binance `USDCUSDT` mid averaged **1.001222** in the hour (p1 12.05 bp, p99 12.55 bp above par, spread 0.1 bp). HL's
`USDT0/USDC` book implied the same, **12.37 bp**. Over 11-23 → 11-24 the 1-minute close averaged 11.4 bp (p1 8.7, p99 15.6). So
USDC is the strong leg by ~11–12 bp. Its daily means were steady (11.5, 11.2 bp), but it ranged ~7–8 bp within each day (8.0–16.1
and 8.5–14.9 bp), and hourly means moved up to ~3.6 bp.

**How each HL book is quoted** (T1, decomposition columns):

| HL book | What it tracks (measured) | Evidence |
|---|---|---|
| Perps BTC, ETH, SOL, XRP, DOGE, ZEC, NEAR, PUMP, ENA | Binance **USDT price as a number** | oracle − Binance USDT number = −0.5…+0.8 bp; number gap = premium |
| Perp HYPE | **USDC value** | oracle − Binance HYPEUSDT number = −12.1 bp (= −FX); vs HYPEUSDC +1.2 bp |
| Spot UBTC, UETH, HYPE, USOL, UZEC | **USDC value** | gap vs Binance USDC pair −0.5…+1.1 bp |

Perp gap (USDC value) = premium + oracle offset + FX, for example BTC 10.31 ≈ −2.01 + 0.11 + 12.22 bp; ZEC 18.66 ≈ 6.45 − 0.02 + 12.22 bp.

**Funding-implied basis.** HL funding (hourly) = average premium + clamp(interest − premium, ±0.05 %/8 h), with interest
0.01 %/8 h. The funding rate sits at the baseline 0.00125 %/h (0.125 bp/h, ≈ 11 % a year) whenever the premium is inside
−4…+6 bp. That held for every perp except DOGE (premium −4.3 bp, funding 0.095 bp/h) and, briefly, XRP (mean 0.123 bp/h). So in this hour funding told you only that the
perp premium was in that band. The measured premium (−5.2 … +6.4 bp, σ 1.5–4.2 bp) is the slow part of the perp gap. Binance-perp
predicted funding (HL `predictedFundings`): BTC 0.0082 %/8 h, ZEC 0.01 %/8 h. The one-hour transient σ (gap − trailing 5-min median)
is only 0.7–3 bp, against fees of 12–14.5 bp.

The same convention appears inside HL: UBTC spot (USDC value) sits ~11–12 bp below the BTC perp (USDT number) for purely currency
reasons. Any spot-long / perp-short carry on HL locks in that FX level at entry (relevant to track D).

## 5. Results

The generated tables T1–T9 follow. In short:

* **T2 (headline).** The basis-adjusted taker edge is ≤ 0 on 25 of 28 pairs for the whole hour. At $10k the best was ZEC/USDC
  +2.2 bp once; at $50k never.
* **T3.** Without BNB there is one event (ZEC/USDC +0.7 bp). The 60 s basis gives the same picture (4 events, all ≤ 3.3 bp). The
  round trip is never positive.
* **T4 (break-even).** Fee-free executable transient > 4 bp: 0.00–0.12 % of the time on majors (BTC/ETH/SOL/HYPE/XRP/DOGE), 1.1 % on ZEC/USDT. > 9 bp
  ≤ 0.03 %, and > 12 bp ≤ 0.006 %. To trade it you would need total crossing costs of ≈ 2–4 bp, i.e. both venues at top
  VIP/maker tiers, and even then the events last ~0.2–0.5 s.
* **T5 (persistence).** Runs > 2 bp: 5–380 per hour per pair, median 155–355 ms, p90 0.3–2.9 s. Runs > 4 bp: 0–74 per hour per
  pair (≈ 300/h summed over all 28 pairs), median 43–520 ms. Only 31 % of the > 4 bp runs (0–75 % per pair) survive a fresh
  Binance poll, so many are artefacts of the 500 ms Binance sampling.
* **T6 (maker-taker).** A resting HL quote is in the money ≤ 0.09 % of the time, and a resting Binance quote ≤ 0.6 % (ENA). The
  HL-maker fill simulation got 3 fills in the hour across all pairs, at −18.4, −9.8 and +0.3 bp realized. Fills come exactly when
  HL is catching up to Binance: textbook adverse selection.
* **T7 (naive).** Raw-level "events" are 100 % one-directional (always sell HL) and are the FX/premium basis. This is what a
  monitor that ignores USDT/USDC would report.
* **Representativeness** (`E_repr.py`, 1-minute realized volatility vs the previous 72 hours): the sample hour was quiet for the
  majors (BTC 28th, ETH 35th, SOL 29th, XRP 21st, DOGE 24th, HYPE 32nd percentile) and slightly busy for ZEC and NEAR (64th). Tail
  dislocations grow with volatility. A p90 hour has about 1.6–2.4× the 1-minute volatility of this one, which would still leave the
  majors' transients well short of 12 bp. One hour is a small sample; section 12 says how to extend it cheaply.

## 6. Clock skew and latency

| Quantity | Value | Note |
|---|---|---|
| Binance REST round trip from this PC | p5 117 / **p50 128** / p95 282 ms | |
| Binance clock − PC clock | **+30 ms** (min-RTT quintile; all-sample median +34) | first probe +173 ms (cold connection), then stable |
| HL push arrival − HL block time `T` | bbo p5 236 / **p50 285** / p95 383 / p99 463 ms; l2 fast p50 295 ms | PC clock |
| HL push delay on the Binance clock | p50 **315 ms** | includes HL's publish pipeline plus the network |
| PC wall clock vs monotonic clock over the hour | drifted 22 ms | why monotonic receipt time is used |
| Lead-lag, receipt clock (T8) | Binance moves first by 250–500 ms | inflated by the 285 ms HL push delay |
| Lead-lag, venue clocks (`E_leadlag_venue.py`) | Binance first by **+250 ms** for BTC/ETH/SOL; **0** for HYPE/XRP/DOGE/ZEC/NEAR (250 ms grid) | HL follows Binance within about one grid step |

**Latency needed to capture.** The few positive events lasted 100–200 ms and were gone at +250 ms. Fee-free runs > 4 bp have
median lifetimes of 0.1–0.5 s, and HL repricing follows Binance within ≤ 250 ms. Capturing them needs a reaction time well under
100 ms on both venues: a server next to both matching engines, Binance WebSocket market data, and HL orders that land in the next
block. From this PC the data alone is 130–300 ms old, so nothing is capturable.

## 7. $/day — raw and haircut

| Variant (sum over all 28 pairs) | L = 0 ms | 100 ms | 250 ms | 500 ms | 1 s |
|---|---|---|---|---|---|
| Basis-adjusted taker edge, best size per event, raw $/day | $9 | **$64** | $0 | $0 | $0 |
| Same, 50 % competition haircut | $5 | **$32** | $0 | $0 | $0 |
| HL-maker / Binance-taker fill simulation (θ = 0 / 2 / 5 bp) | net **−$657 / −$392 / −$320 per day** (3 fills; PUMP and ENA adverse) | | | | |
| Naive raw level summed over pairs (not arbitrage, for contrast) | $62k | | $59k | | $56k |

The $64 at 100 ms is larger than at 0 ms because one ZEC/USDC event's $10k edge peaked 100 ms after the $1k edge turned positive.
It is a single event.

## 8. Capital, inventory and rebalancing (if it were run anyway)

* **Shape of the trade.** Perp vs spot is not same-instrument arbitrage. Selling the HL perp and buying Binance spot leaves you
  long Binance spot inventory and short an HL perp, and the profit exists only if the gap returns. Under inventory-toggle accounting
  that means the next opposite dislocation; otherwise you exit at the basis and pay fees twice (the `roundtrip` variant, never
  positive).
* **Inventory per coin, illustrative.** To toggle continuously at a $50k clip with up to 3 clips stacked one way ($150k), you need:
  on HL, $150k of perp exposure → ≈ $30k margin at 5×, plus a liquidation buffer → **≈ $50k USDC**; on Binance, $150k of the coin
  (to sell) **plus** $150k USDT or USDC (to buy) → **≈ $300k**. For the 8 comparable coins that is ≈ $2.8M gross, to earn the ≈ $0
  above. Spot vs spot needs inventory of both the coin and the quote on both venues (four legs). The bridged coins (UBTC via Unit,
  etc.) can only be moved through their bridges.
* **Drift.** Real dislocations were tiny and symmetric. The structural basis is one-sided and moves ±4–6 bp in hourly mean over two
  days (T9). A strategy that mistakes it for edge accumulates one-way inventory: T7 shows $1.7–4.7M per hour on BTC and ZEC.
* **Rebalancing HL ↔ Binance.** Per HL docs, USDC is now minted natively on HyperCore via Circle CCTP; the legacy Arbitrum bridge is
  deprecated (deposit < 1 min, minimum 5 USDC; withdrawal 3–4 min, validator-signed). A rebalance is therefore Binance → a CCTP chain
  (e.g. Arbitrum) → HyperCore and back: minutes per hop. Binance's per-network withdrawal fees and supported networks could not be
  verified here, because they need an authenticated endpoint. Coins: HL deposits BTC/SOL/ZEC etc. on their native chains, so
  confirmation times are tens of minutes for BTC.
* **USDT/USDC.** HL perps settle in USDC and Binance pairs are mostly USDT. Every USDT balance carries the USDC/USDT rate. That rate
  is 11–12 bp from par and ranged ~7–8 bp within each day of the history window: larger than any dislocation edge measured. Converting on
  `USDCUSDT` costs its 0.1 bp spread plus a Binance spot fee; whether that pair is fee-exempt was not verified.

## 9. Risks

1. **FX and the oracle convention** (dominant): USDT/USDC moves dwarf the edge, and HL's perp oracles are quoted in USDT
   numbers except HYPE's. Mixing the conventions creates phantom edge (T7).
2. **Basis drift and funding:** the hourly-mean basis wanders ±4–6 bp. Funding is 0.125 bp/h on HL (paid to shorts when positive)
   vs Binance's 8 h or 4 h schedule.
3. **Adverse selection and latency:** the only maker fills were the ones HL makes when it catches up to Binance, losing 10–18 bp.
   Colocated competitors act in under 100 ms.
4. **Measurement limits:** REST polling at 2 Hz, one quiet hour, Binance snapshot age ≈ 64 ms plus the poll interval, HL deep book
   ≤ 20 s old beyond level 5. The study could slightly overstate the frequency of transients (sampling artefacts) and understate
   the speed needed. Neither changes the sign of the result.
5. **Operational:** cross-venue inventory on a CEX (custody, account freezes, Indonesia regulatory status), bridge risk on
   Unit-bridged spot tokens, transfer latency in minutes, Binance TCP resets from here (0.6 % of requests).

## 10. OKX — not measurable from this connection

Every `okx.com` host is blocked by the national Internet Positif filter. Per the brief, no proxy, VPN, mirror or alternate domain
was used. **No OKX number in this report was measured.** The same study for OKX would need:
* a machine outside the filter, ideally in Tokyo near HL's API and the OKX/Binance matching engines, running the same `E_sampler.mjs`
  with an OKX adapter. That means public WebSocket `books5` / `bbo-tbt` for spot and swap, `funding-rate` and `mark-price`, and the
  public REST fee schedule; no keys needed;
* the same USDT/USDC handling: OKX swaps are mostly USDT-margined, so they would sit in the same "USDT number" space as HL perps
  and Binance UM perps;
* also, from such a host, the live HL perp ↔ Binance USDⓈ-M perp leg that `fapi` blocks here.

**Whether to run anything from a server outside Indonesia is a legal and compliance decision for the owner, not a technical one,**
and it should be made before any OKX trading plan.

## 11. Coarse history (HL perp vs Binance UM perp, 1-minute closes)

T9 shows that HL perp and Binance UM perp agree in raw numbers to −0.4…+2.0 bp on average. BTC: −0.03 bp; HYPE: −8.2 bp, from the
USDC oracle. 1-minute last-trade closes overstate how often gaps exceed 6 bp by 10–1000× relative to the live executable view:
BTC 0.18 % of minutes vs 0.003 % of live time; NEAR 6.9 % vs 0.14 %; DOGE 12.9 % vs 0.000 %. So the T9 "share > 6 / 9 bp"
columns are an upper bound. On closes, the perp-perp and perp-spot distributions are nearly identical. That suggests, but does not
prove, that a live perp-perp measurement would also show no exploitable edge at 6–9 bp crossing cost.

## 12. Recommendation — what exactly to build

1. **Do not build** an HL ↔ Binance dislocation arbitrage (perp-spot or spot-spot), and add nothing to the live money path
   (Lane B).
2. **Write the FX convention down.** Proposal for the owner, as a `docs/pending/` note rather than an edit to GROUND_TRUTH:
   "HL perp prices ≈ USDT-quoted CEX numbers (except HYPE, and check new listings); HL spot ≈ USDC value; Binance/OKX USDT pairs need
   the USDCUSDT rate before any value comparison." Every APEX cross-venue monitor, risk check and backtest should apply it.
3. **Optional Lane A research:** test a Binance-reference execution guard for APEX's own HL orders. Because Binance moves 0–250 ms
   before HL, an FX-adjusted Binance mid can flag when an HL taker order would trade against a stale HL price, or when a resting HL
   order is about to be picked off. That is cost avoidance on existing flow, not new alpha. It needs its own registered study
   before any live use.
4. **Cheap re-test triggers:** rerun `node E_sampler.mjs 3600 raw_<date>` plus `E_analyze.py` (no code changes) (a) on a
   high-volatility hour (≥ p90), (b) if APEX's HL tier plus a Binance VIP tier ever bring crossing costs to ≤ 4 bp, and (c) from an
   owner-approved host where fapi/OKX are reachable, for the perp-perp leg.

---

## Results tables (generated by `E_tables.py` from `E_results.json` / `E_hist_out.json`)

Window: 1.000 h of Binance polls (PC clock).

### T1. Gap level, FX and decomposition (mid vs mid, bp; + = HL above Binance in USDC value)

| pair | valid h | rows | gap mean | gap p1 / p99 | gap as raw numbers (no FX) | FX part | perp−oracle | oracle−Binance no. | transient σ | abs transient p99 / p99.9 |
|---|---|---|---|---|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 0.97 | 48,910 | 10.31 | 8.43 / 12.46 | -1.91 | 12.22 | -2.01 | 0.11 | 0.73 | 2.29 / 3.84 |
| perp BTC vs BTCUSDC | 0.97 | 47,776 | 10.64 | 8.53 / 12.81 | 10.64 | 0.00 | -1.99 | 12.63 | 0.79 | 2.47 / 4.21 |
| perp ETH vs ETHUSDT | 0.98 | 48,264 | 8.69 | 6.70 / 10.95 | -3.53 | 12.22 | -3.84 | 0.31 | 0.83 | 2.59 / 4.78 |
| perp ETH vs ETHUSDC | 0.97 | 46,200 | 8.81 | 6.56 / 11.04 | 8.81 | 0.00 | -3.83 | 12.64 | 0.88 | 2.72 / 4.11 |
| perp SOL vs SOLUSDT | 0.99 | 39,948 | 9.74 | 6.85 / 12.28 | -2.48 | 12.22 | -3.28 | 0.80 | 0.98 | 3.05 / 4.86 |
| perp SOL vs SOLUSDC | 0.99 | 38,550 | 9.53 | 6.98 / 11.91 | 9.53 | 0.00 | -3.28 | 12.82 | 0.94 | 2.82 / 4.79 |
| perp HYPE vs HYPEUSDT | 0.97 | 42,575 | 4.18 | 1.20 / 7.49 | -8.03 | 12.22 | 4.06 | -12.09 | 1.19 | 3.41 / 5.36 |
| perp HYPE vs HYPEUSDC | 0.97 | 41,262 | 5.07 | 2.19 / 8.20 | 5.07 | 0.00 | 4.06 | 1.01 | 1.14 | 3.40 / 5.19 |
| perp XRP vs XRPUSDT | 0.99 | 34,987 | 8.26 | 5.73 / 10.39 | -3.96 | 12.22 | -4.04 | 0.09 | 0.82 | 2.58 / 4.13 |
| perp XRP vs XRPUSDC | 0.99 | 33,618 | 7.73 | 4.78 / 10.34 | 7.73 | 0.00 | -4.04 | 11.77 | 0.90 | 2.87 / 4.25 |
| perp DOGE vs DOGEUSDT | 1.00 | 28,197 | 7.07 | 4.37 / 9.36 | -5.15 | 12.22 | -5.18 | 0.03 | 0.96 | 2.98 / 5.27 |
| perp DOGE vs DOGEUSDC | 1.00 | 26,790 | 6.75 | 3.63 / 9.21 | 6.75 | 0.00 | -5.18 | 11.93 | 1.05 | 3.02 / 5.04 |
| perp ZEC vs ZECUSDT | 0.94 | 42,468 | 18.66 | 14.80 / 23.76 | 6.43 | 12.22 | 6.45 | -0.02 | 1.54 | 4.74 / 6.08 |
| perp ZEC vs ZECUSDC | 0.97 | 42,379 | 17.80 | 13.37 / 23.40 | 17.80 | 0.00 | 6.48 | 11.31 | 1.74 | 5.41 / 8.24 |
| perp NEAR vs NEARUSDT | 0.99 | 37,692 | 10.69 | 6.26 / 15.46 | -1.54 | 12.23 | -1.05 | -0.49 | 1.81 | 5.51 / 9.88 |
| perp NEAR vs NEARUSDC | 0.99 | 36,313 | 12.68 | 7.60 / 17.35 | 12.68 | 0.00 | -1.05 | 13.73 | 1.73 | 5.78 / 9.74 |
| perp PUMP vs PUMPUSDT | 1.00 | 28,492 | 14.04 | 8.33 / 19.99 | 1.81 | 12.22 | 1.57 | 0.24 | 2.35 | 7.49 / 7.77 |
| perp ENA vs ENAUSDT | 1.00 | 25,325 | 11.88 | 4.79 / 18.57 | -0.34 | 12.22 | -1.07 | 0.73 | 3.33 | 7.89 / 10.12 |
| spot HYPE/USDC vs HYPEUSDT | 1.00 | 32,938 | 0.16 | -3.19 / 3.96 | -12.05 | 12.22 | – | – | 1.28 | 3.90 / 6.06 |
| spot HYPE/USDC vs HYPEUSDC | 1.00 | 31,567 | 1.05 | -2.35 / 4.62 | 1.05 | 0.00 | – | – | 1.29 | 3.81 / 6.33 |
| spot UBTC/USDC vs BTCUSDT | 0.97 | 32,678 | -0.17 | -2.20 / 1.91 | -12.38 | 12.22 | – | – | 0.65 | 2.02 / 3.70 |
| spot UBTC/USDC vs BTCUSDC | 0.97 | 31,597 | 0.17 | -1.84 / 2.19 | 0.17 | 0.00 | – | – | 0.70 | 2.37 / 3.62 |
| spot UETH/USDC vs ETHUSDT | 0.98 | 34,543 | -0.63 | -2.65 / 2.20 | -12.83 | 12.22 | – | – | 0.81 | 2.25 / 3.88 |
| spot UETH/USDC vs ETHUSDC | 0.97 | 32,719 | -0.49 | -2.62 / 2.09 | -0.49 | 0.00 | – | – | 0.78 | 2.25 / 3.72 |
| spot USOL/USDC vs SOLUSDT | 1.00 | 28,321 | 1.19 | -0.88 / 3.39 | -11.02 | 12.22 | – | – | 0.84 | 2.64 / 4.50 |
| spot USOL/USDC vs SOLUSDC | 1.00 | 26,929 | 0.99 | -1.05 / 3.03 | 0.99 | 0.00 | – | – | 0.84 | 2.47 / 3.90 |
| spot UZEC/USDC vs ZECUSDT | 0.96 | 31,993 | 1.13 | -2.00 / 5.07 | -11.08 | 12.22 | – | – | 1.30 | 3.89 / 5.84 |
| spot UZEC/USDC vs ZECUSDC | 0.98 | 31,721 | 0.28 | -3.37 / 4.50 | 0.28 | 0.00 | – | – | 1.47 | 4.38 / 7.10 |

### T2. Executable edge after both taker fees and VWAP slippage, basis-adjusted (headline)

Edge = best of (sell HL/buy Binance, buy HL/sell Binance) − trailing 5-min median gap − (HL taker + Binance taker with BNB). Values are bp. 'max' is the single best observation in the window.

| pair | fee bp | $1k p99.9 / max | $10k p99.9 / max | $50k p99.9 / max | time >0 at $1k | positive events | events confirmed by a fresh Binance poll |
|---|---|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 12.000 | -8.58 / -5.63 | -8.92 / -5.63 | -8.99 / -5.63 | 0.0000% | 0 | 0 |
| perp BTC vs BTCUSDC | 11.625 | -7.75 / -4.57 | -8.40 / -6.96 | -9.21 / -7.46 | 0.0000% | 0 | 0 |
| perp ETH vs ETHUSDT | 12.000 | -7.66 / -2.38 | -7.83 / -2.38 | -8.71 / -2.43 | 0.0000% | 0 | 0 |
| perp ETH vs ETHUSDC | 11.625 | -8.05 / -1.90 | -9.04 / -6.65 | -10.39 / -8.15 | 0.0000% | 0 | 0 |
| perp SOL vs SOLUSDT | 12.000 | -8.53 / -5.36 | -8.54 / -5.43 | -10.19 / -6.61 | 0.0000% | 0 | 0 |
| perp SOL vs SOLUSDC | 11.625 | -8.54 / -5.37 | -9.53 / -6.98 | -12.14 / -9.51 | 0.0000% | 0 | 0 |
| perp HYPE vs HYPEUSDT | 12.000 | -8.19 / -4.38 | -10.70 / -7.79 | -13.10 / -9.86 | 0.0000% | 0 | 0 |
| perp HYPE vs HYPEUSDC | 11.625 | -9.78 / -8.03 | -11.19 / -9.12 | -13.69 / -11.92 | 0.0000% | 0 | 0 |
| perp XRP vs XRPUSDT | 12.000 | -9.20 / -7.60 | -9.53 / -7.84 | -10.65 / -9.40 | 0.0000% | 0 | 0 |
| perp XRP vs XRPUSDC | 11.625 | -8.69 / -7.20 | -9.82 / -8.37 | -11.22 / -9.71 | 0.0000% | 0 | 0 |
| perp DOGE vs DOGEUSDT | 12.000 | -9.63 / -6.67 | -10.82 / -9.01 | -13.30 / -11.25 | 0.0000% | 0 | 0 |
| perp DOGE vs DOGEUSDC | 11.625 | -10.25 / -7.42 | -12.30 / -9.41 | -16.77 / -16.05 | 0.0000% | 0 | 0 |
| perp ZEC vs ZECUSDT | 12.000 | -6.67 / 1.49 | -7.34 / -0.13 | -9.07 / -4.56 | 0.0059% | 1 | 0 |
| perp ZEC vs ZECUSDC | 11.625 | -6.81 / 3.07 | -11.51 / 2.23 | -14.42 / -4.14 | 0.0048% | 1 | 1 |
| perp NEAR vs NEARUSDT | 12.000 | -4.88 / -0.03 | -8.16 / -2.26 | -14.12 / -6.59 | 0.0000% | 0 | 0 |
| perp NEAR vs NEARUSDC | 11.625 | -6.38 / -1.11 | -13.02 / -5.54 | -21.04 / -19.11 | 0.0000% | 0 | 0 |
| perp PUMP vs PUMPUSDT | 12.000 | -8.17 / 1.87 | -13.11 / -9.27 | -23.45 / -19.27 | 0.0028% | 1 | 0 |
| perp ENA vs ENAUSDT | 12.000 | -9.04 / -5.61 | -13.21 / -11.32 | -18.80 / -17.46 | 0.0000% | 0 | 0 |
| spot HYPE/USDC vs HYPEUSDT | 14.500 | -10.23 / -4.46 | -13.23 / -10.38 | -16.10 / -14.84 | 0.0000% | 0 | 0 |
| spot HYPE/USDC vs HYPEUSDC | 14.125 | -11.40 / -7.88 | -13.72 / -11.33 | -16.47 / -14.06 | 0.0000% | 0 | 0 |
| spot UBTC/USDC vs BTCUSDT | 14.500 | -11.26 / -8.17 | -11.46 / -9.42 | -12.10 / -9.46 | 0.0000% | 0 | 0 |
| spot UBTC/USDC vs BTCUSDC | 14.125 | -10.85 / -8.32 | -11.12 / -9.06 | -12.32 / -9.60 | 0.0000% | 0 | 0 |
| spot UETH/USDC vs ETHUSDT | 14.500 | -11.50 / -6.02 | -12.29 / -6.20 | -13.11 / -6.90 | 0.0000% | 0 | 0 |
| spot UETH/USDC vs ETHUSDC | 14.125 | -11.33 / -5.56 | -12.51 / -11.01 | -14.13 / -12.64 | 0.0000% | 0 | 0 |
| spot USOL/USDC vs SOLUSDT | 14.500 | -11.97 / -8.87 | -13.09 / -8.92 | -15.58 / -12.95 | 0.0000% | 0 | 0 |
| spot USOL/USDC vs SOLUSDC | 14.125 | -11.93 / -7.79 | -14.21 / -9.46 | -17.73 / -14.61 | 0.0000% | 0 | 0 |
| spot UZEC/USDC vs ZECUSDT | 14.500 | -10.66 / -1.32 | -13.49 / -8.84 | -18.52 / -17.32 | 0.0000% | 0 | 0 |
| spot UZEC/USDC vs ZECUSDC | 14.125 | -11.32 / -0.89 | -16.80 / -5.91 | -21.05 / -13.77 | 0.0000% | 0 | 0 |

### T3. Same edge under other variants ($1k max bp / events / $ per day at 250 ms latency)

| pair | taker_bnb_rawlevel | taker_bnb_basisadj | taker_nobnb_basisadj | taker_bnb_basisadj60s | taker_bnb_basisadj_roundtrip |
|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 5.53 / 110 / $2,935 | -5.63 / 0 / $0 | -8.13 / 0 / $0 | -5.56 / 0 / $0 | -17.63 / 0 / $0 |
| perp BTC vs BTCUSDC | 6.83 / 299 / $6,376 | -4.57 / 0 / $0 | -6.94 / 0 / $0 | -4.45 / 0 / $0 | -16.19 / 0 / $0 |
| perp ETH vs ETHUSDT | 6.53 / 12 / $1,416 | -2.38 / 0 / $0 | -4.88 / 0 / $0 | -2.73 / 0 / $0 | -14.38 / 0 / $0 |
| perp ETH vs ETHUSDC | 7.10 / 18 / $117 | -1.90 / 0 / $0 | -4.28 / 0 / $0 | -2.10 / 0 / $0 | -13.53 / 0 / $0 |
| perp SOL vs SOLUSDT | 3.85 / 32 / $101 | -5.36 / 0 / $0 | -7.86 / 0 / $0 | -5.08 / 0 / $0 | -17.36 / 0 / $0 |
| perp SOL vs SOLUSDC | 1.86 / 27 / $13 | -5.37 / 0 / $0 | -7.74 / 0 / $0 | -5.05 / 0 / $0 | -16.99 / 0 / $0 |
| perp HYPE vs HYPEUSDT | -0.22 / 0 / $0 | -4.38 / 0 / $0 | -6.88 / 0 / $0 | -4.97 / 0 / $0 | -16.39 / 0 / $0 |
| perp HYPE vs HYPEUSDC | -2.62 / 0 / $0 | -8.03 / 0 / $0 | -10.40 / 0 / $0 | -8.35 / 0 / $0 | -19.65 / 0 / $0 |
| perp XRP vs XRPUSDT | 1.20 / 1 / $3 | -7.60 / 0 / $0 | -10.10 / 0 / $0 | -7.81 / 0 / $0 | -19.60 / 0 / $0 |
| perp XRP vs XRPUSDC | 0.90 / 2 / $4 | -7.20 / 0 / $0 | -9.58 / 0 / $0 | -7.31 / 0 / $0 | -18.83 / 0 / $0 |
| perp DOGE vs DOGEUSDT | -1.61 / 0 / $0 | -6.67 / 0 / $0 | -9.17 / 0 / $0 | -6.93 / 0 / $0 | -18.67 / 0 / $0 |
| perp DOGE vs DOGEUSDC | -3.24 / 0 / $0 | -7.42 / 0 / $0 | -9.80 / 0 / $0 | -7.61 / 0 / $0 | -19.05 / 0 / $0 |
| perp ZEC vs ZECUSDT | 12.65 / 564 / $33,968 | 1.49 / 1 / $0 | -1.01 / 0 / $0 | 1.79 / 1 / $0 | -10.51 / 0 / $0 |
| perp ZEC vs ZECUSDC | 13.79 / 829 / $11,648 | 3.07 / 1 / $0 | 0.69 / 1 / $0 | 3.30 / 1 / $0 | -8.56 / 0 / $0 |
| perp NEAR vs NEARUSDT | 10.34 / 200 / $955 | -0.03 / 0 / $0 | -2.53 / 0 / $0 | 0.07 / 1 / $0 | -12.03 / 0 / $0 |
| perp NEAR vs NEARUSDC | 9.86 / 433 / $811 | -1.11 / 0 / $0 | -3.49 / 0 / $0 | -0.47 / 0 / $0 | -12.74 / 0 / $0 |
| perp PUMP vs PUMPUSDT | 17.94 / 432 / $393 | 1.87 / 1 / $0 | -0.63 / 0 / $0 | 1.88 / 1 / $0 | -10.13 / 0 / $0 |
| perp ENA vs ENAUSDT | 5.22 / 56 / $65 | -5.61 / 0 / $0 | -8.11 / 0 / $0 | -6.59 / 0 / $0 | -17.61 / 0 / $0 |
| spot HYPE/USDC vs HYPEUSDT | -4.06 / 0 / $0 | -4.46 / 0 / $0 | -6.96 / 0 / $0 | -5.33 / 0 / $0 | -18.96 / 0 / $0 |
| spot HYPE/USDC vs HYPEUSDC | -6.42 / 0 / $0 | -7.88 / 0 / $0 | -10.25 / 0 / $0 | -8.61 / 0 / $0 | -22.00 / 0 / $0 |
| spot UBTC/USDC vs BTCUSDT | -7.79 / 0 / $0 | -8.17 / 0 / $0 | -10.67 / 0 / $0 | -8.57 / 0 / $0 | -22.67 / 0 / $0 |
| spot UBTC/USDC vs BTCUSDC | -7.74 / 0 / $0 | -8.32 / 0 / $0 | -10.69 / 0 / $0 | -8.41 / 0 / $0 | -22.44 / 0 / $0 |
| spot UETH/USDC vs ETHUSDT | -7.16 / 0 / $0 | -6.02 / 0 / $0 | -8.52 / 0 / $0 | -6.14 / 0 / $0 | -20.52 / 0 / $0 |
| spot UETH/USDC vs ETHUSDC | -6.59 / 0 / $0 | -5.56 / 0 / $0 | -7.93 / 0 / $0 | -5.56 / 0 / $0 | -19.68 / 0 / $0 |
| spot USOL/USDC vs SOLUSDT | -8.28 / 0 / $0 | -8.87 / 0 / $0 | -11.37 / 0 / $0 | -9.07 / 0 / $0 | -23.37 / 0 / $0 |
| spot USOL/USDC vs SOLUSDC | -8.84 / 0 / $0 | -7.79 / 0 / $0 | -10.16 / 0 / $0 | -7.92 / 0 / $0 | -21.91 / 0 / $0 |
| spot UZEC/USDC vs ZECUSDT | -2.93 / 0 / $0 | -1.32 / 0 / $0 | -3.82 / 0 / $0 | -1.61 / 0 / $0 | -15.82 / 0 / $0 |
| spot UZEC/USDC vs ZECUSDC | -2.56 / 0 / $0 | -0.89 / 0 / $0 | -3.27 / 0 / $0 | -0.96 / 0 / $0 | -15.02 / 0 / $0 |

### T4. Break-even view: share of time the fee-free executable transient ($1k, spreads + slippage paid) exceeds X bp

| pair | >1bp | >2bp | >4bp | >6bp | >9bp | >12bp | max bp | $10k max bp |
|---|---|---|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 8.825% | 0.720% | 0.044% | 0.003% | 0.000% | 0.000% | 6.37 | 6.37 |
| perp BTC vs BTCUSDC | 9.225% | 1.166% | 0.064% | 0.003% | 0.000% | 0.000% | 7.06 | 4.66 |
| perp ETH vs ETHUSDT | 7.291% | 1.039% | 0.118% | 0.018% | 0.012% | 0.000% | 9.62 | 9.62 |
| perp ETH vs ETHUSDC | 9.391% | 1.194% | 0.056% | 0.013% | 0.006% | 0.000% | 9.72 | 4.98 |
| perp SOL vs SOLUSDT | 3.143% | 0.632% | 0.047% | 0.000% | 0.000% | 0.000% | 6.64 | 6.57 |
| perp SOL vs SOLUSDC | 2.289% | 0.488% | 0.018% | 0.008% | 0.000% | 0.000% | 6.26 | 4.65 |
| perp HYPE vs HYPEUSDT | 4.620% | 0.888% | 0.071% | 0.024% | 0.000% | 0.000% | 7.62 | 4.21 |
| perp HYPE vs HYPEUSDC | 0.235% | 0.085% | 0.000% | 0.000% | 0.000% | 0.000% | 3.60 | 2.51 |
| perp XRP vs XRPUSDT | 2.288% | 0.420% | 0.012% | 0.000% | 0.000% | 0.000% | 4.40 | 4.16 |
| perp XRP vs XRPUSDC | 3.325% | 0.586% | 0.026% | 0.000% | 0.000% | 0.000% | 4.42 | 3.25 |
| perp DOGE vs DOGEUSDT | 0.632% | 0.153% | 0.016% | 0.000% | 0.000% | 0.000% | 5.33 | 2.99 |
| perp DOGE vs DOGEUSDC | 0.114% | 0.024% | 0.001% | 0.000% | 0.000% | 0.000% | 4.20 | 2.21 |
| perp ZEC vs ZECUSDT | 18.705% | 7.560% | 1.121% | 0.017% | 0.008% | 0.006% | 13.49 | 11.87 |
| perp ZEC vs ZECUSDC | 4.148% | 1.862% | 0.206% | 0.036% | 0.005% | 0.002% | 14.69 | 13.86 |
| perp NEAR vs NEARUSDT | 5.428% | 1.497% | 0.497% | 0.143% | 0.030% | 0.000% | 11.97 | 9.74 |
| perp NEAR vs NEARUSDC | 1.258% | 0.636% | 0.160% | 0.042% | 0.009% | 0.000% | 10.51 | 6.09 |
| perp PUMP vs PUMPUSDT | 0.338% | 0.184% | 0.030% | 0.007% | 0.003% | 0.003% | 13.87 | 2.73 |
| perp ENA vs ENAUSDT | 0.866% | 0.486% | 0.019% | 0.015% | 0.000% | 0.000% | 6.39 | 0.68 |
| spot HYPE/USDC vs HYPEUSDT | 4.538% | 1.110% | 0.102% | 0.012% | 0.009% | 0.000% | 10.04 | 4.12 |
| spot HYPE/USDC vs HYPEUSDC | 0.342% | 0.147% | 0.017% | 0.003% | 0.000% | 0.000% | 6.25 | 2.80 |
| spot UBTC/USDC vs BTCUSDT | 4.147% | 0.528% | 0.009% | 0.001% | 0.000% | 0.000% | 6.33 | 5.08 |
| spot UBTC/USDC vs BTCUSDC | 5.070% | 0.820% | 0.030% | 0.000% | 0.000% | 0.000% | 5.81 | 5.07 |
| spot UETH/USDC vs ETHUSDT | 5.608% | 0.448% | 0.032% | 0.015% | 0.000% | 0.000% | 8.48 | 8.30 |
| spot UETH/USDC vs ETHUSDC | 5.216% | 0.435% | 0.013% | 0.009% | 0.000% | 0.000% | 8.56 | 3.11 |
| spot USOL/USDC vs SOLUSDT | 0.863% | 0.235% | 0.029% | 0.000% | 0.000% | 0.000% | 5.63 | 5.58 |
| spot USOL/USDC vs SOLUSDC | 0.689% | 0.101% | 0.007% | 0.005% | 0.000% | 0.000% | 6.34 | 4.67 |
| spot UZEC/USDC vs ZECUSDT | 2.870% | 0.771% | 0.063% | 0.019% | 0.006% | 0.006% | 13.18 | 5.66 |
| spot UZEC/USDC vs ZECUSDC | 0.528% | 0.187% | 0.026% | 0.011% | 0.005% | 0.002% | 13.23 | 8.21 |

### T5. Persistence of fee-free transient runs ($1k): runs per hour and duration quantiles (ms, PC receipt clock)

| pair | >2 bp runs/h | >2 bp p25 / p50 / p90 ms | >4 bp runs/h | >4 bp p25 / p50 / p90 ms | >6 bp runs/h | >6 bp p50 ms | share of >4 bp runs confirmed by a fresh Binance poll |
|---|---|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 89.9 | 86 / 221 / 604 | 4.1 | 187 / 243 / 744 | 1.0 | 105 | 75% |
| perp BTC vs BTCUSDC | 115.3 | 176 / 342 / 692 | 7.2 | 140 / 261 / 636 | 1.0 | 105 | 29% |
| perp ETH vs ETHUSDT | 110.0 | 151 / 264 / 608 | 13.2 | 155 / 269 / 600 | 1.0 | 654 | 62% |
| perp ETH vs ETHUSDC | 125.2 | 160 / 323 / 592 | 7.2 | 89 / 269 / 507 | 1.0 | 443 | 29% |
| perp SOL vs SOLUSDT | 75.7 | 159 / 268 / 534 | 7.1 | 182 / 264 / 342 | 1.0 | 5 | 43% |
| perp SOL vs SOLUSDC | 68.7 | 94 / 207 / 555 | 3.0 | 189 / 212 / 268 | 1.0 | 282 | 67% |
| perp HYPE vs HYPEUSDT | 129.5 | 118 / 208 / 488 | 14.5 | 59 / 112 / 391 | 3.1 | 285 | 21% |
| perp HYPE vs HYPEUSDC | 15.5 | 90 / 160 / 417 | 0.0 | – / – / – | 0.0 | – | – |
| perp XRP vs XRPUSDT | 53.5 | 101 / 242 / 559 | 1.0 | 443 / 443 / 443 | 0.0 | – | 0% |
| perp XRP vs XRPUSDC | 68.7 | 107 / 212 / 503 | 2.0 | 458 / 472 / 496 | 0.0 | – | 0% |
| perp DOGE vs DOGEUSDT | 21.1 | 132 / 265 / 435 | 3.0 | 150 / 240 / 264 | 0.0 | – | 33% |
| perp DOGE vs DOGEUSDC | 5.0 | 43 / 223 / 278 | 1.0 | 43 / 43 / 43 | 0.0 | – | 0% |
| perp ZEC vs ZECUSDT | 380.5 | 134 / 320 / 1,277 | 58.3 | 124 / 287 / 1,431 | 5.3 | 84 | 47% |
| perp ZEC vs ZECUSDC | 104.5 | 134 / 266 / 839 | 18.6 | 157 / 289 / 960 | 5.2 | 199 | 22% |
| perp NEAR vs NEARUSDT | 206.1 | 94 / 216 / 467 | 73.8 | 98 / 223 / 477 | 26.3 | 168 | 27% |
| perp NEAR vs NEARUSDC | 103.1 | 106 / 218 / 431 | 28.3 | 93 / 191 / 384 | 10.1 | 153 | 4% |
| perp PUMP vs PUMPUSDT | 28.1 | 118 / 214 / 454 | 5.0 | 116 / 145 / 404 | 2.0 | 130 | 0% |
| perp ENA vs ENAUSDT | 22.0 | 200 / 353 / 2,871 | 3.0 | 89 / 172 / 451 | 1.0 | 521 | 33% |
| spot HYPE/USDC vs HYPEUSDT | 120.3 | 159 / 282 / 557 | 16.0 | 53 / 181 / 540 | 1.0 | 440 | 31% |
| spot HYPE/USDC vs HYPEUSDC | 16.0 | 184 / 270 / 619 | 5.0 | 56 / 102 / 231 | 1.0 | 102 | 0% |
| spot UBTC/USDC vs BTCUSDT | 54.6 | 103 / 213 / 554 | 2.1 | 110 / 160 / 240 | 1.0 | 32 | 50% |
| spot UBTC/USDC vs BTCUSDC | 85.3 | 113 / 275 / 582 | 2.1 | 367 / 522 / 770 | 0.0 | – | 50% |
| spot UETH/USDC vs ETHUSDT | 56.0 | 117 / 203 / 478 | 3.1 | 234 / 309 / 585 | 1.0 | 522 | 67% |
| spot UETH/USDC vs ETHUSDC | 60.0 | 107 / 185 / 556 | 1.0 | 443 / 443 / 443 | 1.0 | 311 | 0% |
| spot USOL/USDC vs SOLUSDT | 30.1 | 163 / 226 / 536 | 5.0 | 160 / 181 / 281 | 0.0 | – | 40% |
| spot USOL/USDC vs SOLUSDC | 18.0 | 67 / 155 / 404 | 1.0 | 236 / 236 / 236 | 1.0 | 181 | 0% |
| spot UZEC/USDC vs ZECUSDT | 98.1 | 113 / 216 / 528 | 12.5 | 35 / 94 / 428 | 3.1 | 201 | 17% |
| spot UZEC/USDC vs ZECUSDC | 27.5 | 135 / 212 / 419 | 4.1 | 200 / 223 / 296 | 2.0 | 200 | 50% |

### T6. Maker-taker variants (basis-adjusted)

Quote level = share of time a resting quote at the touch would be in the money if filled (upper bound, fill not guaranteed). HL-maker fill sim = HL ask/bid resting at Binance $10k VWAP × (1 + basis + fees + θ), filled by real HL taker prints, hedged at the first Binance poll sent after the print arrived.

| pair | rest HL/take BN: fee, max bp, time in money | rest BN/take HL: fee, max bp, time in money | HL-maker sim θ=0: fills, realized bp, $/day | θ=2 bp: fills, $/day | θ=5 bp: fills, $/day |
|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 9.000, -1.22, 0.000% | 12.000, -5.63, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp BTC vs BTCUSDC | 8.625, -1.40, 0.000% | 12.000, -4.94, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp ETH vs ETHUSDT | 9.000, 1.21, 0.019% | 12.000, -2.32, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp ETH vs ETHUSDC | 8.625, 1.68, 0.013% | 12.000, -2.22, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp SOL vs SOLUSDT | 9.000, -2.15, 0.000% | 12.000, -3.95, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp SOL vs SOLUSDC | 8.625, -2.22, 0.000% | 12.000, -4.33, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp HYPE vs HYPEUSDT | 9.000, 2.20, 0.008% | 12.000, -1.14, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp HYPE vs HYPEUSDC | 8.625, -3.94, 0.000% | 12.000, -0.03, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp XRP vs XRPUSDT | 9.000, -3.24, 0.000% | 12.000, -6.54, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp XRP vs XRPUSDC | 8.625, -2.47, 0.000% | 12.000, -6.51, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp DOGE vs DOGEUSDT | 9.000, -2.83, 0.000% | 12.000, -4.91, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp DOGE vs DOGEUSDC | 8.625, -3.59, 0.000% | 12.000, -5.64, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| perp ZEC vs ZECUSDT | 9.000, 4.61, 0.016% | 12.000, 1.61, 0.006% | 0, –, $0 | 0, $0 | 0, $0 |
| perp ZEC vs ZECUSDC | 8.625, 6.20, 0.008% | 12.000, 6.25, 0.021% | 1, 0.29, $0 | 1, $1 | 1, $1 |
| perp NEAR vs NEARUSDT | 9.000, 5.68, 0.088% | 12.000, 3.20, 0.041% | 0, –, $0 | 0, $0 | 0, $0 |
| perp NEAR vs NEARUSDC | 8.625, 3.29, 0.028% | 12.000, 3.42, 0.054% | 0, –, $0 | 0, $0 | 0, $0 |
| perp PUMP vs PUMPUSDT | 9.000, 12.50, 0.039% | 12.000, 7.17, 0.005% | 1, -18.35, $-441 | 1, $-393 | 1, $-321 |
| perp ENA vs ENAUSDT | 9.000, 5.88, 0.010% | 12.000, 4.21, 0.588% | 1, -9.83, $-216 | 0, $0 | 0, $0 |
| spot HYPE/USDC vs HYPEUSDT | 11.500, 1.04, 0.005% | 14.500, -1.22, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot HYPE/USDC vs HYPEUSDC | 11.125, -4.00, 0.000% | 14.500, -0.14, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UBTC/USDC vs BTCUSDT | 11.500, -2.20, 0.000% | 14.500, -8.17, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UBTC/USDC vs BTCUSDC | 11.125, -2.34, 0.000% | 14.500, -8.69, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UETH/USDC vs ETHUSDT | 11.500, -1.84, 0.000% | 14.500, -5.96, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UETH/USDC vs ETHUSDC | 11.125, -1.38, 0.000% | 14.500, -5.88, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot USOL/USDC vs SOLUSDT | 11.500, -2.68, 0.000% | 14.500, -7.46, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot USOL/USDC vs SOLUSDC | 11.125, -1.60, 0.000% | 14.500, -6.75, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UZEC/USDC vs ZECUSDT | 11.500, 3.87, 0.012% | 14.500, -1.19, 0.000% | 0, –, $0 | 0, $0 | 0, $0 |
| spot UZEC/USDC vs ZECUSDC | 11.125, 7.02, 0.016% | 14.500, 2.30, 0.005% | 0, –, $0 | 0, $0 | 0, $0 |

### T7. Contrast: what a naive monitor would report (raw level incl. FX/premium basis, taker+BNB fees)

| pair | positive events | share sell-HL | median duration ms | $/day @0 ms | @250 ms | @1000 ms | one-way inventory it would pile up (USD) |
|---|---|---|---|---|---|---|---|
| perp BTC vs BTCUSDT | 110 | 100% | 297 | $4,135 | $2,935 | $264 | 1,700,000 |
| perp BTC vs BTCUSDC | 299 | 100% | 368 | $10,514 | $6,376 | $1,649 | 4,676,000 |
| perp ETH vs ETHUSDT | 12 | 100% | 442 | $1,275 | $1,416 | $0 | 300,000 |
| perp ETH vs ETHUSDC | 18 | 100% | 336 | $174 | $117 | $0 | 71,000 |
| perp SOL vs SOLUSDT | 32 | 100% | 198 | $359 | $101 | $1 | 76,000 |
| perp SOL vs SOLUSDC | 27 | 100% | 206 | $57 | $13 | $0 | 9,000 |
| perp XRP vs XRPUSDT | 1 | 100% | 443 | $23 | $3 | $0 | 1,000 |
| perp XRP vs XRPUSDC | 2 | 100% | 472 | $4 | $4 | $0 | 2,000 |
| perp ZEC vs ZECUSDT | 564 | 100% | 2,344 | $31,722 | $33,968 | $38,623 | 3,601,000 |
| perp ZEC vs ZECUSDC | 829 | 100% | 1,503 | $9,859 | $11,648 | $15,199 | 2,787,000 |
| perp NEAR vs NEARUSDT | 200 | 100% | 264 | $1,575 | $955 | $105 | 267,000 |
| perp NEAR vs NEARUSDC | 433 | 100% | 294 | $1,648 | $811 | $235 | 316,000 |
| perp PUMP vs PUMPUSDT | 432 | 100% | 341 | $638 | $393 | $122 | 314,000 |
| perp ENA vs ENAUSDT | 56 | 100% | 228 | $144 | $65 | $20 | 26,000 |

### T8. Lead-lag of mid returns, 250 ms grid (corr by lag; + = Binance moves first)

| coin | −500 | −250 | 0 | +250 | +500 | +750 | +1000 | argmax |
|---|---|---|---|---|---|---|---|---|
| BTC | 0.050 | 0.070 | 0.161 | 0.271 | 0.307 | 0.238 | 0.103 | 500 ms |
| ETH | 0.060 | 0.066 | 0.144 | 0.304 | 0.346 | 0.203 | 0.100 | 500 ms |
| SOL | 0.024 | 0.059 | 0.137 | 0.243 | 0.365 | 0.181 | 0.096 | 500 ms |
| HYPE | 0.036 | 0.093 | 0.178 | 0.306 | 0.232 | 0.112 | 0.027 | 250 ms |
| XRP | 0.053 | 0.119 | 0.210 | 0.337 | 0.245 | 0.154 | 0.074 | 250 ms |
| DOGE | 0.056 | 0.129 | 0.224 | 0.293 | 0.244 | 0.138 | 0.055 | 250 ms |
| ZEC | 0.050 | 0.102 | 0.228 | 0.374 | 0.329 | 0.157 | 0.086 | 250 ms |

### T9. Coarse history, 1-minute closes (2026-11-23, 2026-11-24, 2026-11-25; Binance archive for the last day may be missing)

Binance USDCUSDT 1m close: mean 11.364 bp above par (p1 8.7, p99 15.6).

| coin | minutes | HL perp − Binance perp, raw numbers (bp) | hourly-mean range | abs transient vs trailing 60 min p50 / p99 / p99.9 | share >6 bp | share >9 bp | HL perp − Binance spot, raw numbers | Binance perp − spot |
|---|---|---|---|---|---|---|---|---|
| BTC | 2,880 | -0.03 | -3.76 … 4.63 | 0.79 / 4.09 / 8.00 | 0.14% | 0.07% | -4.53 | -4.49 |
| ETH | 2,880 | -0.42 | -2.90 … 4.06 | 0.94 / 4.79 / 8.83 | 0.39% | 0.07% | -5.55 | -5.12 |
| SOL | 2,880 | 0.51 | -3.74 … 5.11 | 1.23 / 5.99 / 9.02 | 0.95% | 0.10% | -5.32 | -5.82 |
| XRP | 2,880 | 0.25 | -3.31 … 4.60 | 1.64 / 9.12 / 13.00 | 5.37% | 1.09% | -5.52 | -5.77 |
| DOGE | 2,880 | 0.12 | -3.65 … 4.63 | 2.44 / 14.71 / 19.65 | 14.67% | 4.14% | -6.22 | -6.33 |
| HYPE | 2,880 | -8.17 | -11.99 … -2.69 | 1.32 / 6.52 / 11.12 | 1.26% | 0.25% | -14.15 | -5.97 |
| ZEC | 2,880 | 1.97 | -3.82 … 6.37 | 1.75 / 8.74 / 12.77 | 5.93% | 0.81% | -3.14 | -5.10 |
| NEAR | 2,880 | 1.22 | -2.68 … 6.64 | 2.22 / 10.67 / 16.23 | 8.04% | 2.17% | -5.27 | -6.48 |

