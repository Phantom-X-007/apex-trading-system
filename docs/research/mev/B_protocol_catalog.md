# HyperEVM Protocol & MEV Route Catalog (Chain ID 999)

*Verification snapshot:* Block `52,252,982`–`52,253,xxx` (UTC `2026-11-26 00:36–01:15`, read-only JSON-RPC via `rpc.hypurrscan.io`, `rpc.hyperlend.finance`, `rpc.hyperliquid.xyz/evm`; HyperCore REST `api.hyperliquid.xyz/info`).  
*Reference spot mids at snapshot (HyperCore `allMids`):* `HYPE = $61.9915`, `BTC = $60,814.50`, `ETH = $1,703.25`, `SOL = $71.0345`.  
*Executor contract audited:* `contracts/ApexAtomicFlashExecutor.sol` (Paths A–E: Morpho `flashLoan`, Aave `flashLoanSimple`, Aave `liquidationCall`, UniV3/Algebra exact-output `swap` flash-swap, Morpho `liquidate` with `onMorphoLiquidate`; steps: `STEP_V3_POOL`, `STEP_ALGEBRA_POOL`, `STEP_ROUTER_CALL`; callbacks implemented: `onMorphoFlashLoan`, `executeOperation`, `onMorphoLiquidate`, `uniswapV3SwapCallback`, `algebraSwapCallback`, `pancakeV3SwapCallback`, `hyperswapV3SwapCallback`).  
*Raw JSON snapshots:* `research_data/B_sec1_flash_and_aave.json`, `research_data/B_sec1_2_complete.json`, `research_data/B_sec2_lending_and_oracles.json`, `research_data/B_hypercore_meta.json`, `research_data/B_dexscreener_pools.json`.

> **Errata (Claude, 2026-11-26, after tracks C and F):**
> - The `AVLT / USDT0` Morpho market ($25.6M borrowed) is **insolvent**, not an opportunity: $25.6M of debt against $0.71M of collateral, at 800% APR and 100% utilization (F §3).
> - The liquidation $/day estimates here ($300–2,200+/day) are superseded by F's measured book and history: about $45–90/day on average, $0 on most days, and $5–30k once on a 20% HYPE drop.
> - The "+7.7 to +8.6 bp net live" edges were single snapshots. Over 24 h, census C measured the whole HyperEVM atomic-arb market at about $0.8k/day net across all bots.

---

## 1. Flash-Loan Liquidity Sources Beyond Morpho and HyperLend

### 1.1 Summary of All Verified Flash-Loan Sources on HyperEVM

| Source | Contract Address (Verified `eth_getCode`) | Code Bytes | Flash Interface & Callback | Fee | Current Executor Support | Total Available Liquidity (USD est.) |
|---|---|---:|---|---|---|---|
| **Morpho Blue** (singleton) | `0x68e37dE8d93d3496ae143F2E900490f6280C57cD` | 15,582 | `flashLoan(address,uint256,bytes)` → `onMorphoFlashLoan` | **0 bp** | **Native (Path A)** | **~$99.7M** across major assets |
| **HyperLend Pooled** (Aave v3.6 fork) | `0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b` | 1,853 (proxy) | `flashLoanSimple(...)` → `executeOperation` | **4 bp** (`FLASHLOAN_PREMIUM_TOTAL = 4`, 100% to protocol) | **Native (Path B/C)** | **$232.68M** across 18 reserves |
| **HypurrFi Pooled** (Aave v3 fork) | `0xceCcE0EB9DD2Ef7996e01e25DD70e461F918A14b` | 2,400 (proxy) | `flashLoanSimple(...)` → `executeOperation` | **5 bp** (`FLASHLOAN_PREMIUM_TOTAL = 5`, 100% to protocol) | **Native (Path B/C)** (needs whitelist) | **$3.75M** across 15 reserves (mostly frozen/migrating) |
| **HypurrFi Markets (Euler V2 / EVK)** | Factory `0xcF5552580fD364cdBBFcB5Ae345f75674c59273A` (60 vaults; impl `0x05de079A...`) | 5,631 / 23,147 | `flashLoan(uint256,bytes)` (`0x5296a431`) → `onFlashLoan(bytes)` (Euler native; **not** ERC-3156 `maxFlashLoan`) | **0 bp** (EVK standard; verified `flashFee` not ERC-3156; docs: `docs.hypurr.fi` / `docs.euler.finance`) | **Not in v2** (needs `onFlashLoan(bytes)` callback) | **~$0.82M** cash across 60 vaults |
| **Canonical Euler V2** | `0x29a56a1b8214D9Cf7c5561811750D5cBDb45CC8e` / EVC `0x0C9a3dd6...` | **0 bytes** | Not deployed / wound down on HyperEVM | N/A | N/A | **$0** |
| **Balancer V3 Vault** | `0xbA1333333333a1BA1108E8412f11850A5C319bA9` | 24,538 | `unlock(bytes)` transient accounting (`sendTo` / `settle`) | **0 bp** (Balancer V3 transient flash accounting, `docs.balancer.fi`) | **Not in v2** (needs `unlock` callback) | **~$8.1k** (nearly empty: `116.77 WHYPE`, `813 USDXL`, dust) |
| **UniV3 / Algebra Pools — Exact-Output Flash Swap** | Per-pool (ProjectX, HyperSwap V3, Nest, KittenSwap Algebra, Ramses V3, etc.) | varies | `swap(this, zeroForOne, -amountOut, limit, data)` → `*SwapCallback` | **Pool swap fee** (0.2 bp – 30 bp) — **paid as the first swap leg** (no extra fee!) | **Native (Path D)** for UniV3, HyperSwapV3, Algebra, PancakeV3 callbacks | **~$45M+** across top pools (per-pool cap) |
| **UniV3 / Algebra Pools — `flash()`** | Per-pool (`0x490e6cbc` present on all 13 verified CL pools) | varies | `flash(this, amt0, amt1, data)` → `uniswapV3FlashCallback` / `algebraFlashCallback` / `hyperswapV3FlashCallback` | **Pool swap fee** (`1 bp` on kHYPE/WHYPE, `0.2 bp` on USDC/USDT0, `5 bp` on USDC/WHYPE) | **Not in v2** (no `*FlashCallback` implemented) | Per-pool token balances (table below) |

*Protocol documentation citations:*
- Morpho Blue flash loans (0 fee, singleton balance): https://docs.morpho.org/morpho/concepts/flash-loans
- HyperLend Aave v3.6 contracts & 0.04% flash fee: https://docs.hyperlend.finance
- HypurrFi Pooled (Aave v3) & HypurrFi Markets (Euler V2 EVK): https://docs.hypurr.fi
- Euler V2 EVK zero-fee `flashLoan(uint256,bytes)`: https://docs.euler.finance/creator-tools/security/evk-whitepaper
- Balancer V3 transient accounting `unlock()`: https://docs.balancer.fi/concepts/vault/flash-loans.html

### 1.2 Per-Asset Available Flash-Loan Liquidity (Live On-Chain Balances, Block `52,252,982`)

#### Lending Protocol Flash Pools (Morpho Blue, HyperLend Pooled, HypurrFi Pooled, HypurrFi EVK)

| Asset | Address | Dec | Morpho Blue (0 bp) | HyperLend Pooled (4 bp) | HypurrFi Pooled (5 bp) | HypurrFi EVK (0 bp) | Balancer V3 (0 bp) | Combined Flashable (USD est.) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **kHYPE** | `0xfD739d4e423301CE9385c1fb8850539D657C296D` | 18 | **952,376.56** ($60.68M) | **2,549,533.09** ($162.44M) | 27,245.56 ($1.74M) | 356.19 ($22.7k) | 0.01 | **$224.88M** |
| **WHYPE** | `0x5555555555555555555555555555555555555555` | 18 | **459,239.17** ($28.47M) | **429,551.89** ($26.60M) | 11,159.04 ($0.69M) | 5,690.91 ($0.35M) | 116.77 ($7.2k) | **$56.12M** |
| **wstHYPE** | `0x94e8396e0869c9F2200760aF0621aFd240E1CF38` | 18 | 11,924.10 ($0.77M) | **480,400.32** ($30.88M) | 10,477.68 ($0.67M) | 1,285.15 ($82.6k) | 0.01 | **$32.40M** |
| **USDC** (Circle) | `0xb88339CB7199b77E23DB6E890353E22632Ba630f` | 6 | **4,597,341.68** ($4.60M) | **4,820,650.31** ($4.82M) | 49,322.00 ($49.3k) | 43,108.27 ($43.1k) | 1.67 | **$9.51M** |
| **UBTC** | `0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463` | 8 | **45.6233** ($2.77M) | **54.8896** ($3.33M) | 0.5517 ($33.5k) | 0.48 ($29.2k) | 0 | **$6.16M** |
| **USDT0** | `0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb` | 6 | **1,745,994.73** ($1.75M) | 858,702.97 ($0.86M) | 195,701.00 ($0.20M) | 19.31 | 5.96 | **$2.80M** |
| **beHYPE** | `0xd8FC8F0b03eBA61F64D08B0bef69d80916E5DdA9` | 18 | 3,754.16 ($0.24M) | **34,697.59** ($2.20M) | 408.80 ($26.0k) | 1.92 | 0 | **$2.47M** |
| **UETH** | `0xBe6727B535545C67d5cAa73dEa54865B92CF7907` | 18 | 37.3263 ($63.6k) | **719.4984** ($1.22M) | 44.4619 ($75.7k) | 11.26 ($19.2k) | 0 | **$1.38M** |
| **stHYPE** | `0xfFaa4a3D97fE9107Cef8a3F48c069F577Ff76cC1` | 18 | **12,376.78** ($0.77M) | not listed | not listed | 0 | 0.01 | **$0.77M** |
| **USOL** | `0x068f321Fa8Fb9f0D135f290Ef6a3e2813e1c8A29` | 9 | 0 | 2,287.55 ($162.6k) | 231.51 ($16.4k) | 0 | 0 | **$0.18M** |
| **USDHL** | `0xb50A96253aBDF803D85efcDce07Ad8becBc52BD5` | 6 | **121,912.12** ($121.9k) | 6,066.77 ($6.1k) | 9,338.06 ($9.3k) | 0 | 0.14 | **$0.14M** |
| **USDe** | `0x5d3a1Ff2b6BAb83b63cd9AD0787074081a52ef34` | 18 | 41,450.38 ($41.5k) | 58,456.70 ($58.5k) | 24,795.04 ($24.8k) | 0 | 1.38 | **$0.12M** |
| **USDH** | `0x111111a1a0667d36bd57c0a9f569b98057111111` | 6 | 21,454.13 ($21.5k) | 206.21 | 7,641.50 ($7.6k) | 550.35 | 1.58 | **$29.8k** |
| **feUSD** | `0x02c6a2fA58cC01A18B8D9E00eA48d65E4dF26c70` | 18 | 0 | not listed | 3,528.16 ($3.5k) | 0 | 0.15 | **$3.5k** |
| **USDXL** | `0xca79db4B49f608eF54a5CB813FbEd3a6387bC645` | 18 | 0 | not listed | 0 (`flashEnabled=false`) | 660.90 | 813.21 | **$1.5k** |
| **sUSDe** | `0x211Cc4DD073734dA055fbF44a2b4667d5E5fE5d2` | 18 | 446.98 ($563) | 371.38 ($468) | 53.85 ($68) | 0 | 0 | **$1.1k** |

*Note on HyperLend `PT-kHYPE` reserves:* HyperLend also holds `1,461.47 PT-kHYPE-13NOV2025` ($90.6k) and `38.24 PT-kHYPE-19MAR2026` ($2.4k) with `flashEnabled=true` (both expired/matured). HypurrFi EVK also holds `5,045.39 xHYPE` (~$313k) in `exHYPE-1` (`0x05A9b35B8426aFf614aB563BBf9AB3905705432c`).

#### Top Concentrated-Liquidity DEX Pools — `flash()` and Exact-Output Flash-Swap Liquidity (Verified On Chain)

| Pool | Address | `flash()` (`0x490e6cbc`) | Flash Callback (bytecode) | Fee (bp) | Token0 Balance | Token1 Balance |
|---|---|:-:|---|---:|---:|---:|
| **ProjectX USDC/WHYPE** | `0x6c9a33e3b592c0d65b3ba59355d5be0d38259285` | Yes | `uniswapV3FlashCallback` | 5.0 | 172,047.84 WHYPE ($10.67M) | 3,173,795.48 USDC ($3.17M) |
| **Nest USDC/WHYPE** | `0xbe512f5881b85c48d9c17bc5bb2be047d156d696` | Yes | `algebraFlashCallback` | 29.05 (dyn) | 83,968.89 WHYPE ($5.21M) | 2,576,494.02 USDC ($2.58M) |
| **ProjectX UBTC/WHYPE** | `0x0d6ecb912b6ee160e95bc198b618acc1bcb92525` | Yes | `uniswapV3FlashCallback` | 30.0 | 44,305.74 WHYPE ($2.75M) | 47.87 UBTC ($2.91M) |
| **ProjectX USDC/WHYPE 30bp** | `0x422e586c906eb241f784b4f5a633c2c7e59a2f54` | Yes | `uniswapV3FlashCallback` | 30.0 | 60,457.35 WHYPE ($3.75M) | 1,068,210.25 USDC ($1.07M) |
| **Nest kHYPE/WHYPE** | `0xa83d60b1a9ca6dd1d0d2d9275c700114f2f3a8d6` | Yes | `algebraFlashCallback` | **1.0** | 47,018.49 WHYPE ($2.91M) | 21,758.86 kHYPE ($1.39M) |
| **Nest UBTC/WHYPE** | `0xcd238eafadb112515910f8d09d94a90ac8c180fe` | Yes | `algebraFlashCallback` | 29.75 (dyn) | 24,725.82 WHYPE ($1.53M) | 22.32 UBTC ($1.36M) |
| **HyperSwapV3 UBTC/WHYPE** | `0x3a36b04bcc1d5e2e303981ef643d2668e00b43e7` | Yes | `hyperswapV3FlashCallback` | 30.0 | 9,591.41 WHYPE ($0.59M) | 9.90 UBTC ($0.60M) |
| **KittenSwap Algebra USDC/WHYPE** | `0x65818645f86f5019680ad79ba7606943d672a5e9` | Yes | `algebraFlashCallback` | 20.51 (dyn) | 8,748.80 WHYPE ($0.54M) | 475,447.45 USDC ($0.48M) |
| **ProjectX UETH/WHYPE** | `0xaf80230eb13222db743c21762f65a046bb5f5437` | Yes | `uniswapV3FlashCallback` | 30.0 | 5,791.72 WHYPE ($0.36M) | 336.36 UETH ($0.57M) |
| **ProjectX kHYPE/WHYPE** | `0xbe352daf66af94ccf2012a154a67daef95facb91` | Yes | `uniswapV3FlashCallback` | **1.0** | 12,139.30 WHYPE ($0.75M) | 1,342.97 kHYPE ($85.6k) |
| **RamsesV3 UBTC/UETH** | `0x21092837c89a1858aa7e6631fcf77a5f12c10218` | Yes | custom (checked Sec 5) | 7.0 | 4.49 UBTC ($273k) | 131.65 UETH ($224k) |
| **RamsesV3 USDC/USDT0** | `0x46abbdfc675ffa9ddf032c64fee363745204e63e` | Yes | custom (checked Sec 5) | **0.2** | 97,233.99 USDC | 255,164.55 USDT0 |
| **Nest USDC/USDT0** | `0x613bc619741354a6171692b04228c9640373e54b` | Yes | `algebraFlashCallback` | **0.2** | 118,405.14 USDC | 206,971.70 USDT0 |
| **Valantis STEX stHYPE/WHYPE** | `0x5365b6EF09253C7aBc0A9286eC578A9f4B413B7D` | **No** | none | dynamic | 10,019.24 stHYPE ($0.62M) | 5,407.62 WHYPE ($0.34M) |

**Key Takeaway for Section 1:**
- **Morpho Blue (`0x68e37d...`) at 0 bp** already covers almost every arbitrage/liquidation capital need up to **$60.7M kHYPE**, **$28.5M WHYPE**, **$4.6M USDC**, **$2.8M UBTC**, **$1.75M USDT0**, and **$0.77M stHYPE/wstHYPE each** — completely free and already supported by `ApexAtomicFlashExecutor` Path A.
- **HyperLend Pooled (`0x00A89d...`) at 4 bp** is essential fallback liquidity for **wstHYPE ($30.9M vs $0.77M on Morpho)**, **beHYPE ($2.20M vs $0.24M on Morpho)**, **UETH ($1.22M vs $64k on Morpho)**, **USOL ($163k vs $0 on Morpho)**, and whale liquidations exceeding Morpho's USDC ($4.6M) or WHYPE ($28.5M) idle balances.
- **HypurrFi Pooled (5 bp)**, **HypurrFi Euler V2 EVK (0 bp, ~$0.82M cash)**, and **Balancer V3 (0 bp, ~$8k)** add negligible flash capacity compared to Morpho + HyperLend, except HypurrFi EVK's `xHYPE` vault if ever needed.
- **Ultra-cheap pool `flash()` (`0.2 bp` on Ramses/Nest USDC/USDT0; `1 bp` on ProjectX/Nest kHYPE/WHYPE)** is cheaper than HyperLend (4 bp) but strictly worse than Morpho Blue (0 bp) — and `ApexAtomicFlashExecutor` v2 already uses zero-extra-fee **Path D** (`executeV3FlashArb` exact-output flash-swap) whenever the flash source is also the first swap leg.

---

## 2. Lending Protocols and Liquidations (> $5M TVL + HypurrFi)

### 2.1 Landscape Summary (On-Chain Verified + DeFiLlama Check)

Only **three** HyperEVM smart-contract lending/CDP systems exceed $5M TVL (**HyperLend Pooled**, **Morpho Blue** [curated by Felix, Gauntlet, MEV Capital, Hyperbeat], and **Felix CDP**), plus **HypurrFi** (legacy Aave v3 Pooled + Euler V2 EVK Markets, combined ~$6.6M supply).  
*Important exclusion:* **Hyperliquid Earn / Portfolio Margin** ($1.46B TVL on DeFiLlama, https://hyperliquid.gitbook.io/hyperliquid-docs) operates natively on **HyperCore** (L1 order-book & backstop liquidations), **not** on HyperEVM; an EVM contract cannot liquidate HyperCore accounts.

| Protocol | Core Contract(s) (Verified) | Architecture | Verified Total Supply | Verified Total Borrows | Liquidation Bonus / LIF | Close Factor | Oracle Type & Update Cadence | Executor v2 Support |
|---|---|---|---:|---:|---|---|---|---|
| **HyperLend Pooled** | Pool `0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b`, Oracle `0xC9Fb4fbE842d57EAc1dF3e641a281827493A630e` | Aave v3.6 fork | **$365.14M** | **$132.46M** | **8%–20% standard** (10% WHYPE/kHYPE/beHYPE, 15% UETH/wstHYPE, 20% UBTC/USOL, 8% stables); **5% in eMode**; **10% protocol fee** on bonus (liquidator nets 90%) | 50% if `0.95 <= HF < 1.0` & debt > $2k; **100%** if `HF < 0.95` or debt < $2k | **RedStone push** (HYPE/BTC/ETH ~230–495s observed; USDT 5.6h); LSTs use **composite** `prim:redstone/fundam-sec:chainlink/fundam-emerg:redstone/market` | **Native (Path C)** |
| **Morpho Blue** (Felix, Gauntlet, MEV Capital, Hyperbeat vaults) | Singleton `0x68e37dE8d93d3496ae143F2E900490f6280C57cD` (100 markets) | Immutable isolated markets | **$70.10M** | **$63.02M** | Dynamic LIF: `min(1.15, 1/(1 - 0.3*(1 - LLTV)))` → **2.62%** (91.5% LLTV), **4.38%** (86%), **7.41%** (77%), **12.68%** (62.5%); **0% protocol cut** | **100%** (any `HF < 1.0`, partial or full seizedAssets/repaidShares) | Per-market `MorphoChainlinkOracleV2`: mostly **RedStone push** (`HYPE`, `kHYPE`, `kHYPE_FUNDAMENTAL`, `UBTC`, `AVLT_FUNDAMENTAL`, ~226–935s observed); `limUSD/USDC` uses **Pyth-backed** adapter (`age=86s`) | **Native (Path E, zero flash loan)** |
| **Felix CDP (`feUSD`)** | `CollateralRegistry` `0x9de1e57049c475736289cb006212f3e1dce4711b` (4 branches) | Liquity v2 fork (user-set interest rates) | **~$18.5M** collateral | **$7.73M** `feUSD` debt | **SP absorbs first** (5% penalty goes to Stability Pool depositors; caller gets gas comp + 0.5% coll); redistribution 10% if SP empty. **80.6% ($6.23M) of debt is backed by SP** | **100%** of Trove when `ICR < MCR` (WHYPE `MCR=135%`, `CCR=170%`, `SCR=120%`) | On-chain `PriceFeed` (`0x12a1868b...` for WHYPE: `lastGoodPrice=$61.02`, live `fetchPrice()=$62.03`); Liquity v2 dual-oracle push/fallback | **Needs `STEP_ROUTER_CALL`** (liquidation needs zero capital; redemption needs Morpho flash → `redeemCollateral` → swap) |
| **HypurrFi Pooled** | Pool `0xceCcE0EB9DD2Ef7996e01e25DD70e461F918A14b`, Oracle `0x9BE2ac1ff80950DCeb816842834930887249d9A8` | Aave v3 fork (mostly frozen, migrating to EVK) | **$5.75M** | **$2.05M** | **8%–12% standard** (12% WHYPE/UBTC/UETH/USOL, 8% kHYPE/wstHYPE/stables); **3% eMode**; **50% protocol fee** on bonus (`liqProtocolFeeBps=5000` → liquidator nets only **4%–6%**) | Standard Aave v3 (50% / 100% < 0.95 HF) | **Pyth-backed Chainlink port** (`0x1d0E4EA6...` `"powered by pyth network feeds"`): **CRITICALLY STALE** at snapshot (`age = 194,419s` = 54h! WHYPE priced `$65.26` vs `$61.75` live, USOL `$104.33` vs `$71.03`!) | **Native (Path C)** (whitelist pool; pull Pyth VAA first if permissionless) |
| **HypurrFi Markets (Euler V2 EVK)** | Factory `0xcF5552580fD364cdBBFcB5Ae345f75674c59273A`, EVC `0xceAA7cdCD7dDBee8601127a9Abb17A974d613db4` | Modular isolated vaults (60 vaults) | **~$1.0M** | **~$0.18M** (`124k USDC`, `40k USDT0`, `203 WHYPE`) | Reverse Dutch auction up to **`maxLiquidationDiscount = 15%`** (verified on chain across vaults) | **100%** (via `violator` liability transfer + collateral seizure) | Per-vault `EulerRouter` (RedStone/Pyth/fundamental adapters) | **Not in v2** (needs EVC batch / `liquidate(violator, collateral, repayAssets, minYieldBalance)`) |

### 2.2 Per-Protocol Deep Dive & Liquidation Mechanics

#### A. HyperLend Pooled (`0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b`)
- **Docs:** https://docs.hyperlend.finance (Aave v3.6 friendly fork; `PoolAddressesProvider`: `0x72c98246a98bFe64022a3190e7710E157497170C`; `ProtocolDataProvider`: `0x4f4d4cA1e0a8A21FE0B460613bEbe917f2eb4326`; `Oracle`: `0xC9Fb4fbE842d57EAc1dF3e641a281827493A630e`).
- **Top Borrowed Reserves (Verified On Chain, Total Borrows = $132.46M):**
  - `WHYPE`: **$78.06M borrowed** (`1,260,391 WHYPE`), Supply $104.66M, LTV 65%, LT 81.47%, LB **10%** (net 9.0%). Note: heavily used in `kHYPE`/`wstHYPE` looped eMode borrows!
  - `USDC`: **$42.44M borrowed**, Supply $47.26M, LTV 62%, LT 71.4%, LB **8%** (net 7.2%).
  - `UETH`: **$4.63M borrowed**, LTV 65%, LT 75.5%, LB **15%** (net 13.5%).
  - `UBTC`: **$3.05M borrowed**, LTV 59%, LT 65.5%, LB **20%** (net 18.0%).
  - `USDT0`: **$2.66M borrowed**, LTV 62%, LT 71.4%, LB **8%** (net 7.2%).
  - `wstHYPE` ($0.87M borrowed, LB 15%), `USOL` ($0.37M borrowed, LB 20%), `USDe` ($0.21M borrowed), `kHYPE` ($0.11M borrowed, LB 10%), `beHYPE` ($69k borrowed, LB 10%).
- **Verified eMode Categories (`getEModeCategoryData`):**
  - `eMode[1] "HYPE correlated"`: LTV 82.7%, LT 90.0%, **LB 5.0%** (net 4.5% after 10% protocol cut).
  - `eMode[5] "kHYPE / HYPE"`: LTV 87.13%, LT 90.0%, **LB 5.0%** (net 4.5%).
  - `eMode[2/4/6] "PT-kHYPE-* / HYPE"`: LTV 80%, LT 86%, LB 5.0%. `eMode[3] "PT-sUSDe / stablecoins"`: LTV 75%, LT 84%, LB 5.0%.
- **Oracle Update Model:** Verified via `latestRoundData()` and `description()` on `getSourceOfAsset()`: RedStone push feeds (deviation/heartbeat updates; observed ages 230s on BTC/ETH, 495s on HYPE/kHYPE/wstHYPE, 20,270s on USDT0). Note: RedStone OEV push feeds mean a liquidator races immediately after the oracle push tx (same block or next small block ~1s).
- **How a Third Party Liquidates:** Call `ApexAtomicFlashExecutor.executeAaveLiquidation(...)` (Path C) funded by a **0 bp Morpho Blue flash loan** (`FLASH_MORPHO`), invoking `pool.liquidationCall(collateralAsset, debtAsset, borrower, debtToCover, false)` and swapping seized collateral back to `debtAsset` across whitelisted V3/Algebra pools.
- **Events to Index (on Pool `0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b` & Oracle Feeds):**
  - `Borrow(address indexed reserve, address user, address indexed onBehalfOf, uint256 amount, uint8 interestRateMode, uint256 borrowRate, uint16 indexed referralCode)` — topic0 `0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0`
  - `Supply(address indexed reserve, address user, address indexed onBehalfOf, uint256 amount, uint16 indexed referralCode)` — topic0 `0x2b627736bca15cd5381dcf80b0bf11fd197d01a037c52b927a881a10fb73ba61`
  - `Repay(address indexed reserve, address indexed user, address indexed repayer, uint256 amount, bool useATokens)` — topic0 `0xa534c8dbe71f871f9f3530e97a74601fea17b426cae02e1c5aee42c96c784051`
  - `Withdraw(...)` (`0x3115d1449a7b732c986cba18244e897a450f61e1bb8d589cd2e69e6c8924f9f7`), `UserEModeSet(address indexed user, uint8 categoryId)` (`0xd728da875fc88944cbf17638bcbe4af0e1bf63aac91041e87d817097eb666801`), `LiquidationCall(...)` (`0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286`), plus `AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)` (`0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f`) on each RedStone feed!

#### B. Morpho Blue (`0x68e37dE8d93d3496ae143F2E900490f6280C57cD`)
- **Docs:** https://docs.morpho.org/morpho/concepts/liquidation; Felix Vanilla Markets docs: https://usefelix.gitbook.io.
- **Top Curated Vaults (API verified):** Felix USDC (`0x8A862fD6...`, $2.49M), Felix USDC Frontier (`0x808F72b6...`, $2.34M), Felix USDT0 (`0xFc512637...`, $1.69M), Felix HYPE (`0x2900ABd7...`, $1.51M), Gauntlet USDC (`0x08C00F82...`, $1.23M), MEV Capital HYPE (`0xd19e3d00...`, $0.68M), Felix USDe (`0x835FEBF8...`, $0.25M).
- **Top Active Borrow Markets (100% On-Chain Verified via `market(id)` & `idToMarketParams(id)`, Total Borrows = $63.02M across 100 markets):**

| Collateral / Loan | LLTV | LIF Bonus | Verified Supply | Verified Borrow | Oracle Base Feed (`BASE_FEED_1`) |
|---|---:|---:|---:|---:|---|
| `AVLT / USDT0` | 91.5% | 2.62% | $25.57M | **$25.57M** | RedStone `AVLT_FUNDAMENTAL/USD` (`0x6ED89c...`, age 226s) |
| `WHYPE / USDC` | 77.0% | **7.41%** | $9.28M | **$7.82M** | RedStone `HYPE` (`0xa8a94D...`, age 935s) |
| `kHYPE / USDC` | 77.0% | **7.41%** | $9.08M | **$7.64M** | RedStone `kHYPE` (`0xF2448D...`, age 934s) |
| `kHYPE / USDC` | 62.5% | **12.68%** | $6.20M | **$5.25M** | RedStone `kHYPE_FUNDAMENTAL` (`0xFfe5F5...`) |
| `WHYPE / USDT0` | 62.5% | **12.68%** | $4.85M | **$4.02M** | RedStone `HYPE` (`0xa8a94D...`) |
| `kHYPE / WHYPE` | 86.0% | 4.38% | $3.98M | **$3.47M** | RedStone `kHYPE_FUNDAMENTAL` (`0xFfe5F5...`) |
| `limUSD / USDC` | 86.0% | 4.38% | $3.06M | **$2.73M** | Pyth-backed Chainlink port (`0x2BBcDA...`, age 86s) |
| `kHYPE / USDT0` | 62.5% | **12.68%** | $3.00M | **$2.42M** | RedStone `kHYPE_FUNDAMENTAL/USD` (`0x82721e...`) |
| `lstHYPE / WHYPE` | 91.5% | 2.62% | $0.91M | **$0.81M** | RedStone `lstHYPE_FUNDAMENTAL` (`0xA569E6...`) |
| `UBTC / USDT0` | 77.0% | **7.41%** | $0.87M | **$0.70M** | RedStone `UBTC` (`0x7d05cd...`, age 934s) |
| `UBTC / USDC` | 77.0% | **7.41%** | $0.69M | **$0.49M** | RedStone `UBTC` (`0x7d05cd...`) |
| `WHYPE / USDC` | 62.5% | **12.68%** | $0.64M | **$0.46M** | RedStone `HYPE` (`0xa8a94D...`) |
| `kHYPE / USDT0` | 77.0% | **7.41%** | $0.44M | **$0.34M** | RedStone `kHYPE` (`0xF2448D...`) |

- **How a Third Party Liquidates:** Call `ApexAtomicFlashExecutor.executeMorphoLiquidation(...)` (**Path E** — zero flash loan required!). Morpho transfers `seizedAssets` collateral **first**, calls `onMorphoLiquidate(repaidAssets, data)`, executor swaps collateral → `loanToken`, approves `repaidAssets`, and sweeps net profit to treasury. **Zero flash-loan fee, zero protocol liquidation fee, 100% close factor, up to 12.68% bonus on WHYPE/kHYPE volatile markets!**
- **Events to Index (on `0x68e37dE8d93d3496ae143F2E900490f6280C57cD`):**
  - `CreateMarket(bytes32 indexed id, MarketParams marketParams)` — `0xac4b2400f169220b0c0afdde7a0b32e775ba727ea1cb30b35f935cdaab8683ac`
  - `SupplyCollateral(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets)` — `0xa3b9472a1399e17e123f3c2e6586c23e504184d504de59cdaa2b375e880c6184`
  - `WithdrawCollateral(bytes32 indexed id, address caller, address indexed onBehalf, address indexed receiver, uint256 assets)` — `0xe80ebd7cc9223d7382aab2e0d1d6155c65651f83d53c8b9b06901d167e321142`
  - `Borrow(bytes32 indexed id, address caller, address indexed onBehalf, address indexed receiver, uint256 assets, uint256 shares)` — `0x570954540bed6b1304a87dfe815a5eda4a648f7097a16240dcd85c9b5fd42a43`
  - `Repay(bytes32 indexed id, address indexed caller, address indexed onBehalf, uint256 assets, uint256 shares)` — `0x52acb05cebbd3cd39715469f22afbf5a17496295ef3bc9bb5944056c63ccaa09`
  - `Liquidate(...)` — `0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41`

#### C. Felix CDP (`feUSD` — Liquity V2 Fork) — Liquidations & Peg Redemptions
- **Docs:** https://usefelix.gitbook.io; `CollateralRegistry` `0x9de1e57049c475736289cb006212f3e1dce4711b`; `feUSD` `0x02c6a2fA58cC01A18B8D9E00eA48d65E4dF26c70`.
- **Verified Branches (Block `52,252,982`, Total Debt = $7.73M feUSD, Total Stability Pool = $6.23M feUSD = 80.6%):**
  - `[0] WHYPE`: TroveManager `0x3100F4e7BDA2ED2452d9A57EB30260ab071BBe62`, BO `0x5b271dc20ba7beb8eee276eb4f1644b6a217f0a3`, SP `0x576c9c501473e01aE23748de28415a74425eFD6b` ($4.48M feUSD), PF `0x12a1868b89789900e413a6241ca9032dd1873a51` (`lastGoodPrice=$61.02`, live `fetchPrice()=$62.03`), `263,636 WHYPE` coll (~$16.3M), **$6.86M debt**, 74 troves, `MCR=135%`, `CCR=170%`, `SCR=120%`, `BCR=10%`.
  - `[1] feUBTC`: TM `0xbbe5f227275f24B64bD290a91f55723a00214885`, SP `0xabF0369530205aE56dD4C49629474C65d1168924` ($1.43M feUSD), `13.50 feUBTC` coll (~$0.82M), **$0.36M debt**, 21 troves, `CCR=150%`.
  - `[2] kHYPE`: TM `0x7c07bB77b1cF9A5b40D92F805c10d90C90957E4a`, SP `0x56a346E0730cb209A93964C41CD36098030779ab` ($0.30M feUSD), `21,085 kHYPE` coll (~$1.34M), **$0.50M debt**, 20 troves, `CCR=170%`.
  - `[3] wstHYPE`: TM `0x58446C58CaA8A6F6Cc8bE343f812EbF0B997c001`, SP `0xADfBa621a75bEceD7Dd1727B2067047b7EeedC8b` ($0.02M feUSD), `743 wstHYPE` coll (~$48k), **$0.02M debt**, 2 troves, `CCR=170%`.
- **Liquidation Mechanics:** Because **80.6% of debt sits in Stability Pools**, calling `TroveManager.liquidate(uint256 troveId)` or `batchLiquidateTroves(uint256[] troveIds)` requires **zero capital** — the Stability Pool burns its `feUSD` and takes the 5% liquidation penalty, while the liquidator caller captures only the gas compensation (`ETH_GAS_COMPENSATION` + `0.5%` of collateral, capped per Liquity v2 spec). That makes Felix liquidations a cheap, zero-capital keeper bot (not a flash-loan arb).
- **Redemption Mechanics (Atomic Peg Arb!):**
  - `CollateralRegistry.redeemCollateral(uint256 _boldAmount, uint256 _maxIterationsPerCollateral, uint256 _maxFeePercentage)` burns `feUSD` at **$1.00 face value** against the lowest-interest-rate Troves across branches (proportional to each branch's unbacked debt `totalDebt - SP_deposits`, currently heavily weighted to WHYPE!), paying out underlying collateral at `PriceFeed.fetchPrice()` minus the redemption fee.
  - **Verified Live Redemption Rate:** `baseRate = 0.0384%`, **`getRedemptionRateWithDecay() = 0.5222%` (52.22 bp)** (floor `0.50% + decayed baseRate`, half-life ~6h).
  - **Atomic Arb Trigger:** Whenever `feUSD` trades on DEX below **`$1.00 - 0.5222% - DEX_fees ≈ $0.9940`** (i.e. > ~60 bp below peg), a Morpho flash loan (`USDC`/`USDT0`/`WHYPE`) → buy `feUSD` on DEX → `STEP_ROUTER_CALL` `CollateralRegistry.redeemCollateral(...)` → sell received collateral (`WHYPE`/`kHYPE`/`feUBTC`/`wstHYPE`) → repay flash loan is **100% atomic**! Note: `redeemCollateral` can return a basket across multiple branches if more than one branch has unbacked debt; `ApexAtomicFlashExecutor` `_settle()` allows **positive** leftover balances of non-profit tokens, so a helper adapter or multi-branch sweep handles it cleanly!
- **Events to Index (on each `TroveManager` & `CollateralRegistry`):** `TroveOperation(uint256 indexed _troveId, uint8 _operation, uint256 _annualInterestRate, uint256 _debtIncreaseFromRedist, uint256 _debtIncreaseFromUpfrontFee, int256 _debtChangeFromOperation, uint256 _collIncreaseFromRedist, int256 _collChangeFromOperation)`, `Liquidation(...)`, `Redemption(...)`.

#### D. HypurrFi Pooled & Euler V2 (`0xceCcE0...` / `0xcF5552...`)
- **Docs:** https://docs.hypurr.fi.
- **HypurrFi Pooled (`$2.05M` borrows, 85% WHYPE `$1.75M`):** Almost all reserves are frozen (`frozen=true`, supply caps `1`) as HypurrFi migrates to Euler V2; protocol skims **50%** of liquidation bonus (`liqProtocolFeeBps=5000`). **Critical finding:** Its WHYPE/beHYPE Pyth-backed Chainlink port (`0x1d0E4EA6...`) was **54 hours stale (`$65.26` vs `$61.75` live)** and USOL was `$104.33` vs `$71.03`! If its underlying Pyth feed is permissionlessly updatable (`updatePriceFeeds` via Pyth Hermes VAA), pushing a fresh VAA in the same tx before `liquidationCall` could immediately unlock liquidations — verify whether the Pyth contract allows permissionless updates before building.
- **HypurrFi Euler V2 EVK (`60 vaults`):** Only ~$0.18M total borrows right now (`eUSDC-3` `0xC200AaB6...` $124k, `eUSDT0-2` `0x28fCa261...` $40k, `eWHYPE-2` `0xF73c654d...` $12.5k). Too small to prioritize vs HyperLend ($132.5M) and Morpho ($63.0M). Events: `Borrow`, `Repay`, `Liquidate` on each EVK vault + `CollateralStatus`/`ControllerStatus` on EVC `0xceAA7cdC...`.

---

## 3. HYPE Liquid Staking Tokens (> $5M TVL + Requested)

### 3.1 Protocol Matrix (100% On-Chain Verified Exchange Rates & Implementations)

Five HyperEVM HYPE LST/looping tokens meet the scope (`kHYPE`, `stHYPE`/`wstHYPE`, `kmHYPE`, `beHYPE`, `LHYPE`). All contract code, proxy implementations, and live exchange rates were verified directly via `eth_getCode`, `eth_getStorageAt` (EIP-1967 implementation slot), and `eth_call`.

| LST | Token Address (Verified) | Total Supply (TVL est. @ $61.99) | Minter / Core Contract | Instant Mint? | Accepts WHYPE or Native HYPE? | Redemption Delay & Fee | On-Chain Exchange-Rate Call (Live Result) |
|---|---|---|---|---|---|---|---|
| **kHYPE** (Kinetiq) | `0xfD739d4e423301CE9385c1fb8850539D657C296D` | 8,921,552 kHYPE (**~$569M**) | `StakingManager` `0x393D0B87Ed38fc779FD9611144aE649BA6082109` (impl `0x23fDA3B9...`) | **Yes** (`stakingPaused=false`, `stakingLimit=0` uncapped) | **Native HYPE only** (`stake() external payable`) | **`withdrawalDelay = 604,800s` (7 days)** (+ ~1d delegation cool-down per docs); **`unstakeFeeRate = 0`** on chain (0.10% max in docs, https://docs.kinetiq.xyz) | `StakingAccountant` (`0x9209648Ec9D448EF57116B73A2f081835643dc7A`): `kHYPEToHYPE(1e18) = 1.0287623717`, `HYPEToKHYPE(1e18) = 0.9720417732` |
| **stHYPE / wstHYPE** (Valantis / StakedHYPE) | `stHYPE` `0xfFaa4a3D97fE9107Cef8a3F48c069F577Ff76cC1`; `wstHYPE` `0x94e8396e0869c9F2200760aF0621aFd240E1CF38` | 2,296,409 stHYPE / 2,212,420 wstHYPE (**~$142M**) | `OverseerV1` `0xB96f07367e69e86d6e9C3F29215885104813eeAE` (impl `0x2b8698Dd...`) | **Yes** (`mint(address)` / `mint(address,string)` verified in bytecode; `mintPaused=false`) | **Native HYPE only** (`payable`) | **INSTANT up to `maxRedeemable() = 19,996.29 HYPE` (~$1.24M!)** via `burnAndRedeemIfPossible(address,uint256,string)` (Overseer holds `26,298.30 HYPE` live!); excess queues 7d (https://docs.valantis.xyz) | `stHYPE` rebases **1:1** (`1.000000 HYPE/stHYPE`); `stHYPE.balancePerShare() = 1.0379631186` (**1 `wstHYPE` = `1.0379631186 HYPE`**) |
| **kmHYPE** (Kinetiq Markets) | `0x360c140e5344a1a0593d44b4ea6fc7c3daf0c473` | 477,529 kmHYPE (**~$29.6M**) | Proxy impl `0x773fa4dc90750e78989122Cb83695b7F98fC20a4` (markets.xyz / Kinetiq) | **UNVERIFIED** (private/markets.xyz staking manager ABI not exposed via standard getters) | **UNVERIFIED** | **UNVERIFIED** (secondary DEX trades at ~0.9641 kHYPE = ~3.6% discount on `PrjX kmHYPE/kHYPE 100bp`, $415k TVL) | **UNVERIFIED** on chain (standard `kHYPEToHYPE`/`stakingAccountant` selectors reverted) |
| **beHYPE** (Hyperbeat × Ether.fi) | `0xd8FC8F0b03eBA61F64D08B0bef69d80916E5DdA9` | 161,403 beHYPE (**~$10.3M**) | `StakingCore` `0xCeaD893b162D38e714D82d06a7fe0b0dc3c38E0b` (impl `0xB829b6f9...`); `WithdrawManager` `0x9d0B0877b9f2204CF414Ca7862E4f03506822538` (impl `0xd7e4B8aC...`) | **Yes** (`stake(string)` verified, `paused=false`) | **Native HYPE only** (`payable`) | Standard queue **3–7 days** (`withdraw(uint256,bool,uint256)`); instant withdraw buffer exists (`WithdrawManager` holds `1,898.95 HYPE`, `StakingCore` holds `8,073.94 HYPE`, `lowWatermarkInBpsOfTvl = 100` = 1% TVL; exact instant fee getter **UNVERIFIED** on chain — docs: https://docs.hyperbeat.org) | `StakingCore.exchangeRatio() = 1.0250717213 HYPE/beHYPE` |
| **LHYPE** (Looped HYPE / BoringVault) | `0x5748ae796AE46A4F1348a1693de4b50560485562` | 68,607 LHYPE (**~$4.4M**) | `Teller` `0xFd83C1ca0c04e096d129275126fade1dC45BF4F0`; `Accountant` `0xcE621a3CA6F72706678cFF0572ae8d15e5F001c3` | **Yes** (`tellerPaused=false`, BoringVault `deposit` / `bulkDeposit` — note: standard Veda BoringVaults enforce a share lock period preventing same-tx transfer; exact `shareLockPeriod` **UNVERIFIED** as getter reverted) | **WHYPE ERC-20** (`Accountant.base() = WHYPE`) | Delayed async withdraw (`bulkWithdraw` / BoringQueue, typically 3–7d; https://docs.loopingcollective.org) | `Accountant.getRate() = getRateInQuote(WHYPE) = 1.0324193503 WHYPE/LHYPE` |

> **Critical Executor v2 Constraint for Atomic LST Mint/Redeem:**  
> `ApexAtomicFlashExecutor.sol` line 588 executes `STEP_ROUTER_CALL` via `st.target.call(st.callData)` with **`msg.value == 0`** and checks `IERC20(st.tokenOut).balanceOf(address(this))`. Because `kHYPE` (`stake()`), `stHYPE` (`Overseer.mint()`), and `beHYPE` (`StakingCore.stake()`) require **native `HYPE` (`msg.value > 0`)**, and `Overseer.burnAndRedeemIfPossible()` returns **native `HYPE`**, **none of them can be called directly as a `STEP_ROUTER_CALL` in v2**. Running atomic WHYPE↔LST protocol mint/redeem routes requires deploying and whitelisting a tiny stateless **WHYPE↔Native LST Adapter** contract (pulls WHYPE via `transferFrom`, unwraps to native HYPE, calls the LST minter, returns ERC-20 LST — or reverse: pulls stHYPE, calls `Overseer.burnAndRedeemIfPossible`, wraps native HYPE → WHYPE, returns WHYPE).

### 3.2 Every Major LST DEX Pool & Live Arbitrage Edge Calculation (Block `52,253,xxx`)

*Formulas (assuming 0 bp Morpho Blue WHYPE flash loan & 0 bp protocol mint fee):*
- **Mint-and-Sell Edge (bp)** = `(DEX_HYPE_per_LST / Protocol_NAV - 1) × 10,000 - Pool_Fee_bp` *(atomic if WHYPE→LST adapter is whitelisted)*
- **Buy-and-Redeem Edge (bp)** = `(Protocol_NAV / DEX_HYPE_per_LST - 1) × 10,000 - Pool_Fee_bp` *(atomic **ONLY** where instant redemption buffer exists — i.e., `stHYPE` Overseer up to `19,996 HYPE` and `beHYPE` WithdrawManager minus instant fee; **non-atomic 7-day carry** for `kHYPE` and `LHYPE`!)*

| LST | DEX & Pool Address | Pool Type | Fee (bp) | On-Chain TVL | Active Depth / 1 bp | Live DEX Price (HYPE/LST) | Protocol NAV (HYPE/LST) | **Mint → Sell Net Edge** | **Buy → Redeem Net Edge** | Atomic? |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| **kHYPE** | **Nest** `0xA83D60b1a9CA6Dd1d0D2d9275c700114F2F3a8d6` | Algebra | 1.00 | **$4,273k** | **$64,249** | `1.027846` | `1.028762` | **-9.90 bp** | **+7.91 bp** | Mint=Yes (w/ adapter); Redeem=**No (7d)** |
| **kHYPE** | **ProjectX** `0xbe352daF66af94ccF2012a154a67DAEF95FAcB91` | UniV3 | 1.00 | **$838k** | **$3,974** | `1.027847` | `1.028762` | **-9.90 bp** | **+7.90 bp** | Mint=Yes; Redeem=**No (7d)** |
| **kHYPE** | **Ramses V3** `0x705D5dDa03D170384Eb43eB1aA692a6FC548306f` | UniV3 | **0.10** | **$184k** | **$37,001** | `1.027892` | `1.028762` | **-8.57 bp** | **+8.37 bp** | Mint=Yes; Redeem=**No (7d)** |
| **kHYPE** | **HyperSwap V3** `0x5Cbe810071DE393de35e574Fb2830E16dA794bab` | HyperSwapV3 | 1.00 | $46k | — | `1.02788` | `1.028762` | **-9.58 bp** | **+7.58 bp** | Mint=Yes; Redeem=**No (7d)** |
| **kHYPE** | **Hybra V3** `0xf37BEFa5De220E52fb06b02087f5Ba650377d0ad` | UniV3 | 2.00 | $17k | — | `1.027797` | `1.028762` | **-11.39 bp** | **+7.39 bp** | Mint=Yes; Redeem=**No (7d)** |
| **kHYPE** | **KittenSwap Alg** `0x7A37621a2A490214f03E6Ce7199aecA9b7c565cC` | Algebra | 5.00 | $12k | — | `1.027906` | `1.028762` | **-13.33 bp** | **+3.33 bp** | Mint=Yes; Redeem=**No (7d)** |
| **stHYPE** | **Valantis STEX** `0x5365b6EF09253C7aBc0A9286eC578A9f4B413B7D` | SovereignPool | **0 bp buy / 1 bp sell** | **$956k** (`10,019 stHYPE` + `5,408 WHYPE`) | Pegged 1:1 to Overseer | `1.000000` (1:1 minus fee) | `1.000000` | **-1.00 bp** | **0.00 bp** | **BOTH Atomic** (w/ adapter; $1.24M Overseer float) |
| **stHYPE** | **HyperSwap V3** `0x8D64d8273a3D50E44Cc0e6F43d927f78754EdefB` | HyperSwapV3 | 1.00 | **$150k** | — | `0.999967` | `1.000000` | **-1.33 bp** | **-0.67 bp** | **BOTH Atomic** (w/ adapter) |
| **wstHYPE** | **Nest** `0x728C8E4E89472B96Bd2B830438E0CB458F141db9` | Algebra | **0.50** | $35k | — | `1.037901` | `1.037963` | **-1.10 bp** | **+0.10 bp** | **BOTH Atomic** (unwrap wstHYPE→stHYPE→Overseer) |
| **wstHYPE** | **ProjectX** `0xff0A1d682E614B8f913751aC97Fe2086a40C476A` | UniV3 | 1.00 | $3.3k | — | `1.037834` | `1.037963` | **-2.24 bp** | **+0.24 bp** | **BOTH Atomic** |
| **wstHYPE/kHYPE** | **ProjectX** `0x1a4623841028C1b0a6f75E77D024D6dF3b51ce96` | UniV3 | 30.00 | $46k | — | `1.010122 kHYPE/wstHYPE` | `1.008943` NAV ratio | — | — | Cross-LST (30bp fee blocks arb) |
| **beHYPE** | **ProjectX** `0x6801B1Dbb4320C59AF532bA4E34B2365d4A638BE` | UniV3 | 1.00 | $7.2k | thin | `1.022958` | `1.025072` | **-21.62 bp** | **+19.66 bp** *(before WM instant fee)* | Mint=Yes; Redeem=**WM buffer $118k** (instant fee unverified) |
| **beHYPE** | **Curve** `0x2786cd87444BcEf6362B1b683A923C13B30D692c` | StableSwap-NG | 3.00 | $12.7k | thin | checked below | `1.025072` | — | — | Tiny TVL |
| **LHYPE** | **HyperSwap V3** `0x7Db294F26c753ce4FA54A1577aeF7f837ea91fDC` | HyperSwapV3 | 1.00 | $47k | thin | `1.031469` | `1.032419` | **-10.20 bp** | **+8.21 bp** | Mint=Check lock; Redeem=**No (delayed)** |
| **LHYPE** | **ProjectX** `0xD727866efc12da4b80ab3c3f9AeF90eb80026364` | UniV3 | 1.00 | $11.6k | thin | `1.031276` | `1.032419` | **-12.07 bp** | **+10.08 bp** | Mint=Check lock; Redeem=**No (delayed)** |
| **LHYPE** | **Hybra V3 / Laminar** | UniV3 | 2–5 | $11–13k | thin | `1.0310–1.0316` | `1.032419` | -10 to -18 bp | +6 to +8.5 bp | Delayed |
| **kmHYPE/kHYPE** | **ProjectX** `0x93f84253E43eED6A6406cA762b354Bf7a94Edd8d` | UniV3 | 100.00 | $415k | — | `0.9641 kHYPE` | UNVERIFIED | — | — | 100bp fee; HyperSwap 5bp (`0x492d...`, $22k) at `0.9554` (+91bp spread between them, below 105bp fees) |

**Key Takeaway for Section 3:**
- **Right now, EVERY major LST (`kHYPE`, `beHYPE`, `LHYPE`) trades at a DISCOUNT to protocol NAV** (`-8.5 to -21 bp`), because unstaking takes 7 days (the market prices 7 days of opportunity cost / staking yield = ~4–9 bp). Therefore **Mint-and-Sell is currently negative (-8.6 to -21.6 bp)**, though it flips **instantly profitable atomically** whenever whale buys or short-kHYPE squeezes push `kHYPE` > `+1.1 bp` over NAV on `Nest`/`ProjectX`/`Ramses` (and `Ramses kHYPE/WHYPE` only charges **0.10 bp** fee!).
- **`stHYPE / wstHYPE` is pinned tightly within `±1 bp` of NAV** precisely because **Valantis STEX** (`0 bp` WHYPE→stHYPE, `1 bp` stHYPE→WHYPE, `$956k` reserves) + **Valantis Overseer** (`19,996 HYPE` = `$1.24M` instant redemption float) make **BOTH directions atomically arbitrageable** whenever any pool (`HyperSwap stHYPE`, `Nest wstHYPE`) drifts > `1–2 bp` off NAV!
- **Cross-pool kHYPE/WHYPE arb** (`Nest 1bp` ↔ `ProjectX 1bp` ↔ `Ramses 0.1bp`) has an ultra-low **1.1 bp** round-trip fee hurdle and **$37k–$64k depth per 1 bp**! Even a 2 bp mispricing after a large swap on one DEX yields immediate atomic profit with zero LST adapter needed!

---

## 4. Stablecoins (> $5M Supply + Requested)

### 4.1 Supply, Mint/Redeem Paths, Fees, and Delays (On-Chain Verified)

| Stablecoin | Address (Verified) | Dec | On-Chain Supply | Mint / Redeem Path, Fee & Delay | Current DEX Price vs Peg (bp) |
|---|---|---:|---:|---|---|
| **USDC** (Native Circle) | `0xb88339CB7199b77E23DB6E890353E22632Ba630f` | 6 | **$5,681.6M** *(includes HyperCore bridge reserve)* | Native Circle CCTP v2 + HyperCore `CoreDepositWallet` (`0x6b9e773128f453f5c2c60935ee2de2cbc5390a24`, 2,175B, `spotMeta` idx 0) → 1:1 mint/burn via Circle institutional / CCTP (~seconds–minutes cross-chain; no permissionless on-chain swap against other stables). Docs: https://developers.circle.com | **Anchor (`0.0 bp`)** — primary quote currency on HyperCore & HyperEVM (`PrjX WHYPE/USDC 5bp` = $13.84M TVL, $52.9M/24h vol) |
| **USDT0** (LayerZero OFT) | `0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb` | 6 | **$51.35M** | LayerZero V2 OFT bridged 1:1 from Ethereum USDT (no protocol fee, LZ gas fee, ~1–5 min cross-chain); also HyperCore spot token idx 268 (`0x2000...010c` holds $7.33M). Docs: https://usdt0.to | **-11.8 bp vs USDC** (`1 USDC = 1.001177 USDT0` across `Ramses 0.2bp` $352k, `Nest 0.2bp` $325k, `PrjX 1bp` $114k, `HyperSwap 1bp` $41k; matches HyperLend RedStone USDT oracle `$0.9988`) |
| **feUSD** (Felix CDP) | `0x02c6a2fA58cC01A18B8D9E00eA48d65E4dF26c70` | 18 | **$7.73M** | **Mint:** Open Liquity v2 Trove via `BorrowerOperations` (upfront fee = 7 days of user-chosen interest rate, instant). **Redeem:** Permissionless atomic `CollateralRegistry.redeemCollateral()` at **$1.00** minus **`0.5222%` (52.22 bp live verified)** dynamic fee (`0.50% + baseRate`). Docs: https://usefelix.gitbook.io | **-4.8 bp to -12 bp vs USDC** (`1 feUSD = 1.0007 USDT0` on `HyperSwap`/`PrjX` = `$0.9995 USDC`; `Curve feUSD/USDe` `0xAA00...` 100→99.9665 USDe = `-3.4 bp`). Far above the `-55 bp` atomic redemption threshold! |
| **USDe** (Ethena OFT) | `0x5d3a1Ff2b6BAb83b63cd9AD0787074081a52ef34` | 18 | **$6.05M** | LayerZero OFT from Ethereum mainnet; primary Ethena mint/redeem is KYC-whitelisted institutional on Ethereum (instant for whitelisted APs, 0% mint/redeem spread; no on-chain HyperEVM minter). HyperCore spot idx 235. Docs: https://docs.ethena.fi | **-2.7 bp vs USDC / +8–9 bp vs USDT0** (`1 USDe = 1.0008–1.0009 USDT0` on `HyperSwap` $13.5k & `PrjX` $9.5k; `Curve USDT0/USDe` `0xC881...` 0.3bp fee: 100 USDT0→99.8914 USDe = `-10.9 bp`) |
| **USDH** (Native Markets — **SUNSET**) | `0x111111a1a0667d36bd57c0a9f569b98057111111` | 6 | **$5.14M** | **Sunset & migrated to USDC** (Coinbase acquired USDH brand rights; Native Markets direct mint/redeem concluded; HyperLend borrow/supply caps cut to `1`). Remaining holders exit on secondary pools / wind-down bridge. | **-8.7 bp vs USDC / +1.4–3.1 bp vs USDT0** (`Funnel 1bp` `1.000145 USDT0`, `PrjX` `1.00031 USDT0`; tiny $2–3k TVL) |
| **sUSDe** (Staked USDe OFT) | `0x211Cc4DD073734dA055fbF44a2b4667d5E5fE5d2` | 18 | **325,934 sUSDe (~$0.41M)** | LayerZero OFT from Ethereum; unstaking `sUSDe → USDe` happens on Ethereum with a **7-day cooldown** (`docs.ethena.fi`). No HyperEVM native minter. | **No DEX pools ≥ $500 TVL on HyperEVM** (HyperLend oracle NAV = **`$1.2601`**; HypurrFi oracle = `$1.2594`) |
| **USDHL** (Felix / M0) | `0xb50A96253aBDF803D85efcDce07Ad8becBc52BD5` | 6 | **$0.33M** | Institutional T-bill backed M0 wrapper — KYC/whitelisted mint/redeem via M0/Felix portal (`docs.m0.org`); no permissionless EVM mint/redeem. HyperCore spot idx 291. | **-24.4 bp vs USDC / -12.6 bp vs USDT0** (`PrjX 1bp` $34k `0.99874 USDT0`, `HyperSwap 1bp` $27k `0.99874 USDT0`, `Hybra 2bp` $2k `0.99880 USDT0`) |
| **USDXL** (HypurrFi / Last USD) | `0xca79db4B49f608eF54a5CB813FbEd3a6387bC645` | 18 | **$0.10M** | Minted as debt inside HypurrFi Pooled (`0xceCcE0...`, **frozen** `borrowCap=0, supplyCap=0`; $49k remaining debt). No permissionless $1 PSM. | **-81 bp vs USDC / -71 bp vs USDT0** (`HyperSwap USDXL/USDT0` $2.4k `0.9929`; `USDXL/WHYPE` $22k `$0.9919`) |

*Other stablecoins observed on HyperEVM (all < $5M on chain):* `USDV` (`Nest USDV/USDC 1bp`, $266k TVL), `USDp`/`frxUSD` (`Curve` $100k TVL), `USH` (`Curve` $45k across 3 pools), `thBILL` (tokenized T-bill, `$1.0362` on HypurrFi), `USR` (frozen on HyperLend at `$0.50` oracle!).

### 4.2 Stablecoin Arbitrage Takeaways
- **Only `USDC ↔ USDT0`** has deep, ultra-low-fee HyperEVM liquidity (`Ramses 0.2bp` $352k with **$194k/1bp depth**, `Nest 0.2bp` $325k with **$104k/1bp depth**, `PrjX 1bp` $114k, `HyperSwap 1bp` $41k). Because `USDC/USDT0` sits at `1.001177` (-11.8 bp USDT0 discount), it is **NOT** a standalone peg arb (no 0-fee on-chain converter), **but** its **0.20 bp fee** makes it a **virtually free bridge leg for 3-hop `USDC → WHYPE → USDT0 → USDC` arbitrage** across `ProjectX`, `KittenSwap Algebra`, `HyperSwap`, `Ramses`, and `Nest`!
- **`feUSD` redemption arb** is structurally real and 100% atomic via `CollateralRegistry.redeemCollateral()`, but **dormant at current prices** (`feUSD ≈ $0.9995` vs `-55 to -60 bp` break-even needed to clear `52.22 bp` live redemption fee + swap fees). It activates only during severe HYPE selloffs when `feUSD` depegs below `$0.994`!
- All other stables (`USDe`, `sUSDe`, `USDHL`, `USDXL`, `USDH`) have `< $35k` DEX pool depth and/or KYC/cross-chain mint/redeem delays — **not viable for atomic HyperEVM flash-loan arb**, except opportunistic triangular sweeps if a whale dumps into a thin pool.

---
## 5. DEXes Beyond ProjectX, HyperSwap, and Nest

### 5.1 Complete HyperEVM DEX Registry (Factories & Swap Callbacks Verified From Runtime Bytecode)

Every factory address and swap callback below was extracted directly by calling `pool.factory()` and scanning `PUSH4` opcodes in the pool's (or EIP-1167 clone target's) runtime bytecode on chain.

| DEX | Factory Address (Verified) | Router / Periphery (Docs / On-Chain) | Pool Type | Swap Callback (Bytecode Verified) | Executor v2 Compatible? | Observed Total TVL / 24h Vol |
|---|---|---|---|---|---|---:|
| **ProjectX** *(baseline)* | `0xFf7B3e8C00e57ea31477c32A5B52a58Eea47b072` | UniV3 SwapRouter (docs: https://www.prjx.com) | UniV3 CL | `uniswapV3SwapCallback` (`0xfa461e33`) | **Yes (`STEP_V3_POOL`)** | **$28.56M / $62.78M** |
| **Nest** *(baseline)* | `0xF77Bd082c627aA54591cF2f2EaA811fd1AB3b1F3` | Algebra SwapRouter (https://app.usenest.xyz) | Algebra Integral (dynamic fee) | `algebraSwapCallback` (`0x2c8958f6`) | **Yes (`STEP_ALGEBRA_POOL`)** | **$17.66M / $8.08M** |
| **HyperSwap V3** *(baseline)* | `0xB1c0fa0B789320044A6F623cFe5eBda9562602E3` | Router01 `0x4E2960a8...` / Router02 `0x6D99e7f6...` (https://docs.hyperswap.exchange) | UniV3 fork | `hyperswapV3SwapCallback` (`0xfa85398b`) | **Yes (`STEP_V3_POOL`)** | **$4.63M / $1.60M** *(V3+V2)* |
| **Ramses V3 (CL V2)** | `0x07E60782535752be279929e2DFfDd136Db2e6b45` | Ramses SwapRouter (https://docs.ramses.exchange) | UniV3 CL (custom tick/fee) | **`uniswapV3SwapCallback` (`0xfa461e33`)** | **Yes (`STEP_V3_POOL`)** — whitelist pools! | **$2.37M / $7.16M** *(highest turnover!)* |
| **KittenSwap Algebra** | `0x5f95E92c338e6453111Fc55ee66D4AafccE661A7` | Algebra Router (https://docs.kittenswap.finance) | Algebra Integral (dynamic fee) | **`algebraSwapCallback` (`0x2c8958f6`)** | **Yes (`STEP_ALGEBRA_POOL`)** — whitelist pools! | **$1.88M / $3.13M** *(Alg+V3)* |
| **KittenSwap V3 (CL)** | `0x2E08F5Ff603E4343864B14599CAeDb19918BDCaF` | Slipstream / UniV3 Router | **EIP-1167 clones** → impl `0xe5Ff71A87E4a1e959Ab8C9b0644363E2cA7222dc` | **`uniswapV3SwapCallback` (`0xfa461e33`)** *(note: `inspectPool` must follow EIP-1167 target!)* | **Yes (`STEP_V3_POOL`)** | ~$60k+ (mostly `LHYPE/WHYPE`) |
| **Valantis STEX** | ProtocolFactory `0x7E028ac56cB2AF75292F3D967978189698C24732`; SovFactory `0xe105af173402b07100aE5648385E1F182bCE21B6` | Router `0x100e18f951b6e200d47303deab838da132f4cfe8` (https://docs.valantis.xyz) | SovereignPool + StepwiseFeeModule + Overseer ALM | No UniV3 callback; pull-transfer via `swap(SovereignPoolSwapParams)` (`isSwapCallback=false`) | **Yes via `STEP_ROUTER_CALL`** (whitelist pool/router) | **$0.96M** in STEX pool (+$1.24M Overseer float) |
| **HyperSwap V2** | `0x724412C00059bf7d6ee7d4a1d0D5cd4de3ea1C48` | UniV2 Router | Constant-product V2 (`getReserves`, 30 bp) | `uniswapV2Call` (`0x10d1e85c`, optional flash) | **Via `STEP_ROUTER_CALL`** (router swap) | ~$4.62M (DeFiLlama; mostly meme/long-tail pairs) |
| **Ring Exchange (Few)** | `0x4AfC2e4cA0844ad153B090dc32e207c1DD74a8E4` | Ring Few Router (https://ring.exchange) | V2 over `fw`-wrapped tokens (`fwWHYPE`/`fwUETH`) | V2 `swap(uint256,uint256,address,bytes)` | **Via `STEP_ROUTER_CALL`** | **$3.32M REAL TVL** *(CAUTION: GeckoTerminal reports $101M due to ~30× synthetic `fw` token accounting; verified `28,699 WHYPE` + `904 UETH` backing!)* |
| **Hybra Finance V3** | `0x2dC0Ec0F0db8bAF250eCccF268D7dFbF59346E5E` | UniV3 Router (https://hybra.finance) | UniV3 CL | **`uniswapV3SwapCallback` (`0xfa461e33`)** | **Yes (`STEP_V3_POOL`)** | **$0.41M / $0.32M** *(V3+V4)* |
| **Hybra Finance V4 (CL)** | `0x32b9dA73215255d50D84FeB51540B75acC1324c2` | Slipstream / CL Router | **EIP-1167 clones** → impl `0xa421F7AADa7d11EB6002Bc53090Fb8D5409552Ab` | **`uniswapV3SwapCallback` (`0xfa461e33`)** *(follow EIP-1167!)* | **Yes (`STEP_V3_POOL`)** | ~$150k (`USDT0/WHYPE`, `UBTC/WHYPE`, `USDC/WHYPE`) |
| **Curve (HyperEVM)** | StableSwap-NG Factory (68 pools via Curve API, https://www.curve.finance) | Curve Router / direct pool `exchange(int128,int128,uint256,uint256)` | StableSwap-NG (`A=200..10000`, `0.3–6 bp` fee) | None (direct ERC-20 `transferFrom`) | **Yes via `STEP_ROUTER_CALL`** (whitelist pool) | **~$0.20M** total across 68 pools (largest: `USDp/frxUSD` $100k, `feUSD/USDe` $18k, `beHYPE/WHYPE` $13k) |
| **UltraSolid V3** | `0xD883a0B7889475d362CEA8fDf588266a3da554A1` | UniV3 Router | UniV3 CL | **`uniswapV3SwapCallback` (`0xfa461e33`)** | **Yes (`STEP_V3_POOL`)** | **$58k / $72k** |
| **Laminar V3** | `0x40059A6F242C3de0E639693973004921B04D96AD` *(V2: `0x8f45C214...`)* | Laminar Router (UNVERIFIED) | UniV3 fork | **`laminarV3SwapCallback` (`0xe81f56f4`)** — **CUSTOM!** | **No (`STEP_V3_POOL` reverts!)**; needs router call or v3 callback | **$17k / $232** (negligible) |
| **Gliquid** | `0x10253594A832f967994b44f33411940533302ACb` | Algebra Router | Algebra Integral | **`algebraSwapCallback` (`0x2c8958f6`)** | **Yes (`STEP_ALGEBRA_POOL`)** | **~$9k** across 9 pools (`USDT0/WHYPE` $7k) |
| **Balancer V3** | Vault `0xbA1333333333a1BA1108E8412f11850A5C319bA9` (https://docs.balancer.fi) | BatchRouter | Balancer V3 Vault | Transient accounting (`unlock`) | **Not in v2** | **~$8k** (effectively dormant) |
| **Funnel V3 / Noxa V3 / HyperCat** | Funnel `0x881A8792...`; Noxa `0x0742D649...`; HyperCat `0x1d9DcF82...` | UniV3 / Algebra | UniV3 (`Funnel`, `Noxa`) / Algebra (`HyperCat`) | `uniswapV3SwapCallback` / `algebraSwapCallback` | **Yes** | **$1k–$6k each** (negligible) |

### 5.2 Top Non-Baseline Pools by TVL & Volume (High-Value Additions to Whitelist)

| Priority | DEX | Pair | Fee (bp) | Pool Address (Verified) | On-Chain TVL | 24h Volume | Active Depth / 1 bp | Executor Step |
|---|---|---|---:|---|---:|---:|---:|---|
| **1** | **ProjectX** *(new token!)* | **USDC / WHYPE** | **5.0** | `0x6c9A33E3b592C0d65B3Ba59355d5Be0d38259285` | **$13.84M** | **$52.90M** | **$2,674** | `STEP_V3_POOL` |
| **2** | **Nest** *(new!)* | **USDC / WHYPE** | ~29.0 (dyn) | `0xBE512f5881b85c48D9C17BC5bb2bE047d156D696` | **$7.78M** | **$3.84M** | **$977** | `STEP_ALGEBRA_POOL` |
| **3** | **ProjectX** *(new!)* | **USDC / WHYPE** | 30.0 | `0x422e586C906eb241f784B4F5a633c2C7e59A2F54` | **$4.82M** | **$3.45M** | — | `STEP_V3_POOL` |
| **4** | **Nest** *(new!)* | **kHYPE / WHYPE** | **1.0** | `0xA83D60b1a9CA6Dd1d0D2d9275c700114F2F3a8d6` | **$4.27M** | **$0.90M** | **$64,249** | `STEP_ALGEBRA_POOL` |
| **5** | **Nest** *(new!)* | **UBTC / WHYPE** | ~29.8 (dyn) | `0xcd238eafadb112515910f8d09d94a90ac8c180fe` | **$2.68M** | **$1.12M** | — | `STEP_ALGEBRA_POOL` |
| **6** | **KittenSwap Alg** | **USDC / WHYPE** | **5.0** | `0x65818645F86F5019680Ad79Ba7606943D672A5e9` | **$1.02M** | **$1.67M** | **$264** | `STEP_ALGEBRA_POOL` |
| **7** | **Valantis STEX** | **stHYPE / WHYPE** | **0 / 1.0** | `0x5365b6EF09253C7aBc0A9286eC578A9f4B413B7D` | **$0.96M** | — | Pegged 1:1 | `STEP_ROUTER_CALL` |
| **8** | **ProjectX** *(new!)* | **kHYPE / WHYPE** | **1.0** | `0xbe352daF66af94ccF2012a154a67DAEF95FAcB91` | **$0.84M** | **$0.31M** | **$3,974** | `STEP_V3_POOL` |
| **9** | **HyperSwap V3** *(new!)* | **USDC / WHYPE** | 30.0 | `0xe712D505572b3f84C1B4deB99E1BeAb9dd0E23c9` | **$0.77M** | **$0.53M** | — | `STEP_V3_POOL` |
| **10** | **Ramses V3** | **UBTC / UETH** | **7.0–11.0** | `0x21092837c89a1858aa7e6631fcf77a5f12c10218` | **$0.50M** | **$1.59M** | — | `STEP_V3_POOL` |
| **11** | **Ramses V3** | **USDC / USDT0** | **0.20** | `0x46abBdfC675ffa9dDf032c64FEE363745204E63e` | **$0.35M** | **$3.09M** | **$194,296** | `STEP_V3_POOL` |
| **12** | **Ramses V3** | **USDC / WHYPE** | 15.0–24.0 | `0x5a177cF0EfFB7e0e7115D792E587c1A5a9CbC9D4` | **$0.35M** | **$1.10M** | **$174** | `STEP_V3_POOL` |
| **13** | **Nest** *(new!)* | **USDC / USDT0** | **0.20** | `0x613bC619741354a6171692B04228C9640373e54b` | **$0.33M** | **$1.48M** | **$103,762** | `STEP_ALGEBRA_POOL` |
| **14** | **KittenSwap Alg** | **WHYPE / USDT0** | **5.0** | `0xaAD2E0B0FF0a4124F2d8E5bB9f0809A79b389bC0` | **$0.32M** | **$0.51M** | **$84** | `STEP_ALGEBRA_POOL` |
| **15** | **Ramses V3** | **UETH / WHYPE** | **5.0** | `0x2091fd01b91ec5752e5a4b97be3a015e75813da0` | **$0.26M** | **$0.09M** | — | `STEP_V3_POOL` |
| **16** | **Nest** | **UBTC / USDC** | 16.0 | `0x10e8c38bf10f80316603011444d9a1ddc45781f5` | **$0.24M** | **$0.08M** | — | `STEP_ALGEBRA_POOL` |
| **17** | **Ramses V3** | **UBTC / WHYPE** | 22.0 | `0x8326507ed1195b00ee36b585c8f085a279df96a1` | **$0.20M** | **$0.27M** | — | `STEP_V3_POOL` |
| **18** | **Ramses V3** | **kHYPE / WHYPE** | **0.10** | `0x705D5dDa03D170384Eb43eB1aA692a6FC548306f` | **$0.18M** | **$0.58M** | **$37,001** | `STEP_V3_POOL` |
| **19** | **HyperSwap V3** | **stHYPE / WHYPE** | **1.0** | `0x8D64d8273a3D50E44Cc0e6F43d927f78754EdefB` | **$0.15M** | $1.3k | — | `STEP_V3_POOL` |
| **20** | **ProjectX** | **USDC / USDT0** | **1.0** | `0x94291BEA4c3aC9dBE81615083BB9A028722eeBeC` | **$0.11M** | — | — | `STEP_V3_POOL` |

---

## 6. What a HyperEVM Contract Can Read and Do on HyperCore in the Same Transaction

*Primary official documentation:* https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore

### 6.1 Synchronous Read Precompiles (`0x0000000000000000000000000000000000000800` – `0x0810`)

HyperEVM smart contracts can **synchronously** read the latest HyperCore state as of EVM block construction via `staticcall` to 17 native precompiles. **Every single address `0x0800`–`0x0810` was verified live (`ok=true`) via `eth_call` at block `52,253,893–52,254,007`.**

- **Gas formula:** `2,000 + 65 × (input_len + output_len)` (~6,000–12,000 gas per call).
- **Failure hazard:** Calling a precompile with an invalid asset/token index or malformed ABI encoding **reverts and consumes ALL gas forwarded to the sub-call frame** — always cap gas or validate indices off-chain.

| Address | Function (`L1Read.sol`) | Input ABI | Return Data & Live On-Chain Verification Result |
|---|---|---|---|
| `0x...0800` | `position` | `(address user, uint16 perp)` | `(int64 szi, uint64 entryNtl, int64 isolatedRawUsd, uint32 leverage, bool isIsolated)` — `ok=true` (160B) |
| `0x...0801` | `spotBalance` | `(address user, uint64 token)` | `(uint64 total, uint64 hold, uint64 entryNtl)` — `ok=true` (96B) |
| `0x...0802` | `vaultEquity` | `(address user, address vault)` | `(uint64 equity, uint64 lockedUntilTimestamp)` — `ok=true` (64B) |
| `0x...0803` | `withdrawable` | `(address user)` | `uint64 withdrawable` — `ok=true` (`100000`) |
| `0x...0804` | `delegations` | `(address user)` | `Delegation[]` — `ok=true` (64B) |
| `0x...0805` | `delegatorSummary` | `(address user)` | `(uint64 delegated, uint64 undelegated, uint64 totalPendingWithdrawal, uint64 nPendingWithdrawals)` — `ok=true` (128B) |
| `0x...0806` | **`markPx`** | `(uint32 perpIndex)` | `uint64` (scale `10^(6 - szDecimals)`): `perp 0 (BTC) = 605610` (`$60,561.0`); `perp 159 (HYPE) = 617520` (`$61.7520`) |
| `0x...0807` | **`oraclePx`** | `(uint32 perpIndex)` | `uint64`: `perp 0 (BTC) = 605700` (`$60,570.0`); `perp 159 (HYPE) = 617264` (`$61.7264`) |
| `0x...0808` | **`spotPx`** | `(uint32 spotIndex)` | `uint64` (scale `10^(8 - baseSzDecimals)`): `spot 107 (HYPE/USDC) = 61738000` (`$61.7380`); `spot 142 (UBTC/USDC) = 60501000` (`$60,501.0`) |
| `0x...0809` | `l1BlockNumber` | `()` | `uint64` — live `1234869201` |
| `0x...080a` | `perpAssetInfo` | `(uint32 perp)` | `(string coin, uint32 marginTableId, uint8 szDecimals, uint8 maxLeverage, bool onlyIsolated)` — `ok=true` (256B) |
| `0x...080b` | `spotInfo` | `(uint32 spot)` | `(string name, uint64[2] tokens)` — `ok=true` (192B) |
| `0x...080c` | `tokenInfo` | `(uint32 token)` | Token name, spots, deployer, EVM contract, decimals — `ok=true` (512B) |
| `0x...080d` | `tokenSupply` | `(uint32 token)` | Max/total/circulating/future emissions + non-circulating balances — `ok=true` (480B) |
| `0x...080e` | **`bbo`** | `(uint32 asset)` *(perp `idx`, spot `10000 + spotIdx`)* | `(uint64 bid, uint64 ask)` — **`perp 0 (BTC) = [605650, 605660]`** (`$60,565/$60,566`); **`spot 10107 (HYPE/USDC) = [61745000, 61746000]`** (`$61.745/$61.746`, **0.16 bp spread!**) |
| `0x...080f` | `accountMarginSummary` | `(uint32 perpDexIdx, address user)` | `(int64 accountValue, uint64 marginUsed, uint64 ntlPos, int64 rawUsd)` — `ok=true` (128B) |
| `0x...0810` | `coreUserExists` | `(address user)` | `bool` — `ok=true` (`true`) |

**MEV utility of read precompiles:** An EVM contract can read HyperCore's exact top-of-book `bbo` (`0x080e`) and `oraclePx` (`0x0807`) **synchronously inside a transaction** for ~6k gas — useful as an on-chain circuit-breaker / sanity guard, or to check whether a RedStone push oracle lags HyperCore `oraclePx` before reverting.

### 6.2 `CoreWriter` (`0x3333333333333333333333333333333333333333`) — Actions & Asynchronous Timing

- **Verified On Chain:** `eth_getCode` returns **544 bytes**; `sendRawAction(bytes)` (`0x3333...` selector present) burns ~25,000 gas (~47,000 total per call) and emits `RawAction(address indexed user, bytes data)`.
- **Payload Format:** `bytes.concat(hex"01", bytes3(uint24(actionId)), abi.encode(params...))`.
- **Supported Action IDs (Official Hyperliquid Docs):**
  - `1`: **Limit Order** (`uint32 asset, bool isBuy, uint64 limitPx, uint64 sz, bool reduceOnly, uint8 encodedTif, uint128 cloid`)
  - `2`: **Vault Transfer** (`address vault, bool isDeposit, uint64 usd`)
  - `3`: **Token Delegate** (`address validator, uint64 weiAmount, bool isUndelegate`)
  - `4`: **Staking Deposit** (`uint64 weiAmount`)
  - `5`: **Staking Withdraw** (`uint64 weiAmount`)
  - `6`: **Spot Send** (`address destination, uint64 token, uint64 weiAmount`)
  - `7`: **USD Class Transfer** (`uint64 ntl, bool toPerp`)
  - `8`: **Finalize EVM Contract** (`uint64 token, uint8 variant, uint64 createNonce`)
  - `9`: **Add API Wallet** (`address wallet, string name`)
  - `10`: **Cancel Order by OID** (`uint32 asset, uint64 oid`)
  - `11`: **Cancel Order by CLOID** (`uint32 asset, uint128 cloid`)
  - `12`: **Approve Builder Fee** (`uint64 maxFeeRate, address builder`)
- **Execution Timing Relative to the EVM Block (CRITICAL):**
  - `CoreWriter` is **STRICTLY ASYNCHRONOUS** — the EVM transaction only enqueues a log; HyperCore processes actions **after** the EVM block finishes, and **order actions (`ID 1`) and vault transfers (`ID 2`) are intentionally delayed on chain by several seconds** specifically to prevent EVM contracts from frontrunning the HyperCore L1 order book!
  - Furthermore, an EVM tx revert does NOT happen if HyperCore later rejects the action (e.g., insufficient margin or FOK miss), and any fill proceeds **do NOT arrive back in HyperEVM within the same tx**.
  - **Consequence for APEX:** **Atomic flash-loan → HyperEVM swap → `CoreWriter` HyperCore order → repay in 1 transaction is ARCHITECTURALLY IMPOSSIBLE.** HyperCore ↔ HyperEVM arbitrage MUST be run **non-atomically with pre-positioned two-sided inventory** (Section 7.2).

### 6.3 Spot Asset Movement Between HyperCore and HyperEVM (System Addresses & Latency)

- **Native HYPE:** System address `0x2222222222222222222222222222222222222222` (verified on chain holding **`944,503,056.8 HYPE`**). Sending native HYPE to `0x2222...2222` credits `msg.sender`'s HyperCore HYPE spot balance; calling HyperCore `spotSend` to `0x2222...2222` credits the user's HyperEVM native HYPE balance.
- **HIP-1 Linked ERC-20s:** Deterministic system address `0x2000000000000000000000000000000000000000 + tokenIndex` (from `POST /info {"type":"spotMeta"}`, 195 linked tokens):
  - `UBTC` (idx `197 = 0xc5`): `0x20000000000000000000000000000000000000c5` (verified holding **`20,999,520.34 UBTC`**)
  - `UETH` (idx `221 = 0xdd`): `0x20000000000000000000000000000000000000dd`
  - `USDT0` (idx `268 = 0x10c`): `0x200000000000000000000000000000000000010c` (verified holding **`7,325,238.63 USDT0`**)
  - `kHYPE` (idx `121 = 0x79`): `0x2000...0079`; `wstHYPE` (idx `119 = 0x77`, named `STHYPE` in `spotMeta`): `0x2000...0077`; `USDe` (idx `235 = 0xeb`): `0x2000...00eb`; `feUSD` (idx `241 = 0xf1`): `0x2000...00f1`; `USDHL` (idx `291 = 0x123`): `0x2000...0123`; `USDH` (idx `360 = 0x168`): `0x2000...0168`.
  - **USDC special case:** HyperCore `spotMeta` idx `0` maps to Circle's `CoreDepositWallet` (`0x6b9e773128f453f5c2c60935ee2de2cbc5390a24`, 2,175B) paired with native Circle USDC (`0xb88339CB7199b77E23DB6E890353E22632Ba630f`, `$5.68B` totalSupply), transferring via deposit/withdraw into HyperCore spot USDC.
- **Transfer Latency:** HyperEVM runs dual blocks — **small blocks (~1s, 2M–3M gas)** and **big blocks (~60s, 30M gas)**. An ERC-20 transfer to `0x2000...` or native HYPE transfer to `0x2222...` is finalized into HyperCore **after that EVM block completes (~1–2 seconds on small blocks)**; a HyperCore `spotSend` back to EVM arrives in the **next small EVM block (~1–2 seconds)** (plus `CoreWriter` enqueuing delay if initiated from a smart contract rather than an L1 API key). Fast enough for rapid **inventory rebalancing** (seconds, zero bridge fee!), never atomic within 1 tx.

---

## 7. Ranked Route List

### 7.1 Atomic Zero-Capital Routes (Runnable by `ApexAtomicFlashExecutor`)

Ranked by realistic **expected $/day** (assuming low-latency HyperEVM RPC + WebSocket block/log listener, small-block gas `< $0.05/tx`, and zero principal at risk):

| Rank | Route | Exact Step Sequence | Verified Contracts | Measured Live Edge (bp) | Estimated Depth Before Edge Vanishes | Whitelist / Contract Changes Needed | Main Risks | Est. Expected $/day |
|---:|---|---|---|---:|---:|---|---|---:|
| **1** | **Morpho Blue Zero-Flash Liquidations (Path E)** | `executeMorphoLiquidation` (`0x68e37d...`) → Morpho sends seized collateral (`WHYPE`/`kHYPE`/`UBTC`/`wstHYPE`/`beHYPE`) → `onMorphoLiquidate`: `STEP_V3_POOL` / `STEP_ALGEBRA_POOL` swap to `USDC`/`USDT0`/`WHYPE` (via `PrjX 5bp`, `Nest 1bp`, `Ramses 0.1–0.2bp`) → Morpho pulls `repaidAssets` | Morpho `0x68e37dE8d93d3496ae143F2E900490f6280C57cD`; `PrjX WHYPE/USDC 5bp` `0x6c9A33...`; `Nest kHYPE/WHYPE 1bp` `0xA83D60...`; `Ramses USDC/USDT0 0.2bp` `0x46abBd...` | **+262 to +1,268 bp** gross LIF bonus (**+741 bp** on $15.5M WHYPE/kHYPE 77% markets; **+1,268 bp** on $11.7M 62.5% markets; **0 bp** flash fee, **0%** protocol cut!) | **$250k–$2M per event** ($63.0M active borrows; $28.7M volatile collateral borrows) | **Whitelist new `USDC` & `kHYPE` pools only** — **ZERO contract changes!** | Competition racing RedStone push block; lumpy/event-driven (spikes 10× on >5% HYPE drawdowns); illiquid `AVLT`/`limUSD` collateral (avoid unless exit path verified) | **$150 – $1,200+/day** *(lumpy; volatile-day average)* |
| **2** | **HyperLend Pooled Flash Liquidations (Path C w/ Morpho 0 bp Flash)** | `executeAaveLiquidation` (`FLASH_MORPHO` `0x68e37d...`, **0 bp**) → `HyperLend.liquidationCall` (`0x00A89d...`) → swap seized collateral (`kHYPE`/`wstHYPE`/`WHYPE`/`UBTC`/`UETH`) via `PrjX`/`Nest`/`Ramses`/`Valantis STEX` → repay Morpho | HyperLend `0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b`; Morpho `0x68e37d...`; `PrjX`/`Nest`/`Ramses` pools | **+450 bp net** (eMode `kHYPE`/`WHYPE` after 10% protocol cut) to **+900 / +1,350 / +1,800 bp net** (standard WHYPE/UETH/UBTC!) | **$500k–$5M per event** (**$132.5M** active borrows: $78.1M WHYPE, $42.4M USDC, $4.6M UETH, $3.1M UBTC) | **Whitelist `USDC` & `kHYPE`/`wstHYPE` pools** (+ `Valantis STEX` for `wstHYPE` exits) — **ZERO contract changes!** | High bot competition on RedStone OEV push block; eMode `kHYPE/WHYPE` loans rarely liquidate unless kHYPE oracle depegs vs HYPE; borrow-side `$42.4M USDC` against volatile collateral is the prime trigger | **$150 – $1,000+/day** *(lumpy; event-driven)* |
| **3** | **USDC-Hub 2-Hop & 3-Hop Cross-DEX Atomic Arb (`WHYPE ↔ USDC ↔ USDT0`)** | `executeMorphoFlashArb` (0 bp `USDC` or `WHYPE`) → **Leg 1:** Buy cheap WHYPE on `PrjX WHYPE/USDC 5bp` (`$13.8M`) → **Leg 2:** Sell expensive WHYPE on lagging `KittenSwap Alg WHYPE/USDC 5bp` (`$1.02M`) **OR** `KittenSwap Alg WHYPE/USDT0 5bp` (`$316k`) / `HyperSwap WHYPE/USDT0 5bp` (`$380k`) / `PrjX WHYPE/USDT0 5bp` (`$451k`) → *(3-hop)* **Leg 3:** Convert `USDT0→USDC` via `Ramses 0.2bp` (`$194k/bp`) or `Nest 0.2bp` (`$104k/bp`) → repay Morpho | Morpho `0x68e37d...`; `PrjX` `0x6c9A33...` & `0xBd19E1...`; `KittenSwap` `0x658186...` & `0xaAD2E0...`; `HyperSwap` `0x337b56...`; `Ramses` `0x46abBd...` & `0x5a177c...`; `Nest` `0x613bC6...` | **Observed LIVE during 40 bp HYPE drop: +18.6 bp gross / +8.6 bp net** (2-hop `PrjX↔KittenSwap USDC`) and **+17.9 bp gross / +7.7 bp net** (3-hop `PrjX→KittenSwap USDT0→Ramses`); quiet steady-state `-5 bp` | **$2k–$15k per trade** (`KittenSwap USDC` = `$264/bp`, `PrjX USDC` = `$2,674/bp`, `Ramses USDC/USDT0` = `$194k/bp`; at 8.6 bp net edge optimal trade size ≈ `$2k–$5k` → `$1–$3` per hit, dozens–hundreds of hits/day during HYPE moves!) | **Whitelist 8 pools** (`PrjX USDC`, `KittenSwap Alg`, `Ramses V3`, `Nest USDC/USDT0`) — **ZERO contract changes!** (All use `uniswapV3SwapCallback` or `algebraSwapCallback`!) | Competitive latency race (1s small blocks, priority fee auction on HyperEVM); reverts burn gas if beaten; small per-tx dollar size requires high hit rate | **$50 – $300/day** *(steady daily flow; immediate unlock vs old USDT0-only 35 bp scan!)* |
| **4** | **Cross-Pool `kHYPE/WHYPE` & `UBTC/UETH/USDC` Ultra-Low-Fee Triangular Arb** | `executeMorphoFlashArb` (0 bp `WHYPE` or `kHYPE`, `$60.7M` avail) → **2-hop:** `Ramses kHYPE/WHYPE 0.1bp` (`$37k/bp`) ↔ `Nest kHYPE/WHYPE 1bp` (`$64k/bp`) ↔ `PrjX kHYPE/WHYPE 1bp` (`$4k/bp`); **3-hop:** `PrjX UBTC/WHYPE` ↔ `Ramses UBTC/UETH 7bp` (`$1.59M/d vol`) ↔ `Ramses UETH/WHYPE 5bp` (`$259k`) / `Nest UBTC/USDC 16bp` | `Ramses` `0x705D5d...`, `0x210928...`, `0x2091fd...`; `Nest` `0xA83D60...`, `0x10e8c3...`, `0xcd238e...`; `PrjX` `0xbe352d...`, `0x0d6ecb...` | **Current: -0.6 to -1.1 bp** (tightly pinned; **hurdle is only 1.1 bp** on `Ramses 0.1bp ↔ Nest 1bp` vs 35 bp on old pools! Fires on any ≥ 2 bp whale swap in `kHYPE` or `UBTC/UETH`) | **$35k–$100k per 1–2 bp move** (`Nest` `$64k/bp`, `Ramses` `$37k/bp`!) | **Whitelist pools only** — **ZERO contract changes!** | Very tight spreads maintained by fast bots; profitable primarily as backrun immediately after large user/liquidation swaps | **$20 – $120/day** |
| **5** | **Atomic `stHYPE`/`wstHYPE` ↔ Valantis Overseer / STEX Peg Arb** | `executeMorphoFlashArb` (0 bp `WHYPE` or `stHYPE`) → **Direction A (premium):** Adapter unwraps WHYPE → `Overseer.mint()` (0 bp) → sell `stHYPE` on `HyperSwap 1bp` / `Nest wstHYPE 0.5bp` → repay; **Direction B (discount):** Buy `stHYPE`/`wstHYPE` on DEX → *(unwrap `wstHYPE`)* → Adapter calls `Overseer.burnAndRedeemIfPossible()` (instant up to `19,996 HYPE` = `$1.24M`!) → wrap HYPE→WHYPE → repay | `Overseer` `0xB96f0736...`; `STEX` `0x5365b6EF...`; `HyperSwap stHYPE` `0x8D64d8...` ($150k); `Nest wstHYPE` `0x728C8E...` ($35k) | **Current: -0.67 bp to +0.24 bp** (tightly arbed right now; **hurdle only 0.5–1.0 bp!**) | **$50k–$500k** during depeg/whale dump (Overseer float `$1.24M`; DEX pools `$150k`+`$956k` STEX) | **Needs `STEP_ROUTER_CALL` whitelist of thin stateless `WHYPE↔NativeHYPE LST Adapter` + Valantis STEX** (because `ApexAtomicFlashExecutor` sends `msg.value = 0` in `STEP_ROUTER_CALL`) | Overseer `maxRedeemable()` can deplete during mass redemptions (must check `maxRedeemable() >= amount` before tx); currently thin DEX TVL outside STEX | **$10 – $60/day** *(spikes during LST liquidation dumps)* |
| **6** | **Atomic `kHYPE`/`beHYPE` Mint-and-Sell Premium Arb** | `executeMorphoFlashArb` (0 bp `WHYPE`) → Whitelisted WHYPE→Native Adapter → `Kinetiq StakingManager.stake()` (`0x393D...`) or `Hyperbeat StakingCore.stake()` (`0xCeaD...`) → sell minted `kHYPE`/`beHYPE` on `Ramses 0.1bp` / `Nest 1bp` / `PrjX 1bp` → repay | `Kinetiq SM` `0x393D0B...` + `Accountant` `0x920964...`; `Hyperbeat Core` `0xCeaD89...`; `Nest/PrjX/Ramses kHYPE` pools ($5.3M combined) | **Current: -8.57 bp (`kHYPE`) / -21.6 bp (`beHYPE`)** (negative today because LSTs trade at 7-day unstake discount; flips positive **immediately** if `kHYPE > +0.2 bp` over NAV on Ramses or `> +1.1 bp` on Nest!) | **$300k–$2M** when premium appears (`$105k/bp` combined `kHYPE` depth!) | **Needs `STEP_ROUTER_CALL` whitelist of stateless `WHYPE→NativeHYPE LST Adapter`** | Dormant during normal discount regimes; only triggers during short-`kHYPE` squeezes or large DEX buy imbalances | **$5 – $50/day** *(bursty; insurance route)* |
| **7** | **Felix CDP `feUSD` Atomic Redemption Arb + Zero-Capital Trove Liquidations** | **Redemption:** `executeMorphoFlashArb` (`USDC`/`USDT0`) → buy cheap `feUSD` (`Curve`/`HyperSwap`/`PrjX`) → `STEP_ROUTER_CALL` `CollateralRegistry.redeemCollateral()` (at $1 minus `52.22 bp`) → swap received `WHYPE`/`kHYPE`/`feUBTC` to loan token → repay. **Liquidation:** Zero-capital EOA call `TroveManager.liquidate(troveId)` (SP pays debt; caller takes gas comp + 0.5% coll) | `CollateralRegistry` `0x9de1e570...`; WHYPE TM `0x3100F4e7...`; `feUSD` `0x02c6a2fA...`; `Curve feUSD/USDe` `0xAA00BF...` | **Current redemption: -48 bp** (`feUSD ≈ $0.9995`, needs `< $0.9940` to clear `52.22 bp` live fee + swap fees); **Liquidation:** 0.5% coll + gas comp when `ICR < 135%` | **Redemption:** constrained by tiny `feUSD` DEX liquidity (~$60k total across pools); **Liquidation:** 117 active troves ($7.73M debt) | **Needs `STEP_ROUTER_CALL` whitelist** of `CollateralRegistry` (plus multi-collateral sweep adapter since `redeemCollateral` splits across branches) | Thin `feUSD` DEX pools limit redemption size; `baseRate` spikes rapidly on redemption; 80.6% SP coverage means liquidators only earn gas comp (not 5% SP bonus) | **$5 – $40/day** *(tail-event crash route)* |
| **8** | **HypurrFi Pooled Pyth-Pull Triggered Liquidations (Path C)** | *(Pre-step)* Push fresh Pyth VAA via `pyth.updatePriceFeeds(...)` → `executeAaveLiquidation` (`FLASH_MORPHO` 0 bp → `HypurrFi Pool` `0xceCcE0...`) → swap collateral → repay | HypurrFi Pool `0xceCcE0EB9DD2Ef7996e01e25DD70e461F918A14b`; stale Pyth feed `0x1d0E4EA6...` | **4%–6% net bonus** (after 50% protocol fee cut; **54h stale oracle** currently overprices WHYPE by **+5.3%** and USOL by **+46.9%**!) | **$2.05M total borrows** ($1.75M WHYPE, $91k USDT0, $49k USDXL, $39k UBTC) | Whitelist HypurrFi Pool; **UNVERIFIED** whether HypurrFi's Pyth adapter permits permissionless VAA push or uses a permissioned keeper | Pool is mostly frozen/winding down; 50% protocol fee halves net profit; if oracle updates are permissioned, cannot self-trigger | **$0 – $30/day** *(one-off cleanup if permissionless)* |

---

### 7.2 Non-Atomic Direction-Neutral Routes (Requires Working Capital / Hedged Inventory)

Because `CoreWriter` (`0x3333...`) is asynchronous with multi-second delays and LST unstaking takes 7 days, the **largest persistent edges in the Hyperliquid ecosystem are NON-ATOMIC** and require holding hedged inventory (already supported natively by APEX's HyperCore trading stack!):

1. **HyperCore Spot / Perp Order Book ↔ HyperEVM DEX Inventory Arbitrage (HIGHEST $/DAY OVERALL — Est. `$300 – $2,500+/day`)**
   - **Mechanics:** Hold two-sided inventory (`USDC` + `WHYPE` + `UBTC` + `UETH`) split across HyperCore and HyperEVM. Monitor `ProjectX WHYPE/USDC 5bp` (**$13.84M TVL, $52.9M/day volume**, `$2,674/bp` depth!), `KittenSwap Algebra WHYPE/USDC 5bp` ($1.02M), `Nest WHYPE/USDC`, `ProjectX/Nest UBTC/WHYPE`, and `Ramses UBTC/UETH` against HyperCore L2 order book (`0.16 bp` spread on HYPE/BTC!).
   - **Live Measurement:** At block `52,254,007`, `PrjX WHYPE/USDC 5bp` traded `+3.32 bp` vs HyperCore spot mid (and `KittenSwap` lagged by `18.6 bp` three minutes earlier during a 40 bp HYPE move!). Whenever `|EVM_pool_px - HC_bbo|` exceeds `pool_fee (5 bp) + HC_taker_fee (~2–3.5 bp, or 0–1 bp maker) = 7–8.5 bp`, execute the EVM swap AND hedge simultaneously on HyperCore spot/perp via API (zero directional exposure!).
   - **Rebalancing:** Periodically sweep excess `WHYPE` / `USDC` / `UBTC` / `UETH` between HyperEVM and HyperCore via the **0-fee system addresses** (`0x2222...2222`, `0x2000...00c5`, `CoreDepositWallet`) in **~1–2 seconds**!
   - **Why it beats atomic EVM-only arb:** `ProjectX WHYPE/USDC 5bp` alone does **$52.9M/day** of volume — the vast majority of that volume is HyperCore↔HyperEVM flow, whereas atomic EVM↔EVM arb only gets the residual lag on smaller secondary pools (`KittenSwap`, `Ramses`, `HyperSwap`).

2. **`kHYPE` (and `LHYPE`) Discount Buy → 7-Day Unstake Queue Carry (Delta-Neutral — Est. ~6–7% APY on deployed capital; `$100–$300/day` per `$1.5M` rolling capital)**
   - **Live Measurement:** Right now `kHYPE` trades at **-8.5 to -8.9 bp discount to protocol NAV** (`1.02785–1.02789` vs `StakingAccountant.kHYPEToHYPE = 1.028762`) across **$5.3M** of 0.1–1.0 bp pools (`Nest` $4.27M, `PrjX` $838k, `Ramses` $184k), and **`unstakeFeeRate = 0` on chain**!
   - **Mechanics:** Buy `kHYPE` at `-8.5 bp` on `Ramses`/`Nest`, immediately queue 7-day unstake via `Kinetiq StakingManager` (`withdrawalDelay = 604,800s`), and hedge 1:1 with short HYPE perp on HyperCore (capturing **+8.4 bp per ~8-day cycle ≈ +3.8% APR discount capture** + ~2.2% staking accrual while queued if applicable + perp funding!). Scales cleanly to `$500k–$2M+` with zero smart-contract race competition!

3. **Zero-Capital Felix CDP Liquidation Keeper (Non-Flash, Gas-Only — Est. `$5–$30/day` event-driven)**
   - Monitor the 117 active Felix Troves (`$7.73M` debt); whenever any Trove's `ICR < MCR` (135% on WHYPE), call `TroveManager.liquidate(troveId)` from a plain EOA to collect gas compensation + 0.5% collateral with zero flash loan or working capital.

---

## Executive Summary (10 Lines)

1. **Flash-loan liquidity is solved:** Morpho Blue (`0x68e37d...`, **0 bp**, already in Path A) holds ~$99.7M idle (`$60.7M kHYPE`, `$28.5M WHYPE`, `$4.6M USDC`, `$2.8M UBTC`, `$1.75M USDT0`), backed by HyperLend Pooled (`0x00A89d...`, **4 bp**, `$232.7M`, Path B/C); HypurrFi Pooled (`$3.75M`, 5 bp), HypurrFi Euler V2 EVK (`$0.82M`, 0 bp), and Balancer V3 (`$8k`, 0 bp) add little incremental capacity.
2. **Why the old 11-pool scan looked thin:** It missed native Circle `USDC` (`0xb883...`), `ProjectX WHYPE/USDC 5bp` (**$13.84M TVL, $52.9M/day vol**), `KittenSwap Algebra` (`$1.88M` TVL, `algebraSwapCallback`), `Ramses V3` (`$2.37M` TVL, `$7.16M/day` vol, `uniswapV3SwapCallback`), and `0.2 bp` `USDC/USDT0` bridge pools (`$194k/bp` depth on Ramses, `$104k/bp` on Nest).
3. **Immediate zero-code-change atomic arb unlock:** Simply whitelisting 8 verified `USDC`/`USDT0`/`kHYPE` pools across ProjectX, KittenSwap Algebra, Ramses V3, and Nest drops round-trip arb hurdles from **35 bp → 1.1–10.2 bp**; we observed **+8.6 bp net live** (`PrjX↔KittenSwap WHYPE/USDC 5bp`) and **+7.7 bp net live** (`3-hop WHYPE/USDT0/USDC`) during a 40 bp HYPE dip (~$50–$300/day).
4. **Top atomic zero-capital EV is Liquidations ($300–$2,200+/day lumpy):** **Morpho Blue** (`$63.0M` borrows, Path E, **0 bp flash fee, 0% protocol cut, 7.41%–12.68% LIF bonus** on $28.7M volatile markets) and **HyperLend Pooled** (`$132.5M` borrows, Path C w/ Morpho 0 bp flash, **4.5% eMode / 9%–18% standard net bonus**); both use RedStone push feeds (~230–935s).
5. **HypurrFi Pooled anomaly:** Only `$2.05M` borrows (frozen, 50% protocol fee cut), but its Pyth-backed WHYPE/USOL oracle (`0x1d0E4E...`) was **54 hours stale** (`$65.26` vs `$61.75` live WHYPE) — check if permissionless Pyth VAA push unlocks immediate liquidations.
6. **LST atomic arb status:** `kHYPE` (`1.02876` NAV), `beHYPE` (`1.02507`), and `LHYPE` (`1.03242`) currently trade at **-8.5 to -21 bp discounts** (making Mint→Sell negative today and Buy→Redeem 7-day non-atomic), while **`stHYPE`/`wstHYPE`** has **`19,996 HYPE` ($1.24M) instant Overseer redemption** + `0/1 bp` Valantis STEX keeping it within `±1 bp`.
7. **Executor v2 gap for LST mint/redeem:** `STEP_ROUTER_CALL` sends `msg.value = 0`, so `payable` minters (`kHYPE`, `stHYPE`, `beHYPE`) and native-HYPE redeemers (`Overseer`) require whitelisting a tiny stateless **WHYPE↔NativeHYPE Adapter** contract; also follow EIP-1167 clones in `inspectPool` for KittenSwap V3 & Hybra V4 (both use `uniswapV3SwapCallback`).
8. **Stablecoins & Felix CDP redemptions:** `feUSD` (`$7.73M` debt, 80.6% Stability Pool covered) has atomic `$1` redemption via `CollateralRegistry.redeemCollateral()` at **`52.22 bp` live fee**, dormant at `$0.9995` (`feUSD` must drop `< $0.994`); `USDT0` trades `-11.8 bp` vs `USDC` (useful as 0.2 bp bridge, no 1:1 PSM); `USDH` is sunset; `USDXL`/`USDHL`/`USDe`/`sUSDe` DEX pools are `< $35k`.
9. **HyperCore precompiles vs CoreWriter:** All 17 read precompiles (`0x0800`–`0x0810`: live `bbo`, `spotPx`, `oraclePx`, `markPx`, positions) work synchronously in 1 tx, **but** `CoreWriter` (`0x3333...`, 12 actions) is strictly asynchronous with a **multi-second on-chain delay** on orders — **atomic flash-loan → HyperCore order → repay is impossible**.
10. **Highest overall direction-neutral EV (non-atomic, ~$300–$2,500+/day):** Two-sided hedged inventory arbitrage between **HyperCore spot/perp (`0.16 bp` spread)** and **`ProjectX WHYPE/USDC 5bp` (`$52.9M/day` vol) + `KittenSwap`/`Ramses`/`Nest`**, rebalanced in ~1–2s at **0 fee** via system addresses (`0x2222...2222`, `0x2000...`), paired with delta-hedged `kHYPE` 7-day unstake carry (`+8.4 bp/cycle`).

