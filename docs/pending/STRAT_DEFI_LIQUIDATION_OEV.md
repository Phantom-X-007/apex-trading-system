# DeFi Liquidation Keeper, OEV & Zero-Capital Flashloan Collateral Liquidator Specification

**Module:** `apex/strategies/defi_liquidation_keeper.py`
**Test Suite:** `tests/test_defi_liquidation_keeper.py`
**Status:** Offline Research & Simulation Spec — **PENDING REGISTRATION** (lives in `docs/pending/`; NOT yet merged into `docs/HL_EDGE.md` or `apex/trials.py`)
**Compliance:** Strictly adheres to `docs/GROUND_TRUTH.md` (§0, §1, §5, §6) and `AGENTS.md`

---

## 0. Legal Scope, Safety Boundary & Strategy Thesis

### 0.1 Protocol-Intended Legal Keeper Role
DeFi lending protocols (Aave V3, Morpho Blue, Compound V3, Kamino Lend, HyperLend/Felix) rely on permissionless **liquidation keepers** as a core solvency mechanism. When a borrower's risk-adjusted collateral falls below their debt (`HF < 1.0`), the protocol's own smart contracts explicitly incentivize any third party to repay part or all of the debt in exchange for seizing collateral at a protocol-defined **liquidation bonus** ($4\%\text{--}10\%$).

This strategy operates **strictly within permissionless protocol design**:
- **Permitted (In Scope):** Atomic zero-capital flashloan liquidations of organically insolvent positions (`HF < 1.0`), causal Oracle Extractable Value (OEV) readiness using public CEX/Hyperliquid reference feeds versus public on-chain oracle deviation thresholds, and private bundle submission (Flashbots/BuilderNet/Jito) to eliminate failed-transaction gas burn.
- **Strictly Prohibited (Out of Scope):** Sandwich attacks, front-running user swaps, oracle price manipulation, flashloan governance/re-entrancy exploits, or unauthorized live execution.

### 0.2 Offline Simulation Boundary
`apex/strategies/defi_liquidation_keeper.py` is a **pure mathematical and causal simulation library** (`stdlib + numpy` only):
- Zero private keys, zero wallets, zero transaction signing, zero RPC/HTTP/WebSocket calls, zero filesystem I/O.
- Every output structure is deterministic and strictly JSON-safe (`allow_nan=False`).
- Any future transition from offline replay to live shadow/keeper infrastructure requires formal `docs/HL_EDGE.md` registration, clearing `docs/GROUND_TRUTH.md` §5–§6 statistical/execution gates, and explicit owner authorization identifying the exact chain, contract, and risk cap.

---

## 1. Lending Protocol Health Factor & Close-Factor Mathematics

### 1.1 Multi-Collateral / Multi-Debt Health Factor
Consider a borrower position $p$ holding collateral token quantities $\{c_i \ge 0\}_{i \in \mathcal{C}}$ with per-asset protocol **Liquidation Thresholds** $\text{LT}_i \in (0, 1]$, and debt token quantities $\{d_j \ge 0\}_{j \in \mathcal{D}}$. Given on-chain oracle USD prices $P^{\text{ora}}_a(t) > 0$ at UTC timestamp $t$:

$$V_C(t) = \sum_{i \in \mathcal{C}} c_i \, P^{\text{ora}}_i(t), \qquad
V_C^{\text{LT}}(t) = \sum_{i \in \mathcal{C}} c_i \, P^{\text{ora}}_i(t) \, \text{LT}_i, \qquad
V_D(t) = \sum_{j \in \mathcal{D}} d_j \, P^{\text{ora}}_j(t).$$

The borrower's **Health Factor** is:

$$\text{HF}(t) = \begin{cases} +\infty & \text{if } V_D(t) = 0, \\ \dfrac{V_C^{\text{LT}}(t)}{V_D(t)} = \dfrac{\sum_{i \in \mathcal{C}} c_i \, P^{\text{ora}}_i(t) \, \text{LT}_i}{\sum_{j \in \mathcal{D}} d_j \, P^{\text{ora}}_j(t)} & \text{if } V_D(t) > 0. \end{cases}$$

- **Liquidatability predicate:**
  $$\text{is\_liquidatable}(t) \iff \big(V_D(t) > 0\big) \land \big(\text{HF}(t) < 1.0\big).$$
  At exact boundary $\text{HF}(t) = 1.0$, the position is still healthy (not liquidatable).
- **Distance to liquidation (%):**
  The exact uniform collateral price drop required to push $\text{HF}(t)$ down to $1.0$ is:
  $$\delta_{\text{col}}(t) = \begin{cases} 100.0 & \text{if } V_D(t) = 0, \\ -100.0 & \text{if } V_D(t) > 0 \land \text{HF}(t) = 0, \\ \left(1 - \dfrac{1}{\text{HF}(t)}\right) \times 100\% & \text{if } V_D(t) > 0 \land \text{HF}(t) > 0. \end{cases}$$
  Notice that $\delta_{\text{col}}(t) > 0$ when $\text{HF} > 1.0$ (buffer remaining), $\delta_{\text{col}}(t) = 0$ at $\text{HF} = 1.0$, and $\delta_{\text{col}}(t) < 0$ when $\text{HF} < 1.0$. We also track the linear Health Factor margin $\delta_{\text{HF}}(t) = (\text{HF}(t) - 1.0) \times 100\%$ for diagnostics.
- **Raw collateral ratio & insolvency indicator:**
  $$\text{CR}(t) = \frac{V_C(t)}{V_D(t)}, \qquad \text{is\_underwater}(t) \iff \big(V_D(t) > 0\big) \land \big(V_C(t) < V_D(t)\big).$$

### 1.2 Close-Factor Rules & Solvency-Restoration Theorem
When $\text{HF}(t) < 1.0$, lending protocols cap the fraction of target debt a liquidator may repay in a single call via the **close factor** $\text{CF} \in (0, 1]$:

$$\text{CF}\big(\text{HF}(t),\, V_D(t)\big) = \begin{cases} 0.0 & \text{if } \text{HF}(t) \ge 1.0, \\ \text{CF}_{\text{deep}} & \text{if } \text{HF}(t) < \text{HF}_{\text{deep}} \;\lor\; V_D(t) \le V_{\text{dust}}, \\ \text{CF}_{\text{std}} & \text{if } \text{HF}_{\text{deep}} \le \text{HF}(t) < 1.0 \;\land\; V_D(t) > V_{\text{dust}}. \end{cases}$$

For Aave V3 / Kamino / HyperLend-style protocols:
- **Standard band** ($0.95 \le \text{HF} < 1.0$, above dust): $\text{CF}_{\text{std}} = 0.50$ (at most 50% of debt repaid in one liquidation).
- **Deep / dust band** ($\text{HF} < 0.95$ or small-dust position $V_D \le V_{\text{dust}}$): $\text{CF}_{\text{deep}} = 1.00$ (up to 100% of debt repayable to clear critically distressed or uncollectible dust accounts).
  *(Note: Aave V3 governance sets mainnet `MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD = $2,000`; the simulator profiles default `dust_debt_usd = 50.0` so small synthetic unit tests cleanly separate the 50% vs 100% regime while preserving explicit dust-override behavior; live integrations must read `CLOSE_FACTOR_HF_THRESHOLD` and dust constants on-chain.)*
- **Isolated / Comet protocols** (Morpho Blue, Compound V3): $\text{CF}_{\text{std}} = \text{CF}_{\text{deep}} = 1.00$ (full liquidation permitted immediately upon crossing $\text{HF} < 1.0$).

**Solvency-Restoration Theorem:** Repaying $R > 0$ of debt and seizing $R(1 + b)$ of collateral with threshold $\text{LT}$ changes the Health Factor from $\text{HF}_0 = \frac{V_C \cdot \text{LT}}{V_D}$ to:

$$\text{HF}_1 = \frac{(V_C - R(1 + b))\,\text{LT}}{V_D - R} = \frac{V_D \, \text{HF}_0 - R \cdot \text{LT}(1 + b)}{V_D - R}.$$

Therefore $\text{HF}_1 > \text{HF}_0 \iff \text{LT}(1 + b) < \text{HF}_0$ (and a single liquidation can restore $\text{HF}_1 \ge 1.0$ whenever $\text{LT}(1 + b) < 1.0$ and $V_C > V_D$). For example, with $\text{LT} = 0.85$ and $b = 0.05$, $\text{LT}(1 + b) = 0.8925 < 1.0$, so every standard 50% liquidation strictly heals the borrower's Health Factor.

### 1.3 Protocol Parameter Profiles (`PROTOCOL_PROFILES`)
All parameters below are **baseline research profiles** reflecting typical 2025–2026 blue-chip markets. Governance-mutable asset parameters (LT, bonus, protocol liquidation fee cut, dust thresholds) MUST be queried directly from on-chain registries before any future live deployment.

| Profile Key | Protocol / Chain | Liq. Bonus $b$ (bp) | $\text{CF}_{\text{std}}$ | $\text{CF}_{\text{deep}}$ | $\text{HF}_{\text{deep}}$ | Native Flashloan Fee $\phi$ (bp) | Avg Gas (USD) | Private Bundle | Typical Builder Tip Share $\tau$ |
|---|---|---:|---:|---:|---:|---:|---:|---|---:|
| `aave_v3_arb` | Aave V3 (Arbitrum) | 500 (5.0%, 4–10% range) | 0.50 | 1.00 | 0.95 | 5.0 *(0.0 via BalV3/UniV4)* | $0.25 | No (FCFS/Timeboost) | 0.20 |
| `morpho_blue_base` | Morpho Blue (Base) | 450 (~4.4% LIF @ 86% LLTV) | 1.00 | 1.00 | 0.95 | 0.0 (Singleton) | $0.08 | Yes (Flashbots/BuilderNet) | 0.35 |
| `compound_v3_eth` | Compound V3 Comet (ETH L1) | 600 (6.0%, 5–8% range) | 1.00 | 1.00 | 0.95 | 0.0 *(via BalV3/Morpho/UniV4)* | $18.00 | Yes (Flashbots PBS) | 0.85 |
| `kamino_sol` | Kamino Lend (Solana) | 600 (6.0%, 5–10% range) | 0.50 | 1.00 | 0.95 | 0.0 (Native/Marginfi) | $0.02 | Yes (Jito Bundles) | 0.60 |
| `hyperlend_hyperevm` | HyperLend / Felix (HyperEVM) | 650 (6.5%, 5–10% range) | 0.50 | 1.00 | 0.95 | 5.0 *(0.0 via flash swap)* | $0.08 | No (Native sequencer) | 0.15 |

*Morpho Blue Dynamic Bonus Reference:* Morpho Blue computes its Liquidation Incentive Factor from each market's immutable $\text{LLTV}$ via:
$$\text{LIF}(\text{LLTV}) = \min\!\left(1.15,\; \frac{1}{0.3 \cdot \text{LLTV} + 0.7}\right), \qquad b_{\text{bp}} = 10{,}000 \cdot (\text{LIF} - 1).$$
For $\text{LLTV} = 0.86$, $\text{LIF} = 1 / 0.958 \approx 1.04384$ ($438.4\text{ bp}$); for $\text{LLTV} = 0.77$, $\text{LIF} \approx 1.0741$ ($741\text{ bp}$).

---

## 2. Zero-Capital Atomic Flashloan Liquidation & Optimal Sizing

### 2.1 Atomic Execution Pipeline (Zero Principal at Risk)
Inside a single atomic transaction (or ordered Jito bundle), the keeper holds **$0.00 working inventory**:

1. **Flash-Borrow Debt Asset:** Borrow $R$ USD worth of debt token $D$ from the lowest-fee liquidity source on the same chain:
   - **Tier-1 (0.0 bp):** Balancer V3 Transient Vault, Morpho Blue Singleton, Uniswap V4 EIP-1153 Flash Accounting (`unlock`/`take`/`settle`), Solana Kamino / Marginfi.
   - **Tier-2 Fallback (5.0 bp):** Aave V3 `flashLoanSimple` (`FLASHLOAN_PREMIUM_TOTAL = 5 bp`).
   - Repayment due at transaction end: $R_{\text{due}} = R \cdot (1 + \phi)$, where $\phi = \text{flashloan\_fee\_bp} / 10^4$.
2. **Repay & Seize Collateral:** Execute `liquidationCall` for repay value $R$, receiving collateral units:
   $$q_C(R) = \frac{R \cdot (1 + b_{\text{net}})}{P^{\text{ora}}_C}, \qquad b_{\text{net}} = b \cdot (1 - \psi_{\text{proto}})$$
   where $\psi_{\text{proto}} \in [0, 1)$ is any optional protocol liquidation fee cut of the bonus (e.g., Aave V3 governance fee on the bonus; default $0$).
   Total collateral removed from the borrower is $R(1 + b) / P^{\text{ora}}_C$, which cannot exceed the borrower's available target collateral $V_{C,\text{tgt}}$.
3. **Feasible Repay Bounds:**
   $$R_{\text{cf}} = \text{CF}(\text{HF}, V_D) \cdot V_{D,\text{tgt}}, \qquad
     R_{\text{col}} = \frac{V_{C,\text{tgt}}}{1 + b}, \qquad
     R_{\max} = \min(R_{\text{cf}},\, R_{\text{col}}).$$
4. **Finite-Depth Swap of Seized Collateral:** Liquidate $q_C(R)$ units on an on-chain DEX / AMM / HyperCore route at prevailing realizable market price $P^{\text{mkt}}_C$ (equals $P^{\text{ora}}_C$ when oracle and market coincide) with size-dependent fractional slippage $s(S_{\text{mkt}}) \in [0, 1)$ where $S_{\text{mkt}}(R) = q_C(R) P^{\text{mkt}}_C$:
   $$\text{Proceeds}(R) = S_{\text{mkt}}(R) \cdot \big(1 - s(S_{\text{mkt}}(R))\big).$$
   For a constant-product AMM ($x \cdot y = k$) with USD depth $X$ and DEX swap fee $f = f_{\text{bp}} / 10^4$ ($\gamma = 1 - f$):
   $$s_{\text{CPMM}}(S) = 1 - \frac{\gamma X}{X + \gamma S} = \frac{f X + \gamma S}{X + \gamma S}.$$
5. **Repay Flashloan, Gas & Builder Tip:**
   Let $R_{\text{mkt}} = (R / P^{\text{ora}}_D) P^{\text{mkt}}_D$ be the USD cost of repaying the debt token (equals $R$ when $P^{\text{mkt}}_D = P^{\text{ora}}_D$).
   - **Gross atomic trading profit (before gas & tip):**
     $$\Pi_{\text{gross}}(R) = \text{Proceeds}(R) - R_{\text{mkt}} \cdot (1 + \phi).$$
   - **Optimal Repay Size $R^*$:** Because finite-depth slippage grows with $R$, liquidating the full $R_{\max}$ on a whale position in a shallow DEX pool can destroy the liquidation bonus. The keeper maximizes strictly concave gross profit over the feasible interval:
     $$R^* = \arg\max_{R \in (0,\, R_{\max}]} \Pi_{\text{gross}}(R).$$
     In the exact CPMM case with $P^{\text{mkt}} = P^{\text{ora}}$, $\Pi_{\text{gross}}(R)$ has closed-form unconstrained optimum:
     $$R^*_{\text{CPMM}} = \begin{cases} 0 & \text{if } \gamma(1 + b_{\text{net}}) \le 1 + \phi, \\ \dfrac{X}{\gamma(1 + b_{\text{net}})} \left(\sqrt{\dfrac{\gamma(1 + b_{\text{net}})}{1 + \phi}} - 1\right) & \text{otherwise}, \end{cases}$$
     clamped to $[0, R_{\max}]$. For any general monotone `dex_slippage_fn`, `size_and_price_liquidation` solves $\max_{R \in (0, R_{\max}]} \Pi_{\text{gross}}(R)$ deterministically via coarse log-linear bracketing plus 60-step golden-section refinement (with exact boundary evaluation at $R_{\max}$).
   - **Pre-tip surplus, builder tip & net atomic profit:**
     $$S_{\text{pre}} = \Pi_{\text{gross}}(R^*) - G, \qquad
       \text{Tip} = \tau \cdot \max(0,\, S_{\text{pre}}), \qquad
       \Pi_{\text{net}} = S_{\text{pre}} - \text{Tip} = (1 - \tau) S_{\text{pre}}$$
     where $G \ge 0$ is execution gas USD and $\tau \in [0, 1]$ is the competitive builder tip share (`tip_share`).
   - **Atomic ROI (basis points on flash-borrowed notional):**
     $$\text{ROI}_{\text{bp}} = \frac{\Pi_{\text{net}}}{R^*} \times 10{,}000.$$
   - **0 bp vs 5 bp Flashloan Advantage:** Switching from Aave V3 (`5 bp`) to Balancer V3 / Morpho Blue / Uniswap V4 (`0 bp`) increases gross profit by $\Delta \Pi_{\text{gross}} = 0.0005 \cdot R^*$ USD on every liquidation and lowers the minimum net bonus required to clear slippage by $5\text{ bp}$ — which directly translates into winning competitive builder auctions (Section 4).

---

## 3. Oracle Extractable Value (OEV) Latency Window (Strictly Causal)

### 3.1 Push-Oracle Deviation & Heartbeat Mechanics
Major DeFi lending markets price collateral via decentralized push oracles (Chainlink, Chronicle, Pyth pull-push keepers) that only update on-chain when at least one trigger fires:
1. **Deviation threshold breach:**
   $$\Delta_a(t) = \frac{\big|P^{\text{ref}}_a(t) - P^{\text{ora}}_a(t)\big|}{P^{\text{ora}}_a(t)} \times 10{,}000 \;\ge\; \Delta_{\text{thresh}}$$
   typically $\Delta_{\text{thresh}} \in [50, 100]\text{ bp}$ ($0.5\%\text{--}1.0\%$ for ETH/BTC/SOL majors; $1\%\text{--}2\%$ for long-tail assets).
2. **Heartbeat expiration:** elapsed time since last oracle write $\tau_{\text{age}}(t) = t - t_{\text{last\_ora}} \ge H$ (e.g., $H = 3600\text{ s}$ on Chainlink L1/L2, $H = 60\text{ s}$ on Pyth/HyperEVM).

Meanwhile, faster centralized / on-chain CLOB venues (Hyperliquid perp/spot mid, Binance/Coinbase spot) update continuously every $50\text{--}250\text{ ms}$.

### 3.2 Strictly Causal OEV Trigger Predicate
Using **strictly contemporaneous information available at time $t$** — current on-chain oracle prices $P^{\text{ora}}(t)$ and current faster reference prices $P^{\text{ref}}(t)$, with **zero peeking at $t' > t$** — we compute:
1. Current on-chain Health Factor $\text{HF}_{\text{ora}}(t) = \text{HF}(p,\, P^{\text{ora}}(t))$.
2. Implied reference-price Health Factor $\text{HF}_{\text{ref}}(t) = \text{HF}(p,\, P^{\text{ref}}(t))$.
3. Maximum absolute deviation across the borrower's active assets:
   $$\Delta_{\max}(t) = \max_{a \in \mathcal{C}_+ \cup \mathcal{D}_+} \Delta_a(t).$$

The **causal OEV trigger** flags the position when:
$$\text{OEV\_Triggered}(t) \iff \big(\text{HF}_{\text{ref}}(t) < 1.0\big) \;\land\; \big(\Delta_{\max}(t) \ge \Delta_{\text{thresh}}\big).$$

And the **pre-oracle imminent backrun window** (position still healthy on-chain, about to cross $\text{HF} < 1.0$ on the very next oracle update transaction) is:
$$\text{OEV\_Imminent}(t) \iff \big(\text{HF}_{\text{ora}}(t) \ge 1.0\big) \;\land\; \text{OEV\_Triggered}(t).$$

**Causal Window Estimate $\hat{w}(t)$ (seconds until expected on-chain liquidatability):**
- If $\text{HF}_{\text{ora}}(t) < 1.0$: $\hat{w}(t) = 0.0\text{ s}$ (already liquidatable on-chain now).
- Else if $\text{OEV\_Imminent}(t)$: an oracle update transaction is expected within the oracle propagation/block inclusion lag $L_{\text{ora}}$ (scaled inversely by overshoot ratio $\Delta_{\text{thresh}} / \Delta_{\max}(t)$, clamped to $[0.25\, L_{\text{ora}},\, L_{\text{ora}}]$ and capped by remaining heartbeat $\max(0, H - \tau_{\text{age}}(t))$).
- Else if $\text{HF}_{\text{ref}}(t) < 1.0$ but $\Delta_{\max}(t) < \Delta_{\text{thresh}}$: the position is implied underwater on CEX, but the oracle deviation threshold has not yet fired; expected update wait is remaining heartbeat $\max(0, H - \tau_{\text{age}}(t))$ unless price continues moving.
- Else ($\text{HF}_{\text{ref}}(t) \ge 1.0$): $\hat{w}(t) = \text{None}$ (healthy under both oracle and reference).

This enables an OEV keeper to pre-stage calldata, flashloan route selection, and builder bundle bids *before* the oracle transaction confirms — capturing exact backrun priority right behind the Chainlink/Pyth `transmit()` transaction without ever using future bars.

---

## 4. Bad-Debt Detection, Builder Tip Equilibrium & Failure Modes

### 4.1 Bad-Debt Detection & Refusal (`BAD_DEBT_REFUSED`)
When collateral gaps down faster than keepers or oracles can liquidate, a borrower becomes **insolvent (bad debt)**: their remaining collateral cannot cover their debt plus execution friction. Blindly liquidating insolvent or illiquid accounts causes the keeper to **eat protocol bad debt** or suffer immediate execution loss.

`size_and_price_liquidation` enforces a **two-layer bad-debt refusal gate** (returning `STATUS_BAD_DEBT_REFUSED` with `executable=False`, `optimal_repay_usd=0.0`, and `net_profit_usd=0.0` — zero loss):
1. **Position Insolvency Check:** If total collateral value is strictly less than total debt value under either oracle prices or realizable market prices ($V_C^{\text{ora}} < V_D^{\text{ora}}$ or $V_C^{\text{mkt}} < V_D^{\text{mkt}}$), the borrower is already underwater and refused immediately.
2. **Realizable Recovery Check:** Even when oracle prices appear marginally solvent, if for every feasible repay $R \in (0, R_{\max}]$ the post-slippage DEX proceeds fail to cover debt repayment plus flashloan fee:
   $$S_{\text{mkt}}(R)\big(1 - s(S_{\text{mkt}}(R))\big) \le R_{\text{mkt}}(1 + \phi) \quad \Longleftrightarrow \quad \Pi_{\text{gross}}(R^*) \le 0,$$
   the collateral is economically underwater relative to debt + slippage + flashloan fee (`collateral_value < debt_repaid * (1 + fl_fee + slip)`), and the liquidation is refused with zero loss.

Only positions clearing both checks proceed to the gas gate:
- If $\Pi_{\text{gross}}(R^*) > 0$ but $\Pi_{\text{gross}}(R^*) \le G$ (or $(1 - \tau)(\Pi_{\text{gross}}(R^*) - G) \le \Pi_{\min}$): classified as `GAS_UNPROFITABLE` (`executable=False`, `net_profit_usd=0.0`, projected deficit recorded).
- Otherwise: classified as `PROFITABLE_ATOMIC` (`executable=True`).

### 4.2 Competitive Searcher Gas / Tip War Equilibrium
Let $N$ searchers compete for the same liquidation with pre-tip surpluses $S_1 \ge S_2 \ge \dots \ge S_N > 0$:

1. **Private Builder Bundle Auction (Flashbots / BuilderNet / Jito — zero revert burn):**
   - Failed bundles are discarded off-chain by the block builder before inclusion ($G_{\text{rev}} = 0$).
   - With win probability $w_{\text{priv}} \in [0, 1]$, expected net profit per liquidation is:
     $$E[\Pi^{\text{priv}}] = w_{\text{priv}} \cdot (1 - \tau) S_1.$$
   - **Break-even win rate:** $w^{\text{priv}}_{\text{BE}} = 0$ (any strictly positive win rate with $\tau < 1$ is positive EV!).
   - **Asymmetric Routing / Flashloan Edge (Optimal Tip Share):** If Searcher 1 uses a $0\text{ bp}$ flashloan and deeper DEX/HyperCore routing while Searcher 2 pays $5\text{ bp}$ Aave flashloan + worse AMM slippage ($S_1 > S_2$), Searcher 1 wins the first-price auction by bidding $\text{Tip}^* = S_2 + \epsilon$, yielding optimal tip share:
     $$\tau^* = \min\!\left(1.0,\; \frac{S_2 + \epsilon}{S_1}\right) < 1.0, \qquad \Pi_{\text{net}} = S_1 - S_2 - \epsilon > 0.$$
     In a symmetric game ($S_1 = S_2$), Bertrand competition drives $\tau^* \to 1.0$ ($90\%\text{--}99\%$ to builders/OEV auctions such as API3 OEV Network, Chainlink SVR, or Uma Oval).

2. **Public Mempool / Priority Gas Auction (PGA — revert gas burn):**
   - When multiple bots race in a public mempool (or FCFS sequencer without revert protection), the winner executes and all $N - 1$ losing transactions **revert on-chain** (`"Health factor not below threshold"` or `"Insufficient collateral"`), burning revert gas $G_{\text{rev}} > 0$ (typically $40\%\text{--}60\%$ of success gas).
   - Expected net profit with win probability $w_{\text{pub}}$:
     $$E[\Pi^{\text{pub}}] = w_{\text{pub}} \cdot (1 - \tau) S_1 - (1 - w_{\text{pub}}) \cdot G_{\text{rev}}.$$
   - **Break-even win rate:**
     $$w^{\text{pub}}_{\text{BE}} = \frac{G_{\text{rev}}}{(1 - \tau) S_1 + G_{\text{rev}}} > 0.$$
     During congested L1 cascades where $G_{\text{rev}}$ spikes ($10\text{--}50$ USD) and $\tau \approx 0.85\text{--}0.95$, a public-mempool searcher with $w_{\text{pub}} < w^{\text{pub}}_{\text{BE}}$ has **strictly negative EV** even on profitable liquidations, whereas a private-bundle searcher avoids 100% of revert burn:
     $$\text{Revert Loss Avoided} = (1 - w) \cdot G_{\text{rev}} \quad \text{per contested liquidation.}$$

### 4.3 Honest Failure Modes & Operational Risks
1. **Public Mempool Revert Gas Burn:** Without private revert-protected bundles (Flashbots/Jito), losing races on Ethereum L1 or congested L2s bleeds gas continuously; small liquidations turn sharply negative EV.
2. **Illiquid Long-Tail Collateral Slippage:** Low-TVL governance/meme collateral can suffer $10\%\text{--}40\%$ AMM price impact during crashes, exceeding the $5\%\text{--}10\%$ liquidation bonus. Solved partially by convex $R^*$ partial sizing and `BAD_DEBT_REFUSED` refusal, but thin pools can also move between block simulation and execution.
3. **Oracle Stale Freeze / Sequencer Outage:** If a push oracle stalls during a 20% CEX crash (or an L2 sequencer pauses), on-chain prices remain frozen until recovery — at which point positions gap straight from $\text{HF} > 1.0$ into insolvent bad debt ($V_C < V_D$), bypassing the profitable liquidation band entirely.
4. **Protocol OEV Capture (Chainlink SVR / API3 OEV / Morpho Pre-Liquidations):** Protocols increasingly auction first-right-to-backrun oracle updates directly (rebating $60\%\text{--}90\%$ of OEV back to the protocol/LPs), compressing searcher margins to pure execution/routing efficiency ($S_1 - S_2$).
5. **Re-org / Uncle Risk & Cross-Domain Atomicity:** HyperEVM $\leftrightarrow$ HyperCore `CoreWriter` actions settle asynchronously across domains if not bridged via atomic EVM pools; multi-block hedges incur non-atomic leg risk (covered in `apex/strategies/flashloan_arb.py`).
6. **Smart Contract & Governance Parameter Drift:** Emergency pauses, supply/borrow caps, dynamic liquidation fees, and e-mode category changes can invalidate static parameters.

---

## 5. Research Discipline & Verification Criteria (`docs/GROUND_TRUTH.md` §5–§6)

- **Registration:** Pending merge into `docs/HL_EDGE.md` by the main agent before any historical mainnet/L2 replay trial is counted toward `apex/trials.py`.
- **Mandatory Offline Invariants Verified in `tests/test_defi_liquidation_keeper.py`:**
  1. Exact multi-asset Health Factor, collateral/debt valuation, and distance-to-liquidation arithmetic.
  2. Exact 50% vs 100% close-factor step at $\text{HF} < 0.95$ (and small-dust 100% wipeout) + collateral-cap binding + concave CPMM optimal partial sizing ($R^*$ verified against analytical formula).
  3. Bad-debt refusal (`BAD_DEBT_REFUSED` with `0.0` loss) on both underwater collateral and high-slippage/stale-oracle negative-recovery positions.
  4. Exact `0 bp` (Balancer V3 / Morpho / UniV4 / Kamino) vs `5 bp` (Aave V3) flashloan fee differential.
  5. Private bundle (`0.0` revert burn) vs public mempool revert burn and competitive win-rate sensitivity dominance across all $w \in (0, 1)$.
  6. Strictly causal OEV trigger detection at deviation threshold boundary.
  7. **Mandatory Lookahead Shuffling Test (`GROUND_TRUTH.md` §0.2 / §6.5):** Scrambling all oracle and reference frames strictly after step $t$ produces bit-for-bit identical decisions, triggers, plans, and step PnL for every step $\le t$ (while confirming frames $> t$ change).
  8. **Static AST Security Invariant:** Zero network, filesystem, signing, wallet, or key-handling imports or identifiers anywhere in `apex/strategies/defi_liquidation_keeper.py`, and 100% JSON-safe (`allow_nan=False`) outputs.
