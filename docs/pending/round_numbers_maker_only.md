# Pre-Registration & Math Spec: `round_numbers_maker_only` (Track F #7/#9)

**Status:** Pre-registered specification committed **2026-11-29 BEFORE reading or running on any real price or return data.** One trial (Track F #7/#9, `docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md` §B: the sole cost-rejected REJECT family surviving re-triage). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) stays unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source triage:** `docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md` §B (`round_numbers`: `round_number_trap`, `round_anchor_fade`, `round_oi_revert`, `market_cap_rounding`).
- **Why this single re-test is allowed (`APEX_MASTER_STRATEGY.md` Operating Stance move 5):** The 2026-11-21 triage rejected `round_numbers` on a 13 bp taker round-trip assumption ("1-24 h holds against 13 bp for an effect of a few bp at best"). Fading a fixed price level is inherently a **resting post-only limit order** (`1.5 bp` HL base-tier maker fee per side), not a crossing taker order. Stop-loss and liquidation clusters concentrate at psychological round numbers (the O2 liquidation-map subject). This study tests the maker-only form **once** with strict adverse-selection fill physics and zero parameter tuning.
- **Implementation:** [`apex/round_numbers_maker_study.py`](../../apex/round_numbers_maker_study.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.round_numbers_maker_study.v1"`).
- **Verification suite:** [`tests/test_wave26a_holdout_roundnumbers_absorb_holidays.py`](../../tests/test_wave26a_holdout_roundnumbers_absorb_holidays.py).

---

## 0. Ground-Truth Invariants & Fail-Closed Rules (`GROUND_TRUTH.md` §0 & §6)

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** All OHLC bars, pre-fixed round levels, quote distances, adverse-selection fill checks, entry/exit prices, rolling volatility, weights, funding accruals, fees, daily returns, Sharpe, MaxDD, and break-even fee bps are computed strictly in exact `decimal.Decimal` (50-digit context). Raw Python `float`, `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, non-positive prices (`<= 0`), invalid OHLC ordering, or negative fee rates fail closed (`RoundNumbersValidationError`).
2. **Pre-fixed levels before reading prices:** The psychological round-number ladder is generated purely from decimal powers of 10 ($10^k$, $k \in [-6, 7]$) and SHA-256-frozen (`levels_sha256()`) **before** any market price is inspected. Zero data-dependent thresholds or per-coin fitted grids.
3. **Adverse-selection trade-through fill physics (no mid fills, no touch cheating):**
   - A resting post-only (ALO) order is **rejected** if the next bar opens at or through the limit price (crossing the touch violates post-only).
   - A resting post-only limit order fills **only when price trades strictly through the level** by at least `FILL_THROUGH_BP = 1 bp` (`0.0001`). Merely touching the level and bouncing favorably leaves a passive maker unfilled; getting run over by momentum or a stop sweep fills 100% — the adverse case is the test.
   - Same-bar take-profit is strictly forbidden on the entry bar because hourly OHLC does not resolve intra-bar high/low sequencing.
4. **Strict causality & `prefix_sha256` invariance:** Decisions at bar $t$ close depend strictly on OHLC bars stamped $\le t$. Mutating OR truncating all bars strictly after any cutoff $T$ produces bit-for-bit identical quotes, fills, weights, and daily returns through $T$, while mutating future bars alters future decisions.
5. **No grid search, no loosening:** Every constant below is fixed before any real-data run. If the study fails, the fade route for `round_numbers` is closed permanently without trying alternate distances, holds, or take-profits.

---

## 1. Data Panels (Identical to `apex/lead_lag_maker_study.py`)

- **Hourly OHLCV:** Binance USDT-M perpetual 1-hour bars under `data/lab/`:
  - `build` (`2024-01-01..2025-12-31`): reported for information only (no parameter selection performed here).
  - `test` (`2020-01-01..2023-12-31`): **judged OOS period 1**.
  - `y2026` (`2026-01-01..2026-10-31`, causally warmed on `build` from `2025-10-01`, scored from `2026-01-01`): **judged OOS period 2**.
- **Funding:** Binance per-settlement funding (`data/funding_early` and `data/funding`), charged on held positions across every settlement timestamp strictly in `(entry_ts, exit_ts]` (per `GROUND_TRUTH.md` §2: settlement at entry instant is not paid; subsequent settlements up to exit are paid). Long pays positive rate; short receives positive rate.
- **Universe:** All coins present in each `data/lab/<period>` directory (each file fingerprinted in the output report).

---

## 2. Mathematical Specification (All Parameters Pre-Fixed)

### 2.1 Pre-Fixed Psychological Round-Number Ladder

For every integer decade exponent $k \in \{-6, -5, \dots, 7\}$, define the canonical major round levels in $[10^k, 10^{k+1})$ in exact `Decimal`:

$$\mathcal{L}_k = \Big\{m \cdot 10^k \;\Big|\; m \in \{1.0, 1.1, \dots, 2.4\} \;\cup\; \{2.5, 2.75, 3.0, \dots, 4.75\} \;\cup\; \{5.0, 5.5, 6.0, \dots, 9.5\}\Big\}$$

$$\mathcal{L} = \bigcup_{k=-6}^{7} \mathcal{L}_k \;\cup\; \{10^8\}.$$

This produces 35 universally recognized psychological levels per decade (e.g., `$10k, $11k, ..., $25k, $27.5k, $30k, ..., $50k, $55k, $60k, ..., $100k` for BTC; `$1000, $1100, ..., $2500, $2750, $3000, ...` for ETH; `$100, $110, ..., $250` for SOL; `$0.10, $0.11, ..., $0.25` for DOGE) with uniform relative spacing of **4.17%–10.00%** across all price magnitudes.

For the **non-round midpoint control** $\mathcal{L}_{\text{mid}}$, every level is the exact arithmetic midpoint between adjacent levels of $\mathcal{L}$:
$$\mathcal{L}_{\text{mid}} = \left\{\frac{L_j + L_{j+1}}{2} \;\Big|\; L_j, L_{j+1} \in \mathcal{L}\right\}.$$

### 2.2 Causal Post-Only Quoting & Adverse-Selection Fill Model

At the close of hour $t$ (with close price $C_t > 0$), for each flat coin not in cooldown:
1. Locate strictly bracketing levels $L_{\text{below}} = \max\{L \in \mathcal{L} : L < C_t\}$ and $L_{\text{above}} = \min\{L \in \mathcal{L} : L > C_t\}$.
2. Compute relative distances $d_{\text{up}} = (L_{\text{above}} - C_t)/C_t$ and $d_{\text{dn}} = (C_t - L_{\text{below}})/C_t$.
3. **Quote proximity band:** `MIN_QUOTE_DIST_BP = 10` (`0.0010`) and `MAX_QUOTE_DIST_BP = 200` (`0.0200`).
   - If `0.0010 <= d_up <= 0.0200` and (`d_up < d_dn` or `d_dn` out of band): post resting **fade-short** (post-only sell limit) at $P_e = L_{\text{above}}$ ($s = -1$).
   - Else if `0.0010 <= d_dn <= 0.0200` and (`d_dn < d_up` or `d_up` out of band): post resting **fade-long** (post-only buy limit) at $P_e = L_{\text{below}}$ ($s = +1$).
   - Otherwise: no quote.
4. **Bar $t+1$ execution with OHLC $(O_{t+1}, H_{t+1}, L_{t+1}, C_{t+1})$ (`FILL_THROUGH_BP = 1`):**
   - **Fade-short ($s = -1$ at $P_e$):**
     - ALO post-only admissibility: requires $O_{t+1} < P_e$ (if $O_{t+1} \ge P_e$, order crosses open and is ALO-rejected).
     - Adverse trade-through fill: fills at $P_e$ iff $H_{t+1} > P_e \cdot (1 + 10^{-4})$.
   - **Fade-long ($s = +1$ at $P_e$):**
     - ALO post-only admissibility: requires $O_{t+1} > P_e$.
     - Adverse trade-through fill: fills at $P_e$ iff $L_{t+1} < P_e \cdot (1 - 10^{-4})$.

### 2.3 Post-Only Maker Exit, Time-Stop & Sizing

Once filled at bar $t_{\text{fill}}$ with price $P_e$ and side $s \in \{+1, -1\}$:
- **Resting maker take-profit (`EXIT_REVERT_BP = 50`, `0.50%`):**
  $$P_{\text{tp}} = P_e \cdot (1 + s \cdot 0.0050).$$
  - Not eligible on entry bar $t_{\text{fill}}$ (prevents intra-bar OHLC ordering assumptions).
  - For bars $k = t_{\text{fill}} + 1, \dots, t_{\text{fill}} + H - 1$ (`HOLD_HOURS = 12`):
    - If $s = +1$ and $H_k > P_{\text{tp}} \cdot (1 + 10^{-4})$: exit fills at $P_{\text{tp}}$ (capped at limit price, never price-improved) as a maker exit.
    - If $s = -1$ and $L_k < P_{\text{tp}} \cdot (1 - 10^{-4})$: exit fills at $P_{\text{tp}}$ as a maker exit.
- **Unconditional time-stop (`HOLD_HOURS = 12`):** If take-profit has not filled through bar $k_{\max} = t_{\text{fill}} + 11$, close at bar close $C_{k_{\max}}$.
- **Cooldown (`COOLDOWN_HOURS = 1`):** After exiting on bar $k$, the coin stays flat on bar $k$ close; next quote decision is at bar $k+1$ close.
- **Position sizing (causal inverse-vol, matching `lead_lag`):**
  - Trailing `VOL_WINDOW = 720` hours (`MIN_VOL_PERIODS = 360`) of close-to-close simple returns through bar $t$ close, annualized by $\sqrt{24 \times 365}$.
  - Coin weight $w_{i,t} = \min(\text{MAX\_W}, \text{TARGET\_VOL} / \hat{\sigma}_{i,t}) / N_t$, with `TARGET_VOL = 0.40`, `MAX_W = 2.0`, and $N_t$ = number of coins with valid close and vol at bar $t$ close.
  - Per-trade realized return contribution to portfolio equity:
    $$\Delta \text{PnL} = w \cdot \left(s \cdot \frac{P_{\text{exit}} - P_e}{P_e} - s \cdot F_{\text{trade}}\right) - w \cdot (c_{\text{entry}} + c_{\text{exit}}),$$
    booked on the UTC day of the exit bar (with mark-to-market daily accounting across all days in the scored window; wait — specifically, to match daily Sharpe cleanly without artificial end-of-trade lumpiness, hourly mark-to-market PnL is accrued per bar from entry price through exit price and summed by UTC day!).
  - **Hourly mark-to-market daily PnL accounting (exact conservation):**
    - Entry bar $t_{\text{fill}}$: $w \cdot s \cdot (C_{t_{\text{fill}}} / P_e - 1) - w \cdot c_{\text{entry}}$.
    - Intermediate hold bar $k$: $w \cdot s \cdot (C_k / C_{k-1} - 1)$ (exact compounded path over $P_e$: specifically $w \cdot s \cdot (C_k - C_{k-1}) / P_e$ so the sum across all bars equals $w \cdot s \cdot (P_{\text{exit}} - P_e) / P_e$ identically with zero compounding mismatch!).
    - Exit bar $k_{\text{exit}}$: $w \cdot s \cdot (P_{\text{exit}} - C_{k_{\text{exit}}-1}) / P_e - w \cdot c_{\text{exit}}$.
    - Funding settlement at timestamp $\tau \in (t_{\text{fill}}, k_{\text{exit}}]$: $-w \cdot s \cdot f_\tau$ booked on $\tau$'s UTC day.
    - Total turnover per completed trade = $2 w$ ($w$ on entry + $w$ on exit).

---

## 3. Scenarios, Controls & Break-Even Yardstick

| Scenario | Entry bp | TP Exit bp | Timeout Exit bp | Funding | Role |
|---|---:|---:|---:|---|---|
| `gross` | `0.0` | `0.0` | `0.0` | No | Raw gross edge after adverse-selection fills |
| `maker` | `1.5` | `1.5` | `1.5` | Yes | **Verdict scenario** (HL base-tier maker) |
| `vip_maker` | `0.0` | `0.0` | `0.0` | Yes | Information only (0 bp VIP maker) |
| `maker_double_cost` | `3.0` | `3.0` | `3.0` | Yes | 2x maker cost stress |
| `taker_ref` | `4.5` | `4.5` | `4.5` | Yes | Comparison vs old taker assumption |
| `maker_taker_timeout` | `1.5` | `1.5` | `6.5` | Yes | Realism stress: taker (4.5) + slip (2.0) on time-stop exits |
| `maker_one_bar_late` | `1.5` | `1.5` | `1.5` | Yes | Quote decision delayed 1 hour (`close_{t-1}` quotes bar $t+1$) |

Also reported for every period:
- **`breakeven_side_bp`**: exact `Decimal` `(total net P&L before fees, funding included) / total_turnover * 10000` (the per-side fee at which net P&L = 0; `None` if zero turnover).
- **`non_round_midpoint_control`**: exact same maker strategy (1.5 bp/side + funding) run on shifted mid-grid non-round levels $\mathcal{L}_{\text{mid}}$.
- **`random_side_control`**: 200 seeded draws (`SEED = 260_100` for `test`, `270_100` for `y2026`) assigning random side $s \in \{+1, -1\}$ to each filled trade's entry/hold path at 1.5 bp/side + funding (`p95`, `median`).

---

## 4. Pre-Registered Pass/Fail Bar (Verdict Scenario = `maker` at 1.5 bp/side)

**ALL** of the following checks must hold on **both** judged periods (`test` and `y2026`); any single failure yields **FAIL**:

1. `test_sharpe_ge_0.75`: `maker` annualized daily Sharpe ($\sqrt{365}$) `>= 0.75` on `test` (`2020-01..2023-12`).
2. `y2026_sharpe_ge_0.50`: `maker` annualized daily Sharpe `>= 0.50` on `y2026` (`2026-01..2026-10`).
3. `test_above_control_p95` and `y2026_above_control_p95`: `maker` Sharpe strictly `>` 200-draw random-side control 95th percentile on both periods.
4. `test_beats_non_round_midpoint` and `y2026_beats_non_round_midpoint`: `maker` Sharpe strictly `>` non-round midpoint control Sharpe on both periods.
5. `test_double_cost_positive` and `y2026_double_cost_positive`: `maker_double_cost` (3.0 bp/side) Sharpe `> 0` on both periods.
6. `test_one_bar_late_positive` and `y2026_one_bar_late_positive`: `maker_one_bar_late` Sharpe `> 0` on both periods.
7. `test_min_trades_ge_100` and `y2026_min_trades_ge_100`: `filled_trades >= 100` on both periods (`GROUND_TRUTH.md` §5).
8. `causality_prefix_sha256_invariant`: `prefix_sha256` lookahead invariance holds under both future mutation and future truncation.

**What a PASS or FAIL means:**
- **PASS:** Does not authorize live capital; justifies folding the round-number level fade into O2's live order-book/tape fill-rate measurement harness.
- **FAIL:** Permanently closes `round_numbers` as a resting fade strategy under this registration (zero grid reopening, zero threshold loosening). Findings inform O2 on whether round-number sweeps behave as stop-cascade continuation rather than mean reversion.
