# Global Zero-Capital Extraction & Multi-Chain Venue Playbook

> **Permanent Master Strategy & Venue Reference — Verified 2026-11-27**
> **Data Basis:** Live DefiLlama TVL/DEX/borrow snapshots, direct chain RPC probes, Morpho GraphQL market books, and Chainlink SVR deployment checks (R1 & R2, 2026-11-27).
> **Governance & Safety Posture:** Pure **Lane A** strategy & operations document. Every live deployment, adapter edit (`contracts/`, `mev_bot/`), RPC budget increase, or arming switch remains **DISARMED** (`APEX_DEPLOY_ARMED=0`, `APEX_MEV_LIVE_ARMED=0`, `state/mainnet/ARMED` absent, `0/21` OMS switches) until an isolated **Lane B** worktree PR passes 100% green `Fast Gate` and receives **explicit owner sign-off**.

**Canonical Repo References:**
- Sealed Executor Contract: [`contracts/ApexAtomicFlashExecutor.sol`](../contracts/ApexAtomicFlashExecutor.sol)
- Cryptographic Launch Seal: [`mev_bot/launch_lock.json`](../mev_bot/launch_lock.json)
- Monday Baseline Launch Guide: [`docs/MONDAY_ZERO_CAPITAL_LAUNCH.md`](MONDAY_ZERO_CAPITAL_LAUNCH.md)
- Funded Mainnet Runbook (Track 2 — Strictly Isolated): [`docs/TUESDAY_GO_LIVE_RUNBOOK.md`](TUESDAY_GO_LIVE_RUNBOOK.md)
- HyperEVM Empirical Studies (Tracks A–G): [`docs/research/mev/README.md`](research/mev/README.md)
- Two-Lane Operating Standard: [`AGENTS.md`](../AGENTS.md)

---

## 1. Executive Summary & Sealed `ApexAtomicFlashExecutor.sol` Compatibility Matrix

### Core Strategic Thesis

APEX's zero-capital extraction engine captures **atomic, `$0`-principal profit** (flash-loan / flash-swap arbitrage, lending liquidations, instant-unstake LST parity, and permissionless keeper auctions) while **sweeping 100% of net proceeds to a cold treasury on the same transaction**. Worst-case capital at risk on any single venue is strictly bounded to the hot operator's gas float (`<= $100` Day-1 DR1 cap).

Rather than fighting `9.5–10/10` co-located institutional searchers on Ethereum, Base, Arbitrum, or BNB core DEX arbitrage (where Chainlink SVR and PBS builders already capture `80–95%+` of MEV/OEV), APEX deploys **the exact same sealed v2 bytecode** across high-fragmentation, non-SVR EVM chains first, pairs it with **zero-contract Sui Programmable Transaction Blocks (PTBs)** to solve the EVM quiet-day cashflow trough, layers **Tier-2 steady quiet-day earners**, and reserves **Phase-2 v3 Solidity** (`UniV4` + `SVR/Atlas` + `Aave V4`) for the highest-TVL next-wave venues (`Monad`, `Robinhood Chain`, `Arc`, `Ink`).

### Sealed Contract Verification & Chain-Agnostic Guarantees

| Property | Verified Value / Guarantee |
|---|---|
| **Contract** | `ApexAtomicFlashExecutor` (v2), `pragma solidity ^0.8.24` (compiled with pinned `solc 0.8.39`) |
| **Sealed Bytecode SHA-256** | `776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642` (`15/15` files locked in `mev_bot/launch_lock.json`) |
| **Source SHA-256** | `83718c4da2b6530e0a7f1d04522e84f5c161d619242812c637e98c3f99fb2e79` |
| **Chain Portability** | **100% chain-agnostic** — zero hardcoded `block.chainid`, zero hardcoded pool/token/lender addresses; all targets injected via constructor `initialWhitelist` or cold-owner `setWhitelistedBatch` |
| **On-Chain Safety Invariants (`I1–I5`)** | `I1`: profit token balance `>= before + minProfit` (`minProfit > 0`); `I2`: zero balance decrease on any touched token; `I3`: strict callback caller + kind + `keccak256(data)` + single-use + approval reset to `0`; `I4`: bounded step callback payment; `I5`: contiguous `tokenIn -> tokenOut` swap chain |
| **Custody & Sweep** | 4-wallet separation (`owner` cold, `treasury` cold, `operator` hot `execute*`/`pause()` only, `deployer` ephemeral). Profit auto-sweeps to cold `treasury` at end of every winning tx (`0` idle balance held in contract) |
| **Zero-Cost Exact Simulation** | Passing `minProfit = type(uint256).max` via `eth_call` reverts with `InsufficientProfit(actualProfit, minProfit)` to return exact net profit at size without broadcasting |

### Drop-In Execution Paths A–E (Zero Solidity Edits Required)

| Path / Step | Entrypoint / Constant | Mechanism & Protocol Coverage | Callback / Selector | Flash Fee |
|---|---|---|---|---|
| **Path A** | `executeMorphoFlashArb` | Morpho Blue flash loan -> multi-hop swap steps -> repay + sweep | `onMorphoFlashLoan` | **`0 bp`** |
| **Path B** | `executeAaveFlashArb` | Aave V3 & exact V3 forks (`flashLoanSimple`) -> swap steps -> repay + sweep | `executeOperation` | Pool premium (e.g. `5 bp`) |
| **Path C** | `executeAaveLiquidation` | Flash-borrow debt (`FLASH_MORPHO = 1` at `0 bp` or `FLASH_AAVE = 2`) -> Aave V3 / V3-fork `liquidationCall` (`receiveAToken=false`) -> `swapBackSteps` (`collateral -> debt`) -> repay + sweep | `onMorphoFlashLoan` or `executeOperation` | `0 bp` (Morpho) or Aave premium |
| **Path D** | `executeV3FlashArb` | Direct exact-output concentrated-liquidity flash swap (`IConcentratedPool.swap`, `0x128acb08`) across **Uniswap V3**, **Algebra V1.9/Integral**, **PancakeSwap V3**, and **HyperSwap V3** (`0xfa85398b`) | `uniswapV3SwapCallback`, `algebraSwapCallback`, `pancakeV3SwapCallback`, `hyperswapV3SwapCallback` | Pool swap fee |
| **Path E** | `executeMorphoLiquidation` | Direct Morpho Blue `liquidate` with callback (no flash loan required: receives seized collateral first, swaps to `loanToken`, approves exact `repaidAssets`) | `onMorphoLiquidate` | **`0 bp`** |
| **Direct Pool Steps** | `STEP_V3_POOL = 1`, `STEP_ALGEBRA_POOL = 2` | Direct pool `swap()` hops inside any Path A–E plan with bounded callback pay and zero router overhead | Same 4 direct pool callbacks | Pool fee |
| **Generic Router Step** | `STEP_ROUTER_CALL = 3` | Whitelisted **non-Permit2 ERC-20 router** call with exact `amountIn` approval -> `target.call(callData)` -> immediate approval reset to `0`. Unlocks LFJ/DLMM, Pharaoh DLMM, Curve, Solidly/Velodrome/Ramses forks without Solidity changes | Standard ERC-20 `transferFrom` (non-Permit2) | Router / pool fee |

### Phase-2 v3 Solidity Upgrade Scope (`ApexAtomicFlashExecutorV3` — Separate Lane B Audit)

Sealed v2 stays **untouched** for HyperEVM + Tier-1 EVM deployments. A separate, cleanly audited **v3** contract unlocks next-generation protocols that use singleton flash accounting or native OEV auction callbacks:

1. **Uniswap V4 `unlockCallback` (`PoolManager.unlock`):** Required for UniV4-dominant venues (notably Robinhood Chain `$187M/d` UniV4, Monad, Arc) where pools live inside a single `PoolManager` singleton rather than per-pool V3 contracts.
2. **Chainlink SVR / FastLane Atlas OEV Solver Adapter (+ RedStone Atom `payBid`):** Required to bid directly inside same-tx oracle-update auctions (capturing the `80–90%` OEV liquidation flow unreachable by public N+1 keepers on HyperEVM and SVR-enabled chains).
3. **Aave V4 Hub/Spoke Adapter:** Supports Aave V4's unified Liquidity Hub / Spoke liquidation and flash-accounting primitives as early V4 deployments scale.

---

## 2. Tier-1 Zero-Solidity-Edit EVM Expansion Stack (`$0` Collateral)

Every venue below executes on the **identical sealed v2 bytecode (`776128b7...`)** with **zero contract changes** — requiring only per-chain RPC provisioning, verified whitelist addresses, off-chain scanner configuration, and a dedicated 4-wallet deployment.

### Master Tier-1 EVM Comparison Matrix (Verified 2026-11-27)

| Rank & Timing | Chain (`ID`) | TVL | 30d-Avg DEX Vol | Borrow Book | Block Time | Avg Tx Gas | OEV / SVR Posture | Drop-In Paths | Monthly Infra | Eng Effort | Expected Daily Mean | Crash-Day Spike |
|---|---|---:|---:|---|---:|---:|---|---|---:|---:|---:|---:|
| **Baseline (`Mon 2026-11-30`)** | **HyperEVM** (`999`) | `$2.27B` | `~$70M+/d` | `$176M+` (`HyperLend $136.6M`, `Morpho $37.9M+`, `Felix feUSD $19.4M`) | `1.00s` | `$0.0094` | RedStone Atom takes 80–90% liqs; 10–20% N+1 tail open | **A, B, C, D, E** | `$69–$73/mo` (`$171–$211` launch all-in) | Ready (sealed) | **`$70–$190/d`** | **`$800–$30k`** |
| **#1 (`Week 1`)** | **Avalanche C-Chain** (`43114`) | `$435.4M` | `$71.2M/d` | `$115.5M` volatile Aave V3 | `1.05s` | `$0.0227` | **Pure public PGA (NO PBS/Flashblocks); Chainlink SVR NOT LIVE** | **B, C, D** + `STEP_ROUTER_CALL` | `$120–$220/mo` | `3–4d` | **`$65–$155/d`** | **`$1.2k–$6k+`** |
| **#2 (`Week 1–2`)** | **X Layer** (`196`, OKX) | `$256.7M` | `$38.9M/d` (`$18.3M` UniV3) | `$74.3M` Aave V3 + `$15.3M` Morpho Blue | Fast L2 | `$0.0008` | **NO Chainlink SVR**; 0-bp Morpho flash available | **A, B, C, D, E** (all 5) | `$100–$180/mo` (HK/SG VPS) | `3–4d` | **`$45–$120/d`** | **`$600–$3.5k`** |
| **#3 (`Week 2`)** | **Flare** (`14`) | `$130M` | Fragmented (`SparkDEX` + `Enosys`) | `$17.3M` volatile FXRP/WFLR Morpho Blue | Fast L1 | `$0.0012` | **Enshrined FTSOv2 = `0%` OEV leakage**; `2.5/10` comp | **A, D, E** | `$60–$100/mo` | `2–3d` | **`$20–$55/d`** | **`$300–$1.5k`** |
| **#4 (`Week 2–3`)** | **Plasma** (`9745`) | `$385.8M` | Passive only (no arb) | `$425M` Aave V3 (`sUSDe`/`USDe` loops) | Fast EVM | `~$0.0000` | **NO Chainlink SVR**; passive watchdog ONLY | **B, C** (liq watchdog) | `$50–$90/mo` | `1–2d` | **`$0–$5/d`** quiet | **`$1.5k–$12k+`** |
| **#5 (`Week 3`)** | **Polygon PoS** (`137`) | `$596.5M` | `$65–$95M/d` (non-Polymarket AMM) | `$49.9M` Aave V3 | `~2.0s` | Sub-cent | **SVR NOT LIVE**; FastLane PFL partial auction tax | **B, C, D** + `STEP_ROUTER_CALL` | `$150–$250/mo` | `3–4d` | **`$35–$95/d`** | Event-driven |
| **Tier-1 EVM Subtotal** | **6 EVM Venues** | **`$4.07B`** | **`$245M–$275M+/d`** | **`$873M+`** | — | — | **0–partial OEV tax across expansions** | **100% sealed v2** | **`$549–$913/mo`** | **`12–17d`** | **`$235–$620/d`** | **`$4.4k–$53k+`** |

### Per-Venue Execution Cards

#### Baseline (`Mon 2026-11-30`): HyperEVM (`999`)
- **Edge & Surface:** `$2.27B` TVL, `~$70M+/d` DEX flow, `$176M+` borrow book (`HyperLend $136.6M`, `Morpho $37.9M+`, `Felix CDP feUSD $19.4M`), `1.00s` small blocks, `$0.0094/tx` gas.
- **Launch Configuration:** Execute exact weekend-to-Monday procedure in [`docs/MONDAY_ZERO_CAPITAL_LAUNCH.md`](MONDAY_ZERO_CAPITAL_LAUNCH.md) (`$171–$211` all-in launch budget: Tokyo `ap-northeast-1` VPS `$20–$24/mo` + private RPC `$49/mo` + `1.55–2.10 HYPE` separated deployer/operator gas float).
- **Expected Profile:** `$70–$190/d` long-run mean (`$800–$30k` crash days). Quiet days can print `$0` to tens of dollars while RedStone Atom captures 80–90% of liquidations; do not confuse quiet-day dispersion with breakage.
- **Immediate Week-2 Follow-On (Separate Lane B PRs):** Add Felix CDP (`feUSD`) zero-capital `TroveManager.liquidate` keeper and evaluate RedStone Atom solver onboarding once Monday soak telemetry clears.

#### #1 Expansion (`Week 1`): Avalanche C-Chain (`43114`)
- **Why #1 First:** Best immediate risk-adjusted EVM expansion outside HyperEVM. Combines **`$435.4M` TVL**, **`$71.2M/d` 30d-avg fragmented DEX volume** across **Pharaoh V3/DLMM**, **Uniswap V3**, and **LFJ** (Trader Joe Liquidity Book), and **`$115.5M` volatile Aave V3 debt**.
- **Microstructure Advantage:** **Pure public `1.05s` Priority Gas Auction (PGA)** with **NO PBS / NO Flashblocks**, and **Chainlink SVR is NOT YET LIVE** — meaning 100% of Aave V3 liquidation bonuses remain directly accessible to fast public keepers.
- **Execution Paths:** Path B/C (`executeAaveFlashArb` / `executeAaveLiquidation`) + Path D (`STEP_V3_POOL` / `STEP_ALGEBRA_POOL` for Pharaoh V3 & UniV3) + `STEP_ROUTER_CALL = 3` for non-Permit2 LFJ/DLMM hops.
- **Budget & Return:** `$0.0227/tx` gas | `$120–$220/mo` dedicated low-latency Avalanche RPC + VPS | `3–4d` off-chain engineering -> **`$65–$155/d` mean** (**`$1.2k–$6k+` crash days**).

#### #2 Expansion (`Week 1–2`): X Layer (`196`, OKX)
- **Why #2:** Rare venue where **all 5 sealed paths (A–E)** drop in immediately with **zero Solidity edits**. **`$256.7M` TVL**, **`$38.9M/d` 30d-avg DEX volume** (including **`$18.3M` Uniswap V3** direct callbacks), **`$74.3M` Aave V3**, and **`$15.3M` Morpho Blue** (giving `0 bp` flash-loan financing for both DEX arbitrage and Aave V3 liquidations).
- **Microstructure Advantage:** **NO Chainlink SVR**, ultra-cheap **`$0.0008/tx`** gas, and APAC-centric OKX retail flow cleanly served from an **HK / Singapore VPS**.
- **Budget & Return:** `$100–$180/mo` HK/SG VPS + private X Layer RPC | `3–4d` off-chain engineering -> **`$45–$120/d` mean** (**`$600–$3.5k` crash days**).

#### #3 Expansion (`Week 2`): Flare (`14`)
- **Why #3:** Cleanest uncontested OEV surface on any active EVM chain (`2.5/10` competition). **`$130M` TVL** with **`$17.3M` volatile `FXRP`/`WFLR` Morpho Blue debt** priced by Flare's **enshrined FTSOv2 protocol oracle = `0%` OEV leakage** (no Chainlink SVR, no RedStone Atom auction tax).
- **Execution Paths:** Path A (`executeMorphoFlashArb`), Path E (`executeMorphoLiquidation` with `0 bp` `onMorphoLiquidate` callback), and Path D direct callbacks across **SparkDEX (Algebra — `algebraSwapCallback`)** and **Enosys V3 (`uniswapV3SwapCallback`)**.
- **Budget & Return:** `$0.0012/tx` gas | `$60–$100/mo` infra | `2–3d` engineering -> **`$20–$55/d` mean** (**`$300–$1.5k` crash days**).

#### #4 Expansion (`Week 2–3`): Plasma (`9745`) — Passive Crash-Convexity Watchdog ONLY
- **Why Strictly Passive:** **`$385.8M` TVL** and an oversized **`$425M` Aave V3 borrow book** with **NO Chainlink SVR** and **`~$0.0000/tx` gas**. However, the book is overwhelmingly **`sUSDe` / `USDe` E-Mode carry loops**, which produce **`$0–$5/d`** on quiet days.
- **Disciplined Operating Rule:** **Do NOT build a DEX arbitrage engine on Plasma.** Run strictly as a lightweight **`$50–$90/mo` passive crash-convexity watchdog** monitoring E-Mode health factors, `sUSDe`/`USDe` peg spread, and borrow-rate spikes to fire atomic Path C (`executeAaveLiquidation`) when funding inversion or stablecoin stress cascades hit.
- **Budget & Return:** `$50–$90/mo` infra | `1–2d` watchdog setup -> **`$0–$5/d` quiet** / **`$1.5k–$12k+` stress-day bonuses** (asymmetric tail option).

#### #5 Expansion (`Week 3`): Polygon PoS (`137`)
- **Edge & Caveat:** **`$596.5M` TVL**, **`$65–$95M/d` non-Polymarket AMM volume**, and **`$49.9M` Aave V3** borrows. **Chainlink SVR is NOT live**, though **FastLane PFL** levies a partial OEV/backrun tax on heavily contested flows. Target fragmented long-tail AMM pairs and uncaptured Aave V3 liquidations where PFL coverage is incomplete.
- **Budget & Return:** `$150–$250/mo` infra | `3–4d` engineering -> **`$35–$95/d` mean**.

---

## 3. Tier-1 Non-EVM Zero-Contract Expansion (`Week 2–3`): Sui PTBs

### Why Sui Programmable Transaction Blocks (PTBs) Are the Highest-Leverage Companion to EVM

EVM lending/DEX extraction is inherently lumpy (modest quiet days, explosive crash days). **Sui solves both quiet-day cashflow and engineering velocity simultaneously:**

1. **Zero Move Contract Deployment & Zero Smart-Contract Audit:** Sui PTBs allow the off-chain bot to compose up to 1,024 Move calls (`flash_borrow -> liquidate / unstake / swap -> flash_repay -> assert_min_profit -> transfer_to_cold_treasury`) atomically in a single native transaction block. If the final profit check fails, the entire PTB aborts atomically at sub-cent gas cost.
2. **`0%` DeepBook V3 Flash Loans:** DeepBook V3 provides native `0%` fee flash loans with deep central-limit order-book liquidity (`SUI/USDC`, LST pairs, majors) directly composable inside any PTB.
3. **Daily Quiet-Day Cashflow Engine (Two-Way Instant-Unstake LST Arbitrage):**
   - Continuous two-way parity arbitrage across **`SpringSui` (`sSUI`, `$46M`)**, **`Haedal` (`haSUI`, `$24M`)**, and **`AlphaFi` (`stSUI`)** leveraging **`0.01%` (1 bp)** instant-unstake / mint fees against DEX AMMs and DeepBook V3 order books.
   - Delivers an estimated **`$20/d` quiet-day median** independent of crypto volatility — paying for Sui's entire monthly infrastructure from quiet-day flow alone.
4. **Substantial Liquidation Surface (`$181M+` Lending + `$24.5M` CDP):**

| Sui Lending / CDP Protocol | Verified Borrow / Debt Book (2026-11-27) | Extraction Mechanism (Atomic PTB) |
|---|---:|---|
| **Current** | `$64.2M` | DeepBook V3 `0%` flash borrow -> liquidate -> swap collateral -> repay + cold sweep |
| **Suilend** | `$59.7M` | DeepBook V3 `0%` flash borrow -> liquidate -> swap collateral -> repay + cold sweep |
| **NAVI** | `$45.6M` | DeepBook V3 `0%` flash borrow -> liquidate -> swap collateral -> repay + cold sweep |
| **Fluid Sui** | `$10.0M` | DeepBook V3 `0%` flash borrow -> liquidate -> swap collateral -> repay + cold sweep |
| **Bucket V2** | `$24.5M` | CDP vault liquidation / stability-pool & collateral arb inside PTB |
| **LST Instant-Unstake Surface** | `sSUI $46M`, `haSUI $24M`, `stSUI` (`0.01%` fee) | Two-way mint / instant-unstake vs DEX/DeepBook parity arb |

### Sui Operational Economics & Custody

- **Infra Budget:** **`$50–$150/mo`** (dedicated Sui fullnode / low-latency RPC + checkpoint stream).
- **Competition Level:** **`4.5–5.0 / 10`** (far below Ethereum/Arbitrum/Base `9.5–10/10` and Solana Jito).
- **Expected Return:** **`$110–$265/d` combined mean** (**`$20/d` quiet median**, **`$2k–$15k` crash days**).
- **Custody Parity:** Mirror the EVM zero-trust model — hot operator key holds only SUI gas float (`<= $100` Day-1 cap); every PTB appends a final `TransferObjects` profit sweep directly to a **cold Sui treasury address** (zero cold keys on host).

---

## 4. Tier-2 Steady Quiet-Day Earners & Phase-2 v3 Unlocks (`Weeks 2–4`)

### 4.1 Tier-2 Steady Quiet-Day Earners (Smooths Cashflow Curve)

| Strategy / Venue | Surface Verified (2026-11-27) | Mechanics (`$0` Principal) | Infra / Ops Footprint | Expected Return |
|---|---|---|---|---|
| **Curve `LlamaLend` V1/V2** (Arbitrum + non-blue-chip ETH) | **`$57M` borrows** | Long-tail **LLAMMA soft-liquidation arbitrage** inside active AMM bands where large ETH searchers ignore smaller collateral markets; flash-funded atomic band buys + instant DEX unwind | Existing Arbitrum/ETH read RPC (`$30–$80/mo` incremental) | **`$15/d` quiet median** / **`$40–$95/d` mean** |
| **Avantis (Base)** Perp Keeper | Permissionless perp book | Zero-collateral permissionless **perp liquidation & TP/SL execution keeper** collecting fixed execution fees + liquidation bounties | **`$30–$80/mo`** Base WS RPC + lightweight keeper | **`$20–$55/d` mean** |
| **Euler V2 `FeeFlowController`** (Multi-chain) | Multi-chain Euler V2 vaults | Automated **reverse Dutch-auction buyer** of accumulated protocol fee baskets; flash-borrow payment asset, buy basket when auction price crosses net DEX liquidation value, sweep profit | Piggybacks on existing EVM RPCs (`$0–$40/mo`) | **`$15–$40/d` mean** |
| **Monad Pendle V2** PT/YT/SY Parity | **`$125.7M`** Pendle V2 liquidity | Deterministic yield-token parity arbitrage (`1 SY = 1 PT + 1 YT`, AMM implied-rate dislocations vs SY mint/redeem and underlying yield tokens) | Monad RPC (`$50–$120/mo`) | **`$30–$75/d` mean** |

### 4.2 Phase-2 v3 Solidity Upgrade Unlocks (`Weeks 4+`)

Once Tier-1 EVM + Sui PTBs are live and printing realized treasury sweeps, build and audit **`ApexAtomicFlashExecutorV3`** in an isolated **Lane B** worktree (`UniV4 unlockCallback` + `Chainlink/FastLane Atlas SVR Solver` + `Aave V4 Hub/Spoke`) to unlock four high-TVL institutional venues:

| Target Venue | Verified Metrics (2026-11-27) | v3 Feature Required | Bond / Special Gate | Strategic Priority |
|---|---|---|---|---|
| **Monad** | **`$690M` TVL**, **`$403M–$662M` borrow book** | `UniV4 unlockCallback` + `SVR/Atlas` solver + lending adapters | **`$104` MON bond** (low-cost solver/staking bond) | **#1 Phase-2 Target** (massive fresh lending book + Pendle V2 synergy) |
| **Robinhood Chain** | **`$986M` TVL**, **`$187M/d` Uniswap V4** | **`UniV4 unlockCallback`** (mandatory for PoolManager singleton) | Dedicated low-latency RPC + sequencer feed | **#2 Phase-2 Target** (high retail flow density) |
| **Arc** | **`$592M` TVL**, **`$106M` `cirBTC`** | `UniV4 unlockCallback` + lending/BTC-collateral liquidation paths | Dedicated RPC + collateral route verification | **#3 Phase-2 Target** (concentrated BTC collateral liquidations) |
| **Ink** (Kraken L2) | **`$293M` Tydro** | `SVR/Atlas` solver + Aave/Tydro liquidation adapter | Dedicated L2 sequencer/RPC feed | **#4 Phase-2 Target** (clean exchange-backed borrow book) |

*(Note: Phase-2 v3 also upgrades **HyperEVM (`999`)** with a **RedStone Atom `payBid`** callback adapter to compete for the 80–90% OEV share currently bypassing public N+1 keepers.)*

---

## 5. Verified Late-2026 Graveyard & Do-Not-Build Disqualification List

**Institutional Discipline Rule:** Every week wasted on a dead protocol, collapsed alt-chain, or capital-trapped venue directly delays compounding on Tier-1 winners. Do **not** open research sprints or build connectors for any item below without fresh on-chain evidence overturning its disqualification status.

### 5.1 Retired, Hacked, or Shut-Down Protocols (Hard Kill)

| Protocol | Disqualification Basis (Verified 2026-11-27) | Action |
|---|---|---|
| **Pyth Express Relay** | **Retired July 2026** (`OP-PIP-124`) | Hard kill — remove from all solver roadmaps |
| **Drift** | **`$285M` April 2026 hack** | Hard kill — impaired liquidity & counterparty risk |
| **zkLend** | **Shut down** | Hard kill |
| **Synthetix V3** | Deprecated / non-viable extraction surface | Hard kill |
| **Nerite / Quill / Orki / Ebisu** | Defunct / drained Liquity-fork CDPs | Hard kill |

### 5.2 Collapsed 2025 Alt-Chains (`<$27M` TVL or Paywalled — Insufficient Fee Pie)

| Chain | Verified TVL (2026-11-27) | Disqualification Reason |
|---|---:|---|
| **Scroll** | `$5.1M` | Sub-scale TVL; zero viable arb/liq fee pie |
| **MegaETH** | `$8.1M` | Sub-scale TVL **+ Proximity Seats paywall** |
| **Soneium** | `$9.2M` | Sub-scale TVL |
| **Sonic** | `$10.9M` | Collapsed 2025 liquidity |
| **Linea** | `$17.5M` | Sub-scale TVL vs gas/infra cost |
| **Sei** | `$19.4M` | Collapsed liquidity |
| **Unichain** | `$20.8M` | Sub-scale TVL + UniV4/MEV-tax friction |
| **Berachain** | `$27.0M` | Collapsed 2025 TVL |
| **Katana** | `$29.0M` | Sub-scale TVL vs Tier-1 EVM alternatives |
| **Aptos** | `$37.0M` | Thin lending/arb pie dominated by Sui (`$181M+` borrows, `0%` DeepBook flash, zero-contract PTBs) |

### 5.3 Saturated, Whitelisted, KYB-Gated, or Non-Zero-Capital Traps

| Venue / Category | Disqualification Reason | Re-Entry Condition (If Any) |
|---|---|---|
| **Ethereum / Base / Arbitrum / BNB Core DEX Arb** | `9.5–10/10` competition + Chainlink SVR OEV capture + `$1,000+/mo` co-located node/builder stack | **Do not enter core arb.** Only run isolated Tier-2 niches (Curve LlamaLend long-tail, Avantis keeper) |
| **Solana Jito MEV** | High fixed burn (**`$600–$1,500/mo`** Yellowstone gRPC + ShredStream) + intense latency race | **DEFER — Self-Funded Gate Only:** Unlock ONLY after EVM + Sui realized cold-treasury profit sustains `>= 3×` monthly Solana infra burn |
| **CoW Protocol Solver** | Requires **`$500k+` solver bond** | Violates `$0` capital mandate |
| **1inch Fusion+** | **KYB-gated** resolver whitelist | Violates permissionless zero-capital launch |
| **Across / Mayan / LI.FI Relayers** | Require **`$10k–$50k+` cross-chain float** + reorg/inventory risk | Violates `$0` atomic mandate |
| **GMX V2 / Ostium / Jupiter Perps / Gains / Lighter / Paradex / dYdX** | Whitelisted or fully internalized liquidation & keeper engines | No permissionless extraction edge |
| **Morpho `PublicAllocator`** | **`$0` bounty** (reallocation pays no keeper reward) | Never build |
| **Beefy / Yearn Vault Harvests** | Internalized keepers / negative EV net of gas | Never build |
| **USDe / USD0 Primary Mint/Redeem** | **KYB-gated** institutional whitelist only | Secondary-market depeg/liquidation watch only (e.g. Plasma watchdog) |

---

## 6. Concrete 30-Day Execution Calendar, Budgets, Soak Criteria & Governance Gates

### 6.1 Week-by-Week Execution Calendar (`2026-11-30` to `2026-12-29`)

| Window | Primary Deliverables | Incremental Monthly Infra | Target Venues Moving to Live / Soak | Governance / Lane |
|---|---|---:|---|---|
| **Week 1** (`Mon 11-30 -> Sun 12-06`) | 1. **Mon 11-30:** Deploy & arm **HyperEVM (`999`)** baseline per [`MONDAY_ZERO_CAPITAL_LAUNCH.md`](MONDAY_ZERO_CAPITAL_LAUNCH.md) (`$171–$211` launch all-in).<br>2. **Tue–Fri:** Build off-chain **Avalanche C-Chain (`43114`)** scanner (Pharaoh V3/DLMM + UniV3 + LFJ + `$115.5M` Aave V3) & start 24–48 h dry-run soak (`3–4d` eng).<br>3. **Sat–Sun:** Provision HK/SG VPS & begin **X Layer (`196`)** Aave V3 + Morpho Blue + UniV3 config. | `$189–$293/mo` (`HyperEVM $69–$73` + `Avalanche $120–$220`) | **HyperEVM LIVE**; **Avalanche SOAK** | Lane A scanners -> isolated Lane B PRs + owner sign-off for each deploy |
| **Week 2** (`Mon 12-07 -> Sun 12-13`) | 1. Promote **Avalanche (`43114`)** to live (if all 5 soak gates PASS; same sealed v2 bytecode).<br>2. Complete **X Layer (`196`)** 24–48 h soak & promote (`3–4d` total eng).<br>3. Build & soak **Flare (`14`)** (`$17.3M` Morpho Blue + SparkDEX Algebra + Enosys V3; `2–3d` eng).<br>4. Build **Sui PTB Engine** Phase A: DeepBook V3 `0%` flash + `SpringSui`/`Haedal`/`AlphaFi` instant-unstake LST arb (immediate **`$20/d` quiet median**), followed by `Current`/`Suilend`/`NAVI`/`Fluid`/`Bucket V2` liquidations.<br>5. Launch **Avantis (Base)** permissionless keeper (`$30–$80/mo`). | `+$240–$510/mo` (`X Layer $100–$180` + `Flare $60–$100` + `Sui $50–$150` + `Avantis $30–$80`) | **Avalanche + X Layer + Avantis LIVE**; **Flare + Sui PTBs SOAK** | Separate Lane B PR + owner deploy approval per chain; Sui PTB dry-run gate |
| **Week 3** (`Mon 12-14 -> Sun 12-20`) | 1. Promote **Flare (`14`)** and **Sui PTBs** (`LST arb + liquidations`) to live.<br>2. Deploy **Plasma (`9745`)** strictly as **`$50–$90/mo` passive crash-convexity watchdog** (NO DEX arb; `$425M` Aave V3 `sUSDe`/`USDe` stress trigger).<br>3. Build & soak **Polygon PoS (`137`)** non-Polymarket AMM + `$49.9M` Aave V3 scanner (`$150–$250/mo`).<br>4. Add **Tier-2 steady earners:** **Curve `LlamaLend` V1/V2** long-tail arb (`$57M` borr) + **Euler V2 `FeeFlowController`** multi-chain Dutch-auction buyer.<br>5. Ship HyperEVM **Felix CDP (`feUSD`)** keeper & evaluate **RedStone Atom** solver onboarding (Lane B PRs). | `+$230–$460/mo` (`Plasma $50–$90` + `Polygon $150–$250` + `LlamaLend/Euler $30–$120`) | **Flare + Sui + Plasma Watchdog + LlamaLend + Euler LIVE**; **Polygon SOAK** | 14-day ROI review on HyperEVM + Avalanche; kill/tune underperformers |
| **Week 4** (`Mon 12-21 -> Tue 12-29`) | 1. Promote **Polygon PoS (`137`)** to live + deploy **Monad Pendle V2 (`$125.7M`)** PT/YT/SY parity arb.<br>2. Freeze, test, and audit **Phase-2 `ApexAtomicFlashExecutorV3`** (`UniV4 unlockCallback` + `Chainlink/FastLane Atlas SVR Solver` + `Aave V4 Hub/Spoke`) in dedicated Lane B worktree.<br>3. Stage v3 dry-run connectors for **Monad (`$690M` TVL, `$104` MON bond)**, **Robinhood Chain (`$986M` TVL, `$187M/d` UniV4)**, **Arc (`$592M` TVL, `$106M` `cirBTC`)**, and **Ink (`$293M` Tydro)**.<br>4. **Day-30 Capital & Solana Gate:** Audit cold-treasury realized PnL across all live venues. Unlock **Solana Jito** (`$600–$1,500/mo`) ONLY if realized monthly net sweep `>= 3×` Solana infra burn. | `+$50–$120/mo` (`Monad RPC` + `$104` one-time MON bond when v3 ready) | **Polygon + Monad Pendle LIVE**; **v3 Audit Complete** | Dedicated external review + owner sign-off for v3 bytecode seal |

### 6.2 Cumulative Budget & Revenue Roll-Up (Honest Range & Dispersion View)

| Stack Layer | Monthly Recurring Infra | One-Time Gas / Bond Float | Expected Quiet-Day Floor | Expected Daily Mean | Crash-Day Convexity |
|---|---:|---:|---:|---:|---:|
| **Tier-1 EVM (6 Chains, Sealed v2)** | `$549–$913/mo` | `~$250–$600` (gas floats across 6 chains, capped `<= $100/chain` Day-1) | `$0–$40/d` (lumpy) | `$235–$620/d` | `$4.4k–$53k+` |
| **Tier-1 Non-EVM (Sui PTBs)** | `$50–$150/mo` | `~$50–$100` SUI gas float | **`~$20/d` median** (LST arb) | `$110–$265/d` | `$2k–$15k` |
| **Tier-2 Steady Earners** (`LlamaLend` + `Avantis` + `Euler` + `Monad Pendle`) | `$110–$320/mo` | `~$100–$200` gas floats | **`~$35–$60/d` median** | `$105–$265/d` | Moderate |
| **Total Pre-v3 Stack (Month 1 End)** | **`$709–$1,383/mo`** | **`~$400–$900` gas float (`$0` collateral)** | **`~$55–$120/d`** | **`$450–$1,150/d`**\* | **`$6.4k–$68k+`** |

*\*Arithmetic sum of per-venue expected ranges. Realized portfolio capture scales with block-to-sim latency, volatility regime, and sequential execution discipline; do not launch a new venue until the preceding venue is operationally quiet and stable.*

### 6.3 Mandatory Go/No-Go Dry-Run Soak Criteria (Every Venue Must Pass All 6 Before Live Arming)

No venue transitions from dry-run to `APEX_MEV_LIVE_ARMED=1` (or live Sui PTB submission) until **all 6 gates** record `PASS` over a continuous **24–48 hour soak**:

| # | Gate | Metric / Verification Command | Mandatory PASS Threshold |
|---|---|---|---|
| **1** | **Bytecode / Atomic Safety Seal** | EVM: `node mev_bot/verify_launch_lock.mjs --require-artifact` + deployed bytecode SHA-256 `776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642`. Sui: PTB `sui_dryRunTransactionBlock` balance-change assertion | **`15/15` lock verified** + exact runtime bytecode match (or strict positive treasury delta on Sui) |
| **2** | **End-to-End Scan Latency** | Median `newHeads` / checkpoint receipt -> simulation completion | **`< 400 ms`** median (and `< 40%` of target chain block time) |
| **3** | **Feed & Indexer Stability** | RPC/WS disconnect rate & log-backfill lag over 24–48 h | **`0%`** sustained drop rate, zero unrecovered reconnect loops, `0` skipped blocks |
| **4** | **Verified Positive Simulations** | EVM `eth_call` (`minProfit = type(uint256).max`) / Sui dry-run profitable hits | **Non-zero** live-state profitable simulations clearing `>= 2×` p90 gas + priority bid (except Plasma watchdog, which passes on verified health-factor tracking + synthetic liquidation simulation) |
| **5** | **Four-Wallet Custody & Circuit Breakers** | Separate cold `owner`, cold `treasury`, ephemeral `deployer` (removed post-deploy), hot `operator` funded `<= $100` Day-1 cap; test `HALT` file & cold-owner `pause()` | `0` cold keys on host, `chmod 600 .env`, `3`-revert & `30s`-timeout `HALT` verified, daily gas cap armed |
| **6** | **Security Audit & Lane Guard** | `python -X specialize=0 -m apex.security_audit --root .` & `python -X specialize=0 scripts/check_lane_guard.py` | **`7/7 PASS, 0 violations`** and clean Lane A / Lane B separation |

### 6.4 14-Day Live Keep / Pause Discipline & Governance Gates

1. **14-Day Self-Funding Kill Rule:** Any live venue (excluding **Plasma**, which is intentionally budgeted as a `$50–$90/mo` crash-convexity option) whose rolling 14-day realized cold-treasury sweep fails to cover **`>= 2×` its monthly infra burn** is immediately paused, diagnosed, or retired — freeing VPS/RPC spend for higher-edge venues.
2. **Strict Two-Lane PR Enforcement (`AGENTS.md` + GitHub Ruleset `#28159516`):**
   - **Lane A (`lane-a`):** Offline venue scorers, read-only telemetry scanners, playbooks, and UI panels — zero Lane B files touched, green `Fast Gate (Security, JS, Live & UI)`.
   - **Lane B (`lane-b`):** Any change touching `contracts/`, `mev_bot/`, `apex/live/`, or live execution/deploy scripts — isolated worktree PR `< 300` LOC, zero mixed Lane A code, rejection/circuit-breaker/idempotency tests, at most **1** focused external review, 100% green `Fast Gate`.
3. **Explicit Owner Approval Gate:** No agent may fund wallets, broadcast contract deployments (`APEX_DEPLOY_ARMED=1`), update on-chain whitelists, arm live execution (`APEX_MEV_LIVE_ARMED=1`), raise DR1/DR2 gas/bid caps, or post solver bonds (e.g. `$104` MON bond) without explicit owner authorization identifying the exact chain, address, and cap.
4. **Three-Plane Isolation:** Every extraction host, wallet, RPC key, and state directory stays strictly isolated from **Track 2 (`apex/live/mainnet.py` funded Hyperliquid account)** and **Intafaced (`INTAFACED/intafaced` builder/customer planes)** — zero shared keys, zero customer-order access, zero customer funds.
