# Pre-Registration & Data Contract: Rate Desk (R1–R3 — USD Rate Map, Rate Arbitrage & Box-Stress Financing)

**Status:** DRAFT pre-registration specification & data contract (Wave 21-C, Track C). **NOT** merged into `docs/HL_EDGE.md`; authoritative firm trial count (`apex/trials.py:REGISTRY_TRIALS = 320`) is unchanged until the code owner merges this registration and increments the registry. Zero live order paths (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).

- **Source strategy:** `docs/APEX_MASTER_STRATEGY.md` Section 10 (V7: SPX & Deribit Box Spread USD Rate Desk, R1–R3) & Couplings 9–10 (Section 14).
- **Implementation target:** [`apex/rates/usd_rate_map.py`](../../apex/rates/usd_rate_map.py) (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, `SCHEMA = "apex.usd_rate_map.v1"`).
- **Verification suite:** [`tests/test_rate_and_session_desks.py`](../../tests/test_rate_and_session_desks.py).
- **Protected boundaries:** No live broker/exchange keys, no IBKR/Deribit/DeFi order execution, no edits to Lane B files.

---

## 0. Ground-Truth Invariants & Fail-Closed Rules

1. **Exact `decimal.Decimal` arithmetic (`GROUND_TRUTH.md` §0.2):** Every strike, option bid/ask, fee, rate, notional, LTV, equity cap, and leverage multiplier is validated and computed strictly in `decimal.Decimal` (50-digit context). Raw Python `float`, `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, negative prices, crossed quotes (`bid > ask`), non-positive strikes (`K <= 0`), invalid strike ordering (`K1 >= K2`), non-positive DTE (`dte_days <= 0`), stale quotes (`now_ms - ts_ms > max_age_ms`), and future timestamps (`ts_ms > now_ms`) fail closed immediately (`ValueError` / explicit rejection record).
2. **European-style ONLY — strict American-option rejection:** Box spread pricing **MUST** reject any leg where `exercise_style.strip().upper() != "EUROPEAN"` (e.g. `"AMERICAN"`, `"BERMUDAN"`, empty, or unknown) with explicit error code `AMERICAN_OPTION_ASSIGNMENT_RISK` (`AmericanOptionRejectedError`). American-style options carry early-assignment dividend/pin risk that invalidates fixed-rate financing and can force unhedged liquidation.
3. **Linear USD/USDC settlement ONLY for USD rate extraction:** Deribit options must be linear USDC-settled (`settlement_currency in {"USD", "USDC"}` and `is_linear == True`). Inverse coin-settled BTC/ETH options settle $(K_2 - K_1)/S_T$ in coin units, NOT a fixed USD amount, and are rejected fail-closed (`NON_LINEAR_OR_NON_USD_BOX`).
4. **No mid fills (`GROUND_TRUTH.md` §6.2):** Executable lending (long box) pays ask on bought legs and hits bid on sold legs plus 4-leg explicit trading fees; executable borrowing (short box) hits bid on sold legs and pays ask on bought legs minus 4-leg explicit trading fees.
5. **Cross-venue funding clock normalization (`GROUND_TRUTH.md` §1.2):** Raw perp funding rates are NEVER compared directly across venues with different settlement intervals. Every venue is annualized on its own clock:
   $$A_{\text{fund}}(r, h) = r \cdot \frac{24}{h} \cdot 365 \times 100\text{ (\%/yr)}, \qquad h \in \{1, 4, 8\}\text{ hours}.$$
6. **Risk reductions never blocked:** Auto-cuts (`carry - box_rate < 2%/yr`) and Box-Stress Regime Gate de-leveraging (`box_over_tbill_bp >= 100 bp`) always permit reducing borrowed exposure toward zero.

---

## 1. Mathematical Specification

### 1.1 R1 — European Box Spread Implied USD Rate

Given four European-style, linear USD/USDC cash-settled options on the same underlying and identical expiration ($T = \text{DTE} / 365 > 0$) at strikes $0 < K_1 < K_2$ with guaranteed expiration box width $W = K_2 - K_1 > 0$:

- **Long box (synthetic zero-coupon bond / USD lending):** Long $C(K_1)$, Short $P(K_1)$, Short $C(K_2)$, Long $P(K_2)$.
  - Expiry payoff for all $S_T \ge 0$:
    $$\big[\max(S_T - K_1, 0) - \max(K_1 - S_T, 0)\big] - \big[\max(S_T - K_2, 0) - \max(K_2 - S_T, 0)\big] = (S_T - K_1) - (S_T - K_2) \equiv K_2 - K_1 = W.$$
  - Mid box price (reference only, never traded):
    $$B_{\text{mid}} = C_{\text{mid}}(K_1) - P_{\text{mid}}(K_1) - C_{\text{mid}}(K_2) + P_{\text{mid}}(K_2).$$
  - Executable long box price (lending USD, crossing 4 bid/ask spreads + 4-leg fees $F_4 \ge 0$):
    $$B_{\text{buy}} = C_{\text{ask}}(K_1) - P_{\text{bid}}(K_1) - C_{\text{bid}}(K_2) + P_{\text{ask}}(K_2), \qquad B_{\text{lend,net}} = B_{\text{buy}} + F_4.$$
  - Executable short box price (borrowing USD, crossing 4 bid/ask spreads - 4-leg fees $F_4 \ge 0$):
    $$B_{\text{sell}} = C_{\text{bid}}(K_1) - P_{\text{ask}}(K_1) - C_{\text{ask}}(K_2) + P_{\text{bid}}(K_2), \qquad B_{\text{borrow,net}} = B_{\text{sell}} - F_4.$$
  - Exact 4-leg half-spread cost (in strike units):
    $$\text{SpreadCost}_4 = B_{\text{buy}} - B_{\text{mid}} = B_{\text{mid}} - B_{\text{sell}} = \frac{1}{2}\sum_{\ell \in \{C_1, P_1, C_2, P_2\}} (\text{ask}_\ell - \text{bid}_\ell) \ge 0.$$
  - Fail-closed validity: require $B_{\text{mid}} > 0$, $B_{\text{lend,net}} > 0$, and $B_{\text{borrow,net}} > 0$.

- **Annualized implied USD rates (ACT/365, percentage points):**
  - Simple money-market APR (primary comparison rate across USD Rate Map):
    $$r_{\text{simple}}(B) = \left(\frac{W}{B} - 1\right)\cdot\frac{365}{\text{DTE}} \times 100.$$
  - Effective compounded APR (Cboe convention):
    $$r_{\text{eff}}(B) = \left[\exp\!\left(\frac{365}{\text{DTE}} \cdot \ln\!\left(\frac{W}{B}\right)\right) - 1\right] \times 100.$$
  - Continuously compounded rate:
    $$r_{\text{cont}}(B) = \frac{365}{\text{DTE}} \cdot \ln\!\left(\frac{W}{B}\right) \times 100.$$
  - Annualized 4-leg execution cost drag:
    $$\Delta_{\text{borrow}} = r_{\text{simple}}(B_{\text{borrow,net}}) - r_{\text{simple}}(B_{\text{mid}}) \ge 0, \qquad \Delta_{\text{lend}} = r_{\text{simple}}(B_{\text{mid}}) - r_{\text{simple}}(B_{\text{lend,net}}) \ge 0.$$

- **Deribit options fee rule (`apex/venue_profiles.py` Audit V09):** When per-leg fees are not supplied explicitly on a Deribit linear box, each leg fee defaults to $\min(0.0003 \cdot S_{\text{index}},\; 0.125 \cdot P_{\text{leg}})$ (3 bp of underlying capped at 12.5% of option premium). SPX box legs charge explicit broker/exchange fee per contract divided by contract multiplier (100).

### 1.2 R1 — Unified USD Rate Map (`schema = "apex.usd_rate_map.v1"`)

Combines six rate classes stamped at explicit `now_ms`:
1. `SPX_BOX` — TradFi SPX European box spreads (1m, 3m, 1y tenors; OCC-cleared).
2. `DERIBIT_BOX` — Deribit linear USDC-settled BTC/ETH European box spreads (offshore non-OCC counterparty tier).
3. `TRADFI_BENCHMARK` — US T-bills (1m, 3m, 6m, 1y) & SOFR.
4. `DEFI_LENDING` — Aave, Morpho, Kamino USDC supply & borrow APRs (with utilization & available liquidity).
5. `YIELD_STABLE` — sUSDe and other yield-bearing USD stablecoins (with unbonding/haircut deductions).
6. `PERP_CARRY` — Hyperliquid (1h), Binance (8h/4h/1h), Bybit (8h/4h/1h), OKX (8h) annualized funding & dated quarterly futures basis:
   $$b_{\text{ann}}(S, F, \text{DTE}) = \frac{F - S}{S} \cdot \frac{365}{\text{DTE}} \times 100.$$

Outputs sorted **cheapest borrow ladder** (ascending `effective_borrow_apr_pct`), **highest carry/lend ladder** (descending `effective_lend_carry_apr_pct`), box-over-T-bill spreads in basis points, fail-closed `rejected_inputs`, and deterministic canonical `snapshot_sha256` verified via `hmac.compare_digest`.

### 1.3 R2 — Rate Arbitrage & Box-Spread Stress Regime Gate

1. **General Rate Arbitrage:**
   - Constant: `RATE_EDGE_MIN_PCT = Decimal("4.00")` (4.00%/yr minimum net edge after ALL costs).
   - Net arbitrage edge:
     $$E_{\text{net}} = r_{\text{carry/lend,gross}} - r_{\text{borrow,mid}} - (\Delta_{\text{borrow,4leg}} + c_{\text{carry,exec}}) = r_{\text{carry/lend,net}} - r_{\text{borrow,net}}.$$
   - Signal `EXECUTE_RATE_ARB` iff $E_{\text{net}} > \text{RATE\_EDGE\_MIN\_PCT}$ AND the Box-Stress Regime Gate allows new borrowing.

2. **Deribit Box vs Hyperliquid Funding 3-Leg Arb (with Auto-Flip):**
   - Long cash-and-carry on HL (`hl_net_carry_apr_pct = hl_funding_apr_pct - hl_exec_cost_apr_pct`) funded by shorting a Deribit linear USDC box (`deribit_box.borrow_net_apr_pct`):
     - If `hl_net_carry_apr_pct - deribit_box.borrow_net_apr_pct > RATE_EDGE_MIN_PCT` and stress gate permits borrowing $\implies$ `BORROW_BOX_FUND_HL_CARRY` (3-leg arb).
     - **Auto-flip to lending:** If `deribit_box.lend_net_apr_pct > hl_net_carry_apr_pct` (and `deribit_box.lend_net_apr_pct > 0`) $\implies$ `FLIP_LEND_VIA_BOX` (deploy idle/carry USD into long Deribit box instead of lower-yielding funding).
     - Otherwise $\implies$ `HOLD_FLAT`.

3. **Box-Spread Stress Regime Gate (Cross-APEX Leverage Cut):**
   - Spread over matching T-bill benchmark:
     $$s_{\text{stress,bp}} = (r_{\text{box,mid}} - r_{\text{tbill}}) \times 100.$$
   - Calibrated to NY Fed 1996–2023 history (mean ~35 bp, Oct 2008 stress ~130 bp):
     - `NORMAL` ($s < 60\text{ bp}$): `sleeve_leverage_multiplier = 1.00`, `allow_new_borrowing = True`, `lend_into_spike = False`.
     - `ELEVATED` ($60 \le s < 100\text{ bp}$): `sleeve_leverage_multiplier = 0.75`, `allow_new_borrowing = True`, `lend_into_spike = False`.
     - `STRESS` ($100 \le s < 130\text{ bp}$): `sleeve_leverage_multiplier = 0.50`, `allow_new_borrowing = False`, `lend_into_spike = True` — emits cross-APEX leverage-cut directive across all active sleeves (`carry`, `trend`, `fade`, `session`, `options`).
     - `CRISIS` ($s \ge 130\text{ bp}$): `sleeve_leverage_multiplier = 0.25` (financed borrow cut to `0.00`), `allow_new_borrowing = False`, `lend_into_spike = True`.
     - Missing/stale benchmark or box input: `UNKNOWN_FAIL_CLOSED` (`sleeve_leverage_multiplier = 0.50`, `allow_new_borrowing = False`).

### 1.4 R3 — Proven-Sleeve Financing Allocator

Named constants (fixed before any run):
- `MAX_BORROW_TO_EQUITY_RATIO = Decimal("0.50")` — hard cap: borrowed USD $\le 50\%$ of each proven sleeve's equity.
- `AUTO_CUT_SPREAD_MIN_PCT = Decimal("2.00")` — automatic leverage cut to `0` borrow whenever `sleeve_carry_apr_pct - box_borrow_apr_pct < 2.00%/yr`.
- `MAX_OFFSHORE_DERIBIT_EQUITY_FRAC = Decimal("0.25")` — counterparty cap on non-OCC-cleared offshore Deribit financing (fraction of total proven-sleeve equity, plus optional hard USD ceiling `max_offshore_usd`).
- `MIN_COLLATERAL_COVERAGE_RATIO = Decimal("1.50")` — margin-call buffer check (`collateral_usd / total_borrow_usd >= 1.50`, else cut borrow to restore buffer).
- Unproven sleeves (`is_proven == False`) are strictly refused (`target_borrow_usd = Decimal("0")`).

---

## 2. Rate Recorder Data Contract (`state/rates/usd_rate_map_YYYYMMDD.jsonl`)

| Field | Type | Contract |
|---|---|---|
| `schema` | `str` | Fixed `"apex.usd_rate_map.v1"` |
| `paper_shadow_only` | `bool` | Always `True` |
| `live_order_capable` | `bool` | Always `False` |
| `as_of_ms` | `int` | Explicit UTC epoch ms of snapshot evaluation |
| `max_quote_age_ms` | `int` | Default `3_600_000` (1 hour) for hourly recorder; older quotes rejected |
| `cadence` | `str` | Hourly UTC (`HH:00 UTC`), append-only JSONL, atomic tmp + fsync + replace for latest snapshot |
| `box_spreads` | `list[dict]` | Validated SPX & Deribit European linear boxes with mid/borrow/lend APRs and 4-leg cost breakdowns |
| `borrow_ladder` | `list[dict]` | Ascending `effective_borrow_apr_pct` |
| `lend_carry_ladder` | `list[dict]` | Descending `effective_lend_carry_apr_pct` |
| `stress_gate` | `dict` | Box-over-T-bill spread (bp), regime, cross-sleeve leverage multiplier, lend-into-spike flag |
| `rejected_inputs` | `list[dict]` | Every rejected quote with deterministic rejection code (never silent) |
| `snapshot_sha256` | `str` | SHA-256 over canonical sorted-keys JSON excluding `snapshot_sha256` |

---

## 3. Verification Ladder, Controls & Pass Bar

1. **R1 Recorder phase:** Record hourly USD Rate Map for 14 continuous days once IBKR/Deribit public/read-only feeds are wired; zero schema drift, zero American/inverse leaks, 100% `snapshot_sha256` verification.
2. **R2 Paper trial (1 trial cluster upon merge into `docs/HL_EDGE.md`):**
   - Must clear `RATE_EDGE_MIN_PCT = 4.00%/yr` net of full 4-leg option spread + per-leg fees + HL/perp execution costs.
   - Stress tests: 2x 4-leg option spread/fee cost, 1-hour execution lag, and random-entry control over identical holding tenor.
   - Pass bar: positive net annualized carry over all stresses, max drawdown < 10%, beats random-entry control at 95th percentile.
3. **R3 Financing:** Activated ONLY for sleeves already cleared on their own forward record (e.g. `carry_sameday` after phase-A coverage gate), never for unproven sleeves; explicit owner go required before any real borrowing or live account margin deployment.

---

## 4. Known Venue & Operational Risks (Flagged Once per Operating Stance)

- **IBKR / SPX:** Requires US options broker with portfolio margin (Interactive Brokers serves non-US residents); margin calls occur if equity collateral drops sharply.
- **Deribit:** Offshore exchange, non-OCC-cleared counterparty risk (capped by R3 `MAX_OFFSHORE_DERIBIT_EQUITY_FRAC`); fee schedule verified per Audit V09 (`venue_profiles.py`), linear USDC options liquidity must be measured live in R1 before sizing R2.
- **DeFi lending & sUSDe:** Smart-contract, oracle, and unbonding/depeg liquidity risks; modeled via explicit haircuts and utilization caps.
