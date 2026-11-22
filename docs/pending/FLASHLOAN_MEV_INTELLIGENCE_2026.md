# Flashloan, MEV & Cross-Venue Atomic Arbitrage Intelligence (2025–2026)

**Author:** Flashloan, MEV & Cross-Venue Atomic Arbitrage Quant Researcher
**Target System:** APEX (`Phantom-X-007/apex-trading-system`) & Intafaced Exchange
**Date:** 2026-11-22 (UTC)
**Status:** Research & Architecture Proposal — **OFFLINE / SIMULATION ONLY** (lives in `docs/pending/`; not yet merged into `docs/HL_EDGE.md` or firm trial registry)
**Companion Simulator:** `apex/strategies/flashloan_arb.py` (pure Python + `numpy`, zero I/O, zero wallets/keys/signing)
**Companion Verification Suite:** `tests/test_flashloan_arb.py`

---

## 1. Executive Summary & Strategic Verdict

Public 2020–2023 EVM DEX-to-DEX flashloan arbitrage bots are **structurally negative-EV in 2025–2026**. Under Ethereum's Proposer-Builder Separation (**PBS / MEV-Boost / BuilderNet**), block-space auctions force atomic searchers to bid **90–99%** of net extractable surplus to block builders and proposers. When combined with fixed L1 gas costs, on-chain revert risk on public mempool transactions, Aave's 5 bp flashloan fee (vs. 0 bp competitors), and exclusive order flow (EOF / intent auctions such as CoW Swap, UniswapX, and MEV-Share), cloning open-source 2020–2023 Solidity/JS flashloan bots produces a near-100% probability of losing gas.

However, **flashloan primitives and atomic execution remain high-leverage institutional tools** when deployed on the right venues and paired with APEX's existing structural advantages:

1. **HyperEVM <-> HyperCore (APEX's Native Home Venue):** Shared HyperBFT consensus, synchronous read precompiles (`0x...0800+`), `CoreWriter` (`0x3333...3333`), sub-cent gas, and low builder extraction (`~5%` vs. `90–99%` on Ethereum L1). Directly leverages APEX's Hyperliquid perp, spot, and HIP-3 builder (`xyz:`, `io`, `para`) domain knowledge.
2. **Intafaced Exchange <-> CEX/DEX Inventory-Light Hedging:** Using zero-fee flash liquidity (Morpho Blue, Balancer V3, Uniswap V4 EIP-1153 flash accounting) for episodic on-chain collateral/inventory rebalancing while running pre-positioned low-latency margin on CLOB legs for recurring tight spreads.
3. **Cross-Venue CEX-DEX & Perp-Perp Regime Arbitrage:** Mathematically separating when **pre-positioned margin** dominates (tight 5–20 bp recurring spreads, fast CLOBs, high L1 PBS tax) from when **zero-fee atomic flashloans** dominate (large episodic DEX dislocations, liquidations, multi-hop pool imbalances where inventory opportunity cost + non-atomic leg-risk exceed low L2/HyperEVM gas).
4. **Solana Jito Atomic Bundles + Private Orderflow + Rust `revm`/`alloy` Simulation:** Atomic 5-tx ordered bundles via Jito Block Engine paired with 0 bp Solana flashloans (Marginfi / Kamino), private backrunning via MEV-Share/BuilderNet, and local in-memory EVM state simulation (`revm` + `alloy`) — gated strictly behind pre-registered offline replay evidence.

**Absolute Safety Boundary:** Zero wallets, zero private keys, zero signing/web3 code, and zero live execution paths exist or are authorized by this report. Any future execution path requires pre-registered shadow evidence clearing `docs/GROUND_TRUTH.md` §5–§6 gates and explicit owner authorization.

---

## 2. Critical Evaluation of the 7 Owner-Named Repositories

All seven repositories named by the owner were audited for architecture, flashloan economics, latency realism, 2025–2026 viability, and salvageable engineering patterns.

### 2.1 Detailed Repo-by-Repo Audit

#### 1. `johngrantuk/aaveFlashLoan`
- **Origin & Scope:** 1st-place winner of the 2020 Gitcoin Web3 World Aave Hackathon; Solidity smart contract + JS off-chain script executing Uniswap arbitrage funded by an Aave flashloan.
- **Flashloan Mechanism & Cost:** Legacy Aave V1/V2 `ILendingPool.flashLoan` charging **9.0 bp** (0.09%). Even upgrading to Aave V3 only lowers this to **5.0 bp** (0.05%), still strictly dominated by 0.0 bp Balancer V3, Morpho Blue, and Uniswap V4 flash accounting.
- **Why It Fails in 2025–2026:**
  - Public mempool transaction submission with zero Flashbots/PBS bundle integration guarantees front-running or sandwiching on any profitable opportunity.
  - Off-chain JS price polling cannot compete with co-located Rust `revm` + `alloy` searchers simulating every pending mempool tx in microseconds.
  - Uniswap V2-era single-hop 30 bp pools require `> 69.3 bp` raw spread just to break even before gas with Aave V2 (`> 65.3 bp` with Aave V3).
- **Verdict:** **REJECT (Historical/Educational Only).** Zero production reuse value.

#### 2. `solidquant/mev-templates`
- **Origin & Scope:** Multi-language (Python, JavaScript, Rust, Solidity) modular MEV framework covering historical event log synchronization, DEX pool graph mapping across thousands of pools (Uniswap V2 / Sushiswap), multi-hop/triangular route discovery, and flashloan execution templates.
- **Flashloan Mechanism & Cost:** Supports flash swaps / flashloans across standard EVM pools; modular enough to swap in zero-fee providers (Balancer/Morpho/UniV4).
- **Why Public Deployment Still Loses Today:**
  - Out-of-the-box templates target saturated Ethereum mainnet Uniswap/Sushiswap pools where top searchers bid 90–99% of profit via PBS relays.
  - Uses older `ethers-rs` / RPC-heavy simulation patterns rather than modern `alloy` + local `revm` `CacheDB` + `revmc` JIT simulation.
  - Lacks concentrated-liquidity (Uniswap V3 tick-crossing) and V4 singleton hook accounting out of the box for tight-spread pairs.
- **Salvageable Patterns:** Cleanest architectural reference of the seven — specifically the **event-driven pool state sync**, **graph-based multi-hop cycle enumeration**, and **Rust/Solidity separation of concerns**.
- **Verdict:** **REFERENCE PATTERN ONLY.** Study the state-sync and graph-indexing structure; do not deploy its mainnet DEX-DEX strategies.

#### 3. `Devilla/eth-arbitrage`
- **Origin & Scope:** Hardhat-based Solidity + JavaScript arbitrage boilerplate leveraging **dYdX Solo Margin** flashloans (`operate()` callback) to arbitrage Ethereum DEXs.
- **Flashloan Mechanism & Cost:** Exploited dYdX Solo Margin's famous **2 wei** flat flashloan fee (effectively 0 bp).
- **Why It Is Critically Obsolete:**
  - **dYdX Solo Margin on Ethereum was deprecated in November 2021** (placed into close-only mode as dYdX migrated to StarkEx and later the standalone Cosmos-based dYdX Chain). The flashloan source itself is dead.
  - Hardhat + JS polling architecture and public mempool execution fail every 2025–2026 latency and PBS requirement.
- **Verdict:** **REJECT (Deprecated Protocol Dependency).** Recorded in `apex/strategies/flashloan_arb.py` as `dydx_solo_legacy` (`active=False`, strictly blocked from execution).

#### 4. `yuichiroaoki/poly-flashloan-bot` & `yuichiroaoki/poly-flash`
- **Origin & Scope:** Open-source Polygon PoS flashloan arbitrage bots combining Solidity flashloan contracts (commonly using **DODO V2** zero-fee flashloans) with off-chain Node.js/TypeScript scripts querying DEX quotes (including the **1inch REST API**) across QuickSwap, SushiSwap, and Balancer, plus author guides on running dedicated Polygon **Bor/Heimdall** full nodes.
- **Flashloan Mechanism & Cost:** Early adopter of **0.0 bp** flashloans (DODO V2 / Balancer V2), which was the right economic instinct.
- **Why They Fail in 2025–2026:**
  - Querying off-chain HTTP aggregators (1inch API) introduces **100–500 ms** of round-trip latency and stale quotes — fatal against bots reading local Bor node state directly over IPC.
  - Polygon PoS DEX-DEX arbitrage became heavily congested with priority-gas-auction (PGA) spam and FastLane MEV relays, causing severe revert rates (`p_rev` burning MATIC/POL gas on failed races).
  - Publicly cloned contracts are immediately indexed and outbid by generalized backrunners.
- **Salvageable Patterns:** (a) Always source **0 bp flashloans** over paid lending pools when depth suffices; (b) dedicated local node infrastructure (IPC/WS) is mandatory to eliminate RPC latency.
- **Verdict:** **EDUCATIONAL / INFRASTRUCTURE LESSON ONLY.** Do not run on Polygon PoS.

#### 5. `olegmitrakhovich/Defi-Arb-Bot`
- **Origin & Scope:** 2020 *EatTheBlocks*-style tutorial arbitrage bot scanning price spreads between Uniswap and Kyber Network with a flashloan callback.
- **Why It Fails in 2025–2026:**
  - Kyber's 2020 reserve model is obsolete.
  - Interval-based JS price polling with naive public `sendTransaction` fails on latency, gas pricing, revert risk, and PBS inclusion.
  - No mathematical optimal sizing (`dx*` curve optimization) or multi-hop routing.
- **Verdict:** **REJECT (Pedagogical Tutorial Only).**

#### 6. `Anish-Agnihotri/goblinmode`
- **Origin & Scope:** Foundry-based (`GoblinMode.sol`) long-tail **NFT MEV** strategy built for the *McGoblinBurger* derivative mint. Flash-borrowed *goblintown* NFTs from **NFTX** vaults, atomically claimed derivative NFTs (`0.06 * floor(goblintown) + gas`), and repaid the NFTX flashloan inside a single transaction, tested via `forge test --fork-url`.
- **Why It Matters Strategically (Most Important Conceptual Insight):**
  - Proved that **alpha lives in structural, non-commoditized, long-tail state transitions** — not in generic ERC-20 `swap(A->B->A)` loops.
  - Because the derivative mint contract address and function selectors were unknown prior to deployment, generalized Flashbots searchers could not pre-index and outbid the trade, collapsing builder competition.
  - Demonstrated clean **Foundry mainnet-fork deterministic verification** before touching capital.
- **Why the Specific Trade Is One-Off:** NFTX vault fees can be hiked pre-event, NFT derivative mints are episodic/illiquid, and this specific drop is historical.
- **Salvageable Principle for APEX:** Apply the same anti-commoditization principle to **non-commoditized institutional domains** — HyperEVM/HyperCore cross-domain state transitions, HIP-3 builder markets (`xyz:`, `io`, `para`), and Intafaced Exchange inventory rebalancing — rather than fighting Wintermute/Beaverbuild on Ethereum Uniswap ETH/USDC.
- **Verdict:** **HIGH-VALUE STRATEGIC TEMPLATE (Non-Commoditized Structural MEV Principle).**

### 2.2 Summary Comparison Matrix

| Repository | Era / Stack | Flashloan Source & Fee | Target Market | 2025–2026 Live Viability | Salvageable Value for APEX |
|---|---|---|---|---|---|
| `johngrantuk/aaveFlashLoan` | 2020 Solidity / JS | Aave V1/V2 (9 bp) | ETH Uniswap | **Dead / Negative EV** | None |
| `solidquant/mev-templates` | 2022–2023 Py/JS/Rust/Sol | DEX flash swap / Aave | ETH Uni/Sushi | **Negative EV as-is** | Event sync & pool graph indexing |
| `Devilla/eth-arbitrage` | 2020–2021 Hardhat / JS | dYdX Solo (deprecated 2021) | ETH DEX | **Broken / Deprecated** | None |
| `yuichiroaoki/poly-flashloan-bot` | 2021–2022 Hardhat / TS | DODO V2 (0 bp) | Polygon PoS DEX | **Negative EV** | 0 bp sourcing; Bor/Heimdall local node lesson |
| `yuichiroaoki/poly-flash` | 2021–2022 Hardhat / TS | DODO V2 / Balancer (0 bp) | Polygon PoS DEX | **Negative EV** | Same as above; avoid REST aggregator APIs |
| `olegmitrakhovich/Defi-Arb-Bot` | 2020 JS / Solidity | dYdX / Aave tutorial | ETH Uni/Kyber | **Dead / Obsolete** | None |
| `Anish-Agnihotri/goblinmode` | 2022 Foundry / Solidity | NFTX Vault flashloan | Long-tail NFT mint | **Historical one-off** | **Structural long-tail MEV thesis & fork testing** |

---

## 3. Modern 2025–2026 Institutional Frontier Intelligence

### 3.1 Flashloan Provider Fee & Liquidity Hierarchy

Modern atomic execution defaults to **0.0 bp flash liquidity** whenever depth permits, falling back to Aave V3 only when single-asset borrowing exceeds zero-fee vault balances:

| Provider | Chain / Domain | Flashloan Fee | Mechanism | Status (2026) |
|---|---|---|---|---|
| **Uniswap V4 Flash Accounting** | Ethereum / EVM L2s | **0.0 bp** | Singleton `PoolManager` + **EIP-1153** transient storage (`TSTORE`/`TLOAD`, ~100 gas) delta netting via `unlock()` / `take()` / `settle()` | **Active (Tier-1)** |
| **Balancer V3 Vault** | Ethereum / EVM L2s | **0.0 bp** | Transient Vault architecture, natively fee-free across boosted & generalized pools | **Active (Tier-1)** |
| **Balancer V2 Vault** | Ethereum / EVM L2s | **0.0 bp** | Monolithic Vault `flashLoan()` (governance fee kept at 0%) | **Active (Legacy)** |
| **Morpho Blue** | Ethereum / Base / EVM | **0.0 bp** | Immutable singleton `flashLoan()` over aggregate multi-market token balance; principal-only pull via `onMorphoFlashLoan` | **Active (Tier-1)** |
| **Solana Marginfi / Kamino** | Solana | **0.0 bp** | Instruction-introspected atomic borrow/repay inside a single Solana transaction or Jito bundle | **Active (Tier-1)** |
| **Aave V3** | Ethereum / EVM L2s | **5.0 bp** (`0.05%`) | `flashLoanSimple()` / `flashLoan()`, queried dynamically via `FLASHLOAN_PREMIUM_TOTAL()` (down from V2's 9.0 bp) | **Active (Fallback / Deep Long-Tail)** |
| **dYdX Solo Margin** | Ethereum | *N/A (2 wei)* | Deprecated November 2021 (close-only; migrated to dYdX Chain) | **DEPRECATED — DO NOT USE** |

**Mathematical Impact of 5 bp vs. 0 bp Flashloan Fee:**
For a 2-pool constant-product arbitrage with pool fees $f_1, f_2$ and flashloan fee $\phi$, the zero-gas break-even spot spread is:
$$s^{\min,0}_{\text{bp}} = 10{,}000 \cdot \left(\frac{1 + \phi}{(1 - f_1)(1 - f_2)} - 1\right).$$
- On two **5 bp** pools: zero-fee providers break even at **10.01 bp**, whereas Aave V3 requires **15.01 bp** — a **+50% hurdle penalty** that locks Aave V3 out of competitive major-pair arbs.
- On two **30 bp** pools: zero-fee providers break even at **60.27 bp** vs. **65.30 bp** for Aave V3.
- In addition, Uniswap V4's EIP-1153 flash accounting eliminates intermediate ERC-20 `transfer`/`transferFrom` storage writes across multi-hop legs, materially lowering fixed gas $G$.

### 3.2 Why Public 2020–2023 EVM DEX-DEX Bots Lose Money Today

Four structural market-microstructure shifts erased naive EVM DEX-DEX flashloan profitability:

1. **PBS / MEV-Boost / BuilderNet Surplus Capture (90–99% Auction Tax):**
   Under MEV-Boost, searchers submit private bundles to competing block builders (Beaverbuild, Titan, BuilderNet TEEs) who auction block space to validators. In competitive atomic arbitrage where multiple searchers see the same post-tx state, Bertrand bidding drives the equilibrium builder tip fraction $\tau \to 0.90\text{–}0.99$. Searchers retain only **1–10%** of pre-tip surplus — barely covering RPC/node infrastructure and engineering overhead. While **BuilderNet** (Flashbots, Beaverbuild, Nethermind running TEEs) decentralizes block building and shares MEV refunds back to *orderflow originators*, it does **not** restore margins for generic public-mempool backrunners.
2. **Exclusive Order Flow (EOF) & Intent Auctions:**
   Large retail and institutional swaps route through CoW Swap, UniswapX, 1inch Fusion, and private RPCs (Flashbots Protect / MEV-Share), where solvers internalize arbitrage and refund backrun value directly to users before transactions ever appear in the public mempool.
3. **Gas Latency & Revert Tax:**
   Public mempool bots pay gas $G_{\text{rev}}$ on every reverted transaction when a faster searcher or private bundle lands first. Expected net profit per attempt is:
   $$\mathbb{E}[\Pi_{\text{net}}(\Delta x^*)] = (1 - p_{\text{rev}})(1 - \tau)\bigl(\Pi_{\text{gross}}(\Delta x^*) - G\bigr) - p_{\text{rev}} G_{\text{rev}}.$$
   Even a modest 30% revert rate on $10 revert gas destroys $3.00 per attempt; at $\tau = 0.90$, the gross pre-tip surplus $\Pi_{\text{gross}} - G$ must exceed **$42.86** just to earn $0.00 expected value!
4. **Concentrated Liquidity & Rust `revm` Simulation Arms Race:**
   Ethereum mainnet DEX volume is dominated by Uniswap V3/V4 concentrated liquidity, Curve NG, and custom hooks. Top searchers maintain local in-memory state caches (`revm` + `alloy` + `revmc`) executing thousands of multi-hop simulations per second. Any Python/JS RPC polling bot is structurally 100–1000x too slow.

---

## 4. Where REAL Institutional Edge Exists for APEX & Intafaced Exchange

### Pillar 1: HyperEVM <-> HyperCore Cross-Domain & Builder Arbitrage (Primary APEX Opportunity)

APEX already runs its core research and execution stack on Hyperliquid (`docs/GROUND_TRUTH.md` §1.1: perp 4.5/1.5 bp, spot 7/4 bp, HIP-3 builder `xyz:`/`io`/`para` 0.9/0.3 bp growth vs. 9/3 bp standard). Hyperliquid's architecture creates a uniquely favorable MEV/arb domain:

- **Unified HyperBFT Consensus:** HyperCore (~200k ops/s CLOB for perps, spot, HIP-3 builder markets) and HyperEVM (Chain ID `999`, HYPE gas, dual small ~1s / big ~1m blocks) finalize together with zero cross-chain bridge risk and zero reorg windows.
- **Native Read Precompiles (`0x...0800+`):** HyperEVM contracts synchronously read exact HyperCore oracle prices, spot balances, perp positions, and vault state at block-construction time without stale third-party oracle lag.
- **CoreWriter System Contract (`0x3333333333333333333333333333333333333333`):** Encodes versioned native L1 actions (~25k baseline gas overhead) to dispatch orders, transfers, and vault actions from HyperEVM back to HyperCore.
- **Critical Engineering Nuance (Honest Reality Check):** To prevent toxic EVM-mempool frontrunning of the CLOB, HyperCore subjects order-centric `CoreWriter` actions to protocol-enforced ordering/timing delays rather than instantaneous synchronous fill-or-revert inside the same EVM call frame. Therefore:
  - **Pure synchronous atomic arb** lives across **HyperEVM AMM pools** (informed by zero-lag HyperCore oracle/mark precompiles!).
  - **Cross-domain HyperEVM DEX <-> HyperCore CLOB/HIP-3 arb** behaves as a **low-latency semi-atomic / pre-positioned-margin** trade where HyperCore inventory/margin hedges the HyperEVM fill (with minimal builder extraction `tau ~ 0.05` and sub-cent gas vs. Ethereum L1's `tau ~ 0.90+`).
  - **HIP-3 Builder Markets (`xyz:` stocks/commodities):** Outside NYSE core hours (`09:30–16:00 ET`), builder oracles snap between internal book and external prints (`GROUND_TRUTH.md` §1.1 & §1.2), creating periodic cross-venue dislocations against HyperEVM synthetic/spot pools that generalized ETH L1 searchers do not monitor.

### Pillar 2: Intafaced Exchange <-> CEX/DEX Inventory-Light Hedging & Flash-Backed Rebalancing

Per `docs/GROUND_TRUTH.md` §0.1, Intafaced Exchange (`svc-trade`, `exchange-contract`, `svc-quant`) lives in a separate repository and will integrate with APEX only through a future venue adapter. Designing the liquidity architecture now prevents costly capital lockups:

- **Recurring Flow (Inventory/Margin Layer):** Pre-position modest working margin on Intafaced Exchange + HyperCore/Binance to capture high-frequency cross-venue basis and maker/taker spreads with zero on-chain gas and sub-100ms hedge latency.
- **Episodic Rebalancing (Zero-Fee Flash Layer):** When directional customer flow skews Intafaced's inventory or collateral composition across stablecoins/wrapped majors, execute **zero-fee flash-backed collateral swaps and multi-venue DEX rebalancing** (Morpho Blue / Uniswap V4 / Balancer V3) so the desk never holds oversized idle spot buffers across fragmented L2 pools.
- **Zero-Builder-Tax Advantage:** Internalized flow on Intafaced Exchange + low-MEV L2/HyperEVM rebalancing keeps `builder_tip_frac` near `0.0–0.05` instead of surrendering 90%+ to Ethereum L1 builders.

### Pillar 3: Cross-Venue CEX-DEX & Perp-Perp Arbitrage — Exact Regime Boundary

Using the break-even comparator implemented in `apex/strategies/flashloan_arb.py` (`compare_atomic_vs_inventory`), the institutional decision between **atomic flashloan** and **pre-positioned inventory/margin** follows a sharp mathematical boundary:

| Regime Dimension | Pre-Positioned Inventory / Margin Wins | Zero-Fee Atomic Flashloan Wins |
|---|---|---|
| **Venue Type** | CEX-CEX, Perp-Perp, CEX-DEX on ETH L1 | Same-chain DEX-DEX, DEX liquidations, HyperEVM/L2 multi-hop pools |
| **Typical Spread Size** | Tight, recurring (`5–25 bp`) | Episodic, wider (`20–250+ bp`) |
| **Notional Size ($Q$)** | Small-to-medium relative to idle balance | Large bursts ($Q \gg$ working inventory) where idle capital cost $K_{\text{inv}} r_{\text{cap}}$ is prohibitive |
| **MEV Builder Share ($\tau$)** | High ($\tau \ge 0.80$, e.g., Ethereum L1 PBS) | Low ($\tau \le 0.15$, e.g., HyperEVM, L2s, private orderflow) |
| **Volatility & Leg Risk** | Calm regimes, fast sub-200ms CLOB hedge | High-volatility spikes where non-atomic leg risk $Q k_{\text{adv}} \sigma \sqrt{\Delta t_{\text{lat}} / T_{\text{yr}}}$ dominates low gas |
| **Capital Efficiency (ROIC)** | Finite; capped by margin leverage $L$ & rebalance frequency | Unbounded on working inventory (zero principal at risk on revert) |

**Rule of Thumb for APEX:** Never force an on-chain flashloan onto a tight Perp-Perp or CEX-DEX spread (pre-positioned margin wins decisively); never tie up $500k of idle spot inventory waiting for rare 80 bp on-chain DEX/liquidation dislocations (zero-fee atomic flashloans win decisively).

### Pillar 4: Solana Jito Atomic Bundles, Private Orderflow / MEV-Share & Rust `revm` + `alloy`

1. **Solana Jito Atomic Bundles:** Jito-Solana validators control the vast majority of Solana stake weight. Jito Bundles pack up to **5 ordered, atomic transactions** submitted privately to the Jito Block Engine with direct validator tips. Paired with **0 bp Marginfi or Kamino flashloans**, Solana enables sub-second atomic multi-DEX arbitrage and liquidations across Raydium, Orca, and Meteora without Ethereum L1 gas costs. (Caveat: Jito tip auctions are themselves competitive on SOL/USDC; edge concentrates in long-tail tokens, new liquidity migrations, and liquidation cascades.)
2. **Private Orderflow / MEV-Share:** Rather than competing on public mempool state, programmable backrunning via Flashbots MEV-Share or BuilderNet refunds a fixed fraction of MEV to orderflow providers while guaranteeing zero gas cost on reverted bundles (`revert_gas_usd = 0.0`).
3. **Rust `revm` + `alloy` Local Simulation Pipeline:** For any EVM opportunity that clears offline statistical validation in Python, production-grade simulation requires Rust **`alloy`** (replacing legacy `ethers-rs`, fast static ABI encoding + `U256`) bridged into **`revm`** (`AlloyDB` + in-memory `CacheDB`, optionally `revmc` JIT/AOT bytecode compilation). This executes exact Uniswap V3/V4/hook state transitions locally in microseconds without RPC round-trips. *Strict staging rule:* do NOT write Rust execution or signing code until Python offline replay passes every pre-registered research gate below.

---

## 5. Pre-Registered Research Hypotheses & Kill Criteria (`docs/GROUND_TRUTH.md` §5–§6)

> **Governance Notice:** Per `docs/GROUND_TRUTH.md` §5, this section is a **pending proposal** in `docs/pending/FLASHLOAN_MEV_INTELLIGENCE_2026.md`. It does **not** touch `docs/HL_EDGE.md`, `apex/trials.py`, or `tests/test_evidence_laneD.py`. The main agent must assign cluster IDs and increment `REGISTRY_TRIALS` in `docs/HL_EDGE.md` before any empirical study touches live/historical `data/` archives.

### Candidate Cluster FL-1: HyperEVM DEX <-> HyperCore Dislocation Replay (Offline Shadow)
- **Hypothesis ($H_1$):** Synchronous HyperEVM AMM pool reserves queried against concurrent HyperCore L2/oracle tape snapshots exhibit net-positive arbitrage opportunities after AMM fees, HyperCore taker fees (`4.5 bp` perp / `7.0 bp` spot / `9.0 bp` builder standard), HyperEVM gas, `5%` priority/builder share, and a conservative **1-block (`+1s`) execution delay**.
- **Null / Control:**
  1. Time-shifted permutation control (circularly shifting HyperEVM block timestamps relative to HyperCore tape by random offsets $\ge 60$ blocks, 50 deterministic draws).
  2. Shuffled cross-pool label control verifying zero lookahead (`assert_no_lookahead` bit-for-bit invariance).
- **Data Contract & Causal Discipline (`GROUND_TRUTH.md` §2 & §6):**
  - Strictly separate exchange event time (`exch_ms`), block timestamp (`block_ms`), and local receipt time (`recv_ms`).
  - Reject any quote older than `MAX_BBO_AGE_MS = 30_000` (or stricter `2_000 ms` for block-level replay) and strictly reject any pool snapshot with `timestamp_ms > as_of_ms`.
  - Include full 2x gas/cost stress and 1-block-late stress (mandatory `GROUND_TRUTH.md` §5).
- **Split & Holdout Discipline:** First 60% chronological tape = development; final 40% = sealed single-use holdout behind `HoldoutGuard` (`apex/strategies/__init__.py`). Never open holdout unless all development gates pass.
- **Pass Bar (`PORTFOLIO_GATES` + Execution Reality):**
  - $\ge 100$ distinct non-overlapping opportunities in dev.
  - Net Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ evaluated at authoritative firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`).
  - Remains strictly net-positive under **2x gas + 2x fee/slippage stress** AND **+1-block execution delay**.
  - Exceeds time-shifted control mean by $\ge +2.0\text{ sd}$.
- **Hard Kill Criteria (Immediate Termination):**
  - Expected net PnL $\le 0$ after empirical 1-block delay or `builder_tip_frac = 0.25` stress.
  - Median opportunity lifetime $< 1$ HyperEVM small block (proving CoreWriter/latency arbitrage is fully captured before our signal can land).
  - Observed simulated revert rate $> 40\%$ pushing expected revert cost above gross margin.

### Candidate Cluster FL-2: Cross-Venue Inventory vs. Atomic Break-Even Empirical Audit
- **Hypothesis ($H_2$):** Using APEX's existing Hyperliquid + Binance tape archives, routing dislocations dynamically by the `compare_atomic_vs_inventory` break-even boundary (pre-positioned margin for tight spreads vs. zero-fee atomic flashloan for episodic dislocations) improves capital-adjusted net return (ROIC and Sharpe) relative to always-inventory or always-atomic baselines.
- **Kill Criteria:** If fewer than 5% of profitable empirical dislocations fall in the atomic-winning regime, shelve on-chain flashloan infrastructure indefinitely and allocate 100% of engineering budget to pre-positioned CLOB/margin strategies.

### Candidate Cluster FL-3: Solana Jito Zero-Fee Flashloan Dislocation Replay (Deferred / Phase 2)
- **Hypothesis ($H_3$):** On Solana non-major long-tail pools (excluding saturated SOL/USDC top pools), zero-fee Marginfi/Kamino flashloan routes landed via Jito bundles clear empirical slot-level Jito tip percentiles (75th and 90th percentile landed tips) with positive net EV.
- **Staging Rule:** Strictly deferred until FL-1 completes; requires recording historical Jito tip distribution alongside slot-level pool reserves (no synthetic tip assumptions).
- **Kill Criteria:** Net EV $\le 0$ at historical 75th-percentile Jito tip or at +1-slot (400 ms) latency.

---

## 6. Reference Implementation & Safety Invariants

The mathematical engine backing Sections 3–5 is implemented in `apex/strategies/flashloan_arb.py` and verified offline in `tests/test_flashloan_arb.py`:

- **Exact closed-form 2-pool optimal borrow size** $\Delta x^*$ (strictly concave global maximizer, scale-invariant and cancellation-free, clamped cleanly to provider and pool borrow caps).
- **Closed-form all-in break-even spread** incorporating dual DEX fees, flashloan fee (`0 bp` vs. `5 bp` vs. deprecated DyDx rejection), pool depth, fixed gas, MEV builder auction share, and revert-rate expected gas loss.
- **Cross-venue CEX-DEX / Perp-DEX comparator** quantifying exact cost breakdowns, crossover notional, and regime winner between atomic flashloan and pre-positioned inventory/margin.
- **Causal multi-venue opportunity scanner** enforcing same-chain atomicity, `as_of_ms` future-data exclusion, quote staleness bounds, and deterministic ranking.
- **Static & runtime safety guarantee:** verified by AST + token test to contain zero wallet, private-key, web3, signing, network, or live-order dependencies.
