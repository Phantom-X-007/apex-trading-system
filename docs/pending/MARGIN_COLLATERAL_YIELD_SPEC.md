# APEX Frontier Edge #9: Dynamic Cross-Margin Collateral & Tokenized-T-Bill / Staked-Asset Yield Optimizer Specification

Status: Pending review (`execution_mode = "DRY_RUN_PLAN_ONLY"` strictly enforced; pure offline math engine; zero live transfers, zero signing/keys, zero network I/O, zero disk I/O).
Governing rules: `AGENTS.md`, `docs/GROUND_TRUTH.md` (§0, §1, §4, §6), `docs/pending/audit_idle_yield.md`.

---

## 1. Purpose, Scope & Safety Posture

Institutional perpetual and cross-margin trading desks hold substantial treasury equity to satisfy initial margin, maintenance margin, and intraday variation-margin swings (`GROUND_TRUTH.md` §4). Leaving 100% of that treasury in idle zero-yield `USDC` forfeits 300–550+ bp/yr of structural risk-free and delta-neutral carry; conversely, over-allocating into illiquid or volatile yield-bearing collateral risks forced auto-liquidation during a crypto crash or utilization-driven borrow-rate spike.

This specification defines APEX's **Dynamic Cross-Margin Collateral & Yield Optimizer** (`apex/desk/margin_yield_optimizer.py`) for multi-venue accounts (`Hyperliquid`, `Intafaced`, `Binance`, `Bybit`, `OKX`, `Deribit`):

- **Strict offline & dry-run posture:** Pure Python stdlib + NumPy + SciPy (`scipy.optimize.linprog` with HiGHS) only. Zero network calls, zero disk I/O, zero wall-clock reads, zero signing/key/transfer paths. Every optimization output is tagged `execution_mode = "DRY_RUN_PLAN_ONLY"`.
- **Governance & live-venue boundary (`AGENTS.md`, `GROUND_TRUTH.md` §1.1–§1.2, §4):** Nothing in this module moves funds, mints/redeems tokenized T-Bills, opens perp hedges, or alters live margin modes. Venue collateral haircuts, LTV schedules, and yield rates in `DEFAULT_COLLATERAL_ASSETS` and `DEFAULT_VENUE_BORROW_CURVES` are **parameterized institutional defaults (UNVERIFIED against live venue schedules)**. In particular:
  - Per `GROUND_TRUTH.md` §1.1 & §4, Hyperliquid mainnet unified accounts currently accept only spot `USDC` as perp margin and refuse portfolio margin; `docs/pending/audit_idle_yield.md` tracks whether lent USDC counts toward perp margin.
  - Per `GROUND_TRUTH.md` §0.1, `Intafaced` is an external venue whose live adapter does not exist in this repository.
  - Per `GROUND_TRUTH.md` §1.2, `Binance`, `Bybit`, `OKX`, and `Deribit` have `order_path = none` in APEX today and require live API/documentation verification of collateral tiers before any operational deployment.
- **Fail-closed & deterministic:** Identical inputs yield bit-for-bit identical LP allocations and stress tables. Over-levered margin demands never produce constraint-violating weights; the solver returns `feasible = False`, exact shortfalls, minimum required USDC equity injection, and leverage-reduction targets. All outputs serialize to strict RFC 8259 JSON (`allow_nan=False`, zero `NaN` / `±Inf`).

---

## 2. Notation, Units & Sign Conventions

Let the eligible collateral universe contain $N \ge 1$ instruments indexed by $i \in \{1, \dots, N\}$, and let $\mathcal{U} \subseteq \{1, \dots, N\}$ denote the subset of zero-haircut instant-liquidity `USDC` assets (`is_liquid_usdc = True`).

| Symbol | Quantity | Units | Sign / Domain |
|---|---|---|---|
| $T$ | Total cross-margin treasury equity | USD | $T > 0$ |
| $M_{\text{init}}$ | Required portfolio initial margin | USD | $M_{\text{init}} \ge 0$ |
| $M_{\text{maint}}$ | Required portfolio maintenance margin | USD | $M_{\text{maint}} \ge 0$ |
| $w_i$ | Target portfolio weight in collateral asset $i$ | dimensionless | $w_i \in [0, 1]$, $\sum_{i=1}^N w_i = 1$ |
| $w_i^0$ | Pre-rebalance portfolio weight in asset $i$ (default: 100% `USDC`) | dimensionless | $w_i^0 \in [0, 1]$, $\sum_{i=1}^N w_i^0 = 1$ |
| $h_i$ | Normal-regime collateral valuation factor (**haircut factor** / LTV weight) | dimensionless | $h_i \in (0, 1]$ (`1.00` = 0% haircut discount) |
| $1 - h_i$ | Normal-regime haircut discount | dimensionless | $[0, 1)$ (`0.00` for `USDC`) |
| $y_i^{\text{gross}}$ | Annualized gross yield (T-Bill, staking + carry, or funding yield) | decimal / yr | $\mathbb{R}$ (`0.045` = 4.50% APR) |
| $c_i^{\text{hedge}}$ | Annualized perp-short hedge roll, funding drag, and basis maintenance cost | decimal / yr | $c_i^{\text{hedge}} \ge 0$ |
| $y_i^{\text{net}}$ | Net annualized asset carry before rebalance friction ($y_i^{\text{gross}} - c_i^{\text{hedge}}$) | decimal / yr | $\mathbb{R}$ |
| $d$ | Simultaneous crypto crash spot drop (`stress_drop_pct`) | dimensionless | $d \in [0, 1)$, default $0.35$ (`-35%`) |
| $\delta_{\text{ys}}$ | Yield-bearing stablecoin depeg shock (`yield_stable_depeg_pct`) | dimensionless | $\delta_{\text{ys}} \in [0, 1)$, default $0.03$ (`-3%`) |
| $\beta_i^{\text{crash}}$ | Asset collateral crash sensitivity to $d$ | dimensionless | $\beta_i^{\text{crash}} \in [0, 1]$ |
| $\delta_i^{\text{depeg}}$ | Asset-specific crisis depeg / liquidity discount | dimensionless | $\delta_i^{\text{depeg}} \in [0, 1)$ |
| $h_i^{\text{stress}}$ | Post-shock effective collateral valuation factor under $(d, \delta_{\text{ys}})$ | dimensionless | $h_i^{\text{stress}} \in [0, h_i]$ |
| $c_{\text{reb}}$ | One-way rebalance friction (`rebalance_cost_bp * 1e-4`) | decimal / rotated USD | $c_{\text{reb}} \ge 0$ (default $5\text{ bp} = 5\times 10^{-4}$) |
| $w_{\text{USDC}}^{\min}$ | Minimum zero-haircut liquid `USDC` floor (`min_liquid_usdc_frac`) | dimensionless | $[0, 1]$, default $0.25$ |
| $B_{\text{VM}}^{\$}$ | Optional explicit instant variation-margin `USDC` dollar floor | USD | $B_{\text{VM}}^{\$} \ge 0$ (default $0$) |
| $w_{\max}^{\text{single}}$ | Global single-issuer cap for non-USDC assets (`max_single_yield_asset_frac`) | dimensionless | $(0, 1]$, default $0.40$ |
| $w_{i,\max}^{\text{asset}}$ | Asset-specific concentration / depeg stress cap (`max_allocation_frac`) | dimensionless | $(0, 1]$ |
| $u$ | Lending / margin pool utilization ratio ($\text{borrowed} / \text{supplied}$) | dimensionless | $u \in [0, 1]$ |
| $u_{\text{kink}}$ | Utilization kink threshold where marginal borrow slope spikes | dimensionless | $u_{\text{kink}} \in [0, 1]$, default $0.80$ |
| $r_{\text{base}}, s_1, s_2$ | Kinked borrow-rate base APR, pre-kink slope, and post-kink spike slope | decimal / yr | $\ge 0$ (defaults $0.02, 0.06, 0.80$) |
| $\phi$ | Protocol / venue lending reserve factor | dimensionless | $\phi \in [0, 1)$, default $0.10$ |

All annualized rates follow APEX's 365-day year convention (`GROUND_TRUTH.md` §1.2):
$$\text{Daily Cost} = \frac{\text{Annual Cost}}{365}, \qquad \text{Hourly Cost} = \frac{\text{Annual Cost}}{365 \times 24}.$$

---

## 3. Asset Eligibility, Haircut & Multi-Venue Collateral Table

### 3.1 Default Collateral Universe (`DEFAULT_COLLATERAL_ASSETS`)

All haircut factors, yields, and caps below are parameterized conservative defaults subject to live venue confirmation prior to any real deployment:

| Asset | Class | Normal $h_i$ | Haircut Discount | Gross Yield APR | Hedge Cost APR | Net Carry APR | Delta-Hedged (1x Short Perp) | $\beta_i^{\text{crash}}$ | $\delta_i^{\text{depeg}}$ | Stressed $h_i^{\text{stress}}$ (`-35%` / `-3%`) | Asset Cap $w_{i,\max}^{\text{asset}}$ | Redemption Latency |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **`USDC`** | `liquid_usdc` | `1.00` | `0%` | `0.00%` | `0.00%` | `0.00%` | No (USD cash) | `0.00` | `0.00` | **`1.0000`** | `1.00` | `0 h` (instant) |
| **`BUIDL`** | `tokenized_tbill` | `0.98` | `2%` | `4.50%` | `0.00%` | `4.50%` | No (US T-Bills) | `0.00` | `0.01` | **`0.9702`** | `1.00` (uses global cap) | `2 h` (T+0/USDC) |
| **`USDY`** | `tokenized_tbill` | `0.95` | `5%` | `4.65%` | `0.00%` | `4.65%` | No (US T-Bills) | `0.00` | `0.02` | **`0.9310`** | `1.00` (uses global cap) | `24 h` |
| **`sUSDe`** | `yield_stablecoin` | `0.88` | `12%` | `8.50%` | `0.00%` | `8.50%` | Internal delta-neutral | `0.00` | `0.03` | **`0.8536`** | **`0.25`** (depeg stress cap) | `168 h` (7d unstake) |
| **`wstETH`** | `staked_crypto` | `0.82` | `18%` | `6.40%` | `0.80%` | `5.60%` | **Yes (1x ETH perp short)** | `1.00` | `0.05` | **`0.5064`** | `1.00` (uses global cap) | `24 h` |
| **`WBTC`** | `wrapped_crypto` | `0.85` | `15%` | `5.60%` | `0.70%` | `4.90%` | **Yes (1x BTC perp short)** | `1.00` | `0.02` | **`0.5415`** | `1.00` (uses global cap) | `4 h` |

### 3.2 Multi-Venue Eligibility Matrix (Parameterized Defaults — Unverified)

| Venue | `USDC` | `BUIDL` | `USDY` | `sUSDe` | `wstETH` (1x Hedged) | `WBTC` (1x Hedged) | Notes / `GROUND_TRUTH.md` Status |
|---|---|---|---|---|---|---|---|
| **Hyperliquid** | Yes | No | No | No | No | No | Mainnet unified account accepts spot USDC only; portfolio margin refused (`GROUND_TRUTH.md` §1.1, §4). |
| **Intafaced** | Yes | Yes | Yes | Yes | Yes | Yes | Future external venue; offline model defaults only (`GROUND_TRUTH.md` §0.1). |
| **Binance** | Yes | Yes | No | Yes | Yes | Yes | Portfolio Margin / BFUSD / institutional collateral tiers; unverified (`GROUND_TRUTH.md` §1.2). |
| **Bybit** | Yes | No | Yes | Yes | Yes | Yes | Unified Trading Account (UTA) collateral ratios; unverified (`GROUND_TRUTH.md` §1.2). |
| **OKX** | Yes | Yes | Yes | Yes | Yes | Yes | Multi-currency / PM margin tiers; unverified (`GROUND_TRUTH.md` §1.2). |
| **Deribit** | Yes | Yes | Yes | Yes | Yes | Yes | Cross-margin / institutional custody (BUIDL/USYC/sUSDe/stETH/BTC); unverified (`GROUND_TRUTH.md` §1.2). |

### 3.3 Strict Delta-Hedging & Conservative Crash-Valuation Rule for `wstETH` / `WBTC`

Every dollar allocated to `wstETH` or `WBTC` (`delta_hedged = True`) **must** be paired with a matching 1x short perpetual position of notional $N_i^{\text{short}} = T \cdot w_i$ (e.g., short ETH-PERP against `wstETH`, short BTC-PERP against `WBTC`) so directional crypto beta is neutralized in normal regimes ($\Delta_{\text{net}} \approx 0$). Its gross yield captures staking/lending carry plus conservative short-perp funding carry, explicitly debited by `hedge_cost_apr` (basis roll, rebalance slippage, and adverse funding episodes).

Despite the 1x perp short, the crash-stress valuation conservatively assigns $\beta_i^{\text{crash}} = 1.00$ (unnetted spot collateral floor) plus asset-specific depeg stress ($\delta_{\text{wstETH}} = 5\%$ for LST/ETH depeg, $\delta_{\text{WBTC}} = 2\%$ for wrapped-BTC peg stress) for three institutional risk reasons:
1. **Cross-venue / subaccount margin silos:** Unrealized profit on a short perp cannot always instantaneously offset spot collateral depreciation across custodial or venue boundaries.
2. **ADL & snapback squeeze risk (`GROUND_TRUTH.md` §1.1):** During extreme `-35%` cascades, profitable short perps face Auto-Deleveraging (ADL) risk, while violent rebounds drain liquid USDC variation margin before spot collateral can be unwound.
3. **Pro-cyclical exchange LTV cuts:** Venues tighten collateral haircuts on staked and wrapped crypto assets during high-volatility regimes.

---

## 4. Exact Kinked Utilization Borrow-Rate Curve

### 4.1 Piecewise-Linear Rate Formula

Margin borrowing pools across Aave, Binance, OKX, Bybit, and Hyperliquid apply a convex kinked rate curve that stays moderate below target utilization $u_{\text{kink}} \in [0.80, 0.90]$ and spikes sharply above $u_{\text{kink}}$ to incentivize rapid debt repayment and prevent liquidity-pool exhaustion:

$$r_{\text{borrow}}(u) = r_{\text{base}} + \text{slope}_1 \cdot \min(u, u_{\text{kink}}) + \text{slope}_2 \cdot \max(0,\; u - u_{\text{kink}}), \qquad u \in [0, 1].$$

Default institutional composite parameters (`compute_kinked_borrow_apr` & `BorrowCurve`):
- $r_{\text{base}} = 0.02$ (`2.0%` APR)
- $\text{slope}_1 = 0.06$ (`6.0%` APR per unit utilization below kink)
- $\text{slope}_2 = 0.80$ (`80.0%` APR per unit utilization above kink — a **$13.33\times$ jump** in marginal borrow-rate sensitivity!)
- $u_{\text{kink}} = 0.80$ (`80%` utilization)

**Marginal sensitivity across the kink:**
$$\frac{\partial r_{\text{borrow}}}{\partial u} = \begin{cases} \text{slope}_1 & 0 \le u < u_{\text{kink}}, \\ \text{slope}_2 & u_{\text{kink}} < u \le 1. \end{cases}$$

**Equivalence to normalized Aave v3 parameterization:** Setting $S_1^{\text{Aave}} = \text{slope}_1 \cdot u_{\text{kink}}$ and $S_2^{\text{Aave}} = \text{slope}_2 \cdot (1 - u_{\text{kink}})$ recovers $r_{\text{base}} + S_1^{\text{Aave}} \frac{\min(u, u_{\text{kink}})}{u_{\text{kink}}} + S_2^{\text{Aave}} \frac{\max(0, u - u_{\text{kink}})}{1 - u_{\text{kink}}}$ identically.

**Implied pool supply APR** under reserve factor $\phi \in [0, 1)$:
$$r_{\text{supply}}(u) = r_{\text{borrow}}(u) \cdot u \cdot (1 - \phi).$$

### 4.2 Exact Borrow-Spike Cost Shock Schedule (`$1,000,000` Borrowed, Default Curve)

For borrowed principal $D = \$1{,}000{,}000$, annual cost is $D \cdot r_{\text{borrow}}(u)$ and daily cost is $D \cdot r_{\text{borrow}}(u) / 365$:

| Utilization $u$ | Regime | Borrow APR $r_{\text{borrow}}(u)$ | Annual Borrow Cost ($D = \$1\text{M}$) | Daily Borrow Cost | Annual Shock vs Kink ($u=0.80$) |
|---|---|---|---|---|---|
| `50%` | Pre-kink | `5.00%` | `$50,000.00` | `$136.99` | `-$18,000.00` |
| `70%` | Pre-kink | `6.20%` | `$62,000.00` | `$169.86` | `-$6,000.00` |
| **`80%`** | **At kink** | **`6.80%`** | **`$68,000.00`** | **`$186.30`** | **`$0.00`** |
| `85%` | Post-kink spike | `10.80%` | `$108,000.00` | `$295.89` | `+$40,000.00` |
| `90%` | Post-kink spike | `14.80%` | `$148,000.00` | `$405.48` | `+$80,000.00` |
| `95%` | Post-kink spike | `18.80%` | `$188,000.00` | `$515.07` | `+$120,000.00` |
| `99%` | Crisis crunch | `22.00%` | `$220,000.00` | `$602.74` | `+$152,000.00` |

Crossing from `80%` to `99%` utilization more than **triples** (`3.24x`) daily borrow costs (`+$152,000/yr` shock per `$1M` borrowed), demonstrating why maintaining a dedicated liquid `USDC` buffer prevents emergency high-utilization borrowing.

---

## 5. Crash-Stress Liquidity Floor & Constrained Linear Program

### 5.1 Post-Shock Effective Haircutted Collateral Valuation

Under a simultaneous crypto crash of magnitude $d \in [0, 1)$ (default `0.35`, i.e., `-35%`) and yield-bearing stablecoin depeg $\delta_{\text{ys}} \in [0, 1)$ (default `0.03`, i.e., `-3%`), each asset $i$'s post-shock effective collateral factor is:

$$\delta_i^{\text{eff}} = \begin{cases} \max(\delta_i^{\text{depeg}},\; \delta_{\text{ys}}) & \text{if asset } i \text{ is a yield-bearing stablecoin (`sUSDe`)}, \\ \delta_i^{\text{depeg}} & \text{otherwise}, \end{cases}$$

$$h_i^{\text{stress}}(d, \delta_{\text{ys}}) = \operatorname{clip}\!\left(h_i \cdot \left(1 - \beta_i^{\text{crash}} \cdot d\right) \cdot \left(1 - \delta_i^{\text{eff}}\right),\; 0,\; h_i\right).$$

For zero-haircut liquid `USDC`, $h_{\text{USDC}} = 1.00$, $\beta_{\text{USDC}}^{\text{crash}} = 0$, $\delta_{\text{USDC}}^{\text{eff}} = 0 \implies h_{\text{USDC}}^{\text{stress}} = 1.00$ identically.

### 5.2 Exact Constrained Linear Program (`scipy.optimize.linprog`, `"highs"`)

Let $y_i^{\text{net}} = y_i^{\text{gross}} - c_i^{\text{hedge}}$ and $c_{\text{reb}} = \text{rebalance\_cost\_bp} \times 10^{-4}$. Introduce non-negative auxiliary turnover variables $t_i^+, t_i^- \ge 0$ with $w_i - w_i^0 = t_i^+ - t_i^-$ so exact one-way portfolio turnover is $\tau(\mathbf{w}, \mathbf{w}^0) = \frac{1}{2}\sum_{i=1}^N |w_i - w_i^0| = \frac{1}{2}\sum_{i=1}^N (t_i^+ + t_i^-)$ (when $c_{\text{reb}} = 0$, the LP reduces directly to $\mathbf{w} \in \mathbb{R}^N$).

**Objective — Maximize Net Annualized Treasury Collateral Yield:**
$$\max_{\mathbf{w},\, \mathbf{t}^+,\, \mathbf{t}^-} \quad \sum_{i=1}^{N} y_i^{\text{net}} w_i \;-\; \frac{c_{\text{reb}}}{2} \sum_{i=1}^{N} \left(t_i^+ + t_i^-\right)$$

**Subject to:**
1. **Exact Budget & Long-Only Constraints:**
   $$\sum_{i=1}^{N} w_i = 1, \qquad w_i \ge 0 \quad \forall i \in \{1, \dots, N\}.$$
2. **Minimum Zero-Haircut Liquid `USDC` Buffer (Instant Variation Margin Floor):**
   $$\sum_{i \in \mathcal{U}} w_i \ge w_{\text{USDC}}^{\text{eff}} \equiv \max\!\left(w_{\text{USDC}}^{\min},\; \frac{B_{\text{VM}}^{\$}}{T}\right).$$
   By default $w_{\text{USDC}}^{\min} = 0.25$ (keeping at least 25% of total treasury in instant zero-haircut `USDC` — $8.3\times$ APEX's 3% mainnet daily stop and $2.5\times$ APEX's 10% drawdown halt — so intraday variation margin calls never force emergency liquidation of tokenized T-Bills or staked assets).
3. **Single-Issuer & Depeg Stress Concentration Caps (Non-USDC Assets):**
   $$w_i \le \min\!\left(w_{\max}^{\text{single}},\; w_{i,\max}^{\text{asset}}\right) \quad \forall i \notin \mathcal{U}, \qquad w_i \le 1.0 \quad \forall i \in \mathcal{U}.$$
4. **Normal-Regime Initial Margin Coverage ($\ge 1.10\times$):**
   $$T \sum_{i=1}^{N} h_i w_i \ge 1.10 \cdot M_{\text{init}} \iff -\sum_{i=1}^{N} h_i w_i \le -\frac{1.10 \cdot M_{\text{init}}}{T}.$$
5. **Crash-Stress `-35%` / `-3%` Maintenance Margin Coverage ($\ge 1.25\times$):**
   $$T \sum_{i=1}^{N} h_i^{\text{stress}}(d, \delta_{\text{ys}}) w_i \ge 1.25 \cdot M_{\text{maint}} \iff -\sum_{i=1}^{N} h_i^{\text{stress}}(d, \delta_{\text{ys}}) w_i \le -\frac{1.25 \cdot M_{\text{maint}}}{T}.$$
6. **Exact Turnover Linearization (when $c_{\text{reb}} > 0$):**
   $$w_i - t_i^+ + t_i^- = w_i^0, \qquad t_i^+ \ge 0,\; t_i^- \ge 0 \quad \forall i \in \{1, \dots, N\}.$$

### 5.3 Derived Portfolio Metrics

Given optimal weights $\mathbf{w}^*$:
- **Weighted Normal Collateral Haircut:** $\bar{h} = \sum_i w_i^* h_i$
- **Weighted Stressed Collateral Haircut:** $\bar{h}^{\text{stress}} = \sum_i w_i^* h_i^{\text{stress}}$
- **Effective Normal Collateral:** $E_{\text{eff}} = T \cdot \bar{h}$
- **Effective Stressed Collateral:** $E_{\text{stress}} = T \cdot \bar{h}^{\text{stress}}$
- **Stressed Maintenance Margin Coverage Ratio:** $C_{\text{stress}} = E_{\text{stress}} / M_{\text{maint}}$ (when $M_{\text{maint}} > 0$, else `None` for strict JSON safety)
- **Net Annualized Yield:** $Y_{\text{net}} = \sum_i w_i^* y_i^{\text{net}} - c_{\text{reb}} \cdot \tau(\mathbf{w}^*, \mathbf{w}^0)$
- **Incremental Yield vs 100% Idle USDC:** $\Delta Y = Y_{\text{net}} - y_{\text{USDC}}^{\text{net}}$ (and $\Delta Y^{\$} = T \cdot \Delta Y$)

### 5.4 Fail-Closed Infeasibility Contract

Let $H_{\max}^{\text{norm}}$ and $H_{\max}^{\text{stress}}$ denote the maximum achievable normal and stressed collateral factors under budget, liquid USDC floor, and asset caps (both equal `1.00` whenever zero-haircut `USDC` is in the universe). Whenever HiGHS reports infeasibility (or post-solve constraint verification detects any violation $> 10^{-7}$):
1. Return `feasible = False`, `status = "INFEASIBLE"`, `constraints_satisfied = False`, empty/zero allocation plan, and `execution_mode = "DRY_RUN_PLAN_ONLY"`.
2. Compute exact shortfalls:
   $$\text{Shortfall}_{\text{init}} = \max\!\left(0,\; 1.10 M_{\text{init}} - T H_{\max}^{\text{norm}}\right), \qquad \text{Shortfall}_{\text{stress}} = \max\!\left(0,\; 1.25 M_{\text{maint}} - T H_{\max}^{\text{stress}}\right).$$
3. Compute exact minimum liquid `USDC` equity injection required to restore feasibility:
   $$\Delta E_{\min} = \max\!\left(\text{Shortfall}_{\text{init}},\; \text{Shortfall}_{\text{stress}},\; \max(0, B_{\text{VM}}^{\$} - T)\right).$$
4. Report exact maximum safe initial and maintenance margin supported by current equity ($T H_{\max}^{\text{norm}} / 1.10$, $T H_{\max}^{\text{stress}} / 1.25$) and explicit operator recommendations to **add USDC equity** or **reduce leverage**.

---

## 6. Determinism, Causal Integrity & Acceptance Verification

- **Pure point-in-time causation (`GROUND_TRUTH.md` §6.1, §6.5):** Every call consumes only point-in-time inputs ($T, M_{\text{init}}, M_{\text{maint}}$, current asset yields/haircuts, current weights). In any multi-period dry-run rebalance sequence, perturbing or shuffling future margin demands or yields at $t' > t$ produces bit-for-bit identical allocations at all steps $\le t$.
- **Zero I/O / Zero Network / Zero Signing (`GROUND_TRUTH.md` §0.1, §6.7):** Enforced statically by AST inspection in `tests/test_margin_yield_optimizer.py` confirming only stdlib (`__future__`, `dataclasses`, `math`, `typing`), `numpy`, and `scipy.optimize` are imported.
- **Verification suite (`tests/test_margin_yield_optimizer.py`):**
  1. Exact kinked borrow-rate piecewise linearity, continuity at `u_kink`, and sharp marginal slope jump past `u > 0.80` plus `simulate_borrow_spike_stress` shock math.
  2. Yield improvement strictly above 100% idle `USDC` while satisfying budget (`sum == 1`), non-negativity, liquid `USDC` floor, single-issuer caps, `sUSDe` depeg cap, `1.10x` normal initial margin, and `1.25x` `-35%`/`-3%` stressed maintenance margin.
  3. Crash-stress regime rotation: increasing `required_maint_margin_usd` or `stress_drop_pct` monotonically shifts collateral out of `wstETH`/`WBTC` into tokenized T-Bills (`BUIDL`/`USDY`) and `USDC`.
  4. Rebalance-cost anti-churn guard: low-yield assets below `rebalance_cost_bp` are not churned into.
  5. Fail-closed infeasibility on over-levered initial or maintenance margin with exact equity injection & leverage reduction recommendations.
  6. Multi-venue filtering (`Hyperliquid` USDC-only vs `Binance`/`Bybit`/`OKX`/`Deribit`/`Intafaced`) and `execution_mode == "DRY_RUN_PLAN_ONLY"`.
  7. Bit-for-bit determinism, causal future-perturbation invariance, strict RFC 8259 JSON serialization (`allow_nan=False`), and AST zero-network/signing/I/O audit.
