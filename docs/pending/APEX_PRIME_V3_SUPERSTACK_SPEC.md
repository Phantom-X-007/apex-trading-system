# APEX Prime v3 All-Weather Super-Stack & Wave 10 Uncorrelated Alpha Engines — Institutional Architecture & Math Specification

**Status:** `UNREGISTERED_RESEARCH_CANDIDATE` (`PAPER_SHADOW_ONLY`, `live_order_capable = False`, `advisory_only = True`).
**Registry Integrity:** Written strictly in `docs/pending/` per `docs/GROUND_TRUTH.md` §5. `docs/HL_EDGE.md`, `apex/trials.py` (`REGISTRY_TRIALS = 320`), `tests/test_evidence_laneD.py`, and all existing strategy/live modules are **untouched** (zero merge conflicts, zero live execution paths).
**Runtime Purity:** All four Wave 10 modules use **100% pure Python stdlib** (zero third-party imports, zero network calls, zero disk writes, zero key/signing access, RFC-8259 JSON with `allow_nan=False`).

---

## 0. Deliverables Map

| # | Module / Document | Role |
|---|---|---|
| 1 | `docs/pending/APEX_PRIME_V3_SUPERSTACK_SPEC.md` | Institutional architecture, formal math spec & Next Frontier Roadmap |
| 2 | `apex/alpha/basis_term_structure_alpha.py` | Wave 10 Alpha Engine #1: Dated-Futures Term-Structure Roll & Cash-and-Carry Basis Slope |
| 3 | `apex/alpha/liquidation_cascade_rebound.py` | Wave 10 Alpha Engine #2: Post-Cascade Mechanical Liquidation Rebound (Hawkes decay + OI flush) |
| 4 | `apex/alpha/lst_peg_yield_arb.py` | Wave 10 Alpha Engine #3: LST/LRT & Yield-Curve Peg-Dislocation Arbitrage |
| 5 | `apex/fund/apex_prime_superstack.py` | **APEX Prime v3 Super-Stack** (`APEX_PRIME_V3_STACK`): 12 sleeves / 5 risk buckets + ENB + GP + 7-Crisis Stress + Sprint 14 Terminal JSON |
| 6 | `tests/test_wave10_prime_superstack.py` | Offline AST purity, lookahead shuffling, execution realism, fail-closed, OOS/DSR/PBO & JSON test suite |

---

## 1. Constitutional Mandates (`docs/GROUND_TRUTH.md` §0, §1, §4, §6)

1. **Clock Domains & Causal Arrival Latency:** Every bar carries explicit UTC millisecond `event_ts_ms` and `arrival_ts_ms >= event_ts_ms`, evaluated against `decision_ts_ms`. Unarrived bars (`arrival_ts_ms > decision_ts_ms`), stale quotes (`decision_ts_ms - event_ts_ms > max_staleness_ms`), non-monotonic timestamps, or `NaN`/`Inf` inputs fail closed (`target_weight = 0.0`). Decisions computed at bar $t$ hold across $(t, t+1]$ (`held[t+1] = executed[t]`).
2. **Zero Mid Fills & Realistic Frictions:** Every fill crosses executable bid/ask (`half_spread_bp`), pays base venue fees (`GROUND_TRUTH.md` §1.1–1.2: Hyperliquid perp `4.5 / 1.5 bp`, Deribit `5.0 / 0.0 bp`, OKX/Binance `5.0 / 2.0 bp`), slippage, funding (`r > 0` means longs pay shorts), borrow/gas/bridge fees, tick/lot rounding, `$10` minimum notional, and depth-capped partial fills / liquidity rejections.
3. **Statistical Skepticism:** Mandatory bit-for-bit Lookahead Shuffling invariance on all 3 new engines and the superstack allocator; Purged Walk-Forward OOS evaluation (explicit purge + embargo gaps); Bailey–López de Prado Deflated Sharpe Ratio (DSR) at firm `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`; Combinatorially Symmetric Cross-Validation (CSCV) Probability of Backtest Overfitting (`PBO`).

---

## 2. Wave 10 New Uncorrelated Alpha Engines

### 2.1 Engine #1 — Dated-Futures Term-Structure Roll & Cash-and-Carry Basis Slope (`basis_term_structure_alpha.py`)

**Economic Edge:** Delta-neutral perpetual-vs-quarterly and front-vs-back calendar basis capture across Hyperliquid perpetuals ($h=1\text{ h}$) and Deribit/OKX/Binance dated futures ($h=8\text{ h}$).

- **Per-venue funding annualization ($h \in \{1, 4, 8\}$):**
  $$A_{\text{fund}}(r, h) = r \cdot \frac{24}{h} \cdot 365$$
- **Annualized dated-future basis & calendar slope ($0 < T_1 < T_2$):**
  $$b_k = \frac{F_k - S}{S}\cdot\frac{365}{T_k}, \qquad \text{slope}_{\text{ann}} = b_2 - b_1, \qquad f_{1,2} = \frac{F_2 - F_1}{F_1}\cdot\frac{365}{T_2 - T_1}, \qquad \text{roll\_down} = f_{1,2} - b_1$$
- **Funding-implied carry spread (causal EMA over $\le t$):**
  $$\text{carry\_spread}_t = b_{1,t} - \text{EMA}_t\!\big(A_{\text{fund}}(r_{\text{perp}}, h_{\text{perp}})\big)$$
- **Margin Haircut & Exact Liquidation Buffer:**
  $$m_{\text{eff}} = m_{\text{init}}(1 - h_{\text{col}}), \qquad \delta^*_{\text{liq}} = \frac{m_{\text{eff}} - m_{\text{maint}}}{1 + m_{\text{maint}}}, \qquad K = \frac{2 m_{\text{init}}}{\max(1 - h_{\text{col}}, 0.10)}$$
  Entries fail closed whenever $\delta^*_{\text{liq}} < \delta_{\min}$ (`0.10`) or $T_1 \le T_{\text{roll\_min}}$ (`5 d`).
- **Two-Leg Execution Hurdle & ROE:**
  $$C_{\text{rt}} = 2(c_1 + c_2), \qquad C_{\text{exec,ann}} = C_{\text{rt}}\cdot\frac{365}{H_{\text{eff}}}, \qquad Y_{\text{net}} = G_{\text{ann}} - C_{\text{exec,ann}} - r_{\text{borrow,eff}}, \qquad \text{ROE}_{\text{net}} = \frac{Y_{\text{net}}}{K}$$
  Accepts iff $G_{\text{ann}} > \kappa(C_{\text{exec,ann}} + r_{\text{borrow,eff}})$ and $\text{ROE}_{\text{net}} \ge \theta_{\text{entry}}$ (with hysteresis $\theta_{\text{exit}} < \theta_{\text{entry}}$).

---

### 2.2 Engine #2 — Post-Cascade Mechanical Liquidation Rebound (`liquidation_cascade_rebound.py`)

**Economic Edge:** Event-driven liquidity provision after forced leverage liquidations exhaust—strictly separated from informed fundamental crashes.

- **Critical Unit Rule:** Uses **base-unit contract Open Interest** (`oi_base`), never USD notional OI, preventing pure price drops from fabricating phantom OI flushes.
- **Four-Gate Causal Exhaustion Confirmation (ALL four required simultaneously):**
  1. **Lagged OI Flush:** $\text{oi\_flush}_t = \max\!\left(0, \frac{\max_{s\in[t-W,t-1]} \text{OI}_s - \text{OI}_t}{\max_{s\in[t-W,t-1]} \text{OI}_s}\right) \ge \theta_{\text{oi}}$ and $\Delta \text{OI}_t / \text{OI}_{t-1} \le 0.5\%$.
  2. **Funding Sign Compression:** $|f_t| \le \gamma_f \max_{s \in [t-W, t-1]} |f_s|$ or funding flips against the flushed side.
  3. **Orderbook Replenishment & Spread Normalization:** Defending-side depth ratio ($\text{bid\_depth}/\text{ask\_depth}$ for long rebound; inverted for short fade) $\ge \theta_{\text{rep}}$ (`1.15`) AND spread $\le 30\text{ bp}$.
  4. **Hawkes Intensity Decay from Peak (Anti-Knife-Catching Gate):**
     $$\lambda_t = \mu + e^{-\beta \Delta t_h}\max(0, \lambda_{t-1} - \mu) + \alpha \cdot \frac{V^{\text{liq}}_t}{\max(\text{EMA}_{t-1}(V^{\text{tot}}), 1)}$$
     Entry is **strictly blocked** (`CASCADE_ACTIVE_WAIT`) while $\lambda_t > \rho_{\text{decay}}\lambda_{\text{peak}}$ (`0.60`). Enters only once $\lambda_{\text{peak}} \ge \lambda_{\min}$ AND $\lambda_t \le \rho_{\text{decay}}\lambda_{\text{peak}}$.
- **Hard Toxic Continuation Veto:** Sharp move ($\ge 1.8\text{ ATR}$) paired with **rising OI** ($> +1.5\%$) immediately vetoes entry / flattens (`TOXIC_VETO`).
- **Exit Discipline:** Intrabar ATR-scaled hard stop (`1.75 * ATR` with extra stop slippage), linear time-decay exit (`max_hold_bars = 6`), and Hawkes re-acceleration kill (`lambda_t > 0.95 * entry_peak`).

---

### 2.3 Engine #3 — LST/LRT & Yield-Curve Peg-Dislocation Arb (`lst_peg_yield_arb.py`)

**Economic Edge:** Delta-neutral secondary-market discount capture on `wstETH/ETH`, `jitoSOL/SOL`, `sUSDe/USDe`, and `USDY/USDC` against deterministic protocol redemption NAV.

- **Net Edge & Queue Carry Latency Deduction (bp):**
  $$E_{\text{net,bp}} = D_{\text{gross,bp}} - \Big(C_{\text{dex+impact}} + C_{\text{perp\_hedge}} + C_{\text{protocol}} + C_{\text{gas+bridge}}\Big) - C_{\text{queue\_carry}} - C_{\text{perp\_funding\_drag}} - H_{\text{credit}}$$
  where unstaking queue latency explicitly deducts:
  $$C_{\text{queue\_carry}} = \frac{\text{queue\_days}}{365}\cdot \max(0, r_{\text{queue\_funding}})\cdot 10^4$$
- **Protocol Credit-Score Haircut & Conservative Incomplete-Telemetry Cap:**
  - Complete credit telemetry (`credit_score`, `collateral_backing_ratio`, `tvl_usd`, `depeg_velocity_bp_per_h`): $H_{\text{credit}} = \frac{100 - \text{score}}{100}\cdot 200\text{ bp}$.
  - **Incomplete telemetry (any field `None`):** Conservative `150 bp` haircut AND max position weight capped to `25%` of normal ceiling (`incomplete_credit_weight_cap_mult = 0.25`).
  - **Hard Solvency / Death-Spiral Vetoes:** Unconditional flat (`w = 0`, 4-bar cooldown) on `credit_score < 55`, `backing < 0.97`, `TVL < $25M`, `max(reported_vel, causal_vel) > 150 bp/h`, or `ask < 0.70 * NAV`.

---

## 3. APEX Prime v3 All-Weather Super-Stack (`apex_prime_superstack.py`)

### 3.1 12 Orthogonal Alpha Sleeves Across 5 Risk Buckets

| Risk Bucket | Bucket Cap | Sleeves Included | Alpha Archetype |
|---|---:|---|---|
| 1. `core_carry_mean_rev` | $\le 35\%$ | `hl_core_v2_turbo`, `weekend_fade_v2_meta` | Upgraded funding carry + meta-labeled weekend mean reversion |
| 2. `trend_structural_event` | $\le 35\%$ | `bayes_trend_v2_smart`, `unlock_v2_beta_neutral` | Upgraded multi-horizon trend + beta-neutral token unlocks |
| 3. `term_structure_yield_arb` | $\le 35\%$ | `basis_term_structure_alpha` *(New)*, `lst_peg_yield_arb` *(New)*, `cross_venue_funding_arb` | Calendar basis roll, LST NAV discounts, cross-venue funding |
| 4. `volatility_convexity` | $\le 35\%$ | `whalley_wilmott_gamma_scalp`, `rough_vol_var_swap` | Positive crisis convexity, gamma scalping, variance risk premium |
| 5. `microstructure_mechanical_flow` | $\le 35\%$ | `stoikov_ofi_maker`, `liquidation_cascade_rebound` *(New)*, `causal_whale_flow` | Passive OFI making, post-cascade exhaustion rebounds, whale flow |

*(Note: Legacy Core Upgraded Carry/Trend's 4 sleeves are cleanly partitioned into Bucket 1 Carry/Mean-Rev and Bucket 2 Trend/Structural Event so carry risk and directional trend risk are capped independently across the 5 orthogonal buckets.)*

### 3.2 Allocation Mathematics & Hard Invariants

1. **ENB Maximization + Correlation-Cluster Risk Parity:**
   - Strictly causal diagonal-shrunk covariance $\Sigma_t$ (`shrinkage = 0.20`), decomposed via pure-stdlib Jacobi rotations $\Sigma_t = V\Lambda V^\top$.
   - Meucci (2009) Effective Number of Bets: $\text{ENB}(w) = \exp\!\left(-\sum_k p_k \ln p_k\right)$, where $p_k = \frac{(v_k^\top \tilde{w})^2 \lambda_k}{\tilde{w}^\top \Sigma_t \tilde{w}}$.
   - Cluster-penalized risk parity seed $w^{\text{rp}}_i \propto \frac{\text{tilt}_i}{\sigma_i \sum_j \max(0, \rho_{ij})}$, refined by deterministic projected coordinate ascent maximizing $\text{ENB}(w) + \eta \cdot \text{RegimeUtility}(w)$.
   - Hard polytope invariants enforced at every bar:
     - Single sleeve $\le 20\%$ (`max_sleeve_weight = 0.20`)
     - Single risk bucket $\le 35\%$ (`max_bucket_weight = 0.35`)
     - Active orthogonal sleeves $\ge 6$ (`min_active_sleeves = 6`, unless fail-closed halt)
2. **Causal 4-Regime Dynamic Tilt:**
   - `CALM_CARRY` (`gross = 1.00`), `TRENDING_MOMENTUM` (`gross = 1.00`), `HIGH_VOL_STRESS` (`gross = 0.65`, tilts toward convexity & cascade rebound), `CONTAGION_DEFENSE` (`gross = 0.35`, 65% cash defense, slashes crowded carry/credit), and `FAIL_CLOSED_HALT` (`gross = 0.00` on invalid/stale/unarrived inputs).
3. **Turnover-Aware Garleanu-Pedersen Partial Rebalancing:**
   - Per-sleeve blending speed $\alpha_i = \text{clip}\!\left(\frac{1}{1 + \kappa_{\text{gp}} c_i / \sigma_i},\; \alpha_{\min},\; 1\right)$ with L1 deadband (`80 bp`) for non-urgent expansions; **risk reductions under stress/contagion or cap breaches execute immediately with zero delay**.
4. **7-Crisis Stress Replay & 5-Stack Comparison Matrix:**
   - Replays `black_thursday_2020`, `may_2021_liquidation_crash`, `luna_ust_contagion_2022`, `ftx_venue_insolvency_2022`, `usdc_depeg_2023`, `yen_carry_shock_2024`, and `hl_adl_cascade_2025`.
   - Benchmarks `hl_core`, `stack_core`, `stack_combo`, `apex_all_weather_superstack`, and `apex_prime_v3` on identical causal panels, friction models, DSR/PBO, ENB, and crisis replays, exporting `build_prime_stack_dashboard_payload()` directly for Sprint 14 APEX Terminal.

---

## 4. Pre-Registration Promotion Gates & Kill Criteria

Before any Wave 10 module can move from `UNREGISTERED_RESEARCH_CANDIDATE` to forward paper tracking (and **never** to funded mainnet without explicit owner sign-off):
1. Main agent merges registration into `docs/HL_EDGE.md` and increments `REGISTRY_TRIALS`.
2. Passes `PORTFOLIO_GATES`: `profit_factor > 1.2`, `PSR > 0.95`, `DSR > 0.90` at full firm trials, CSCV `PBO < 0.35`, bootstrap 95th-pct max DD `< 25%`, `trades >= 100`.
3. Retains positive net Sharpe under `cost_mult = 2.0` (double costs) and `+1 bar` signal delay.
4. Passes sealed single-use holdout (`net Sharpe >= 0.50`, `max DD < 15%`).

---

## 5. Next Frontier Roadmap (Future Quarters)

Four uncorrelated alpha & infrastructure frontiers queued for subsequent research cycles (all `PAPER_SHADOW_ONLY` until pre-registered and validated):

1. **Options Skew & Term-Structure Volatility Surface Arbitrage (Q+1):**
   - Fit arbitrage-free SVI/SSVI implied-vol surfaces across Deribit/OKX/Aevo expiries; trade 25-delta risk-reversal skew dislocations, calendar vega spreads, and butterfly convexity mispricings delta-hedged via Hyperliquid perps with explicit vanna/volga hedging costs.
2. **Cross-Chain MEV & Intent-Auction Maker / RFQ Solver (Q+2):**
   - Participate as a deterministic inventory-bounded solver in CowSwap / UniswapX / 1inch Fusion / HyperEVM intent auctions, pricing batch execution against CEX/HyperCore orderbook liquidity plus cross-chain bridge/finality risk haircuts and reverting-tx gas protection.
3. **Event-Driven Governance, Tokenomics & Exchange-Listing Catalyst Engine (Q+3):**
   - Strictly causal structured-event alpha around DAO fee-switch/buyback votes, protocol emission halvings, index inclusions, and tier-1 perp/spot listings—hedged beta-neutral against sector baskets with hard liquidity/borrow filters and pre-announcement leakage guards.
4. **Regime-Switching Macro Liquidity Overlay (Q+4):**
   - Low-turnover cross-asset liquidity state filter integrating global central-bank net liquidity (Fed balance sheet minus TGA & RRP), real yields, DXY impulse, and stablecoin net mint/burn velocity (with explicit publication-lag timestamps!) to dynamically modulate portfolio gross budget and convexity hedge sizing.
