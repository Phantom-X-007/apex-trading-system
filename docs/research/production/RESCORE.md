# Production re-score of every measured route, 2026-11-26

**Question.** The owner's question: "Stop bottlenecking with this PC." What is each measured extraction and arbitrage route worth if APEX runs on production servers?

The production setup assumed here:
- servers co-located with the venues;
- APEX's own Hyperliquid node;
- all four launch venues reachable: Hyperliquid, Binance including USDⓈ-M futures, OKX and Bybit.

The measurements are the PC's own. The production figures re-align them on venue clocks, re-simulate them under production latencies and fee tiers, or model them where only a server can measure.

**Honesty bar (unchanged from `docs/research/mev/`):**
- **Fill timing:** fills come after the decision plus latency, at the worst price in the burst, and never at the trigger tick (section 1).
- **Losses count.** No result here is promoted. GROUND_TRUTH §6 still applies to anything that moves toward live.
- **Labels:** every figure says whether it is *measured* (on recorded data), *re-simulated* (recorded data with new assumptions) or *modelled* (formula on measured inputs).

**Code and data:**
- Code: `apex/strategies/production_rescore/`, `scripts/production_rescore_funding.py`.
- Tests: `tests/test_production_rescore.py`, `tests/test_venue_tape.py`.
- Outputs (gitignored): `reports/production/E_realign.json`, `reports/production/D_funding.json`.

## 0. Headline: PC vs production $/day

| Route (track) | PC-measured | Production | Kind | Verdict |
|---|---|---|---|---|
| HL vs Binance-spot dislocations (E) | $64/day at 100 ms, $0 at ≥ 250 ms. The strict re-run of the PC view is **−$38/day**. | **≈ $0**, ranging from −$537 to +$93/day at reachable tiers (π = 0). The positive end is one PUMP event (2 trades), and the strict Binance leg makes it −$537. | re-simulated | **Skip (unchanged, stronger)** |
| HL perp vs Binance perp, proxy (E) | not measurable (fapi blocked) | ≈ $0, ranging from −$469 to +$150/day. The same single event decides the sign. | re-simulated proxy | **Skip** |
| USDC/USDT basis (E) | +12.2 bp level; not an arbitrage | HL and Binance agree within **0.11 bp** (p1/p99 −0.13/+0.31 bp) on venue clocks; best cross-venue route ≤ +0.38 bp before fees: **$0** | re-simulated | **Convention, not a route** |
| HyperCore vs HyperEVM pools (A) | $2.88 raw / **$1.44**/day | **$2.9–5.0**/day at T1–T3 taker tiers. **$14/day** only with 80 % maker fills at T3, which needs $100M of 14-day volume the route cannot generate. | modelled on A's curve | **Skip (unchanged)** |
| HyperEVM atomic arbitrage (C) | **$0** (kit dry runs; 9–47 s scans) | **$0.35**/day with the 11 pools. **$15–34**/day with the top 10 callback-compatible pools, a private node at N+1 and tip bidding. | modelled | **Changes: worth a server dry run** |
| Public liquidations, Morpho/HyperLend (F) | **$0** (cannot react within 0–3 blocks) | **$46–92**/day on normal days. In a crash month, $415–829/day on the measured Morpho public pool. | modelled | **Changes: build on the server** |
| RedStone Atom OEV (G) | not reachable (needs a solver key) | $25–60/day (G's estimate). The server meets the sub-200 ms bidder need. | G estimate | Owner decision (unchanged) |
| HL–Binance funding switch, persistence filter (D) | not executable (fapi); D *estimated* $33–60/day per $100k | **−$4.5 to −$0.5/day per $100k**: Oct 2026 out of sample is −1.64 % (taker) / −0.20 % (maker mix) APR on notional | re-simulated on settled funding | **Changes: drop** |
| Static short-HL / long-Binance perp (D, new) | not executable | **+$10–15/day per $100k**: Oct out of sample +3.4–3.9 % APR on notional, 6/6 majors positive | re-simulated | **New, small: paper-shadow** |
| HYPE cash-and-carry on HL, PM (D) | ~$29–31/day per $100k | same (latency-insensitive) | measured | Keep (unchanged) |
| Binance spot + HL perp carry (D) | ~$17–21/day per $100k (re-measured here: majors, Sep/Oct, quarterly hold, 75 % notional; D said $22–28) | same | measured | Keep (unchanged) |
| Binance spot + Binance perp carry (D, new leg) | not executable | **~$11–12/day per $100k** (4.2–4.5 % APR with a quarterly hold, 2.9–3.1 % with a monthly round trip): Binance funding is about half of HL's | measured | Inferior to the HL-perp leg |
| Bybit legs (D) | not reachable | Live snapshot only: median \|HL−Bybit\| **2.4 % APR**, \|Binance−Bybit\| 3.0 % APR; outliers up to 37 % (ZRO). Persistence is unmeasured. | snapshot | **Needs the server** |
| OKX legs (D, E) | blocked | unmeasured | — | **Needs the server** |

**Verdicts that change under production:**
1. **Liquidations (F)** go from $0 to tens of dollars a day, with lumpy upside.
2. **HyperEVM atomic arbitrage (C)** goes from $0 to tens of dollars a day if the pool list is expanded.

Both changes come from **admission to block N+1**, not from milliseconds. A private node lets the keeper react to a block in time for the next one; within that window, ordering is decided by burned priority fee.

3. **The persistence-filtered funding switch (D)** is **dropped**: it does not survive out of sample.
4. A small **static perp-perp premium** appears in its place.

**Verdicts that do not change:** E, A and the carry book. The carry book is the largest steady route, and the PC can already execute it. Production does not add edge there; it adds uptime and exchange-side safety.

## 1. Fill rules and latency grid

- **Latency grid L ∈ {1, 5, 10, 25, 50, 100} ms.** L is the time from decision to the order being at the venue. Same-AZ AWS round trips are ~50 µs and cross-AZ in Tokyo ~1.2–1.7 ms ([ARCHITECTURE](ARCHITECTURE.md) §2), so 1–5 ms is a co-located gateway. Hyperliquid has a floor the grid cannot beat: its docs give **0.2 s median / 0.9 s p99** end to end for a co-located client, and Glassnode measured 884 ms median for market orders from AWS Tokyo. The 1–100 ms HL cells are therefore **upper bounds**.
- **No fill at the trigger tick.** A decision at venue time t fills only on a state with venue time ≥ t + L that is strictly newer than the state that triggered it (`fill_model.fill_index`).
- **Worst of burst.** The fill takes the worst price for our side over [t_fill, t_fill + 100 ms] (`fill_model.worst_over_window`). On HL that is ~1–2 blocks, which covers block-cutoff uncertainty and the in-block rule that cancels and post-only orders execute before IOC orders.
- **Losses are counted** whenever the realized edge is negative. A trade is taken on the *perceived* edge; the outcome is decided by the *fill*.
- **Fee tiers** (`fill_model.FEE_TIERS`, sources in ARCHITECTURE §6):

  | Tier | Requirement | Perp taker / maker |
  |---|---|---|
  | HL T1+Silver | > $5M 14-day weighted volume + 1,000 HYPE (~$62k) staked | 3.4 / 1.02 bp |
  | HL T3+Silver | > $100M 14-day weighted volume | 2.55 / 0.34 bp |
  | Binance USDⓈ-M VIP0+BNB | — | 4.5 / 1.8 bp |
  | Binance spot VIP1+BNB | — | 7.5 / 6.75 bp |
  | Bybit VIP1 | ≥ $100k assets | 4.0 / 1.8 bp |

  Bybit's MNT discount excludes API bots. **The volume a tier needs is never generated by the small routes themselves.** For example, A turns over ~$20k/day, which is $0.28M in 14 days.

## 2. Funding and carry routes (D), now with Binance futures, Bybit and OKX legs

**Data (measured, read-only):**
- HL `fundingHistory`, hourly, Sep–Oct 2026, for the **50 HL perps with OI ≥ $5M**.
- Binance USDⓈ-M settled funding from `data.binance.vision` monthly `fundingRate` archives, sha256-checked against `.CHECKSUM`. 48 coins have both months; PURR and CASHCAT are not listed on Binance.
- HL `predictedFundings` at 2026-11-26 06:50 UTC for the live HL, Binance and Bybit rates. OKX is not in that feed and was not touched.

**Rule (fixed in advance, `funding.persistence_strategy`):**
- The signal is the trailing 72 h mean of (HL funding accrued in each Binance window − Binance funding).
- The position applies from the **next** window.
- Enter when |signal| × 21 windows > round trip; exit on a sign flip or below half the hurdle.
- Coins are **selected on September** (in-sample: strategy APR > 0) and **scored on October**.

**Round trips:**

| Variant | Round trip | Built from |
|---|---|---|
| Base taker | 22.0 bp | 2 × (4.5 + 4.5) + 4 bp basis allowance |
| Production taker, HL T1+Silver | 19.8 bp | — |
| Production maker mix | 12.7 bp | 70 % of legs fill passively. This is an assumption the server collector must measure. |

**Persistence switch, HL perp vs Binance perp:**

| Variant | Selected on Sep | Sep APR (in-sample) | **Oct APR (out of sample)** | Oct coins > 0 | $/day per $100k* |
|---|---|---|---|---|---|
| Base taker | 14/48 | +3.56 % | **−1.02 %** | 0 % | −$2.8 |
| Production taker T1 | 15/48 | +4.05 % | **−1.64 %** | 0 % | −$4.5 |
| Production maker mix | 30/48 | +3.91 % | **−0.20 %** | 33 % | −$0.5 |

\*Capital assumption: notional per leg = capital, i.e. each venue margined at 2×.

The September winners were noise. Funding spreads between the two venues flip faster than a 20 bp round trip can be earned back.

**The steady part is a level, not a switch.** HL funding sat well above Binance's on every major in both months:

| Coin | HL funding, Oct | Binance funding, Oct | HL − Binance spread, Sep | HL − Binance spread, Oct |
|---|---|---|---|---|
| BTC | 8.8 % | 4.8 % | 3.3 % | 4.1 % |
| ETH | 6.8 % | 3.3 % | 5.2 % | 3.6 % |
| HYPE | 11.3 % | 6.5 % | 3.2 % | 4.8 % |
| XRP | 8.8 % | 4.2 % | 6.9 % | 4.6 % |
| ZEC | 11.4 % | 6.6 % | 8.7 % | 4.9 % |

**Static short-HL / long-Binance perp** (select on Sep: spread > 2× amortized cost; hold and score on Oct, one round trip per hold):

| Costs | Hold | Universe | Oct net APR on notional (mean / median) | Coins > 0 |
|---|---|---|---|---|
| Taker T1 | 1 month | OI ≥ $100M | 2.0 % / 2.3 % | 3/3 |
| Taker T1 | 3 months | OI ≥ $100M | **3.35 % / 3.61 %** | 6/6 |
| Maker mix | 3 months | OI ≥ $100M | **3.64 % / 3.89 %** | 6/6 |
| Maker mix | 3 months | OI ≥ $5M | 3.83 % / 3.71 % | 93 % |

That is **≈ $10/day per $100k** at 2× per venue, or ≈ $15 at 3×. It is direction-neutral. The risks are:
- cross-venue margin: a leg can be liquidated while the other leg's profit sits on the other venue, and rebalancing takes minutes (E §8);
- the funding level itself, which is a regime and not a law.

It belongs as a **paper-shadow sleeve next to the carry book**, not as an arbitrage.

**Carry: the spot leg vs the perp leg** (Oct, majors with OI ≥ $100M, n = 6):

| Carry | Monthly round trip | Quarterly hold | $/day per $100k (quarterly) | Executable from |
|---|---|---|---|---|
| HL spot + HL perp (HYPE/BTC under PM) | 7.2 % | ≈ 8.6 % (HYPE alone ≈ 10.6 %) | ~$23 (HYPE ~$29) | PC |
| Binance spot + HL perp, T1 taker | 6.6 % (Sep 8.4 %) | ≈ 8.3 % (Sep 10.1 %) | ~$17–21 at 75 % notional | PC |
| Binance spot + Binance perp, maker | 3.1 % (Sep 2.9 %) | ≈ 4.5 % (Sep 4.2 %) | ~$11–12 (PM, ~1× notional) | server only |

The perp leg should be short on HL, where funding pays about twice Binance's. Production adds **diversification and uptime** to the carry book, not yield.

**Bybit (snapshot only).** From `predictedFundings`, 47 coins:
- median |HL − Bybit| = **2.4 % APR**; median |Binance − Bybit| = 3.0 % APR;
- outliers: ZRO +37 %, MEGA +34 %, XLM −31 %, ARB −29 % (HL − Bybit).

One snapshot says nothing about persistence; the D results above show how fast such spreads decay. History needs the server: Bybit `/v5/market/funding/history`, or the tape collector's funding fields.

**OKX:** nothing measured. It needs the server with the same runner and an OKX adapter.

**Latency:** none of these routes is latency-sensitive. Settlement is hourly or 8-hourly, so their $/day is the same at every L in the grid.

## 3. HL vs Binance dislocations (E), re-aligned on the venues' clocks

### 3.1 What was re-aligned

`e_realign.py` reads the PC's raw E tape (2026-11-26 01:03–02:03 UTC, unchanged) and puts both venues on one venue clock:

- **HL:** every book state is placed at its **block time `T`**. Blocks came every **69 ms** (median; p5 57, p95 136) across the 43,504 distinct block times in the hour.
- **Binance:** the REST polls carry no venue time, so each poll's venue time is estimated as the request midpoint mapped onto Binance's server clock. The offset is **θ = +30.2 ms** (min-RTT quintile; RTT p50 128 ms).
- **Delay removed:** the PC received HL pushes **≥ 222 ms** after block time (p50 285 ms). This is HL's publication pipeline plus about 60 ms of PC↔Tokyo network.

The trader's view of HL is the last block with T ≤ t − π. π is the HL publication delay for a co-located reader, run at:
- **0 ms:** upper bound;
- **100 ms:** plausible for APEX's own node, to be measured on the server;
- **250 ms:** close to the public API from the PC minus the network.

**Binance-leg variants.** REST polling at 2 Hz cannot resolve sub-500 ms Binance moves, so each case is run two ways:
- `hold`: the in-force state minus a 1σ adverse move over L, from the measured Binance σ per √ms;
- `next`: worst of the in-force state and the next strictly newer poll. This is strict and pessimistic.

The definitive measurement needs the server collector (section 6). Accounting is inventory-toggle, as in E's headline.

### 3.2 The delay was inflating the dislocations

Measured, fee-free perceived transient over 4 bp, all 28 pairs:

| Clock | Runs > 4 bp per hour | Median run life | Share of time > 4 bp (BTC perp vs BTCUSDT) |
|---|---|---|---|
| PC receipt clock | 338 | 223 ms | 0.072 % |
| Venue clock (π = 0) | **170** | **121 ms** | 0.018 % |

**Half of what the PC saw as dislocations was HL looking ~285 ms staler than it was.** The synthetic test `test_pc_clock_shows_phantom_captures_that_venue_clock_removes` pins down the mechanism. A 100 ms reaction on the PC clock "fills" HL quotes that on the venue clock had already been repriced.

### 3.3 Captures under strict fills ($/day, sum of 28 pairs, `hold` / `next`)

**Venue clock, π = 0 (upper bound on the HL view):**

| Crossing cost | Fee tier | L = 1 | 5 | 10 | 25 | 50 | 100 ms | Trades/h |
|---|---|---|---|---|---|---|---|---|
| ≈ 12 bp | base (HL T0 + BN spot BNB) | 43 / −567 | 41 / −567 | 39 / −567 | 36 / −567 | 33 / −567 | 62 / −534 | 2 |
| ≈ 10.9 bp | prod T1+Silver | 72 / −537 | 70 / −537 | 68 / −537 | 65 / −537 | 62 / −537 | 93 / −509 | 2–3 |
| ≈ 10.05 bp | prod T3+Silver | 91 / −518 | 89 / −518 | 87 / −518 | 80 / −523 | 76 / −523 | 103 / −497 | 3–4 |
| 7.9 bp | perp-perp proxy, T1 + BN USDⓈ-M VIP0+BNB | 139 / −469 | 136 / −469 | 133 / −469 | 124 / −474 | 117 / −475 | 150 / −464 | 7–8 |
| 7.05 bp | perp-perp proxy, T3 | 117 / −499 | 109 / −499 | 104 / −499 | 89 / −504 | 78 / −501 | 59 / −532 | 12–13 |
| 0 bp | fee-free (impossible) | 17,840 / −59,929 | 2,849 / … | −8,520 | −37,798 | −71,689 | −129,258 | ~24,500 |

**Same fee points, other HL views (L = 1 → 100 ms, `hold`):**

| Fee point | PC clock (strict re-run of the PC view) | Venue, π = 100 ms | Venue, π = 250 ms |
|---|---|---|---|
| base | −38 → −35 | +62 → −495 | 0 → −43 |
| prod T1 | −46 → −19 | −98 → −495 | −186 → −69 |
| prod T3 | −39 → −33 | −54 → −482 | −214 → −122 |
| perp-perp proxy T1 | +68 → −252 | −101 → −617 | −371 → −429 |

**Reading:**
- **Every positive production cell is one PUMP event.** It is two trades in the hour; per-pair detail is in `E_realign.json`. Under the strict Binance fill the same event is −$505 to −$537/day. Every other pair is ≤ ±$15/day.
- **The fee-free row shows the adverse selection.** Even with zero fees, a strict next-block HL fill turns the PC's apparent profit into a loss by L ≈ 10 ms. A quote that looks stale is usually being repriced in the very block the order would land in.
- **The perp-perp proxy uses Binance spot as a stand-in** for the Binance perp, which the PC could not sample. T9's 1-minute history shows the two distributions are nearly identical. It is a proxy, not a measurement.
- **HL's 0.2 s median order round trip puts the realistic L at ≥ 100 ms,** where every cell is ≤ 0 except that single event.

**Verdict: skip, unchanged and stronger.**

**Re-test triggers:**
- the server collector's Binance WS `bookTicker` (futures `E`/`T` timestamps) plus HL from APEX's own node;
- Binance UM `aggTrades` for 2026-11-26 on data.binance.vision (published the next day) lets the PC check this same hour on exchange time for the perp leg;
- a ≥ p90 volatility hour.

### 3.4 USDC/USDT basis on venue clocks

HL `USDT0/USDC` (`@166`) against Binance `USDCUSDT`, both on the venue clock:
- **The level agrees across venues.** HL's implied USDC premium minus Binance's is **+0.115 bp** (median; p1 −0.13, p99 +0.31).
- **Spreads:** HL `@166` 0.70 bp, Binance 0.10 bp (median).
- **Executable cross-venue round trips before fees.** Selling USDT0 on HL and USDC on Binance: median −0.52 bp, p99 −0.22, max **+0.38** bp. The reverse route was never positive.
- **Cost floor:** HL's stable-pair taker is 1.4 bp (80 % off) before any transfer.

The rule in `docs/pending/hl_vs_cex_usdc_usdt_basis.md` stands as a **convention**: HL perps are USDT numbers (except HYPE), HL spot is USDC value. It is not a route.

## 4. HyperCore vs HyperEVM pools (A), with production hedges

A measured $/day against the Core hedge cost per leg:
- 4.5 bp → $2.88;
- 1.5 bp → $19.43;
- 0 bp → $103.85.

`rescore.a_usd_per_day` interpolates log-linearly between those points.

A maker hedge is not free. It misses exactly when the price runs away, so its expected cost is p·maker + (1 − p)·(taker + one 2 s σ = 1.9 bp), from A §7.

| Scenario | Core cost/leg | Volume needed | Raw $/day | After ½ haircut |
|---|---|---|---|---|
| PC base: T0 taker | 4.50 bp | — | 2.88 | **1.44** |
| T1+Silver taker | 3.40 | > $5M 14 d + 1,000 HYPE | 5.80 | **2.90** |
| T3+Silver taker | 2.55 | > $100M 14 d | 9.96 | **4.98** |
| T1+Silver maker, p_fill 0.5 | 3.16 | > $5M 14 d | 6.76 | 3.38 |
| T3+Silver maker, p_fill 0.5 | 2.40 | > $100M 14 d | 10.99 | 5.50 |
| T3+Silver maker, p_fill 0.8 | 1.16 | > $100M 14 d | 28.35 | **14.17** |

**Latency.** The EVM leg lands in the next 1 s small block whatever L is (1–100 ms). A sampled every 2 s, so these figures are flat across the grid.

**Private node.** It removes the 496 ms `eth_call` round trip and the shared public-RPC budget, but not the competition. The 609-byte incumbent already trades these pools at 3.7 bp, from mid-block and with tiny tips. It wins on hedge cost, which a tier APEX cannot reach without $100M of 14-day volume does not beat.

**Verdict: skip, unchanged.**

## 5. HyperEVM arbitrage (C) and liquidations (F/G) with a private node

**What production changes.**
- **Admission to block N+1.** The PC's dry-run scans took 9–47 s over public RPCs, so they were never in the race. That is the $0 measured so far (kit v2.1 dry runs, `state/paper/mev_measured/sessions.json`). APEX's own non-validator node serves `--serve-eth-rpc` at `localhost:3001/evm` and sees each block without the public 100 req/min limit. A keeper on it can read block N and have a signed transaction at the validators inside the ~1 s window.
- **No mempool advantage.** C found no public mempool and no same-block backruns beyond chance (9.4 % vs an 8.0 % control).

**Competitor latency, from the C census:**
- The fastest bots land in **N+1**. 22 % of arbitrages land exactly one block after the last swap on their pools.
- **99.0 % of same-pool races** go to the bot paying an equal or higher priority fee. Tips are burned.
- Contested winners bid 760–4,429 gwei and keep about 10 % of gross.
- Spray bots revert 83–96 % of the time from 71–127 EOAs.
- For liquidations of ≥ $10, 70 of 101 had lag 0 and 14 had lag 1. 62 carried their own oracle push.

**So production buys admission, and the share is then a tip auction.** Within N+1, latency from 1 to 100 ms does not matter. The figures below are flat across the grid.

**Atomic arbitrage (`rescore.c_atomic_arb`).** The model takes 20–40 % of the incumbents' net and subtracts revert gas for 2,000 attempts a day.

| Pool set | Inputs (C §3.3, §6) | APEX $/day |
|---|---|---|
| Our 11 pools | gross $5.42, net $0.88 | **≤ $0.35** |
| Top 10 callback-compatible pools added | gross $333, net $95 | **$15–34** |

Kit v2.1 already added native USDC and the USDC/USDT0 bridges, the two largest missing legs. The WOOFi PMM and bin AMM, $436 + $334 of the gross, need new sealed adapters, which is an owner decision.

**Public liquidations (`rescore.f_liquidations`).** The model keeps F's shares:
- the public share is 20 % of the bonus;
- APEX captures 25–50 % of the public flow;
- 0.8 remains net of swaps and priority-fee auctions.

| Regime | Input | APEX |
|---|---|---|
| Normal day, < 5 % HYPE drop (292/366 days) | market bonus mean $1.15k | **$46–92/day** |
| Crash month (Oct 27–Nov 25: HYPE −43 %) | measured Morpho public pool $62.2k / 30 d | **$415–829/day** for that month |
| HyperLend public, 7 d | $64.1k − Atom $57.4k = $6.65k | adds to the above; 7 days only |

**About the brief's "~$111k / 30-day public backstop" figure:** I could not reproduce it from the committed data.
- The data supports Morpho's public $62.2k over 30 days (F §5).
- It supports HyperLend's public $6.65k over 7 days (C §4).
- F's 365-day public mean is $2.95k/day, or $88k per 30 days.
- HyperCore's own backstop liquidations go only to HLP's liquidator vaults (D §5.3), so third parties cannot win them at any latency.

**RedStone Atom OEV (G)** still needs a solver key from RedStone, which is the owner's call. G estimates $25–60/day after 75–88 % of the surplus is bid away. The auction stream is ~300–400 ms and wants a sub-200 ms bidder, which only a server can provide.

**Verdict: C and F change.** Both should be **dry-run on the server** with the sealed kit v2.1 keeper before any arming. Kit changes and the bid rule remain Lane B and the owner's.

## 6. What the server must measure (collectors)

`scripts/collect_venue_tape.py`, documented in [COLLECTORS.md](COLLECTORS.md), records the following with venue event time and monotonic receipt time, plus REST clock probes, into hourly JSONL:
- Hyperliquid `l2Book`/`bbo`/`trades`;
- Binance spot `bookTicker`/`depth@100ms`/`aggTrade`;
- Binance USDⓈ-M `bookTicker`/`depth5@100ms`/`aggTrade`;
- Bybit `orderbook.1`/`orderbook.50`/`publicTrade`;
- OKX `bbo-tbt`/`books5`/`trades`.

It refuses blocked venues unless `APEX_TAPE_SITE=server`, and it refuses any proxy. It has not been run against a blocked host.

**First measurements to take:**
1. **π_HL:** APEX node block delivery vs block time `T`, and against `api.hyperliquid.xyz`.
2. **HL order round trip** from Tokyo (testnet first).
3. **The E study again on real Binance WS data**, perp-perp included.
4. **Bybit and OKX funding history**, then the D runner with those legs.
5. **Maker fill rates** for the 70 % assumption.
6. **AZ placement:** RTT from az1/az2/az4 to each venue.
