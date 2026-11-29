# Architecture & Operational Spec: Universal Autonomous Pod & Composable Multi-Stack Runtime (Wave 32-A)

**Status:** PRE-REGISTERED ARCHITECTURE & RUNTIME SPEC (Wave 32-A, **Pure Lane A**). **NOT** merged into `docs/HL_EDGE.md`; `apex/trials.py` (`REGISTRY_TRIALS = 320`) is untouched. Zero live order capability (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, zero `apex.live.*` imports).

- **Implementation:** [`apex/composable_pod_stack_runtime.py`](../../apex/composable_pod_stack_runtime.py)
- **Verification suite:** [`tests/test_wave32a_composable_pod_stack_runtime.py`](../../tests/test_wave32a_composable_pod_stack_runtime.py)
- **Output schema:** `apex.composable_pod_stack.v1` (Control Center `v21.12.0` ready, viewer-safe, canonical SHA-256 sealed)

---

## 1. Mission & Composable Execution Paradigm

APEX spans 10 Master Strategy desks (`docs/APEX_MASTER_STRATEGY.md` §9), 11 standalone VPS MEV/arb bots, research strategies, cross-exchange gap sleeves, and paper runners. Previously, strategies had to choose statically between siloed execution (paying full external fees/spreads and full isolated margin on every opposing trade) or monolithic stacking (blurring individual pod risk envelopes and attribution).

Wave 32-A introduces a **Universal Autonomous Pod & Composable Multi-Stack Runtime** so **every** strategy, engine, desk, bot, mesh, or stack can run in either mode — or **simultaneously side-by-side in Mixed Mode** — without changing strategy code:

| Mode | Self-Management (`PodSelfManager`) | Per-Pod Attribution Ledger | Center Book Internal Crossing | Shared Cross-Desk Veto Bus & Collateral Recycling | External Order Scope |
|---|---|---|---|---|---|
| **`STANDALONE`** | Active (own DD/daily-loss/leverage/stale guard) | Isolated | **None** (`internal_crossed_usd = 0`) | Intrinsic protocol guards only (opt-in bus) | `STANDALONE_ISOLATED` gross tickets per pod |
| **`STACKED_FEDERATED`** | Active (identical autonomous governor) | Preserved cleanly + crossing savings attribution | **Active** at verifiable `mid_price_usd` (`0 bp` external fee/spread) | **Active** (O4, R2 box stress, C04/C11, Drift, Kamino 0-bp, collateral recycling, factor neutralization) | `STACKED_FEDERATED_NET_RESIDUAL` grouped by optimal venue |
| **`SHADOW_OBSERVE`** | Active (telemetry + attribution only) | Preserved | None | Intrinsic protocol guards; `reduce_only` exits permitted | Zero risk additions (`reduce_only` exits only) |
| **`PAUSED`** | Active | Preserved | None | Intrinsic protocol guards; `reduce_only` exits permitted | Zero risk additions (`reduce_only` exits only) |

---

## 2. Constitutional & Numeric Invariants

1. **Exact `decimal.Decimal` arithmetic (50-digit context):** All capital allocations, notional desires, current/post positions, drawdowns, daily loss percentages, internal cross fills, external residuals, fee/spread costs, savings, collateral recycling, leverage ratios, and diversification multipliers use exact `decimal.Decimal` with `InvalidOperation`, `DivisionByZero`, and `Overflow` traps enabled. Raw Python `float`, `bool`, `None`, `NaN`, `sNaN`, `Inf`, negative capital/prices, future timestamps, and missing mid prices fail closed (`PodStackValidationError`).
2. **Unconditional `reduce_only` / `HALT` / `FLATTEN` immunity:** Risk reductions (moving position strictly closer to `0` on the same side without crossing zero, or full `FLATTEN` to `0`) are **NEVER** blocked — even when a pod is in `SELF_STOPPED_DD`, `THROTTLED`, `REDUCE_ONLY_EXIT`, `PAUSED`, `SHADOW_OBSERVE`, experiencing stale telemetry, capped by leverage, or hit by a veto bus event (O4, R2 stress, Drift, Kamino 0-bp).
3. **Constitutional protocol refusals (fail closed across ALL modes):**
   - **Drift hard-block (`DRIFT_PROTOCOL_HARD_BLOCKED`):** Any venue or flash lender referencing Drift (`drift`, `drift_v2`, program ID `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`, `$285M` exploit exclusion) has all risk-adding activity refused.
   - **Kamino 0-bp flash-fee refusal (`KAMINO_ZERO_FLASH_FEE_UNVERIFIED` / `KAMINO_FLASH_LOAN_DISABLED`):** Kamino (`kamino` / `klend` / main market `7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF`) is NEVER accepted at `0 bp` (nor when `flash_loan_fee_sf == u64::MAX`). Explicit `0 bp` flash loans are reserved exclusively for verified `0 bp` lenders (`marginfi_v2`, `solana_marginfi_v2_0bp`, `morpho`, `morpho_blue`, `balancer_v3`, `dydx`, `uniswap_v4_flash`).
   - **MT5 Live Guard (`LIVE_MT5_FORBIDDEN`):** MT5 is strictly `DEMO`-only; live/real MT5 execution is refused.
   - **European Box-Option Guard (`AMERICAN_OPTION_ASSIGNMENT_RISK`):** Non-European option exercise styles are refused for box financing.
4. **Pure Lane A & Zero-Trust Viewer Safety:** Zero `apex.live.*` imports, zero network I/O, zero wall-clock reads (explicit UTC `now_ms`), zero secret file access (`state/mainnet/*`, `run.ps1`, `.env*`, `token*`, `viewers.json`, `remote.json` excluded), zero host path leakage, EVM `0x` address masking, and constant-time SHA-256 verification (`hmac.compare_digest`).

---

## 3. Self-Managing Pod Contract (`AutonomousPodUnit` & `PodSelfManager`)

Each pod wraps any APEX strategy, desk, bot, mesh, or stack with:
- Identity & taxonomy: `pod_id`, `category` (`strategy` | `desk` | `bot` | `mesh` | `stack`), `desk_id`, `venues`
- Capital & latency envelope: `allocated_capital_usd`, `max_leverage` (or `zero_capital_atomic=True` with `atomic_notional_cap_usd` and `$0` principal collateral), `alpha_half_life_sec`
- Risk limits & telemetry: `max_drawdown_pct`, `daily_loss_limit_pct`, `telemetry_ts_ms`, `max_telemetry_age_ms`, `equity_usd`, `peak_equity_usd`, `daily_pnl_usd`, `sharpe_estimate`
- Positions & mode: `execution_mode`, `action_mode` (`NORMAL` | `REDUCE_ONLY` | `HALT` | `FLATTEN`), `current_positions`, `desired_positions`, `factor_exposures`

### State Machine (`PodSelfManager.evaluate_pod`)
1. **`REDUCE_ONLY_EXIT`**: Active whenever effective action mode (`max_severity(global_action_mode, pod.action_mode)`) is `FLATTEN` (forces target `0`), `HALT` / `REDUCE_ONLY` (clamps every symbol to `[0, current]` or `[current, 0]`), OR telemetry is stale (`now_ms - telemetry_ts_ms > max_telemetry_age_ms`) or future-dated (`telemetry_ts_ms > now_ms`).
2. **`SELF_STOPPED_DD`**: Active whenever `current_drawdown_pct >= max_drawdown_pct` OR `daily_loss_pct >= daily_loss_limit_pct`. Scales all risk additions to `0` while keeping risk reductions 100% unblocked.
3. **`THROTTLED`**: Active whenever drawdown or daily loss reaches `throttle_ratio` (default `50%`) of its hard limit. Scales risk additions by `throttle_scale` (default `0.50x`) while keeping purely risk-reducing moves at `1.00x`.
4. **`HEALTHY`**: Full `1.00x` approved risk scale subject to pod leverage cap (scaled via `ROUND_DOWN` on risk-adding legs only so `post_gross <= max_gross_notional_usd` strictly without ever blocking reduce-only exits).

---

## 4. Federated Crossing, Veto Bus, Collateral Recycling & Exact Conservation Laws

For all `STACKED_FEDERATED` pods after `PodSelfManager` + `CrossDeskVetoBus`:

### 4.1 Center Book Peer-to-Peer Crossing (Deterministic Alpha-Half-Life FIFO)
For each symbol $s$ with verifiable reference mid price $P^{\text{mid}}_s > 0$:
- Buy legs ($\Delta_{i,s} > 0$) and sell legs ($\Delta_{j,s} < 0$) are ordered deterministically by `(alpha_half_life_sec ASC, pod_id ASC)` so fastest-decaying alpha crosses first.
- Matched notional fills $V_{\text{fill}} = \min(b_{\text{rem}}, s_{\text{rem}})$ execute internally at $P^{\text{mid}}_s$ with **`0 bp` external fee and `0 bp` spread impact**.
- **Exact Conservation Laws (verified mechanically every cycle in 50-digit `Decimal`):**
  1. **Capital conservation:** $\sum_p C_p \le E_{\text{total}}$ and $\sum_p C_p + R_{\text{unallocated}} = E_{\text{total}}$.
  2. **Internal cross zero-sum:** $\sum_i \Delta^{\text{crossed}}_{i,s} = 0$ for every symbol $s$.
  3. **Per-pod exact signed conservation:** $\Delta^{\text{crossed}}_{i,s} + \Delta^{\text{external}}_{i,s} = \Delta_{i,s}$ and $|\Delta^{\text{crossed}}_{i,s}| + |\Delta^{\text{external}}_{i,s}| = |\Delta_{i,s}|$ for every pod $i$ and symbol $s$.
  4. **Symbol gross turnover & quantity conservation:**
     $$X^{\text{gross}}_s + |N_s| = G^{\text{gross}}_s, \qquad \frac{X^{\text{gross}}_s}{P^{\text{mid}}_s} + \frac{|N_s|}{P^{\text{mid}}_s} = \frac{G^{\text{gross}}_s}{P^{\text{mid}}_s}$$
     where $X^{\text{gross}}_s = 2 \min(G^{\text{buy}}_s, G^{\text{sell}}_s)$ and $N_s = \sum_i \Delta_{i,s}$.
  5. **Fee & spread cost conservation:**
     $$\text{crossing\_saved\_usd} + \text{routing\_saved\_usd} + \text{federated\_external\_cost\_usd} = \text{standalone\_estimated\_cost\_usd}.$$

### 4.2 Shared Cross-Desk Veto Bus (`CrossDeskVetoBus`)
- **O4 Manipulation Radar (`O4_APEX_SELF_DEFENCE_NO_HOLD`):** Blocks all risk-adding exposure on attacked symbols and forces `reduce_only` flatten to `0` on existing positions.
- **R2 Box-Spread Stress Gate:** `< 60 bp -> 1.00x`, `>= 60 bp -> 0.75x`, `>= 100 bp -> 0.50x` (auto-cuts new R3 box borrow), `>= 130 bp -> 0.25x` (Oct-2008 crisis cut). Stale/missing required stress fails closed at `0.50x`. Flip-through-zero trades preserve `100%` of the risk-reducing leg to `0` and scale only new opposite-side risk via `ROUND_DOWN`.
- **Couplings C04 & C11:** Blocks risk-adding weekend-fade entries against working HL TWAPs (`C04_TWAP_X_FADE_VETO`) or dense liquidation cascades (`C11_O2_CASCADE_VETO_X_FADE`).
- **Drift Hard-Block & Kamino 0-bp Refusal:** Enforced universally on every pod.

### 4.3 Portfolio Leverage, Collateral Recycling, Diversification & Factor Neutralization
- **Gross vs Net Leverage:** $L_{\text{gross}} = \frac{\sum_p \sum_s |w_{p,s}|}{C_{\text{fed}}}$, $L_{\text{net}} = \frac{\sum_s |\sum_p w_{p,s}|}{C_{\text{fed}}}$.
- **Crossing Efficiency Ratio:** $\eta_{\text{cross}} = \frac{X^{\text{gross}}}{G^{\text{gross}}} \in [0, 1]$.
- **Collateral Recycling:** Difference between standalone sum of per-pod venue initial margins and netted federated margin (`collateral_recycled_usd`, `collateral_recycling_ratio`).
- **Choueifaty-Coignard Diversification Multiplier:** $\text{DR} = \frac{\sum_i \|w_i\|_2}{\|\sum_i w_i\|_2} \ge 1$ (computed via 50-digit `Decimal.sqrt()`).
- **Orthogonal Factor Neutralization:** Aggregates pod factor exposures $F_k = \sum_p E^{\text{post}}_p \beta_{p,k}$ and emits exact proxy hedge tickets whenever $|F_k| > \text{cap}_k$.

---

## 5. Declarative Stack Presets (`STACK_PRESETS`)

1. **`SOLO_POD`**: Any single APEX pod in isolated `STANDALONE` mode (default: `carry_sameday`).
2. **`CARRY_FADE_CORE`**: `carry_sameday` + `bn_carry_atr4x_regime` (`BN_CARRY 4x ATR + Regime`) + `weekend_fade_unfiltered` + `r1_box_financing` (European SPX/Deribit box).
3. **`FULL_10_DESK_MASTER_FUND`**: All 10 APEX desks (`desk_01_trend` through `desk_10_flow_distress`) stacked with Center Book crossing, collateral recycling, and shared veto bus.
4. **`ZERO_CAP_MEV_ARB_STACK`**: `$0` principal-collateral atomic fleet (`sol_jito_bam_atomic`, `hyperevm_hypercore_arb`, `evm_multichain_liq_arb`, `sui_ptb_atomic_arb`, `clean_ofa_intent_solver`; Kamino priced at explicit reserve fee `>= 1 bp`, MarginFi V2 / Morpho / Balancer V3 / UniV4 at verified `0 bp`, Drift hard-excluded).
5. **`CROSS_EXCHANGE_GAP_STACK`**: Multi-venue structural gap pods spanning HL, Binance, Bybit, OKX, Deribit, Upbit, IBKR, and Polymarket.
6. **`CUSTOM_SELECT`**: Arbitrary user-selected pod subset + per-pod capital and execution-mode overrides (default demonstrates 3 `STACKED_FEDERATED` pods running in parallel with 2 `STANDALONE` pods).

---

## 6. Mixed-Mode Execution Proof, Estate Discovery & Causal Proof

- **Mixed-Mode Proof (`run_mixed_mode_execution_proof`):** Runs Pod A + Pod B (`STACKED_FEDERATED`) alongside Pod C (`STANDALONE`) and mechanically verifies capital conservation, exact quantity conservation, positive crossing fee savings, and bit-for-bit `isolation_digest_sha256` equality between Pod C in the joint run vs Pod C run alone.
- **Estate Discovery (`discover_apex_estate`):** Read-only check of the 10 desk modules, 11 standalone VPS bot directories, and `state/paper/*` summaries with graceful `OFFLINE_CATALOG_FALLBACK` on CI where `state/paper` is absent. Never inspects `state/mainnet/*` or secret files.
- **Causal Proof (`prove_causality_prefix_sha256`):** Proves bit-for-bit `prefix_sha256` invariance across all 5 future-suffix counterfactuals (`truncate`, `shuffle`, `reverse`, `negate`, `perturb`) at every timeline boundary.

---

## 7. Local Verification Gate (Pure Lane A)

```powershell
$env:PYTHONMALLOC="malloc"; $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"
python -X specialize=0 -m pytest --assert=plain -q --basetemp .pytest_tmp_w32a tests/test_wave32a_composable_pod_stack_runtime.py tests/test_live_reachability.py tests/test_lane_guard.py
python -X specialize=0 -m apex.security_audit --root .
python -X specialize=0 scripts/check_lane_guard.py --base origin/feat/agent-desk --head HEAD
```
