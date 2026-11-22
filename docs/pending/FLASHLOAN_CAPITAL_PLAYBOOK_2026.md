# Institutional 6-Vector Flashloan & 0-bp Flash-Accounting Capital-Efficiency Playbook (2026)

**Status:** Pre-Registered Quantitative Math Spec & Playbook — **OFFLINE / SIMULATION & DRY-RUN PLAN ONLY (`DRY_RUN_PLAN_ONLY`)**
**Governance Location:** `docs/pending/FLASHLOAN_CAPITAL_PLAYBOOK_2026.md` (not yet merged into `docs/HL_EDGE.md` or firm trial registry `apex/trials.py`; per `docs/GROUND_TRUTH.md` §5, the main agent assigns cluster IDs and increments `REGISTRY_TRIALS` prior to any empirical archive study)
**Companion Engine:** `apex/strategies/flashloan_master_engine.py` (pure deterministic Python + `numpy`/`scipy`, zero network I/O, zero signing/credentials)
**Companion Test Suite:** `tests/test_flashloan_master_engine.py`
**Compliance Anchor:** `docs/GROUND_TRUTH.md` §0, §1, §4, §5, §6

---

## 0. Executive Thesis: Why Capital Efficiency — Not Naive Public-Mempool Arb — Wins in 2026

Open-source 2020–2023 EVM DEX-to-DEX flashloan bots are structurally **negative-EV** in 2026. On Ethereum L1 under Proposer-Builder Separation (**PBS / MEV-Boost / BuilderNet**), Bertrand competition among generalized backrunners pushes equilibrium builder tips to **90–99%** of pre-tip surplus. When paired with public-mempool front-running, revert gas burn on lost races, 5 bp legacy flashloan fees (Aave V3), and intent-auction internalization (CoW Swap, UniswapX, 1inch Fusion), naive public-mempool DEX-DEX arbitrage systematically bleeds gas.

The institutional edge of **0-bp flashloans and EIP-1153 flash accounting** in 2026 is not "free money from public Uniswap V2 loops." It is **balance-sheet compression**: decoupling **transaction settlement notional** ($Q_{\text{tx}}$) from **idle working inventory** ($K_{\text{idle}}$) so that institutional margin capital ($M_{\text{posted}}$) earns maximum risk-adjusted **Return on Margin Capital (RoMC)**:

$$\text{RoMC}_{\text{ann}} = \frac{\mathbb{E}[\Pi_{\text{net,daily}}] \times 365}{M_{\text{posted}}}, \qquad \text{CVM} = \frac{\text{Daily Settled Notional}}{M_{\text{posted}}}.$$

Across real-world DeFi and CeDeFi infrastructure (Ethereum L1, Arbitrum, Base, HyperEVM/HyperCore, Solana, and future Intafaced Exchange adapters), **six legal, production-proven vectors** drive institutional flashloan alpha:

| Vector | Mechanism | Primary Alpha Source | Typical Builder Tax | Typical Margin Need | Institutional Viability (2026) |
|---|---|---|---|---|---|
| **V1** | 0-bp Multi-DEX Atomic Arb & Convexity Routing | Curve convexity (CPMM / CLMM / StableSwap), 0-bp flash accounting, low-MEV L2/HyperEVM domains | 5–15% (L2/HyperEVM) vs 90%+ (ETH L1) | Gas reserve only | **High on L2 / HyperEVM; Low on ETH L1** |
| **V2** | Zero-Capital DeFi Liquidation & Causal OEV Bidding | Lending protocol liquidation bonus (450–1000 bp) + superior unwind routing (DEX vs HyperCore perp) | Competitive $N$-bidder OEV auction | Zero (DEX unwind) or $Q / L_{\text{perp}}$ (Perp hedge) | **Very High (crisis convexity & OEV)** |
| **V3** | Peg-Dislocation, LST & Pendle PT/YT Atomic Mint-Redeem | Exact on-chain parity (`PT + YT = SY`, PSM peg, LST NAV) constrained by caps & solvency breakers | 10–65% (private bundle) | Gas reserve only | **High (episodic, structural parity)** |
| **V4** | One-Tx Debt Refinancing & Atomic Leverage-Loop Construct/Unwind | Rate spread compression (e.g. Aave 12% $\to$ Morpho 4.5%) & zero-gap 4x–8x delta-neutral carry | 0% (self-originated private tx) | Loop equity $E_0$ | **Very High (deterministic savings, zero MEV competition)** |
| **V5** | Single-Block JIT Concentrated Liquidity & UniV4 Hook Flash Accounting | Capturing high fee-tier whale swap fees when fee tier clears post-block LVR + unwind cost | 50–85% (builder bundle inclusion) | Gas reserve + short-horizon hedge margin | **Selective (strictly bounded by $\sigma_{\max}, S_{\min}, f_{\min}$)** |
| **V6** | Cross-Domain Flashloan + CEX/Perp Hedge & Intent-Solver Flash-Bridging | 0-bp on-chain settlement paired with pre-positioned HyperCore/CEX/Intafaced perp margin | 0–30% (solver auction / RFQ spread) | Perp margin $M_{\text{posted}} \ll Q_{\text{daily}}$ | **Highest Institutional Scale (10x–40x CVM)** |

---

## 1. Units, Conventions, and Flashloan Provider Fee Hierarchy

### 1.1 Conventions (`GROUND_TRUTH.md` §0 & §2)
- **Numeraire:** USD quote units (`$`).
- **Basis Points:** $1\text{ bp} = 10^{-4}$, divisor $B = 10{,}000$.
- **Time Domain:** Naive UTC epoch milliseconds (`event_ts`, `quote_ts`); strictly causal ordering (`event_ts` non-decreasing; any quote with `quote_ts > event_ts` or `event_ts - quote_ts > max_quote_age_ms` is rejected).
- **Perp Funding Sign (`GROUND_TRUTH.md` §1.1):** Positive funding means longs pay shorts; a short perp hedge **receives** positive funding.
- **Hyperliquid Baseline Fees (`GROUND_TRUTH.md` §1.1):** Perp taker `4.5 bp` / maker `1.5 bp`; Spot taker `7.0 bp` / maker `4.0 bp`; HIP-3 builder (`xyz:`) standard taker `9.0 bp` (growth mode `0.9 bp`).
- **Execution Mode:** Every plan emitted by the engine carries `"mode": "DRY_RUN_PLAN_ONLY"` and `"live_execution_enabled": false`.

### 1.2 Flashloan & Flash-Accounting Provider Table (`FlashProvider`)

Modern atomic routing selects the **cheapest active, chain-compatible provider** with sufficient single-asset liquidity $L_{\text{avail}} \ge q$, minimizing all-in provider cost:

$$C_{\text{prov}}(q) = q \cdot \frac{\phi_{\text{bp}}}{10{,}000} + G_{\text{prov\_overhead}}.$$

| Provider Key | Display Name | Domain | Fee ($\phi_{\text{bp}}$) | Typical Gas Overhead | Mechanism | 2026 Status |
|---|---|---|---|---|---|---|
| `uniswap_v4` | Uniswap V4 `unlock()` Flash Accounting | EVM (ETH/L2/HyperEVM) | **0.0 bp** | Lowest (EIP-1153 `TSTORE`/`TLOAD`, ~100 gas/delta) | Singleton `PoolManager.unlock()` + `take()`/`settle()` net balance accounting | **Active (Tier-1)** |
| `balancer_v3` | Balancer V3 Transient Vault | EVM | **0.0 bp** | Low (transient vault netting) | Native 0-bp transient vault unlock/settle across boosted pools | **Active (Tier-1)** |
| `morpho_blue` | Morpho Blue Singleton | EVM (ETH/Base/Arb) | **0.0 bp** | Low (single contract balance) | Immutable singleton `flashLoan()` + `onMorphoFlashLoan` callback | **Active (Tier-1)** |
| `euler_v2` | Euler V2 / EVC Vault (0-bp dYdX successor) | EVM | **0.0 bp** | Low–Medium (EVC batching) | Ethereum Vault Connector 0-bp flashloan across modular lending vaults | **Active (Tier-1)** |
| `solana_kamino` | Solana Kamino Lend | Solana | **0.0 bp** | Sub-cent | Instruction-introspected atomic borrow/repay (pairs with Jito bundles) | **Active (Tier-1)** |
| `solana_marginfi` | Solana Marginfi | Solana | **0.0 bp** | Sub-cent | Instruction-introspected atomic borrow/repay | **Active (Tier-1)** |
| `aave_v3` | Aave V3 | EVM | **5.0 bp** | Medium | `flashLoanSimple()` (`FLASHLOAN_PREMIUM_TOTAL = 5 bp`); deep fallback pool | **Active (Fallback)** |
| `uniswap_v3_5bp` | Uniswap V3 Flash (5 bp tier) | EVM | **5.0 bp** | Low–Medium | Pool-level `flash()` paying pool swap fee (5 bp) | **Active (Fallback)** |
| `uniswap_v3_30bp` | Uniswap V3 Flash (30 bp tier) | EVM | **30.0 bp** | Low–Medium | Pool-level `flash()` paying pool swap fee (30 bp); long-tail only | **Active (Last Resort)** |
| `dydx_solo_legacy` | Legacy dYdX Solo Margin | Ethereum | *0.0 bp (2 wei)* | N/A | Deprecated Nov 2021 (close-only; migrated to dYdX Chain) | **DEPRECATED / BLOCKED** |

**Why 0 bp vs 5 bp Is Decisive:** On two 5 bp pools, 0-bp flash accounting breaks even (pre-gas) at **10.01 bp**, whereas Aave V3 (5 bp) requires **15.01 bp** — a **+50% hurdle tax** that surrenders tight-spread volume and loses competitive builder auctions on identical routes.

---

## 2. Builder-Tip, Revert-Risk & Execution-Channel EV Model

Every on-chain atomic transaction faces three execution frictions beyond DEX/protocol fees:
1. **Execution & Data-Availability Gas:** $G_{\text{total}} = G_{\text{exec}} + G_{\text{blob}}$ (where $G_{\text{blob}}$ captures EIP-4844 L2 blob / DA posting fees on Arbitrum/Base/Optimism).
2. **Pre-Tip Economic Surplus:** $S_{\text{pre}} = \Pi_{\text{gross}} - G_{\text{total}}$.
3. **Channel-Specific Competition, Tip Extraction, Revert Burn & Front-Run Loss:**

### 2.1 Public Mempool (`public_mempool`)
Submitting an atomic transaction to a public mempool exposes calldata to generalized front-runners and PGA gas wars:
- Front-run / sandwich probability: $p_{\text{fr}} \in [0, 1)$, sandwich extraction loss $L_{\text{sand}} \ge 0$.
- Conditional race win probability if not front-run: $w_{\text{pub}} \in [0, 1]$.
- Priority fee tip share: $\tau_{\text{pub}} \in [0, 1)$.
- Failed/reverted tx gas burn: $G_{\text{rev}} > 0$ (even though an atomic flashloan reverts without losing principal, burned gas is unrecoverable).

Effective win probability is $p_{\text{win}} = (1 - p_{\text{fr}}) w_{\text{pub}}$, and total revert probability is $p_{\text{rev}} = 1 - p_{\text{win}}$. Expected net profit:

$$\mathbb{E}[\Pi_{\text{pub}}] = p_{\text{win}} \cdot (1 - \tau_{\text{pub}}) \cdot S_{\text{pre}} - p_{\text{rev}} \cdot G_{\text{rev}} - p_{\text{fr}} \cdot L_{\text{sand}} \qquad (S_{\text{pre}} > 0).$$

**Negative-EV Trap:** If $S_{\text{pre}} = \$20$, $p_{\text{fr}} = 0.35$, $w_{\text{pub}} = 0.25$, $\tau_{\text{pub}} = 0.15$, and $G_{\text{rev}} = \$12$:
- $p_{\text{win}} = 0.65 \times 0.25 = 0.1625$, $p_{\text{rev}} = 0.8375$.
- Expected gross win $= 0.1625 \times 0.85 \times \$20 = \$2.76$, while expected revert burn $= 0.8375 \times \$12 = \$10.05 \implies \mathbb{E}[\Pi_{\text{pub}}] = -\$7.29$.

### 2.2 Private Bundle (`private_bundle`: Flashbots / BuilderNet / Jito / MEV-Share)
Private relays provide **zero public front-run exposure** ($p_{\text{fr}} = 0$) and **zero revert gas burn** ($G_{\text{rev}} = 0$, dropped bundles never land on-chain). With builder tip share $\tau_{\text{priv}}$ and optional MEV-Share / BuilderNet rebate $\rho_{\text{refund}} \in [0, 1)$:

$$\tau_{\text{eff}} = \tau_{\text{priv}}(1 - \rho_{\text{refund}}), \qquad \mathbb{E}[\Pi_{\text{priv}}] = w_{\text{priv}} \cdot (1 - \tau_{\text{eff}}) \cdot S_{\text{pre}}.$$

Because $G_{\text{rev}} = 0$, private bundles convert a negative-EV public-mempool trade into a strictly positive-EV trade whenever $S_{\text{pre}} > 0$ and $\tau_{\text{eff}} < 1$.

### 2.3 Competitive OEV Auction (`oev_auction`: API3 / UMA Oval / Pyth Express Relay / RedStone)
Protocol-native OEV auctions sell exclusive right-of-first-execution on an oracle update via sealed-bid auction with zero revert burn ($G_{\text{rev}} = 0$):
- **Maximum Profitable Bid:**
  $$B_{\max} = \max\left(0,\; S_{\text{pre}} - \Pi_{\min}\right).$$
- **Symmetric $N$-Bidder Bayes-Nash Equilibrium Bid** ($N \ge 1$ competing searchers with private routing/cost valuations on $[0, S_{\text{pre}}]$):
  $$\tau_{\text{oev}}(N) = \frac{N - 1}{N}, \qquad B^*(N) = \min\left(B_{\max},\; \frac{N - 1}{N} S_{\text{pre}}\right).$$
  Conditional on winning, searcher retains $S_{\text{pre}} - B^*(N) = \frac{S_{\text{pre}}}{N}$; unconditional expected surplus with symmetric win probability $w_{\text{oev}} = 1 / N$ is $\mathbb{E}[\Pi_{\text{oev}}] = \frac{S_{\text{pre}}}{N^2}$ — strictly monotonically decreasing in $N$.
- **Asymmetric Routing Edge** (when APEX's 0-bp flashloan + HyperCore/CLOB unwind produces $S_{\text{own}} > S_{\text{rival}}$):
  $$B^*_{\text{asym}} = \min\left(B_{\max},\; S_{\text{rival}} + \epsilon\right), \qquad \Pi_{\text{net,asym}} = S_{\text{own}} - S_{\text{rival}} - \epsilon > 0.$$
  This proves mathematically why **0-bp flashloan sourcing + superior cross-domain unwind routing** creates persistent positive surplus even in a fiercely competitive OEV auction!

---

## 3. Mathematical Specification of the 6 Institutional Vectors

### Vector 1 — 0-bp Multi-DEX Atomic Arbitrage & Convexity Routing

**Route:** Flash-borrow $q \ge 0$ Quote from cheapest sufficient-liquidity provider (fee $\phi = \phi_{\text{bp}}/10^4$) $\to$ buy Base on Pool 1 (cheaper) $\to$ sell Base on Pool 2 (richer) $\to$ repay $(1 + \phi) q$.

#### Pool Swap Curves $f_k(\Delta_{\text{in}})$
1. **CPMM (`x * y = k`):** With reserves $(x, y)$ and $\gamma = 1 - f$:
   $$\Delta_{\text{out}}(\Delta_{\text{in}}) = \frac{\gamma \, y \, \Delta_{\text{in}}}{x + \gamma \, \Delta_{\text{in}}}.$$
   For CPMM $\to$ CPMM, $\Pi_{\text{gross}}(q) = \frac{N q}{D_0 + D_1 q} - (1 + \phi) q$ where $N = \gamma_1 \gamma_2 y_1 x_2$, $D_0 = x_1 y_2$, $D_1 = \gamma_1 (y_2 + \gamma_2 y_1)$, and $R = \frac{N}{(1+\phi) D_0}$.
   Since $\frac{d^2\Pi_{\text{gross}}}{dq^2} = -\frac{2 N D_0 D_1}{(D_0 + D_1 q)^3} < 0$, the unique global maximizer satisfying $\left.\frac{d\Pi_{\text{gross}}}{dq}\right|_{q^*} = 0$ is:
   $$q^* = \begin{cases} 0 & \text{if } R \le 1, \\ \dfrac{x_1 (R - 1)}{\gamma_1 (1 + \gamma_2 y_1 / y_2)(\sqrt{R} + 1)} & \text{if } R > 1. \end{cases}$$
2. **CLMM Concentrated Tick (`[P_a, P_b]`):** Given active tick liquidity $L > 0$, current spot $P \in (P_a, P_b)$, virtual reserves $x_v = L\sqrt{P}$, $y_v = L / \sqrt{P}$:
   - Exact swap inside the active tick equals constant-product on $(x_v, y_v)$, capped at exact tick boundary input:
     - Buy Base (price rises $P \to P_b$): $\Delta x_{\text{tick\_max}} = \frac{L(\sqrt{P_b} - \sqrt{P})}{\gamma}$.
     - Sell Base (price falls $P \to P_a$): $\Delta y_{\text{tick\_max}} = \frac{L(1/\sqrt{P_a} - 1/\sqrt{P})}{\gamma}$.
   - Beyond the active tick, residual liquidity depth steps down (strictly concave piecewise output).
3. **StableSwap (Curve 2-Token Invariant with Amplification $A > 0$):**
   Invariant $4A(x + y) + D = 4AD + \frac{D^3}{4xy}$. Solved for $D$ via Newton-Raphson ($< 10^{-14}$ rel. tol.). For post-input reserve $x' = x + \Delta_{\text{in}}$, post-trade $y'$ is the exact cancellation-free positive quadratic root:
   $$b = x' + \frac{D}{4A} - D, \qquad c = \frac{D^3}{16 A x'}, \qquad y' = \frac{-b + \sqrt{b^2 + 4c}}{2}, \qquad \Delta_{\text{out}} = \gamma (y - y').$$
4. **General Convex Sizing:** Because every curve is increasing and strictly concave on $[0, q_{\max}]$, `evaluate_atomic_dex_arb` uses the closed-form $q^*$ for CPMM–CPMM and bounded Brent optimization (`scipy.optimize.minimize_scalar`) for CLMM/StableSwap/mixed routes, clamped to $q_{\max} = \min(L_{\text{prov}}, q_{\text{cap,1}}, q_{\text{cap,2}})$.

---

### Vector 2 — Zero-Capital DeFi Liquidation & Causal OEV Bidding

**Mechanics:**
1. **Health Factor & Eligibility:**
   $$HF = \frac{C_{\text{ora}} \cdot LT}{D_{\text{ora}}}.$$
   If $HF \ge 1.0$: skip (`HEALTHY_SKIP`). If $C_{\text{ora}} < D_{\text{ora}}$ or $C_{\text{mkt}} < D_{\text{mkt}}$: refuse (`BAD_DEBT_REFUSED`, $0$ loss).
2. **Close Factor & Feasible Repay Interval:**
   $$CF = \begin{cases} CF_{\text{deep}} & \text{if } HF < HF_{\text{deep}}, \\ CF_{\text{std}} & \text{otherwise}, \end{cases} \qquad R_{\max} = \min\left(CF \cdot D_{\text{ora}},\; \frac{C_{\text{ora}}}{1 + b_{\text{gross}}}\right).$$
3. **Dual Unwind Route Optimization (DEX vs Cross-Domain Perp Hedge):**
   For debt repay $R \in (0, R_{\max}]$, collateral seized at oracle price is $Q_{\text{seized,ora}} = R(1 + b_{\text{net}})$ and valued at market price $Q_{\text{seized,mkt}} = Q_{\text{seized,ora}} \cdot \frac{P_{\text{col,mkt}}}{P_{\text{col,ora}}}$.
   - **Route A — Atomic DEX Unwind:** Pays CPMM/AMM impact $s_{\text{dex}}(Q_{\text{seized,mkt}})$ and flashloan fee $\phi R$; requires zero working margin ($M = G_{\text{buf}}$).
   - **Route B — Cross-Domain CEX/HyperCore Perp Hedge:** Shorts perpetual at taker + slippage $c_{\text{perp}}(Q_{\text{seized,mkt}})$, pays non-atomic hedge latency risk $Q_{\text{seized,mkt}} \cdot \frac{1}{2}\sigma\sqrt{\Delta t / T_{\text{yr}}}$, posts perp margin $M_{\text{perp}} = Q_{\text{seized,mkt}} / L_{\text{perp}}$, and captures dramatically lower slippage on multi-million-dollar liquidations.
   - Optimal repay $R^*$ maximizes $\Pi_{\text{gross}}(R)$ on $(0, R_{\max}]$; net expected profit and max OEV bid $B_{\max}$ follow §2.3.

---

### Vector 3 — Peg-Dislocation, LST & Pendle PT/YT Atomic Mint-Redeem Flash-Arb

Three structural parity sub-strategies executed atomically with 0-bp flashloans:

1. **Stablecoin Atomic PSM / Mint-Redeem (`stablecoin_psm`):**
   - Discount ($P_{\text{mkt}} < P_{\text{par}}$): flash-borrow $q$ Quote $\to$ buy discounted stablecoin on AMM $\to$ redeem atomically at $P_{\text{par}}(1 - f_{\text{redeem}})$ $\to$ repay $(1 + \phi)q$.
   - Premium ($P_{\text{mkt}} > P_{\text{par}}$): flash-borrow $q$ Quote $\to$ mint atomically at $P_{\text{par}}(1 + f_{\text{mint}})$ $\to$ sell into AMM $\to$ repay $(1 + \phi)q$.
2. **LST Atomic Stake/Redeem (`lst_atomic`):**
   - Premium ($P_{\text{lst}} > P_{\text{nav}}$): flash-borrow underlying $\to$ mint LST at NAV $(1 + f_{\text{mint}})$ $\to$ sell on AMM $\to$ repay.
   - Discount ($P_{\text{lst}} < P_{\text{nav}}$, instant liquidity buffer available): flash-borrow underlying $\to$ buy discounted LST on AMM $\to$ atomic instant-redeem at NAV $(1 - f_{\text{redeem}})$ $\to$ repay.
3. **Pendle PT + YT $\neq$ SY Exact Parity (`pendle_pt_yt`):**
   At every instant prior to maturity, $1\text{ SY} \equiv 1\text{ PT} + 1\text{ YT}$ inside Pendle's `YieldContract`:
   - **Discount Parity ($P_{\text{PT}} + P_{\text{YT}} < 1$):** Flash-borrow $q$ SY $\to$ buy $n$ PT + $n$ YT on Pendle AMMs $\to$ atomically redeem $n(\text{PT} + \text{YT}) \to n(1 - f_{\text{redeem}})\text{ SY}$ $\to$ repay $(1 + \phi)q$.
   - **Premium Parity ($P_{\text{PT}} + P_{\text{YT}} > 1$):** Flash-borrow $q$ SY $\to$ atomically mint $q(1 - f_{\text{mint}})$ pairs of $(\text{PT}, \text{YT})$ $\to$ sell both on AMMs $\to$ repay $(1 + \phi)q$.

**Mandatory Institutional Guards:**
- **Protocol Cap:** $q^* \le C_{\text{protocol}}$ (strictly enforced).
- **Oracle Freshness:** Reject if `oracle_age_s > max_oracle_age_s`.
- **Solvency / Death-Spiral Circuit Breaker:** Reject if `backing_ratio < 0.98` or `|depeg_velocity_bp_per_h| > 150.0` (consistent with `apex/strategies/peg_and_yield_arb.py`).

---

### Vector 4 — One-Tx Institutional Debt Refinancing & Atomic Leverage-Loop Construct/Unwind

Zero MEV builder competition (self-originated private state transition) and strictly quantifiable NPV:

#### 4.1 One-Transaction Debt / Collateral Refinancing (`debt_refinance`)
Migrate debt $D$ from Venue A (APR $r_A$) to Venue B (APR $r_B < r_A$) over planned horizon $H$ days using a 0-bp flashloan:
- Rate spread saved: $\Delta r_{\text{bp}} = 10{,}000 (r_A - r_B)$.
- Annual dollar savings: $\text{Save}_{\text{ann}} = D (r_A - r_B)$.
- Atomic transition cost: $C_{\text{tx}} = D \phi + G_{\text{total}} + D s_{\text{rebal}}$.
- Break-even holding horizon:
  $$T_{\text{BE}} = \frac{365 \cdot C_{\text{tx}}}{D (r_A - r_B)} \quad \text{days}.$$
- Holding-horizon NPV (discounted at cost of capital $r_{\text{cap}}$):
  $$\text{NPV}(H) = \frac{D (r_A - r_B) (H / 365)}{1 + r_{\text{cap}} (H / 365)} - C_{\text{tx}}.$$
- **Liquidation-Gap Risk Eliminated:** A naive multi-step migration leaves notional $D$ exposed across $k$ sequential blocks ($\Delta t_{\text{gap}}$ seconds) with expected adverse volatility risk $D \cdot \sigma_{\text{ann}} \sqrt{\Delta t_{\text{gap}} / T_{\text{yr}}}$ plus $k \times G_{\text{step}}$ gas. One-tx flash refinancing drives $\Delta t_{\text{gap}} \to 0$.

#### 4.2 Atomic 4x–8x Carry Loop Construct & Unwind (`leverage_loop_construct` / `leverage_loop_unwind`)
With initial equity $E_0$, target leverage $L \in (1, L_{\max}]$ (where $L_{\max} = \frac{1}{1 - \text{LTV}_{\max}}$), collateral yield $y_{\text{col}}$, borrow APR $r_{\text{borrow}}$, and liquidation threshold $LT$:
- Flashloan notional: $Q_{\text{fl}} = (L - 1) E_0$.
- Post-loop state: Collateral $C = L E_0$, Debt $D = (L - 1) E_0$.
- **Net Leveraged Carry ROE:**
  $$\text{ROE}_{\text{loop}} = L \cdot y_{\text{col}} - (L - 1) \cdot r_{\text{borrow}}.$$
- **Entry Health Factor & Liquidation Distance:**
  $$HF_0 = \frac{L \cdot LT}{L - 1}, \qquad d_{\text{liq}} = \left(1 - \frac{1}{HF_0}\right) \times 100\% = \left(1 - \frac{L - 1}{L \cdot LT}\right) \times 100\%.$$
- **Stress Health Factor** under collateral shock $\delta_{\text{shock}} \in (0, 1)$:
  $$HF_{\text{stress}} = HF_0 \cdot (1 - \delta_{\text{shock}}).$$
  Execution is **rejected** if $HF_{\text{stress}} \le HF_{\text{stress,min}}$ (default `1.05`).
- **Borrow-Rate Spike Break-Even:**
  $$r_{\text{borrow}}^{\text{BE}} = \frac{L}{L - 1} y_{\text{col}}, \qquad \Delta r_{\text{cushion}} = r_{\text{borrow}}^{\text{BE}} - r_{\text{borrow}}.$$
- **Iterative Loops Avoided:** Naive deposit-borrow looping at max LTV requires $k = \left\lceil \frac{\ln(1 - (L - 1)(1 - \text{LTV})/\text{LTV})}{\ln(\text{LTV})} \right\rceil$ sequential transactions. One atomic flash-loop compresses $k$ transactions into 1 with zero temporary unhedged window.

---

### Vector 5 — Just-In-Time (JIT) Single-Block Concentrated Liquidity & UniV4 Hook Flash Accounting

When a whale swap of size $S$ targets a concentrated liquidity pool (fee tier $f = f_{\text{bp}}/10^4$, active tick liquidity $K_{\text{base}}$), a JIT LP flash-borrows $K_{\text{jit}}$, mints a tight tick immediately before the swap, burns immediately after, and hedges absorbed inventory.

1. **Liquidity Share & Fee Captured:**
   $$\alpha = \frac{K_{\text{jit}}}{K_{\text{base}} + K_{\text{jit}}}, \qquad F_{\text{jit}} = \alpha \cdot f \cdot S.$$
2. **Inventory Absorbed & Adverse Selection (Post-Block LVR + Unwind Cost):**
   The JIT position absorbs $\Delta I = \alpha S$ of directional inventory across the block. Its expected adverse selection / LVR cost combines:
   - **Informed swap toxicity markout:** $\text{LVR}_{\text{toxic}} = \Delta I \cdot \theta_{\text{inf}} \cdot \delta_{\text{impact}}$, where $\theta_{\text{inf}} \in [0, 1]$ is the informed-flow fraction and $\delta_{\text{impact}}$ is the swap's post-trade price impact.
   - **Post-block diffusive LVR** over $\Delta t = t_{\text{block}} + t_{\text{hedge}}$ at annualized volatility $\sigma_{\text{ann}}$:
     $$\text{LVR}_{\text{vol}} = \Delta I \cdot \frac{1}{2} \sigma_{\text{ann}} \sqrt{\frac{\Delta t}{T_{\text{yr}}}}.$$
   - **External hedge/unwind execution cost:** $C_{\text{unwind}} = \Delta I \cdot c_{\text{unwind}}$.
   - **Flashloan fee:** $C_{\text{fl}} = K_{\text{jit}} \cdot \phi$ (zero under Uniswap V4 `unlock()` flash accounting, which also cuts mint+burn ERC-20 transfer gas by ~40%).
3. **Exact Profitability & Closed-Form Go/No-Go Boundaries:**
   $$\Pi_{\text{pre}} = \alpha S \cdot \underbrace{\left(f - c_{\text{unwind}} - \theta_{\text{inf}}\delta_{\text{impact}} - \frac{1}{2}\sigma_{\text{ann}}\sqrt{\frac{\Delta t}{T_{\text{yr}}}}\right)}_{e_{\text{unit}}} - \phi K_{\text{jit}} - G_{\text{eff}}, \qquad \Pi_{\text{net}} = w(1 - \tau)\Pi_{\text{pre}}.$$
   - **Exact Volatility Ceiling ($\sigma_{\max}$):** Setting $e_{\text{unit}} - \frac{\phi K_{\text{jit}}}{\alpha S} = 0$:
     $$\sigma_{\max} = \frac{2\left(f - c_{\text{unwind}} - \theta_{\text{inf}}\delta_{\text{impact}} - \frac{\phi K_{\text{jit}}}{\alpha S}\right)}{\sqrt{\Delta t / T_{\text{yr}}}}.$$
     **Theorem:** For any $\sigma_{\text{ann}} \ge \sigma_{\max}$, JIT liquidity is **strictly negative-EV for every whale swap size $S > 0$** (explaining empirically why JIT concentrates in 30–100 bp pools during calm/uninformed retail flow and fails on toxic 1–5 bp pools during vol spikes!).
   - **Exact Minimum Swap Size ($S_{\min}$):** Whenever $e_{\text{unit}} > 0$,
     $$S_{\min} = \frac{G_{\text{eff}} + \phi K_{\text{jit}}}{\alpha \cdot e_{\text{unit}}}.$$
   - **Exact Minimum Fee Tier ($f_{\min}$):**
     $$f_{\min} = c_{\text{unwind}} + \theta_{\text{inf}}\delta_{\text{impact}} + \frac{1}{2}\sigma_{\text{ann}}\sqrt{\frac{\Delta t}{T_{\text{yr}}}} + \frac{G_{\text{eff}} + \phi K_{\text{jit}}}{\alpha S}.$$

---

### Vector 6 — Cross-Domain Hybrid Flashloan + CEX/Perp Hedge & Intent-Solver Flash-Bridging

**The Institutional Scale Multiplier:** Intent-based venues (CoW Swap, UniswapX, 1inch Fusion) and cross-domain HyperEVM $\leftrightarrow$ HyperCore / Intafaced Exchange flows allow a solver to:
1. Fund the **on-chain settlement leg** via **0-bp flashloan** (Balancer V3 / Morpho Blue / Uniswap V4) — tying up **$0** of idle on-chain spot balance.
2. Simultaneously lock the spread on the **off-chain/CLOB leg** using pre-positioned perpetual margin:
   $$M_{\text{posted}} = \frac{N_{\text{concurrent}} \cdot Q_{\text{fill}}}{L_{\text{perp}}} \cdot (1 + b_{\text{margin}}).$$
3. **Per-Fill Economics (Honest Friction + Leg-Mismatch Stress):**
   - Gross edge: $E_{\text{gross}} = Q_{\text{fill}} \cdot s_{\text{gross}}$.
   - Direct costs: $C_{\text{direct}} = Q_{\text{fill}}(\phi + c_{\text{dex}} + c_{\text{perp}} + c_{\text{slip}} + c_{\text{rebal}}) + G_{\text{total}}$.
   - Non-atomic hedge latency risk: $L_{\text{lat}} = Q_{\text{fill}} \cdot \frac{1}{2}\sigma_{\text{ann}}\sqrt{\Delta t_{\text{hedge}} / T_{\text{yr}}}$.
   - Expected leg-mismatch unwind cost: $L_{\text{mis,exp}} = p_{\text{mismatch}} \cdot Q_{\text{fill}} \cdot c_{\text{unwind,stress}}$.
   - **Worst-Case $k\sigma$ Single-Fill Leg-Mismatch Stress Loss:**
     $$L_{\text{mis,stress}} = Q_{\text{fill}} \cdot \left(k_{\text{stress}}\sigma_{\text{ann}}\sqrt{\frac{\Delta t_{\text{hedge}}}{T_{\text{yr}}}} + c_{\text{unwind,stress}}\right).$$
   - **Hard Solvency Gate:** Reject if $L_{\text{mis,stress}} \ge 0.50 \cdot M_{\text{posted}}$ (prevents a single leg-mismatch from triggering margin liquidation).
4. **Capital Velocity Multiplier & RoMC Uplift:**
   $$\text{CVM} = \frac{N_{\text{fills/day}} \cdot Q_{\text{fill}}}{M_{\text{posted}}}, \qquad \text{RoMC}_{\text{ann}} = \frac{N_{\text{fills/day}} \cdot \mathbb{E}[\Pi_{\text{fill,net}}] \times 365}{M_{\text{posted}}}.$$
   Compared against a naive pre-positioned spot model requiring $M_{\text{naive}} = M_{\text{posted}} + N_{\text{concurrent}} Q_{\text{fill}}$, 0-bp flash-bridging achieves a capital-efficiency uplift multiple of:
   $$\text{Uplift} = \frac{M_{\text{posted}} + N_{\text{concurrent}} Q_{\text{fill}}}{M_{\text{posted}}} = 1 + \frac{L_{\text{perp}}}{1 + b_{\text{margin}}}.$$
   At $L_{\text{perp}} = 5\times$ and $b_{\text{margin}} = 0.35$, 0-bp flash-bridging delivers a **4.70x RoMC multiplier** on identical flow before even counting multi-chain balance fragmentation savings.

---

## 4. Unified Capital-Efficiency Ranking & Causal Historical Replay

### 4.1 Multi-Vector Allocator (`rank_flashloan_opportunities`)
Heterogeneous opportunities across Vectors 1–6 are normalized into a common `VectorOpportunity` contract, filtered strictly on:
1. `executable == True`
2. `expected_net_profit_usd > min_net_profit_usd`
3. `stress_adjusted_ev_usd > 0.0` (expected net profit minus stress-weighted tail haircut)
4. `annualized_romc >= min_romc_ann`

Eligible opportunities are ranked deterministically (supporting `net_profit_usd`, `annualized_romc`, or risk-adjusted `composite` scoring) and allocated sequentially under hard portfolio caps:
- Total posted margin budget (`total_margin_budget_usd`)
- Total gas budget (`max_gas_budget_usd`)
- Aggregate tail stress-loss budget (`max_stress_loss_budget_usd`)
- Per-vector margin concentration cap (`max_single_vector_margin_frac`)

### 4.2 Strictly Causal Replay (`simulate_flashloan_stream_causal`)
Per `docs/GROUND_TRUTH.md` §0.2 & §6:
- Events are processed in strictly non-decreasing `event_ts` order.
- Any quote with `quote_ts > event_ts` (future leak) or `event_ts - quote_ts > max_quote_age_ms` (stale quote) is rejected.
- Causal adaptive risk controls (EWMA revert tracker, daily gas cap, intraday drawdown circuit breaker) update strictly **after** event $t$ settles, so event $t$ sees only state from timestamps $< t$.
- Verified by mandatory **bit-for-bit lookahead invariance** and **label-shuffling null control** tests in `tests/test_flashloan_master_engine.py`.

---

## 5. Pre-Registered Empirical Validation Protocol & Kill Criteria (`GROUND_TRUTH.md` §5)

Before any vector advances from offline simulation (`DRY_RUN_PLAN_ONLY`) to shadow recording:
1. **Registration:** Merge formal hypotheses into `docs/HL_EDGE.md` and increment `apex/trials.py:REGISTRY_TRIALS`.
2. **Holdout Discipline:** Chronological 60/40 dev/holdout split; holdout opened once behind `apex/validation/holdout.open_once`.
3. **Mandatory Stress Checks:** Every vector must remain strictly positive EV under **2x gas/fee stress**, **+1-block execution delay**, and empirical 75th-percentile builder tips.
4. **Portfolio Gates (`PORTFOLIO_GATES`):** $\ge 100$ non-overlapping events, Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ at firm `REGISTRY_TRIALS`, bootstrap 95th-percentile max drawdown $< 25\%$.
5. **Absolute Safety Boundary:** Zero wallets, zero signing code, zero network calls, and zero mainnet/testnet order paths exist in this engine. Live capital requires explicit owner authorization identifying exact action and target.
