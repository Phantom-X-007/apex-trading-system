# Intafaced Exchange Market-Maker Adapter & Simulator Specification

Status: Pending review (`order_path = "paper"` default; live mode strictly OFF).
Governing rules: `docs/GROUND_TRUTH.md` (§0.1–§0.3, §4, §6), `apex/desk/venue_spine.py` (`MultiVenueAdapter`, `SentJournal`, `VenueHealth`, `CrossVenueRiskBook`), and `docs/INTAFACED_APEX.md` (§4–§7).

## 1. Purpose, Boundary & Safety Posture

Intafaced Exchange (`svc-trade`, `exchange-contract`, `svc-quant`) lives in a separate repository. APEX **never** imports external Intafaced packages, holds **zero** live URLs, wallets, or private keys in this module, and interacts with Intafaced strictly through an abstract `IntafacedTransport` Protocol wrapped by `IntafacedVenueAdapter(MultiVenueAdapter)`.

- **Default mode (`order_path = "paper"`):** Every instance boots in paper mode against a deterministic in-memory `FakeIntafacedExchange` (or another explicitly non-live transport). Enabling `order_path = "live"` raises `PermissionError` unless `allow_live=True` is explicitly supplied, and paper mode refuses any transport marked `is_live = True`.
- **Governance & conflict gates (not waived by code):** Per `docs/INTAFACED_APEX.md` (§5 R7–R8, §6 C1–C7, §7 L1–L9), house counterparty quoting and hedging remain strictly offline/paper until custody posture, customer disclosures, legal counsel sign-offs, and explicit owner authorization are in place.
- **Clock domains (never mixed, `GROUND_TRUTH` §0.2):**
  1. `event_ms` — exchange event timestamp attached to orderbook snapshots, fills, and receipts.
  2. `recv_ms` — adapter receipt timestamp sampled via injectable `clock_fn`.
  3. `local_ms` — local journal write timestamp.
  Freshness checks compare `recv_ms - event_ms` against `max_book_age_ms` (assuming synchronized clocks per `GROUND_TRUTH` §0.2; negative skew or excessive age degrades health).
- **Fixed-point boundary (`GROUND_TRUTH` §0.2):** All prices and quantities crossing the transport boundary are quantized via `Decimal` integer-tick / integer-lot arithmetic (`round_price_to_tick`, `round_qty_to_lot`). The simulator rejects off-tick prices and off-lot quantities so rounding bugs cannot hide.

---

## 2. State Transitions & Invariants Under Crash / Disconnect (`GROUND_TRUTH` §0.3.1)

### 2.1 Order Lifecycle States

Each order is identified by a deterministic client order ID (`cloid`). Local state lives in the append-only `SentJournal` (JSONL with `flush()` + `os.fsync()`), while exchange truth lives on `IntafacedTransport`.

```text
NEW
 │  1. Health gate: may_send_in_health(health, reduce_only)
 │  2. Journal gate: can_submit("intafaced", cloid)
 │  3. Fixed-point tick/lot quantization
 │  4. Durable write: SentJournal.record_intent(...) + fsync
 ▼
INTENT_PERSISTED  ──(transport raises timeout/disconnect/429)──► UNKNOWN
 │                                                                 │
 │ (transport returns receipt)                                     │ reconcile_unknown()
 ▼                                                                 │ calls lookup(cloid)
OPEN ◄─────────────────────────────────────────────────────────────┤
 │  ├── partial fill(s) (status stays OPEN, filled_qty grows)      │
 │  ├── full fill ─────────────────────────► FILLED ◄──────────────┤
 │  ├── cancel() (remaining = 0) ──────────► CANCELLED ◄───────────┤
 │  └── exchange reject (ALO/lot/margin) ──► REJECTED ◄────────────┤
 └─────────────────────────────────────────► NOT_FOUND ◄───────────┘ (crash before wire send)
```

### 2.2 Crash & Disconnect Recovery Matrix

| Failure Point | On Disk (`SentJournal`) | On Exchange | Next-Pass Action | Next-Pass Conclusion |
|---|---|---|---|---|
| Crash before `record_intent` fsync | No record (or torn line ignored on read) | Order absent | Same `(cycle_id, coin, leg)` encodes same `cloid`; `can_submit` returns `True` | Clean single submission |
| Crash after `record_intent` fsync, before wire send | `status="intent"` | Order absent (`not_found`) | `submit` refuses (`unknown_outcome_lookup_required`); `reconcile_unknown()` calls `lookup(cloid)` -> `not_found` | Marked `not_found`; retry MUST use a new `leg` suffix |
| Timeout/disconnect after wire accept, before response | `status="intent"` or `"unknown"` | Order `open` or `filled` | Blind resend REFUSED; `reconcile_unknown()` calls `lookup(cloid)` -> real status + `filled_qty` + `avg_px` | Journal updated; inventory synced; **zero double fills** |
| Crash after response received, before `record_outcome` | `status="intent"` | Order `open` or `filled` | Boot loads pending intents into `_boot_pending_cloids`; refuses resend until `reconcile_unknown()` resolves | Journal converges to exchange state |
| Disconnect during `cancel(cloid)` | `status="open"` | Either `cancelled`, `open`, or `filled` (filled in flight) | Call `lookup(cloid)` + `fills(since_ms)` before updating inventory or re-quoting | Never assumes cancel freed full size |
| Torn tail line in `SentJournal` | Partial line lacking `\n` or invalid JSON | Order may be `open` or `filled` | `SentJournal.latest_by_id()` skips torn tail; startup scans `open_orders()` + `fills(since_ms)` | Unknown own-prefix orders are backfilled; foreign-prefix orders trigger `HALTED` |

### 2.3 Hard Invariants

- **I1 (Pre-Send Durability):** No order reaches `IntafacedTransport.place_order` before `SentJournal.record_intent` has flushed and `fsync`ed to disk.
- **I2 (Lookup-Before-Resend):** Any `cloid` whose latest journal state is `intent` or `unknown` (including intents persisted before a restart) is strictly refused for submission until `reconcile_unknown()` resolves it via `lookup(cloid)`.
- **I3 (Single-Fill Idempotency):** Both journal gating and exchange-side `cloid` deduplication guarantee that retrying after an ambiguous timeout cannot produce a double fill.
- **I4 (Reduction-Always-Allowed):** `VenueHealth.DEGRADED` and `VenueHealth.HALTED` block every opening order (`reduce_only=False`), but **never** block `reduce_only=True` orders, `cancel()`, `halt()`, or `flatten()`.
- **I5 (Touch-Safe Post-Only ALO):** Every resting maker quote satisfies `bid <= best_ask - tick_size`, `ask >= best_bid + tick_size`, and `bid < ask` after exact Decimal tick rounding.
- **I6 (No Live Leakage):** Default `order_path == "paper"`. Live submission requires explicit `allow_live=True` and a live transport; paper mode rejects live transports.
- **I7 (Causal Purity):** `IntafacedHouseMM.compute_quotes` and `external_hedge_plan` are pure functions of inputs available at time `t` (no future lookahead, no I/O, no wall-clock reads).

---

## 3. Concurrency & Failure Modes (`GROUND_TRUTH` §0.3.2)

| Failure Mode | Detection | Immediate Reaction | Recovery Contract |
|---|---|---|---|
| **Sequence gaps** | Incoming `book.seq` or event `seq` satisfies `seq > last_seq + 1` or `seq < last_seq` | Transition to `VenueHealth.DEGRADED`; block new opening quotes | Call `resync()` (fresh `get_book` + `open_orders` + `fills` + `reconcile_unknown`); restore `UP` only once contiguous sequence and fresh book confirmed |
| **Out-of-order fills** | `list_fills()` yields fills with non-monotonic `event_ms` or `seq`, or replays prior fills | Deduplicate strictly by unique `fill_id` in `_seen_fill_ids`; process only unseen fills | Inventory and spread capture metrics are order-invariant under fill permutation and replay |
| **Partial fills during cancel/replace** | `cancel(cloid)` returns `filled_qty > 0` or `already_filled`, or `fills()` shows fills prior to cancel ack | Apply confirmed fills first; recompute inventory before computing replacement quotes | Replacement order MUST use a new `leg` suffix (new `cloid`) sized to updated inventory |
| **Stale / crossed book** | `recv_ms - book.event_ms > max_book_age_ms`, or `best_bid <= 0`, `best_ask <= 0`, or `best_bid >= best_ask` | Transition to `VenueHealth.DEGRADED`; pull active resting quotes; refuse openings | Restore `UP` only after fresh, uncrossed book arrives and `recover()` passes |
| **HTTP 429 / rate-limit throttling** | Transport raises `RateLimitError` | Transition to `VenueHealth.DEGRADED`, record backoff window, pause openings while reserving quota for cancels and `reduce_only` closes | Resume only after backoff expires and `ping()` + `resync()` succeed |
| **Torn journal file** | Trailing partial line without `\n` or corrupt JSON | `SentJournal.latest_by_id()` ignores torn tail; startup reconciles against exchange `open_orders()` and `fills()` | Backfill confirmed `ifx-` orders into journal; halt if unaccounted state remains |
| **Second loop / foreign fill** | Exchange reports an open order or fill whose `cloid` lacks the `ifx-` desk prefix or does not exist in `SentJournal` | Transition immediately to `VenueHealth.HALTED`; cancel own resting quotes; flag `foreign_fill_detected` | Requires manual operator inspection and explicit recovery |

---

## 4. Cloid Idempotency Schema

Every client order ID emitted by `IntafacedVenueAdapter` conforms to:

- **Regex:** `^ifx-[0-9a-f]{32}$` (exact length `36`).
- **Derivation:**
  ```text
  cloid = "ifx-" + sha256(f"intafaced|{cycle_id}|{coin}|{leg}".encode("utf-8")).hexdigest()[:32]
  ```
- **Leg naming convention:**
  - Resting maker quotes: `leg = "bid-<rev>"` / `"ask-<rev>"` (every cancel/replace increments `<rev>`).
  - Risk-reducing unwinds / flattens: `leg = "reduce-<rev>"` / `"flatten-<rev>"`.
- **Uniqueness contract (`cloid_uniqueness = "account"`):**
  - Exchange deduplicates repeated `cloid`s by returning the original order record without re-matching.
  - Journal refuses reusing any `cloid` already in `intent`, `unknown`, `open`, `filled`, `rejected`, `cancelled`, or `not_found` — callers must advance `leg` for any legitimate new order attempt after a confirmed terminal close.

---

## 5. Mathematical Specification (`GROUND_TRUTH` §6.6)

### 5.1 Avellaneda-Stoikov Quoting Engine (`IntafacedHouseMM.compute_quotes`)

Inputs at decision time $t$:
- $s = \text{mid} > 0$: internal Intafaced mid price (quote currency per base unit).
- $s_{\text{ext}} = \text{external\_mid} > 0$: reference mid from primary external price-discovery venue (e.g., Hyperliquid). Defaults to $s$ if `None`.
- $\sigma \ge 0$: price volatility in quote currency per $\sqrt{\tau}$ (default horizon $\tau = 1$).
- $q = \text{inventory}$: signed house inventory in base units ($q > 0$ house long, $q < 0$ house short).
- $Q_{\max} = \text{max\_inventory} > 0$: maximum absolute inventory band.
- $\gamma > 0$: inventory risk aversion; $\kappa > 0$: order arrival intensity decay.
- $\theta = \text{toxic\_score} \ge 0$: causal informed-flow toxicity score; $\theta_{\text{cut}} = \text{toxic\_cutoff} > 0$ (default `0.75`).
- $f_{\text{bp}} = \text{fee\_bp}$: maker fee in basis points (positive = fee, negative = rebate).
- $\Delta = \text{tick\_size} > 0$: minimum price increment.

Formulas:
1. **Toxicity pullback:** If $\theta \ge \theta_{\text{cut}}$ or $\theta$ is non-finite, pull both sides (`bid = None`, `ask = None`, `toxic_halted = True`).
2. **External-mid anchor & basis pad:**
   $$b = s_{\text{ext}} - s, \qquad s_0 = s + w_{\text{ext}} \cdot b, \qquad \delta_{\text{basis}} = c_{\text{basis}} \cdot |b|$$
   (When $s_{\text{ext}} = s$, $s_0 = s$ and $\delta_{\text{basis}} = 0$ identically.)
3. **Reservation price with inventory-skew clamp:**
   $$q_c = \operatorname{clip}(q, -Q_{\max}, Q_{\max}), \qquad \text{skew}_{\text{raw}} = q_c \cdot \gamma \cdot \sigma^2 \cdot \tau$$
   $$\text{skew} = \operatorname{clip}\!\left(\text{skew}_{\text{raw}},\; -\alpha_{\text{skew}} s_0,\; +\alpha_{\text{skew}} s_0\right), \qquad r = s_0 - \text{skew}$$
   (When $s_{\text{ext}} = s$, $\tau = 1$, and unclamped: $r = s - q \gamma \sigma^2$.)
4. **Optimal half-spread, toxicity widening, and fee floor:**
   $$\delta_{\text{AS}} = \frac{1}{2}\gamma \sigma^2 \tau + \frac{1}{\gamma}\ln\!\left(1 + \frac{\gamma}{\kappa}\right)$$
   $$m_{\text{tox}} = 1 + c_{\text{tox}} \cdot \frac{\theta}{\theta_{\text{cut}}} \quad (\theta < \theta_{\text{cut}})$$
   $$\delta = \max\!\left(\Delta,\; \delta_{\text{min}},\; \delta_{\text{AS}} \cdot m_{\text{tox}} + \delta_{\text{basis}} + f_{\text{bp}} \cdot 10^{-4} \cdot s_0\right)$$
5. **Touch-safe exact tick rounding (ALO guarantee):**
   Using exact `Decimal` integer ticks:
   $$k_{\text{bid}} = \min\!\left(\left\lfloor \frac{r - \delta}{\Delta} \right\rfloor,\; k_{\text{bid}}^{\max}\right), \qquad k_{\text{ask}} = \max\!\left(\left\lceil \frac{r + \delta}{\Delta} \right\rceil,\; k_{\text{ask}}^{\min}\right)$$
   where:
   - If explicit BBO $(B, A)$ is provided: $k_{\text{bid}}^{\max} = \lfloor A / \Delta \rfloor - 1$ and $k_{\text{ask}}^{\min} = \lceil B / \Delta \rceil + 1$.
   - If BBO is omitted: $k_{\text{bid}}^{\max} = \lfloor (s - 0.5\Delta)/\Delta \rfloor$ and $k_{\text{ask}}^{\min} = \lceil (s + 0.5\Delta)/\Delta \rceil$, which satisfies $k_{\text{bid}}^{\max} \le \lfloor A/\Delta \rfloor - 1$ and $k_{\text{ask}}^{\min} \ge \lceil B/\Delta \rceil + 1$ for **every** valid uncrossed tick-grid book with midpoint $s$.
   - Strict separation $k_{\text{bid}} < k_{\text{ask}}$ is enforced; prices are reconstructed as $k \cdot \Delta$.
6. **Inventory band gating:** If $q \ge Q_{\max}$, suppress bid (`bid = None`, ask-only reduction). If $q \le -Q_{\max}$, suppress ask (`ask = None`, bid-only reduction).

### 5.2 House Inventory Hedging Across Hyperliquid / CEXs

- **Sign convention:** `net_client_inventory` is signed client exposure against the house (`> 0` clients net long $\implies$ house is net short `-net_client_inventory`; `< 0` clients net short $\implies$ house is net long).
- **Warehouse band:** Inside $[-B, +B]$ (`hedge_band`), no external order is generated so the desk avoids paying external taker fees on mean-reverting flow.
- **Excess hedge sizing:** When $|\text{inv}| > B$:
  $$\text{excess} = |\text{inv}| - B$$
  - Clients net long ($\text{inv} > B$, house short): route **BUY** orders externally.
  - Clients net short ($\text{inv} < -B$, house long): route **SELL** orders externally.
  - Total planned notional is capped at $\min(\text{excess\_notional}, \text{max\_hedge\_notional}, \sum_{v \in \text{UP}} \text{cap}_v)$.
- **Multi-venue routing:** Only external venues with `VenueHealth.UP` receive new hedge orders (respecting `CrossVenueRiskBook` non-netting margin rules). Venues are ranked by `(priority, fee_bp, venue)` (e.g., Hyperliquid 4.5 bp taker before Binance/OKX 5.0 bp taker unless priority overrides) and filled up to each venue's `max_notional_usd`.
- **Hedge gap:** Any unallocated excess is reported as `hedge_gap = excess_notional - planned_notional` in `desk_snapshot()`.

---

## 6. Insurance-Fund Guardrails

Per `docs/INTAFACED_APEX.md` (§2.2, §4), the insurance fund is a ring-fenced reserve pot and **never** co-mingles with customer collateral or MM operating margin.

Let $I_{\text{fund}}$ be the insurance fund balance (USD), $E_{\text{net}} = \sum_i |\text{net\_exposure\_usd}_i|$ be total unhedged house exposure, $G = \text{hedge\_gap\_usd}$ be unallocated hedge excess, and $L_{\text{stress}} = E_{\text{net}} \cdot s_{\text{shock}}$ (default $s_{\text{shock}} = 0.20$, a 20% instantaneous gap shock):

1. **Healthy (`ok`):** $L_{\text{stress}} = 0$ or ($I_{\text{fund}} / L_{\text{stress}} \ge 2.0$ and $G \le 0.25 \cdot I_{\text{fund}}$ and daily insurance drawdown $< 5\%$). Normal quoting and hedging permitted.
2. **Throttle (`warn_throttle`):** $1.0 \le I_{\text{fund}} / L_{\text{stress}} < 2.0$, or $G > 0.25 \cdot I_{\text{fund}}$, or daily insurance drawdown $\in [5\%, 10\%)$. Action: halve `max_inventory`, tighten `hedge_band` by 50%, widen minimum half-spread floor, emit warning in `desk_snapshot()`.
3. **Hard Halt (`halt_openings`):** $I_{\text{fund}} \le 0$ (when $E_{\text{net}} > 0$), or $I_{\text{fund}} / L_{\text{stress}} < 1.0$, or daily insurance drawdown $\ge 10\%$, or $E_{\text{net}}$ exceeds hard house cap. Action: call `adapter.halt("insurance_fund_guardrail")`, cancel all resting quotes, allow reduce-only hedges/unwinds exclusively, and surface escalation alert for operator review. APEX never triggers autonomous customer ADL.

---

## 7. Read-Only Telemetry Contract (`Treasury › Intafaced desk`)

`IntafacedHouseMM.desk_snapshot()` returns a defensive copy (mutating the dict never alters internal state) containing:
- `net_exposure`: signed net house exposure (`house_inventory + external_hedges`).
- `quotes`: latest `{bid, ask, reservation, half_spread, mid, external_mid}`.
- `hedge_gap`: residual unhedged excess notional outside `hedge_band`.
- `spread_capture_bp`: notional-weighted realized maker spread capture net of maker fees in bp.
- `toxic_halted`: boolean flag for toxicity pullback.
- `health_state`: `"up" | "degraded" | "halted"`.
- Additional treasury context: `venue`, `order_path`, `net_exposure_by_market`, `net_client_inventory`, `external_hedges`, `insurance_fund_usd`, `insurance_guardrail`, `fee_income_usd`, `fills_count`, `read_only`.
