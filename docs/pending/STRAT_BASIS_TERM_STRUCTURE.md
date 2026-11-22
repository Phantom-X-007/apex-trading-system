# Multi-Horizon Cross-Venue Basis, Quarterly Futures Term-Structure & Funding Cash-and-Carry Optimizer — Pre-Registration Mathematical Specification

**Status:** DRAFT pre-registration specification only. **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged; zero runs on live or archival market data; zero live order paths (`order_path == "none"` on every non-Hyperliquid venue per `apex/venue_profiles.py`, and Hyperliquid mainnet pilot remains disarmed per `docs/GROUND_TRUTH.md` §4).

- **Implementation target:** [`apex/strategies/basis_term_structure.py`](../../apex/strategies/basis_term_structure.py) (pure causal Python: stdlib + `numpy`/`pandas` only; zero network calls, zero file I/O, JSON-safe outputs).
- **Verification suite:** [`tests/test_basis_term_structure.py`](../../tests/test_basis_term_structure.py).

---

## 0. Ground-Truth Venue Contracts & Sign Conventions

All venue defaults and accounting conventions honor `docs/GROUND_TRUTH.md` (§0, §1.1–§1.2, §4–§6) and `apex/venue_profiles.py`. Every fee or interval not marked `verified` in `venue_profiles.py` is explicitly flagged as unverified and must be confirmed against live account schedules before any paper-to-live promotion.

| Venue | Instruments Modelled | Default Funding Interval $h_v$ | Funding Multiplier $24/h_v \times 365$ | Base Deriv Taker / Maker (bp) | Base Spot Taker / Maker (bp) | Margin / Quote Currency | Contract Unit | Verified Status (`venue_profiles.py`) | `order_path` |
|---|---|---:|---:|---:|---:|---|---|---|---|
| `hyperliquid` | Spot, Perp | 1 h | 8,760 | 4.5 / 1.5 | 7.0 / 4.0 | USDC | `coin` | Base fees unverified; hourly settlement | `live` (disarmed pilot) |
| `binance` | Spot, Perp, Quarterly, Bi-Quarterly | 8 h (4 h / 1 h dynamic) | 1,095 (2,190 / 8,760) | 5.0 / 2.0 | 10.0 / 10.0 | USDT | `coin` | `interval_h`, `anchor_h` verified (`BINANCE_FAQ`); fees unverified | `none` |
| `okx` | Spot, Perp, Quarterly, Bi-Quarterly | 8 h (confirm/inst) | 1,095 | 5.0 / 2.0 | 10.0 / 8.0 | USDT | `contract_ctVal` | Unverified (DNS failures 2026-11-19) | `none` |
| `bybit` | Spot, Perp, Quarterly, Bi-Quarterly | 8 h (some 4 h / 1 h) | 1,095 | 5.5 / 2.0 | 10.0 / 10.0 | USDT | `coin` | Unverified | `none` |
| `deribit` | Perp, Quarterly, Bi-Quarterly | 8 h ref (continuous) | 1,095 | 3.5 / 1.5 | 0.0 / 0.0 | BTC / ETH | `inverse_usd` | `taker_bp`, `maker_bp`, `carry` verified (Audit V09) | `none` |
| `intafaced` | Spot, Perp, Quarterly (future adapter) | 1 h (provisional) | 8,760 | 5.0 / 1.5 | 5.0 / 1.5 | USDC | `coin` | Unverified; separate repository (`GROUND_TRUTH.md` §0.1), adapter does not exist yet | `none` |

**Mandatory Invariants:**
1. **Funding sign convention (`GROUND_TRUTH.md` §1.1):** Published rate $r_v$ is per settlement interval $h_v \in \{1, 4, 8\}$ hours. When $r_v > 0$, **longs pay** $r_v \times \text{notional}$ and **shorts receive** $r_v \times \text{notional}$. Therefore a long-spot / short-perp cash-and-carry position collects $+r_v$ per settlement.
2. **Closed-bar UTC causality (`GROUND_TRUTH.md` §2, §6.1):** Every bar is labelled by its naive UTC open timestamp $t$ and closes at $t + \Delta t$. Decisions computed at bar $t$ use strictly observations with close $\le t + \Delta t$; realized portfolio PnL applies `held[t] = target_weight[t - 1]`.
3. **Zero mid fills (`GROUND_TRUTH.md` §6.2):** Executable entry and exit costs explicitly charge per-leg half-spread (derived from executable `bid`/`ask` when supplied, or conservative `half_spread_bp` fallback) plus venue taker/maker fees. Mid prices are used solely for basis reference quotes and diagnostics.
4. **Separate I/O (`GROUND_TRUTH.md` §6.7):** All signal, curve, scoring, roll-optimization, and simulation functions are pure functions of in-memory inputs.

---

## 1. Exact Multi-Horizon Term-Structure Mathematics

### 1.1 Per-Venue Funding Interval Normalization

Never compare raw per-interval funding rates across venues operating on different settlement clocks (`GROUND_TRUTH.md` §1.2). For a finite funding rate $r$ paid every $h \in \{1, 4, 8\}$ hours, the simple annualized funding carry (365-day year) is:

$$A_{\text{fund}}(r, h) = r \cdot \frac{24}{h} \cdot 365.$$

Exact annualization multipliers:
- $h = 1\text{ h}$ (Hyperliquid, Intafaced, Binance 1 h capped symbols): $24 / 1 \times 365 = 8{,}760$.
- $h = 4\text{ h}$ (Binance / Bybit 4 h symbols): $24 / 4 \times 365 = 2{,}190$.
- $h = 8\text{ h}$ (Binance, OKX, Bybit, Deribit default): $24 / 8 \times 365 = 1{,}095$.

Any interval $h \notin \{1, 4, 8\}$ or non-finite rate raises `ValueError`.

### 1.2 Annualized Implied Futures Basis

For a dated delivery/cash-settled future (weekly, monthly, front quarterly, bi-quarterly) trading at price $F > 0$ with strictly positive time to expiry $\text{DTE} > 0$ days against spot price $S > 0$:

$$b_{\text{raw}} = \frac{F - S}{S}, \qquad b_{\text{ann}}(S, F, \text{DTE}) = \frac{F - S}{S} \cdot \frac{365}{\text{DTE}}.$$

Sign interpretation:
- $F > S \iff b_{\text{ann}} > 0$ (**contango**): long spot + short future captures $+b_{\text{ann}}$ annualized upon convergence at expiry ($F_T = S_T$).
- $F < S \iff b_{\text{ann}} < 0$ (**backwardation**): reverse cash-and-carry (short spot + long future) earns $-b_{\text{ann}}$ gross before spot-borrow fees.

Any $S \le 0$, $F \le 0$, $\text{DTE} \le 0$, or non-finite input raises `ValueError`.

### 1.3 Cross-Venue Term-Structure Curve & Calendar-Spread Forward Identities

Given spot $S > 0$, a set of perpetual funding quotes $\{(v_j, r_j, h_j)\}$, and dated futures quotes $\{(v_k, F_k, T_k)\}$ ordered by $T_k > 0$:

For any pair of maturities $0 < T_1 < T_2$ with prices $F_1, F_2 > 0$ and annualized spot-to-maturity bases $b_1 = b_{\text{ann}}(S, F_1, T_1)$ and $b_2 = b_{\text{ann}}(S, F_2, T_2)$:

1. **Simple executable calendar-spread implied forward rate** (long $F_1$, short $F_2$, normalized to front contract notional $F_1$ over $\Delta T = T_2 - T_1$):
   $$f_{1,2} = \frac{F_2 - F_1}{F_1} \cdot \frac{365}{T_2 - T_1}.$$
   Exact multiplicative no-arbitrage identity:
   $$\left(1 + b_1 \frac{T_1}{365}\right)\left(1 + f_{1,2}\frac{T_2 - T_1}{365}\right) = \frac{F_1}{S}\cdot\frac{F_2}{F_1} = \frac{F_2}{S} = 1 + b_2 \frac{T_2}{365}.$$

2. **Spot-normalized additive forward rate**:
   $$f^{\text{add}}_{1,2} = \frac{F_2 - F_1}{S} \cdot \frac{365}{T_2 - T_1} = \frac{b_2 T_2 - b_1 T_1}{T_2 - T_1}, \qquad b_1 T_1 + f^{\text{add}}_{1,2}(T_2 - T_1) \equiv b_2 T_2.$$

3. **Log-compounded forward rate**:
   $$r^{\log}_k = \ln\!\left(\frac{F_k}{S}\right)\frac{365}{T_k}, \qquad f^{\log}_{1,2} = \ln\!\left(\frac{F_2}{F_1}\right)\frac{365}{T_2 - T_1} = \frac{r^{\log}_2 T_2 - r^{\log}_1 T_1}{T_2 - T_1}.$$

4. **Regime Classification** (with flat deadband $\epsilon_{\text{flat}} = 0.005$, i.e., $50\text{ bp/yr}$):
   Let $\mathcal{Y}$ be the annualized bases $\{b_k\}$ of dated futures (or annualized perp funding $\{A_j\}$ when no futures are supplied):
   - `"contango"`: $\min(\mathcal{Y}) > +\epsilon_{\text{flat}}$, or all values $\ge -\epsilon_{\text{flat}}$ with at least one $> +\epsilon_{\text{flat}}$.
   - `"backwardation"`: $\max(\mathcal{Y}) < -\epsilon_{\text{flat}}$, or all values $\le +\epsilon_{\text{flat}}$ with at least one $< -\epsilon_{\text{flat}}$.
   - `"flat"`: $\max_{y \in \mathcal{Y}} |y| \le \epsilon_{\text{flat}}$.
   - `"mixed"`: curve exhibits both significant contango ($> +\epsilon_{\text{flat}}$) and backwardation ($< -\epsilon_{\text{flat}}$) across maturities/venues.

---

## 2. Execution Costs, Strict Round-Trip Entry Hurdle & Margin Efficiency (ROE)

Consider a two-leg hedged basis opportunity (long leg $L$, short leg $S$) evaluated over target holding horizon $H > 0$ days, with effective horizon:

$$H_{\text{eff}} = \begin{cases} \min(H,\; \min_{k \in \{L, S\},\, \text{future}} T_k), & \text{if either leg is a dated future,} \\ H, & \text{otherwise.} \end{cases}$$

### 2.1 Per-Leg Executable Friction (No Mid Fills)

For each leg $k \in \{L, S\}$:
- Half-spread in basis points:
  $$s_k = \begin{cases} \dfrac{\text{ask}_k - \text{bid}_k}{\text{ask}_k + \text{bid}_k} \times 10^4, & \text{if both } \text{bid}_k, \text{ask}_k \text{ are supplied,} \\[6pt] \text{half\_spread\_bp}_k, & \text{otherwise.} \end{cases}$$
- Fee rate in basis points: $\phi_k = \text{maker\_fee\_bp}_k$ if maker execution is explicitly requested, else conservative $\text{taker\_fee\_bp}_k$.
- One-way leg execution cost fraction: $c_k = (s_k + \phi_k) \times 10^{-4}$.

Conservative full round-trip friction (opening both legs + closing both legs):
$$C_{\text{entry}} = c_L + c_S, \qquad C_{\text{exit}} = c_L + c_S, \qquad C_{\text{rt}} = C_{\text{entry}} + C_{\text{exit}} = 2(c_L + c_S).$$

Amortized annualized execution drag and holding-horizon borrow cost at annual rate $r_{\text{borrow}} \ge 0$:
$$C_{\text{exec,ann}} = C_{\text{rt}} \cdot \frac{365}{H_{\text{eff}}}, \qquad C_{\text{borrow}}(H_{\text{eff}}) = r_{\text{borrow}} \cdot \frac{H_{\text{eff}}}{365}.$$

### 2.2 Gross Yield by Strategy Structure

- **Spot vs Future (`spot_future`):** $G_{\text{ann}} = b_{\text{ann}}(S, F, T)$ for long spot / short future (negated for reverse carry).
- **Spot vs Perp (`spot_perp`):** $G_{\text{ann}} = A_{\text{fund}}(r_S, h_S)$ for long spot / short perp (negated for reverse carry).
- **Perp vs Perp (`perp_perp`):** $G_{\text{ann}} = A_{\text{fund}}(r_S, h_S) - A_{\text{fund}}(r_L, h_L)$.
- **Calendar Spread (`calendar_spread`):** $G_{\text{ann}} = f_{1,2}$ for long front / short back (negated for short front / long back).
- **Perp vs Future (`perp_future`):** $G_{\text{ann}} = b_{\text{ann}}(S, F, T) - A_{\text{fund}}(r_P, h_P)$ for long perp / short future.

### 2.3 Strict Round-Trip Safety Hurdle

Let $\kappa = \text{safety\_mult} > 0$ (default $1.5$). Expected carry over $H_{\text{eff}}$ is $E_{\text{carry}}(H_{\text{eff}}) = G_{\text{ann}} \cdot \frac{H_{\text{eff}}}{365}$.
A candidate opportunity is **accepted if and only if**:

$$G_{\text{ann}} > 0 \quad\land\quad E_{\text{carry}}(H_{\text{eff}}) > \kappa \cdot \Big(C_{\text{entry}} + C_{\text{exit}} + C_{\text{borrow}}(H_{\text{eff}})\Big) \quad\land\quad Y_{\text{net}} > 0,$$

where the net annualized yield (per $\$1$ notional) is:

$$Y_{\text{net}} = G_{\text{ann}} - C_{\text{exec,ann}} - r_{\text{borrow}}.$$

Equivalently, in annualized terms:

$$G_{\text{ann}} > \kappa \cdot \left(C_{\text{exec,ann}} + r_{\text{borrow}}\right),$$

which guarantees that for $\kappa \ge 1.0$, any accepted trade clears full round-trip execution plus borrow costs with a $(\kappa - 1)\times$ safety cushion (e.g., $+50\%$ margin of safety at $\kappa = 1.5$).

Breakeven holding days (defined when $G_{\text{ann}} > r_{\text{borrow}}$, else undefined / `None`):

$$T_{\text{be}} = \frac{365 \cdot C_{\text{rt}}}{G_{\text{ann}} - r_{\text{borrow}}}.$$

### 2.4 Margin Efficiency (ROE) & Liquidation-Buffer Sizing

Under cross-venue collateral split (e.g., unpledged spot inventory on Venue A hedged by a short derivative on Venue B, or Hyperliquid plain account without portfolio margin per `GROUND_TRUTH.md` §1.1), each $\$1$ of cash-and-carry notional ties up $\$1.00$ on the spot leg plus $\$m$ initial margin ($m = \text{margin\_req} \in (0, 1]$, default $0.20$) on the short derivative leg:

$$\text{Capital Deployed per \$1 Notional} = 1 + m, \qquad \text{ROE} = \frac{Y_{\text{net}}}{1 + m}.$$

**Exact Short-Leg Liquidation Buffer:**
For $\$1$ short derivative opened at $F_0$ with posted initial margin $M_0 = m$ and venue maintenance margin fraction $m_{\text{maint}} < m$ (default $0.05$), an adverse upward price/basis move to $F_1 = F_0(1 + \delta)$ reduces margin equity to $M_1 = m - \delta$ while increasing required maintenance margin to $m_{\text{maint}}(1 + \delta)$. Maintenance margin breach ($M_1 \le m_{\text{maint}}(1 + \delta)$) occurs at exact adverse move:

$$\delta^*_{\text{liq}} = \frac{m - m_{\text{maint}}}{1 + m_{\text{maint}}}.$$

Example: $m = 0.20,\; m_{\text{maint}} = 0.05 \implies \delta^*_{\text{liq}} = 0.15 / 1.05 \approx 14.29\%$.

**Liquidation-Buffer Sizing Rule:**
Given a stress adverse move $\delta_{\text{stress}} > 0$ (combining spot rally + basis widening) and desired minimum surviving buffer ratio $\beta_{\min} \in (0, 1)$ (fraction of initial buffer preserved under stress), required initial margin per unit notional is:

$$m_{\text{req}}^* = \min\!\left(1.0,\; m_{\text{maint}} + \frac{\delta_{\text{stress}}(1 + m_{\text{maint}})}{1 - \beta_{\min}}\right).$$

For an equity budget $E_{\text{alloc}}$, maximum safe notional is scaled down by $(1 + m) / (1 + \max(m, m_{\text{req}}^*))$ so the short leg survives the stress move without a cross-venue margin call.

---

## 3. Calendar-Spread Roll Optimizer (Front Quarterly vs Next Quarterly)

Consider holding an existing long-spot / short-front-quarterly position ($F_1, T_1$) and evaluating rolling the short leg into the next quarterly ($F_2, T_2$ with $T_2 > T_1$, $\Delta T = T_2 - T_1$):

- **Roll execution cost** (closing $F_1$ + opening $F_2$, both legs incurring half-spread + fee):
  $$C_{\text{roll}} = c_{F_1} + c_{F_2}.$$
- **Extension carry and net annualized roll yield** over $\Delta T$:
  $$f_{1,2} = \frac{F_2 - F_1}{F_1} \cdot \frac{365}{\Delta T}, \qquad Y_{\text{roll,net}} = f_{1,2} - C_{\text{roll}} \cdot \frac{365}{\Delta T} - r_{\text{borrow}}.$$
- **Roll hurdle over extension horizon $\Delta T$:**
  $$H_{\text{roll}} = \kappa \cdot \left(C_{\text{roll}} + r_{\text{borrow}} \cdot \frac{\Delta T}{365}\right).$$

**Deterministic Roll Policy:**
1. **Expiry Roll Window ($T_1 \le T_{\text{roll\_min}}$, default $5\text{ d}$):**
   - Avoid delivery/pin risk on $F_1$. If $\frac{F_2 - F_1}{F_1} > H_{\text{roll}}$ and $Y_{\text{roll,net}} > 0$ and $b_2 > 0$: **`roll_now`**.
   - Otherwise: **`close_unprofitable`** (close/let $F_1$ settle and stay flat rather than locking in negative/thin next-quarterly carry).
2. **Pre-Window Opportunistic Roll ($T_1 > T_{\text{roll\_min}}$):**
   - If front basis inverted ($b_1 \le 0$) while next quarterly satisfies $\frac{F_2 - F_1}{F_1} > H_{\text{roll}}$ and $Y_{\text{roll,net}} > 0$: **`roll_now`**.
   - Else if rolling strictly beats holding $F_1$ after safety-scaled roll cost:
     $$Y_{\text{roll,net}} > (b_1 - r_{\text{borrow}}) \;\land\; (f_{1,2} - b_1)\frac{\Delta T}{365} > \kappa \cdot C_{\text{roll}}$$
     and $\frac{F_2 - F_1}{F_1} > H_{\text{roll}}$: **`roll_now`**.
   - Otherwise: **`hold_to_expiry`** (harvest remaining convergence without paying early roll cost).

---

## 4. Strictly Causal Portfolio Allocation, Hysteresis & MtM Margin Tracking

At each UTC bar $t = 0, \dots, T-1$, using **strictly** data at bars $\le t$ (with causal EMA smoothing `ema_span >= 1` and optional `signal_lag_bars >= 0` delay):

### 4.1 Entry / Exit Hysteresis (Anti-Whipsaw)

Enforce $\theta_{\text{entry}} > \theta_{\text{exit}}$ (defaults: $\theta_{\text{entry}} = 4\%/\text{yr}$, $\theta_{\text{exit}} = 1\%/\text{yr}$):
- **If flat at $t-1$ (`prev_w == 0`):** Enter slot $s$ iff it passes the strict safety-scaled round-trip hurdle (`score_basis_opportunities`), $Y_{\text{net}, t}(s) > \theta_{\text{entry}}$, and (for futures) $\text{DTE}_t > T_{\text{roll\_min}}$.
- **If open at $t-1$ (`prev_w > 0`):**
  - Force exit to `0` if $\text{DTE}_t \le T_{\text{roll\_min}}$ or if short-leg margin hits liquidation (`mmr_ratio >= 1.0`).
  - Voluntarily exit to `0` if ongoing carry net of borrow falls below exit threshold:
    $$G_{\text{ann}, t}(s) - r_{\text{borrow}} < \theta_{\text{exit}}.$$
  - Otherwise **hold** (do not churn while basis oscillates between $\theta_{\text{exit}} + r_{\text{borrow}}$ and the entry hurdle), with weight-change deadband `rebalance_deadband` suppressing micro-rebalances while never blocking exits or cap reductions.

### 4.2 Hard Portfolio Caps

Every bar $t$ solves deterministic cap projection ensuring:
- **Per-asset cap:** $\sum_{s \in a} |w_{t, s}| \le C_{\text{asset}}$ for every asset $a$.
- **Per-venue cap:** $\sum_{s \in v} |w_{t, s}| \le C_{\text{venue}}$ for every venue $v$ (including distinct `spot_venue` when cross-venue).
- **Gross cap:** $\sum_s |w_{t, s}| \le C_{\text{gross}}$.

### 4.3 Exact Bar-by-Bar Mark-to-Market Margin Drawdown Tracker

For every held slot $s$ with average entry spot $S_0$, average entry derivative price $F_0$, posted initial margin $M_0 = m \cdot w$, and cumulative settled funding $K_t$ (zero for dated futures):

$$u^{\text{short}}_t = -w \cdot \frac{F_t - F_0}{F_0} + K_t, \qquad M_t = M_0 + u^{\text{short}}_t, \qquad M^{\text{maint}}_t = m_{\text{maint}} \cdot w \cdot \frac{F_t}{F_0}.$$

$$\text{margin\_dd}_t = \max\!\left(0,\; \frac{M_0 - M_t}{M_0}\right), \qquad \text{mmr\_ratio}_t = \begin{cases} M^{\text{maint}}_t / M_t, & M_t > 0, \\ 2.0, & M_t \le 0. \end{cases}$$

Causal risk response on bar $t$:
- `mmr_ratio < 0.70`: `"ok"`.
- `0.70 <= mmr_ratio < 0.85`: `"warn"` (alert emitted).
- `0.85 <= mmr_ratio < 1.00`: `"deleverage"` (target weight cut $\le 0.5 \times w_{t-1}$).
- `mmr_ratio >= 1.00`: `"liquidation"` (forced exit to `0.0` + 50 bp liquidation fee penalty in simulation).

---

## 5. Honest Failure Modes & Structural Risks

1. **Pre-expiry basis blow-out & short-future margin call:**
   - Even when terminal convergence ($F_T = S_T$) is mathematically guaranteed at expiry, an interim speculative surge can widen quarterly basis from $+10\%/\text{yr}$ to $+45\%/\text{yr}$ simultaneously with a $+20\%$ spot rally. Because spot gains sit in a separate wallet or venue and cannot automatically top up short-future variation margin, the short leg can be forcibly liquidated at peak basis—converting a "risk-free carry" into a permanent realized loss and an unhedged long spot exposure.
2. **Venue withdrawal halt, collateral transfer lag & API failures:**
   - Emergency exchange maintenance, withdrawal freezes, compliance holds, chain congestion, API bans (Binance 429 $\to$ 418; Deribit 10028), or DNS outages (OKX DNS failures noted 2026-11-19 in `venue_profiles.py`) prevent moving collateral from the winning spot venue to top up the losing derivative venue precisely during stress windows.
3. **Stablecoin depeg (quote-currency basis risk):**
   - Holding USDC-margined legs (Hyperliquid, Intafaced) against USDT-margined legs (Binance, OKX, Bybit) introduces direct USDT/USDC basis exposure. A 50–200 bp stablecoin depeg wipes out weeks or months of net carry instantaneously.
4. **Funding inversion & dynamic settlement-interval shifts:**
   - Perpetual cash-and-carry has no expiry convergence guarantee: funding can invert sharply during risk-off liquidations, forcing exit across widened spreads. Additionally, Binance dynamically shortens funding intervals from 8 h to 4 h or 1 h after cap/floor hits (`BINANCE_2025`); stale interval metadata misstates carry by 2×–8×.
5. **Inverse coin-margined convexity (Deribit):**
   - Deribit BTC/ETH futures are inverse coin-margined (`contract_unit="inverse_usd"`). Collateral value moves with the underlying, and USD short-contract delta is nonlinear relative to linear USDT/USDC spot legs, creating residual convexity exposure during large moves.
6. **Auto-deleveraging (ADL) & settlement pin risk:**
   - Profitable short legs during liquidation cascades can be forcibly closed by ADL (`apex/adl.py`), breaking the hedge immediately. Near quarterly expiry, thin order books and index-TWAP settlement windows create delivery/pin slippage if positions are not rolled ahead of `roll_min_dte_days`.
7. **Unverified venue schedules & non-existent adapters:**
   - `intafaced` lives in a separate repo with no APEX adapter yet (`GROUND_TRUTH.md` §0.1), and non-Hyperliquid venues have `order_path == "none"`. Fee schedules and per-symbol funding intervals must be verified live before any real execution.

---

## 6. Pre-Registration Controls, Validation Gates & Kill Criteria

Per `docs/GROUND_TRUTH.md` §5–§6, **before** running on any real archival dataset or promoting to shadow paper:

1. **Registration & Holdout Seal:**
   - Merge registration into `docs/HL_EDGE.md` and increment `apex/trials.py:REGISTRY_TRIALS` (currently `320`) by 1 cluster before inspecting real multi-venue futures/funding archives.
   - Seal the holdout split behind single-use `apex.validation.holdout.open_once` (or `apex.strategies.HoldoutGuard`).
2. **Mandatory Causal & Statistical Checks:**
   - **Lookahead shuffling invariance (`GROUND_TRUTH.md` §0.6 / §6.5):** Perturbing/scrambling all panel rows strictly after $t_0$ must yield bit-for-bit identical weights for every bar $\le t_0$.
   - **Shuffled-label null control:** Permuting future returns/funding across time must collapse net edge to $\le 0$; real signal must exceed control mean by $\ge +2.0\text{ sd}$.
   - **Execution & latency stress:** Must retain net Sharpe $> 0$ under `cost_mult = 2.0` (double costs) and `signal_lag_bars = 1` (1-bar-late execution).
   - **Overfitting discipline:** Report DSR at firm `REGISTRY_TRIALS` (`FIRM_SR_SD = 0.91`), PSR, and PBO via CSCV + purged K-fold with embargo.

| Phase | Metric / Event | Kill Threshold | Action |
|---|---|---|---|
| Offline dev backtest | Net Sharpe / DSR / PSR | Sharpe $< 0.75$, or DSR $< 0.90$, or PSR $< 0.95$ | Kill; do not open holdout |
| Offline dev stress | Double-cost or 1-bar-late Sharpe | $\le 0.0$ | Kill |
| Offline dev risk | Bootstrap 95th-pct Max DD / Trades | Max DD $\ge 25\%$ or trades $< 100$ | Kill (`PORTFOLIO_GATES`) |
| Offline stress | Pre-expiry basis-blowout (+15% adverse) | Short-leg liquidation event rate $> 0\%$ at target buffer | Re-size `margin_req` or kill |
| Sealed holdout (1 open) | Net Sharpe / Max DD | Sharpe $< 0.50$ or Max DD $\ge 10\%$ | Reject; no shadow promotion |
| Shadow / live gate | Venue verification | Any active venue fee/interval unverified | Block live promotion |
| Live risk guardrail | Mainnet limits (`GROUND_TRUTH.md` §4) | Exceeds 5% coin cap, 2.0x gross, 80% margin, 10% DD, or 3% day stop | HALT / FLATTEN |
