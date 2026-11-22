# Pre-Registration Math Spec: Stablecoin Peg-Dislocation, LST/LRT Unstake & Fixed-vs-Floating Yield Strip Arbitrage Engine (`peg_and_yield_arb`)

**Status:** Pending pre-registration proposal (`docs/pending/STRAT_PEG_AND_YIELD_ARB.md`). Per `docs/GROUND_TRUTH.md` §5, this file does **not** modify `docs/HL_EDGE.md` or `apex/trials.py`; the main agent merges it and increments `REGISTRY_TRIALS` before any real-data holdout study is executed.

**Scope:** Pure offline causal scoring and bar-by-bar portfolio simulation module (`apex/strategies/peg_and_yield_arb.py`) using Python stdlib + `numpy`/`pandas` only, with zero network I/O, zero wallet/key/signing primitives, and JSON-safe outputs.

---

## 1. Economic Hypothesis & Market Structure

Directional crypto beta is noisy and regime-dependent, whereas three recurring **delta-neutral structural dislocations** persist because of settlement friction, redemption queues, balance-sheet segmentation, and derivatives-vs-DeFi clientele imbalances:

1. **Stablecoin Peg-Dislocation & Primary Mint/Redeem Arbitrage (`USDC`, `USDT`, `USDe`, `sUSDe`, `DAI`, `FDUSD`):**
   During banking-rail closures, exchange withdrawal halts, or weekend liquidity crunches, secondary-market AMM/CEX prices temporarily trade below issuer primary redemption fair value (e.g., USDC during the March 2023 SVB weekend panic, where ~91.75% of reserves were untouched T-bills/cash and the remaining ~8.25% carried high recovery value, yet secondary markets panicked to ~$0.88). Conversely, however, algorithmic or undercollateralized death spirals (e.g., UST/Terra in May 2022) exhibit collapsing reserve backing and accelerating depeg cascades where naive mean-reversion suffers terminal loss. Separating temporary liquidity-provision discounts from structural insolvency requires a **mandatory Solvency / Death-Spiral Circuit Breaker**.

2. **LST/LRT Discount-to-Unstake Delta-Neutral Arbitrage (`wstETH`, `weETH`, `jitoSOL`, `kHYPE`, `stHYPE`):**
   When leveraged looping strategies unwind on DeFi lending protocols, liquid staking / restaking tokens (LST/LRT) trade on secondary DEXs at a discount to their native protocol redemption NAV (`market_ratio < redemption_ratio`). Buying the discounted LST, queueing native redemption (`unstake_days`), and shorting an equal notional of the underlying perpetual eliminates spot price delta while capturing the discount, staking carry (if accrued during queue), and perp funding carry — net of round-trip trading costs and perp margin efficiency.

3. **Fixed-vs-Floating Yield Strip Arbitrage (Pendle PT/YT vs. Hedged Perp Funding):**
   Pendle strips yield-bearing assets (`sUSDe`, `stETH`, `eETH`, `kHYPE`, etc.) into zero-coupon Principal Tokens (`PT`, redeemable at `1.0` underlying at maturity) and floating Yield Tokens (`YT`, receiving floating yield until maturity). Retail demand for leveraged points/airdrops via `YT` periodically pushes `PT` implied fixed yields far above (or below) the underlying perpetual funding carry (`r_float_expected`). Taking the structural fixed-vs-floating spread only when it clears annualized round-trip AMM + perp fees plus a basis uncertainty buffer captures pure yield-curve mispricing without spot directional risk.

---

## 2. Exact Mathematical Specifications

### Global Units, Signs & Timestamp Discipline (`docs/GROUND_TRUTH.md` §1, §2, §6)
- **Timestamps:** Naive UTC; bar `t` represents a closed bar whose state is known at bar `t`'s close. Decisions at bar `t` use strictly observations at timestamps `<= t` and are held over `(t, t+1]` (`held[t+1] = w[t]`).
- **Basis points:** $1\text{ bp} = 10^{-4}$.
- **Perp funding sign convention (`docs/GROUND_TRUTH.md` §1.1):** Annualized funding rate $r_{\text{fund}}$ is positive when **longs pay shorts** and negative when **shorts pay longs**. Therefore, a short perp hedge *receives* $+r_{\text{fund}} \cdot \Delta t$ and a long perp leg *pays* $r_{\text{fund}} \cdot \Delta t$.
- **Venue friction baseline (`docs/GROUND_TRUTH.md` §1.1):** Hyperliquid perp taker `4.5 bp`, spot taker `7.0 bp`, slippage `2.0 bp` (top-10) / `6.0 bp` (other), delist exit penalty `100.0 bp`, scalable by `cost_mult` (`2.0` for double-cost stress).
- **Year basis:** 365.0 days/year (24/7 crypto calendar).

---

### Sleeve 1: Stablecoin Peg-Dislocation & Primary Mint/Redeem Arb

#### Inputs
- `symbol`: stablecoin ticker (`USDC`, `USDT`, `USDe`, `sUSDe`, `DAI`, `FDUSD`, etc.)
- $P_{\text{mkt}} = \text{market\_px}$: quoted secondary-market price in USD
- $V_{\text{par}} = \text{par\_value}$ (default `1.0`; ERC-4626 NAV in USD for yield-bearing `sUSDe`)
- $f_{\text{redeem}} = \text{redeem\_fee\_bp} \times 10^{-4}$: primary mint/redeem fee fraction
- $D = \text{redeem\_days} \ge 0$: primary settlement lockup duration in days
- $s = \text{slippage\_bp} \times 10^{-4}$: secondary-market L2/AMM execution slippage (adverse to trade direction; no mid fills)
- $G = \text{gas\_usd} \ge 0$: fixed on-chain/bridge gas cost in USD
- $N = \text{notional\_usd} > 0$: USD trade notional
- $B = \text{backing\_ratio}$: causally observed liquid/recoverable collateral backing ratio (default `1.0`)
- $v = \text{depeg\_velocity\_bp\_per\_h}$: rate of peg dislocation widening in bp/hour (default `0.0`)
- $r_{\text{cap}} = \text{cost\_of\_capital\_apr} \ge 0$: annualized opportunity cost of capital (default `0.08`)

#### Time-Value-Adjusted Fair Value
For primary redemption of a discounted stablecoin after $D$ days:
$$P_{\text{fair}} = V_{\text{par}} \cdot \frac{1 - f_{\text{redeem}}}{1 + r_{\text{cap}} \cdot \frac{D}{365}}.$$
For $V_{\text{par}} = 1.0$, this reduces identically to:
$$P_{\text{fair}} = \frac{1 - f_{\text{redeem}}}{1 + r_{\text{cap}} \cdot \frac{D}{365}}.$$
For primary minting into a secondary-market premium ($P_{\text{mkt}} > V_{\text{par}}$):
$$P_{\text{fair,mint}} = V_{\text{par}} \cdot (1 + f_{\text{redeem}}) \cdot \left(1 + r_{\text{cap}} \cdot \frac{D}{365}\right).$$

#### Secondary-Market Discount, Net Profit & Annualized ROE
Let $C = N + G$ be total cash deployed and $D_{\text{eff}} = \max(D, D_{\min})$ with operational settlement floor $D_{\min} = 1/24$ day (1 hour) so instant PSM redemptions ($D=0$) never divide by zero.

- **Discount Leg (`BUY_REDEEM`, when $P_{\text{mkt}} \le V_{\text{par}}$):**
  - Effective acquisition price: $P_{\text{eff}} = P_{\text{mkt}} (1 + s)$.
  - Tokens acquired: $Q = N / P_{\text{eff}}$.
  - Nominal settlement proceeds at $t=D$: $\Pi_{\text{gross}} = Q \cdot V_{\text{par}} (1 - f_{\text{redeem}}) - N - G$.
  - Present-value (time-value-adjusted) net economic profit:
    $$\Pi_{\text{net}} = Q \cdot P_{\text{fair}} - N - G = N \cdot \left(\frac{P_{\text{fair}}}{P_{\text{mkt}}(1+s)} - 1\right) - G.$$
  - Discount to fair value: $\delta_{\text{bp}} = \left(\frac{P_{\text{fair}}}{P_{\text{eff}}} - 1\right) \times 10^4$.

- **Premium Leg (`MINT_SELL`, when $P_{\text{mkt}} > V_{\text{par}}$ and `allow_mint_premium=True`):**
  - Tokens minted at primary par: $Q = N / \left(V_{\text{par}}(1 + f_{\text{redeem}})\right)$.
  - Effective secondary sale price: $P_{\text{eff}} = P_{\text{mkt}} (1 - s)$.
  - Present-value net economic profit:
    $$\Pi_{\text{net}} = \frac{Q \cdot P_{\text{eff}}}{1 + r_{\text{cap}} \cdot D / 365} - N - G = N \cdot \left(\frac{P_{\text{eff}}}{P_{\text{fair,mint}}} - 1\right) - G.$$

- **Annualized ROE:**
  $$\text{ROE}_{\text{ann}} = \frac{\Pi_{\text{net}}}{N + G} \cdot \frac{365}{D_{\text{eff}}}, \qquad \text{ROE}_{\text{gross,ann}} = \frac{\Pi_{\text{gross}}}{N + G} \cdot \frac{365}{D_{\text{eff}}}.$$

#### Mandatory Solvency / Death-Spiral Circuit Breaker
Entry is **unconditionally blocked** (`solvency_veto = True`, `action = "VETO_SOLVENCY_RISK"`, executable profit/ROE set to `0.0`, and any existing portfolio position forced flat immediately) if **any** of the following triggers fire:
1. **Collateral Backing Floor Breach:** $B < B_{\min}$ (default $B_{\min} = 0.98$, or non-finite $B$).
2. **Panic-Cascade Depeg Velocity Breach:** $|v| > v_{\max}$ (default $v_{\max} = 150.0\text{ bp/h}$, or non-finite $v$). In the causal panel simulator, velocity is computed causally from bar-over-bar widening:
   $$\text{depeg\_bp}_t = \left|\frac{P_t}{V_{\text{par},t}} - 1\right| \times 10^4, \qquad v_t^{\text{causal}} = \max\!\left(0, \frac{\text{depeg\_bp}_t - \text{depeg\_bp}_{t-1}}{\Delta t_{\text{hours}}}\right),$$
   and combined conservatively with any explicitly reported intraday velocity print. Note that recovery toward peg ($\text{depeg\_bp}_t < \text{depeg\_bp}_{t-1}$) yields $v_t^{\text{causal}} = 0$ so mean-reversion recovery is not falsely vetoed.
3. **Severe Collapse Floor:** $P_{\text{mkt}} < 0.50 \cdot V_{\text{par}}$ (or non-finite / non-positive price).
4. **Causal Post-Veto Cooldown (Portfolio Engine):** After a solvency veto fires on symbol $i$, re-entry is blocked for `solvency_cooldown_bars` (default `6` bars) even if instantaneous velocity momentarily pauses during a dead-cat bounce.

**Historical Regime Separation:**
| Episode | Reserve Backing Ratio $B$ | Depeg Velocity $v$ (bp/h) | Circuit Breaker Verdict |
|---|---|---|---|
| **USDC SVB Panic (Mar 2023)** | $\approx 0.985\text{--}0.995$ (91.75% liquid T-bills + high SVB recovery) | Stabilized $< 100\text{ bp/h}$ post-initial shock | **ALLOW (`ARB_MINT_REDEEM`)** — captures liquidity-provision discount |
| **UST / Terra Collapse (May 2022)** | $< 0.25$ exogenous BTC/LFG backing, rapidly falling | $300\text{--}1500+\text{ bp/h}$ reflexive cascade | **VETO (`VETO_SOLVENCY_RISK`)** — blocks terminal loss |

#### Decision Rule
- If `solvency_veto`: `action = "VETO_SOLVENCY_RISK"`.
- Else if $\Pi_{\text{net}} > \Pi_{\min}$ (default `0.0`) and $\text{ROE}_{\text{ann}} \ge \text{ROE}_{\min}$ (default `0.0`): `action = "ARB_MINT_REDEEM"`.
- Else: `action = "NO_EDGE"`.

---

### Sleeve 2: LST/LRT Discount-to-Unstake Delta-Neutral Arb

#### Inputs
- `symbol`: staked token (`wstETH`, `weETH`, `jitoSOL`, `kHYPE`, `stHYPE`, etc.)
- $q_{\text{mkt}} = \text{market\_ratio} > 0$: secondary-market exchange ratio (underlying units per 1 LST)
- $q_{\text{red}} = \text{redemption\_ratio} > 0$: protocol native redemption ratio (underlying units per 1 LST)
- $D = \text{unstake\_days} > 0$: native withdrawal queue duration in days ($T = D / 365$)
- $r_{\text{stake}} = \text{staking\_apr}$: annualized staking yield accrued during the holding/queue window (set `0.0` for protocols that freeze accrual in withdrawal queue)
- $r_{\text{fund}} = \text{perp\_funding\_ann}$: annualized underlying perp funding rate (positive = short receives)
- $c_{\text{bp}} = \text{entry\_cost\_bp} + \text{exit\_cost\_bp} \ge 0$: all-in round-trip execution cost in bp ($c = c_{\text{bp}} \times 10^{-4}$)
- $m = \text{perp\_margin\_req} \ge 0$: perp collateral margin fraction per $1 short perp notional (default `0.20`, i.e., 5x perp margin efficiency per `docs/GROUND_TRUTH.md` §4)

#### Exact Hedged Annualized ROE
Per $1.00 of spot LST notional bought and $1.00 of underlying perp shorted:
- **Discount capture:** $d = \frac{q_{\text{red}}}{q_{\text{mkt}}} - 1$.
- **Total equity locked:** $K = 1 + m$ (100% funded spot LST cannot serve as perp margin while locked in a withdrawal NFT, plus $m$ posted on the perp exchange). Capital efficiency is $\eta = \frac{1}{1 + m}$.
- **Cycle net return on notional:**
  $$R_{\text{notional}} = (d - c) + (r_{\text{stake}} + r_{\text{fund}}) \cdot T.$$
- **Cycle net return on equity:**
  $$R_{\text{equity}} = \frac{R_{\text{notional}}}{1 + m}.$$
- **Exact hedged annualized ROE:**
  $$\text{ROE}_{\text{ann}} = \frac{R_{\text{equity}}}{T} = \frac{1}{1 + m} \left((d - c)\cdot \frac{365}{D} + r_{\text{stake}} + r_{\text{fund}}\right).$$

#### Break-Even Unstake Delay $D_{\text{BE}}$
Setting $R_{\text{notional}}(D) = 0$ with $n_{\text{disc}} = d - c$ and $r_{\text{carry}} = r_{\text{stake}} + r_{\text{fund}}$:
1. If $n_{\text{disc}} > 0$ and $r_{\text{carry}} < 0$ (funding inversion dragging positive discount):
   $$D_{\text{BE}} = \frac{365 \cdot (d - c)}{-(r_{\text{stake}} + r_{\text{fund}})} \quad (\text{`MAX\_DELAY`: trade loses money if } D > D_{\text{BE}}).$$
2. If $n_{\text{disc}} \le 0$ and $r_{\text{carry}} > 0$:
   $$D_{\text{BE}} = \frac{365 \cdot (c - d)}{r_{\text{stake}} + r_{\text{fund}}} \quad (\text{`MIN\_HOLD`: minimum hold to amortize costs}).$$
3. If $n_{\text{disc}} > 0$ and $r_{\text{carry}} \ge 0$: `UNBOUNDED_PROFITABLE` (`breakeven_unstake_days = None`).
4. If $n_{\text{disc}} \le 0$ and $r_{\text{carry}} \le 0$: `NEVER_PROFITABLE` (`breakeven_unstake_days = 0.0`).

For a non-zero cost-of-capital hurdle $r_{\text{hurdle}}$ where $(1+m)r_{\text{hurdle}} > r_{\text{carry}}$ and $n_{\text{disc}} > 0$, the exact max delay to clear the hurdle is:
$$D_{\text{hurdle}} = \frac{365 \cdot (d - c)}{(1+m)r_{\text{hurdle}} - (r_{\text{stake}} + r_{\text{fund}})}.$$

#### Funding-Inversion Sensitivity
- **Partial derivative of annualized ROE with respect to funding:**
  $$\frac{\partial \text{ROE}_{\text{ann}}}{\partial r_{\text{fund}}} = \frac{1}{1 + m}.$$
- **Exact break-even funding rate (funding inversion limit where $\text{ROE}_{\text{ann}} = 0$):**
  $$r_{\text{fund}}^* = -\left(r_{\text{stake}} + (d - c) \cdot \frac{365}{D}\right).$$
- **Funding cushion:**
  $$\Delta r_{\text{cushion}} = r_{\text{fund}} - r_{\text{fund}}^* = (1 + m) \cdot \text{ROE}_{\text{ann}}.$$
- **Stress diagnostics:** Exact ROE evaluated at funding shocks $r_{\text{fund}} = -20\%$ APR and $r_{\text{fund}} = -50\%$ APR.
- **Action rule:** `ARB_LST_UNSTAKE` iff $d \ge 0$ (never unstake a premium LST at immediate principal loss) and $\text{ROE}_{\text{ann}} > \text{ROE}_{\min}$; else `NO_EDGE`.

---

### Sleeve 3: Fixed-vs-Floating Yield Strip Arb (Pendle PT/YT vs. Perp Funding)

#### Inputs
- $P_{\text{PT}} = \text{pt\_price} > 0$: Principal Token price in underlying accounting units ($P_{\text{YT}} = 1 - P_{\text{PT}}$)
- $D = \text{dte\_days} > 0$: days to maturity
- $r_{\text{float}} = \text{expected\_funding\_ann}$: strictly causal expected annualized floating perp funding carry
- $f_{\text{AMM}} = \text{amm\_fee\_bp} \ge 0$: one-way Pendle AMM fee + slippage in bp
- $f_{\text{perp}} = \text{perp\_fee\_bp} \ge 0$: one-way perp execution fee + slippage in bp
- $b_{\text{safe}} = \text{safety\_buffer\_apr} \ge 0$: basis/funding regime uncertainty buffer (default `0.02` = 2% APR)

#### Exact Implied Fixed APY & Identity
$$r_{\text{fixed}} = \left(\frac{1}{P_{\text{PT}}}\right)^{365 / D} - 1 = \exp\!\left(\frac{365}{D}\ln\!\left(\frac{1}{P_{\text{PT}}}\right)\right) - 1,$$
with exact inverse identity:
$$P_{\text{PT}} = (1 + r_{\text{fixed}})^{-D / 365}.$$

#### Round-Trip Friction Hurdle, Direction & Net Edge
- Raw fixed-vs-floating spread: $S_{\text{raw}} = r_{\text{fixed}} - r_{\text{float}}$.
- Round-trip fee fraction: $c_{\text{rt}} = 2 (f_{\text{AMM}} + f_{\text{perp}}) \times 10^{-4}$.
- Annualized fee drag over tenor $D$:
  $$c_{\text{ann}} = c_{\text{rt}} \cdot \frac{365}{D}.$$
- Total annualized entry hurdle:
  $$H_{\text{ann}} = c_{\text{ann}} + b_{\text{safe}}.$$
- Net annualized edge:
  $$E_{\text{net}} = |S_{\text{raw}}| - H_{\text{ann}}.$$
- Optimal trade direction:
  $$\text{direction} = \begin{cases} \text{`LONG\_PT\_SHORT\_FLOAT`} & \text{if } S_{\text{raw}} > H_{\text{ann}}, \\ \text{`SHORT\_PT\_LONG\_FLOAT`} & \text{if } -S_{\text{raw}} > H_{\text{ann}}, \\ \text{`FLAT`} & \text{otherwise.} \end{cases}$$

---

## 3. Causal Portfolio Construction & Simulation Contract

### Strict Causality Guarantees (`docs/GROUND_TRUTH.md` §0.2, §0.6)
In `generate_peg_yield_weights_causal(panel_df, config=None)`:
1. Rows are processed strictly in ascending chronological order of unique bar timestamps $t_0 < t_1 < \dots < t_{N-1}$.
2. All multi-bar state variables are updated strictly causally using observations at $\tau \le t$:
   - Rolling expected floating funding $\hat{r}_{\text{float}, t}$: causal EMA (`alpha = 2 / (span + 1)`, default `span = 7` bars) over observed `perp_funding_ann` up to bar $t$.
   - Depeg widening velocity $v_t^{\text{causal}}$: backward finite difference from $t-1$ to $t$ only.
   - Solvency cooldown latch: decremented bar-by-bar from prior vetoes only.
   - Rebalance deadband: compares candidate target $w^{\text{raw}}_t$ against prior bar weight $w_{t-1}$ only, and **never** blocks risk-reducing exits or solvency vetoes (`docs/GROUND_TRUTH.md` §4).
3. Sizing & Risk Caps at bar $t$:
   - Each non-vetoed opportunity with positive net annualized edge $e_{t,i} > 0$ requests signed weight:
     $$w^{\text{req}}_{t,i} = \text{sign}_{t,i} \cdot \min\!\left(w_{\max}, \; w_{\max} \cdot \frac{e_{t,i}}{e_{\text{scale}}}\right),$$
     where $w_{\max} = \text{max\_coin}$ and $e_{\text{scale}} = \text{edge\_scale\_apr}$ (default `0.20`).
   - Hard per-coin clip: $|w_{t,i}| \le \text{max\_coin}$.
   - Hard gross cap: if $\sum_i |w_{t,i}| > \text{max\_gross}$, scale all weights proportionally by $\text{max\_gross} / \sum_i |w_{t,i}|$.
   - Hard solvency exit: if `solvency_veto` is `True` or symbol is in cooldown, $w_{t,i} = 0.0$ unconditionally.

### Realized PnL & Cost Accounting (`simulate_peg_yield_book`)
- Held weight over bar $t$: $h_{t,i} = w_{t-1, i}$ ($h_{0,i} = 0$).
- Turnover at bar $t$: $\tau_{t,i} = |w_{t,i} - w_{t-1,i}|$.
- Realized sleeve bar return $r_{t,i}$ over $(t-1, t]$ ($\Delta t$ in years):
  - **Stablecoin:** $r_{t,i} = P_{t,i} / P_{t-1,i} - 1$ (plus any explicit `carry_return` if provided).
  - **LST (delta-neutral):** $r_{t,i} = (q_{\text{mkt},t} / q_{\text{mkt},t-1} - 1) + \max(0, r_{\text{stake},t}\Delta t - (q_{\text{red},t}/q_{\text{red},t-1} - 1)) + r_{\text{fund},t}\Delta t$ (avoids double-counting staking yield already reflected in growing `redemption_ratio`).
  - **Yield Strip (fixed vs. float):** $r_{t,i} = r_{\text{PT},t} - r_{\text{fund},t}\Delta t$, where $r_{\text{PT},t} = P_{\text{PT},t} / P_{\text{PT},t-1} - 1$ during normal hold and falls back to fixed carry $(1 + r_{\text{fixed},t-1})^{\Delta t} - 1$ across contract maturity rolls ($D_t > D_{t-1}$).
- Transaction costs (scaled by `cost_mult`):
  - Stablecoin: $\tau_{t,i} \cdot (\frac{1}{2} f_{\text{redeem}} + s) + \mathbb{I}(\tau_{t,i} > 0)\cdot G / \text{capital\_usd}$.
  - LST: $\tau_{t,i} \cdot \frac{1}{2}(c_{\text{entry}} + c_{\text{exit}})$.
  - Yield Strip: $\tau_{t,i} \cdot (f_{\text{AMM}} + f_{\text{perp}})$.
  - Delist / missing-quote penalty: `100 bp` on $|h_{t,i}|$ if a held symbol vanishes on bar $t$.

---

## 4. Failure Modes & Pre-Registered Research Gates

### Structural Risks Not Fully Eliminated by Delta Hedging
1. **Smart-contract / custodian / bridge insolvency:** Mitigated by `max_coin` cap and Solvency Circuit Breaker, never zero.
2. **Unstake queue surge:** Native exit queues (e.g., Ethereum validator exits or HyperEVM unbonding) can lengthen dynamically under stress, increasing exposure to perp funding inversion; monitored via `breakeven_unstake_days` and `breakeven_funding_ann`.
3. **Perp ADL & margin call risk:** Sudden underlying rallies can require top-up margin on the short perp leg even though the locked LST leg gained equal value; enforced via explicit `perp_margin_req` capital buffer.
4. **Pendle AMM liquidity decay near expiry:** Mitigated automatically because $c_{\text{ann}} \propto 1 / \text{DTE}$ raises the hurdle sharply as `dte_days -> 0`.

### Pre-Registered Research Validation Bar (`docs/GROUND_TRUTH.md` §5)
Before any promotion beyond offline research to shadow/paper tracking (and **never** to live capital without explicit owner authorization):
1. **Mandatory §0.6 Lookahead Shuffling Invariance:** Bit-for-bit invariant weights for all $t \le t_0$ under arbitrary future-data scrambling for $t > t_0$.
2. **Shuffled-Label Null Control:** Mean net Sharpe $\le 0.0$ under randomized time-shuffled returns/funding.
3. **Cost & Latency Robustness:** Development net Sharpe $> 0.75$ at `cost_mult = 1.0`, remains strictly positive at `cost_mult = 2.0` (double-cost stress) and 1-bar signal lag.
4. **Holdout & Overfitting Gates (`PORTFOLIO_GATES`):** Single-opening holdout Sharpe $> 0.50$, Profit Factor $> 1.2$, PSR $> 0.95$, DSR $> 0.90$ deflated against full `REGISTRY_TRIALS`, bootstrap 95th-percentile max drawdown $< 25\%$.
5. **Registration:** One cluster, one trial upon main-agent merge into `docs/HL_EDGE.md`.
