# F — Morpho Blue liquidation map on HyperEVM (chain 999)

*Research sub-agent F, 2026-11-26. Read-only: no keys, no signing, no transactions. Every number below comes from the
scripts and raw outputs in `research_data/F_*` (re-runnable). Chain state pinned near blocks 52,255,400–52,257,535
(2026-11-26 ≈ 01:00–02:00 UTC). HYPE at the time: $61.7 (HyperCore mid).*

## 0. Bottom line

1. **The book is complete and small**: 218 Morpho markets, **$57.77M of borrows**. 36 markets hold more than $10k of debt and $57.69M between them, spread over 4,798 live positions. Summed position debt equals each market's `totalBorrowAssets` (coverage 1.0000 in all 36), so nothing is missing.
2. **About $33M of it is liquidatable through the sealed kit today**: the HYPE/kHYPE/UBTC → USDC/USDT0/WHYPE markets, where exits cost 8–75 bp against bonuses of 438–1,268 bp. The rest has no usable exit or is already insolvent:
   - **AVLT/USD₮0 ($19.5M)**: 100% utilization at the 800% APR cap, and $25.6M of accrued debt against $0.71M of AVLT collateral (valued at the oracle). It is insolvent bad debt, not an opportunity, and the AVLT→USD₮0 pool is one-sided. The B catalog listed this market as a $25.6M opportunity; that should be corrected.
   - **hbUSDT/USR and RLP/USR**: their oracle `price()` reverts, so they cannot be liquidated at all.
   - **limUSD, lstHYPE, beHYPE, wstHYPE, USDe and the beatUSD-wrapper markets**: no executor-compatible pool deep enough for $10k.
3. **No position worth money is liquidatable now, and a 10% HYPE drop frees almost nothing.** After HYPE's −43% move ($97.1 on 10-29 → $55.7 on 11-21) the book de-levered: a 10% drop frees $3.9k of debt. The cliff is further out: **−17.5% → $1.23M, −20% → $2.06M ($185k gross bonus), −25% → $8.1M ($885k)**. The one large near-threshold position is a **$1.83M kHYPE/WHYPE@0.86 loop at HF 1.0004**. It is priced by the kHYPE exchange rate, so a HYPE move cannot liquidate it; only that market's borrow rate rising above kHYPE's ~1.96%/yr yield can.
4. **Path E is proven end to end on real state.** The sealed runtime ran at the virtual executor (artifact keccak `0x0c6a4be3…27f0`) against 6 real borrowers in the top markets:
   - WHYPE/USDC@0.77 at HF 0.98: $23k repay → **$1.6k profit**, $230k → $15.3k, $1.15M → $53.8k, using 0.48–1.6M gas.
   - kHYPE/WHYPE@0.86: 430 bp net of a 438 bp bonus.
   - When the route is too shallow for the size, Morpho's `transferFrom` reverts. The failure does **not** come back as `InsufficientProfit`.
5. **Competition: one operator takes about 80%.** In the last 30 days there were 189 liquidations ($3.42M repaid, $314k bonus). **80% of the bonus ($252k) went to one operator.** It uses 4 EOAs and a 170-byte proxy, `0xf2314753…`. In one transaction it pushes the RedStone price (the push is applied) and then liquidates, often at tx index 0, with a median priority fee of 13 gwei.
   - The same RedStone push replayed from an unrelated address is accepted but **skipped**: the feed does not change. So that operator has update rights a public keeper does not have.
   - The public remainder, $62k of bonus in 30 days, went to bots that waited 0–3 blocks for the relayer push. They paid ~12% of the bonus in gas through priority-fee auctions, up to 36,500 gwei.
6. **Expected value for APEX: small and lumpy.**
   - **Normal volatility:** about **$45–90/day mean, $0 median**. Of 366 days, 292 saw HYPE's intraday drop stay under 5%; on those days the market-wide bonus averaged ≈ $1.15k/day and the median day was $1–2.
   - **A 10% HYPE drawdown day:** historically $52k/day market-wide (median $26k) → **≈ $2–6k for APEX on that day**. Against *today's* book a 10% drop yields ≈ $0. A 20% drop would be ≈ $5–30k for APEX, one-off.
   - This is below the B catalog's "$150–1,200/day". The gap comes from the bundler and from the market having already been flushed.

## 1. Methods and coverage

| Step | Method | Result |
|---|---|---|
| RPC limits | `F_probe.mjs`: `eth_getLogs` on Morpho Borrow at 1k…1M ranges | `rpc.hyperlend.finance` serves **500k-block** ranges (1M → rate-limited). `rpc.hypurrscan.io` caps at **1,000 blocks**. `rpc.hyperliquid.xyz/evm` was rate-limited (-32005) on every probe. |
| Archive behaviour | `eth_call` of the HYPE feed at head−0…−2M on both endpoints | **hypurrscan ignores the block tag on `eth_call`** and always answers with latest state. hyperlend serves real history. Historical reads (replays, liquidation-time prices) therefore used hyperlend only. |
| Batch behaviour | 40-item `eth_call` batch | hyperlend rate-limits *each batch item* ("4 upstream rate limited"); hypurrscan took 6.5 s per 40 calls. All position and market reads therefore go through **Multicall3** (`0xcA11…CA11`, 3,808 bytes deployed), 200–250 calls per `eth_call`. |
| Log index | `F_index.mjs`: CreateMarket + Borrow + Liquidate from block 0 to 52,254,830, 500k ranges, adaptive halving, ~1 req/s | **200,777 logs**: 218 CreateMarket, 195,310 Borrow, 5,249 Liquidate. First Morpho log at block 1,988,956. 29 transient errors were all retried with no gaps. Two densest chunks re-counted in quarters gave identical counts (`F_verify_index.mjs`). |
| Markets | `F_markets.mjs`: params from CreateMarket data; `market()`, token metadata, oracle `price()`, oracle legs | USD values come from HyperCore mids (HYPE/BTC/ETH), stables at $1, and the rest derived through market oracles. |
| Positions | `F_positions.mjs`: 25,991 (market, `Borrow.onBehalf`) pairs → `position()` via Multicall3 at one block | **4,798 live**. Borrow assets use interest accrued to the block timestamp (`IRM.borrowRateView` + Morpho `wTaylorCompounded`) and round up (`toAssetsUp`). HF = `collateral·price/1e36·lltv/borrowAssets`. **Coverage**: summed position debt equals market `totalBorrowAssets + accrued` to 4 decimals in all 36 markets. |
| Oracles | `F_oracles.mjs`: MorphoChainlinkOracleV2 legs → feed `description`, `latestRoundData`, RedStone `getDataFeedId`, Pyth `priceId`, Chainlink `aggregator`. 30 days of logs on feed + adapter + aggregator addresses (39,327 logs) | Cadence, heartbeat and deviation measured (§4). |
| RedStone permission | `F_redstone_permission*.mjs`: the exact calldata of a real relayer push, replayed one block earlier from an unrelated address through a code-override helper that then reads `latestRoundData` | The call succeeds but the value is **unchanged**: the update is skipped for non-authorised callers (§4.2). |
| History | `F_history.mjs`: all Liquidate events. Detailed 30-day window: tx sender, tx index, priority fee, gas, swap pools, and latency after the market's last oracle update | §5. |
| Swap-back | `F_pools.mjs`: 11,060 factory queries (`getPool` fee / tick-spacing, `poolByPair`) on 10 CL factories for 140 pairs → 385 pools, 87 above $2k TVL; swap callback read from bytecode (EIP-1167 followed). `F_routes.mjs`: exact Quoter-trick quotes on executor-compatible paths of ≤ 3 hops | §6. |
| Simulation | `F_simulate.mjs`: `executeMorphoLiquidation` through `virtualExecutorOverrides` (sealed runtime) plus a Morpho storage override (position slot verified with `eth_getStorageAt` first), or an oracle code stub | §7. |
| Scenario / EV | `F_analyze.mjs`, `F_hype_grid.json`, `F_ev.mjs` with HyperCore daily/hourly HYPE candles | §3, §8. |

Rate discipline: every script paces each endpoint at ≥ 350 ms per HTTP request (≤ 2.9/s; the indexer ran at ~1/s). No other process was touched.

## 2. Markets

### T1. Markets with > $10k borrows (36 of 218)

| # | Collateral / loan @ LLTV | LIF bonus | Borrow | Supply | Util. | Borrow APR | Positions | Min HF | Oracle (legs) | Kind | Best exit @ $100k (cost bp) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| 1 | AVLT/USD₮0@0.915 | 2.62% | $19.55M | $19.55M | 100% | 800.0% | 262 | 0.000 | BASE1:AVLT_FUNDAMENTAL/USD | FUNDAMENTAL (exchange-rate only) | **none** |
| 2 | WHYPE/USDC@0.77 | 7.41% | $7.82M | $9.28M | 84% | 5.3% | 178 | 1.103 | BASE1:HYPE | market-priced | 28 (projectx:WHYPE/USDC) |
| 3 | kHYPE/USDC@0.77 | 7.41% | $7.64M | $9.08M | 84% | 5.3% | 190 | 0.922 | BASE1:kHYPE QUOTE1:USDC | market-priced | 29 (ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC) |
| 4 | kHYPE/USDC@0.625 | 12.68% | $5.25M | $6.20M | 85% | 5.3% | 504 | 0.000 | BASE1:kHYPE_FUNDAMENTAL BASE2:HYPE | FUNDAMENTAL rate x market HYPE/USD | 29 (ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC) |
| 5 | WHYPE/USD₮0@0.625 | 12.68% | $4.03M | $4.86M | 83% | 6.7% | 213 | 0.333 | BASE1:HYPE QUOTE1:USDT | market-priced | 16 (projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 6 | kHYPE/WHYPE@0.86 | 4.38% | $3.46M | $3.97M | 87% | 0.8% | 819 | 1.000 | BASE1:kHYPE_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | 9 (ramses:WHYPE/kHYPE) |
| 7 | limUSD/USDC@0.86 | 4.38% | $2.73M | $3.06M | 89% | 7.5% | 21 | 1.040 | BASE1:A port of a chainlink aggregator powered by pyth network feeds | market-priced | **none** |
| 8 | kHYPE/USD₮0@0.625 | 12.68% | $2.42M | $3.00M | 81% | 6.4% | 96 | 1.117 | BASE1:kHYPE_FUNDAMENTAL/USD QUOTE1:USDT | FUNDAMENTAL rate x market quote leg | 52 (ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 9 | lstHYPE/WHYPE@0.915 | 2.62% | $812.3k | $906.3k | 90% | 3.4% | 17 | 1.003 | BASE1:lstHYPE_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | **none** |
| 10 | UBTC/USD₮0@0.77 | 7.41% | $700.9k | $873.1k | 80% | 6.6% | 167 | 0.653 | BASE1:UBTC QUOTE1:USDT | market-priced | 72 (projectx:WHYPE/UBTC -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 11 | UBTC/USDC@0.77 | 7.41% | $490.0k | $693.0k | 71% | 3.1% | 126 | 1.007 | BASE1:UBTC QUOTE1:USDC | market-priced | 72 (projectx:WHYPE/UBTC -> projectx:WHYPE/USDC) |
| 12 | WHYPE/USDC@0.625 | 12.68% | $455.3k | $638.8k | 71% | 3.0% | 132 | 1.056 | BASE1:HYPE | market-priced | 28 (projectx:WHYPE/USDC) |
| 13 | kHYPE/USD₮0@0.77 | 7.41% | $343.4k | $435.9k | 79% | 6.3% | 35 | 1.083 | BASE1:kHYPE QUOTE1:USDT | market-priced | 37 (ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 14 | wmasterUSD/beatUSD@0.915 | 2.62% | $318.8k | $360.6k | 88% | 0.1% | 160 | 1.000 | BASE1:Price Feed USD+ QUOTE1:constant 1 | market-priced | **none** |
| 15 | UBTC/USDe@0.77 | 7.41% | $229.8k | $251.6k | 91% | 12.0% | 96 | 0.528 | BASE1:UBTC QUOTE1:USDe | market-priced | **none** |
| 16 | hbUSDT/USR@0.915 | 2.62% | $226.8k | $226.8k | 100% | 800.0% | 140 | 0.000 | BASE1:hbUSDT_FUNDAMENTAL QUOTE1:USR | FUNDAMENTAL rate x market quote leg | **none** |
| 17 | beHYPE/WHYPE@0.86 | 4.38% | $186.0k | $209.2k | 89% | 0.4% | 33 | 1.000 | BASE1:beHYPE_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | **none** |
| 18 | wstHYPE/USDC@0.77 | 7.41% | $167.8k | $199.5k | 84% | 5.2% | 35 | 0.812 | BASE1:stHYPE QUOTE1:USDC | market-priced | only ≤$10k: -364 |
| 19 | WHYPE/USDC@0.86 | 4.38% | $143.1k | $157.3k | 91% | 6.1% | 25 | 1.058 | BASE1:HYPE / USD QUOTE1:USDC / USD | market-priced | 28 (projectx:WHYPE/USDC) |
| 20 | wstHYPE/WHYPE@0.86 | 4.38% | $109.2k | $139.5k | 78% | 0.4% | 75 | 1.020 | BASE1:wstHype/stHype exchange rate BASE2:stHYPE/HYPE | FUNDAMENTAL rate x market HYPE/USD | only ≤$10k: -12 |
| 21 | wWHYPE/beatUSD@0.625 | 12.68% | $82.5k | $87.4k | 94% | 3.0% | 127 | 1.000 | BASE1:RedStone Price Feed for HYPE QUOTE1:RedStone Price Feed for USDC | market-priced | **none** |
| 22 | wbeHYPE/beatUSD@0.625 | 12.68% | $80.9k | $85.1k | 95% | 2.1% | 45 | 0.000 | BASE1:RedStone Price Feed for beHYPE_MAIN_FUNDAMENTAL BASE2:RedStone Price Feed for HYPE QUOTE1:RedStone Price Feed for USDC | FUNDAMENTAL rate x market HYPE/USD | **none** |
| 23 | WHYPE/USDe@0.625 | 12.68% | $77.4k | $84.7k | 91% | 12.0% | 306 | 0.771 | BASE1:HYPE QUOTE1:USDe | market-priced | **none** |
| 24 | UBTC/USD₮0@0.86 | 4.38% | $53.3k | $64.8k | 82% | 6.6% | 20 | 1.124 | BASE1:UBTC QUOTE1:USDT | market-priced | 72 (projectx:WHYPE/UBTC -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 25 | WHYPE/USD₮0@0.77 | 7.41% | $52.7k | $65.8k | 80% | 6.3% | 18 | 1.272 | BASE1:HYPE BASE2:USDC QUOTE1:USDT | market-priced | 16 (projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 26 | wUBTC/beatUSD@0.625 | 12.68% | $42.9k | $45.5k | 94% | 3.0% | 45 | 1.098 | BASE1:RedStone Price Feed for BTC QUOTE1:RedStone Price Feed for USDC | market-priced | **none** |
| 27 | wstHYPE/USD₮0@0.625 | 12.68% | $32.8k | $49.7k | 66% | 1.6% | 14 | 1.335 | BASE1:wstHype/stHype exchange rate BASE2:stHYPE QUOTE1:USDT | FUNDAMENTAL rate x market HYPE/USD | only ≤$10k: 13 |
| 28 | wstHYPE/WHYPE@0.915 | 2.62% | $32.6k | $36.5k | 89% | 7.8% | 158 | 1.001 | BASE1:Pyth(redemption rate)-wstHYPE/stHYPE | FUNDAMENTAL (exchange-rate only) | only ≤$10k: 3 |
| 29 | UETH/USD₮0@0.77 | 7.41% | $24.9k | $31.1k | 80% | 6.3% | 126 | 1.132 | BASE1:ETH QUOTE1:USDT | market-priced | 243 (projectx:WHYPE/UETH -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0) |
| 30 | wXAUt0/beatUSD@0.625 | 12.68% | $24.1k | $25.4k | 95% | 2.2% | 21 | 1.113 | BASE1:XAUt QUOTE1:RedStone Price Feed for USDC | market-priced | **none** |
| 31 | cmETH/UETH@0.915 | 2.62% | $24.1k | $24.2k | 99% | 4.5% | 155 | 1.010 | BASE1:cmETH_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | **none** |
| 32 | wstHYPE/WHYPE@0.86 | 4.38% | $21.3k | $24.2k | 88% | 0.8% | 44 | 1.027 | BASE1:wstHype/stHype exchange rate | FUNDAMENTAL (exchange-rate only) | only ≤$10k: 3 |
| 33 | RLP/USR@0.86 | 4.38% | $17.2k | $17.2k | 100% | 800.0% | 22 | 0.000 | BASE1:RLP_FUNDAMENTAL QUOTE1:USR | FUNDAMENTAL rate x market quote leg | **none** |
| 34 | PT-kHYPE-13NOV2025/WHYPE@0.86 | 4.38% | $16.7k | $18.3k | 92% | 13.3% | 13 | 1.014 | BASE1:0xe2684d | market-priced | **none** |
| 35 | hbUSDT/USD₮0@0.915 | 2.62% | $14.6k | $17.3k | 85% | 18.5% | 221 | 0.973 | BASE1:Ojo Yield Risk Engine RedStone Price Feed for hbUSDT_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | only ≤$10k: 570 |
| 36 | hbHYPE/WHYPE@0.915 | 2.62% | $13.9k | $15.1k | 92% | 10.6% | 139 | 0.999 | BASE1:hbHYPE_FUNDAMENTAL | FUNDAMENTAL (exchange-rate only) | **none** |

Notes on T1:
- **AVLT/USD₮0** has been at 100% utilization since at least 2026-11-13 (`lastUpdate`), with the IRM at its 800% APR cap. Accrual since `lastUpdate` alone is +$6.09M. The top AVLT borrowers hold $297 to $100k of collateral each against $2–3.5M of debt. Liquidating them would only realise bad debt for the suppliers: the bonus is 2.62% of the dust collateral.
- **hbUSDT/USR** and **RLP/USR**: `price()` reverts (the USR / RLP_FUNDAMENTAL feeds return nothing), so `liquidate` reverts. Both markets are also at 100% utilization and 800% APR.
- **wstHYPE/USDC@0.77** is priced with the *stHYPE* feed alone, so wstHYPE collateral is valued at about 1 stHYPE instead of 1.038. That is why the $10k exit shows −349 bp (a gain vs the oracle). The market is small ($168k) and its pool holds $34k.
- The lowest HFs listed in kHYPE/USDC, WHYPE/USD₮0, UBTC and the USDe markets belong to **dust positions** (debt below $1). Nothing with more than $100 of debt is liquidatable now, except the insolvent AVLT/USR positions.

## 3. Health factors and the liquidation map

### T2. Health-factor distribution (debt in each HF bucket, interest accrued to block 52256224)

| Market | 0-1 | 1-1.01 | 1.01-1.02 | 1.02-1.03 | 1.03-1.05 | 1.05-1.1 | 1.1-1.25 | 1.25-1.5 | 1.5-2 | 2+ |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| AVLT/USD₮0@0.915 | $25.64M | · | · | · | · | · | · | · | · | $78 |
| WHYPE/USDC@0.77 | · | · | · | · | · | · | $959.3k | $3.84M | $2.32M | $695.6k |
| kHYPE/USDC@0.77 | $0 | · | · | · | · | · | $442.4k | $1.23M | $4.09M | $1.87M |
| kHYPE/USDC@0.625 | $0 | $0 | · | · | $0 | $0 | $593.4k | $854.6k | $2.28M | $1.52M |
| WHYPE/USD₮0@0.625 | $0 | $0 | · | · | · | · | $130 | $3.91M | $55.2k | $65.6k |
| kHYPE/WHYPE@0.86 | · | $1.84M | $11.3k | $285.4k | $224.0k | $413.5k | $327.0k | $55.9k | $44.3k | $256.2k |
| limUSD/USDC@0.86 | · | · | · | · | $480.5k | $246.8k | $317.4k | $1.61M | $79.5k | $190 |
| kHYPE/USD₮0@0.625 | · | · | · | · | · | · | $35.9k | $16.3k | $2.21M | $161.3k |
| lstHYPE/WHYPE@0.915 | · | $46 | · | · | · | $380.1k | $412.3k | $19.9k | · | $0 |
| UBTC/USD₮0@0.77 | $0 | · | · | · | · | $0 | $355.0k | $328.6k | $14.3k | $3.1k |
| UBTC/USDC@0.77 | · | $0 | $0 | · | · | $21.3k | $85.5k | $103.5k | $217.7k | $62.0k |
| WHYPE/USDC@0.625 | · | · | · | · | · | $0 | · | $48.3k | $31.0k | $376.0k |
| kHYPE/USD₮0@0.77 | · | · | · | · | · | $0 | $2.9k | $107.4k | $138.5k | $94.6k |
| wmasterUSD/beatUSD@0.915 | · | $1 | · | · | · | · | $22.6k | $206.0k | $37.2k | $53.0k |
| UBTC/USDe@0.77 | $0 | · | $0 | · | · | $0 | $120.7k | $92.8k | $13.2k | $3.1k |
| hbUSDT/USR@0.915 | $390.3k | · | · | · | · | · | · | · | · | · |
| beHYPE/WHYPE@0.86 | · | $246 | · | $79 | · | $177.8k | $6.7k | $566 | $42 | $565 |
| wstHYPE/USDC@0.77 | $0 | · | · | · | · | · | $19.0k | $106.9k | $1.4k | $40.6k |
| WHYPE/USDC@0.86 | · | · | · | · | · | $1.2k | $2 | $23.6k | $98.9k | $19.4k |
| wstHYPE/WHYPE@0.86 | · | · | · | $1 | $13 | $1.3k | $11.8k | $94.8k | $146 | $1.2k |

### T3. Liquidation map — oracle-price shock of the collateral (debt that becomes liquidatable / est. liquidator profit, single tx per position)

| Market | Oracle kind | −1% | −2% | −3% | −5% | −10% | −20% |
|---|---|---|---|---|---|---|---|
| AVLT/USD₮0@0.915 | FUNDAMENTAL (exchange-rate only) | $25.64M / $0 | $25.64M / $0 | $25.64M / $0 | $25.64M / $0 | $25.64M / $0 | $25.64M / $0 |
| WHYPE/USDC@0.77 | market-priced | · | · | · | · | $2.7k / $194 | $959.3k / $35.4k |
| kHYPE/USDC@0.77 | market-priced | · | · | · | · | · | $442.4k / $31.0k |
| kHYPE/USDC@0.625 | FUNDAMENTAL rate x market HYPE/USD | · | · | · | · | · | $593.4k / $56.6k |
| WHYPE/USD₮0@0.625 | market-priced | · | · | · | · | · | $130 / $12 |
| kHYPE/WHYPE@0.86 | FUNDAMENTAL (exchange-rate only) | $1.84M / $16.1k | $1.85M / $16.5k | $2.14M / $28.7k | $2.60M / $48.6k | $2.85M / $58.9k | $3.10M / $69.6k |
| limUSD/USDC@0.86 | market-priced | · | · | · | $480.5k / $0 | $727.3k / $0 | $1.04M / $0 |
| kHYPE/USD₮0@0.625 | FUNDAMENTAL rate x market quote leg | · | · | · | · | · | $35.9k / $4.4k |
| lstHYPE/WHYPE@0.915 | FUNDAMENTAL (exchange-rate only) | $46 / $0 | $46 / $0 | $46 / $0 | $46 / $0 | $380.2k / $0 | $792.5k / $0 |
| UBTC/USD₮0@0.77 | market-priced | · | · | · | · | · | $355.0k / $15.6k |
| UBTC/USDC@0.77 | market-priced | · | · | · | · | $21.3k / $1.5k | $106.8k / $7.4k |
| WHYPE/USDC@0.625 | market-priced | · | · | · | · | · | · |
| kHYPE/USD₮0@0.77 | market-priced | · | · | · | · | · | $2.9k / $197 |
| wmasterUSD/beatUSD@0.915 | market-priced | · | · | · | · | · | $22.6k / $0 |
| UBTC/USDe@0.77 | market-priced | · | · | · | · | · | $120.7k / $0 |
| hbUSDT/USR@0.915 | FUNDAMENTAL rate x market quote leg | $390.3k / $0 | $390.3k / $0 | $390.3k / $0 | $390.3k / $0 | $390.3k / $0 | $390.3k / $0 |
| beHYPE/WHYPE@0.86 | FUNDAMENTAL (exchange-rate only) | $246 / $0 | $246 / $0 | $325 / $0 | $326 / $0 | $178.1k / $0 | $184.8k / $0 |
| wstHYPE/USDC@0.77 | market-priced | · | · | · | · | · | $19.0k / $1.9k |
| WHYPE/USDC@0.86 | market-priced | · | · | · | · | $1.2k / $47 | $1.2k / $47 |
| wstHYPE/WHYPE@0.86 | FUNDAMENTAL rate x market HYPE/USD | · | · | · | $17 / $0 | $1.9k / $48 | $13.1k / $496 |

T3 shocks each market's oracle price by itself. That says what happens *if that oracle moves*; it does not say whether it will:
- **Market-priced legs** follow the DEX/CEX price: RedStone HYPE, kHYPE, stHYPE, UBTC, ETH; Chainlink HYPE/USD; Pyth limUSD.
- **FUNDAMENTAL feeds** (kHYPE_FUNDAMENTAL, lstHYPE_FUNDAMENTAL, beHYPE_FUNDAMENTAL, hbHYPE_FUNDAMENTAL, AVLT_FUNDAMENTAL, cmETH_FUNDAMENTAL, the wstHYPE exchange-rate adapters) only move with the staking or vault exchange rate. Over 30 days kHYPE_FUNDAMENTAL rose 1.02716 → 1.02876 (+1.96%/yr) with zero decreases; lstHYPE rose +2.0%/yr, beHYPE +0.2%/yr; hbHYPE and AVLT were flat. **A kHYPE depeg on DEX therefore never triggers kHYPE/WHYPE liquidations, but it makes their swap-back unprofitable.**
- **kHYPE_FUNDAMENTAL/USD** (kHYPE/USD₮0@0.625) and kHYPE/USDC@0.625 (kHYPE_FUNDAMENTAL × HYPE) **do move with HYPE/USD**, through the HYPE leg.

### T4. HYPE drawdown (every HYPE-priced oracle shocked; LST/HYPE exchange-rate markets unchanged; positions ≥ $100 debt)

| HYPE drop | Positions | Debt liquidatable | Gross LIF bonus | Main markets |
|---:|---:|---:|---:|---|
| −5.0% | 0 | $0 | $0 |  |
| −7.5% | 1 | $1.2k | $53 | WHYPE/USDC@0.86:1k |
| −10.0% | 2 | $3.9k | $255 | WHYPE/USDC@0.77:3k, WHYPE/USDC@0.86:1k |
| −12.5% | 12 | $52.7k | $4.2k | WHYPE/USDC@0.77:28k, wstHYPE/USDC@0.77:12k, kHYPE/USDC@0.625:5k, kHYPE/USDC@0.77:4k |
| −15.0% | 20 | $103.7k | $8.3k | WHYPE/USDC@0.77:71k, wstHYPE/USDC@0.77:12k, kHYPE/USDC@0.625:12k, kHYPE/USDC@0.77:4k |
| −17.5% | 37 | $1.23M | $91.5k | WHYPE/USDC@0.77:959k, kHYPE/USDC@0.77:237k, kHYPE/USDC@0.625:12k, wstHYPE/USDC@0.77:12k |
| −20.0% | 48 | $2.06M | $185.5k | WHYPE/USDC@0.77:959k, kHYPE/USDC@0.625:593k, kHYPE/USDC@0.77:442k, kHYPE/USD₮0@0.625:36k |
| −25.0% | 83 | $8.12M | $885.0k | WHYPE/USD₮0@0.625:3906k, WHYPE/USDC@0.77:1929k, kHYPE/USDC@0.625:1426k, kHYPE/USDC@0.77:767k |
| −30.0% | 125 | $11.06M | $1.11M | WHYPE/USDC@0.77:4481k, WHYPE/USD₮0@0.625:3906k, kHYPE/USDC@0.625:1446k, kHYPE/USDC@0.77:972k |
| −40.0% | 253 | $16.82M | $1.67M | WHYPE/USDC@0.77:5143k, WHYPE/USD₮0@0.625:3964k, kHYPE/USDC@0.77:3108k, kHYPE/USD₮0@0.625:2259k |

The kHYPE/WHYPE@0.86 market (the $1.84M in its 1–1.01 HF bucket is one borrower, `0x9466140c…`, at HF 1.0004) is excluded from T4 because HYPE moves do not affect it. Its HF drifts by (kHYPE yield − WHYPE borrow rate) ≈ +1.16%/yr today (1.96% − 0.80%). It becomes liquidatable only if the market's utilization (87% now) goes to 100%: the adaptive IRM would then compound the borrow rate (≈ ×2 every ~5 days at full utilization) until it exceeds the yield. **This trigger comes from interest accrual, not from an oracle push.** Simulated at HF 0.98, this position pays 430 bp of repay on $18k–$183k (Ramses/Nest kHYPE pools, 8–11 bp exits).

## 4. Oracles

### 4.1 Structure and cadence

### T5. Oracle feeds behind the kept markets (30-day update stream, RedStone multi-feed adapter `0x24c8964338deb5204b096039147b8e8c3aea42cc`)

| Feed | Provider | Description / data id | Age at read | Updates 24 h | Median gap | Max gap | Moves (p05 / p50) | Markets |
|---|---|---|---:|---:|---:|---:|---|---:|
| `0x6ed89c63…` | RedStone | AVLT_FUNDAMENTAL/USD | 156 s | 279 | 310 s | 409 s | 0.0 bp | 1 |
| `0xa8a94da4…` | RedStone | HYPE | 2696 s | 119 | 507 s | 17979 s | 35 / 50 bp | 6 |
| `0xf2448dc0…` | RedStone | kHYPE | 2696 s | 111 | 539 s | 21605 s | 36 / 51 bp | 2 |
| `0x4c899683…` | RedStone | USDC | 17543 s | 6 | 21602 s | 21610 s | 0.0 bp | 4 |
| `0xffe5f5e9…` | RedStone | kHYPE_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 2 |
| `0x5e21f653…` | RedStone | USDT | 18601 s | 5 | 21602 s | 21608 s | 0.0 bp | 8 |
| `0x2bbcda55…` | Pyth | A port of a chainlink aggregator powered by pyth network feeds | 97 s | – | – | – | – | 1 |
| `0x82721e2c…` | RedStone | kHYPE_FUNDAMENTAL/USD | 2696 s | 111 | 541 s | 21605 s | 37 / 51 bp | 1 |
| `0xa569e68b…` | RedStone | lstHYPE_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |
| `0x7d05cd51…` | RedStone | UBTC | 646 s | 76 | 820 s | 21611 s | 35 / 45 bp | 4 |
| `0xbe2dda71…` | other | Price Feed USD+ | 49130 s | – | – | – | – | 1 |
| `0xbc25f83e…` | other | constant 1 | 0 s | – | – | – | – | 1 |
| `0xca727511…` | RedStone | USDe | 18586 s | 5 | 21610 s | 21618 s | 0.1 bp | 2 |
| `0x96572d32…` | RedStone | hbUSDT_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |
| `0x29d2fec8…` | RedStone | USR | n/a | – | – | – | – | 2 |
| `0xbe4d4d2f…` | RedStone | beHYPE_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |
| `0x4cec96a6…` | RedStone | stHYPE | 2696 s | 111 | 541 s | 21605 s | 37 / 51 bp | 2 |
| `0xa5a72ef1…` | Chainlink-style proxy | HYPE / USD | 3412 s | 77 | 690 s | 22140 s | 50.4 bp | 1 |
| `0xa0adc43c…` | Chainlink-style proxy | USDC / USD | 30689 s | 1 | 86417 s | 86477 s | – | 1 |
| `0x46a08c70…` | other | wstHype/stHype exchange rate | n/a | – | – | – | – | 2 |
| `0xec34d1cf…` | RedStone | stHYPE/HYPE | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |
| `0x3e513fae…` | other | RedStone Price Feed for HYPE | 2696 s | – | – | – | – | 2 |
| `0x6ed50a60…` | other | RedStone Price Feed for USDC | 17543 s | – | – | – | – | 4 |
| `0xa80de049…` | other | RedStone Price Feed for beHYPE_MAIN_FUNDAMENTAL | 18556 s | – | – | – | – | 1 |
| `0xf21025a0…` | other | RedStone Price Feed for BTC | 3361 s | – | – | – | – | 1 |
| `0xe6e8badb…` | other | Pyth(redemption rate)-wstHYPE/stHYPE | 3492723 s | – | – | – | – | 1 |
| `0x4bad96dd…` | RedStone | ETH | 3361 s | 80 | 585 s | 21605 s | 12 / 50 bp | 1 |
| `0xa3a75fd9…` | RedStone | XAUt | 3644 s | 27 | 4419 s | 21622 s | 35.1 bp | 1 |
| `0x5c4c8d6f…` | RedStone | cmETH_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |
| `0xe2da3f7c…` | other | wstHype/stHype exchange rate | n/a | – | – | – | – | 1 |
| `0xd6156f81…` | RedStone | RLP_FUNDAMENTAL | n/a | – | – | – | – | 1 |
| `0xe2684d91…` | other | null | n/a | – | – | – | – | 1 |
| `0x53156e99…` | other | Ojo Yield Risk Engine RedStone Price Feed for hbUSDT_FUNDAMENTAL | 18586 s | – | – | – | – | 1 |
| `0xdb924a25…` | RedStone | hbHYPE_FUNDAMENTAL | 18586 s | 5 | 21610 s | 21618 s | 0.0 bp | 1 |

- **RedStone push via one multi-feed adapter** (`0x24c8964338deb5204b096039147b8e8c3aea42cc`, `updateDataFeedsValuesPartial(bytes32[])`, 3-signer threshold) backs every large market. Three relayer EOAs push: `0x2327c3cd…`, `0xe08496b4…`, `0x699dd8ba…`.
  - **Deviation-driven feeds** (HYPE, kHYPE, stHYPE, kHYPE_FUNDAMENTAL/USD, UBTC, ETH): 37–119 pushes per 24 h. Moves cluster at 30–75 bp (HYPE: p05 35 bp, p50 50 bp; only 71 of 2,509 non-heartbeat moves were under 20 bp, which are re-pushes inside multi-feed batches), so the **deviation threshold is ≈ 0.5%**. The **heartbeat is 6 h** (max gap 21,605 s).
  - **Rate and stable feeds** (USDC, USDT, USDe, *_FUNDAMENTAL): heartbeat only, about 5 per 24 h.
  - AVLT_FUNDAMENTAL/USD pushes every ~310 s at a constant 1.09449.
  - On-chain cost per push is 1–35 feeds per tx (12,436 single-feed txs vs 2,194 two-feed txs in 30 days).
- **Chainlink** (`HYPE / USD` proxy `0xa5a72ef1…` → OCR aggregator `0xc9b4b6e0…`, 10 transmitters through `forward(address,bytes)`; USDC/USD 24 h heartbeat) backs only WHYPE/USDC@0.86 ($143k). HYPE/USD: 77 updates per 24 h, ~0.5% deviation.
- **Pyth** (`PythAggregatorV3` port `0x2bbcda55…`, Pyth `0xe9d69CdD6Fe41e7B621B4A688C5D1a68cB5c8ADc`, id `0x2e8a8a3f…`) backs limUSD/USDC. Pyth is pull-based, so **anyone can push a fresh price**. limUSD has no DEX exit, though, so this is not actionable.
- **Liquidations become possible at a RedStone relayer push** (deviation ≈ 0.5% or the 6 h heartbeat), **or at an authorised bundler's own push** (§4.2), **or through interest accrual alone** on FUNDAMENTAL markets.

### 4.2 Who can push RedStone prices (decisive for strategy)

`F_redstone_permission3.json` takes the latest real relayer pushes for HYPE, kHYPE, UBTC and kHYPE_FUNDAMENTAL. Each one was replayed at block *b − 1* from an unrelated address through a helper. The adapter call **succeeds**, but `latestRoundData` is **unchanged** (HYPE stays at 56.316 instead of the relayer's 56.574). In other words the adapter silently skips non-authorised updaters (it emits `UpdateSkipDueToBlockTimestamp` / `UpdateSkipDueToDataTimestamp`, topics `0xd2fed36e` / `0xf34a5561`; 646 and 798 such skips in 30 days).

By contrast, every one of the 67 "same-tx" liquidations in the last 30 days (`F_oev_check.json`) follows this log order: `RedStone ValueUpdate` (applied) → Morpho `Liquidate` → swaps. They all come from `0xf2314753…` (a 170-byte proxy, selector `0x9038624a`) and senders `0x6c246928…`, `0x344f86e9…`, `0x39e940dd…`, `0x8f3d0ac0…`. **That operator is an authorised updater and in effect holds the oracle-extractable value (OEV) on RedStone markets.** It liquidates in the same transaction as the price change, so a public keeper reacting to the price change is always at least one transaction behind.

## 5. Liquidation history

### T6. Liquidate events by month (all 5,249 since deployment; bonus in oracle terms = repaid × (LIF − 1))

| Month | Count | Repaid | Bonus | HYPE max daily drop |
|---|---:|---:|---:|---:|
| 2025-05 | 67 | $185.2k | $23.3k | 0.0% |
| 2025-06 | 228 | $336.3k | $40.4k | 0.0% |
| 2025-07 | 238 | $521.9k | $36.6k | 0.0% |
| 2025-08 | 266 | $3.57M | $322.7k | 0.0% |
| 2025-09 | 204 | $2.55M | $230.2k | 0.0% |
| 2025-10 | 615 | $6.56M | $553.5k | 0.0% |
| 2025-11 | 825 | $5.69M | $453.2k | 7.2% |
| 2025-12 | 588 | $1.70M | $202.7k | 9.9% |
| 2026-01 | 318 | $676.4k | $56.8k | 12.4% |
| 2026-02 | 296 | $3.46M | $151.9k | 12.5% |
| 2026-03 | 91 | $8.2k | $468 | 8.3% |
| 2026-04 | 62 | $49.6k | $2.1k | 7.5% |
| 2026-05 | 65 | $163.4k | $10.5k | 8.6% |
| 2026-06 | 303 | $6.23M | $340.7k | 15.5% |
| 2026-07 | 701 | $2.74M | $73.3k | 9.5% |
| 2026-08 | 81 | $639.4k | $38.7k | 7.4% |
| 2026-09 | 79 | $85.1k | $2.9k | 6.5% |
| 2026-10 | 35 | $1.09M | $135.1k | 6.8% |
| 2026-11 | 187 | $3.42M | $314.2k | 16.7% |

**30-day detail** (2026-10-27 → 11-25; HYPE $97.1 → $55.7):
- **Volume:** 189 liquidations, **$3.42M repaid, $314k bonus** (oracle terms), $0 bad debt realised. Sizes: median $110, p90 $28.6k, max $433k; 30 were ≥ $10k and 11 were ≥ $100k.
- **Concentration:** 60 liquidations / $1.85M on 11-14 alone (HYPE −16.7% intraday) and 32 / $418k on 11-21.
- **Who:**
  - Bundler `0xf2314753…`: 76 txs, $2.81M repaid, **$252k bonus (80%)**, $389 total gas (0.2% of bonus, median priority 13 gwei), usually tx index 0. Its caller contracts rotate: 13 callers, first seen 2026-07-18 … 11-24.
  - Public: 112 txs, $612k repaid, $62k bonus, **$7.3k gas (12% of bonus)**. Contested cascade liquidations paid 4,900–36,500 gwei priority. Examples: $300k kHYPE/USDC@0.625 at 19,281 gwei ($1.6k gas); $85k at 27,984 gwei ($2.3k gas on a $6.3k bonus).
- **Latency vs the market's latest oracle update** (126 events with a known stream): 67 in the same tx (bundler), 71 in the same block, 87 within 1 block, 102 within 5 blocks; the median is 0 blocks. Public-bot latency was mostly 0–3 blocks (≈ 0–3 s) after the relayer push. A long tail of 94–17,847 blocks consists of dust positions nobody wanted.
- **Where public bots won:** kHYPE/USDC ($506k repaid, $53k bonus — the 11-14 cascade, when more positions crossed than the bundler took in its tx), WHYPE/USDC ($32k), wstHYPE/USDC ($25k), and the beatUSD wrapper markets (an operator via `0x6587faa0…`).
- **All time:** 5,249 liquidations, $39.7M repaid. Last 365 days: $1.33M of bonus ($3.6k/day mean, **$3 median day**; the top 10 days are 61% of the year).

### T7. Daily liquidation bonus vs HYPE intraday drawdown (last 366 days)

| HYPE (open − low)/open | Days | Mean bonus / day | Median bonus / day |
|---|---:|---:|---:|
| 0-3% | 200 | $892 | $1 |
| 3-5% | 92 | $1.7k | $2 |
| 5-8% | 49 | $4.1k | $78 |
| 8-10% | 15 | $18.4k | $1.3k |
| 10-100% | 10 | $52.1k | $25.9k |

## 6. Swap-back feasibility

### T8. Swap-back routes (exact quotes, executor-compatible pools only, ≤ 3 hops; cost bp vs oracle / vs HyperCore mid)

| Collateral → loan | $10k | $50k | $100k | $250k | $500k | Path @ $100k |
|---|---|---|---|---|---|---|
| AVLT → USD₮0 | >2000 | >2000 | >2000 | >2000 | >2000 | projectx:USD₮0/AVLT:fee100 |
| WHYPE → USDC | 25 / 11 | 33 / 18 | 42 / 28 | 70 / 55 | 116 / 101 | projectx:WHYPE/USDC:fee500 |
| kHYPE → USDC | 25 | 33 | 43 | 73 | 122 | ramses:WHYPE/kHYPE:ts1 -> projectx:WHYPE/USDC:fee500 |
| WHYPE → USD₮0 | 25 / -1 | 33 / 7 | 42 / 16 | 71 / 44 | >2000 | projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 |
| kHYPE → WHYPE | 8 | 8 | 9 | 11 | 14 | ramses:WHYPE/kHYPE:ts1 |
| limUSD → USDC | none | none | none | none | none | no executor-compatible path |
| kHYPE → USD₮0 | 33 | 41 | 52 | 81 | >2000 | ramses:WHYPE/kHYPE:ts1 -> projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 |
| lstHYPE → WHYPE | none | none | none | none | none | no executor-compatible path |
| UBTC → USD₮0 | 29 / 63 | 48 / 82 | 72 / 106 | 142 / 176 | >2000 | projectx:WHYPE/UBTC:fee3000 -> projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 |
| UBTC → USDC | 30 / 75 | 49 / 94 | 72 / 117 | 142 / 187 | 257 / 301 | projectx:WHYPE/UBTC:fee3000 -> projectx:WHYPE/USDC:fee500 |
| wmasterUSD → beatUSD | none | none | none | none | none | no executor-compatible path |
| UBTC → USDe | >2000 | >2000 | >2000 | >2000 | >2000 | projectx:WHYPE/UBTC:fee3000 -> projectx:WHYPE/USD₮0:fee500 -> hyperswap:USDe/USD₮0:fee100 |
| hbUSDT → USR | none | none | none | none | none | no executor-compatible path |
| beHYPE → WHYPE | >2000 (partial) | >2000 (partial) | >2000 (partial) | >2000 (partial) | >2000 (partial) | projectx:WHYPE/beHYPE:fee100 |
| wstHYPE → USDC | -349 | >2000 (partial) | >2000 (partial) | >2000 (partial) | >2000 (partial) | nest:WHYPE/wstHYPE:alg -> projectx:WHYPE/USDC:fee500 |
| wstHYPE → WHYPE | 3 | >2000 (partial) | >2000 (partial) | >2000 (partial) | >2000 (partial) | nest:WHYPE/wstHYPE:alg |
| wWHYPE → beatUSD | none | none | none | none | none | no executor-compatible path |
| wbeHYPE → beatUSD | none | none | none | none | none | no executor-compatible path |
| WHYPE → USDe | >2000 | >2000 | >2000 | >2000 | >2000 | projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 -> hyperswap:USDe/USD₮0:fee100 |
| wUBTC → beatUSD | none | none | none | none | none | no executor-compatible path |
| wstHYPE → USD₮0 | 28 | >2000 (partial) | >2000 (partial) | >2000 (partial) | >2000 (partial) | nest:WHYPE/wstHYPE:alg -> projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 |
| UETH → USD₮0 | 73 / 64 | 148 / 139 | 243 / 234 | 549 / 541 | >2000 (partial) | projectx:WHYPE/UETH:fee3000 -> projectx:WHYPE/USDC:fee500 -> ramses:USDC/USD₮0:ts1 |
| wXAUt0 → beatUSD | none | none | none | none | none | no executor-compatible path |
| cmETH → UETH | none | none | none | none | none | no executor-compatible path |
| RLP → USR | none | none | none | none | none | no executor-compatible path |
| PT-kHYPE-13NOV2025 → WHYPE | none | none | none | none | none | no executor-compatible path |
| hbUSDT → USD₮0 | 570 | >2000 | >2000 | >2000 | >2000 | hyperswap:hbUSDT/USD₮0:fee3000 |
| hbHYPE → WHYPE | none | none | none | none | none | no executor-compatible path |

Costs are against the market oracle, which is what the liquidator is paid in. For WHYPE and UBTC the cost against the HyperCore mid is also shown. At the quote block the HYPE RedStone value sat 14.6 bp above mid, so the vs-oracle column for HYPE routes includes that staleness; right after a push the mid figure is the realistic one. UBTC trades ~45 bp under BTC, so its vs-mid figure overstates the cost.

**Usable now** (all executor-compatible: `uniswapV3SwapCallback` / `algebraSwapCallback` / `hyperswapV3SwapCallback` read from bytecode):

| Leg | Pools (address, TVL) |
|---|---|
| WHYPE → USDC | ProjectX 5 bp `0x6c9a33e3…` ($13.8M), ProjectX 30 bp `0x422e586c…` ($4.85M), Nest `0xbe512f58…` ($7.70M, dynamic ~29 bp), Kitten Alg `0x12df9913…` |
| kHYPE → WHYPE | Ramses ts1 `0x705d5dda…` ($183k, 0.1 bp), Nest 1 bp `0xa83d60b1…` ($4.22M), ProjectX 1 bp `0xbe352daf…` ($835k) |
| USDC → USD₮0 | Ramses ts1 `0x46abbdfc…` ($352k, 0.19 bp), Nest `0x613bc619…` ($325k, 0.2 bp), ProjectX 1 bp `0x94291bea…` ($114k) |
| WHYPE → USD₮0 | ProjectX 5 bp `0xbd19e19e…` ($450k), HyperSwap 5 bp `0x337b56d8…` ($379k) |
| UBTC → WHYPE / USDC | ProjectX 30 bp `0x0d6ecb91…` ($5.65M), Nest `0xcd238eaf…` ($2.92M), Nest UBTC/USDC `0x10e8c38b…` ($235k), ProjectX UBTC/USD₮0 `0xfd0cb41a…` ($130k) |

**Capacity per transaction:**
- WHYPE/kHYPE → USDC: $250k at about 55–73 bp and $500k at about 101–122 bp. That is still far inside a 741 bp bonus, but it is a chain of single pools, so very large positions need several transactions.
- Anything ending in **USD₮0** is capped by the USDC/USD₮0 leg: ≈ $250k per tx on Ramses ts1, after which it breaks (>2,000 bp at $500k). A sized keeper should route the last leg through Nest `0x613bc619…`, or use direct WHYPE/USD₮0 pools, above that.
- UBTC: 30 bp at $10k → 142 bp at $250k.

**Missing or flagged** (no exit through the executor today):

| Collateral | Market borrow | What exists | Needed |
|---|---:|---|---|
| **AVLT** | $19.5M (insolvent) | ProjectX USD₮0/AVLT 1 bp `0x7cc3439c…`, $160k TVL, essentially all AVLT; the quote returns nothing | issuer redemption (none on-chain found); not worth building |
| **limUSD** | $2.73M | no CL pool against any hub | issuer redemption / router step |
| **lstHYPE** | $812k | HyperSwap 30 bp `0x9143c958…`, $3k | none on DEX; needs an LST redemption adapter (`STEP_ROUTER_CALL`) |
| **beHYPE** | $186k | ProjectX 1 bp $7k; Curve beHYPE/WHYPE ≈ $13k (router, not whitelisted) | Curve router step or Hyperbeat withdraw adapter |
| **wstHYPE** | $364k across 6 markets | Nest `0x728c8e4e…` $34k (≤ $10k sizes) | Valantis STEX (stHYPE, ~$1M) through `STEP_ROUTER_CALL` + wstHYPE unwrap adapter |
| **USDe** (loan) | $307k | USDe/USD₮0 HyperSwap $13k, ProjectX $10k | a deeper USDe pool or Curve feUSD/USDe router step |
| hbHYPE, hbUSDT, cmETH, PT-kHYPE, wWHYPE/wbeHYPE/wUBTC/wXAUt0 (beatUSD wrappers), wmasterUSD | < $320k each | none / < $35k | not worth it |

## 7. Simulation — Path E end to end on real chain state

### T9. `executeMorphoLiquidation` simulated end to end (sealed runtime at the virtual executor, eth_call, block 52257535)

| Market | Borrower | Mode | Repay | Profit (InsufficientProfit revert) | Profit / repay | LIF bonus | Gas | Path |
|---|---|---|---:|---:|---:|---:|---:|---|
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 1% | $23.0k | $1.6k | 707 bp | 741 bp | 475,404 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 2% | $46.1k | $3.2k | 702 bp | 741 bp | 505,534 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 5% | $115.2k | $7.9k | 688 bp | 741 bp | 577,325 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 10% | $230.5k | $15.3k | 663 bp | 741 bp | 696,879 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 25% | $576.2k | $34.0k | 590 bp | 741 bp | 1,010,335 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | storage_hf0.98 50% | $1.15M | $53.8k | 467 bp | 741 bp | 1,605,284 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | oracle_stub_-27.4% 2% | $46.1k | $21.9k | 4743 bp | 741 bp | 504,378 | projectx:WHYPE/USDC |
| WHYPE/USDC@0.77 | `0xf517639a…` | oracle_stub_-27.4% 10% | $230.5k | $107.6k | 4668 bp | 741 bp | 743,665 | projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 1% | $22.1k | $1.6k | 707 bp | 741 bp | 717,133 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 2% | $44.1k | $3.1k | 702 bp | 741 bp | 746,302 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 5% | $110.4k | $7.6k | 686 bp | 741 bp | 1,224,664 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 10% | $220.7k | $14.6k | 662 bp | 741 bp | 994,242 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 25% | $551.8k | $32.3k | 585 bp | 741 bp | 1,557,196 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | storage_hf0.98 50% | $1.10M | $47.5k | 431 bp | 741 bp | 2,347,287 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | oracle_stub_-48.8% 2% | $44.1k | $48.0k | 10881 bp | 741 bp | 846,546 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.77 | `0x6a9edc73…` | oracle_stub_-48.8% 10% | $220.7k | $236.8k | 10729 bp | 741 bp | 1,364,308 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 1% | $13.3k | $1.6k | 1226 bp | 1268 bp | 717,148 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 2% | $26.5k | $3.2k | 1222 bp | 1268 bp | 717,152 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 5% | $66.4k | $8.0k | 1212 bp | 1268 bp | 771,220 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 10% | $132.7k | revert: execution reverted | – | 1268 bp | – | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 25% | $331.9k | $38.0k | 1147 bp | 1268 bp | 1,206,557 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | storage_hf0.98 50% | $663.7k | $70.1k | 1056 bp | 1268 bp | 1,820,331 | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | oracle_stub_-80.9% 2% | $26.5k | revert: execution reverted | – | 1268 bp | 10,515,526 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| kHYPE/USDC@0.625 | `0x65258a15…` | oracle_stub_-80.9% 10% | $132.7k | revert: execution reverted | – | 1268 bp | – | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 1% | $39.1k | $4.8k | 1228 bp | 1268 bp | 699,253 | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 2% | $78.1k | $9.5k | 1219 bp | 1268 bp | 747,041 | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 5% | $195.3k | $23.3k | 1191 bp | 1268 bp | 927,870 | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 10% | $390.6k | revert: execution reverted | – | 1268 bp | – | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 25% | $976.5k | revert: execution reverted | – | 1268 bp | – | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | storage_hf0.98 50% | $1.95M | revert: execution reverted | – | 1268 bp | – | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | oracle_stub_-22.6% 2% | $78.1k | $35.0k | 4482 bp | 1268 bp | 730,869 | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| WHYPE/USD₮0@0.625 | `0xf0050934…` | oracle_stub_-22.6% 10% | $390.6k | revert: execution reverted | – | 1268 bp | – | projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 1% | $18.3k | $787 | 430 bp | 438 bp | 530,710 | ramses:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 2% | $36.6k | $1.6k | 430 bp | 438 bp | 530,721 | ramses:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 5% | $91.4k | $3.9k | 429 bp | 438 bp | 669,490 | ramses:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 10% | $182.9k | $7.8k | 428 bp | 438 bp | 579,549 | nest:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 25% | $457.1k | $19.4k | 424 bp | 438 bp | 825,246 | nest:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | storage_hf0.98 50% | $914.3k | $36.6k | 400 bp | 438 bp | 1,030,379 | nest:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | oracle_stub_-0.5% 2% | $36.6k | $1.8k | 486 bp | 438 bp | 505,630 | ramses:WHYPE/kHYPE |
| kHYPE/WHYPE@0.86 | `0x9466140c…` | oracle_stub_-0.5% 10% | $182.9k | $8.9k | 484 bp | 438 bp | 554,457 | nest:WHYPE/kHYPE |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 1% | $13.7k | $1.7k | 1225 bp | 1268 bp | 896,106 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 2% | $27.4k | $3.3k | 1222 bp | 1268 bp | 926,335 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 5% | $68.5k | $8.3k | 1211 bp | 1268 bp | 949,227 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 10% | $137.1k | revert: execution reverted | – | 1268 bp | – | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 25% | $342.7k | revert: execution reverted | – | 1268 bp | – | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | storage_hf0.98 50% | $685.4k | revert: execution reverted | – | 1268 bp | – | nest:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | oracle_stub_-39.6% 2% | $27.4k | $23.5k | 8585 bp | 1268 bp | 886,207 | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |
| kHYPE/USD₮0@0.625 | `0x2b697212…` | oracle_stub_-39.6% 10% | $137.1k | revert: execution reverted | – | 1268 bp | – | ramses:WHYPE/kHYPE -> projectx:WHYPE/USDC -> ramses:USDC/USD₮0 |

How the simulation was set up:
- The executor is the **sealed runtime bytecode** at `0x…a9e7c0de`, placed there by `keeper_engine.virtualExecutorOverrides` with Morpho plus every pool on the candidate routes whitelisted. The operator and treasury are virtual addresses, `minProfit = MaxUint256`, and the revert `InsufficientProfit(actualProfit, …)` returns the exact profit.
- **storage mode**: the borrower's packed `(borrowShares, collateral)` slot in Morpho (slot 2 mapping, verified against `position()` before overriding) gets lowered collateral, putting HF at 0.98 at the **real** oracle price. The economics are therefore realistic: profit = LIF bonus − swap cost at today's depth.
- **oracle_stub mode**: the market oracle's code is replaced with a constant-price stub just below the position's trigger price, the way a real push makes a position liquidatable. This proves the oracle-triggered path, but the profit includes the full oracle-vs-pool gap and is not realistic.

What it showed:
- **Gas**: 0.48–0.75M for one or two hops at ≤ $230k, 0.9–1.2M for 3 hops, 1.0–2.35M for $0.5–1.1M. Everything under ~$1M fits the 3M small-block limit (the keeper caps at 2.9M); larger sizes need big blocks (30M) or several transactions.
- **"execution reverted" rows** are `transferFrom` failures. The chosen path ran out of depth (for example the Ramses USDC/USD₮0 leg at ≥ $390k, or the 100k-size kHYPE path at $150k), the swap delivered less than `repaidAssets`, and Morpho's pull failed. **The keeper has to treat this revert as "size too large on this path"** and bisect the size or try the next path. It cannot read it as unprofitable.

## 8. Keeper design (what to build)

**Scope.** This is a new Morpho scanner inside the keeper, `mev_bot/` (Lane B, sealed kit: building it needs owner consent per the kit rules). **The contract needs no changes**; Path E already does everything. The owner must whitelist the pools in §6 (`setWhitelistedBatch`) on the deployed executor.

1. **Indexing**
   - Bootstrap: CreateMarket + Borrow from genesis through hyperlend in 500k ranges (≈ 30 min), or start from `F_logs.jsonl`. Then read `position()` through Multicall3 for every (market, onBehalf) pair in the supported markets. Assert that Σ position debt = `totalBorrowAssets` per market and refuse to run on a mismatch.
   - Live: every block, `eth_getLogs` on Morpho with `topics[1] ∈ supported ids` for Borrow, Repay, SupplyCollateral, WithdrawCollateral and Liquidate. Re-read only the touched positions through Multicall3. Run a full reconcile every 10 min (≈ 20 multicalls for the 4.8k live positions).
   - **Never pin state on hypurrscan.** It ignores block tags on `eth_call`, so use it only for "latest". Never put a batch of more than one item on hyperlend: it rate-limits per item.
2. **HF computation** — the same math as `F_positions.mjs`:
   - interest accrued to `block.timestamp` with `IRM.borrowRateView(params, market)` and `wTaylorCompounded`;
   - `toAssetsUp(borrowShares, totalBorrowAssets + interest, totalBorrowShares)`;
   - `maxBorrow = collateral · oracle.price() / 1e36 · lltv / 1e18`, and the position is liquidatable iff `maxBorrow < borrowAssets`.
   - Keep, per position, its **trigger price** `p* = price · 1/HF` for each market-priced leg.
3. **Triggers** (in order of value):
   - **RedStone relayer pushes**: `ValueUpdate` (topic `0xf36866d9…`) from `0x24c89643…` for HYPE, kHYPE, stHYPE, kHYPE_FUNDAMENTAL/USD, UBTC and ETH. On each one, recompute the affected markets at the new value and fire within the same or the next block. This is the only window the bundler leaves open: cascades where more positions cross than it takes, positions it ignores, and markets it does not serve.
   - **Pre-arming from HyperCore**: stream HYPE/BTC/ETH mids over the HyperCore WebSocket. When the mid crosses `p*` by more than the ≈ 0.5% deviation threshold, a push is imminent, so pre-compute the size, route and calldata and pre-simulate at "latest".
   - **Interest-accrual watch** on FUNDAMENTAL markets (kHYPE/WHYPE@0.86 first): recompute every block with accrued interest, and alert when the market's utilization goes above 95%.
   - Chainlink HYPE/USD (`AnswerUpdated` on `0xc9b4b6e0…`) for WHYPE/USDC@0.86.
4. **Sizing**
   - **Single position**: start from the best size on the cost curve, i.e. maximise `s·(LIF − 1) − s·LIF·cost(s·LIF)`. Pass `seizedAssets` for partial liquidations (it fixes the swap input exactly); use `repaidShares = borrowShares` for a full close (no dust).
   - **Simulation loop**: simulate with `minProfit = Max`. On `InsufficientProfit(p)`, send with `minProfit = max(p·0.8, 1.2·gas)`. On a `transferFrom` revert, halve the size or switch to the next of the top-3 paths.
   - **Caps**: 2.9M gas, ≈ $250k per tx on USD₮0 routes, ≈ $500k–1M on USDC routes. Repeat in later blocks while the position stays liquidatable, since pools refill from HyperCore arbitrage within seconds.
5. **Priority fee**
   - The keeper's current hard gate (`APEX_MAX_GAS_GWEI`, maxFee capped at it) **cannot win contested liquidations**: public winners paid 5,000–36,500 gwei in cascades.
   - A Morpho mode needs a separate rule, for example bidding up to 25–35% of simulated profit as the priority fee, capped per tx in USD. **This is an owner decision.**
   - Uncontested ones cleared at ≤ 30 gwei.
6. **Markets to support first** (≈ $33M of borrows; all exits ≤ 75 bp at $100k against bonuses ≥ 438 bp):
   1. WHYPE/USDC@0.77 `0xd7d38220…`
   2. kHYPE/USDC@0.77 `0x96c47d37…`
   3. kHYPE/USDC@0.625 `0xe7aa0468…`
   4. WHYPE/USD₮0@0.625 `0xace279b5…`
   5. kHYPE/USD₮0@0.625 `0x78f6b57d…`
   6. kHYPE/WHYPE@0.86 `0x64e7db7f…` (interest trigger)
   7. WHYPE/USDC@0.625, kHYPE/USD₮0@0.77, WHYPE/USDC@0.86, WHYPE/USD₮0@0.77
   8. UBTC/USDC@0.77 and UBTC/USD₮0@0.77 (30–72 bp exits)

   **Skip**: AVLT, USR, limUSD, lstHYPE, beHYPE, USDe, wstHYPE (except ≤ $10k) and the beatUSD wrappers.
7. **Pools to whitelist** (all callback-verified): `0x6c9a33e3…`, `0x422e586c…`, `0xbe512f58…`, `0x705d5dda…`, `0xa83d60b1…`, `0xbe352daf…`, `0x46abbdfc…`, `0x613bc619…`, `0x94291bea…`, `0xbd19e19e…`, `0x337b56d8…`, `0x0d6ecb91…`, `0xcd238eaf…`, `0x10e8c38b…`, `0xfd0cb41a…`, plus the Morpho singleton (full addresses in `F_pools.json`).
8. **Expected $/day**

   Shares used:
   - **Public share**: the 30-day data gives 18% of repaid (20% of bonus); I used 20%, and 30% in cascades.
   - **APEX capture**: 25–50% of the public flow, once latency and priority bidding are tuned.
   - **Net**: ≈ 0.8 of the bonus after swap cost (≈ 5% at ≤ $100k) and gas auctions (≈ 12%).

   | Regime | Market-wide bonus | APEX estimate |
   |---|---:|---:|
   | Normal day (HYPE intraday drop < 5%; 292/366 days) | mean ≈ $1.15k, median ≈ $1–2 | **≈ $45–90/day mean, $0 median** |
   | 5–8% drop day (49/366) | mean $4.1k | ≈ $150–350 |
   | 10%+ HYPE drawdown day, historical (10/366) | mean $52k, median $26k | **≈ $2–6k that day** |
   | 10% drop from today's book | $255 gross (book flushed) | ≈ $0 |
   | 20% drop from today's book | $185k gross, $130–207k after swap | ≈ $5–30k one-off |
   | Interest-trigger loop (kHYPE/WHYPE 1.0004) | $80k gross if it fully crosses (4.38% × $1.83M) | the event may never come; no bundler, since no oracle push is involved |

## 9. Risks

- **OEV monopoly.** An authorised RedStone updater bundles push + liquidate atomically (80% of the bonus in 30 days). If it widens coverage, the public share goes toward zero. A RedStone OEV or updater arrangement is outside this kit; it would be a business conversation with RedStone, owner-level.
- **Priority-gas auctions.** Contested liquidations cost 12% to more than 35% of the bonus in gas. Reverts after losing a race still burn gas; the breaker counts them.
- **Block gas.** Small blocks are 3M gas, and a $1M+ liquidation needs 1.6–2.4M gas or a big block (30M, ~1 per minute). Cascades see many bots competing for 1–5 liquidations per small block.
- **Route depth and failure semantics.** A shallow path makes Morpho's `transferFrom` revert instead of returning `InsufficientProfit`; always simulate first and bisect.
  - The USD₮0 leg caps sizes around $250k.
  - In a crash, the pool price moves before the oracle (the oracle lags by up to the 0.5% threshold). The seized collateral is then worth less than the oracle says, by up to ~50 bp, on top of the swap cost.
- **Fundamental-oracle markets.** On a kHYPE/WHYPE liquidation the kit receives kHYPE at NAV, but kHYPE trades 7–14 bp below NAV today. In an LST depeg the swap-back loses and the trade turns unprofitable exactly when such loans become stressed.
- **Insolvent and frozen markets** (AVLT, USR): never send there. `liquidate` either underflows (AVLT dust collateral; a simulated panic `0x11` confirmed it) or reverts on the oracle.
- **Data hygiene.** hypurrscan's tag-ignoring `eth_call`, per-item rate limits on hyperlend, and dust positions (HF ≈ 0 with debt under $1) all have to be handled. Interest accrual must be included in HF: AVLT's accrued +31% shows how far stored totals can lag.
- **Kit rules.** `mev_bot/` and `contracts/` are sealed. The scanner, the new gas policy and the whitelist are Lane B changes that need the owner's yes. Nothing here was changed.

## 10. Files (`research_data/`)

`F_lib.mjs` (paced RPC, Multicall3, Morpho math) · `F_probe.mjs` → `F_probe.out.json` · `F_index.mjs` → `F_logs.jsonl` (112 MB, 200,777 logs), `F_index.ckpt.json` · `F_verify_index.mjs` · `F_markets.mjs` → `F_markets.json` · `F_positions.mjs` → `F_positions.json` · `F_oracles.mjs` → `F_oracles.json`, `F_oracle_updates.jsonl` · `F_redstone_updaters.mjs`, `F_redstone_permission{,2,3}.mjs` → `F_redstone_*.json` · `F_oev_check.mjs` → `F_oev_check.json` · `F_history.mjs` → `F_history.json` · `F_pools.mjs` → `F_pools.json` · `F_routes.mjs` → `F_routes.json` · `F_simulate.mjs` → `F_simulate.json` · `F_hype_candles.mjs` → `F_hype_candles.json` · `F_analyze.mjs` → `F_analysis.json`, `F_hype_grid.json` · `F_ev.mjs` → `F_ev.json` · `F_misc.mjs` → `F_misc.json` · `F_report_tables.mjs` → `F_report_tables.md` · `F_report_template.md` + `F_build_report.mjs` (build this report).
