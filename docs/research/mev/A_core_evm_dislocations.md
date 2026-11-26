# A — HyperCore ↔ HyperEVM pool dislocations ("CEX-DEX" arbitrage on Hyperliquid)

Research sub-agent report, 2026-11-26. READ-ONLY measurement: no keys, no signing, no transactions. Everything under
`research_data/A_*` reproduces it; rerun with `node A_sampler.mjs 60`, then `node A_chain_extras.mjs quotes|logs`,
`python A_analyze.py` and `python A_swaps.py`.

> **Verdict: not worth building.** The hypothesis is right about the *structure*: a pool fee plus one HyperCore taker
> fee is a much lower hurdle than two pool fees. It fails on the *data*.
>
> * **The 5 bp pools** are held inside the cheap hurdle. Their deviation from Core is p95 6.5–7.2 bp, while a closed
>   round trip needs ≈ 9.7 bp (perp hedge) to ≈ 13.7 bp (spot hedge) *before* price impact. One incumbent contract
>   already trades them whenever they drift about 3.7 bp.
> * **The 30 bp pools** wander about ±30 bp but stay inside their own fee band. Aggregator retail flow removes the
>   excess for free.
> * **Base-tier fees, all 11 pools, raw:** spot hedge **$0.57/day** (haircut $0.29), perp hedge **$2.88/day** (haircut
>   **$1.44**).
> * **Even free hedging** (a hypothetical 0 bp Core cost) is capped at about $104/day raw, or $52/day after the
>   haircut, in captures of ~$0.01 each.
> * **What to build:** nothing for this route. §8 lists the conditions under which it would be worth re-measuring.

## 1. Hypothesis and what was measured

HyperEVM AMM pools might lag HyperCore's order books, the venue where price discovery happens. If they do,
an arbitrage between a pool and the HyperCore book needs to clear one pool fee plus one HyperCore taker fee. That is
about 12 bp on a 5 bp pool, against 35–60 bp for pool-to-pool.

The test asks whether pools sit far enough from the Core books, often enough and for long enough, that a *closed*
round trip makes money after every fee, AMM price impact and book slippage, and how much per day.

## 2. Method

**Sampler** (`research_data/A_sampler.mjs`). It ran for 60 minutes with one tick every 2.0 s:

* **EVM side.** One `eth_call` per tick to Multicall3 `aggregate3` at `latest`. It returns, atomically at one block:
  * block number and timestamp;
  * `slot0` (or Algebra `globalState`, which carries the live dynamic fee) and `liquidity()` for all 11 `POOLS`;
  * the HyperCore read precompiles for that block: `l1BlockNumber` (0x809), and `bbo` (0x80e) for 5 spot pairs and 3 perps.

  This is exactly what a contract executing in that block would see. All 1,792 reads came from `rpc.hypurrscan.io`,
  with zero failovers. `rpc.hyperliquid.xyz/evm` was the standby, rate-limited by the running run-3 keeper.
  `rpc.hyperlend.finance` was the last resort, with a pools-only call, because that node has no HyperCore state.
* **HyperCore side.** Top-10 books over a WebSocket `l2Book` subscription with `fast:true`, which pushes about every
  0.5 s; the default subscription is throttled to about 6 s. The books covered:
  * spot: `@107` HYPE/USDC, `@142` UBTC/USDC, `@151` UETH/USDC, `@166` USDT0/USDC, `@207` HYPE/USDT0;
  * perp: HYPE, BTC, ETH.

  The run took 53,359 WebSocket messages with zero reconnects and zero REST fallbacks.
* **Clocks are kept apart** (GROUND_TRUTH): block timestamp (chain), book `time` (exchange) and receipt times (PC) are
  never mixed in one difference.
  * Book freshness: the PC receipt time of the book vs the PC receipt time of the EVM answer. Median 271 ms, p90 499 ms,
    max 763 ms.
  * EVM read round trip: p50 496 ms, p90 546 ms.
  * The swap join (§4.6) uses block numbers only.

**Analysis** (`research_data/A_analyze.py`). It looks at each sample, each of the 11 pools and each direction. Both pool
tokens' inventory is restored on HyperCore, so every route is *closed* and profit is pure USDC.

* **Pool leg.** A V3/Algebra single-tick swap from (`sqrtPriceX96`, active `L`), with the on-chain fee taken on input.
  It is validated against exact on-chain quotes (§4.5).
* **Core leg(s).** An IOC that walks the 10 sampled levels (VWAP) and pays the taker fee. A size deeper than 10 levels
  counts as unfillable.
* **Sizes.** $10 up to $100k, with the best size chosen per sample. $10 is HyperCore's minimum order value, known API
  behaviour not restated on the pages read.
* **Routes:**
  * `spot`: every leg on its spot book at 7.0 bp. USDT0 is closed on `@166` at 1.4 bp, because a stable/stable pair
    gets an 80 % lower taker fee.
  * `spot_mid`: as `spot`, but USDT0 is valued at the `@166` mid with no fee. This is optimistic: it assumes the stable
    drift nets out.
  * `direct207`: HYPE/USDT0 pools hedged on `@207` directly.
  * `perp`: legs hedged on the perp book at 4.5 bp, with prices rescaled by a *causal* trailing 5-minute median
    spot/perp basis, so a standing basis is not counted as edge.
  * `perp_1.5bp` and `perp_0bp`: **hypothetical** Core costs (perp maker rate as if every hedge filled at the touch,
    and free hedging). They only bound what a better fee tier or a maker hedge could add; neither is achievable.
* **Marginal edge.** The edge of an infinitesimal trade (no AMM impact, no depth). It is an **upper bound on the edge
  at any size** and does not depend on the AMM model.
* **$/day.** The headline is a **shadow bot**: it trades every sample whose best (direction, size) clears gas, then
  carries its own post-trade pool price until the observed pool state changes. The cross-check counts one capture per
  run of consecutive positive samples, valued at the run's first or best sample. The haircut is ×0.5, assuming we win
  half the races.
* **Gas.** Measured at 0.1 gwei base and 0 priority, so a 180k-gas swap costs **$0.0011**. It is subtracted per capture.

**Supporting checks:**
* `A_chain_extras.mjs quotes`: exact pool quotes. It `eth_call`s `pool.swap` from an address whose code is overridden
  with a 12-byte callback that reverts with the deltas, which is the Uniswap Quoter trick (nothing executes on chain).
* `A_chain_extras.mjs logs` + `A_swaps.py`: all 883 Swap events in the window, with tx senders.
* `A_mechanics_probe.mjs`: system addresses, CoreWriter and system transactions.
* `A_probe_*.mjs`: metadata, precompile and WebSocket probes, with outputs in `A_probe_*.out.*`.

**Data window:**
* Time: 2026-11-26 **00:42:27 → 01:42:23 UTC** (block timestamps).
* EVM blocks: 52,253,345 → 52,257,001.
* Samples: **1,792** with **0 errors**. The gap between samples was p50 2,009 ms, p99 2,148 ms, max 4,114 ms.
* Market: HYPE spot ranged 61.52–61.98 (75 bp range, 2 s-return sd 1.9 bp); BTC 74 bp, ETH 74 bp. It was a normal
  hour, not a volatility spike.
* **A first attempt was discarded.** Its WebSocket subscriptions were refused with "Cannot subscribe to more than 1000
  channels", the per-IP budget that other processes on this PC already use. Its books came from REST at 4–6 s
  staleness. It is archived in `research_data/A_aborted/` and not used. Run 2 adds per-coin resubscribe and a watchdog.

## 3. Fees (verified 2026-11-26)

| Item | Value | Source |
|---|---|---|
| HyperCore perp taker / maker, tier 0 | **0.045 % / 0.015 %**. Tier 1 (> $5M 14-day weighted volume) is 0.040 / 0.012; tier 3 (> $100M) 0.030 / 0.004; the best tier (> $7B) 0.024 / 0 | hyperliquid.gitbook.io/hyperliquid-docs/trading/fees |
| HyperCore spot taker / maker, tier 0 | **0.070 % / 0.040 %** (tier 1: 0.060 / 0.030) | same |
| Spot pair between two quote assets (`@166` USDT0/USDC) | "80% lower taker fees", so **0.014 %** | same |
| Aligned quote assets | 20 % lower taker fee. The pages do not say whether USDT0 or USDH qualify, so 7 bp is used for `@207` (conservative) | same + aligned-quote-assets page |
| HYPE staking discount | 5 % (> 10 HYPE) up to 40 % (> 500k HYPE) | same |
| Weighted volume | perps + 2 × spot, rolling 14 days | same |
| EVM pool fees, read on chain with `fee()` | **5 bp:** prjx_WHYPE_USDT0_500, hyperswap_WHYPE_USDT0_500, prjx_UBTC_USDT0_500. **30 bp:** the other 7 ProjectX and HyperSwap pools | `A_probe_evm.out.txt` |
| Nest Algebra WHYPE/UETH | Dynamic fee from `globalState`: **19.7–20.4 bp** (1967–2038 ppm), mean 19.98 bp | sampler |
| HyperEVM gas | 0.1 gwei base, 0 priority. A swap costs ~$0.0011; a Core→EVM transfer (200k gas) ~$0.0012 | `A_chain_extras.json` |

The cheapest *closed* hurdle on a 5 bp HYPE/USDT0 pool is:

| Hedge | Pool fee | Core taker | Stable conversion | Spread (median) | Total, before AMM impact |
|---|---|---|---|---|---|
| Spot | 5 | 7 | 1.4 | `@107` 0.32 + `@166` 0.7 | **≈ 13.7 bp** |
| Perp (plus basis risk) | 5 | 4.5 | — | HYPE perp 0.16 | **≈ 9.7 bp** |

The cross pools need two Core legs: WHYPE/UBTC, WHYPE/UETH and UBTC/UETH at 30 bp, and Nest at about 20 bp. Their
hurdle is ≈ 44 bp with spot hedges or ≈ 39 bp with perp hedges.

## 4. Results

### 4.1 Per pool: deviation, upper-bound edge and $/day

* **Deviation** = pool mid / HyperCore mid − 1; + means token0 is richer in the pool.
* **Marginal max** = the best size → 0 edge seen in 1,792 samples. It is an upper bound for any size.
* **$/day** = the shadow bot, raw (haircut = ½).
* Routes marked \* are hypothetical (Core cost below the real base-tier taker).

| pool | fee bp | abs dev p95 / max bp | marginal max, spot / perp bp | `spot` $/d | `spot_mid` $/d | `direct207` $/d | **`perp` $/d** | \*`perp_1.5bp` $/d | \*`perp_0bp` $/d | swaps/h |
|---|---|---|---|---|---|---|---|---|---|---|
| prjx_WHYPE_UBTC | 30 | 29.0 / 32.7 | −11.6 / −6.4 | 0 | 0 | – | 0 | 0 | 37.78 | 38 |
| hyperswap_WHYPE_UBTC | 30 | 29.0 / 32.9 | −11.5 / −6.3 | 0 | 0 | – | 0 | 0 | 3.86 | 32 |
| prjx_WHYPE_UETH | 30 | 26.5 / 30.8 | −14.5 / −8.4 | 0 | 0 | – | 0 | 0 | 0.10 | 18 |
| nest_WHYPE_UETH | 20 | 18.4 / 24.5 | −9.7 / −4.8 | 0 | 0 | – | 0 | 0.19 | 2.52 | 15 |
| **prjx_WHYPE_USDT0_500** | 5 | 6.5 / 10.9 | −3.5 / +1.7 | 0 | 0 | 0 | 0.29 | 9.31 | 40.25 | 419 |
| **hyperswap_WHYPE_USDT0_500** | 5 | 7.2 / 10.6 | −3.2 / +2.9 | 0 | 0 | 0 | 0.14 | 3.21 | 8.94 | 286 |
| prjx_UBTC_UETH | 30 | 14.9 / 18.7 | −25.6 / −20.7 | 0 | 0 | – | 0 | 0 | 0 | 0 |
| prjx_UBTC_USDT0_500 | 5 | 10.8 / 22.1 | +8.3 / +12.6 | 0.47 | 0.98 | – | 1.89 | 4.37 | 6.85 | 52 |
| hyperswap_WHYPE_UETH | 30 | 34.3 / 43.2 | −1.6 / +3.8 | 0 | 0 | – | 0.14 | 1.19 | 2.14 | 8 |
| prjx_WHYPE_USDT0 | 30 | 35.8 / 48.1 | +8.6 / +13.9 | 0.01 | 0.05 | 0 | 0.13 | 0.08 | 0.11 | 6 |
| hyperswap_WHYPE_USDT0 | 30 | 31.2 / 43.4 | +3.9 / +9.2 | 0.09 | 0.19 | 0 | 0.28 | 1.09 | 1.29 | 9 |
| **Total, raw** | | | | **0.57** | **1.23** | **0** | **2.88** | \*19.43 | \*103.85 | |
| **Total, haircut ½** | | | | **0.29** | **0.61** | **0** | **1.44** | \*9.72 | \*51.93 | |

Capture counts and sizes behind the $/day:

| Route | Captures in the hour | Sizes |
|---|---|---|
| `spot` | 6 | $10–$50 |
| `perp` | 39 | 20 at $10, 14 at $25, 4 at $50, 1 at $100 |
| \*`perp_1.5bp` | 174 | — |
| \*`perp_0bp` | 432 | mostly $25–$250 |

The largest single capture was **$0.018** (`spot`), **$0.031** (`perp`) and **$0.45** (\*`perp_0bp`).

The only pools that ever show a positive marginal edge at base fees are the thin ones: UBTC/USDT0_500 and the two
30 bp WHYPE/USDT0 pools. Exact quotes (§4.5) show that $1k already costs them 63–770 bp of impact, so their edge is
worth cents.

### 4.2 Executable edge by size (best direction per sample)

**At base-tier fees, the share of samples with profit > gas is 0.0 % at $1k, $5k, $25k and $100k for every pool and
every real route.** Median and best edge, in bp, for the pools that matter (full tables in
`research_data/A_results.md`):

| pool / route | $1k median / best | $5k median / best | $25k median / best | $100k median / best |
|---|---|---|---|---|
| prjx_WHYPE_USDT0_500 `spot` | −19.0 / −8.7 | −39.8 / −29.7 | −140.9 / −132.7 | unfillable (10-level book) |
| prjx_WHYPE_USDT0_500 `perp` | −14.7 / −3.5 | −35.2 / −24.2 | −135.1 / −125.7 | −498 / −481 |
| hyperswap_WHYPE_USDT0_500 `perp` | −39.2 / −27.1 | −157.3 / −145.3 | −707 / −696 | −2318 / −2307 |
| prjx_WHYPE_UBTC `perp` | −29.4 / −6.7 | −31.1 / −7.9 | −38.8 / −15.6 | −62.3 / −38.8 |
| nest_WHYPE_UETH `perp` | −34.3 / −9.8 | −54.7 / −30.7 | −154 / −131 | −508 / −490 |
| prjx_UBTC_USDT0_500 `perp` | −91 / −70 | −394 / −372 | −1661 / −1643 | −4422 / −4409 |

AMM price impact dominates above about $1k. Exact on-chain quotes of the *cost vs HyperCore mid, including the pool
fee* (block 52,253,393, buying token0) show it:

| pool | $1k | $5k | $25k | $100k |
|---|---|---|---|---|
| prjx_WHYPE_USDT0_500 | 6.5 bp | 27 bp | 134 bp | 756 bp |
| hyperswap_WHYPE_USDT0_500 | 35 bp | 182 bp | 833 bp | 2,073 bp |
| prjx_WHYPE_UBTC (the deepest) | 24 bp | 25 bp | 31 bp | 53 bp |

The best size is therefore $10–$100, where a capture is cents.

The HyperCore books were not the constraint at those sizes. Median top-10 depth per side: `@107` $8.9k, HYPE perp
$6.8k, `@142` $82k, `@151` $59k, `@166` $40k, `@207` $20k. Ten levels only cover about 1.6 bp of HYPE price, so
"unfillable" at $100k reflects the 10-level snapshot, not the venue's real depth. That never matters, because AMM
impact has already killed the trade by then.

### 4.3 Fee sensitivity (size → 0 upper bound)

Each cell is the share of samples with marginal edge > 0, then p99 and max in bp. Spot top-of-book legs, USDT0 at mid,
Core fee charged per non-stable leg.

| pool | Core fee 0 | 1.5 bp | 4.5 bp | 7 bp |
|---|---|---|---|---|
| prjx_WHYPE_USDT0_500 | 11.7 % / 2.2 / 5.2 | 3.4 % / 0.7 / 3.7 | 0.1 % / −2.3 / 0.7 | 0 % / −4.8 / −1.8 |
| hyperswap_WHYPE_USDT0_500 | 18.2 % / 3.1 / 5.6 | 7.0 % / 1.6 / 4.1 | 0.2 % / −1.4 / 1.1 | 0 % / −3.9 / −1.4 |
| prjx_WHYPE_UBTC | 1.2 % / 0.2 / 2.4 | 0 % | 0 % | 0 % |
| nest_WHYPE_UETH | 2.1 % / 1.8 / 4.3 | 0.5 % / −1.2 / 1.3 | 0 % | 0 % |
| prjx_UBTC_USDT0_500 (thin) | 43 % / 8.3 / 17.0 | 29 % / 6.8 / 15.5 | 9.2 % / 3.8 / 12.5 | 2.4 % / 1.3 / 10.0 |

Even with **zero** Core fees, the two main HYPE pools are positive in only 12–18 % of samples, and by at most
5–6 bp *before* impact. The pools are held about one pool-fee wide around Core.

### 4.4 Persistence (the latency we would need)

**Profitable runs.** These are consecutive ~2 s samples with a positive best-size profit:

| Route | Runs | 1 sample (≤ 2 s) | 2 | 3 | 4 | ≥ 5 |
|---|---|---|---|---|---|---|
| `spot` | 6 | 5 | 0 | 0 | 1 | 0 |
| `perp` | 32 | 17 | 5 | 6 | 2 | 2 |
| \*`perp_1.5bp` | 161 | 77 | 34 | 17 | 5 | 28 |

**Dislocation episodes by size of deviation.** These count consecutive samples whose mid deviation exceeds a threshold,
whether or not it is profitable. Each cell gives the share of time, the number of episodes, then the run length in
samples (p50 / p90 / max).

| pool | > 5 bp | > 10 bp | > 20 bp | > 30 bp |
|---|---|---|---|---|
| prjx_WHYPE_USDT0_500 | 15 % / 114 / 1 / 5 / 13 | 1 episode (1 sample) | – | – |
| hyperswap_WHYPE_USDT0_500 | 21 % / 118 / 2 / 6 / 18 | 3 episodes (1 sample each) | – | – |
| prjx_UBTC_USDT0_500 | 45 % / 71 / 4 / 35 / 59 | 8 % / 33 / 3 / 8 / 26 | 1 sample | – |
| prjx_WHYPE_UBTC | 78 % / 55 / 3 / 96 / 295 | 56 % / 47 / 5 / 60 / 285 | 25 % / 16 / 4 / 72 / 242 | 2 % / 17 / 2 / 4 / 5 |
| prjx_WHYPE_USDT0 (30 bp) | 90 % / 24 / 18 / 170 / 294 | 78 % | 52 % | 22 % / 42 / 4 / 28 / 71 |

Two different worlds:

* **The 5 bp pools** re-align with Core within 2–4 s. The median > 5 bp episode is 1–2 samples. The correlation of the
  pool's move with Core's move is 0.38 at lag 0, 0.37 at 2 s and 0.15 at 4 s. Moves above 10 bp essentially never
  happen.
* **The 30 bp pools** sit 20–30 bp off for minutes (up to 8 min), but that is still inside their own 30 bp fee plus two
  Core legs. Being slow is not the same as being arbitrageable.

**Latency needed.** To take the 5 bp pools one would have to land in the next 1 s small block after a Core move.
More importantly, one would need a Core cost below about 1–1.5 bp. That is a cost problem, not a latency problem.

### 4.5 Validating the AMM model with exact quotes

Exact `eth_call` quotes (state-override callback) were compared with the single-tick model at the same block
(`research_data/A_results.md`, last-but-one table):
* **Accurate:** the error is **≤ 0.4 bp at $1k–$5k** on the six deeper pools (WHYPE/UBTC ×2, prjx WHYPE/UETH, Nest,
  prjx 5 bp, UBTC/UETH).
* **Diverges:** at ≥ $25k, and on the thin pools (UBTC/USDT0_500, hyperswap WHYPE/UETH, both 30 bp WHYPE/USDT0). There
  the exact cost is already 63–770 bp at $1k.

The verdict does not depend on the approximation, for two reasons:
* The marginal (size → 0) edge, which is model-free, is already ≤ 0 almost everywhere (§4.1).
* All captures happen at $10–$100, where the model is exact.

### 4.6 Who already trades these pools (883 swaps in the window)

| pool | swaps/h | $ volume | median $ | distinct tx.from | moved toward the Core mid | abs dev before those swaps, p50 / p90 bp |
|---|---|---|---|---|---|---|
| prjx_WHYPE_USDT0_500 | 419 | 60,906 | 109 | 118 | 89 % | 4.0 / 6.8 |
| hyperswap_WHYPE_USDT0_500 | 286 | 10,087 | 32 | 55 | 89 % | 4.8 / 7.6 |
| prjx_WHYPE_UBTC | 38 | 46,631 | 1,149 | 30 | 95 % | 28.2 / 30.0 |
| hyperswap_WHYPE_UBTC | 32 | 10,270 | 285 | 21 | 100 % | 28.1 / 29.8 |
| prjx_UBTC_USDT0_500 | 52 | 1,195 | 22 | 29 | 100 % | 9.3 / 14.2 |
| other 5 pools | 0–18 | ≤ 10k | | | 100 % | 19–42 |

* **One incumbent dominates the 5 bp HYPE pools.** Contract `0x278d858f05b94576c1e6f73285886876ff6ef8d2` has only 609
  bytes of code and is driven by 2 EOAs, one per pool.
  * It made **397 of the 705 swaps** on the two 5 bp HYPE pools, plus 1 elsewhere: single-pool transactions, median
    $48, $27.7k notional in the hour.
  * 94 % of its swaps moved the pool toward Core, entered at a median |dev| of **3.7 bp**. That is below the 5 bp pool
    fee alone, so its hedge cost must be at or near zero (inventory or maker based, or a high fee tier). A base-tier
    taker cannot match it.
  * Its priority fees were tiny and it sat mid-block (tx index 3–8). It wins on cost, not on gas auctions.
* **The two 5 bp HYPE pools never diverged from each other** by more than 7.3 bp (p99 4.3 bp; two fees would be 10 bp).
  Pool-to-pool between them is dead too.
* **On the 30 bp pools**, aggregator routers (`0x9e9ead6e…`, `0xec76ace4…`, `0x8549fd7f…`) send retail flow into the
  pool exactly when it is dislocated in the user's favour, at |dev| ≈ 27–28 bp. Retail flow therefore removes those
  dislocations at no cost to itself.

### 4.7 What a contract sees of Core: precompile `bbo` vs the live book

This compares the `bbo` precompile mid in the sampled block with the WebSocket mid at the moment the EVM answer arrived:
* `@107` HYPE/USDC: p50 0.08 bp, p90 0.89 bp, max 3.8 bp.
* `@142` and `@151`: p90 0.5–0.9 bp.
* Perps: p90 0.3–1.05 bp.
* `@207`: p90 13 bp, because its book is thin and flickers (8.4 bp median spread).

The in-block Core view is therefore fresh to about 1 bp on the majors, which makes it a usable on-chain guard.

## 5. Mechanics: can the route be atomic?

**Moving inventory between HyperCore and HyperEVM** (docs: `hypercore-less-than-greater-than-hyperevm-transfers`;
on-chain check in `A_mechanics_probe.out.json`):

* **System addresses.** A token's system address is `0x20` followed by zeros and its token index in big-endian. For
  UBTC (197) it is `0x20…00c5`, UETH (221) `0x20…00dd`, USDT0 (268) `0x20…010c`. HYPE uses `0x2222…2222`. On-chain
  balances confirm the scheme:
  * 20,999,520 of the 21,000,000 UBTC supply sit at `0x20…00c5`, so only about 480 UBTC are on the EVM side;
  * 99,993,911 of 100M UETH sit at `0x20…00dd` (about 6,088 on EVM);
  * 7.33M of the 51.35M USDT0 supply sit at `0x20…010c`;
  * 944.5M HYPE sit at `0x2222…`.
* **EVM → Core.** An ERC20 `transfer` to the system address; native HYPE is sent as value to `0x2222…`. HyperCore
  credits it from the emitted `Transfer` event. The gas is that of an ordinary transfer, about $0.001.
* **Core → EVM.** A `sendAsset`/`spotSend` to the system address. A system transaction then calls
  `transfer(recipient, amount)` on the linked contract. It costs "200k gas at the base gas price of the next HyperEVM
  block", about $0.0012.
* **Latency.** The docs give no number of seconds. The mechanism credits on the other side in the next block (small
  blocks are 1 s), and the CoreWriter page adds that "the end user has to wait for at least one small block
  confirmation". So rebalancing takes seconds and is practically free, but it is **never atomic** with a trade.
* **Decimals.** Core and EVM decimals differ per token (`evm_extra_wei_decimals`): UBTC −2, UETH +9, USDT0 −2, USDC −2.
  Any non-round remainder "is burned".

**CoreWriter at `0x3333…3333`** (544 bytes of code on chain):

* **Actions.** Limit order (TIF ALO, GTC or IOC; price and size ×1e8), vault transfer, spot send, USD class transfer,
  send asset, cancels and more. A basic call costs about 47k gas.
* **Timing.** The docs quote: "order actions and vault transfers sent from CoreWriter are delayed onchain for a few
  seconds". The actions appear "first as an enqueuing and second as a HyperCore execution".
* **Atomicity.** A Core order **cannot** be atomic with an EVM swap. The Core action executes seconds after the EVM
  transaction has committed, so a Core failure cannot revert the swap. The docs do not discuss revert semantics, but
  the ordering rules it out.

**Read precompiles `0x…0800`+** (verified on chain):

* **What works.** `bbo` (0x80e) returns (bid, ask) for a spot pair (input 10000 + spot index) and for a perp (input =
  the perp index). `l1BlockNumber` (0x809), `markPx` (0x806) and `spotPx` (0x808) all answer.
* **What state they show.** The docs say: "The values are guaranteed to match the latest HyperCore state at the time
  the EVM block is constructed". Gas is 2000 + 65 × (input bytes + output bytes). Invalid inputs burn all the gas they
  were given.
* **Endpoints.** `rpc.hypurrscan.io` and `rpc.hyperliquid.xyz/evm` answer them. `rpc.hyperlend.finance` returns "out of
  gas: gas exhausted during precompiled contract execution", because that node has no Core state. Any simulator must
  use a node that has it.
* **Staleness.** The fresh-to-about-1-bp figure is measured in §4.7.

**Dual-block EVM.** Small blocks come every 1 s with a 3M gas limit; big blocks every 1 min with 30M. The two have
separate mempools, and only the next 8 nonces per address are accepted. The pages read do not document the ordering
inside a block.

**Conclusion on atomicity.** A contract **can** read Core's top of book atomically, so it can guard the EVM leg (for
example "swap only if the pool beats the Core `bbo` by ≥ k bp"). It **cannot** trade on Core in the same transaction.
The route is two-legged and non-atomic:
* the EVM swap is a transaction in the next 1 s block;
* the Core hedge is an API IOC, not CoreWriter, because CoreWriter orders are delayed "a few seconds";
* there is leg risk of about 1–2 s;
* inventory must be pre-positioned on both sides.

## 6. Capital, inventory and limits (if someone built it anyway)

* **Size.** The best sizes are $10–$100. Inventory of about $1–2k per side would cover every capture in the window:
  * EVM: WHYPE + USDT0 (plus UBTC for the UBTC pool);
  * Core: USDC perp margin, or HYPE + USDC for spot hedges.

  Notional turnover would be about $20k a day on the `perp` route.
* **Rebalancing.** Through the system addresses (§5): about $0.001 per transfer and seconds of latency.
* **HyperCore limits:**
  * $10 minimum order value. This is known API behaviour, but it was not on the pages read this session (the
    rate-limit page does not state it).
  * Address budget of "1 request per 1 USDC traded" plus a 10,000-request initial buffer. At $25 average size each
    order earns about 25 requests back, so the budget is not binding.
  * Per IP: 1200 REST weight a minute, and 10 WebSocket connections with 1000 subscriptions. This PC already hits the
    subscription cap (see the aborted run 1).

## 7. Risks and caveats

* **Leg risk.** The non-atomic hedge lands 1–2 s after the EVM swap. HYPE's 2 s return sd is 1.9 bp, which is the same
  size as the whole edge.
* **Basis risk on the perp hedge.** The `perp` numbers use a causal trailing-median basis, which is noisier than spot.
* **USDT0/USDC.** Conversion costs 1.4 bp plus about 0.35 bp half-spread on `@166`, and the peg itself (0.99876 in the
  window) is a risk.
* **One hour, one regime.** A volatile hour (liquidation cascades, news) would widen dislocations. The two mechanisms
  that cap them, the 3.7 bp incumbent and aggregator retail flow, would likely react just as fast. A second window
  during a high-volatility hour would firm up the tail, but it would not change the base-tier sign. Even the zero-fee
  bound is about $100 a day.
* **2 s sampling.** It misses dislocations that open and close within 2 s. Those belong to whoever is sub-second
  co-located and has a sub-bp hedge cost, which today is the incumbent.
* **Thin pools.** Exact quotes show 63–770 bp of cost at $1k. Any edge on them is cents.
* **RPC quality.** A node without Core state silently fails precompile reads.
* **Book truncation.** The 10-level books understate HyperCore depth at $25k and above, but AMM impact already rules
  those sizes out.

## 8. Verdict

**Not worth building.**

| Route | Best total | Haircut | Captures/h | Average capture |
|---|---|---|---|---|
| `perp`, base tier | $2.88/day | $1.44/day | 39 | $0.003 |
| `spot`, base tier | $0.57/day | $0.29/day | — | — |
| \*`perp_1.5bp`, maker-hedge ceiling (needs fills always at the touch) | $19/day | — | — | — |
| \*`perp_0bp`, free-hedging ceiling | $104/day raw, $52 haircut | — | — | — |

The fee arithmetic of the hypothesis is correct: one pool fee plus one taker fee, about 10–14 bp on the 5 bp pools.
But the pools are already held inside that band. The 5 bp HYPE pools have |dev| p95 of about 7 bp, and an incumbent
contract trades them at about 3.7 bp. The slow 30 bp pools never leave their own fee band.

What to build: **nothing on this route now.** Concretely:

1. **Do not** add a CEX-DEX module to the keeper. It would not pay for its engineering, and its non-atomic leg risk is
   the same size as the edge.
2. **Optional and cheap:** propose (not implement; `mev_bot/` is sealed) using the `bbo` precompile as an in-transaction
   sanity guard for the existing keeper's pool swaps. It is fresh to about 1 bp on the majors and protects against
   stale-state fills. It must run on a node with Core state, not hyperlend.
3. **Re-measure with `A_sampler.mjs`** only if one of these changes:
   * APEX's HyperCore cost falls to ≤ 1.5 bp per leg (tier ≥ 3 with maker hedging, or a large HYPE stake);
   * a ≤ 1 bp HYPE or BTC pool with ≥ $1M active liquidity appears;
   * a high-volatility hour is available to sample.

   The analysis says how much each change can add: \*`perp_1.5bp` is worth about $19/day, and \*`perp_0bp` about
   $104/day.

## Files

* **`research_data/`:**
  * scripts: `A_sampler.mjs`, `A_analyze.py`, `A_chain_extras.mjs`, `A_swaps.py`, `A_mechanics_probe.mjs`,
    `A_probe_meta.mjs`, `A_probe_evm.mjs`, `A_probe_precompile.mjs`, `A_probe_ws.mjs`, `A_probe_ws2.mjs`;
  * raw data: `A_samples.jsonl` (1,792 samples, 6.5 MB), `A_swaps.jsonl` (883 swaps), `A_meta.json`;
  * outputs: `A_results.json` / `A_results.md` (all tables), `A_chain_extras.json` (exact quotes, gas, logs),
    `A_swaps_summary.json` / `.md`, `A_mechanics_probe.out.json`, `A_probe_*.out.*`, `A_sampler.log`;
  * `A_aborted/`: the discarded run 1, kept for transparency.
* **Docs read:**
  * hyperliquid.gitbook.io `trading/fees`, `hypercore/aligned-quote-assets`,
    `for-developers/api/rate-limits-and-user-limits`;
  * `for-developers/hyperevm/{interacting-with-hypercore, hypercore-less-than-greater-than-hyperevm-transfers,
    dual-block-architecture}`.
