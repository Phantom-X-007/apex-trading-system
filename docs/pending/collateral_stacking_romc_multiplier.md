# Pre-Registration & Quantitative Spec: Institutional Collateral Stacking, Unified Funding Settlement-Clock (H5+H6+H7) & RoMC Multiplier Engine

**Status:** DRAFT pre-registration & quantitative specification (Wave 31-F, Pure Lane A). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner reviews and merges. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`).

- **Operating Stance mandate:** `docs/APEX_MASTER_STRATEGY.md` Rule #9 (*"Cheap capital is an edge. Finance proven sleeves at the cheapest rate on the map. Never let idle cash sit at zero"*), §9 (10-Desk Map), §10 (Rate Desk R1–R3), §14B (Detective File H5–H7).
- **Implementation module:** [`apex/collateral_stacking_engine.py`](../../apex/collateral_stacking_engine.py) (`SCHEMA = "apex.collateral_stacking_romc.v1"`, ready for Control Center `v21.12.0`).
- **Verification suite:** [`tests/test_collateral_stacking_engine.py`](../../tests/test_collateral_stacking_engine.py).
- **Hard boundaries:** Pure Lane A; zero `apex.live.*` imports, zero network/socket I/O, zero wall-clock reads inside pure functions, zero signing/keys/transfers, **Drift hard-blocked across every path**.

---

## 0. Ground-Truth & Zero-Trust Invariants

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** All yields, borrow curves, utilizations, haircuts, depeg sigmas, funding rates, premiums, fees, slippage, RoMC scores, and USD allocations run in exact `decimal.Decimal` (`Context(prec=50)`). Raw Python `float`, `bool`, `None`, `NaN`, `sNaN`, `Inf`, `-Inf`, negative equity/notionals, future timestamps (`ts_ms > now_ms`), and stale telemetry (`now_ms - ts_ms > max_age_ms`) fail closed immediately (`CollateralStackingError`).
2. **Non-negotiable Drift hard-blocklist:** Any instrument, venue, protocol, coin, unit, or program ID referencing Drift (`drift`, `drift_v2`, `driftv2`, `drift-v2`, `drift_protocol`, `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`) fails closed unconditionally (`DriftBlockedError`, code `DRIFT_PROTOCOL_HARD_BLOCKED`).
3. **Zero directional risk added on collateral stacking:** Non-USD liquid-staking collateral (`WSTETH`, `JITOSOL`) MUST satisfy `is_delta_neutral == True` (strictly paired with a 1x short perp/future hedge whose financing cost is deducted inside `borrow_cost_at_utilization_kink`). Any unhedged volatile collateral fails closed (`UNHEDGED_DIRECTIONAL_RISK`). The optimizer certifies `directional_delta_added == Decimal("0")`.
4. **Viewer-safe & zero-secret canonical snapshots:** Every snapshot emitted by `build_collateral_stacking_snapshot` passes recursive `assert_viewer_safe_snapshot` (zero secret/PII keys, zero raw `0x` 40/64-hex literals, zero Bearer/`sk-`/`ghp_`/`AKIA` tokens, zero floats) and carries a deterministic `snapshot_sha256` verified via `hmac.compare_digest`.
5. **Risk reductions never blocked:** Under `HALT_REDUCE_ONLY`, the RoMC allocator zeroes every target margin allocation (`allocated_margin_usd == 0`, `unallocated_reserve_usd == total_equity_usd`).

---

## 1. Component 1 — Yield-Bearing Margin Collateral Stacker (`CollateralStackingOptimizer`)

### 1.1 Canonical 10-Instrument Collateral Universe

| # | Instrument ID | Asset Class | Venue / Protocol | Delta Neutrality | Liquidity Profile |
|---|---|---|---|---|---|
| 1 | `TBILL_SGOV` | `US_TREASURY_BILL` | IBKR / iShares SGOV | Native USD | T0/1h liquid ETF collateral |
| 2 | `SPX_BOX_R1` | `EUROPEAN_BOX_SPREAD` | IBKR / Cboe OCC European Box | Native USD | 1h intraday box unwind |
| 3 | `DERIBIT_BOX` | `CRYPTO_EUROPEAN_BOX` | Deribit Linear USDC Box (offshore capped) | Native USDC | 2h box unwind |
| 4 | `USDC_AAVE_V3` | `DEFI_LENDING_USDC` | Ethereum Aave V3 | Native USDC | Instant (utilization-gated) |
| 5 | `USDC_MORPHO_BLUE` | `DEFI_LENDING_USDC` | Ethereum Morpho Blue | Native USDC | Instant (utilization-gated) |
| 6 | `USDC_KAMINO` | `DEFI_LENDING_USDC` | Solana Kamino Lend *(Drift excluded)* | Native USDC | Instant (utilization-gated) |
| 7 | `HYPERLEND_USDC` | `DEFI_LENDING_USDC` | HyperEVM HyperLend | Native USDC | Instant (utilization-gated) |
| 8 | `SUSDE_STAKED` | `YIELD_SYNTHETIC_USD` | Ethereum Ethena sUSDe | Delta-neutral synthetic USD | 168h (7d) unbonding cooldown |
| 9 | `WSTETH` | `DELTA_HEDGED_LST` | Lido wstETH + 1x short ETH perp | Strict 1x delta-hedged | 12h DEX/exit queue |
| 10 | `JITOSOL` | `DELTA_HEDGED_LST` | JitoSOL + 1x short SOL perp | Strict 1x delta-hedged | 24h DEX/epoch exit |

### 1.2 Exact Effective Net Yield Identity

For every instrument $i$, the exact annualized **Effective Net Yield** (decimal rate, where `0.01 = 100 bp/yr`) is:

$$y_{\text{net},i} = y_{\text{base},i} - c_{\text{borrow},i}(u_i) - c_{\text{haircut},i} - c_{\text{depeg},i}$$

1. **Jump-Rate Utilization-Kink Convexity (`JumpRateModel`):**
   Given pool utilization $u \in [0, 1]$, optimal kink $u^* \in (0.01, 0.99)$, base rate $r_0 \ge 0$, slope below kink $s_1 \ge 0$, jump slope above kink $s_2 \ge 0$, and optional quadratic curvature $\gamma \ge 0$ (Aave V3 / Kamino / Morpho Blue / HyperLend):
   $$r_{\text{jump}}(u) = \begin{cases} r_0 + s_1 \cdot \dfrac{u}{u^*} & \text{if } 0 \le u \le u^* \\[8pt] r_0 + s_1 + s_2 \cdot \dfrac{u - u^*}{1 - u^*} + \gamma \cdot s_2 \cdot \left(\dfrac{u - u^*}{1 - u^*}\right)^2 & \text{if } u > u^* \end{cases}$$
   with exact marginal slope:
   $$\frac{\partial r_{\text{jump}}}{\partial u} = \begin{cases} \dfrac{s_1}{u^*} & u < u^* \\[8pt] \dfrac{s_2}{1 - u^*}\left(1 + 2\gamma \cdot \dfrac{u - u^*}{1 - u^*}\right) & u \ge u^* \end{cases}$$
   Whenever $\frac{s_2}{1 - u^*} > \frac{s_1}{u^*}$ and $\gamma \ge 0$, $r_{\text{jump}}(u)$ is **globally convex** on $[0, 1]$ and **strictly convex** across the kink $u^*$. The total borrow/kink cost entering $y_{\text{net}}$ is:
   $$c_{\text{borrow}}(u) = \lambda_{\text{borrow}} \cdot r_{\text{jump}}(u) + \omega_{\text{kink}} \cdot \max\!\big(0,\; r_{\text{jump}}(u) - r_{\text{jump}}(u^*)\big) + c_{\text{hedge}}$$
2. **Haircut Opportunity Cost:**
   Posting collateral with exchange haircut $h_i \in [0, 0.95]$ traps fraction $h_i$ of usable margin at the desk's scarce-margin opportunity hurdle $r_{\text{opp}}$ (default `8.00%/yr`):
   $$c_{\text{haircut},i} = h_i \cdot r_{\text{opp}}$$
3. **Tail Depeg & Protocol Reserve:**
   Given 1-sigma depeg volatility $\sigma_{\text{depeg},i}$, 5-sigma depeg shock $\Delta_{5\sigma,i} = 5 \cdot \sigma_{\text{depeg},i}$, annualized tail hazard weight $p_{\text{tail}} = 0.10$ (1-in-10-year 5-sigma shock amortization), and smart-contract/counterparty risk $\lambda_{\text{sc},i}$:
   $$c_{\text{depeg},i} = p_{\text{tail}} \cdot \Delta_{5\sigma,i} + \lambda_{\text{sc},i}$$

### 1.3 Fail-Closed Collateral Eligibility Gates

An instrument is rejected fail-closed (`eligible = False`, `allocated_usd = 0`) if ANY of the following holds:
1. **Drift Blocklist (`DRIFT_PROTOCOL_HARD_BLOCKED`):** Raises `DriftBlockedError` by default (`raise_on_drift=True`), or quarantines with `0` allocation when `raise_on_drift=False`.
2. **5-Sigma Depeg Liquidation Buffer (`INSUFFICIENT_5SIGMA_DEPEG_BUFFER` / `EXCESSIVE_5SIGMA_DEPEG_RISK`):**
   - Exact collateral drop to forced liquidation:
     $$B_{\text{liq},i} = \begin{cases} 1 & \text{if } \text{LTV}_{\text{eff},i} = 0 \\ 0 & \text{if } \text{LTV}_{\text{eff},i} \ge \text{LTV}_{\text{liq},i} \\ 1 - \dfrac{\text{LTV}_{\text{eff},i}}{\text{LTV}_{\text{liq},i}} & \text{otherwise} \end{cases}$$
   - Require BOTH $\Delta_{5\sigma,i} \le 0.20$ AND $B_{\text{liq},i} - \Delta_{5\sigma,i} \ge c_{\min}$ (`min_safety_cushion = 0.01`, i.e., $\ge 100\text{ bp}$ remaining margin cushion AFTER absorbing a full 5-sigma depeg).
3. **Redemption Queue & Pool Utilization Liquidity Gate (`REDEMPTION_QUEUE_EXCEEDED`, `UTILIZATION_LIQUIDITY_CRUNCH`, `INSUFFICIENT_REDEMPTION_LIQUIDITY`):**
   - Require $u_i < 0.95$ (`max_utilization_hard_cap`), `redemption_queue_hours <= max_redemption_queue_hours`, and `available_redemption_liquidity_usd > 0`.
   - Per-instrument liquidity ceiling: $\text{cap}_{\text{liq},i} = \lfloor \text{available\_redemption\_liquidity\_usd}_i / 2.0 \rfloor_{0.01}$ ($\ge 2\times$ exit liquidity coverage).
4. **Directional Risk Neutrality (`UNHEDGED_DIRECTIONAL_RISK`):** Require `is_delta_neutral == True`.
5. **Portfolio Instant-Liquidity Floor & Exact Capital Conservation:**
   - Pass 1 fills at least `min_instant_liquidity_weight` (`20%`) of equity into instant-exit (`redemption_queue_hours <= 1h`) instruments or reserves the shortfall in instant Cash USDC.
   - Pass 2 allocates remaining equity deterministically in descending `effective_net_yield` order (only for $y_{\text{net},i} > y_{\text{cash}}$) up to $\min(\text{equity} \cdot w_{\max,i},\; \text{cap}_{\text{liq},i})$, rounding down to cents (`ROUND_DOWN`) so $\sum_i A_i + A_{\text{cash}} = E$ exactly.
   - Outputs incremental annualized yield boost in bps: $\Delta y_{\text{bps}} = (y_{\text{net,port}} - y_{\text{cash}}) \times 10{,}000$, and USD: $\Delta \text{USD} = E \cdot (y_{\text{net,port}} - y_{\text{cash}})$.

---

## 2. Component 2 — Unified Cross-Venue Funding Settlement-Clock & Cap-Dislocation Engine (H5 + H6 + H7)

### 2.1 Venue Timetables, Fee Schedules & Caps (`GROUND_TRUTH.md` §1.1–§1.2)

| Venue | Settlement Model | Intervals Supported | Maker / Taker (bp/side) | Default Hard Cap | Notes |
|---|---|---|---|---|---|
| **Hyperliquid** | Continuous 1h average | `1h` | `1.5` / `4.5` | `0.50%/h` (`50 bp/h`) | Cap measured binding 2026-11-26 (`MOVE`); floor `0.00125%/h` |
| **Binance USD-M** | Discrete snapshot | `8h` (`00/08/16`), dynamic `4h`/`1h` | `2.0` / `5.0` | `0.75%` / interval | Shortens `8h -> 4h -> 1h` when extreme funding binds cap |
| **Bybit** | Discrete snapshot | `8h`, dynamic `4h`/`1h` | `2.0` / `5.5` | `0.75%` / interval | Dynamic interval shortening at cap |
| **OKX** | Discrete snapshot | `8h`, dynamic `4h`/`1h` | `2.0` / `5.0` | `0.75%` / interval | Dynamic interval shortening at cap |

**Clock normalization invariant:** Rates across venues with different intervals $\Delta_v \in \{1, 4, 8\}$ are NEVER compared raw; always annualize on each venue's own clock:
$$\text{APR}_v = r_v \cdot \frac{24}{\Delta_v} \cdot 365$$
Settlement count inside any trade window $(t_{\text{entry}}, t_{\text{exit}}]$ is strictly half-open (payment at exact entry instant is never collected/paid).

### 2.2 H5 — Settlement-Hour Drift Windows

At explicit UTC decision timestamp `now_ms` relative to the active CEX settlement grid (`4h` or `8h`, tracking `cex_active_interval_h < cex_base_interval_h`):
- `POST_SETTLEMENT`: $0 \le \text{now} - S_{\text{prev}} < 1\text{h} \implies d = +\operatorname{sign}(r_{\text{CEX}})$ (payers re-entering post-snapshot).
- `PRE_SETTLEMENT`: $0 < S_{\text{next}} - \text{now} \le 1\text{h} \implies d = -\operatorname{sign}(r_{\text{CEX}})$ (payers unwinding pre-snapshot).
- `OFF_WINDOW`: $d = 0$.

Expected gross and net drift (bp):
$$\delta_{\text{hourly}} = \frac{r_{\text{CEX}}}{\Delta_{\text{CEX}}} - r_{\text{HL}}, \qquad \text{Gross}_{\text{bp}} = \left(|r_{\text{CEX}}| \cdot \beta_{\text{drift}} + |\delta_{\text{hourly}}|\right) \times 10{,}000$$
$$\text{Net}_{\text{maker}} = \text{Gross}_{\text{bp}} - d \cdot r_{\text{HL}} \cdot 10{,}000 - 2 \cdot f_{\text{HL,maker}} - 2 \cdot \text{slip}_{\text{bp}}$$
$$\text{Net}_{\text{taker}} = \text{Gross}_{\text{bp}} - d \cdot r_{\text{HL}} \cdot 10{,}000 - 2 \cdot f_{\text{HL,taker}} - 2 \cdot \text{slip}_{\text{bp}}$$

### 2.3 H6 — Schedule-Mismatch Carry Rotation

Hold Leg A (discrete CEX across its settlement $S_A$) hedged by Leg B (Hyperliquid 1h or offset CEX) over $(t_{\text{entry}}, t_{\text{exit}}]$ with exact settlement counts $n_A, n_B$:
$$\text{GrossCarry}_{\text{bp}} = \left|n_A \cdot r_A - n_B \cdot r_B\right| \times 10{,}000$$
$$\text{Net}_{\text{maker}} = \text{GrossCarry}_{\text{bp}} - 2(f_{A,\text{maker}} + f_{B,\text{maker}}) - 4\cdot\text{slip}_{\text{bp}} - \text{basis\_haircut}_{\text{bp}}$$
$$\text{Net}_{\text{taker}} = \text{GrossCarry}_{\text{bp}} - 2(f_{A,\text{taker}} + f_{B,\text{taker}}) - 4\cdot\text{slip}_{\text{bp}} - \text{basis\_haircut}_{\text{bp}}$$
Actionable (`ROTATE_CARRY_MAKER_ONLY` / `ROTATE_CARRY_TAKER_OR_MAKER`) strictly when net spread clears both round-trip 4-leg costs and `h6_min_net_spread_bp = 3.0 bp`.

### 2.4 H7 — Funding-Cap Dislocation Convergence (Delta-Neutral Basis ONLY)

Wave 22-A empirical finding: extreme funding reverts `86.9%–100%`, **but unhedged directional fades lose `-327.89 bp` (`z = -3.04`)**. Therefore H7 enforces:
1. **Cap-Pin Hard Veto (`CAP_PINNED_BUILDING`):** When $|r_t|/C_v \ge 0.90$, $|p_t| > C_v$, and pressure is not releasing ($|r_t| \ge |r_{t-1}|$ and $|p_t| \ge |p_{t-1}|$), return `WAIT_CAP_RELEASE_DO_NOT_FADE` (`perp_direction = 0`, `spot_hedge_direction = 0`).
2. **Release Convergence (`CAP_RELEASE_CONVERGENCE`):** Only after a pinned cap begins releasing ($|r_t| < |r_{t-1}|$ or $|p_t| < |p_{t-1}|$) with residual dislocation $|p_t| \ge 25\text{ bp}$, enter a **strictly delta-neutral perp+spot basis pair** ($d_{\text{perp}} = -\operatorname{sign}(p_t)$, $d_{\text{spot}} = -d_{\text{perp}}$):
   $$\text{Gross}_{\text{bp}} = \kappa_{\text{capture}} \cdot |p_t| \cdot 10{,}000 + 0.50 \cdot (-d_{\text{perp}}) \cdot r_t \cdot H_{\text{hold}} \cdot 10{,}000$$
   $$\text{Net}_{\text{maker}} = \text{Gross}_{\text{bp}} - 2(f_{\text{perp,maker}} + f_{\text{spot,maker}}) - 4\cdot\text{slip}_{\text{bp}} - c_{\text{spot\_borrow,bp}}$$
   $$\text{Net}_{\text{taker}} = \text{Gross}_{\text{bp}} - 2(f_{\text{perp,taker}} + f_{\text{spot,taker}}) - 4\cdot\text{slip}_{\text{bp}} - c_{\text{spot\_borrow,bp}}$$

---

## 3. Component 3 — Return-on-Scarce-Margin-Capital (`RoMC`) Allocator

### 3.1 Full 21-Unit Canonical Roster (10 APEX Desks + 11 Standalone Bots)

- **10 APEX Desks (`APEX_DESK`):** `DESK_01_TREND`, `DESK_02_CARRY`, `DESK_03_FADE_SHOCKS`, `DESK_04_MEME`, `DESK_05_LIQ_ORACLE`, `DESK_06_RATE`, `DESK_07_GROUND_TRUTH`, `DESK_08_SESSION`, `DESK_09_PREDICTION_WEATHER`, `DESK_10_FLOW_DETECTIVE`.
- **11 Standalone Bots (`STANDALONE_BOT`):** `mev_bot`, `hypercore_evm_arb`, `pga_gas_optimizer`, `sol_jito_bot` *(Kamino/MarginFi/Save/Sanctum — Drift hard-blocked)*, `meme_jito_bot`, `sui_mev_bot`, `keepers_evm`, `evm_hidden_edges_bot`, `univ4_fluid_bot`, `oracle_rebase_bot`, `stablecoin_depeg_bot`.

### 3.2 Exact Risk-Adjusted RoMC & Capital Conservation

For each unit $i \in \{1, \dots, 21\}$ with scarce capital denominator $K_i^{\text{scarce}} \ge \$50$ (minimal hot-wallet gas float + revert cap for `ZERO_BALANCE_SHEET_FLASH` bots vs full balance-sheet margin requirement for `MARGIN_SLEEVE` / `BINARY_COLLATERAL` / `CAPPED_HOT_WALLET` sleeves):

$$\text{RoMC}_i^{\text{raw}} = \frac{E[\text{NetPnL}_{\text{ann},i}]}{K_i^{\text{scarce}}}, \qquad \text{RoMC}_i^{\text{adj}} = \frac{\text{RoMC}_i^{\text{raw}} \cdot q_i \cdot \tau_i(\text{regime})}{1 + 2.0 \cdot \text{DD}_{\text{stress},i} + 1.0 \cdot \sigma_{\text{ann},i}}$$

- **Ranking invariance:** $\text{RoMC}_i^{\text{adj}}$ is independent of `total_equity_usd` and invariant under input permutation and uniform positive return scaling.
- **Regime throttle matrix ($\tau_i$):**
  - `CALM_RISK_ON`: `1.00` all units.
  - `ELEVATED_STRESS`: `0.75` balance-sheet sleeves, `1.00` zero-balance-sheet flash bots.
  - `BOX_STRESS_100BP`: `0.50` balance-sheet sleeves, `1.00` flash bots.
  - `CRISIS_DEFCON_1`: `0.25` balance-sheet sleeves, `1.00` flash bots (capped to gas float).
  - `HALT_REDUCE_ONLY`: `0.00` all units (zero allocations).
- **Exact two-bucket capped water-filling:**
  - Effective per-unit ceiling: $C_i^{\text{eff}} = \min\!\left(\lfloor E \cdot c_{\text{frac},i} \cdot \tau_i \rfloor_{0.01},\; \lfloor C_{\text{abs},i} \cdot \tau_i \rfloor_{0.01}\right)$.
  - Bucket A (`ZERO_BALANCE_SHEET_FLASH` & `TELEMETRY_INFRASTRUCTURE`) fills tiny gas-float capacities first within $E \cdot \tau_{\text{flash}}$.
  - Bucket B (`MARGIN_SLEEVE`, `CAPPED_HOT_WALLET`, `BINARY_COLLATERAL`) water-fills proportionally to $\text{RoMC}_i^{\text{adj}}$ within $\min(E - \text{spent}_A,\; \lfloor E \cdot \tau_{\text{margin}} \rfloor_{0.01})$.
  - **Exact conservation guaranteed:** $\forall i,\; 0 \le A_i \le C_i^{\text{eff}}$, $w_i = A_i / E \ge 0$, and $\sum_{i=1}^{21} A_i \le E$.

---

## 4. Control Center `v21.12.0` Canonical Snapshot Contract (`apex.collateral_stacking_romc.v1`)

`build_collateral_stacking_snapshot(total_equity_usd=None, market_rates=None)` returns a deterministic, secret-free, viewer-safe dictionary containing:
- Boundary metadata: `schema`, `control_center_version` (`"21.12.0"`), `paper_shadow_only` (`True`), `live_order_capable` (`False`), `execution_mode` (`"PAPER_SHADOW_ONLY"`), `viewer_safe` (`True`), `drift_hard_blocked` (`True`), `blocked_protocols`, `as_of_ms`, `regime`, `total_equity_usd`.
- `collateral_stacking`: optimal collateral mix, all 10 instrument evaluations, `incremental_yield_boost_bps`, `incremental_annualized_yield_usd`, `effective_usable_margin_usd`, `directional_delta_added` (`"0"`), `rejected_instruments`.
- `funding_clock_optimizer`: H5, H6, H7 signals, dynamic interval switches, cap breaches, ranked `actionable_opportunities`, `estimated_annualized_clock_boost_bps`.
- `romc_allocator`: all 21 ranked units (`desk_count == 10`, `bot_count == 11`), exact scarce denominators, allocations, reserve balance, and portfolio expected RoMC.
- `combined_portfolio_multiplier`: unified headline capital-efficiency multiplier combining base RoMC + collateral stacking boost + funding-clock boost.
- `snapshot_sha256`: canonical SHA-256 over sorted-keys JSON excluding `snapshot_sha256`.

---

## 5. Verification Ladder & Known Venue Risks (Flagged Once per Operating Stance)

- **Verification ladder:**
  1. Pure Lane A offline mathematical & adversarial property suite (`tests/test_collateral_stacking_engine.py`), AST live-reachability (`tests/test_live_reachability.py`), `apex.security_audit` (`7/7 PASS`), and `scripts/check_lane_guard.py` (`PASS_LANE_A`).
  2. Shadow telemetry wiring into Control Center `v21.12.0` once live public rate/funding feeds (`R1`, Binance/Bybit/OKX archives on Tokyo VPS) run a 14-day soak.
  3. Any real collateral movement, borrowing, or live margin reallocation requires explicit owner approval (`Hard Line #2` & `#3`) and dedicated Lane B PR review.
- **Venue & operational risks (flagged once):**
  - **DeFi smart-contract & utilization freezes:** Aave V3, Morpho Blue, Kamino, and HyperLend can spike past kink utilization during market crashes, temporarily restricting withdrawals; mitigated by the `0.95` hard utilization crunch cutoff, `2.0x` liquidity coverage cap, and `20%` instant-liquidity floor.
  - **Synthetic / LST depeg & unbonding queues:** `SUSDE_STAKED` (7-day unbonding) and `WSTETH`/`JITOSOL` carry basis/depeg and slashing risk; mitigated by strict 1x delta hedging, `5-sigma` depeg liquidation buffer enforcement, and per-instrument concentration caps (`<= 15%` / `<= 10%`).
  - **Deribit offshore counterparty risk & CEX interval switches:** Deribit is non-OCC-cleared (capped at `<= 20%`); Binance/Bybit/OKX base-tier fee schedules remain unverified until live fills and can shorten funding intervals dynamically at cap.
  - **Drift Protocol:** Permanently excluded and hard-blocked at the validation boundary.
