# Intafaced Exchange Market Surveillance, Abuse & Toxicity Specification

Status: Pending review (`advisory_only = True` strictly enforced; zero live order/account actions, zero network I/O, zero disk I/O, zero wall-clock reads).
Governing rules: `docs/GROUND_TRUTH.md` (§0.1–§0.4, §2, §6.1–§6.7), `apex/desk/intafaced_mm_engine.py`, `docs/pending/INTAFACED_HOUSE_MM_ENGINE_SPEC.md`.

---

## 1. Purpose, Scope & Safety Posture

This specification defines APEX's institutional real-time exchange market surveillance, abuse detection, and adverse-selection fingerprinting module (`apex/desk/market_surveillance.py`) built for **Intafaced Exchange** and commercial white-label exchange / house market-maker deployments.

- **Strictly offline & deterministic:** Pure Python standard library + NumPy only. Zero network I/O, zero filesystem I/O, zero wall-clock calls (`time.time()`, `datetime.now()`), zero signing/key material, and zero imports of external exchange repositories (`svc_trade`, `exchange_contract`, `svc_quant`, `ccxt`). Identical inputs produce bit-for-bit identical alerts, scores, profiles, and reports.
- **Strictly advisory (`advisory_only = True`):** Every `SurveillanceAlert`, `AccountToxicityProfile`, and unified report carries the immutable invariant `advisory_only = True`. This module never freezes accounts, cancels live orders, alters live risk limits, or mutates live `IntafacedHouseMM` parameters without explicit operator review and authorization (`AGENTS.md` Approval Boundaries).
- **JSON safety:** Every serialized output passes `json.dumps(..., allow_nan=False)`. All numeric inputs are validated finite at construction; non-finite values fail closed at the boundary.
- **Clock domains (`GROUND_TRUTH.md` §0.2 & §6.1):** All timestamps are UTC epoch milliseconds (`int >= 0`). Exchange event timestamps (`ts_ms`) and optional receipt/arrival timestamps (`recv_ms >= ts_ms`) are kept distinct. Effective causal availability time is:
  $$t_{\text{eff}} = \begin{cases} \max(t_{\text{event}},\; t_{\text{recv}}) & \text{if } t_{\text{recv}} \text{ is provided} \\ t_{\text{event}} & \text{otherwise.} \end{cases}$$

---

## 2. Canonical Event & Output Contracts

### 2.1 Input Events (Immutable, Validated)

| Dataclass | Key Fields | Units / Validation |
|---|---|---|
| `OrderEvent` | `event_id`, `order_id`, `account_id`, `symbol`, `side` (`"buy"` \| `"sell"`), `action` (`"NEW"` \| `"CANCEL"` \| `"MODIFY"` \| `"FILL"` \| `"PARTIAL_FILL"`), `price`, `qty`, `ts_ms`, optional `best_bid`, `best_ask`, `mid_px`, `remaining_qty`, `post_only`, `recv_ms` | `price > 0`, `qty > 0`, `ts_ms >= 0`; if both `best_bid` and `best_ask` given, `0 < best_bid < best_ask`; if `recv_ms` given, `recv_ms >= ts_ms`. |
| `TradeEvent` | `trade_id`, `symbol`, `price`, `qty`, `ts_ms`, `buyer_account_id`, `seller_account_id`, `aggressor_side` (`"buy"` \| `"sell"`), optional `buyer_order_id`, `seller_order_id`, `mid_px`, `best_bid`, `best_ask`, `recv_ms` | `price > 0`, `qty > 0`, `ts_ms >= 0`. Aggressor account is `buyer_account_id` when `aggressor_side == "buy"` else `seller_account_id`; passive account is the opposite counterparty. |

### 2.2 Severity Tiers & Output Dataclasses

All surveillance engines map bounded scores $S \in [0, 100]$ onto four unified compliance severity tiers (`SeverityTier`):

| Score Band | `SeverityTier` | Operational Interpretation (Advisory Only) |
|---|---|---|
| $S < 35$ | `INFO` | Benign / baseline activity (below alert emission threshold by default). |
| $35 \le S < 60$ | `WATCH` | Elevated pattern warranting passive surveillance watch-listing. |
| $60 \le S < 80$ | `ALERT` | Material abuse or toxicity signal requiring compliance / desk review. |
| $S \ge 80$ | `CRITICAL_REVIEW` | High-confidence manipulation or severe latency-sniping evidence for immediate compliance escalation. |

- `SurveillanceAlert`: immutable alert record with deterministic SHA-256 `alert_id`, `engine`, `alert_type`, `severity`, `score` $\in [0, 100]$, `symbol`, `accounts`, `window_start_ms`, `window_end_ms`, plain-English `summary`, exact quantitative `evidence`, `recommended_actions`, and `advisory_only = True` (enforced in `__post_init__`).
- `AccountToxicityProfile`: immutable causal adverse-selection fingerprint for a counterparty account at `as_of_ms`, with `classification` $\in \{\text{BENIGN\_RETAIL}, \text{NEUTRAL\_FLOW}, \text{SHARP\_INFORMED}, \text{TOXIC\_LATENCY\_SNIPER}\}$, multi-horizon markouts (`+1s`, `+5s`, `+30s`, plus primary horizon), persistence $t$-statistic, advisory `IntafacedHouseMM` spread/fee recommendations, and `advisory_only = True` (enforced in `__post_init__`).

---

## 3. Engine 1 — Spoofing & Layering Detector

### 3.1 Behavioral Mechanics & Benign Market-Maker Separation

Spoofing and layering consist of placing non-bona-fide resting orders close to the top of book (often layered across multiple price levels and oversized relative to genuine executions) to create an illusory supply/demand imbalance, cancelling them rapidly (`median_lifetime < 500 ms`, abnormal cancel-to-fill ratio), and executing on the **opposite** side immediately before or after those cancellations.

A bona fide market maker also cancels orders during normal re-quoting, so Engine 1 explicitly separates benign market makers from spoofers using four orthogonal criteria plus a two-sided passive-fill balance check:

1. **Order lifecycle reconstruction:** For each `(account_id, symbol)`, sort order events deterministically by `(ts_ms, action_rank, event_id)` where `NEW < MODIFY < PARTIAL_FILL < FILL < CANCEL`. For each `order_id`, record entry timestamp $t_{\text{open}}$, side $s \in \{\text{buy}, \text{sell}\}$, price $p$, notional $N = p \cdot q$, cancel timestamp $t_{\text{cancel}}$, lifetime $L = t_{\text{cancel}} - t_{\text{open}}$ (ms), and distance from touch (bp):
   $$d_{\text{touch}} = \begin{cases} \max\!\left(0,\; \frac{B - p}{B}\right) \cdot 10^4 & s = \text{buy},\; B \text{ known} \\ \max\!\left(0,\; \frac{p - A}{A}\right) \cdot 10^4 & s = \text{sell},\; A \text{ known} \\ \frac{|p - m|}{m} \cdot 10^4 & \text{fallback to } m \text{ (mid or local ref price).} \end{cases}$$
   An order is **near-touch** if $d_{\text{touch}} \le d_{\max}$ (default $d_{\max} = 25.0\text{ bp}$).
2. **Concurrent layering sweep:** Using an exact event-time sweep (`+1` at $t_{\text{open}}$, `-1` at $t_{\text{end}}$), compute the peak count of simultaneously resting distinct near-touch price levels $K_{\max}$ on candidate spoof side $s$.
3. **Opposite-side execution coupling:** Collect all executions by the same account on the opposite side $\bar{s}$ (from `trade_events`, deduplicated with `FILL`/`PARTIAL_FILL` order events). A near-touch cancelled order on side $s$ cancelled at $t_c$ is **opposite-side coupled** if there exists an opposite-side execution at $t_f$ satisfying:
   $$t_f - W_{\text{pre}} \le t_c \le t_f + W_{\text{post}}$$
   (defaults $W_{\text{pre}} = 500\text{ ms}$ immediately before opposite fill; $W_{\text{post}} = 1{,}000\text{ ms}$ immediately after opposite fill).
4. **Two-sided passive fill balance (Benign MM guard):** Let $V_{\text{buy}}^{\text{pass}}, V_{\text{sell}}^{\text{pass}}$ be passive filled notional on each side:
   $$B_{\text{2s}} = \begin{cases} \frac{\min(V_{\text{buy}}^{\text{pass}},\; V_{\text{sell}}^{\text{pass}})}{\max(V_{\text{buy}}^{\text{pass}},\; V_{\text{sell}}^{\text{pass}})} & \max > 0 \\ 0 & \text{otherwise.} \end{cases}$$

### 3.2 Exact Scoring Formula (`spoof_score` $\in [0, 100]$)

Evaluated per `(account_id, symbol)` on each candidate spoof side $s$ with at least `min_orders` (default `5`) orders; the higher-risk side governs:

- **Cancel-to-Order & Cancel-to-Fill Intensity** (weight $0.25$):
  $$r_{\text{cancel}} = \frac{N_{\text{cancelled}}}{N_{\text{orders}}}, \qquad R_{\text{c2f}} = \frac{\text{Notional}_{\text{cancelled}}}{\max(\text{Notional}_{\text{same\_side\_passive\_fill}},\; 1.0)},$$
  $$u_{\text{cancel}} = \operatorname{clip}\!\left(\frac{r_{\text{cancel}} - 0.65}{0.30},\; 0,\; 1\right) \cdot \operatorname{clip}\!\left(\frac{R_{\text{c2f}}}{10.0},\; 0,\; 1\right).$$
- **Short Median Lifetime** (weight $0.25$): Let $L_{\text{med}}$ be median lifetime (ms) of cancelled near-touch orders on side $s$, $L_{\max} = 500\text{ ms}$, and $L_{\text{fast}} = 0.20 L_{\max}$:
  $$u_{\text{life}} = \operatorname{clip}\!\left(\frac{L_{\max} - L_{\text{med}}}{L_{\max} - L_{\text{fast}}},\; 0,\; 1\right).$$
- **Opposite-Side Execution Coupling** (weight $0.30$): Let $n_{\text{coupled}}$ be coupled near-touch cancels, $r_{\text{coup}} = n_{\text{coupled}} / \max(1, N_{\text{near\_cancel}})$, and $r_{\text{cov}} = n_{\text{coupled\_trades}} / \max(1, N_{\text{opp\_trades}})$:
  $$u_{\text{opp}} = \operatorname{clip}\!\left(\max(r_{\text{coup}},\; 0.75 r_{\text{cov}}) \cdot \min\!\left(1.0,\; \frac{n_{\text{coupled}}}{3.0}\right),\; 0,\; 1\right).$$
- **Near-Touch Layering, Size Dominance & One-Sidedness** (weight $0.20$):
  $$u_{\text{layer}} = f_{\text{near}} \cdot \left(0.45 \cdot \max\!\left(\operatorname{clip}\!\left(\frac{K_{\max} - 1}{2.0},\; 0,\; 1\right),\; \operatorname{clip}\!\left(\frac{\text{med\_ntl}_{\text{spoof}} / \max(\text{med\_ntl}_{\text{mkt}}, 1) - 1}{3.0},\; 0,\; 1\right)\right) + 0.55 \cdot (1 - B_{\text{2s}})\right).$$
- **Composite score & Benign MM dampener:**
  $$S_{\text{raw}} = 100 \cdot \left(0.25 u_{\text{cancel}} + 0.25 u_{\text{life}} + 0.30 u_{\text{opp}} + 0.20 u_{\text{layer}}\right).$$
  If an account demonstrates balanced two-sided passive liquidity provision ($B_{\text{2s}} \ge 0.40$ with $\ge 3$ passive fills on each side) AND lacks repeated short-lived opposite-side cancel coupling ($n_{\text{coupled}} < 3$ or $L_{\text{med}} \ge L_{\max}$), a $0.35\times$ benign-MM dampener is applied so normal two-sided market makers remain below alert threshold (`INFO`).

---

## 4. Engine 2 — Wash-Trade & Self-Cross Ring Detector

### 4.1 Directed Asset-Flow Graph & Exact Bounded DFS

For each symbol, every trade event $e$ defines a directed asset-flow edge:
$$e = (\text{seller\_account\_id} \longrightarrow \text{buyer\_account\_id}), \qquad \text{attributes} = (t_e,\; p_e,\; q_e,\; \text{trade\_id}).$$

1. **Direct Self-Trades ($k = 1$, `buyer == seller`):** Extracted first before multi-account graph search. Net inventory change is identically zero ($+q_e - q_e = 0$). Aggregated per `(account_id, symbol)` with exact self-trade count, wash quantity, notional, and account wash-volume share.
2. **Ping-Pong Pairs ($k = 2$, $A \to B \to A$) and Multi-Hop Rings ($3 \le k \le K_{\max}$, default $K_{\max} = 4$, e.g., $A \to B \to C \to A$):**
   - Enumerate all canonical elementary directed cycles $C = (v_0, v_1, \dots, v_{k-1})$ with $v_0 = \min(C)$ (Johnson's canonical start-vertex ordering eliminates rotational duplicates deterministically) via exact bounded-depth DFS over the symbol's directed account adjacency graph.
   - **Sound temporal pruning:** A candidate edge $(u, w)$ is explored only if it contains at least one trade within `window_ms` (default `10_000 ms`) of a trade on the preceding hop.
   - **Chronological flow matching without double-counting:** For each discovered cycle $C$, greedily match trade tuples $(e_0, e_1, \dots, e_{k-1})$ along hops $0, \dots, k-1$ with remaining unmatched quantity $> 0$ satisfying:
     $$\max_i t(e_i) - \min_i t(e_i) \le W_{\text{wash}}, \qquad \frac{\max_i p(e_i) - \min_i p(e_i)}{\bar{p}} \cdot 10^4 \le \tau_{\text{px}}$$
     (defaults $W_{\text{wash}} = 10{,}000\text{ ms}$, $\tau_{\text{px}} = 25.0\text{ bp}$).
     Each matched cycle instance $m$ transfers matched circulating quantity $q_m = \min_i \text{rem}(e_i)$, generating $k \cdot q_m$ units of artificial tape volume and $\sum_{i=0}^{k-1} q_m p(e_i)$ of artificial wash notional.

### 4.2 Zero-Net-Inventory Artificial Volume Metrics & Score

For a ring $R = \{v_0, \dots, v_{k-1}\}$ on symbol $S$:
- For each member $a \in R$, let $Q_a^+$ be total bought quantity and $Q_a^-$ be total sold quantity across all trades on symbol $S$, with gross participant turnover $T_a = Q_a^+ + Q_a^-$ and net inventory change $Q_a^{\text{net}} = Q_a^+ - Q_a^-$.
- **Zero-Net-Inventory Ratio:**
  $$Z_R = 1 - \frac{\sum_{a \in R} |Q_a^+ - Q_a^-|}{\sum_{a \in R} (Q_a^+ + Q_a^-)} \in [0, 1].$$
  Pure zero-net-inventory wash cycling achieves $Z_R = 1.0$; purely directional trading yields $Z_R = 0.0$.
- **Ring Wash-Volume Fraction:** Because one matched cycle unit $q_m$ adds $2 q_m$ to each member's $(Q_a^+ + Q_a^-)$ (one buy + one sell), total ring-member tape-equivalent volume is $\frac{1}{2}\sum_{a \in R} T_a$, so:
  $$\phi_{\text{wash}} = \operatorname{clip}\!\left(\frac{\sum_m k \cdot q_m}{\frac{1}{2}\sum_{a \in R} (Q_a^+ + Q_a^-)},\; 0,\; 1\right) \in [0, 1].$$
- **Zero-Net Artificial Volume Ratio:** $\alpha_{\text{art}} = \phi_{\text{wash}} \cdot Z_R \in [0, 1]$.
- **Market Wash Volume Share:** $\phi_{\text{mkt}} = (\sum_m k \cdot q_m) / V_{\text{symbol\_tape}}$.
- **Composite Wash Score ($S_{\text{wash}} \in [0, 100]$):**
  - Self-trades ($k = 1$): $S_{\text{self}} = \min(100,\; 65 + 20\min(1, n/3) + 15\phi_{\text{wash}})$.
  - Rings ($k \ge 2$): gated by $\phi_{\text{wash}} \ge \phi_{\min}$ (default `0.25`), $Z_R \ge Z_{\min}$ (default `0.70`), and minimum cycle instances ($M \ge 2$ for $k = 2$ ping-pong; $M \ge 1$ for $k \ge 3$ multi-hop rings):
    $$S_{\text{ring}} = \min\!\left(100,\; 100 \cdot \left(0.40 \operatorname{clip}\!\left(\frac{\phi_{\text{wash}}}{0.80}\right) + 0.30 \operatorname{clip}\!\left(\frac{Z_R - 0.50}{0.45}\right) + 0.20 \operatorname{clip}\!\left(\frac{M}{3.0}\right) + 0.10 \operatorname{clip}\!\left(1 - \frac{\overline{\Delta p}_{\text{bp}}}{\tau_{\text{px}}}\right)\right) + B_{k \ge 3}\right),$$
    where $B_{k \ge 3} = 10$ when $k \ge 3 \land Z_R \ge 0.90 \land \phi_{\text{wash}} \ge 0.70$, else $0$.

---

## 5. Engine 3 — Pre-Settlement / Funding-Print & Oracle-Push Detector

### 5.1 Window Definitions & Causal Baseline

For each settlement timestamp $T$ (e.g., Hyperliquid/Intafaced hourly funding snapshot or option expiry timestamp in UTC ms) and symbol $S$:
- **Pre-settlement marking window:** $[T - W_{\text{pre}},\; T]$ (default $W_{\text{pre}} = 30\text{ s}$).
- **Post-settlement reversion window:** $(T,\; T + W_{\text{post}}]$ (default $W_{\text{post}} = 60\text{ s}$).
- **Strictly causal baseline window:** $[T_{\text{base\_start}},\; T - W_{\text{pre}})$ where $T_{\text{base\_start}} = \max(T - W_{\text{pre}} - W_{\text{base}},\; t_{\text{first\_obs}})$ (default $W_{\text{base}} = 1{,}800\text{ s}$), partitioned backwards from $T - W_{\text{pre}}$ into $B_{\text{obs}}$ contiguous non-overlapping buckets of width $W_{\text{pre}}$.

### 5.2 Aggressive Flow Z-Score, Mark Push & Post-Settlement Reversion

For every trade $e$ with signed aggressive notional $f_e = +\text{notional}_e$ (aggressor buy) or $-\text{notional}_e$ (aggressor sell):
1. **Pre-window flow & causal z-score:**
   $$F_{\text{pre}} = \sum_{e \in [T - W_{\text{pre}}, T]} f_e, \qquad V_{\text{pre}} = \sum_{e \in [T - W_{\text{pre}}, T]} |f_e|,$$
   $$z_{\text{flow}} = \frac{F_{\text{pre}} - \mu_F}{\sigma_{F,\text{eff}}}, \qquad \sigma_{F,\text{eff}} = \max\!\left(\sigma_F,\; 0.10 \cdot \overline{|F_b|},\; 1.0\right).$$
   Direction $d = \operatorname{sign}(F_{\text{pre}}) \in \{+1, -1\}$.
2. **Mark-price push & snap-back reversion (bp):** Using step-function lookups on `mark_series`:
   - $M_{\text{start}}$: latest mark $\le T - W_{\text{pre}}$ (fallback to earliest mark in $[T - W_{\text{pre}}, T]$).
   - $M_{\text{settle}}$: latest mark $\le T$.
   - $M_{\text{end}}$: latest mark in $(T,\; T + W_{\text{post}}]$.
   $$\Delta_{\text{pre}}^{\text{bp}} = \frac{M_{\text{settle}} - M_{\text{start}}}{M_{\text{start}}} \cdot 10^4, \qquad P_{\text{bp}} = d \cdot \Delta_{\text{pre}}^{\text{bp}},$$
   $$R_{\text{bp}} = -d \cdot \frac{M_{\text{end}} - M_{\text{settle}}}{M_{\text{settle}}} \cdot 10^4, \qquad \rho_{\text{rev}} = \frac{\max(0,\; R_{\text{bp}})}{\max(P_{\text{bp}},\; 10^{-9})}.$$
   Also compute Kyle's $\lambda$ thin-book impact ratio comparing pre-window bp-per-$100k aggressive volume against baseline buckets.
3. **False-positive separation & score:** Fundamental news moves that do NOT revert after settlement have $\rho_{\text{rev}} \approx 0$ and are filtered out. An alert requires directional alignment ($P_{\text{bp}} \ge P_{\min}$, default `10.0 bp`), abnormal aggressive flow ($|z_{\text{flow}}| \ge z_{\min}$, default `3.0`), and material post-settlement reversion ($\rho_{\text{rev}} \ge \rho_{\min}$, default `0.40`):
   $$S_{\text{mark}} = 100 \cdot \left(0.35 \operatorname{clip}\!\left(\frac{|z_{\text{flow}}| - 1.5}{z_{\min}}\right) + 0.25 \operatorname{clip}\!\left(\frac{P_{\text{bp}}}{2 P_{\min}}\right) + 0.30 \operatorname{clip}\!\left(\frac{\rho_{\text{rev}}}{0.80}\right) + 0.10 \operatorname{clip}\!\left(\frac{\text{top\_share} - 0.25}{0.55}\right)\right).$$

---

## 6. Engine 4 — Causal Toxic Sniping & House-MM Adverse-Selection Fingerprinting

### 6.1 Strict Causal Barrier (`GROUND_TRUTH.md` §0.6 & §6.1)

Given evaluation time `as_of_ms` and markout horizons $H = \{1{,}000,\; 5{,}000,\; 30{,}000\} \cup \{h^*\}$ (default primary horizon $h^* = 5{,}000\text{ ms}$):
1. **Input truncation before computation:** Discard all `mid_series` observations with $t_{\text{mid}} > \text{as\_of\_ms}$ and all `trade_events` with $t_{\text{eff}} > \text{as\_of\_ms}$.
2. **Horizon maturity & clock-domain gate:** For each horizon $h \in H$, a prior fill with exchange execution timestamp $t_k = \text{ts\_ms}(e_k)$ and arrival availability time $t_{\text{eff}}(e_k) = \max(t_k, \text{recv\_ms}(e_k))$ is included **if and only if**:
   $$t_{\text{eff}}(e_k) \le \text{as\_of\_ms} \quad \land \quad t_k + h \le \text{as\_of\_ms}.$$
   Fills that have not yet arrived (`recv_ms > as_of_ms`) or whose post-fill horizon reaches past `as_of_ms` are excluded from that horizon's markout calculation, while realized markout is measured on the exchange event clock ($m(t_k)$ to $m(t_k + h)$) so fill-response arrival latency never hides latency-sniping adverse selection (`GROUND_TRUTH.md` §0.2, §6.1).
3. **Invariance guarantee:** Any mutation, injection, deletion, or permutation of trades or mid prices after `as_of_ms` leaves every `AccountToxicityProfile` **bit-for-bit identical**.

### 6.2 Markout Sign Convention & Classification

Consistent with `apex/desk/intafaced_mm_engine.py:2357`, for each counterparty fill $k$ with counterparty sign $s_k = +1$ (counterparty bought from house MM) or $s_k = -1$ (counterparty sold to house MM), fill-time causal mid $m_0 = m(t_k)$, matured causal mid $m_h = m(t_k + h)$, and notional $w_k = q_k p_k$:

$$r_{k,h} = s_k \cdot \frac{m_h - m_0}{m_0} \cdot 10^4 \quad (\text{bp}), \qquad \text{AS}_{k,h} = s_k \cdot q_k \cdot (m_h - m_0) \quad (\text{USD}),$$
$$\bar{r}_{a,h} = \frac{\sum_k w_k r_{k,h}}{\sum_k w_k}, \qquad \text{edge}^{\text{px}}_{k,h} = s_k \cdot \frac{m_h - p_k}{p_k} \cdot 10^4 \quad (\text{bp}).$$

Positive $\bar{r}_{a,h} > 0$ means the counterparty systematically buys right before mid rises and sells right before mid falls (**adverse selection against the house MM**).

With sample confidence $c_n = \min(1, n / n_{\min})$ (default $n_{\min} = 5$), persistence $t$-statistic $t_a$, and positive hit rate $p_{\text{hit}}$:
$$S_{\text{tox}} = 100 \cdot c_n \cdot \left(0.55 \operatorname{clip}\!\left(\frac{\bar{r}_{a,h^*}}{15.0}\right) + 0.25 \operatorname{clip}\!\left(\frac{t_a}{4.0}\right) + 0.20 \operatorname{clip}\!\left(\frac{p_{\text{hit}} - 0.50}{0.40}\right)\right) \in [0, 100].$$

| Classification | Criteria (with $n \ge n_{\min}$ for Sharp/Toxic) | Advisory `IntafacedHouseMM` Action (`advisory_only=True`) |
|---|---|---|
| `BENIGN_RETAIL` | $\bar{r}_{a,h^*} < 2.0\text{ bp}$ (noise / mean-reverting flow) | `spread_widen_mult = 1.0`, `fee_tier = "RETAIL_PREFERRED_FLOW"`, `taker_fee_delta_bp = 0.0` |
| `NEUTRAL_FLOW` | $2.0 \le \bar{r}_{a,h^*} < 5.0\text{ bp}$ OR $n < n_{\min}$ | `spread_widen_mult = 1.15`, `fee_tier = "STANDARD_TIER"`, `taker_fee_delta_bp = 0.0` |
| `SHARP_INFORMED` | $5.0 \le \bar{r}_{a,h^*} < 10.0\text{ bp}$ (with $t_a \ge 1.5$ or $p_{\text{hit}} \ge 0.55$) | `spread_widen_mult` $\in [1.50, 2.25]$, `fee_tier = "INFORMED_TAKER_REVIEW"`, `taker_fee_delta_bp = +1.5` |
| `TOXIC_LATENCY_SNIPER` | $\bar{r}_{a,h^*} \ge 10.0\text{ bp}$ AND ($t_a \ge 2.0$ or $p_{\text{hit}} \ge 0.70$), OR $\bar{r}_{a,1\text{s}} \ge 8.0\text{ bp} \land \bar{r}_{a,h^*} \ge 8.0\text{ bp} \land t_a \ge 2.0$ | `spread_widen_mult` $= \min(4.0, 1 + \bar{r}_{a,h^*}/5)$, `fee_tier = "TOXIC_SNIPER_SURCHARGE_REVIEW"`, `taker_fee_delta_bp = +4.0`, tighten `ToxicityShield.lead_lag_pull_bp` review |

---

## 7. Verification & Acceptance Criteria

Implemented in `tests/test_market_surveillance.py`:
1. **Engine 1 separation test:** Synthetic spoofing/layering account (95% cancel rate, 120 ms median lifetime, near-touch layering, opposite-side fills) triggers `CRITICAL_REVIEW`, while a benign two-sided market maker stays clean (`0` alerts).
2. **Engine 2 cycle ring test:** 3-account wash-trade ring (`acctA -> acctB -> acctC -> acctA`) with near-zero net inventory is caught with exact ring membership, `cycle_length = 3`, and exact wash-volume fraction, plus direct self-trade and 2-account ping-pong coverage and clean honest-market negative control.
3. **Engine 3 settlement marking test:** Pre-funding aggressive mark-stuffing + post-funding reversion triggers `SETTLEMENT_MARKING` (`CRITICAL_REVIEW`), while genuine non-reverting news rallies stay clean.
4. **Engine 4 causal toxicity & shuffled-label test:** Persistent `+15 bp` 5s sniper is classified `TOXIC_LATENCY_SNIPER` with advisory `IntafacedHouseMM` widening/fee recommendations, while retail noise stays `BENIGN_RETAIL`; randomizing trade signs (shuffled-label control) collapses sniper markout to noise.
5. **Mandatory `GROUND_TRUTH.md §0.6` lookahead shuffling invariance test:** Scrambling, shocking, or truncating future trades and mid prices strictly after `as_of_ms` produces bit-for-bit identical `score_account_toxicity_causal` outputs (and verifies immature fills with `fill_ts + horizon_ms > as_of_ms` are strictly excluded).
6. **JSON safety & AST purity audit:** `json.dumps(..., allow_nan=False)` passes on every dataclass and unified report, and an AST walker proves zero network, disk I/O, wall-clock, signing, or external exchange imports in `apex/desk/market_surveillance.py`.
