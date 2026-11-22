# Deterministic Multi-Venue Position Reconciliation, Break-Detection & Exact PnL Attribution Specification

> **Status:** Pending review / Day-1 live-ops pure engine (`report_only` recommendation engine; zero orders placed, zero disk writes, zero network I/O).
> **Scope:** Formal mathematical and operational specification for `apex/ops_reconcile.py` and `tests/test_ops_reconcile.py`.
> **Compliance:** Pure Python standard library only (`Decimal` exact accounting per `docs/GROUND_TRUTH.md` §0.2). Zero live URLs, zero credentials, zero filesystem writes, zero wall-clock reads (deterministic outputs for identical inputs).
> **References:** `AGENTS.md`, `docs/GROUND_TRUTH.md` (§0, §1, §4, §6), `apex/desk/venue_spine.py`, `apex/fund/ledger_recon.py`, `apex/live/reconcile.py`.

---

## 1. Operational Purpose & Domain Boundary

Live multi-venue execution fails in ways backtests never experience: dropped fill acknowledgments, timeout-after-accept IOC fills, orphan resting orders left by a crash or manual intervention, unexpected fee-tier jumps (e.g., Hyperliquid HIP-3 `xyz:` growth mode expiring from `0.9 bp` to `9.0 bp`), funding settlement discrepancies across venue clocks (`1h` Hyperliquid vs `8h`/`4h`/`1h` Binance/OKX/Bybit vs continuous Deribit), Day-1 live slippage blowouts relative to the shadow twin, and silent PnL accounting leaks.

`apex/ops_reconcile.py` provides a **pure, deterministic, multi-venue reconciliation and attribution engine**:
- **Inputs:** Explicit in-memory snapshots of internal OMS positions/orders/fills/funding, exchange-reported positions/open orders/fills/funding, mark prices, `SentJournal` intent records, shadow vs. live fill records, and equity/PnL component breakdowns.
- **Outputs:** Typed `ReconcileBreak` and `ReconcileReport` structures serialized to strict JSON (`allow_nan=False`, sorted keys, zero `-0.0`, zero `NaN`/`Inf`) plus a plain-English executive summary for APEX Terminal.
- **Safety boundary:** Strictly read-only and advisory (`halt_recommended: bool`). It never signs, sends, cancels, or modifies live orders, and never blocks reductions (`reduce_only=True` invariant, `GROUND_TRUTH.md` §4).

---

## 2. Exact 3-Way Position Reconciliation

### 2.1 Why 2-Way Reconciliation Produces False Alarms

A naive 2-way comparison (`exchange_qty - internal_qty`) cannot distinguish between:
1. A genuine position break (unrecorded fill, foreign trade, ADL, liquidation, double-fill); and
2. A legitimate **in-flight order** persisted to `SentJournal` (`apex/desk/venue_spine.py`) before transmission whose outcome has not yet been folded back into the internal OMS book (e.g., network RTT, timeout-after-accept with `status="unknown"`, or process crash between `record_intent` and `record_outcome`).

### 2.2 Three-Way Inputs & `SentJournal` Fold Semantics

For every `(venue, symbol)` pair (preserving venue-prefixed builder symbols such as `"xyz:NVDA"` verbatim without colon splitting):
1. **Internal OMS Book:** signed base quantity $q_{\text{int}} \in \mathbb{D}$ (`+` long, `-` short, `0` flat), represented in exact `Decimal`.
2. **Exchange Reported Position:** signed base quantity $q_{\text{exch}} \in \mathbb{D}$.
3. **`SentJournal` In-Flight Intents:** sequence of intent records from `SentJournal` (`apex/desk/venue_spine.py`).

**`SentJournal` Event Folding Invariant:**
In `apex/desk/venue_spine.py`, `SentJournal.record_intent()` writes `{venue, client_id, coin, side, qty, reduce_only, status="intent", t_ms}`, whereas `SentJournal.record_outcome(..., "unknown")` appends `{venue, client_id, status="unknown", filled_qty, avg_px, detail, t_ms}` without repeating `coin`, `side`, or `qty`.
- `fold_sent_journal_records()` folds raw JSONL records chronologically per `(venue, client_id)`, preserving `coin`/`symbol`, `side`, `qty`, `reduce_only`, and original `intent_t_ms` across subsequent outcome lines.
- Records without a `client_id` are treated as distinct independent intents.
- Only folded intents whose latest status lies in `PENDING_INTENT_STATUSES = {"intent", "unknown", "pending", "in_flight", "submitted"}` (or omitted status) are **active in-flight intents**.
- Terminal statuses (`"filled"`, `"open"`, `"cancelled"`, `"canceled"`, `"rejected"`, `"not_found"`) are **excluded** and can never mask position drift.
- **Optional staleness cutoff:** when both `now_ms` and `max_intent_age_ms` are supplied, any intent with `now_ms - intent_t_ms > max_intent_age_ms` is classified as **stale** and excluded from explaining drift so an abandoned `"intent"` record cannot permanently hide a break.
- **Signed remaining quantity:** for an active intent with side sign $s_i \in \{+1, -1\}$ (`"buy"`, `"B"`, `"long"`, `+1` $\mapsto +1$; `"sell"`, `"A"`, `"S"`, `"short"`, `-1` $\mapsto -1$), requested quantity $q_i \ge 0$, and already-booked quantity $b_i \ge 0$:
  $$\delta_i = s_i \cdot \max(0,\; q_i - b_i)$$

### 2.3 Exact Feasible-Interval Projection Math

Let the active in-flight intents for `(venue, symbol)` have signed deltas $\{\delta_1, \dots, \delta_m\}$. Because each independent order may have filled anywhere between $0\%$ and $100\%$ on the exchange prior to lookup confirmation, define:
$$P_+ = \sum_{\delta_i > 0} \delta_i \ge 0, \qquad P_- = \sum_{\delta_i < 0} \delta_i \le 0, \qquad P_{\text{net}} = P_+ + P_-$$

The raw signed position delta is:
$$\Delta_{\text{raw}} = q_{\text{exch}} - q_{\text{int}}$$

The exact feasible set of exchange deltas explainable by in-flight intents is the closed interval $[P_-, P_+]$. Projecting $\Delta_{\text{raw}}$ onto $[P_-, P_+]$ yields the exact orthogonal decomposition:
$$\Delta_{\text{explained}} = \operatorname{clip}(\Delta_{\text{raw}},\; P_-,\; P_+)$$
$$\Delta_{\text{unexplained}} = \Delta_{\text{raw}} - \Delta_{\text{explained}}$$
$$\Delta_{\text{raw}} \equiv \Delta_{\text{explained}} + \Delta_{\text{unexplained}} \quad \text{(exact Decimal identity)}$$

Given mark price $p_{\text{mark}} > 0$ for `(venue, symbol)`:
$$\text{USD}_{\text{unexplained}} = \Delta_{\text{unexplained}} \cdot p_{\text{mark}}$$

**Worked Cases:**

| Case | $q_{\text{int}}$ | $q_{\text{exch}}$ | Active Intents | $[P_-, P_+]$ | $\Delta_{\text{raw}}$ | $\Delta_{\text{explained}}$ | $\Delta_{\text{unexplained}}$ | Verdict |
|---|---:|---:|---|---:|---:|---:|---:|---|
| Clean match | `+1.0` | `+1.0` | none | `[0, 0]` | `0.0` | `0.0` | `0.0` | `MATCHED` (`OK`) |
| Full in-flight buy landed | `0.0` | `+0.5` | `buy 0.5 (intent)` | `[0, +0.5]` | `+0.5` | `+0.5` | `0.0` | `IN_FLIGHT_EXPLAINED` (`OK`) |
| Partial in-flight sell landed | `+1.0` | `+0.6` | `sell 0.5 (unknown)` | `[-0.5, 0]` | `-0.4` | `-0.4` | `0.0` | `IN_FLIGHT_EXPLAINED` (`OK`) |
| In-flight buy not landed yet | `0.0` | `0.0` | `buy 0.5 (intent)` | `[0, +0.5]` | `0.0` | `0.0` | `0.0` | `MATCHED` (`OK`) |
| Overshoot beyond intent | `0.0` | `+0.8` | `buy 0.5 (intent)` | `[0, +0.5]` | `+0.8` | `+0.5` | `+0.3` | Drift evaluated on `+0.3` |
| Wrong-side surprise fill | `0.0` | `-0.2` | `buy 0.5 (intent)` | `[0, +0.5]` | `-0.2` | `0.0` | `-0.2` | Full `-0.2` unexplained! |
| Cancelled intent (terminal) | `0.0` | `+0.5` | `buy 0.5 (cancelled)` | `[0, 0]` | `+0.5` | `0.0` | `+0.5` | Full `+0.5` unexplained! |

### 2.4 Position Tolerances & Aggregate Escalation

Default thresholds:
- **Quantity dust tolerance:** `qty_tol = 1e-6` base units. If $|\Delta_{\text{unexplained}}| \le \text{qty\_tol}$, the symbol is treated as dust/matched with zero break.
- **Per-symbol USD drift tolerance:** `usd_tol = 25.0` USD. If $|\Delta_{\text{unexplained}}| > \text{qty\_tol}$ and $|\text{USD}_{\text{unexplained}}| \le \text{usd\_tol}$, no per-symbol break is emitted, **but** $|\text{USD}_{\text{unexplained}}|$ still accumulates into portfolio aggregate drift.
- **Per-symbol critical threshold:** `critical_usd_tol = 500.0` USD.
  - `usd_tol < |USD_unexplained| <= critical_usd_tol` $\implies$ `BREAK_POSITION_DRIFT` (`WARN`).
  - `|USD_unexplained| > critical_usd_tol` $\implies$ `BREAK_POSITION_DRIFT` (`CRITICAL_HALT_RECOMMENDED`).
- **Missing mark price guard:** If $|\Delta_{\text{unexplained}}| > \text{qty\_tol}$ and no positive mark price exists for `(venue, symbol)`, emit `BREAK_POSITION_DRIFT` (`CRITICAL_HALT_RECOMMENDED`, `usd_diff=None`) rather than silently pricing the break at `$0`.
- **Portfolio aggregate unexplained drift escalation:**
  $$D_{\text{agg}} = \sum_{\substack{(v,s)\\ |\Delta_{\text{unexplained}}(v,s)| > \text{qty\_tol}}} |\Delta_{\text{unexplained}}(v,s) \cdot p_{\text{mark}}(v,s)|$$
  Whenever $D_{\text{agg}} > \text{critical\_usd\_tol}$, overall status escalates to `CRITICAL_HALT_RECOMMENDED` (emitting a portfolio-level `BREAK_POSITION_DRIFT` for `venue="ALL", symbol="PORTFOLIO"` if no individual symbol break is already `CRITICAL_HALT_RECOMMENDED`). This prevents multi-coin "death by a thousand cuts" drift from escaping a halt.

---

## 3. Canonical Break Taxonomy & Detection Rules

| Break Code | Trigger Condition | Default Tolerance | `WARN` Band | `CRITICAL_HALT_RECOMMENDED` Band |
|---|---|---|---|---|
| `BREAK_POSITION_DRIFT` | Unexplained 3-way qty & USD drift (or unpriced drift, or aggregate drift) | `qty_tol = 1e-6`, `usd_tol = $25` | `|usd| > $25` and `<= $500` | `|usd| > $500`, aggregate `> $500`, or missing mark price on drifted qty |
| `BREAK_ORPHAN_EXCHANGE_ORDER` | Exchange open order has missing `cloid`, unknown `cloid` not in `internal_orders`, or `cloid` marked terminal internally | exact `(venue, cloid)` match (case-insensitive) | notional `<= $500` or unpriced | notional `> $500` |
| `BREAK_MISSING_FILL` | Fill ID present on exchange but missing internally, present internally but missing on exchange, or matching ID with qty/price discrepancy | `qty_tol = 1e-6`, `px_rel_tol = 1e-9` | notional `<= $500` | single or aggregate missing fill notional `> $500` |
| `BREAK_DUPLICATE_FILL` | Duplicate `(venue, fill_id)` appearing $> 1$ time in `internal_fills` or `exchange_fills` | exact uniqueness per `(venue, fill_id)` | duplicated notional `<= $500` | duplicated notional `> $500` |
| `BREAK_FUNDING_MISMATCH` | Exchange settled funding USD differs from internal booked funding USD for `(venue, symbol)` | `funding_usd_tol = $1.00` | `|diff| > $1` and `<= $100` | single or aggregate `|diff| > $100` |
| `BREAK_FEE_OVERCHARGE` | Exchange fill realized fee rate exceeds expected schedule (or internal booked fee) | `fee_tol_bp = 0.25 bp` AND `fee_tol_usd = $0.001` | `0.25 < overcharge_bp <= 5.0` | `overcharge_bp > 5.0 bp` or `overcharge_usd > $500` |
| `BREAK_SHADOW_SLIPPAGE_BLOWOUT` | Live fill VWAP is worse than shadow expected VWAP on the adverse side | `warn_slip_diff_bp = 10.0 bp` | `10.0 < slip_diff_bp <= 30.0` | `slip_diff_bp > 30.0 bp` (per execution or notional-weighted mean) |
| `BREAK_PNL_RESIDUAL` | Unexplained PnL waterfall accounting residual exceeds tolerance | `residual_tol_usd = 1e-6` USD | `1e-6 < |residual| <= $100` | `|residual| > $100` |

### 3.1 Fee-Tier Overcharge Formula

For each unique exchange fill with notional $N = |q \cdot p| > 0$ and realized fee $f_{\text{usd}}$ (positive = fee paid; negative = maker rebate received, matching `apex/fund/ledger_recon.py:99`):
$$r_{\text{realized}} = \frac{f_{\text{usd}}}{N} \times 10{,}000 \text{ bp}$$
Given expected fee rate $r_{\text{expected}}$ (resolved in priority order: `(venue, symbol, liquidity)` $\to$ `(venue, symbol)` $\to$ `(venue, liquidity)` $\to$ `venue` $\to$ global liquidity default, or inferred from matching internal fill's `fee_usd` when no schedule is provided):
$$\Delta r_{\text{bp}} = r_{\text{realized}} - r_{\text{expected}}, \qquad \Delta f_{\text{usd}} = f_{\text{usd}} - N \cdot \frac{r_{\text{expected}}}{10{,}000}$$

`BREAK_FEE_OVERCHARGE` triggers iff $\Delta r_{\text{bp}} > \text{fee\_tol\_bp}$ **and** $\Delta f_{\text{usd}} > \text{fee\_tol\_usd}$. The `$0.001` USD dust floor suppresses sub-tenth-of-a-cent rounding noise while still catching a HIP-3 growth-mode deactivation (`0.9 bp -> 9.0 bp`, `+8.1 bp`) even on Hyperliquid's `$10` minimum pilot order.

### 3.2 Shadow-vs-Live Slippage Formula

Fills are grouped by deterministic match key (`cloid` / `match_id` / `fill_id` if present on both sides, else `(venue, symbol, cycle_id, side)`, else `(venue, symbol, side)`) and aggregated to quantity-weighted VWAPs $p_{\text{shadow}}, p_{\text{live}} > 0$ so partial live fills compare cleanly against a single shadow order.

For trade side $s \in \{+1 \text{ (buy)}, -1 \text{ (sell)}\}$:
$$\text{slip\_diff\_bp} = s \cdot \frac{p_{\text{live}} - p_{\text{shadow}}}{p_{\text{shadow}}} \times 10{,}000$$
$$\text{slip\_diff\_usd} = s \cdot (p_{\text{live}} - p_{\text{shadow}}) \cdot q_{\text{live}}$$

Sign convention:
- **Positive `slip_diff_bp`:** live execution was **worse** than shadow (bought higher or sold lower).
- **Negative `slip_diff_bp`:** favorable price improvement (bought lower or sold higher); never triggers a blowout.

Notional-weighted portfolio mean slippage difference across matched executions:
$$\overline{\text{slip\_diff\_bp}} = \frac{\sum_i (q_{\text{live}, i} \cdot p_{\text{shadow}, i}) \cdot \text{slip\_diff\_bp}_i}{\sum_i (q_{\text{live}, i} \cdot p_{\text{shadow}, i})}$$

---

## 4. Automatic Severity Escalation & Halt Contract

Severity forms a strict total order:
$$\text{OK (0)} < \text{WARN (1)} < \text{CRITICAL\_HALT\_RECOMMENDED (2)}$$

- **Report status:** `max(b.severity for b in breaks, default=OK)` (and across all sub-reports in `run_full_reconciliation`).
- **`halt_recommended`:** `True` iff `status == "CRITICAL_HALT_RECOMMENDED"`.
- **Operator / runner contract (`GROUND_TRUTH.md` §4):**
  - `OK`: Normal trading authorized.
  - `WARN`: Alert operator; investigate before increasing risk or capital.
  - `CRITICAL_HALT_RECOMMENDED`: Recommend immediate `HALT` on all new opening orders (`reduce_only=False`), while preserving `reduce_only=True` risk reductions, protective stops, and cancels.

---

## 5. Exact Zero-Residual PnL Attribution Identity

### 5.1 Accounting Identity

Let $E_{\text{start}}$ be start-of-period equity (USD), $E_{\text{end}}$ be end-of-period equity (USD), and $F_{\text{ext}}$ be net external capital flows (USD; **positive = deposit/inflow**, **negative = withdrawal/outflow**):
$$\text{Total Net PnL} = E_{\text{end}} - E_{\text{start}} - F_{\text{ext}}$$

> **Unified Account Note (`GROUND_TRUTH.md` §1.1):** Under Hyperliquid `userAbstraction == "unifiedAccount"`, equity is spot USDC alone (never spot USDC + perp `accountValue`). Callers supply reconciled equity figures already normalized per venue account mode.

The 8-component exact attribution identity is:
$$\text{Attributed Net PnL} = \underbrace{\text{Price Alpha} + \text{Funding/Carry} + \text{Spread Capture} + \text{Maker Rebates}}_{\text{Gross Revenue \& Carry}} - \underbrace{(\text{Taker Fees} + \text{Slippage/Impact} + \text{Borrow/Financing} + \text{Collateral Haircut/FX})}_{\text{Execution \& Financing Costs}}$$

Component sign convention:
- Additive terms (`price_alpha_usd`, `funding_carry_usd`, `spread_capture_usd`, `maker_rebates_usd`): signed USD; added with sign `+1`.
- Cost/drag terms (`taker_fees_usd`, `slippage_impact_usd`, `borrow_financing_usd`, `collateral_haircut_fx_usd`): positive cost magnitude; subtracted with sign `-1` (negative value represents a rebate/gain and adds to Net PnL via $-(-x) = +x$).

### 5.2 Residual Check & Waterfall Metrics

$$\text{residual\_usd} = \text{Total Net PnL} - \text{Attributed Net PnL}$$
$$\text{identity\_holds} \iff |\text{residual\_usd}| \le 10^{-6}\text{ USD}$$

If $|\text{residual\_usd}| > 10^{-6}$, `BREAK_PNL_RESIDUAL` is emitted (`WARN` if $\le \$100$, `CRITICAL_HALT_RECOMMENDED` if $> \$100$).

For each waterfall component $c$ with signed PnL contribution $u_c = \text{sign}_c \cdot x_c$:
- **USD contribution:** $u_c$
- **Basis points of starting equity:**
  $$\text{bps}_c = \begin{cases} \dfrac{u_c}{E_{\text{start}}} \times 10{,}000 & E_{\text{start}} > 0 \\ 0 & E_{\text{start}} \le 0 \end{cases}$$
- **Percentage share of Total Net PnL:**
  $$\text{pct\_share}_c = \begin{cases} \dfrac{u_c}{\text{Total Net PnL}} \times 100 & |\text{Total Net PnL}| > 10^{-12} \\ 0 & \text{otherwise} \end{cases}$$

All arithmetic executes in exact `Decimal` (converting float inputs via `Decimal(str(x))` to eliminate binary floating-point rounding drift) and checks `math.isfinite` before JSON emission.

---

## 6. State Transitions, Crash / Disconnect Invariants & Failure Modes (`GROUND_TRUTH.md` §0.3)

### 6.1 Crash & Disconnect Matrix (3-Way State Consistency)

| Failure Scenario | Internal Book | `SentJournal` State | Exchange State | 3-Way Reconciliation Conclusion |
|---|---|---|---|---|
| Crash before `record_intent` fsync (or torn tail) | Unchanged | Absent | Absent | `MATCHED` (`OK`); zero phantom breaks. |
| Crash after `record_intent`, before HTTP send | Unchanged | `status="intent"` | Absent | $\Delta_{\text{raw}} = 0 \in [P_-, P_+]$ $\implies$ `OK` (lookup required before resend per V02). |
| Timeout-after-accept (IOC filled, response dropped) | Unchanged | `status="unknown"` (folded with `intent` coin/side/qty) | Filled | $\Delta_{\text{raw}} = \delta \in [P_-, P_+]$ $\implies$ `IN_FLIGHT_EXPLAINED` (`OK`), zero false halt while `reconcile_unknown()` resolves. |
| Timeout-after-accept + partial IOC fill | Unchanged | `status="unknown"` | Partially filled ($\alpha \delta, \alpha \in (0,1)$) | $\Delta_{\text{raw}} = \alpha\delta \in [P_-, P_+]$ $\implies$ `IN_FLIGHT_EXPLAINED` (`OK`). |
| Intent stale past `max_intent_age_ms` | Unchanged | `status="intent"` (stale) | Filled / mismatched | Stale intent excluded $\implies$ `BREAK_POSITION_DRIFT` surfaces so stuck intents cannot mask drift indefinitely. |
| Foreign bot / manual order on same account | Unchanged | Absent | Open order / fill / position | `BREAK_ORPHAN_EXCHANGE_ORDER`, `BREAK_MISSING_FILL`, and/or `BREAK_POSITION_DRIFT`. |

### 6.2 Concurrency & Data-Integrity Failure Modes

| Failure Mode | Engine Behavior & Invariant |
|---|---|
| **Out-of-order / shuffled input lists** | All maps, sets, rows, and breaks are sorted deterministically by canonical keys; output JSON is bit-for-bit invariant to input permutation. |
| **Paginated fill boundary replays** | Duplicate `(venue, fill_id)` detected via `BREAK_DUPLICATE_FILL` and deduplicated before missing-fill comparison so downstream counts are not corrupted. |
| **Partial fills across multiple exchange trades** | Shadow-vs-live matching groups by `cloid`/`match_id` and computes exact quantity-weighted VWAP before slippage comparison. |
| **Clock domains (`GROUND_TRUTH.md` §0.2)** | Engine NEVER calls wall-clock `time.time()` or `datetime.now()`; timestamps (`as_of_ms`, `now_ms`) are strictly caller-injected. |
| **Non-finite numeric contamination (`NaN`/`Inf`/`bool`)** | Rejected immediately with `ValueError`; JSON serialization enforces `allow_nan=False`. |
| **Unknown PnL component key** | Rejected with `ValueError` so a misspelled field name cannot silently zero out a cost or hide a residual. |
| **Unattributed `"unknown"` journal record** | If a caller passes an `"unknown"` record whose prior `"intent"` row was stripped (missing `coin`/`side`/`qty`), it is recorded in `metrics["unattributed_unknown_intents"]` and cannot excuse arbitrary drift. |

---

## 7. Verification Matrix (`tests/test_ops_reconcile.py`)

Every invariant above is verified offline without network or disk side effects:
1. Clean 3-way multi-venue match (`status="OK"`, 0 breaks, including HIP-3 `xyz:` symbols and dust tolerances).
2. In-flight `SentJournal` intent full fill, partial fill, unlanded intent, raw `SentJournal` stream folding (`intent` + `unknown`), live `SentJournal` integration, overshoot, wrong-direction surprise, terminal exclusion, and stale-intent cutoff.
3. Position drift escalation: `WARN`, single-symbol `CRITICAL_HALT_RECOMMENDED`, multi-symbol aggregate `CRITICAL_HALT_RECOMMENDED`, sub-tolerance aggregate `CRITICAL_HALT_RECOMMENDED`, and missing mark price escalation.
4. Orders & fills: orphan exchange orders (unknown cloid, missing cloid, terminal-internal zombie), missing fills (exchange-only, internal-only, qty/price mismatch), duplicate fill IDs (internal & exchange), and fee-tier overcharges (maker->taker, HIP-3 growth->standard, missing rebate).
5. Funding mismatch detection (`WARN` and `CRITICAL_HALT_RECOMMENDED`).
6. Shadow-vs-live slippage blowout on both buy and sell sides, price improvement non-alarm, and partial-fill VWAP aggregation.
7. Exact zero-residual PnL attribution waterfall (with deposits/withdrawals, `Decimal` exactness, zero-equity/zero-PnL safety) plus deliberate residual injection detection (`WARN` and `CRITICAL_HALT_RECOMMENDED`).
8. Unified `run_full_reconciliation` report, executive summary, permutation-invariance determinism, strict JSON safety (`allow_nan=False`), and AST pure-stdlib static audit.
