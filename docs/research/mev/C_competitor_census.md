# C — HyperEVM competitor census: who extracts MEV, how much, where, and how

*Research sub-agent report, 2026-11-26. Read-only: no keys, no signing, no transactions. All numbers below come from on-chain logs, receipts and archive `eth_call`. The scripts and raw data are in `research_data/C_census/`, and that folder's `README.md` lists each step.*

**Bottom line.** The whole atomic DEX-DEX arbitrage pie on HyperEVM was about **$1.28k gross and $0.82k net per day** in the measured 24 h. About $0.75k remains once losers' reverted gas is counted. Most of the money sits in **11 large transactions**, and **one or two operators** take it. The 11 pools our kit watches would have captured **$5.42 gross** ($0.88 net). Liquidations are lumpy: **$98.5k of bonus in 7 days**, but **98% of it on a single day** (2026-11-21), and two contracts took 92%. There is **no sandwiching and no visible public mempool**. In-block order follows **priority fee**, almost perfectly.

---

## 1. Method

| step | what was done |
|---|---|
| Window | **24 h by timestamp**: blocks **52,165,188 → 52,253,028** (87,840 blocks, 0.984 s/block), ending **2026-11-26 00:37:16 UTC**. Liquidations use **7 days** (51,638,208 → 52,253,028), because they are sparse. |
| Logs | `eth_getLogs` with **no address filter** on `rpc.hyperlend.finance`. It serves 50k-block spans; I used 3,000-block pages, 30 pages in all. `rpc.hypurrscan.io` caps getLogs at 1,000 blocks and at a response-size limit. `rpc.hyperliquid.xyz/evm` answered "rate limited" at probe time; the keeper dry run uses it, so I did not touch it. drpc was skipped. |
| Event topics | Topics were chosen from a census of *all* logs in 6 × 150-block samples: UniV3 `Swap` `0xc42079f9…`; PancakeV3-style `Swap(…,uint128,uint128)` `0x19b47279…`; Algebra Integral 1.2 `Swap(…,uint24,uint24)` `0x121cb44e…`; UniV2 `0xd78ad95f…`; WOOFi `WooSwap`; Curve `TokenExchange` (two variants); Balancer V2; LB; a single-contract bin AMM `Swap(address,address,uint256,uint256,uint256)` `0x97348197…`; Aave-fork `LiquidationCall`, Morpho `Liquidate`, Euler `Liquidate`; Morpho/Aave/V3/Balancer flash-loan events. |
| Algebra topic | **Nest's Algebra pools emit the same `Swap` topic as UniV3 (`0xc42079f9…`).** This was checked on 392 Nest-pool logs, each paired with an Algebra `Fee(uint16)` event (`0x598b9f04…`). Algebra Integral 1.2 pools use `0x121cb44e…`. |
| Metadata | `token0/token1/factory/fee/coins` for all **798** swap emitters; symbol and decimals for **195** tokens. DEX names come from factory addresses and, for a sample pool per factory, the GeckoTerminal public API. |
| Classification | Swaps are grouped by tx. A tx is an **arbitrage** if it has ≥ 2 swap legs, no token has a net outflow beyond 1e-5 of its gross flow, and at least one token has a net inflow. Gross profit is the positive net, priced in USD at block time. For legs through the undecodable bin AMM `0x76abc66e…`, I rebuilt the leg from that venue's own `Transfer`s in the receipt, then applied the same test. |
| USD | HYPE/BTC/ETH come from HL 1-minute candles (public info API); USDC = USD₮0 = $1. Other tokens use the median ratio on their busiest pool to a priced token. |
| Per arb | Receipt and tx: `from` (EOA), `to` (bot contract), `gasUsed`, `effectiveGasPrice`, block base fee → priority fee, `transactionIndex`, tx type, selector, flash-loan logs. Header: big vs small block. |
| Ordering | Full receipts and txs for **800 blocks** (600 random arb blocks + 200 random blocks). |
| Liquidations | Each one is valued with the protocol's own oracle at block b−1 via archive `eth_call` (hyperlend RPC is archive; **hypurrscan silently returns latest state for any block tag**). "Time-to-liquidate" is found by bisecting back to the first block where the position was liquidatable (`getUserAccountData` HF < 1 for Aave forks; position/market/oracle for Morpho). Full receipts of every liquidation block were scanned for oracle-update events. |
| Load | ≤ 3 HTTP req/s per endpoint, batches of ≤ 10. No writes of any kind. |

### Coverage and data quality

- **24 h complete, not sampled**: 187,606 logs, 132,924 txs with swaps, 43,518 blocks with ≥ 1 swap.
- **Cross-check**: on three random 500-block ranges, hyperlend and hypurrscan returned identical log counts (622/622, 553/553, 574/574).
- **Swap-amount profit vs receipt-Transfer profit**: 9,509 of 10,046 pure-swap cycles (94.7%) agree within 5% or $0.01. The rest mostly send profit to a third address.
- Receipts were fetched for 17,911 of 17,916 candidate txs (5 retried OK), and headers for 13,134 of 13,144 blocks.
- **Decoded volume**: $89.2M of 24 h swap volume. The bin AMM's own volume is not decoded (9,760 legs); only its legs inside arbs were rebuilt.
- **Not covered**:
  - reverted arb attempts outside the 800-block sample;
  - txs whose swaps go through venues with none of the collected topics (for example, an RFQ maker that emits no swap event);
  - Core↔EVM arbitrage that has no on-chain EVM leg.

---

## 2. Market context: where the flow is (24 h)

| DEX | swaps | volume $ | pools |
|---|---|---|---|
| ProjectX (UniV3) | 61,254 | 64.0M | 120 |
| Nest (Algebra) | 26,969 | 9.3M | 63 |
| Ramses V3 | 26,338 | 7.4M | 62 |
| Kittenswap Algebra | 14,959 | 3.2M | 38 |
| WOOFi (PMM, single contract) | 2,619 | 2.5M | 1 |
| HyperSwap V3 | 15,750 | 1.6M | 128 |
| unnamed V3 pool `0x58630448…` (no `factory()`) | 3,324 | 0.50M | 1 |
| Hybra V4 | 9,788 | 0.39M | 46 |
| Upheaval, HyperSwap V2, UltraSolid, Hybra V3, others | — | < 0.1M each | — |

- **One pool is 60% of all volume**: ProjectX **USDC/WHYPE 5 bp** `0x6c9a33e3…` traded $53.2M on 27,568 swaps. **It is not in our 11.**
- **Our 11 pools carry 8.1% of volume** ($7.2M). Of that, $3.1M is on `prjx_WHYPE_UBTC` and $2.3M on `prjx_WHYPE_USDT0_500`.
- **USDC is the quote asset of HyperEVM.** We watch only USD₮0 pools.

---

## 3. Atomic arbitrage: the pie (24 h)

### 3.1 Size

| | count / $ |
|---|---|
| Arbitrage txs | **15,114** (10,046 pure-swap cycles + 5,068 through the bin AMM), in 11,183 blocks (12.7% of blocks) |
| Gross profit | **$1,275.86** |
| Gas paid by the winners | $459.89 |
| **Net of gas** | **$815.96** |
| Gas burned by race losers (reverted txs to arb contracts, extrapolated from the 800-block sample) | ≈ $41–77 |
| Net after losers' gas | **≈ $740–775** for the whole ecosystem |
| Arbs with net < 0 after gas | 7.7% |

#### Per-transaction distribution (USD)

| metric | median | p90 | p99 | max | sum |
|---|---|---|---|---|---|
| gross profit | 0.0064 | 0.041 | 0.31 | 308.68 | 1,275.86 |
| gas cost | 0.0044 | 0.0253 | 0.193 | 99.18 | 459.89 |
| net of gas | 0.0008 | 0.014 | 0.14 | 308.56 | 815.96 |

#### Gross size buckets (chart-as-table)

| bucket | arbs | % of arbs | gross $ | % of gross | |
|---|---|---|---|---|---|
| $0 – 0.01 | 9,509 | 62.9% | 40.19 | 3.1% | █ |
| $0.01 – 0.10 | 5,048 | 33.4% | 138.69 | 10.9% | ████ |
| $0.10 – 1 | 514 | 3.4% | 124.25 | 9.7% | ████ |
| $1 – 10 | 32 | 0.2% | 92.69 | 7.3% | ███ |
| $10 – 100 | 7 | 0.05% | 215.99 | 16.9% | ███████ |
| > $100 | 4 | 0.03% | 664.04 | **52.0%** | █████████████████████ |

**11 transactions (≥ $10) made 69% of the day's gross.** The other 15,103 arbs share about $396.

#### The 11 largest

| gross $ | net $ | UTC | bot | tx idx / block txs | prio gwei | block | flash | route |
|---|---|---|---|---|---|---|---|---|
| 308.68 | 308.56 | 19:59 | `0x196cd870` | 1/9 | 2.05 | big | Morpho | WOOFi USDC→WHYPE, Nest WHYPE→USDC |
| 140.87 | 140.59 | 14:13 | `0x196cd870` | 1/10 | 3.62 | big | – | Nest USDC→WHYPE, bin AMM WHYPE→USDC |
| 110.20 | **11.02** | 14:55 | `0xfc4e4eb3` | **0/27** | **4,429** | small | – | ProjectX WHYPE→USDC, Ramses USDC→USD₮0, ProjectX USD₮0→WHYPE |
| 104.30 | 104.27 | 07:17 | `0x196cd870` | 3/15 | 1.19 | small | Morpho | WOOFi WHYPE→USDC, ProjectX USDC→WHYPE |
| 62.86 | 6.29 | 19:39 | `0xfc4e4eb3` | 0/34 | 2,580 | small | – | ProjectX → Nest KNTQ → ProjectX |
| 50.03 | 32.52 | 14:55 | `0xfc4e4eb3` | 3/27 | 760 | small | – | same route as the $110 one, same block |
| 34.75 | 3.48 | 15:21 | `0xfc4e4eb3` | 0/24 | 1,442 | small | – | ProjectX ↔ Hybra V4 |
| 20.51 | 20.38 | 15:37 | `0x0a2f2419` | 4/7 | 0.20 | small | – | Nest ↔ ProjectX |
| 19.43 | 19.39 | 07:38 | `0x7db589e6` | 6/8 | 0.00 | small | – | bin AMM ↔ ProjectX |
| 15.52 | 10.54 | 07:34 | `0x9324cc60` | 0/24 | 199 | small | – | Kittenswap ↔ bin AMM |
| 12.89 | 0.47 | 03:22 | `0xd87dfd3a` | 0/33 | 1,182 | small | – | ProjectX ↔ HyperSwap V3 |

There are two regimes:

- **Contested.** These are plain UniV3-family pools that every bot can call. The winner bids **760–4,429 gwei** of priority fee to sit at index 0 and **keeps about 10% of gross**; the rest is burned.
- **Uncontested.** These involve venues most bots can't call (the WOOFi PMM, the bin AMM, the 0.29% Nest pool). Bot `0x196cd870` takes nearly the whole edge at 1–4 gwei.

### 3.2 Who: bots and EOAs

There are **70 bot contracts** and **433 EOAs**. 33 contracts made more than $1 gross in the day.

| concentration (by gross) | value |
|---|---|
| top-1 contract | **43.9%** |
| top-3 | **78.8%** |
| top-10 | 94.3% |
| HHI | **2,905** (highly concentrated) |

#### Top 10 bot contracts (tx `to`) by gross

| # | contract | arbs | gross $ | gas $ | net $ | EOAs | median prio (gwei) | p90 prio | flash | idx-0 share | revert share in sample | top DEXes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `0x196cd870f33ce24b24daf35354a46d7a60cf2675` | 183 | 559.85 | 1.54 | 558.31 | **127** | 0.018 | 0.27 | 4% | 0% | **96%** | ProjectX, Ramses, HyperSwap, WOOFi, Nest |
| 2 | `0xfc4e4eb33730b62034b1a174dfcc6e9fd148ff52` | **6,399** | 384.31 | 316.14 | 68.17 | 1 | ~0 | 0.48 (max 4,429) | 0% | 6% | 17% | ProjectX, HyperSwap V3, Hybra V4 |
| 3 | `0xcc029db0386cd36cae20d4b7373d4bc669588f54` | 2,441 | 61.65 | 37.89 | 23.76 | 1 | ~0 | 0.48 | 0% | 6% | 48% | bin AMM, Ramses, Hybra V4 |
| 4 | `0xc657be0b4e302a6f67a5fbcca2713f494ee1a7d1` | 879 | 56.86 | 28.86 | 27.99 | 4 | 0.11 | 0.96 | 0% | 5% | 58% | bin AMM, Ramses, Hybra V4 (all legacy type-0 txs) |
| 5 | `0x7db589e61cdf68352829d9e00395c411ffffa3bd` | 140 | 46.39 | 2.28 | 44.11 | 71 | 0.034 | 0.75 | 0% | 0% | 83% | ProjectX, HyperSwap, Ramses (50% in big blocks) |
| 6 | `0x9324cc60adc1f525794a701a233a502c2603e465` | 126 | 33.65 | 10.53 | 23.12 | 3 | 0.62 | 4.6 | 0% | 8% | – | bin AMM, ProjectX, Kittenswap |
| 7 | `0x0a2f2419b6b8ee9bb852f5e50925a8ccfd871c5b` | 2 | 29.89 | 0.18 | 29.71 | 1 | 0.20 | – | 0% | 0% | – | ProjectX, Ramses, Nest |
| 8 | `0xd87dfd3a821ab96811445464b17927376f1e8e3e` | 2 | 13.99 | 13.57 | 0.42 | 1 | 1,182 | – | 0% | 50% | – | ProjectX, HyperSwap, Ramses |
| 9 | `0xff151cf3f8cb9d68ae97208ed8cc56af710f560f` | 241 | 9.60 | 7.64 | 1.96 | 91 | 0.12 | 0.73 | 0% | 8% | 93% | ProjectX, Hybra V4, Ramses |
| 10 | `0x59ea3021e27834507f15e2cd0d0c8807c95b3f9c` | 603 | 7.44 | 4.93 | 2.51 | 1 | 0.010 | 0.20 | 0% | 9% | 56% | bin AMM, Ramses, Hybra V4 |

**Operator view.** EOA `0xc875f2277a5112364cc1e5ee9d9247a5d37dcefb` runs **both #2 and #3**. That one operator made 8,840 arbs (58% of all arbs), $446 gross and **$92 net**. It also answered 66% of the large user swaps that drew an arb within 30 blocks (§3.5).

#### Top EOAs by gross

| # | EOA | arbs | gross $ | net $ | contract |
|---|---|---|---|---|---|
| 1 | `0x129b02795fd52beef0eb3b2b5834361fe328a39e` | 2 | 449.55 | 449.15 | `0x196cd870` |
| 2 | `0xc875f2277a5112364cc1e5ee9d9247a5d37dcefb` | 8,840 | 445.95 | 91.93 | `0xcc029db0`, `0xfc4e4eb3` |
| 3 | `0xb5c2f7dbb3a64313ca52e2329fb9a246671df00f` | 1 | 104.30 | 104.27 | `0x196cd870` |
| 4 | `0xf9f6f671f579f8d0b9108762a9d5b804678e4705` | 846 | 32.33 | 10.51 | `0xc657be0b` |
| 5 | `0x37a65135273fa219697e55b0fd42a8cb75881d64` | 2 | 29.89 | 29.71 | `0x0a2f2419` |
| 6 | `0xefabbdefad6c123ffb11f1e3251d516e2764495d` | 28 | 22.27 | 16.77 | `0xc657be0b` |
| 7 | `0x44196b78fef2cf0bbb201dbd5ba5a4cf49dc1784` | 48 | 22.10 | 15.17 | `0x9324cc60` |
| 8 | `0xf2009ae3bd9d8d457f41b3edfd73b44dca01d1c3` | 1 | 19.43 | 19.39 | `0x7db589e6` |
| 9 | `0x80c7a28622da7a87a64a7c89b6e7fa2e4f67c5f2` | 2 | 13.99 | 0.42 | `0xd87dfd3a` |
| 10 | `0x14b93f8412709a90feb6329d4fdfa76442465eac` | 784 | 9.47 | 3.19 | `0x59ea3021`, `0x1b7b5c22` |

### 3.3 Where: DEXes, pools, routes, pairs

#### DEX participation (an arb counts for every DEX it touches)

| DEX | arbs | gross $ of those arbs |
|---|---|---|
| ProjectX | 6,656 | 625.09 |
| Nest | 1,568 | 583.32 |
| WOOFi | 1,015 | 435.66 |
| bin AMM `0x76abc66e…` | 5,068 | 334.45 |
| Ramses V3 | 3,801 | 257.93 |
| Hybra V4 | 3,517 | 120.89 |
| Kittenswap Algebra | 1,957 | 85.84 |
| HyperSwap V3 | 2,701 | 56.67 |
| Upheaval | 1,941 | 30.03 |
| Hybra V3 | 1,584 | 28.46 |
| V3 pool `0x58630448…` (no factory) | 1,056 | 28.18 |
| UltraSolid V3 | 1,305 | 27.54 |

#### Top pools by gross of arbs touching them

| pool | pair | DEX | arbs | gross $ | in our 11? | our executor can call it? |
|---|---|---|---|---|---|---|
| `0x6c9a33e3b592c0d65b3ba59355d5be0d38259285` | USDC/WHYPE 0.05% | ProjectX | 2,411 | 544.41 | **no** | yes |
| `0xbe512f5881b85c48d9c17bc5bb2be047d156d696` | USDC/WHYPE 0.29% | Nest | 8 | 471.97 | **no** | yes (Algebra) |
| `0x5520385bfcf07ec87c4c53a7d8d65595dff69fa4` | multi-asset PMM | WOOFi | 1,015 | 435.66 | **no** | **no** (no swap callback) |
| `0x76abc66e0812736b22e1a96c1d3497ed307c3e7f` | WHYPE/USDC bins | unidentified (20 KB contract, emits `BinSwapped`) | 5,068 | 334.45 | **no** | **no** |
| `0xbd19e19e4b70eb7f248695a42208bc1edbbfb57d` | USD₮0/WHYPE 0.05% | ProjectX | 2,576 | 215.28 | `prjx_WHYPE_USDT0_500` | yes |
| `0x46abbdfc675ffa9ddf032c64fee363745204e63e` | USDC/USD₮0 0.002% | Ramses V3 | 1,660 | 193.48 | **no** | yes |
| `0xf4106e8f30bfec809ac92c2508a363cb8fb90556` | KNTQ/USDC 0.45% | Nest | 33 | 69.01 | no | yes |
| `0xd19a88824a363e9291a6d0fc3baafa93aafc12c5` | KNTQ/WHYPE 1% | ProjectX | 18 | 63.15 | no | yes |
| `0x4c3078122fe4f946a6dd3bff487c19661dea9314` | USDC/WHYPE 0.20% | Hybra V4 (clone) | 280 | 43.66 | no | yes (impl has `uniswapV3SwapCallback`) |
| `0x65818645f86f5019680ad79ba7606943d672a5e9` | USDC/WHYPE 0.21% | Kittenswap Algebra | 177 | 39.97 | no | yes |
| `0x586304481f7be6cb7738bbb913a693dfdd801480` | USDC/WHYPE 0.014% | no `factory()` | 1,056 | 28.18 | no | **no** |
| `0x6df19a40aaf19d01c2616a1765d4d2a4842bffaf` | USD₮0/WHYPE 0.05% | Upheaval (PancakeV3-style) | 1,563 | 27.86 | no | yes (pancake callback) |
| `0x337b56d87a6185cd46af3ac2cdf03cbc37070c30` | USD₮0/WHYPE 0.05% | HyperSwap V3 | 943 | 16.35 | `hyperswap_WHYPE_USDT0_500` | yes |

#### Our 11 pools

| label | arbs touching | gross $ of those arbs |
|---|---|---|
| prjx_WHYPE_USDT0_500 | 2,576 | 215.28 |
| hyperswap_WHYPE_USDT0_500 | 943 | 16.35 |
| prjx_UBTC_USDT0_500 | 390 | 5.85 |
| hyperswap_WHYPE_USDT0 | 103 | 2.65 |
| prjx_WHYPE_USDT0 | 106 | 2.27 |
| prjx_WHYPE_UBTC | 2 | 0.56 |
| hyperswap_WHYPE_UETH | 21 | 0.22 |
| nest_WHYPE_UETH | 7 | 0.13 |
| prjx_WHYPE_UETH | 4 | 0.04 |
| prjx_UBTC_UETH | 2 | 0.02 |
| hyperswap_WHYPE_UBTC | 2 | 0.01 |

- **Arbs entirely inside our 11 pools: 116, $5.42 gross, $0.88 net per day.**
- Arbs touching at least one of them: 3,886 arbs, $235. Almost all of those pair `prjx_WHYPE_USDT0_500` with a USDC pool we don't watch.

#### Top routes (DEX:in>out per leg)

| route | arbs | gross $ | distinct bots |
|---|---|---|---|
| WOOFi USDC>WHYPE · Nest WHYPE>USDC | 1 | 308.68 | 1 |
| ProjectX WHYPE>USDC · Ramses USDC>USD₮0 · ProjectX USD₮0>WHYPE | 2 | 160.23 | 1 |
| Nest USDC>WHYPE · bin AMM WHYPE>USDC | 2 | 140.88 | 2 |
| WOOFi WHYPE>USDC · ProjectX USDC>WHYPE | 1 | 104.30 | 1 |
| ProjectX WHYPE>USDC · Nest USDC>KNTQ · ProjectX KNTQ>WHYPE | 4 | 63.10 | 1 |
| ProjectX WHYPE>USDC · Hybra V4 USDC>WHYPE | 119 | 41.09 | 8 |
| bin AMM USDC>WHYPE · ProjectX WHYPE>USDC | 110 | 25.14 | 10 |
| bin AMM WHYPE>USDC · ProjectX USDC>WHYPE | 33 | 22.10 | 11 |
| Kittenswap WHYPE>USDC · bin AMM USDC>WHYPE | 124 | 20.71 | 9 |
| ProjectX WHYPE>USDC · HyperSwap V3 USDC>WHYPE | 4 | 13.84 | 3 |

#### Token pairs (an arb counts for every pair it touches)

| pair | arbs | gross $ |
|---|---|---|
| USDC/WHYPE | 8,450 | **1,148.91 (90%)** |
| USD₮0/WHYPE | 6,385 | 268.93 |
| USDC/USD₮0 | 2,778 | 209.58 |
| KNTQ/USDC · KNTQ/WHYPE | 62 · 104 | 69.16 · 64.89 |
| UBTC/WHYPE | 1,222 | 34.92 |
| USDM/WHYPE · USDC/USDM | 902 · 895 | 31.26 · 31.25 |
| WHYPE/kHYPE | 966 | 30.80 |
| UETH/WHYPE | 706 | 16.87 |

**Profit token:** WHYPE 11,005 arbs / $827; USDC 1,435 / $398; USD₮0 1,473 / $22; UBTC 436 / $14; UETH 355 / $8.

**Legs:** 2 legs 6,392 / $873; 3 legs 8,038 / $382; 4 legs 633 / $13; 5+ legs 51 / $8.

**BTC/ETH routes are nearly empty**: $35 and $17 of gross respectively. Seven of our 11 pools are BTC/ETH pools.

### 3.4 How: flash loans, block position, priority fees, block type

| | value |
|---|---|
| Arbs with a flash loan in the tx | **40 (0.26%)**, all **Morpho** (fee-free), but **$421 = 33% of gross**. No HyperLend flash loans in arbs. |
| Arbs without a flash loan | 15,074; $855 gross. Bots trade from **pre-funded inventory**. |
| Tx type 2 (EIP-1559) | 92.9% (bot #4 uses only legacy type-0) |
| Base fee | median 0.137 gwei, p90 0.78 gwei |
| Arb priority fee | median **0.010 gwei**, p75 0.14, p90 0.47, p99 5.6, max **4,429** gwei; 37.5% pay zero priority fee |
| All user txs (800-block sample) | median priority fee 0.10 gwei, p90 6.2, p99 98 |
| Gas used per arb | median 243k (bot #2) to 490k (bot #5); a median arb costs **$0.0044** |
| Arbs in big (30M-gas) blocks | 97 (0.64%) but **$454 = 36% of gross** (the large WOOFi/Nest dislocations) |

#### Transaction index of arbs inside their block

| tx index | arbs | share | gross $ |
|---|---|---|---|
| 0 (top) | 1,014 | 6.7% | 280.86 |
| 1 | 1,467 | 9.7% | 479.68 |
| 2–4 | 4,462 | 29.5% | 275.86 |
| 5–9 | 4,723 | 31.2% | 129.54 |
| 10+ | 3,448 | 22.8% | 109.92 |

#### Priority fee scales with prize (priority-gas auction)

| gross bucket | arbs | median prio gwei | p90 prio gwei | median gas / gross | share at idx 0 |
|---|---|---|---|---|---|
| $0–0.01 | 9,509 | 0.001 | 0.09 | 90% | 7% |
| $0.01–0.1 | 5,048 | 0.18 | 0.97 | 73% | 6% |
| $0.1–1 | 514 | 1.8 | 12 | 70% | 9% |
| $1–10 | 32 | 18 | 170 | 35% | 22% |
| $10+ | 11 | **199** | **2,580** | 32% | **45%** |

**Same-block, same-pool races.** There were 1,171 (block, pool) pairs where two *different* bots both arbitraged the pool. In **1,159 of them (99.0%) the earlier arb paid an equal or higher priority fee.**

**Race losers.** In the 800-block sample, **1,164 txs to known arb contracts reverted**, against 1,046 that succeeded. The spray bots `0x196cd870`, `0xff151cf3` and `0x7db589e6` revert 83–96% of the time. Each revert costs about $0.002, so spraying from 70–127 EOAs is cheap.

### 3.5 Backrunning, sandwiching and the mempool

| test | result |
|---|---|
| Arbs with a non-arb swap on one of their pools **earlier in the same block** | 9.4%, against **8.0% for all swap txs (control)**. No meaningful excess. |
| …immediately preceding (idx − 1) | 279 arbs (1.8%) |
| Blocks since the last non-arb swap on the arb's pools | **1: 22%**, 2: 9%, 3: 6%, 4–10: 20%, 11–60: 25%, > 60: 9%, same block: 9% |
| Large user swaps (≥ $2k, n = 11,139) → first arb on that pool | same block after: 3.1%; next block: 5.0%; 2–5 blocks: 9.8%; 6–30 blocks: 22.1%; **none within 30 blocks: 59.9%** |
| Bot answering those large swaps | `0xfc4e4eb3` 2,933 times; `0xc657be0b` 339; `0xcc029db0` 213; `0xff151cf3` 136 |
| Sandwich pattern (X buys, victim buys, X sells, same pool and block) | **0 candidates** |

There is **no evidence of same-block backrunning or sandwiching.** The HyperEVM pattern is **next-block reaction**. The fastest bot lands in block N+1, about 1 s after the trigger in block N. Many dislocations (25% of arbs, 11–60 blocks after the last on-pool swap) are caused by HYPE moving on HyperCore or on other pools, not by a swap on the same pool.

### 3.6 When: volatility drives the pie

The hourly gross tracks HYPE's hourly range on HyperCore: **Spearman 0.76** (arb count vs range: 0.75). **The top 3 hours (13:37, 14:37, 19:37 UTC) made $810, which is 63% of the day.**

| hour (UTC, 11-25) | arbs | gross $ | net $ | HYPE 1h range % | bar (gross) |
|---|---|---|---|---|---|
| 00:37 | 529 | 3.50 | 1.34 | 0.95 | |
| 02:37 | 487 | 23.19 | 5.65 | 1.83 | █ |
| 06:37 | 491 | 148.95 | 120.64 | 2.25 | ████████ |
| 07:37 | 780 | 44.11 | 33.40 | 1.52 | ██ |
| 08:37–12:37 | 250–718 / h | 3.9–8.7 / h | 0.6–3.6 / h | 0.8–1.4 | |
| 13:37 | 1,017 | 169.78 | 157.08 | 2.73 | █████████ |
| 14:37 | 1,437 | 257.68 | 70.60 | 3.49 | █████████████ |
| 15:37 | 863 | 38.30 | 27.77 | 1.86 | ██ |
| 16:37 | 1,345 | 52.69 | 19.67 | 4.63 | ███ |
| 17:37 | 1,198 | 33.70 | 12.37 | 2.34 | ██ |
| 19:37 | 752 | 382.70 | 320.07 | 1.34 | ████████████████████ |
| 21:37–22:37 | 157–181 / h | 3.1–6.3 / h | 1.7–2.0 / h | 0.85–1.13 | |
| 23:37 | 525 | 25.30 | 10.33 | 2.82 | █ |

The full 24-row table is in `out/C_tables.md` and `out/C_extra.json`.

### 3.7 One-sided flow: is there a hidden Core↔EVM arbitrage book?

There were 98,249 single-leg, non-arb swaps from 165 pool-callers. For the top 60 callers by volume, I sampled 6 txs each (350 receipts) and marked their WHYPE/USD fills against the HL HYPE mid, interpolated within the minute.

| caller class | callers | swaps | volume $ | markout vs HL mid |
|---|---|---|---|---|
| routers and aggregators (many EOAs) | 25 | 52,568 | 67.0M | **−$21.5k (≈ −2.7 to −5 bp)**: uninformed user flow |
| mixed | 14 | 33,043 | 7.2M | −$2.5k |
| private bots (pool caller = tx `to`, ≤ 2 EOAs) | 21 | 11,268 | 1.18M | −$275 (≈ 0 to −5 bp) |

**No large, profitable one-sided bot flow was found** at 1-minute mid resolution. Core↔EVM statistical arbitrage through plain single swaps is not a hidden large pie in this window. Caveat: a 1-minute mid cannot resolve edges below a few bp.

---

## 4. Liquidations (7 days, 2026-11-19 → 11-26)

| protocol | liquidations | debt repaid $ | bonus $ |
|---|---|---|---|
| HyperLend `0x00a89d7a…` | 79 | 576,703 | 64,065 |
| Morpho Blue `0x68e37dE8…` | 48 (8 not valued: loan tokens outside the price map) | 422,468 | 34,240 |
| Aave fork `0xcecce0eb…` | 49 | 4,527 | 238 |
| Aave fork `0x1500bd83…` | 7 | 9 | 0.31 |
| Euler-style vaults | 5 | not valued | – |
| **Total** | **188** | **≈ $1.00M** | **≈ $98.5k** |

#### Per day (chart-as-table, bar = bonus)

| day | liquidations | debt $ | bonus $ | |
|---|---|---|---|---|
| 11-19 | 7 | 424 | 38 | |
| 11-20 | 34 | 19,972 | 1,761 | █ |
| **11-21** | **121** | **982,364** | **96,648** | ████████████████████████████████████████ |
| 11-22 | 8 | 9 | 0.31 | |
| 11-23 | 8 | 938 | 96 | |
| 11-24 | 4 | 0.11 | 0.01 | |
| 11-25 (the arb window) | 6 | 0.78 | 0.09 | |

The **median day's bonus is $38.** The 7-day average is $14k per day, but that is one cascade, not a run rate.

#### Size, latency and oracle mechanics

| debt bucket | n | bonus $ | median blocks liquidatable → liquidated |
|---|---|---|---|
| $0–1 | 56 | 1.46 | 665 (dust nobody bothers with) |
| $1–10 | 22 | 5.32 | 5 |
| $10–100 | 22 | 125 | **0** |
| $100–1,000 | 29 | 865 | **0** |
| ≥ $1,000 | 46 | 97,546 | **0** |

- **Lag histogram (all 188):**
  - 0 blocks (still healthy at b−1, liquidated in the first block it was underwater): **78**
  - 1 block: 24
  - 2–3 blocks: 4
  - 4–10 blocks: 8
  - 11–60 blocks: 9
  - 61–600 blocks: 11
  - more than 600 blocks: 20
  - longer than 32,768 blocks (about 9 h): 29, all dust
  - not searched (Euler): 5
- **Liquidations of $10 or more (n = 101):**
  - **62 carried their own RedStone-style `ValueUpdate`** inside the liquidation tx. The liquidator pushes the signed price and liquidates atomically.
  - 8 followed an oracle update earlier in the same block; 4 of those updates came from the liquidator's own EOA.
  - 31 had no oracle event at all.
  - 70 of the 101 had lag 0 and 14 had lag 1.
- **Across all 188 liquidations:** 67 had an oracle update earlier in the same block, and **46 of those updates were sent by the liquidator's own EOA**. Liquidators do not wait for the oracle; they *are* the oracle updater.
- **Flash loans:** 58.5% of liquidations use one. The top liquidator used flash loans in 39 of its 40.
- **Priority fees on liquidations of $1k or more:** median **62 gwei**, p90 **3,199 gwei**, max 18,811 gwei. Median gas used is 806k.

#### Top liquidator contracts

| contract | liqs | debt $ | bonus $ | gas $ | protocols | flash | median prio gwei |
|---|---|---|---|---|---|---|---|
| `0x7a0ea1f770eef7e6e4d1233a76db16f797c872b5` | 40 | 505,938 | **57,414** | 140 | HyperLend | 39/40 | 8.4 |
| `0xf2314753fa7f6cdcc4d27cc6755077a68a6e2fe9` | 28 | 407,003 | **32,992** | 171 | Morpho, HyperLend | 5/28 | 29.7 |
| `0x7d06deb79fc3db8b3d0ba69637427fddd64f81e9` | 7 | 44,544 | 3,968 | 1,236 | HyperLend, Aave fork, Morpho | 6/7 | 396 |
| `0xdd8692bc25972dba5906201960e2dbe783d460fa` | 5 | 24,321 | 2,338 | 534 | HyperLend | 0/5 | 2,266 |
| `0x7250f80367c82452e843d292778b3dab346ad387` | 1 | 7,659 | 568 | 529 | Morpho | 0/1 | 8,161 |

The **top-2 contracts took 91.7% of the 7-day bonus.** There were 15 liquidator contracts in all. Top EOAs include `0xeb80bd1c26b1579ad12f1a366ec9929ce7fbc133` (10 liquidations, $45.2k bonus) and `0x8f3d0ac0f71105646b0db7e46731d814d5345c7d` (6 liquidations, $22.2k).

---

## 5. HyperEVM transaction ordering: docs plus evidence

| question | docs (Hyperliquid gitbook, HyperEVM pages) | on-chain evidence |
|---|---|---|
| Public mempool? | "The onchain mempool … accepts only the next **8 nonces** for each address. Transactions older than 1 day … are pruned." There are two independent mempools (small and big blocks). No pending-tx RPC is documented. | `eth_newPendingTransactionFilter`: hyperlend says not supported (multi-upstream); hypurrscan says method not found. `txpool_*`: not found or rate-limited. **0 sandwiches.** Same-block "after-trigger" arbs run at 9.4%, against an 8.0% baseline. **There is no exploitable public pending-tx feed.** |
| In-block ordering | Docs are silent. | **Priority-fee descending.** 95.4% of sampled multi-tx blocks are perfectly sorted by priority fee (no ascending pair). Only 0.7% of adjacent pairs are ascending and 12.3% are ties. Mean Spearman (index vs priority) is **−0.94**. In 99.0% of same-pool races the earlier bot paid ≥ the later one. |
| Who gets the priority fee | "priority fees are also **burned** … sent to the zero address." | Priority bids are pure deadweight: a winner bidding 4,429 gwei kept $11 of $110. |
| Private relays, builders, bundles | Docs are silent. Blocks are "built as part of Hyperliquid's execution" under HyperBFT. | Nothing bundle-like: no coinbase payments were seen, and ordering is fully explained by priority fee. |
| Block types | Small blocks every 1 s with 3M gas; big blocks every 1 min with 30M gas. `evmUserModify {usingBigBlocks}` sends an address's txs to big blocks only. | Sample (biased toward arb blocks): 9.2 txs per small block. 36% of arb gross landed in big blocks (the large WOOFi/Nest dislocations). Bot #5 is 50% big-block. |
| CoreWriter | "order actions and vault transfers sent from CoreWriter are **delayed onchain for a few seconds** … to prevent any potential latency advantages." | An EVM bot cannot atomically hedge on HyperCore. Core↔EVM arbitrage is legged and not atomic. |
| Gas price | `eth_maxPriorityFeePerGas` "always returns zero"; `eth_gasPrice` returns the next small block's base fee. | 37.5% of arbs pay 0 priority fee. The base fee moved between 0.11 and 0.34 gwei between probes. |

**How the top bots get in early:**

1. They bid priority fees proportional to the prize, because ordering is strictly by tip.
2. They react to block N and land in N+1. With no mempool there is nothing to backrun inside a block.
3. They spray from many EOAs (127, 91 and 71 EOAs for three bots). That works around the 8-nonce mempool window and fires many cheap attempts that revert 83–96% of the time.
4. They trade from inventory (99.7% of arbs use no flash loan), which saves gas.
5. For liquidations, they push the signed RedStone price themselves and liquidate in the same tx or block.

---

## 6. Verdict

**How big is the capturable pie?**

- **Atomic DEX-DEX arbitrage: about $1.3k gross, about $0.8k net of winners' gas, about $0.75k after losers' gas per day** in a moderately volatile 24 h (HYPE 11% daily range).
  - Without the 11 transactions of $10 or more, the floor was **$396 gross and $159 net per day**, spread over 15,103 arbs with a **$0.0008 median net**.
  - The rest (69% of gross) came from those 11 transactions, during volatility spikes.
- **Liquidations: event-driven.**
  - $98.5k bonus in the 7-day window, 98% of it in one cascade (11-21).
  - The median day was $38, and the 24 h arb window had $0.09.
  - The expected value is real but arrives in cascades. It goes to whoever pushes the oracle and bids the tip in the first block.
- **Sandwiching: zero. Same-block backruns: none beyond chance.** One-sided Core↔EVM bot flow: no profitable book visible.

**How concentrated is it?**

- Arbitrage: top-1 bot 44%, top-3 79%, top-10 94% of gross; HHI 2,905.
  - One operator (`0xc875f227…`) makes 58% of all arb txs but nets only $92 a day.
  - The money is in rare dislocations, taken by `0x196cd870…` (127 EOAs, $558 net) and, in priority-fee wars, by `0xfc4e4eb3…`.
- Liquidations: top-2 contracts 92% of bonus.

**What we are missing.**

- **Our 11 pools would have captured $5.42 gross / $0.88 net today.** They hold 8% of volume and almost none of the arbitrage.
- Missing, in order of value:
  1. **ProjectX USDC/WHYPE 5 bp `0x6c9a33e3…`**: 60% of all HyperEVM volume; touches $544 of arb gross.
  2. **Ramses V3 USDC/USD₮0 0.002% `0x46abbdfc…`**: the USDC↔USD₮0 bridge leg; $193.
  3. **Nest USDC/WHYPE 0.29% `0xbe512f58…`**: $472 from 8 arbs.
  4. **WOOFi PMM `0x5520385b…`**: $436; needs a non-callback adapter.
  5. **The bin AMM `0x76abc66e…`**: $334; unidentified interface.
  6. Hybra V4 USDC/WHYPE `0x4c307812…`, Kittenswap USDC/WHYPE `0x65818645…`, Upheaval USD₮0/WHYPE `0x6df19a40…`, plus KNTQ and USDM pools.
- **USDC is the missing quote asset.** USDC/WHYPE is in 90% of arb gross. BTC/ETH routes, which are 7 of our 11 pools, made about $50 combined.
- **Coverage curve (arbs fully inside the watched set), adding pools in order of gross touched:**

  | pools added to our 11 | callback-compatible only | any venue |
  |---|---|---|
  | +2 (ProjectX USDC/WHYPE + Ramses USDC/USD₮0) | $173 (14%) | – |
  | +5 | – | $823 (65%) |
  | +10 | $333 (26%), $95 net | $978 (77%) |

  The "any venue" column includes WOOFi, Nest 0.29% and the bin AMM. The "net" figures are the incumbents' net after their own tip bids.

**What it takes to win a share:**

1. **Latency to the next block, not mempool access.** Read state at block N (WebSocket new heads, or our own node) and have a signed tx at the validators' RPC well inside the 1 s window. 22% of arbs land exactly one block after the last swap on their pools; only 9% are in the same block, which is the chance rate.
2. **Priority-fee bidding scaled to the prize.** Ordering is strictly by tip, and tips are burned. On contested UniV3-family routes the winner bid 32% (median) to 90% of gross (the biggest PGA). Plan to keep **10–70% of gross on contested opportunities**. A fixed low tip loses every race worth more than about $1.
3. **Cheap, repeated attempts.** Reverts cost about $0.002. Spread across several EOAs to get past the 8-nonce window. Revert rates of 50–96% are normal here.
4. **Inventory over flash loans for micro-arbs.** A Morpho flash loan is free but adds gas. Only 0.26% of arbs used one, and those were the ones too large for inventory, $421 in total.
5. **Edge lives where the herd can't trade.** WOOFi, the bin AMM and the high-fee Nest pool produced the uncontested $100–300 wins at 1–4 gwei. Our sealed executor implements only UniV3/Algebra/Pancake/HyperSwap callbacks, so that edge is out of reach without a new, separately reviewed adapter.
6. **Liquidations require oracle pushing.** Bundle the RedStone `ValueUpdate` with `liquidationCall`/`liquidate` in one tx, flash-fund it, and bid tens to thousands of gwei on cascade days. The top two incumbents already take 92%.

**Honest expectation.** With the kit as sealed (11 pools), the measured opportunity is about $1 net per day. With a pool-list expansion to the top 10 callback-compatible pools, plus winning a minority share of races against priority-fee bidders, a realistic target is **tens of dollars per day on normal days**, with upside on volatility spikes and liquidation cascades. That is an estimate, not a measurement. Before more engineering, the deciding question is whether we accept PGA economics on contested routes and build adapters for the uncontested venues; the latter needs owner approval for any change to the sealed kit.

---

### Appendix: files

- Raw: `research_data/C_census/raw/`
  - `C_swaps_24h.jsonl` (187,606 logs)
  - `C_liq_7d.jsonl` (188 logs)
  - `C_receipts_main.jsonl` (17,911)
  - `C_headers_main.jsonl` (13,134)
  - `C_block_receipts_sample.jsonl` (800 blocks)
  - `C_receipts_singles.jsonl` (350)
  - `C_liq_rows.jsonl`
  - `C_hl_candles_1m.json`
  - `C_block_grid.json`
- Outputs: `research_data/C_census/out/`
  - `C_arbs.jsonl` (one row per arb)
  - `C_stats.json`, `C_tables.md`
  - `C_backrun.json`, `C_ordering.json`, `C_reverts.json`, `C_extra.json`
  - `C_singles.json`, `C_volume.json`, `C_kitcompat.json`, `C_coverage.json`
  - `C_liquidations_7d.json`, `C_liq_stats.json`, `C_liq_blocks.json`
  - `C_pools.json`, `C_tokens.json`, `C_dexnames.json`, `C_crosscheck.json`
- **Caveats:**
  - The window is a single day. HYPE's daily range was 11% and Spearman 0.76 against hourly gross, so the per-day pie scales with volatility.
  - The HL candle API returned only about 3.5 days (from 11-22). Liquidations were valued with the protocols' own oracles, so this does not affect them, but 8 Morpho liquidations with non-stable loan tokens are not valued.
  - Revert costs are extrapolated from an 800-block sample.
  - Kit compatibility is judged only by swap-callback selectors in pool bytecode, following EIP-1167 clones. The kit's factory whitelist and safety checks were not re-run.
