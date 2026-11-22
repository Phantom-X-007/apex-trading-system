# Delta-Hedged Active Concentrated Liquidity (Uniswap V3/V4 & HyperEVM CLMM) LP & LVR Optimization Specification

**Module:** `apex/strategies/clmm_active_lp_engine.py`
**Test Suite:** `tests/test_clmm_active_lp_engine.py`
**Status:** Offline Research & Simulation Spec — **PENDING REGISTRATION** (lives in `docs/pending/`; NOT yet merged into `docs/HL_EDGE.md` or `apex/trials.py`)
**Compliance:** Strictly adheres to `docs/GROUND_TRUTH.md` (§0, §1, §5, §6) and `AGENTS.md`

---

## 0. Scope, Thesis & Offline Safety Boundary

### 0.1 Economic Thesis
Passive Concentrated Liquidity Market Making (CLMM, as on Uniswap V3/V4, Aerodrome Slipstream, and HyperEVM DEX pools) appears superficially lucrative when evaluated by raw headline Fee APR, but empirical and theoretical evidence (Milionis, Moallemi, Roughgarden & Zhang, *Automated Market Making and Loss-Versus-Rebalancing*, 2022) proves that **most concentrated LP positions are structurally negative-EV** once adverse selection (**Loss-Versus-Rebalancing, LVR**), directional inventory risk, on-chain recentering gas, and discrete rebalancing friction are priced honestly.

An institutional DeFi LP engine must therefore combine three mechanisms:
1. **Exact Concentrated Inventory & Greek Accounting:** Track closed-form reserves $x(P), y(P)$, total value $V(P)$, exact delta $\Delta(P) = x(P)$, and exact short gamma $\Gamma(P) = -\frac{1}{2} L P^{-3/2}$ across active ranges $[P_a, P_b]$.
2. **Dynamic Perpetual Futures Delta Hedging (Hyperliquid Perps):** Short $q_{\text{perp}} \approx -x(P)$ perpetual contracts to neutralize directional price risk and convert the LP from a volatile directional bet into a **pure volatility-carry / market-making spread trade** (earning swap fees + short-perp funding carry while paying realized gamma/LVR + discrete perp hedge friction + recentering gas).
3. **Strict Anti-Toxicity Pool Selection & Optimal Width Gate:** Refuse capital deployment into toxic high-volatility / low-volume pools where LVR + friction exceeds expected Fee APR + Perp Hedge Funding + Safety Hurdle, and solve for the interior optimal range half-width $w^*$ across a candidate grid.

### 0.2 Offline Simulation & Compliance Boundary
`apex/strategies/clmm_active_lp_engine.py` is a **pure mathematical and strictly causal simulation library** (`stdlib + numpy` only):
- Zero live network, RPC, HTTP, WebSocket, or filesystem I/O.
- Zero private keys, wallets, transaction signing, or order-routing imports.
- Deterministic, bit-for-bit reproducible, strictly JSON-safe (`allow_nan=False`) outputs.
- Any future progression to shadow tracking or live capital requires formal `docs/HL_EDGE.md` pre-registration by the main agent, clearing `docs/GROUND_TRUTH.md` §5–§6 gates, and explicit owner authorization identifying the exact chain, pool, hedge venue, and risk cap.

---

## 1. Exact Concentrated Liquidity Inventory & Greeks (Uniswap V3/V4)

Consider a CLMM pool of risky base token $X$ (e.g., ETH, HYPE, SOL, WBTC) priced in USD stablecoin quote token $Y$ (e.g., USDC) at spot price $P = P_X / P_Y > 0$. A position holds active liquidity $L \ge 0$ across price bounds $0 < P_a < P_b < \infty$. Let $s = \sqrt{P}$, $s_a = \sqrt{P_a}$, $s_b = \sqrt{P_b}$, and define the clamped square-root price $\tilde{s}(P) = \min(\max(\sqrt{P}, \sqrt{P_a}), \sqrt{P_b})$.

### 1.1 Exact Token Reserves $x(P)$, $y(P)$ and USD Value $V(P)$
From the Uniswap V3 virtual-reserve invariant $(x + L/\sqrt{P_b})(y + L\sqrt{P_a}) = L^2$:

$$x(P) = L \left(\frac{1}{\tilde{s}(P)} - \frac{1}{\sqrt{P_b}}\right) = \begin{cases}
L \left(\dfrac{1}{\sqrt{P_a}} - \dfrac{1}{\sqrt{P_b}}\right) & P \le P_a \quad (\text{100\% base}), \\[10pt]
L \left(\dfrac{1}{\sqrt{P}} - \dfrac{1}{\sqrt{P_b}}\right) & P_a < P < P_b \quad (\text{active interior}), \\[10pt]
0 & P \ge P_b \quad (\text{100\% quote}),
\end{cases}$$

$$y(P) = L \left(\tilde{s}(P) - \sqrt{P_a}\right) = \begin{cases}
0 & P \le P_a, \\[6pt]
L \left(\sqrt{P} - \sqrt{P_a}\right) & P_a < P < P_b, \\[6pt]
L \left(\sqrt{P_b} - \sqrt{P_a}\right) & P \ge P_b.
\end{cases}$$

Total mark-to-market position value in quote USD is $V(P) = x(P) \cdot P + y(P)$:

$$V(P) = \begin{cases}
L \left(\dfrac{1}{\sqrt{P_a}} - \dfrac{1}{\sqrt{P_b}}\right) P & P \le P_a, \\[10pt]
L \left(2\sqrt{P} - \sqrt{P_a} - \dfrac{P}{\sqrt{P_b}}\right) & P_a < P < P_b, \\[10pt]
L \left(\sqrt{P_b} - \sqrt{P_a}\right) & P \ge P_b.
\end{cases}$$

**Continuity & Smoothness:** Both $x(P)$, $y(P)$, and $V(P)$ are continuous across $P = P_a$ and $P = P_b$. Furthermore, $V \in C^1(\mathbb{R}_{>0})$ everywhere and $V \in C^\infty$ on $(0, P_a) \cup (P_a, P_b) \cup (P_b, \infty)$.

### 1.2 Liquidity $L$ from Initial Capital $C$
Because $V(P)$ is strictly homogeneous of degree 1 in $L$, deploying initial USD capital $C \ge 0$ at spot $P > 0$ into $[P_a, P_b]$ yields exact liquidity:

$$L(C, P, P_a, P_b) = \frac{C}{v_{\text{unit}}(P)}, \qquad
v_{\text{unit}}(P) = \left(\frac{1}{\tilde{s}(P)} - \frac{1}{\sqrt{P_b}}\right) P + \left(\tilde{s}(P) - \sqrt{P_a}\right) > 0.$$

### 1.3 Exact Delta and Exact Short Gamma
Differentiating $V(P)$ with respect to spot price $P$:

1. **Exact Delta ($\frac{dV}{dP}$, units of base token $X$):**
   $$\Delta(P) = \frac{dV}{dP} = x(P) \qquad \forall P > 0.$$
   - Below range ($P \le P_a$): $\Delta(P) = L(1/\sqrt{P_a} - 1/\sqrt{P_b}) = x(P)$ (constant linear long exposure).
   - Inside range ($P_a < P < P_b$): $\frac{d}{dP}\left[L(2 P^{1/2} - \sqrt{P_a} - P \cdot P_b^{-1/2})\right] = L(P^{-1/2} - P_b^{-1/2}) = x(P)$.
   - Above range ($P \ge P_b$): $\Delta(P) = 0 = x(P)$ (pure cash).
   Delta is continuous everywhere, including at $P_a$ and $P_b$ (the AMM envelope theorem).

2. **Exact Gamma ($\frac{d^2 V}{dP^2}$, base units per USD price move):**
   $$\Gamma(P) = \frac{d^2 V}{dP^2} = \frac{dx}{dP} = \begin{cases}
   -\dfrac{1}{2} L P^{-3/2} < 0 & \text{if } P_a < P < P_b \quad (\text{short gamma inside range}), \\[10pt]
   0 & \text{if } P \le P_a \;\lor\; P \ge P_b \quad (\text{zero gamma outside range}).
   \end{cases}$$
   **Convention:** `in_range` is defined on the active open interior $(P_a, P_b)$ where both tokens are held ($x > 0, y > 0$), $V(P)$ is strictly concave ($\Gamma(P) < 0$), and instantaneous LVR is strictly positive. At or outside $[P_a, P_b]$, inventory is single-sided, $\Gamma(P) = 0$, and instantaneous LVR is $0$.

### 1.4 Capital Concentration Multiplier vs. Full-Range Uniswap V2
A full-range Uniswap V2 position ($P_a \to 0, P_b \to \infty$) holding the same USD capital $V(P)$ at price $P$ has liquidity $L_{\text{V2}} = V(P) / (2\sqrt{P})$. The exact **capital concentration multiplier** (active liquidity leverage vs. V2) for $P \in (P_a, P_b)$ is:

$$M(P; P_a, P_b) = \frac{L}{L_{\text{V2}}} = \frac{2 L \sqrt{P}}{V(P)} = \frac{2\sqrt{P}}{2\sqrt{P} - \sqrt{P_a} - \dfrac{P}{\sqrt{P_b}}} = \frac{1}{1 - \dfrac{1}{2}\sqrt{\dfrac{P_a}{P}} - \dfrac{1}{2}\sqrt{\dfrac{P}{P_b}}} > 1,$$
and $M(P; P_a, P_b) = 0$ outside $(P_a, P_b)$ (zero active liquidity at spot $P$).

For a centered arithmetic range $[P_a, P_b] = [P(1 - w),\, P(1 + w)]$ with half-width $w \in (0, 1)$, Taylor expansion for small $w$ gives $M(w) \approx \frac{2}{w}$ (e.g., $w = 0.05 \implies M \approx 40.47\times$; $w = 0.20 \implies M \approx 10.38\times$). As $P_a \to 0$ and $P_b \to \infty$, $M \to 1.0$ identically.

---

## 2. Closed-Form Instantaneous LVR, Perp Hedge Carry & Friction Model

### 2.1 Continuous-Time Instantaneous LVR (Milionis-Moallemi-Roughgarden-Zhang)
Let the external reference price follow geometric Brownian motion $dP_t / P_t = \mu\, dt + \sigma\, dW_t$, where $\sigma = \text{ann\_vol} \ge 0$ is annualized volatility (365-day crypto year). By Itô's lemma on $V(P_t)$:

$$dV(P_t) = x(P_t)\, dP_t + \frac{1}{2} \Gamma(P_t)\, \sigma^2 P_t^2\, dt.$$

Comparing against the self-financing rebalancing portfolio (or continuous short perpetual hedge $q_{\text{perp}} = -x(P_t)$) whose price change is $dR_t = x(P_t)\, dP_t$, the **instantaneous Loss-Versus-Rebalancing (LVR)** dollar bleed rate (USD/year) is:

$$\frac{d\text{LVR}}{dt} = dR_t - dV(P_t) = \frac{1}{2} |\Gamma(P)|\, \sigma^2 P^2 = \begin{cases}
\dfrac{1}{4} L \sqrt{P}\, \sigma^2 & \text{if } P_a < P < P_b, \\[8pt]
0 & \text{otherwise.}
\end{cases}$$

Normalizing by position value $V(P)$ yields the **scale-invariant Exact Instantaneous LVR APR**:

$$\text{LVR\_APR}(P; P_a, P_b, \sigma) = \frac{1}{V(P)} \frac{d\text{LVR}}{dt} = \frac{\frac{1}{4} L \sqrt{P}\, \sigma^2}{L \left(2\sqrt{P} - \sqrt{P_a} - \frac{P}{\sqrt{P_b}}\right)} = \frac{\sigma^2}{8} \cdot M(P; P_a, P_b).$$

Key analytical properties:
1. **Uniswap V2 Limit ($M \to 1$):** $\text{LVR\_APR}_{\text{V2}} = \frac{\sigma^2}{8}$ (exact Milionis et al. Theorem 2).
2. **Exact Quadratic Volatility Scaling:** $\text{LVR\_APR}(2\sigma) = 4 \cdot \text{LVR\_APR}(\sigma)$.
3. **Inverse Range-Width Scaling:** For centered small half-width $w$, $\text{LVR\_APR}(w) \approx \frac{\sigma^2}{4 w}$ (halving range width roughly doubles LVR APR).
4. **Zero Outside Range:** $\text{LVR\_APR} = 0$ for $P \le P_a$ or $P \ge P_b$.

### 2.2 Active Pool Fee Share & Expected Fee APR
Given pool daily swap volume $Q_{\text{day}}$ (`daily_volume_usd`), pool TVL $T_{\text{pool}}$ (`pool_tvl_usd`), active TVL share $s_{\text{act}} \in (0, 1]$, existing pool average concentration $M_{\text{pool}} \ge 1.0$, and pool fee tier $f \in [0, 1)$:
- Existing competing active virtual liquidity: $L_{\text{pool}} = \frac{T_{\text{pool}} \cdot s_{\text{act}} \cdot M_{\text{pool}}}{2\sqrt{P}}$.
- Our LP active virtual liquidity: $L_{\text{ours}} = \frac{C \cdot M(w)}{2\sqrt{P}}$.
- Exact finite-pool fee share (accounts for self-dilution as $C \cdot M(w)$ grows):
  $$\text{share}(C, w) = \frac{L_{\text{ours}}}{L_{\text{pool}} + L_{\text{ours}}} = \frac{C \cdot M(w)}{T_{\text{pool}} s_{\text{act}} M_{\text{pool}} + C \cdot M(w)}.$$
- **Expected Annualized Fee APR** (actively recentered to remain in range):
  $$\text{Fee\_APR}(w) = \frac{365 \cdot Q_{\text{day}} \cdot f \cdot \text{share}(C, w)}{C} = \frac{365 \cdot Q_{\text{day}} \cdot f \cdot M(w)}{T_{\text{pool}} s_{\text{act}} M_{\text{pool}} + C \cdot M(w)}.$$

### 2.3 Perp Hedge Funding Carry (`docs/GROUND_TRUTH.md` §1.1 Sign Convention)
Per `docs/GROUND_TRUTH.md` §1.1, Hyperliquid settles perpetual funding hourly, and a **positive funding rate** means **longs pay shorts** (base floor `0.00125%/h = 10.95%/yr`). Because our delta hedge is **short** $x(P)$ units of base perpetuals with base weight $\alpha_{\text{base}}(P) = \frac{x(P) P}{V(P)} \approx 0.50$:

$$\text{Hedge\_Funding\_APR} = \alpha_{\text{base}}(P) \cdot r_{\text{fund,ann}}.$$

Positive perp funding *adds* to LP yield; negative funding inversion *drags* on LP yield.

### 2.4 Range Recentering Gas, Swap Cost & Discrete Perp Delta-Hedge Drag
1. **Brownian First-Exit Recentering Frequency:**
   Under drift-free log-price $Z_t = \ln(P_t/P_0) = \sigma W_t$ with exit barriers $a = \ln(1 - w) < 0$ and $b = \ln(1 + w) > 0$, the exact expected exit time by optional stopping on $Z_t^2 - \sigma^2 t$ is $\mathbb{E}[\tau] = \frac{|\ln(1 - w)| \cdot \ln(1 + w)}{\sigma^2}$ years. Thus expected range recenterings per year are:
   $$\lambda_{\text{recenter}}(w) = \frac{\sigma^2}{|\ln(1 - w)| \cdot \ln(1 + w)} \approx \frac{\sigma^2}{w^2}.$$
2. **On-Chain Recentering Gas APR** (scales as $\propto 1/w^2$, preventing degenerate $w \to 0$ solutions):
   $$\text{Rebalance\_Gas\_APR}(w) = \frac{\lambda_{\text{recenter}}(w) \cdot G_{\text{gas}}}{C}.$$
3. **On-Chain Recentering Swap Fee APR:** On range exit, inventory is 100% single-sided and swaps $\approx 50\%$ of capital through pool fee tier $f$ to re-enter centered range:
   $$\text{Recenter\_Swap\_APR}(w) = 0.5 \cdot \lambda_{\text{recenter}}(w) \cdot f.$$
4. **Discrete Perp Delta-Hedge Slippage / Fee APR (`4.5 bp` HL taker / `1.5 bp` maker per `GROUND_TRUTH.md` §1.1):**
   A relative price move $|\Delta P / P|$ shifts LP delta-notional by $\frac{1}{4} M(w) |\Delta P / P|$ as a fraction of capital. With delta hysteresis tolerance band $\delta_h$ (`hedge_band_delta_frac`, default `0.05` = 5% of capital), the implied price trigger is $\theta = \frac{4\delta_h}{M(w)}$, yielding continuous-band renewal turnover $\frac{\sigma^2 M(w)^2}{16 \delta_h}$. On a discrete monitoring grid of $N_{\text{checks}}$ bars/year (default `8760`, hourly Hyperliquid pass), turnover is bounded above by the Leland discrete-rehedge expectation $\frac{1}{4} M(w) \sqrt{\frac{2}{\pi}} \sigma \sqrt{N_{\text{checks}}}$. Adding the $0.5 \lambda_{\text{recenter}}(w)$ perp reset on range recentering:
   $$\text{Turnover}_{\text{hedge}}(w) = \min\!\left(\frac{\sigma^2 M(w)^2}{16 \delta_h},\; \frac{1}{4} M(w)\sqrt{\frac{2}{\pi}}\sigma\sqrt{N_{\text{checks}}}\right) + 0.5\,\lambda_{\text{recenter}}(w),$$
   $$\text{Hedge\_Slippage\_APR}(w) = \text{Turnover}_{\text{hedge}}(w) \cdot \frac{\text{hedge\_fee\_bp} + \text{hedge\_slippage\_bp}}{10{,}000}.$$

---

## 3. Optimal Range Width & Anti-Toxicity Pool Selection Gate

### 3.1 Exact Net Expected APR & Deployment Predicate
For every candidate range half-width $w$:
$$\text{Net\_Expected\_APR}(w) = \text{Fee\_APR}(w) + \text{Hedge\_Funding\_APR}(w) - \Big(\text{LVR\_APR}(w) + \text{Rebalance\_Gas\_APR}(w) + \text{Recenter\_Swap\_APR}(w) + \text{Hedge\_Slippage\_APR}(w)\Big).$$

Deployment is approved **if and only if**:
$$\text{deploy\_recommended}(w) \iff \big(\text{Fee\_APR}(w) > 0\big) \;\land\; \big(\text{Net\_Expected\_APR}(w) > \text{Safety\_Hurdle\_APR}\big)$$
(default `safety_hurdle_apr = 0.05`, i.e., 5% APR minimum margin of safety covering realized-vs-implied volatility jumps, smart-contract risk, and perp margin opportunity cost).

### 3.2 Interior Optimal Range Width Solver (`optimize_clmm_range_width`)
Scanning `width_grid_pct = (0.02, 0.05, 0.08, 0.12, 0.20, 0.35)`:
- Too narrow ($w \to 0$): $\text{Rebalance\_Gas\_APR} \propto 1/w^2$, $\text{Recenter\_Swap\_APR} \propto 1/w^2$, $\text{Hedge\_Slippage\_APR}$, and self-dilution $\frac{T}{T + C M(w)}$ destroy net yield.
- Too wide ($w \to 1$): low concentration $M(w)$ under-captures pool fee flow.
- The optimizer selects $w^* = \arg\max_{w:\,\text{deploy\_recommended}(w)} \text{Net\_Expected\_APR}(w)$ (breaking exact ties in favor of the wider, lower-gamma range).
- **Honest Toxicity Rejection (`NO_VIABLE_RANGE`):** If no candidate width clears LVR + friction + safety hurdle (e.g., high-vol / low-volume pools where $\frac{365 Q_{\text{day}} f}{T_{\text{pool}} s_{\text{act}} M_{\text{pool}}} \le \frac{\sigma^2}{8}$), `optimize_clmm_range_width` returns `status = "NO_VIABLE_RANGE"`, `deploy_recommended = False`, and `optimal_range_half_width_pct = None`.

---

## 4. Strictly Causal Bar-by-Bar Replay Architecture (`simulate_delta_hedged_clmm`)

All bars $t = 0, 1, \dots, N-1$ are processed in strictly ascending chronological order using **only** information available at $\tau \le t$ (`docs/GROUND_TRUTH.md` §0.2, §2, §6.1). No future price, volume, funding, or global normalization enters any decision at bar $t$.

### 4.1 Three Matched Benchmarks (Identical Capital $C$ and Market Path)
1. **`unhedged_clmm`:** Active CLMM position initialized at $P_0$ with $[P_0(1-w), P_0(1+w)]$; earns swap fees proportional to active price-interval overlap $\phi_t \in [0, 1]$ and active liquidity share $L / (L_{\text{pool}} + L)$; recenters on range exit paying `gas_usd` and exact on-chain swap fee $|x_{\text{new}} - x_t| P_t f$.
2. **`delta_hedged_clmm`:** Identical CLMM mechanics plus a dynamic short perpetual hedge $q_{\text{perp}, t}$ initialized at $q_{\text{perp}, 0} = -x_0$ (paying entry fee $|q_{\text{perp}, 0}| P_0 c_{\text{perp}}$). Over each bar $(t-1, t]$:
   - Perp price PnL: $q_{\text{perp}, t-1}(P_t - P_{t-1})$.
   - Perp funding PnL: $(-q_{\text{perp}, t-1}) P_t f^{\text{fund}}_t$ (positive rate = short receives).
   - Exact realized bar LVR (guaranteed $\ge 0$ by concavity of $V(P)$):
     $$\text{LVR}_t = x_{t-1}(P_t - P_{t-1}) - \big(V(P_t) - V(P_{t-1})\big) \ge 0.$$
   - At bar $t$ close, if a range recenter occurred OR relative net delta error $\frac{|x_t + q_{\text{perp}, t-1}| P_t}{\max(V_t, \epsilon)} > \text{hedge\_band\_delta\_frac}$, rebalances perp to $q_{\text{perp}, t} = -x_t$, paying $|q_{\text{perp}, t} - q_{\text{perp}, t-1}| P_t c_{\text{perp}}$.
3. **`hodl_50_50`:** Passive 50% base / 50% quote buy-and-hold portfolio initialized at $P_0$.

### 4.2 Exact Conservation & Attribution Identity
At every bar $t$, net equity $E_t = V_{\text{LP}, t} + \text{cash\_usd}_t$ satisfies the exact conservation identity (to float64 precision):

$$E_t - C \equiv \sum_{\tau=1}^t \Delta V_{\text{LP},\tau} + \sum_{\tau=1}^t \text{Fee}_\tau + \sum_{\tau=1}^t \text{HedgePricePnL}_\tau + \sum_{\tau=1}^t \text{FundingPnL}_\tau - \sum_{\tau=1}^t \text{Gas}_\tau - \sum_{\tau=0}^t \text{HedgeFee}_\tau - \sum_{\tau=1}^t \text{RecenterSwap}_\tau.$$

---

## 5. Failure Modes & Pre-Registered Research Gates (`docs/GROUND_TRUTH.md` §5–§6)

### 5.1 Honest Structural Risks
1. **Volatility Spike & Jump Risk (Gap Past Range Bounds):** Continuous LVR assumes diffusion; sudden jump crashes cause discrete gap slippage between perp rebalances and elevated realized LVR.
2. **Perp Funding Inversion:** Sustained negative funding (bear-market capitulation) turns the short perp hedge from a carry tail-wind into an ongoing bleed; must be monitored causally and enforced via the pool selection gate.
3. **Perp Margin & Liquidation Risk on Rallies:** During sharp spot rallies, the LP transitions to 100% quote while the short perp loses mark-to-market value, requiring timely collateral transfer from on-chain DEX to Hyperliquid margin (cross-domain HyperEVM $\leftrightarrow$ HyperCore settlement latency; ADL risk per `GROUND_TRUTH.md` §1.1).
4. **Just-In-Time (JIT) Liquidity & MEV Competition:** On high-volume L1/L2 pools, atomic JIT LPs temporarily dilute passive/semi-active LPs during large retail swaps; modeled conservatively by raising `pool_avg_concentration` and `safety_hurdle_apr`.
5. **Smart-Contract, Hook (V4) & Bridge Risk:** Mitigated via per-pool concentration caps and safety hurdle, never zero.

### 5.2 Offline Verification & Pre-Registration Criteria
Before any future promotion beyond offline research (and **never** live capital without explicit owner authorization):
1. Exact CLMM value continuity at $P_a, P_b$ and finite-difference verification of $\Delta(P) = x(P)$ and $\Gamma(P) = -\frac{1}{2} L P^{-3/2}$ inside range ($\Gamma = 0$ outside).
2. Exact quadratic volatility scaling ($2\sigma \to 4\times \text{LVR}$) and inverse width scaling of `compute_instantaneous_lvr_apr`.
3. Honest rejection (`deploy_recommended=False`, `NO_VIABLE_RANGE`) of high-vol / low-volume toxic pools and interior width optimization on viable pools.
4. Drawdown reduction verification: delta-hedged CLMM sharply slashes directional max drawdown during a $-40\%$ price crash versus unhedged CLMM and 50/50 HODL.
5. **Mandatory `GROUND_TRUTH.md` §0.6 / §6.5 Lookahead Shuffling Test:** Scrambling all future prices, volumes, and funding strictly after bar $t_0$ leaves every bar decision, reserve, hedge size, cost, and equity for all bars $\le t_0$ bit-for-bit invariant.
6. Strict JSON safety (`allow_nan=False`) and static AST zero-I/O / zero-network / zero-signing security audit.
7. **Registration:** Pending merge into `docs/HL_EDGE.md` by the main agent before any real-data holdout trial increments `apex/trials.py`.
