# APEX Smart Strategy Stack & Central-Book Netting Engine — Architecture & Mathematical Specification

**Status:** DRAFT architecture & mathematical specification only (`docs/pending/`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS`) is unchanged; zero live order paths, zero network calls, zero secrets, and zero disk writes by default.

- **Implementation:** [`apex/fund/strategy_stack_orchestrator.py`](../../apex/fund/strategy_stack_orchestrator.py) (pure Python stdlib + `numpy` only; zero network I/O; zero disk writes; JSON-safe outputs).
- **Verification suite:** [`tests/test_strategy_stack_orchestrator.py`](../../tests/test_strategy_stack_orchestrator.py) (offline deterministic unit, invariant, netting-math, kill-switch, and causality tests).
- **Ground-truth references:** `docs/GROUND_TRUTH.md` (§0, §1, §4, §5, §6), `apex/fund/paper_ideas.py`, `apex/fund/netted_pilot_twin.py`, `apex/live/oms_switches.py`, `apex/desk/venue_spine.py`, `apex/desk/intafaced_adapter.py`.

---

## 0. Purpose & System Constitution Alignment

Running multiple independent alpha and arbitrage strategies as isolated accounts causes three structural institutional drags:
1. **Self-crossing fee & slippage leakage:** Sleeve A buys `+$40,000 BTC` while Sleeve B simultaneously sells `-$30,000 BTC` on the same venue, paying external taker fees and crossing the bid-ask spread twice on `$60,000` of offsetting gross volume.
2. **Fragmented risk governance:** Per-sleeve caps cannot prevent aggregate single-coin concentration, aggregate net directional drift, cross-venue concentration breaches, or correlated drawdown cascades.
3. **Unsafe promotion paths:** Research simulators, forward paper shadows, testnet copies, and live-ready strategies must never share a mutable boolean or auto-arm live capital.

The **APEX Central-Book Smart Strategy Stack** solves all three while preserving every boundary in `docs/GROUND_TRUTH.md` §0.1:
- **Pure target orchestration (no signing, no I/O):** The orchestrator ingests causal sleeve target weights, applies regime-aware budgets, nets opposing flows centrally, enforces hard post-netting portfolio risk limits, and emits venue-agnostic `ExecutionTicket` records.
- **Execution separation:** Tickets are handed off downstream to `apex/desk/venue_spine.py` (`MultiVenueAdapter` / `SentJournal`), `UniversalCcxtAdapter`, or `IntafacedVenueAdapter` (`apex/desk/intafaced_adapter.py`). The orchestrator itself never holds keys, never signs payloads, and never sends orders.
- **Fail-closed live gate:** Every sleeve in the default catalog ships in `SIM_ONLY`, `PAPER_SHADOW`, or `LIVE_READY_PENDING_OWNER_SIGNOFF` — **zero** sleeves are `LIVE_AUTHORIZED` by default.

---

## 1. Multi-Sleeve Taxonomy (15 APEX Alpha & Arbitrage Engines)

All 15 APEX strategy sleeves register in `DEFAULT_APEX_STACK_CATALOG` with explicit lifecycle state, honest default status, capital budget multiplier, primary venue, rebalance clock, and regime multipliers:

| # | `sleeve_id` | Category | Default State | Default Budget | Primary Venue | Cadence | Reference Module / Spec |
|---:|---|---|---|---:|---|---|---|
| 1 | `core_carry` | `carry` | `LIVE_READY_PENDING_OWNER_SIGNOFF` | `0.30` | `hyperliquid` | `daily_utc` | `apex/fund/hl_shadow.py`, `apex/fund/netted_pilot_twin.py` |
| 2 | `xs_ml_momentum` | `momentum` | `PAPER_SHADOW` | `0.15` | `hyperliquid` | `daily_utc` | `apex/strategies/low_turnover_blend.py`, `apex/fund/ma_trend.py` |
| 3 | `intafaced_house_mm` | `market_making` | `PAPER_SHADOW` | `0.12` | `intafaced` | `continuous` | `apex/desk/intafaced_adapter.py` |
| 4 | `cross_venue_funding_arb` | `cross_venue_arb` | `PAPER_SHADOW` | `0.12` | `hyperliquid` | `hourly` | `apex/strategies/cross_venue_arb.py` |
| 5 | `flashloan_atomic_arb` | `atomic_mev` | `SIM_ONLY` | `0.04` | `ethereum` | `atomic_block` | `apex/strategies/flashloan_arb.py` |
| 6 | `hyperevm_hypercore_arb` | `cross_domain_arb` | `SIM_ONLY` | `0.06` | `hyperevm` | `atomic_block` | `apex/strategies/hyperevm_arb.py` |
| 7 | `solana_jito_arb` | `atomic_mev` | `SIM_ONLY` | `0.04` | `solana` | `atomic_block` | `docs/pending/FLASHLOAN_MEV_INTELLIGENCE_2026.md` |
| 8 | `liquidation_cascade` | `microstructure` | `SIM_ONLY` | `0.05` | `hyperliquid` | `event_driven` | Offline liquidation-exhaustion simulator |
| 9 | `vol_dispersion_rv` | `volatility_rv` | `PAPER_SHADOW` | `0.08` | `deribit` | `daily_utc` | `apex/strategies/vol_tail_overlay.py`, `apex/strategies/funding_dispersion_carry.py` |
| 10 | `microstructure_ofi_vpin` | `microstructure` | `PAPER_SHADOW` | `0.08` | `hyperliquid` | `hourly` | `apex/strategies/carry_maker_bounded.py`, `apex/strategies/twap_metaorder.py` |
| 11 | `stat_arb_pca` | `stat_arb` | `PAPER_SHADOW` | `0.10` | `hyperliquid` | `daily_utc` | `apex/fund/statarb_shadow.py`, `apex/strategies/orthogonal_factors.py` |
| 12 | `basis_term_structure` | `basis` | `PAPER_SHADOW` | `0.08` | `hyperliquid` | `hourly` | `apex/strategies/spot_perp_basis.py` |
| 13 | `defi_liquidation_oev` | `atomic_mev` | `SIM_ONLY` | `0.04` | `ethereum` | `atomic_block` | Offline DeFi OEV backrun simulator |
| 14 | `peg_yield_arb` | `peg_yield` | `SIM_ONLY` | `0.05` | `ethereum` | `event_driven` | Offline stablecoin/LST peg dislocation simulator |
| 15 | `event_structural_alpha` | `event_structural` | `PAPER_SHADOW` | `0.09` | `hyperliquid` | `daily_utc` | `apex/strategies/index_rebalance_xyz.py`, `apex/fund/netted_pilot_twin.py` |

**Honest Default Invariant:**
- `LIVE_AUTHORIZED` count at initialization is strictly **0**.
- All offline-simulator sleeves (`flashloan_atomic_arb`, `hyperevm_hypercore_arb`, `solana_jito_arb`, `liquidation_cascade`, `defi_liquidation_oev`, `peg_yield_arb`) default to `SIM_ONLY` and are excluded from paper/testnet/live ticket books unless explicitly run in offline simulation mode (`include_sim_sleeves=True`, which forces cycle `execution_mode = "SIM_ONLY"`).

---

## 2. Strict Fail-Closed Lifecycle Promotion State Machine

Every sleeve occupies exactly one state in the strict promotion hierarchy:

```
DISABLED -> SIM_ONLY -> PAPER_SHADOW -> TESTNET -> LIVE_READY_PENDING_OWNER_SIGNOFF -> LIVE_AUTHORIZED
```

### 2.1 State Definitions & Book Participation

| State | Enters Central Book? | Max Emitted Ticket Mode | Required Entry Gate |
|---|---|---|---|
| `DISABLED` | Never (weight forced to `0`) | None | Always permitted (risk-off demotion) |
| `SIM_ONLY` | Only when `include_sim_sleeves=True` (what-if sim) | `SIM_ONLY` | Offline math spec + lookahead/shuffling unit test |
| `PAPER_SHADOW` | Yes (default shadow book) | `PAPER_SHADOW` | Pre-registered in `docs/HL_EDGE.md` / `docs/pending/`, DSR/PBO/holdout gates per `GROUND_TRUTH.md` §5 |
| `TESTNET` | Yes | `TESTNET` | Clean paper-shadow record + venue rejection / precision parity |
| `LIVE_READY_PENDING_OWNER_SIGNOFF` | Yes (executes as `PAPER_SHADOW` until owner signs off) | `PAPER_SHADOW` | Testnet reconciliation + OMS & security audit passed |
| `LIVE_AUTHORIZED` | Yes | `LIVE_AUTHORIZED` | **Fail-closed manual gate** (see §2.2) |

### 2.2 Hard Fail-Closed Live Promotion Gate

`LIVE_AUTHORIZED` can **NEVER** be set:
- as a catalog default,
- inside `SleeveSpec` passed to `StrategyStackOrchestrator.__init__` or `register_sleeve(spec)` (both raise `PermissionError`),
- by automated performance thresholds, Sharpe ratios, or regime switches.

Promoting a registered sleeve to `LIVE_AUTHORIZED` via `set_sleeve_mode(...)` raises `PermissionError` unless **all** live-authorization preconditions hold simultaneously:
1. `owner_live_authorization is True` (strict boolean identity — truthy non-bools rejected),
2. `security_audit_passed is True` (OMS + red-team security gates verified),
3. `risk_gates_passed is True` (portfolio & sleeve risk checks passing), and
4. `signed_token_verified` is not `False` — and when `require_signed_token=True` on the orchestrator, `signed_token_verified is True` is strictly mandatory (verifying an out-of-band signed owner authorization token).

**Demotion Symmetry (Risk-Off Never Blocked):**
Demoting any sleeve from `LIVE_AUTHORIZED` down to `LIVE_READY_PENDING_OWNER_SIGNOFF`, `TESTNET`, `PAPER_SHADOW`, `SIM_ONLY`, or `DISABLED` is always permitted unconditionally and immediately clears `owner_live_authorized` and `signed_token_verified` flags.

**Conservative Ticket Mode Aggregation:**
For any cycle or individual coin ticket contributed by sleeves $\mathcal{S}_c$, the emitted `execution_mode` takes the **most conservative (lowest)** execution authority:
- If any contributing sleeve is `SIM_ONLY`: `execution_mode = "SIM_ONLY"`.
- Else if **all** contributing sleeves are `LIVE_AUTHORIZED`: `execution_mode = "LIVE_AUTHORIZED"`.
- Else if all contributing sleeves are in `{TESTNET, LIVE_READY_PENDING_OWNER_SIGNOFF, LIVE_AUTHORIZED}` and at least one is `TESTNET`: `execution_mode = "TESTNET"`.
- Otherwise (including `PAPER_SHADOW` and `LIVE_READY_PENDING_OWNER_SIGNOFF`): `execution_mode = "PAPER_SHADOW"`.

A `PAPER_SHADOW` or `LIVE_READY_PENDING_OWNER_SIGNOFF` sleeve can never be silently escalated to `LIVE_AUTHORIZED` by netting alongside an authorized sleeve.

---

## 3. Central-Book Cross-Sleeve Netting Mathematics

### 3.1 Inputs, Units, and Sign Conventions

All weights are dimensionless signed fractions of portfolio equity $E > 0$ (`limits.equity_usd`, pilot default `$250,000.0`). Positive weights denote long exposure; negative weights denote short exposure. All timestamps are naive UTC per `docs/GROUND_TRUTH.md`.

- Active sleeves: $s \in \mathcal{S}$.
- Sleeve normalized target weight on symbol $c$: $\tilde{w}_{s, c} \in \mathbb{R}$ (non-finite `NaN`/`Inf` entries are dropped fail-closed to `0.0` and logged in `risk_clips`).
- Effective capital budget for sleeve $s$ in regime $R$:
  $$b_s(R) = b_s^{\text{base}} \cdot m_s(R) \ge 0.$$
- Budget-weighted sleeve target weight and USD notional on symbol $c$:
  $$w_{s, c} = b_s(R) \cdot \tilde{w}_{s, c}, \qquad N_{s, c} = E \cdot w_{s, c}.$$
- Current Central-Book held weight on symbol $c$: $p_c \in \mathbb{R}$ (notional $P_c = E \cdot p_c$).

### 3.2 Exact Cross-Sleeve Netting Equations

For each symbol $c \in \mathcal{C}$:
1. **Pre-netting sleeve gross weight & notional:**
   $$g_c^{\text{pre}} = \sum_{s \in \mathcal{S}} |w_{s, c}|, \qquad G_c^{\text{pre}} = E \cdot g_c^{\text{pre}} = \sum_{s \in \mathcal{S}} |N_{s, c}|.$$
2. **Raw post-netting Central-Book target weight & notional (before risk clips):**
   $$w_c^{\text{raw}} = \sum_{s \in \mathcal{S}} w_{s, c}, \qquad N_c^{\text{raw}} = E \cdot w_c^{\text{raw}}, \qquad G_c^{\text{raw}} = |N_c^{\text{raw}}|.$$
3. **Long desire, short desire, and one-sided matched cross:**
   $$L_c = \sum_{s: N_{s, c} > 0} N_{s, c}, \qquad S_c = \sum_{s: N_{s, c} < 0} |N_{s, c}|, \qquad M_c = \min(L_c, S_c).$$
4. **Internalized Gross Notional USD (avoided two-sided external trading volume):**
   $$I_c = G_c^{\text{pre}} - G_c^{\text{raw}} = \sum_{s \in \mathcal{S}} |N_{s, c}| - \left|\sum_{s \in \mathcal{S}} N_{s, c}\right| = 2 M_c \ge 0.$$
   Portfolio aggregates:
   $$G^{\text{pre}} = \sum_{c} G_c^{\text{pre}}, \qquad G^{\text{raw}} = \sum_{c} G_c^{\text{raw}}, \qquad I = \sum_{c} I_c = G^{\text{pre}} - G^{\text{raw}}.$$
5. **Netting Efficiency Ratio & Percentage:**
   $$\eta = \begin{cases} 1 - \dfrac{G^{\text{raw}}}{G^{\text{pre}}} = \dfrac{I}{G^{\text{pre}}}, & G^{\text{pre}} > 0, \\[8pt] 0, & G^{\text{pre}} = 0, \end{cases} \qquad \eta_{\%} = 100 \cdot \eta \in [0, 100].$$
   **Honesty property:** $\eta$ is computed strictly on the cross-sleeve netting step ($G^{\text{pre}}$ vs $G^{\text{raw}}$), **never** inflated by downstream risk-limit clipping. A single sleeve or same-sign sleeves always yield $I = 0$ and $\eta = 0$.

6. **Fee + Slippage Saved USD:**
   Let $c_{\text{rt}}$ be the all-in round-trip execution cost in basis points (`roundtrip_cost_bp`, default `9.0 bp` = $2 \times 4.5\text{ bp}$ Hyperliquid base taker fee; configurable to include spread/slippage). The per-side (one-way) execution cost is $c_{\text{1w}} = c_{\text{rt}} / 2$.
   - **Immediate rebalance cost saved** (eliminating $M_c$ of external buying and $M_c$ of external selling = $I_c = 2 M_c$ of one-way external fills right now):
     $$\text{FeeSaved}_{\text{immediate}} = I \cdot \frac{c_{\text{rt}}}{2} \cdot 10^{-4} = \left(\sum_c M_c\right) \cdot c_{\text{rt}} \cdot 10^{-4}.$$
   - **Full round-trip lifecycle cost saved** (if both offsetting legs are also later unwound internally):
     $$\text{FeeSaved}_{\text{lifecycle}} = I \cdot c_{\text{rt}} \cdot 10^{-4}.$$

7. **Worked Numerical Verification (`+$40,000 BTC` vs `-$30,000 BTC` at `$250,000` equity, `9.0 bp` RT):**
   - Sleeve A: $w_{A, \text{BTC}} = +0.16 \implies N_{A, \text{BTC}} = +\$40,000$.
   - Sleeve B: $w_{B, \text{BTC}} = -0.12 \implies N_{B, \text{BTC}} = -\$30,000$.
   - $G_{\text{BTC}}^{\text{pre}} = \$40,000 + \$30,000 = \$70,000$ ($g^{\text{pre}} = 0.28$).
   - $N_{\text{BTC}}^{\text{raw}} = +\$40,000 - \$30,000 = +\$10,000$ ($w^{\text{raw}} = +0.04 \le 0.05$ coin cap!).
   - One-sided matched cross: $M_{\text{BTC}} = \min(\$40,000, \$30,000) = \$30,000$.
   - Internalized gross notional: $I_{\text{BTC}} = \$70,000 - \$10,000 = \$60,000$.
   - Netting efficiency: $\eta = 1 - 10{,}000 / 70{,}000 = 6/7 \approx 0.857143$ ($85.7143\%$).
   - Immediate fee saved (`4.5 bp` per side on `$60,000` = `9.0 bp` on `$30,000` matched): $\$27.00$.
   - External ticket emitted: `BTC`, `side="buy"`, `delta_usd=+10,000.0`, `reduce_only=False`.

8. **Internal Sleeve Accounting Credit (Zero-Sum Mark Cross vs Real External Fill):**
   Per `docs/GROUND_TRUTH.md` §6.2 ("no mid fills" externally), **only** the internalized cross $M_c$ settles internally between APEX's own sleeves at the common mark/reference price (strict zero-sum transfer: $+\$30,000$ credited to buyers, $-\$30,000$ credited to sellers; net portfolio slippage on the crossed legs is identically `$0`). Pro-rata allocation per sleeve $s$ on symbol $c$:
   - If $N_{s, c} > 0$: internal credit $= N_{s, c} \cdot (M_c / L_c)$, external share $= N_{s, c} \cdot (1 - M_c / L_c)$.
   - If $N_{s, c} < 0$: internal credit $= N_{s, c} \cdot (M_c / S_c)$, external share $= N_{s, c} \cdot (1 - M_c / S_c)$.
   The residual external trade $N_c^{\text{raw}}$ (after risk governance) executes on the real venue book with full spread, taker/maker fee, slippage, tick/lot rounding, `$10` minimum, partial fills, and venue rejections.

**Cross-Venue Margin Non-Netting Invariant:**
Central-Book position netting operates within a shared venue/margin account. Positions held on **different** venues (e.g., long Hyperliquid vs short Binance in `cross_venue_funding_arb`) **never** net margin against each other; each venue's margin utilization is tracked independently via `CrossVenueRiskBook` (`apex/desk/venue_spine.py`).

---

## 4. Hard Portfolio-Level Risk Governor (Applied AFTER Netting)

Risk caps are applied strictly **after** cross-sleeve netting so naturally offsetting alpha books are not prematurely clipped before netting eliminates their overlap.

### 4.1 Pilot-Aligned Default Limits (`StackRiskLimits`)

| Parameter | Default | Ground-Truth Source |
|---|---:|---|
| `equity_usd` | `250_000.0` | Pilot institutional reference equity |
| `max_gross` | `2.0` (`2.0×`) | `docs/GROUND_TRUTH.md` §4 (`mainnet.py:112`) |
| `max_net` | `0.25` (`±0.25×`) | `apex/live/oms_switches.py:121` (`CARRY_MAX_NET_DOLLAR = 0.25`) |
| `max_coin` | `0.05` (`5%`) | `docs/GROUND_TRUTH.md` §4 (`mainnet.py:112-114`, updated 2026-11-20) |
| `max_venue_share` | `0.35` (`35%`) | Multi-venue concentration ceiling |
| `drawdown_pct` | `0.0` | Current drawdown fraction in `[0, 1]` |
| `dd_hard_stop` | `0.10` (`10%`) | `docs/GROUND_TRUTH.md` §4 (`mainnet.py:81 max_dd = 0.10`) |
| `min_order_usd` | `10.0` (`$10`) | `docs/GROUND_TRUTH.md` §1.1 (`MIN_ORDER_USD`) |
| `halt_active` | `False` | Emergency no-openings switch |
| `flatten_active` | `False` | Emergency flatten-all switch |

### 4.2 Smooth Drawdown De-Risking Ladder

For current drawdown $d = \text{drawdown\_pct} \ge 0$ and hard stop $d_{\text{stop}} = \text{dd\_hard\_stop} > 0$, define normalized drawdown $u = \text{clip}(d / d_{\text{stop}}, 0, 1)$. The continuous, strictly decreasing piecewise-linear scale $s_{\text{dd}}(u) \in [0, 1]$ interpolates the knots:

| Normalized Drawdown $u = d / d_{\text{stop}}$ | Drawdown at $10\%$ Stop | Gross Scale $s_{\text{dd}}$ |
|---:|---:|---:|
| `0.00` | `0.0%` | `1.00` |
| `0.30` | `3.0%` | `0.85` |
| `0.60` | `6.0%` | `0.50` |
| `0.80` | `8.0%` | `0.25` |
| `1.00` | `≥ 10.0%` | `0.00` (Automatic Hard-Stop Flatten) |

When $s_{\text{dd}} < 1.0$, both the raw netted weights and the gross ceiling scale by $s_{\text{dd}}$ ($w_c \leftarrow s_{\text{dd}} w_c$, $\text{max\_gross}_{\text{eff}} = s_{\text{dd}} \cdot \text{max\_gross}$). When $d \ge d_{\text{stop}}$, $s_{\text{dd}} = 0.0$ triggers an automatic flatten across every symbol.

### 4.3 Contractive Projection Order (Simultaneous Satisfaction Proof)

Every risk operator below is **strictly contractive** ($|w_c^{\text{new}}| \le |w_c|$) and **sign-preserving**:
1. **Immediate `FLATTEN` / Drawdown Hard Stop:** If `flatten_active` or $s_{\text{dd}} = 0$, set $w_c \leftarrow 0$ for every $c \in \text{targets} \cup \text{current\_positions}$ and emit closing tickets immediately.
2. **Drawdown Ladder Scaling:** Scale all $w_c$ by $s_{\text{dd}}$.
3. **Alternating Contractive Projections** (iterated to tolerance $10^{-12}$, max 16 passes):
   - **Per-Coin Cap:** $w_c \leftarrow \text{sign}(w_c)\min(|w_c|, \text{max\_coin})$.
   - **Venue Concentration Cap (`max_venue_share = α`):**
     - Let $K$ be the number of venues with non-zero gross exposure $G_v = \sum_{c: v(c)=v} |w_c|$, $G = \sum_v G_v$.
     - When $K \cdot \alpha \ge 1$ (e.g., $K \ge 3$ for $\alpha = 0.35$), any venue with $G_v > \alpha G$ is scaled down by $\frac{\alpha (G - G_v)}{(1 - \alpha) G_v}$, achieving exact share $\le \alpha$ across every venue simultaneously.
     - When $1 < K < \lceil 1 / \alpha \rceil$ (e.g., $K = 2$ for $\alpha = 0.35$), share $\le \alpha$ is algebraically unattainable without zeroing all venues; each venue is capped at $\alpha \cdot \text{max\_gross}_{\text{eff}}$ and a concentration advisory clip is logged.
     - When $K = 1$ (single-venue pilot book, matching `CrossVenueRiskBook` in `apex/desk/venue_spine.py:287`), single-venue mode applies without artificially zeroing the book.
   - **Net Delta Cap (`max_net`):** Let $L = \sum_{w_c > 0} w_c$, $S = \sum_{w_c < 0} |w_c|$, $N = L - S$.
     - If $N > \text{max\_net}$: scale **only** long weights by $(S + \text{max\_net}) / L \in [0, 1)$.
     - If $N < -\text{max\_net}$: scale **only** short weights by $(L + \text{max\_net}) / S \in [0, 1)$.
     (Scaling only the dominant side guarantees `max_coin` and `max_gross` can never be re-violated by net capping.)
   - **Gross Cap (`effective_max_gross`):** If $G > \text{effective\_max\_gross}$, scale all weights uniformly by $\text{effective\_max\_gross} / G \in [0, 1)$. Uniform scaling preserves `max_coin`, `max_net`, and every venue share identically.
4. **Immediate `HALT` Override (Applied After Risk Caps, Against Current Holdings):**
   If `limits.halt_active` is `True` (and `flatten_active` is `False`), clamp every coin $c$ strictly into the non-risk-increasing interval between `0` and current weight $p_c$:
   $$w_c^{\text{halted}} = \text{clip}\!\left(w_c,\; \min(0, p_c),\; \max(0, p_c)\right).$$
   - Flat positions ($p_c = 0$) stay `0.0` (zero new openings).
   - Additions in the same direction are blocked ($w_c$ held at $p_c$).
   - Reductions toward zero are **always allowed** ($|w_c^{\text{halted}}| < |p_c|$).
   - Sign flips are clamped to `0.0` (full close permitted; opening the opposite leg blocked).

---

## 5. Standardized Venue-Agnostic Execution Tickets & Reduction-First Ordering

For each symbol $c$ with current weight $p_c$ and post-governor target weight $w_c$:
- **Pure opening / add** ($p_c = 0$ or $\text{sign}(w_c) = \text{sign}(p_c)$ with $|w_c| > |p_c|$): emits one ticket with `reduce_only=False`, `delta_usd = E * (w_c - p_c)`.
- **Pure reduction / close** ($p_c \neq 0$, $\text{sign}(w_c) \in \{0, \text{sign}(p_c)\}$, $|w_c| < |p_c|$): emits one ticket with `reduce_only=True`, `delta_usd = E * (w_c - p_c)`.
- **Sign flip** ($p_c \cdot w_c < 0$): atomically splits into **two** tickets so real perp venues honor `reduce_only` margin release first:
  1. Closing leg: `delta_usd = -E * p_c`, `reduce_only=True`,
  2. Opening leg: `delta_usd = +E * w_c`, `reduce_only=False`.
- **Minimum Order Rule (`$10` per `GROUND_TRUTH.md` §1.1 / HL_EDGE 67):** Opening/add or partial-tweak tickets with $|\text{delta\_usd}| < \text{min\_order\_usd}$ are skipped into `skipped_tickets`; full-close `reduce_only=True` tickets (`target_weight == 0.0`) are **never** blocked by `min_order_usd`.
- **Deterministic Reduction-First Ordering:** Emitted tickets are strictly sorted by:
  `(0 if reduce_only else 1, -abs(delta_usd), symbol, venue, side)`.
  Every risk-reducing ticket executes before any risk-increasing ticket, freeing margin prior to openings.

### Ticket Schema (Ready for `venue_spine` / `UniversalCcxtAdapter` / `IntafacedVenueAdapter`)

| Field | Type | Description |
|---|---|---|
| `symbol` | `str` | Canonical base/market symbol (e.g. `"BTC"`, `"ETH"`, `"xyz:NVDA"`) |
| `venue` | `str` | Target execution venue (e.g. `"hyperliquid"`, `"intafaced"`, `"binance"`) |
| `side` | `str` | `"buy"` (`delta_usd > 0`) or `"sell"` (`delta_usd < 0`) |
| `delta_usd` | `float` | Signed USD notional trade delta |
| `notional_usd` | `float` | Unsigned USD trade size `abs(delta_usd)` |
| `order_type` | `str` | `"IOC_LIMIT"` (default & flatten) or `"POST_ONLY_ALO"` (pure maker sleeves) |
| `reduce_only` | `bool` | `True` for closes/reductions; `False` for openings/adds |
| `execution_mode` | `str` | Default `"PAPER_SHADOW"`; conservative aggregate of `source_sleeves` |
| `source_sleeves` | `list[str]` | Sorted contributing sleeve IDs |
| `current_weight` | `float` | Pre-trade Central-Book weight |
| `target_weight` | `float` | Post-trade target weight after this ticket |
| `client_order_id_seed` | `str` | Deterministic SHA-256 prefix from `cycle_id|venue|symbol|leg` for `venue_spine.encode_client_id` |

---

## 6. Crash, Disconnect, Concurrency & Failure-Mode Invariants (`GROUND_TRUTH.md` §0.3)

Although `apex/fund/strategy_stack_orchestrator.py` is pure, stateless-on-disk, and performs zero I/O, any future runner wiring its tickets into `apex/desk/venue_spine.py` MUST preserve these invariants:

1. **Crash / Disconnect Recovery:**
   - Before sending any emitted ticket to a venue adapter, the downstream OMS persists `SentJournal.record_intent(venue, client_id, ...)` with durable `fsync` (`apex/desk/venue_spine.py:123`).
   - Deterministic `client_order_id_seed` ensures a crash and restart within the same cycle produces identical client IDs; `SentJournal.can_submit` refuses blind resends of `intent`/`unknown` IDs until `reconcile_unknown()` queries `adapter.lookup()`.
   - Reconciled exchange positions replace `current_positions` before the next orchestrator cycle runs.
2. **Partial Fills, Rejections & Out-of-Order Fills:**
   - Because tickets are emitted reduction-first and recomputed from live `current_positions` each cycle, a partial fill or `iocCancelRejected` / `perpMaxPositionRejected` skip leaves the remaining residual delta to be recomputed safely on the next pass without double-sizing.
   - Foreign fills detected by `oms_switches.FOREIGN_WATERMARK` set `limits.halt_active = True`, immediately blocking all risk-increasing tickets while still allowing reductions.
3. **Stale Data, Clock Skew & Rate Limits:**
   - Sleeve signals older than `max_data_age_h` or books with clock skew past threshold must hold (set `halt_active=True` or drop stale sleeve signals) before invoking `run_cycle`.
   - HTTP 429 throttling or degraded venue health maps to `VenueHealth.DEGRADED` / `HALTED` in `venue_spine.may_send_in_health`, permitting only `reduce_only=True` tickets on affected venues.
4. **Concurrency & Torn State Files:**
   - One writer per state directory under `state_lock`; all target/state persistence uses `fsutil.write_durable` (tmp + fsync + replace + `.bak`). Unreadable `risk.json` or tripped `risk.json.bak` (`oms_switches.BAK_TRIP_STICKY`) fails closed to `flatten_active=True`.

---

## 7. Verification Plan & Acceptance Criteria

Verified offline in [`tests/test_strategy_stack_orchestrator.py`](../../tests/test_strategy_stack_orchestrator.py):
1. All 15 catalog sleeves exist and default strictly outside `LIVE_AUTHORIZED` (`live_authorized_count == 0`).
2. `register_sleeve` and `set_sleeve_mode(..., "LIVE_AUTHORIZED")` fail closed with `PermissionError` unless BOTH `owner_live_authorization=True` and `security_audit_passed=True` (and reject explicit `signed_token_verified=False`, `risk_gates_passed=False`, or missing token when `require_signed_token=True`).
3. Central-Book netting exact math: `+$40,000 BTC` and `-$30,000 BTC` yields exact `+$10,000` external trade, `$60,000` internalized gross, `85.7143%` netting efficiency, and `$27.00` immediate fee savings at `9.0 bp` RT; zero-sum internal sleeve credits; zero fake netting efficiency on single-sleeve or same-sign books.
4. Hard post-netting caps simultaneously hold: `max_coin=0.05`, `max_gross=2.0`, `max_net=0.25`, and `max_venue_share=0.35` (multi-venue).
5. Reduction-first ordering: all `reduce_only=True` tickets precede all `reduce_only=False` tickets, including split sign-flip tickets.
6. `HALT` blocks every risk-increasing ticket (openings, adds, flip openings) while allowing reductions; `FLATTEN` forces `0.0` targets across every coin and closes all holdings via `reduce_only=True`.
7. Drawdown ladder smoothly and monotonically scales gross from `1.0x` at `0%` DD down to `0.0x` (auto-flatten) at `10%` hard stop.
8. Causality & determinism: bit-for-bit identical replay and zero sensitivity to future/unrelated cycles; `run_cycle` and `terminal_stack_summary` serialize strictly via `json.dumps(..., allow_nan=False)`.
