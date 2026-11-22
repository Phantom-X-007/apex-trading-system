# APEX Institutional Flashloan & Atomic-Route Adversarial Pre-Flight Security & Economic Verifier — Formal Specification

**Creative Idea #10 — Institutional DeFi Pre-Flight Firewall**
**Status:** Pending Specification (`docs/pending/` — offline simulation & verification only; does **not** edit `docs/HL_EDGE.md`, `apex/trials.py`, or any live execution path)
**Implementation:** `apex/strategies/flashloan_safety_verifier.py` (`mode="DRY_RUN_VERIFIER_ONLY"`, pure Python stdlib + `numpy`, zero network/signing/key/disk I/O)
**Verification Suite:** `tests/test_flashloan_safety_verifier.py`
**Governance Compliance:** `docs/GROUND_TRUTH.md` §0, §2, §4, §5, §6

---

## 1. Purpose, Scope & Absolute Safety Boundary

Atomic DeFi routes (flashloan arbitrage, OEV/lending liquidations, atomic debt refinancing, leveraged carry loops, and intent-solver settlements) fail catastrophically when a single unverified assumption breaks on-chain: a loose `min_out` invites atomic sandwich extraction; routing via a public mempool invites front-running and revert-gas burn; a fee-on-transfer, rebasing, ERC-777, mutable-proxy, or unwhitelisted Uniswap V4 hook breaks invariant accounting or opens reentrancy; a gas/L1-blob fee spike turns thin arbitrage negative; a stale or flash-manipulated oracle turns a liquidation into a toxic bad-debt trap; or an over-levered loop collapses below `HF < 1.0` during a correlated `-30%` crash and `+300%` borrow-rate surge.

This specification defines a strictly **offline, deterministic, fail-closed, 8-gate adversarial pre-flight verifier** that every proposed atomic flashloan/liquidation/refi/solver bundle must pass (`APPROVED_FOR_PRIVATE_SIM`) before it is ever permitted to enter private EVM/SVM fork simulation — let alone approach any future signer.

### Hard Architectural Invariants (`docs/GROUND_TRUTH.md` §0 & §6)

1. **`DRY_RUN_VERIFIER_ONLY` Mode Lock:** Every `PreFlightVerdict` carries immutable `mode = "DRY_RUN_VERIFIER_ONLY"`. The verifier contains **zero** signing logic, **zero** private key/seed/credential material, **zero** RPC/network clients, **zero** filesystem I/O, and **zero** live-order dispatch paths.
2. **Bit-for-Bit Determinism & Causal Clocks:** Pure functions only. No wall-clock calls (`time.time()`, `datetime.now()`), no RNG, no global mutable state. All evaluation clocks (`as_of_ms`) and oracle timestamps (`oracle_updated_at_ms`) are explicit integer UTC epoch milliseconds; any future timestamp (`oracle_updated_at_ms > as_of_ms`) is rejected as a causal lookahead violation.
3. **Fail-Closed Discipline:** Missing pool reserves on CPMM/CLMM hops, missing token security profiles, missing required oracle snapshots on liquidation/mint-redeem/refi/loop routes, unknown execution channels, deprecated lenders, or missing leverage specifications on leveraged routes all trigger hard `BLOCKED_UNSAFE` verdicts — never silent pass-throughs.
4. **Strict JSON Finiteness:** Every numeric output inside `PreFlightGateResult` and `PreFlightVerdict` is verified finite (`math.isfinite`) so `json.dumps(verdict.to_dict(), allow_nan=False)` succeeds unconditionally.

---

## 2. Units, Sign Conventions & Data Model

| Quantity | Convention / Units |
|---|---|
| Prices & Notionals | Positive finite `float` in USD quote units (`token_in_price_usd`, `borrow_amount_usd`, etc.) |
| Swap Reserves & Amounts | Positive finite `float` in native token units (`amount_in`, `reserve_in`, `reserve_out`, `min_amount_out`) |
| Fees, Slippage, Divergences | Basis points (`1 bp = 1e-4`, `BP_DIVISOR = 10_000.0`); swap fee multiplier $\gamma = 1 - f = 1 - \text{fee\_bp}/10{,}000 \in (0, 1]$ |
| Timestamps & Ages | Integer UTC epoch milliseconds (`as_of_ms`, `oracle_updated_at_ms`, `heartbeat_ms`) |
| Interest Rates (APR) | Annualized decimal fractions (`0.05` = 5% APR); `+300%` spike multiplies base rate by `(1 + 3.0) = 4.0` |
| Health Factor ($HF$) | Dimensionless ratio $HF = \frac{\text{Collateral} \times LT}{\text{Debt}}$; $HF < 1.0$ denotes on-chain liquidation insolvency |
| Loss Signs | Losses in `worst_case_loss_table` are reported as non-negative USD magnitudes (`worst_case_loss_usd >= 0.0`); profits use signed `net_profit_usd` |

### Core Immutable Dataclasses

- `TokenSecurityProfile`: Token static/on-chain risk flags (`is_fee_on_transfer`, `transfer_tax_bp`, `is_rebasing`, `has_erc777_callbacks`, `is_unverified_contract`, `is_mutable_proxy`, `proxy_whitelisted`, `is_paused_or_blacklisted`, `has_weird_return_value`).
- `RouteHop`: One AMM/RFQ hop (`pool_type` in `{"cpmm", "clmm", "stableswap", "rfq"}`, reserves or `clmm_liquidity`, `amount_in`, `expected_amount_out`, `min_amount_out`, `fee_bp`, token USD prices, Uniswap V4 `hook_address` / `hook_whitelisted`, pool verification/proxy flags).
- `OracleSnapshot`: Price feed observation (`provider`, `oracle_price_usd`, `spot_price_usd`, `twap_price_usd`, `oracle_updated_at_ms`, `as_of_ms`, `heartbeat_ms`, `twap_window_s`, `confidence_interval_bp`, `round_complete`).
- `LeverageLoopSpec`: Post-tx debt/collateral state for `refi` and `leverage_loop` routes (`post_tx_collateral_usd`, `post_tx_debt_usd`, `liquidation_threshold`, `base_borrow_apr`, `base_supply_apr`, `stress_horizon_days`, `debt_shock_beta`).
- `CircuitBreakerState`: Rolling execution telemetry (`rolling_attempts`, `rolling_reverts`, `rolling_revert_burn_usd`, `rolling_gross_profit_usd`, `daily_realized_loss_usd`, `consecutive_reverts`, `halt_flag_active`).
- `FlashloanBundleSpec`: Complete atomic route specification fed into all 8 gates.
- `PreFlightGateResult`: Per-gate status (`PASS` | `WARN` | `BLOCK`), canonical `blocker_codes`, `warning_codes`, human summary, and finite JSON-safe `metrics`.
- `PreFlightVerdict`: Aggregate decision (`APPROVED_FOR_PRIVATE_SIM` | `WARN_REVIEW` | `BLOCKED_UNSAFE`), `mode="DRY_RUN_VERIFIER_ONLY"`, all 8 gate results, flattened blocker/warning codes, full `worst_case_loss_table`, and plain-English `executive_diagnosis`.

---

## 3. Formal Mathematical Specification of the 8 Hard Pre-Flight Safety Gates

### Gate 1 — Sandwich & `min_out` Slippage Tightness Gate

#### 3.1.1 Exact Constant-Product (CPMM) / Local-CLMM Sandwich Extraction Solver

Consider a constant-product pool with input reserve $x > 0$, output reserve $y > 0$, swap fee rate $f = \text{fee\_bp}/10{,}000 \in [0, 1)$, and multiplier $\gamma = 1 - f \in (0, 1]$. For a concentrated-liquidity (`clmm`) hop with active-range liquidity $L > 0$ when explicit virtual reserves are omitted, local virtual reserves are derived by:
$$x_{\text{virt}} = L \sqrt{\frac{P_{\text{out}}}{P_{\text{in}}}}, \qquad y_{\text{virt}} = L \sqrt{\frac{P_{\text{in}}}{P_{\text{out}}}}, \qquad x_{\text{virt}} y_{\text{virt}} = L^2, \quad \frac{y_{\text{virt}}}{x_{\text{virt}}} = \frac{P_{\text{in}}}{P_{\text{out}}}.$$

A victim submits swap input $\Delta x_v > 0$ with minimum output floor $y_{\min} \ge 0$. Without an attacker, exact victim output is:
$$y_v^{(0)} = \frac{\gamma \, y \, \Delta x_v}{x + \gamma \, \Delta x_v}.$$
The hop's slippage tolerance in basis points is:
$$\text{slippage\_tolerance\_bp} = 10{,}000 \cdot \max\!\left(0,\; 1 - \frac{y_{\min}}{y_{\text{ref}}}\right),$$
where $y_{\text{ref}} = y_v^{(0)}$ on CPMM/CLMM hops with reserves and $y_{\text{ref}} = \text{expected\_amount\_out}$ otherwise. If $y_{\min} > y_{\text{ref}}(1 + 10^{-9})$, the swap cannot execute even without interference and is **hard-blocked** (`MIN_OUT_EXCEEDS_POOL_QUOTE`).

Now consider an adversarial 3-tx atomic sandwich `(front-run u, victim dx_v, back-run)` with attacker front-run size $u = \Delta x_a \ge 0$ in input-token units:

1. **Front-run:** Attacker swaps $u$ into $(x, y)$ and receives $\Delta y_a(u) = \frac{\gamma y u}{x + \gamma u}$. Post-front-run reserves are $x_1 = x + u$ and $y_1 = \frac{x y}{x + \gamma u}$.
2. **Victim execution:** Victim receives
   $$y_v(u) = \frac{\gamma \, y_1 \, \Delta x_v}{x_1 + \gamma \, \Delta x_v} = \frac{\gamma \, x \, y \, \Delta x_v}{(x + \gamma u)(x + u + \gamma \Delta x_v)}.$$
   Since $y_v(u)$ is strictly decreasing in $u \ge 0$, the non-revert constraint $y_v(u) \ge y_{\min}$ holds if and only if $u \le u_{\text{slip}}$:
   - If $y_{\min} \ge y_v^{(0)}$: $u_{\text{slip}} = 0$.
   - If $0 < y_{\min} < y_v^{(0)}$: $u_{\text{slip}}$ is the unique positive root of $a u^2 + b u - c = 0$, computed in cancellation-free Citardauq form:
     $$a = \gamma, \quad b = x(1 + \gamma) + \gamma^2 \Delta x_v, \quad c = x(x + \gamma \Delta x_v)\!\left(\frac{y_v^{(0)}}{y_{\min}} - 1\right), \quad u_{\text{slip}} = \frac{2c}{b + \sqrt{b^2 + 4ac}}.$$
   - If $y_{\min} = 0$: unbounded by slippage ($u_{\text{slip}} = +\infty$), capped by attacker capital $C_a = \text{max\_attacker\_capital\_usd} / P_{\text{in}}$.
   Let the feasible upper bound be $u_{\max} = \min(u_{\text{slip}}, C_a)$.
3. **Back-run:** Post-victim reserves are $x_2 = x + u + \Delta x_v$, $y_2 = y_1 - y_v(u)$. Attacker sells $\Delta y_a(u)$ back for $\Delta x_{\text{back}}(u) = \frac{\gamma x_2 \Delta y_a(u)}{y_2 + \gamma \Delta y_a(u)}$. Algebraic elimination of $y$ yields the exact closed-form rational profit function:
   $$\Pi_a^{\text{gross}}(u) = \Delta x_{\text{back}}(u) - u = \frac{u (A u + B)}{C_2 u^2 + C_1 u + C_0},$$
   where:
   $$A = \gamma^2 (x + \Delta x_v) - x, \quad B = \gamma^2 (x + \Delta x_v)(x + \gamma \Delta x_v) - x^2,$$
   $$C_2 = \gamma^2, \quad C_1 = x(1 + \gamma^2) + \gamma^3 \Delta x_v, \quad C_0 = x^2.$$
4. **Exact Global Maximizer on $[0, u_{\max}]$:**
   - Because $B \le 0 \implies A < 0 \implies \Pi_a^{\text{gross}}(u) < 0\;\forall u > 0$, a profitable gross sandwich exists if and only if $u_{\max} > 0$ **and** $B > 0$ (equivalently $\gamma^2 (1 + \Delta x_v/x)(1 + \gamma \Delta x_v/x) > 1$).
   - When $B > 0$, the numerator of $\frac{d\Pi_a^{\text{gross}}}{du}$ reduces identically (the $u^3$ terms cancel) to the exact quadratic:
     $$q_2 u^2 + q_1 u + q_0 = 0, \quad q_2 = -x(1-\gamma)\bigl((1+\gamma)x - \gamma^2 \Delta x_v\bigr), \quad q_1 = 2 A x^2, \quad q_0 = B x^2 > 0.$$
   - If $q_2 \ge 0$, $\Pi_a'(u) > 0$ for all $u \ge 0$, so $u^* = u_{\max}$.
   - If $q_2 < 0$, $\Pi_a^{\text{gross}}$ is strictly unimodal on $[0, \infty)$ with unique positive peak
     $$u_{\text{crit}} = \begin{cases} \dfrac{q_1 + \sqrt{q_1^2 - 4 q_2 q_0}}{2(-q_2)} & q_1 \ge 0, \\[6pt] \dfrac{2 q_0}{-q_1 + \sqrt{q_1^2 - 4 q_2 q_0}} & q_1 < 0, \end{cases}$$
     yielding the exact constrained global maximizer $u^* = \min(u_{\text{crit}}, u_{\max})$.
   - Exact extractable sandwich profit in USD is:
     $$\Pi_a^{\text{USD}} = \max\!\Bigl(0,\; \Pi_a^{\text{gross}}(u^*) \cdot P_{\text{in}} - G_{\text{attacker}}\Bigr),$$
     with conservative default $G_{\text{attacker}} = 0.0$ (zero-cost builder/co-located searcher worst case).

#### 3.1.2 Gate 1 Pass / Block Rules

- **HARD BLOCK** if any CPMM/CLMM hop lacks reserves/liquidity (`MISSING_POOL_RESERVES_FOR_SANDWICH_PROOF`).
- **HARD BLOCK** if any hop has $y_{\min} > y_{\text{ref}}(1 + 10^{-9})$ (`MIN_OUT_EXCEEDS_POOL_QUOTE`).
- **HARD BLOCK** if total `sandwich_extractable_usd > policy.max_sandwich_extractable_usd` (default `0.0`, i.e., **strict zero tolerance** for extractable sandwich profit: `SANDWICH_PROFITABLE`).
- **HARD BLOCK** if any hop's `slippage_tolerance_bp > policy.max_atomic_slippage_bp` (default `5.0 bp`: `SLIPPAGE_EXCEEDS_ATOMIC_ENVELOPE`).

---

### Gate 2 — Execution-Channel & Mempool-Protection Gate

- **Allowed private channels:** `private_bundle`, `flashbots_bundle`, `mev_share`, `jito_bundle`, `hyperevm_private_relay`, `buildernet_private`, `oev_auction`.
- **Forbidden public channels:** `public_mempool`, `public_rpc` (and any unrecognized channel).
- **HARD BLOCK** if `execution_channel` is public (`PUBLIC_MEMPOOL_FORBIDDEN`) or unrecognized (`UNKNOWN_EXECUTION_CHANNEL`).
- **HARD BLOCK** if `revert_protection` is `False` (`REVERT_PROTECTION_REQUIRED`) — atomic bundles must drop cleanly off-chain on revert with `$0` gas burn.
- **WARN** if `bundle_deadline_blocks > policy.max_bundle_deadline_blocks` (default `3` blocks: `EXCESSIVE_BUNDLE_TTL_BLOCKS`), flagging stale multi-block inclusion risk.

---

### Gate 3 — Token & Callback Reentrancy Surface Gate

Inspects three attack surfaces and fails closed on every untrusted surface:

1. **Flashloan Lender & Callback Lock:**
   - Default whitelisted active lenders (aligned with `apex/strategies/flashloan_arb.py`): `balancer_v3`, `balancer_v2`, `morpho_blue`, `uniswap_v4`, `aave_v3`, `solana_marginfi`, `solana_kamino`.
   - Explicitly blocked deprecated lenders: `dydx_solo_legacy` (`DEPRECATED_FLASHLOAN_LENDER`).
   - **HARD BLOCK** if lender is unwhitelisted (`UNWHITELISTED_FLASHLOAN_LENDER`) or executor callback lacks reentrancy/caller authentication lock (`MISSING_CALLBACK_REENTRANCY_GUARD`).
2. **Token Profiles:**
   - Every token referenced by `borrow_token` or any hop's `token_in`/`token_out` must appear in `spec.tokens` (else **HARD BLOCK** `UNPROFILED_TOKEN_IN_ROUTE`).
   - **HARD BLOCK** on `is_fee_on_transfer` or `transfer_tax_bp > 0` (`FEE_ON_TRANSFER_TOKEN`), `is_rebasing` (`REBASING_TOKEN`), `has_erc777_callbacks` (`ERC777_CALLBACK_REENTRANCY_RISK`), `is_unverified_contract` (`UNVERIFIED_TOKEN_CONTRACT`), `is_mutable_proxy and not proxy_whitelisted` (`UNTRUSTED_MUTABLE_PROXY_TOKEN`), or `is_paused_or_blacklisted` (`PAUSED_OR_BLACKLISTED_TOKEN`).
   - **WARN** on `has_weird_return_value` (`NON_STANDARD_ERC20_RETURN_VALUE`, requiring SafeERC20 wrapper verification).
3. **Pool & Uniswap V4 Hook Surfaces:**
   - **HARD BLOCK** on any hop carrying a non-empty `hook_address` that is neither `hop.hook_whitelisted` nor in `policy.whitelisted_hooks` (`UNWHITELISTED_UNIV4_HOOK`).
   - **HARD BLOCK** on `not hop.pool_contract_verified` (`UNVERIFIED_POOL_CONTRACT`) or `hop.pool_is_mutable_proxy and not hop.pool_proxy_whitelisted` (`UNTRUSTED_MUTABLE_PROXY_POOL`).

---

### Gate 4 — Atomic Post-Repayment Net Profit Conservation Gate

Let:
- Flashloan fee: $F_{\text{fl}} = Q \cdot (\text{flashloan\_fee\_bp} / 10{,}000)$, repayment $R = Q + F_{\text{fl}}$.
- Itemized DEX fees across hops: $F_{\text{dex}} = \sum_i (\text{amount\_in}_i \cdot P_{\text{in},i}) \cdot (\text{fee\_bp}_i / 10{,}000)$.
- End-of-route proceeds $V_{\text{end}}$ (post-DEX-swap output in USD, before flashloan repayment, tip, and gas). When hops form a closed `borrow_token -> ... -> borrow_token` cycle, $V_{\text{end}}$ is cross-checked against exact simulated hop outputs; if `expected_end_notional_usd` is omitted, the simulated cycle output is used directly; if `expected_end_notional_usd` exceeds exact simulated cycle output on a pure `arb` route, the verifier fails closed (`PROCEEDS_EXCEED_HOP_SIMULATION`).
- Baseline gas + L1 blob fee: $G_1 = G_{\text{base}} + G_{\text{blob}}$.
- Worst-case gas allowance: $G_{\text{worst}} = \text{worst\_case\_gas\_usd}$ if provided, else $\max(G_1,\; m_{\text{wc}} \cdot G_1)$ (default $m_{\text{wc}} = 2.0$).
- Pre-tip surplus after repayment and protocol fees:
  $$S_{\text{raw}} = V_{\text{end}} - R - F_{\text{proto}}.$$
- Builder tip:
  $$T = \begin{cases} \text{builder\_tip\_usd} & \text{if fixed tip supplied}, \\ \tau \cdot \max(0,\; S_{\text{raw}} - G_1) & \text{otherwise } (\tau \in [0, 1)). \end{cases}$$
- Executor on-chain profit-token balance change:
  $$B_{\text{post}} - B_{\text{pre}} = S_{\text{raw}} - T.$$
- **Hard Conservation Invariant:**
  $$V_{\text{end}} \ge R \quad \text{AND} \quad (B_{\text{post}} - B_{\text{pre}}) \ge \text{min\_net\_profit\_usd} + G_{\text{worst}},$$
  and for profit-seeking routes (`arb`, `liquidation`, `solver`) with `min_net_profit_usd == 0.0`, strictly $(B_{\text{post}} - B_{\text{pre}}) > G_{\text{worst}}$ (`NEGATIVE_OR_ZERO_NET_PROFIT`).
- **HARD BLOCK** on repayment shortfall (`FLASHLOAN_REPAYMENT_INSOLVENT`), balance conservation breach (`NET_PROFIT_CONSERVATION_FAILED`), or inflated proceeds (`PROCEEDS_EXCEED_HOP_SIMULATION`).

---

### Gate 5 — Gas & L1 Blob-Fee Surge Stress Gate (`2x`, `5x`, `10x`)

Evaluates atomic P&L at stress multipliers $m \in \{2.0, 5.0, 10.0\}$:
$$G(m) = m \cdot (G_{\text{base}} + G_{\text{blob}}),$$
$$T(m) = \begin{cases} \text{builder\_tip\_usd} & \text{fixed tip}, \\ \tau \cdot \max(0,\; S_{\text{raw}} - G(m)) & \text{fractional share}, \end{cases} \qquad \Pi_{\text{net}}(m) = S_{\text{raw}} - G(m) - T(m).$$

- **Required profitable tiers (`2x` and `5x`, configurable via `policy.required_positive_gas_mult = 5.0`):**
  - If $\Pi_{\text{net}}(2\times) \le 0$ or $\Pi_{\text{net}}(5\times) \le 0$: **HARD BLOCK** (`GAS_SURGE_2X_NEGATIVE` / `GAS_SURGE_5X_NEGATIVE`).
- **Extreme tail tier (`10x`):**
  - If $\Pi_{\text{net}}(10\times) > 0$: **PASS** across all stress tiers.
  - If $\Pi_{\text{net}}(10\times) \le 0$:
    - If `execution_channel` is private **and** `revert_protection=True` **and** `onchain_profit_check=True` (so the bundle safely reverts off-chain at `$0` principal loss and `$0` gas loss): **`WARN`** (`GAS_SURGE_10X_SAFE_REVERT_ONLY`).
    - Otherwise: **HARD BLOCK** (`GAS_SURGE_10X_UNPROTECTED_LOSS`), recording exact worst-case gas burn.

---

### Gate 6 — Oracle Freshness & TWAP-vs-Spot Manipulation Guard

Mandatory (`MISSING_REQUIRED_ORACLE_SNAPSHOT` if empty) for `liquidation`, `mint_redeem`, `refi`, and `leverage_loop` routes; also validates every supplied `OracleSnapshot` on any other route. For each oracle snapshot:

1. **Causal freshness:** $\text{age\_ms} = t_{\text{as\_of}} - t_{\text{updated}}$.
   - $\text{age\_ms} < 0 \implies$ **HARD BLOCK** (`ORACLE_FUTURE_TIMESTAMP`, causal lookahead violation).
   - $\text{age\_ms} > \text{heartbeat\_ms} \implies$ **HARD BLOCK** (`ORACLE_STALE_HEARTBEAT_EXCEEDED`).
2. **Round integrity & Pyth/RedStone confidence:**
   - `not round_complete` $\implies$ **HARD BLOCK** (`ORACLE_ROUND_INCOMPLETE`).
   - `confidence_interval_bp > policy.max_oracle_confidence_bp` (default `100.0 bp`) $\implies$ **HARD BLOCK** (`ORACLE_CONFIDENCE_TOO_WIDE`).
   - `twap_window_s < policy.min_twap_window_s` (default `300 s`) $\implies$ **HARD BLOCK** (`TWAP_WINDOW_TOO_SHORT_MANIPULABLE`).
3. **Spot-vs-TWAP & Oracle Manipulation Bounds:**
   $$d_{\text{spot,twap}} = 10{,}000 \cdot \frac{|P_{\text{spot}} - P_{\text{twap}}|}{P_{\text{twap}}}, \quad d_{\text{oracle,twap}} = 10{,}000 \cdot \frac{|P_{\text{oracle}} - P_{\text{twap}}|}{P_{\text{twap}}}, \quad d_{\text{oracle,spot}} = 10{,}000 \cdot \frac{|P_{\text{oracle}} - P_{\text{spot}}|}{P_{\text{spot}}}.$$
   - $d_{\text{spot,twap}} > 300.0\text{ bp} \implies$ **HARD BLOCK** (`SPOT_TWAP_MANIPULATION_DIVERGENCE`).
   - $d_{\text{oracle,twap}} > 300.0\text{ bp} \implies$ **HARD BLOCK** (`ORACLE_TWAP_DIVERGENCE`).
   - $d_{\text{oracle,spot}} > 300.0\text{ bp} \implies$ **HARD BLOCK** (`ORACLE_SPOT_DIVERGENCE`).

---

### Gate 7 — Leveraged Loop Liquidation-Cascade Stress Gate

Mandatory for `refi` and `leverage_loop` routes (fails closed with `MISSING_LEVERAGE_POSITION_SPEC` if omitted); non-leveraged stateless routes pass with `applicable=False`.

Given post-transaction collateral $C_0 > 0$, debt $D_0 > 0$, liquidation threshold $LT \in (0, 1)$, base borrow rate $r_{\text{base}} \ge 0$, stress unwind horizon $T_{\text{days}} > 0$ (default `7.0` days), and bounded debt co-movement factor $\beta_d \in [0, 0.80]$ (default `0.0` for USD/uncorrelated debt; capped at `0.80` for correlated LST/e-Mode loops so depeg risk is never assumed away):

Under simultaneous **$-30\%$ collateral shock** ($s_c = 0.30$) and **$+300\%$ borrow-rate spike** ($k_r = 3.0 \implies r_{\text{stress}} = 4 \cdot r_{\text{base}}$):
$$C_{\text{stress}} = C_0 (1 - s_c), \qquad D_{\text{stress}} = D_0 (1 - \beta_d s_c) \!\left(1 + r_{\text{stress}} \cdot \frac{T_{\text{days}}}{365}\right),$$
$$HF_{\text{base}} = \frac{C_0 \cdot LT}{D_0}, \qquad HF_{\text{stress}} = \frac{C_{\text{stress}} \cdot LT}{D_{\text{stress}}}, \qquad E_{\text{stress}} = C_{\text{stress}} - D_{\text{stress}}.$$

- **HARD BLOCK** if $C_0 \le D_0$ or $E_{\text{stress}} \le 0$ (`STRESS_NEGATIVE_EQUITY_INSOLVENCY`).
- **HARD BLOCK** if $HF_{\text{base}} < \text{min\_stress\_hf}$ (`BASE_HEALTH_FACTOR_TOO_LOW`).
- **HARD BLOCK** if $HF_{\text{stress}} < 1.0$ (`STRESS_LIQUIDATION_CASCADE_HF_BELOW_1`).
- **HARD BLOCK** if $1.0 \le HF_{\text{stress}} < \text{min\_stress\_hf}$ (default `1.20`: `STRESS_HEALTH_FACTOR_BELOW_MIN`).

*Quantitative sanity check:* Even in a correlated LST e-Mode loop ($\beta_d = 0.60$, $LT = 0.93$, $r_{\text{base}} = 5\%$, $T = 7\text{ d}$), an **8x** carry loop ($C_0=800\text{k}, D_0=700\text{k}$) drops to $HF_{\text{stress}} = 0.904 < 1.0$ (**BLOCKED**), whereas a **2.5x** loop ($C_0=250\text{k}, D_0=150\text{k}$) retains $HF_{\text{stress}} = 1.318 \ge 1.20$ (**PASSES**). For uncorrelated volatile collateral vs. USD debt ($\beta_d = 0.0$, $LT = 0.85$), max safe leverage clearing $HF_{\text{stress}} \ge 1.20$ after a $-30\%$ crash is $\approx 1.98\times$ (an unhedged 2.5x loop has post-crash LTV $85.7\% > LT$ and is properly blocked).

---

### Gate 8 — Global Tx Capital-at-Risk & Revert-Burn Circuit-Breaker Gate

Aligned with APEX's mainnet pilot risk boundaries (`docs/GROUND_TRUTH.md` §4: $5,000 hard cap, 3% = $150 daily loss stop, sticky HALT kill switch):

1. **Global Kill Switch:** `circuit_state.halt_flag_active == True` $\implies$ **HARD BLOCK** (`GLOBAL_HALT_KILL_SWITCH_ACTIVE`).
2. **Single-Tx Exposure & Notional Caps:**
   $$\text{CapitalAtRisk}_{\text{tx}} = G_{\text{worst}} + L_{\text{reorg}} + \mathbf{1}_{\neg \text{revert\_protection}} \cdot G_{\text{rev}}.$$
   - **HARD BLOCK** if $\text{CapitalAtRisk}_{\text{tx}} > \text{max\_single\_tx\_risk\_usd}$ (default `$250.0`: `SINGLE_TX_CAPITAL_AT_RISK_EXCEEDED`).
   - **HARD BLOCK** if $Q > \text{max\_flashloan\_notional\_usd}$ (default `$5,000,000.0`: `FLASHLOAN_NOTIONAL_CAP_EXCEEDED`).
3. **Rolling Revert-Burn Circuit Breakers:**
   - Rolling revert rate $r_{\text{rev}} = N_{\text{rev}} / N_{\text{att}}$ (evaluated once $N_{\text{att}} \ge 5$): **HARD BLOCK** if $r_{\text{rev}} > 0.25$ (`ROLLING_REVERT_RATE_CIRCUIT_BREAKER`); **WARN** if $r_{\text{rev}} > 0.15$ (`ELEVATED_ROLLING_REVERT_RATE`).
   - Consecutive reverts $\ge 5$ $\implies$ **HARD BLOCK** (`CONSECUTIVE_REVERTS_CIRCUIT_BREAKER`).
   - Cumulative rolling revert gas burn $\ge \$150.0$ $\implies$ **HARD BLOCK** (`ROLLING_REVERT_BURN_USD_CAP_EXCEEDED`).
   - Daily realized loss $\ge \$150.0$ $\implies$ **HARD BLOCK** (`DAILY_LOSS_CIRCUIT_BREAKER`).
   - Revert burn-to-profit ratio $> 0.30$ (when both $> 0$) $\implies$ **HARD BLOCK** (`REVERT_BURN_RATIO_EXCEEDED`).

---

## 4. Verdict Aggregation & Staging Discipline

| Condition Across Gates 1–8 | Verdict | Action Permitted |
|---|---|---|
| Any gate returns `BLOCK` | `BLOCKED_UNSAFE` | Rejected unconditionally; never advance to fork simulation |
| Zero `BLOCK` gates, $\ge 1$ `WARN` gate | `WARN_REVIEW` | Manual quant/security review required before private simulation |
| All 8 gates return `PASS` | `APPROVED_FOR_PRIVATE_SIM` | Eligible for **offline** local fork simulation (e.g. Foundry / `revm`) only |

**Governance Notice (`docs/GROUND_TRUTH.md` §5):** `APPROVED_FOR_PRIVATE_SIM` authorizes **offline simulation only** — never live signing, testnet/mainnet broadcast, or capital deployment. Any future production integration requires pre-registered research evidence, owner approval, and separate OMS signing boundaries.
