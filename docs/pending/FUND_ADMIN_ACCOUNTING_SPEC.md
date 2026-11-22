# Institutional Fund Administration, HWM Multi-LP Share-Class NAV Accounting & Crypto Tax-Lot Specification (`fund_admin_accounting`)

> **Status:** Formal offline accounting specification in `docs/pending/`. Zero network I/O, zero disk writes by default, zero order signing or live capital actions. Addresses Audit **L-06** (CSV formula-injection neutralization) and `docs/GROUND_TRUTH.md` §0.2 exact-arithmetic mandate (`Decimal` fixed-point accounting with zero binary floating-point penny drift).

---

## 1. Scope, Clock Domains, Precision & Boundary Guarantees

This specification defines three deterministic, offline, pure-stdlib accounting engines in `apex/fund/fund_admin_accounting.py`:

1. **Multi-LP Share-Class NAV & High-Water-Mark (HWM) Performance Fee Engine (`FundAdminLedger`)** using institutional **series-of-shares** accounting.
2. **Deterministic Crypto Tax-Lot Cost-Basis & Income Ledger (`TaxLotEngine`)** supporting `FIFO`, `LIFO`, `HIFO`, and `AVG_COST` cost-basis methods, capitalized entry/exit fees, short-term vs. long-term holding classification, unrealized mark-to-market (MTM) reporting, and funding/rebate income tracking.
3. **Formula-Injection-Safe Institutional CSV Export (`safe_csv_cell`, `export_safe_csv`)** mitigating CWE-1236 / **Audit L-06** across both data rows and header cells.

### 1.1 Exact Arithmetic & Rounding Conventions

| Quantity | Type & Precision | Rule |
|---|---|---|
| All internal monetary amounts, shares, quantities, rates, cost bases | `decimal.Decimal` (28-digit working precision, `ROUND_HALF_EVEN`, stored ledger balances quantized on a $10^{-12}$ picodollar fixed grid) | Zero binary `float` arithmetic anywhere in the accounting state. Quantizing stored monetary/share postings to $10^{-12}$ inside a 28-digit `Decimal` context ensures all additions/subtractions are algebraically exact (`0` ULP residual) up to $\$10^{14}$ AUM. Any numeric input passed as `float` is converted via `Decimal(str(val))` after checking `math.isfinite`; `bool`, `NaN`, and `±Inf` are rejected with `ValueError`/`TypeError`. |
| Serialized JSON USD/quantity strings | Exact `Decimal` string (`min_dp=2`, `max_dp=8`, `ROUND_HALF_EVEN`) | Strictly JSON-safe (`json.dumps(..., allow_nan=False)` succeeds with zero raw `Decimal`/`date`/`NaN`/`Inf`). Exact cent values render cleanly to 2 decimal places (e.g., `"100000.00"`); sub-cent accruals preserve up to 8 decimal places so multi-LP summation drift remains `< 10^{-6}` USD (orders of magnitude tighter than `$0.01`). |
| Calendar & timestamps | Naive UTC `datetime.date` (`YYYY-MM-DD`) | Per `docs/GROUND_TRUTH.md`, all accounting dates are UTC dates. Timezone-aware `datetime` inputs are converted to UTC before taking `.date()`. Monotonic chronological ordering is enforced (no backdating past a previously applied valuation/accrual date). |
| Day-count convention | `ACT / 365` (`day_count_basis = 365`) | Matches 24/7 crypto market convention (`docs/GROUND_TRUTH.md` §1.2, §5). |
| External I/O | None | Zero network calls, zero disk writes by default, read-only snapshot methods (`lp_statements`, `unrealized_mtm`, `tax_summary`, `export_safe_csv`) never mutate engine state. |

---

## 2. Multi-LP Share-Class NAV & HWM Series-of-Shares Accounting

### 2.1 Share-Class Terms (`ShareClassTerms`)

A share class is parameterized by:
- $m = \text{mgmt\_fee\_ann} \in [0, 1)$: annualized management fee rate (e.g., `0.02` = 2% p.a.).
- $p = \text{perf\_fee\_pct} \in [0, 1)$: performance (incentive) fee rate (e.g., `0.20` = 20%).
- $h = \text{hurdle\_ann} \in [0, 10)$: annualized hard hurdle rate (e.g., `0.00` or `0.05` = 5% p.a.).
- $C_{\min} = \text{min\_subscription\_usd} \ge 0$: minimum cash subscription in USD.
- $D = \text{day\_count\_basis} = 365$ (positive integer).
- $P_0 = \text{initial\_nav\_per\_share} = 100.00 > 0$: par issue price per share for every newly issued series.

### 2.2 Why Series-of-Shares Accounting?

When multiple LPs subscribe on different dates at different fund NAVs—especially during drawdowns below a prior LP's High-Water Mark or mid-period gains before crystallization—pooling all LPs into a single share price without equalization causes cross-LP fee distortion ("free-ride" or double-charging).

Under **Series-of-Shares Accounting**, each subscription event $k$ by LP $i$ on date $d_0$ for cash amount $C_s \ge C_{\min}$ ($C_s > 0$) mints a dedicated share series $s$ at par NAV per share $P_0$:

$$N_s = \frac{C_s}{P_0}, \qquad G_s(d_0) = C_s, \qquad M_s^{\text{acc}}(d_0) = 0, \qquad P_s^{\text{acc}}(d_0) = 0$$

$$H_s = P_0, \qquad B_s = P_0, \qquad d_s^{\text{start}} = d_0, \qquad d_s^{\text{mgmt}} = d_0$$

where:
- $N_s$: outstanding shares in series $s$.
- $G_s$: series gross capital invested in the fund's trading portfolio (before deducting uncrystallized accrued fees).
- $M_s^{\text{acc}}$: uncrystallized accrued management fee liability for series $s$.
- $P_s^{\text{acc}}$: uncrystallized mark-to-market accrued performance fee liability for series $s$.
- $H_s$: series **High-Water Mark** per share (net). Ratchets strictly upward only at crystallization; never decreases.
- $B_s$: series period-opening Net NAV per share for the current performance/hurdle period.
- $d_s^{\text{start}}$: start date of the current performance/hurdle period.
- $d_s^{\text{mgmt}}$: last date through which management fee was accrued for series $s$.

The series Net Capital and Net NAV per share at any instant are:

$$V_s = G_s - M_s^{\text{acc}} - P_s^{\text{acc}}, \qquad v_s = \frac{V_s}{N_s} \quad (N_s > 0)$$

### 2.3 Fund-Level Balance-Sheet Conservation Invariant

Let $\mathcal{S}_{\text{active}}$ be the set of all active (unclosed) share series across all LPs. Define:

$$\text{Gross\_Fund\_NAV} = \sum_{s \in \mathcal{S}_{\text{active}}} G_s$$

$$\text{Total\_Accrued\_Fees} = \sum_{s \in \mathcal{S}_{\text{active}}} \left(M_s^{\text{acc}} + P_s^{\text{acc}}\right)$$

$$\sum_{i \in \text{LPs}} \text{LP\_Net\_Capital}_i = \sum_{s \in \mathcal{S}_{\text{active}}} V_s$$

Because $V_s = G_s - M_s^{\text{acc}} - P_s^{\text{acc}}$ for every active series $s$, the fundamental conservation identity holds **identically** at every state transition (subscription, gross return, fee accrual, crystallization, partial redemption, full redemption):

$$\sum_{i \in \text{LPs}} \text{LP\_Net\_Capital}_i + \text{Total\_Accrued\_Fees} = \text{Gross\_Fund\_NAV}$$

In exact internal `Decimal` arithmetic the residual is `Decimal("0")`; across serialized USD statements the residual is strictly $\le \text{Decimal}("0.01")$ (in practice $< 10^{-6}$ USD).

### 2.4 Gross Portfolio Return Application (`apply_gross_return`)

For a gross portfolio return $r \ge -1$ (fractional, e.g., `0.10` = `+10%`, `-0.20` = `-20%`) on date $d \ge d_{\text{last}}$:

- Every active series $s \in \mathcal{S}_{\text{active}}$ participates strictly pro-rata in the fund's gross trading return:
  $$G_s' = G_s \cdot (1 + r)$$
- By distributivity of exact `Decimal` multiplication:
  $$\text{Gross\_Fund\_NAV}' = \sum_s G_s' = (1 + r) \sum_s G_s = \text{Gross\_Fund\_NAV} \cdot (1 + r)$$
- Limited-liability solvency guards prevent negative LP net capital even in a catastrophic wipeout ($r = -1$):
  $$M_s^{\text{acc}} \leftarrow \min\left(M_s^{\text{acc}},\; G_s'\right), \qquad P_s^{\text{acc}} \leftarrow \min\left(P_s^{\text{acc}},\; \max\left(0,\; G_s' - M_s^{\text{acc}}\right)\right)$$
- Returns $r < -1$ are rejected (`ValueError`) because limited-liability LP equity cannot fall below zero.

### 2.5 Management Fee Accrual, Hurdle, HWM Performance Fee & Crystallization (`accrue_and_crystallize_fees`)

On valuation date $d \ge d_{\text{last}}$, for each active series $s$:

1. **Management Fee Accrual (Daily / Multi-Day Pro-Rata ACT/365):**
   - Elapsed days since last management-fee accrual: $\Delta t_{\text{mgmt}} = (d - d_s^{\text{mgmt}}).\text{days} \ge 0$.
   - Accrual basis (net of already-accrued management fee, floored at 0):
     $$A_s = \max\left(0,\; G_s - M_s^{\text{acc}}\right)$$
   - Incremental management fee accrual:
     $$\Delta M_s = A_s \cdot \frac{m}{D} \cdot \Delta t_{\text{mgmt}}$$
   - Updated accrued management fee (capped at $G_s$ for limited liability):
     $$M_s^{\text{acc}} \leftarrow \min\left(G_s,\; M_s^{\text{acc}} + \Delta M_s\right), \qquad d_s^{\text{mgmt}} \leftarrow d$$
   - **Idempotency:** Calling accrual multiple times on the same date gives $\Delta t_{\text{mgmt}} = 0 \implies \Delta M_s = 0$ (never double-charges).

2. **Hard Hurdle & High-Water-Mark Performance Fee Accrual (Mark-to-Market):**
   - Pre-performance-fee capital and per-share NAV:
     $$V_s^{\text{pre}} = \max\left(0,\; G_s - M_s^{\text{acc}}\right), \qquad v_s^{\text{pre}} = \frac{V_s^{\text{pre}}}{N_s}$$
   - Elapsed days in current performance period: $\Delta t_{\text{hurdle}} = (d - d_s^{\text{start}}).\text{days} \ge 0$.
   - Non-cumulative period hurdle NAV per share:
     $$U_s(d) = B_s \cdot \left(1 + h \cdot \frac{\Delta t_{\text{hurdle}}}{D}\right)$$
   - Effective performance fee threshold per share (**strictly above `max(HWM, hurdle)`**):
     $$\Theta_s(d) = \max\left(H_s,\; U_s(d)\right)$$
   - Excess profit per share strictly above threshold:
     $$E_s(d) = \max\left(0,\; v_s^{\text{pre}} - \Theta_s(d)\right)$$
   - Mark-to-market accrued performance fee:
     $$P_s^{\text{acc}} = E_s(d) \cdot N_s \cdot p$$
   - **HWM Protection Proof:**
     - If the series is in drawdown ($v_s^{\text{pre}} \le H_s$), then $v_s^{\text{pre}} \le \Theta_s(d)$, so $E_s(d) = 0$ and $P_s^{\text{acc}} = 0$.
     - If the series started at HWM ($B_s = H_s$) and recovered above $H_s$ but remains at or below $H_s (1 + h \Delta t / D)$, then $E_s(d) = 0$ and $P_s^{\text{acc}} = 0$.
     - If the series previously accrued a performance fee mid-period (`crystallize=False`) and subsequently falls back below $\Theta_s(d)$ before period close, $P_s^{\text{acc}}$ is re-marked to $0$ (no phantom performance fee on unrealized gains that evaporated before crystallization).

3. **Crystallization (when `crystallize = True`):**
   - Total fee crystallized and transferred out of the fund's trading capital to GP fee revenue/payable:
     $$F_s^{\text{cryst}} = M_s^{\text{acc}} + P_s^{\text{acc}}$$
   - State transition:
     $$G_s \leftarrow G_s - F_s^{\text{cryst}} = V_s$$
     $$M_s^{\text{cryst}} \leftarrow M_s^{\text{cryst}} + M_s^{\text{acc}}, \qquad P_s^{\text{cryst}} \leftarrow P_s^{\text{cryst}} + P_s^{\text{acc}}$$
     $$M_s^{\text{acc}} \leftarrow 0, \qquad P_s^{\text{acc}} \leftarrow 0$$
     $$v_s^{\text{post}} = \frac{G_s}{N_s}, \qquad H_s \leftarrow \max\left(H_s,\; v_s^{\text{post}}\right)$$
     $$B_s \leftarrow v_s^{\text{post}}, \qquad d_s^{\text{start}} \leftarrow d$$
   - Post-crystallization, $\text{Total\_Accrued\_Fees} = 0$ and $\sum_i \text{LP\_Net\_Capital}_i = \text{Gross\_Fund\_NAV}$, preserving exact conservation.

### 2.6 Investor Redemptions (`redeem`)

When LP $i$ redeems net USD amount $W$ (or `"FULL"` / `None` for 100% exit) on date $d \ge d_{\text{last}}$:

1. Accrue management and performance fees on all active series of LP $i$ through date $d$ (without forcing crystallization on other LPs).
2. Validate $0 < W \le V_i = \sum_{s \in \mathcal{S}_i} V_s$ (allowing a tolerance of $10^{-9}$ USD for full-redemption rounding of serialized statements; strictly rejecting larger overdrafts).
3. Relieve LP $i$'s active series **FIFO** (oldest series first). For each series $s$ contributing net redemption $w_s \in (0, V_s]$:
   - Fraction redeemed: $\alpha = w_s / V_s \in (0, 1]$ ($\alpha = 1$ for exact full series exit).
   - Pro-rata shares cancelled: $\Delta N_s = \alpha N_s$.
   - Pro-rata fees **crystallized on redemption**:
     $$\Delta M_s = \alpha M_s^{\text{acc}}, \qquad \Delta P_s = \alpha P_s^{\text{acc}}$$
   - Pro-rata gross capital exiting fund:
     $$\Delta G_s = \alpha G_s = w_s + \Delta M_s + \Delta P_s$$
   - Remaining series state (for partial redemption $\alpha < 1$):
     $$N_s' = (1 - \alpha) N_s, \quad G_s' = G_s - \Delta G_s, \quad M_s'^{\text{acc}} = M_s^{\text{acc}} - \Delta M_s, \quad P_s'^{\text{acc}} = P_s^{\text{acc}} - \Delta P_s$$
   - **Per-share invariance:** $G_s'/N_s' = G_s/N_s$, $V_s'/N_s' = V_s/N_s$, $H_s$ and $B_s$ are strictly unchanged on the remaining unredeemed slice.
   - If $\alpha = 1$, series $s$ is marked closed with zero shares, zero capital, and zero accrued fees.

---

## 3. Deterministic Crypto Tax-Lot Cost-Basis Engine (`TaxLotEngine`)

### 3.1 Acquisition Lots (`record_buy`)

Buying quantity $q > 0$ of `asset` at unit price $P \ge 0$ on UTC date $d_{\text{acq}}$ with entry fee $f_{\text{in}} \ge 0$ creates a lot $\ell$ with deterministic monotonic sequence index $k$:

$$B_\ell^{(0)} = q \cdot P + f_{\text{in}}, \qquad c_\ell = \frac{B_\ell^{(0)}}{q} = P + \frac{f_{\text{in}}}{q}$$

Entry fees are **capitalized** into the lot's cost basis $B_\ell$.

### 3.2 Disposals (`record_sell`), Lot Selection & Holding Period

Selling quantity $Q > 0$ of `asset` at unit price $P_{\text{sell}} \ge 0$ on UTC date $d_{\text{sell}}$ with exit fee $f_{\text{out}} \ge 0$:

- **Causal eligibility:** Only open lots with $\ell.\text{remaining\_qty} > 0$ and $\ell.\text{acquisition\_date} \le d_{\text{sell}}$ are eligible. If $\sum_{\text{eligible}} \ell.\text{remaining\_qty} < Q$, raise `ValueError` (never fabricate negative inventory or use future-dated lots).
- **Lot selection priority:**
  - **`FIFO`:** ascending by `(acquisition_date, acquisition_seq)`.
  - **`LIFO`:** descending by `(acquisition_date, acquisition_seq)`.
  - **`HIFO`:** descending by `unit_cost_basis`, breaking ties deterministically ascending by `(acquisition_date, acquisition_seq)`. In a rising market, HIFO consumes highest-cost lots first and strictly minimizes current realized taxable gain.
  - **`AVG_COST`:** computes pool weighted average unit cost $\bar{c} = \frac{\sum_{\text{eligible}} B_\ell}{\sum_{\text{eligible}} q_\ell}$ across all eligible open lots; relieves lot quantities in **FIFO** order for exact ST/LT holding classification; assigns disposed cost basis $Q \cdot \bar{c}$ (exact pool exhaustion when $Q = \sum q_\ell$) and re-bases remaining open lots at $\bar{c}$ so total pool basis is conserved identically.
- **Per-slice gain computation:** For each matched lot slice taking quantity $q_j$ ($\sum_j q_j = Q$):
  - Gross proceeds: $R_j^{\text{gross}} = q_j \cdot P_{\text{sell}}$.
  - Pro-rata exit fee: $f_j^{\text{out}} = f_{\text{out}} \cdot (q_j / Q)$ (final slice absorbs any 28th-digit residual so $\sum_j f_j^{\text{out}} = f_{\text{out}}$ identically).
  - Net proceeds: $R_j^{\text{net}} = R_j^{\text{gross}} - f_j^{\text{out}}$.
  - Slice cost basis: $B_j = B_\ell$ if exhausting lot $\ell$, else $B_\ell \cdot (q_j / q_\ell)$ (for `FIFO`/`LIFO`/`HIFO`), or $q_j \cdot \bar{c}$ (for `AVG_COST`).
  - Realized gain/loss:
    $$\text{Gain}_j = R_j^{\text{net}} - B_j$$
- **Short-Term vs. Long-Term Holding Classification:**
  $$\Delta d_j = (d_{\text{sell}} - d_{\text{acq},\ell}).\text{days} \ge 0$$
  $$\text{term}_j = \begin{cases} \text{"short\_term"} & \text{if } \Delta d_j \le 365 \\ \text{"long\_term"} & \text{if } \Delta d_j > 365 \end{cases}$$

### 3.3 Exact Quantity & Cost-Basis Conservation Invariants

At every point in time, for every asset $a$:

1. **Quantity conservation:**
   $$\sum_{\text{buys}(a)} q = \sum_{\text{sells}(a)} Q + \sum_{\ell \in \text{open}(a)} q_\ell$$
2. **Cost-basis conservation:**
   $$\sum_{\text{buys}(a)} \left(q \cdot P + f_{\text{in}}\right) = \sum_{\text{disposals}(a)} B_j + \sum_{\ell \in \text{open}(a)} B_\ell$$
3. **Method-invariance upon complete liquidation:** When all units of asset $a$ are sold, total lifetime realized gain $\sum \text{Gain}_j = \sum (Q \cdot P_{\text{sell}} - f_{\text{out}}) - \sum (q \cdot P + f_{\text{in}})$ is **identical** across `FIFO`, `LIFO`, `HIFO`, and `AVG_COST`.

### 3.4 Unrealized MTM & Funding/Rebate Ordinary Income Ledger

- **Unrealized MTM (`unrealized_mtm`):** For each open lot $\ell$ whose asset has a finite mark price $P_{\text{mark}} \ge 0$:
  $$\text{MV}_\ell = q_\ell \cdot P_{\text{mark}}, \qquad \text{Unrealized\_Gain}_\ell = \text{MV}_\ell - B_\ell$$
  When `as_of` is supplied, unrealized gains are also split into short-term ($\le 365\text{d}$) and long-term ($> 365\text{d}$). Assets omitted from `mark_prices` are explicitly listed in `unpriced_assets` rather than valued at zero.
- **Funding & Rebate Income Ledger (`record_funding`, `record_rebate`):**
  - Perpetual funding payments carry signed USD amounts (`> 0` received income, `< 0` paid expense).
  - Maker/fee rebates carry non-negative USD income (`>= 0`).
  - Tracked as ordinary income (`total_ordinary_income_usd = net_funding_usd + rebate_income_usd`) separately from capital-gain lot disposals.

---

## 4. Formula-Injection-Safe Institutional CSV Export (Audit L-06)

Spreadsheets (Excel, LibreOffice Calc, Google Sheets) interpret CSV cells beginning with formula trigger characters as executable formulas (CWE-1236), enabling DDE/command execution (e.g., `=cmd|'/C calc'!A0`) and data exfiltration (`@HYPERLINK(...)`).

### 4.1 Neutralization Rule (`safe_csv_cell`)

Define trigger prefix set:
$$\Sigma_{\text{danger}} = \{\texttt{'='},\; \texttt{'+'},\; \texttt{'-'},\; \texttt{'@'},\; \texttt{'\textbackslash t'},\; \texttt{'\textbackslash r'}\}$$

For any input value `val`:
1. If `val is None`: return `""`.
2. If `val` is a non-finite `float` or `Decimal` (`NaN`, `±Inf`): raise `ValueError` (never export invalid numeric sentinels into institutional statements).
3. Convert to string `s = str(val)`. If `s == ""`: return `""`.
4. If `s[0] in Σ_danger`, OR `s[0] == "\n"`, OR `s.lstrip(" \n\f\v")` begins with a character in $\Sigma_{\text{danger}}$:
   - Return `"'" + s` (single-quote literal-text prefix; prevents formula execution across Excel, Calc, and Sheets, including whitespace/newline-smuggled payloads).
5. Otherwise return `s` unchanged (note: already-sanitized strings starting with `'` are returned unchanged, making `safe_csv_cell` idempotent).

### 4.2 Safe Table Serialization (`export_safe_csv`)

- Sanitizes **both** header cells (`[safe_csv_cell(col) for col in fieldnames]`) and every row cell (`[safe_csv_cell(row.get(col, "")) for col in fieldnames]`).
- Uses Python stdlib `csv.writer` over in-memory `io.StringIO` with deterministic `lineterminator="\n"`.
- Performs **zero disk I/O** and returns the serialized CSV string directly.

---

## 5. Failure Modes, Validation & Safety Boundaries

| Failure / Attack Vector | Engine Behavior |
|---|---|
| `NaN`, `±Inf`, `bool`, or unparseable numeric input | Rejected immediately with `ValueError`/`TypeError`. |
| Subscription below `min_subscription_usd` or `<= 0` | Rejected with `ValueError`; ledger state unchanged. |
| Gross return `< -1` (`< -100%`) | Rejected with `ValueError`; limited-liability equity preserved. |
| Out-of-order / backdated event (`date < last_event_date` or selling before lot acquisition) | Rejected with `ValueError`; causal integrity preserved. |
| Over-redemption (`amount > lp_net_capital`) or overselling (`qty > open_qty`) | Rejected with `ValueError`; state unchanged. |
| Duplicate same-day fee accrual call | Idempotent (`dt = 0` adds zero mgmt fee; MTM perf fee unchanged). |
| CSV formula payloads (`=cmd|...`, `+SUM(...)`, `-1+1`, `@HYPERLINK(...)`, `\t=...`, `\r=...`, `  =...`) in rows OR headers | Prefixed with `'` via `safe_csv_cell`. |
| Live trading / network / disk writes | Completely absent; pure offline stdlib module. |
