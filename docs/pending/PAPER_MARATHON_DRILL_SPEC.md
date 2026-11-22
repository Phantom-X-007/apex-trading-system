# APEX Deterministic Multi-Venue Chaos & Paper-Marathon Pre-Live Certification Specification

> **Status:** Pending review / strictly offline certification harness (`paper_only=True`, zero network I/O, zero live orders, zero disk pollution).
> **Scope:** Formal pre-go-live End-to-End Integration & Chaos Fault-Injection Certification spec for `apex/ops_paper_marathon.py` and `tests/test_ops_paper_marathon.py`.
> **Governing Contracts:** `docs/GROUND_TRUTH.md` (§0.1–§0.4, §1.1–§1.2, §4, §5, §6), `AGENTS.md`, `apex/desk/ccxt_universe.py`, `apex/desk/intafaced_adapter.py`, `apex/desk/cex_adapters.py`, `apex/desk/venue_spine.py`, `apex/desk/risk.py`, and `apex/security_audit.py`.

---

## 1. Purpose, Interconnected Stack Coverage & Hard Boundaries

Individual unit tests validate isolated components, but production trading failures occur at **subsystem boundaries**: when an ambiguous timeout meets an `open_only` client-order-ID exchange, when an HTTP 429 storm on one exchange attempts to starve risk reductions or spill into another exchange, when stale or crossed orderbooks reach an order router, when a `-25%` flash crash breaches venue margin limits concurrently with resting limit orders, or when a withdrawal-enabled credential or static security regression slips into source code.

`apex/ops_paper_marathon.py` exercises the **entire interconnected APEX pre-live stack** in one deterministic, self-contained, offline marathon:

| Subsystem | Module(s) Exercised | Certification Role |
|---|---|---|
| Universal CCXT Adapter & Offline Simulator | `apex/desk/ccxt_universe.py` (`FakeCcxtExchange`, `UniversalCcxtAdapter`, `UniversalSentJournal`, `VenueRateLimiter`) | Multi-venue execution, `price_to_precision`/`amount_to_precision`, `CCXT_QUIET`, 429 isolation, L2 book staleness/crossed checks, zero-withdrawal & `paper_only` walls |
| Intafaced Exchange Adapter & House MM | `apex/desk/intafaced_adapter.py` (`FakeIntafacedExchange`, `IntafacedVenueAdapter`, `IntafacedSentJournal`, `IntafacedHouseMM`, `check_insurance_guardrail`) | Decoupled `ifx-` cloid lifecycle, ALO maker quoting & taker-flow matching, book staleness/crossed veto, insurance drawdown halt |
| Profiled CEX OMS Adapters & Desk Router | `apex/desk/cex_adapters.py` (`FakeCexTransport`, `ProfiledCexAdapter`, `MultiVenueDeskRouter`, `VenueRateLimiter`) | `venue_profiles`-driven `open_only` IOC resend locks, 20% reduction rate-limit reserve, inverse & contract-sized accounting, fault-tolerant `halt_all()` / `flatten_all()` fan-out |
| Multi-Venue OMS Spine & Risk Book | `apex/desk/venue_spine.py` (`SentJournal`, `VenueHealth`, `may_send_in_health`, `CrossVenueRiskBook`, `VenueSnapshot`) | Durable pre-send intent journaling, lookup-before-resend reconciliation, per-venue margin isolation (no cross-venue margin netting) |
| Consolidated Read-Only Wallet Aggregator | `apex/desk/ccxt_universe.py` (`MultiVenueWalletAggregator`, `scrub_sensitive_fields`) | Multi-currency USD normalization, Hyperliquid `unifiedAccount` non-double-counting, concentration share, sensitive-field scrubbing |
| Desk Risk Officer | `apex/desk/risk.py` (`RiskLimits`, `review`, `flatten_decision`) | Pre-trade approval, stale-data hold, circuit-level 4 reduction-only clamping, emergency flatten decision |
| Static Zero-Trust Security Scanner | `apex/security_audit.py` (`run_audit`) | Zero hardcoded secrets, zero v2 external CDN/XSS regressions, safe Python calls, server security headers, viewer isolation, pure strategy isolation |

### Non-Negotiable Safety Boundaries

1. **Zero live orders & zero network sockets:** All 6 drills execute strictly against deterministic in-memory simulators (`FakeCcxtExchange`, `FakeIntafacedExchange`, `FakeCexTransport`) and read-only local filesystem scans (`security_audit.run_audit`). Blocking `socket.socket`, `socket.create_connection`, and `socket.getaddrinfo` must never affect execution.
2. **Zero disk pollution:** Every `SentJournal` file created during the marathon lives inside a `tempfile.TemporaryDirectory()` that is destroyed when each drill finishes. Live `state/`, `data/`, and repository files are never created or modified.
3. **Offline certification is NOT live authorization (`GROUND_TRUTH §5`, `AGENTS.md`):** Passing `certified_offline: true` proves deterministic offline software invariants only. It never arms mainnet, never flips `paper_only=True`, never changes live risk limits, and never authorizes funded orders.

---

## 2. State Transitions, Crash/Disconnect Recovery & Failure Modes (`GROUND_TRUTH §0.3`)

### 2.1 End-to-End Order & Venue Health State Machine (`§0.3.1`)

Every simulated venue obeys the dual state machines of **order durability (`SentJournal`)** and **venue operational health (`VenueHealth`)**:

```text
ORDER STATE MACHINE (append-only SentJournal, flush + os.fsync per line)
  ABSENT
    │  gates: paper_only/allow_live -> may_send_in_health -> rate_limit -> cloid -> can_submit
    │  boundary quantization: price_to_precision / amount_to_precision (or Decimal tick/lot)
    │  durable write: record_intent(...) BEFORE wire call
    ▼
  intent (PENDING) ──[timeout / 429 / disconnect]──► unknown (PENDING)
    │                                                   │
    │ (normal response)                                 │ reconcile_unknown() -> lookup(cloid)
    ▼                                                   ▼
  open / filled [TERMINAL_FILLED]  ◄─────── [exchange has order/fill]
  rejected / cancelled / not_found [TERMINAL_CLOSED] ◄── [absent/rejected]

VENUE HEALTH STATE MACHINE (isolated per venue)
  UP ──[429 storm | stale book | crossed book | seq gap]──► DEGRADED
  UP / DEGRADED ──[flash-crash risk breach | foreign fill | operator HALT]──► HALTED

  Gate rule (may_send_in_health):
    UP       : openings ALLOWED,  reduce_only ALLOWED, cancel ALLOWED
    DEGRADED : openings BLOCKED,  reduce_only ALLOWED, cancel ALLOWED
    HALTED   : openings BLOCKED,  reduce_only ALLOWED, cancel ALLOWED
```

### 2.2 Crash & Disconnect Recovery Invariants (`§0.3.1`)

| Scenario | On Disk (`SentJournal`) | On Exchange Simulator | Mandatory Next-Pass Conclusion & Action |
|---|---|---|---|
| Timeout-after-accept on `open_only` venue (Binance, OKX) or Intafaced | `intent` followed by `unknown` (`PENDING`) | Order accepted & **filled** (already absent from open orders on `open_only` venues) | Blind resend is strictly refused (`unknown_outcome_lookup_required` / `open_only_ioc_resend_blocked`) both before and after adapter restart. `reconcile_unknown()` queries `lookup(cloid)` (`fetchOrder` -> `fetchOpenOrders` -> `fetchClosedOrders` -> `fetchMyTrades`), persists `filled` + `filled_qty` + `avg_px`, and subsequent resends are refused (`already_filled`). Total exchange fills MUST equal **1** (zero double fills). |
| New `leg` suffix attempted while earlier coin intent is `PENDING` | Earlier `(venue, coin)` cloid in `intent`/`unknown` | Uncertain | `ProfiledCexAdapter` refuses the new opening leg (`pending_unknown_coin_lookup_required`) until `reconcile_unknown()` resolves the pending cloid. |
| Rate-limit (`HTTP 429`) during submit | `intent` -> `unknown` (`PENDING`) | Order rejected pre-book (`not_found`) | Only the affected venue degrades (`VenueHealth.DEGRADED`) and enters exponential backoff (`VenueRateLimiter`). `reconcile_unknown()` marks `not_found`. Reductions and cancels on the degraded venue and all operations on healthy peer venues remain unblocked. |
| Stale or crossed L2 book arrival | Unchanged | Stale (`age_ms > max_book_age_ms`) or crossed (`best_bid >= best_ask`) | Venue transitions immediately to `DEGRADED`; quote scanner excludes the venue; openings are blocked; `reduce_only` closes remain permitted. |
| Flash crash (`-25%`) with resting open orders | Existing fills + open resting order | Equity falls, `margin_use > 0.80` | `CrossVenueRiskBook` flags margin breach (`ok=False`); `halt_all()` transitions all venues to `HALTED` and cancels resting open orders; all openings are blocked; `flatten_all()` executes reduce-only closes across every venue until flat. |

### 2.3 Concurrency & Failure Mode Matrix (`§0.3.2`)

| Failure Mode | Chaos Injection Mechanism | Verified Invariant |
|---|---|---|
| Ambiguous timeout-after-accept + process restart | `FakeCcxtExchange.inject_timeout_after_accept()`, `FakeCexTransport.inject_timeout_after_accept()`, `FakeIntafacedExchange.fault_timeout_after_execute_next=True`, plus fresh adapter reconstruction against persisted journal | Zero double-fills across all 3 adapter stacks; journal converges to exact exchange `filled_qty` and `avg_px`. |
| HTTP 429 burst & rate-limit exhaustion | `FakeCcxtExchange.inject_rate_limit_429(retry_after_ms=5000)` on Venue A; `RateLimitSpec(reserve_ratio=0.20)` budget saturation on OKX | Strict per-venue fault isolation: Venue A blocks openings, allows `reduce_only` and `cancel()`, while healthy Venue B executes openings normally; 20% emergency reserve keeps `reduce_only` unblocked. |
| Stale L2 book & clock skew | `FakeCcxtExchange.set_book_age_offset_ms(45_000)` (`> 30_000 ms`); `FakeIntafacedExchange.fault_freeze_book_ms` + `advance_time(10_000)` (`> 5_000 ms`); `risk.review(data_age_h=6.0)` | Auto-degrade to `DEGRADED`, exclusion from `scan_cross_venue_quotes`, openings blocked, reductions preserved, Risk Officer holds stale targets. |
| Crossed L2 book | `FakeCcxtExchange.inject_crossed_book("BTC", True)`; `IntafacedHouseMM.compute_quotes(best_bid >= best_ask)` | Auto-degrade to `DEGRADED`, zero quotes emitted (`invalid_or_crossed_book`), openings blocked, reductions preserved. |
| `-25%` flash crash & margin breach | `set_mid_px("BTC", mid * 0.75)` across leveraged multi-venue book + `price_overrides` on coin-margined wallet | Per-venue margin breach detected without cross-venue netting, insurance guardrail returns `halt_openings`, `HALT` cancels resting orders & blocks openings, `FLATTEN` closes all positions cleanly. |
| Custody / credential / static security breach | Direct `withdraw()`/`transfer()` calls, non-simulated exchange with `withdraw=True` or `paper_only=True`, live `security_audit.run_audit(root)` | `WithdrawalForbiddenError` / `PaperOnlyModeError` / `PaperOnlyViolationError` / `PermissionError` raised fail-closed; zero CRITICAL findings in static repo scan. |

---

## 3. Mathematical Specification, Clock Domains & Cost Model (`GROUND_TRUTH §0.2, §6.6`)

### 3.1 Clock Domains (Never Mixed)

Every drill uses an explicit deterministic logical clock `T_clock(seed)`:

$$\text{base\_ms}(\text{seed}) = 1{,}760{,}000{,}000{,}000 + (\text{seed} \bmod 100{,}000) \times 1{,}000$$

- **Exchange event time (`event_ms`)**: stamped by the simulated venue on order books and fills.
- **Receipt time (`recv_ms`)**: read from the adapter's injected `clock_fn` upon receiving a book snapshot.
- **Book age**: $\text{age\_ms} = \text{recv\_ms} - \text{event\_ms}$. A book is stale iff $\text{age\_ms} > \text{max\_book\_age\_ms}$.
- **Wall clock**: used *only* for `DrillResult.duration_ms` (`time.perf_counter()`), never inside trading logic, order IDs, fills, or `evidence`.

### 3.2 Venue-Boundary Precision & Non-Mid Execution (`GROUND_TRUTH §0.2, §6.2`)

- **Fixed-point boundary:** Every CCXT order price $p$ and quantity $q$ passes through `exchange.price_to_precision(sym, p)` and `exchange.amount_to_precision(sym, q)` before submission (Hyperliquid enforces 5 significant figures; other venues quantize via `Decimal` tick/lot steps). Intafaced uses `Decimal` `round_price_to_tick` (buy floors, sell ceils) and `round_qty_to_lot` (floors).
- **No mid fills:** Buy taker orders sweep ask levels $\{(p_k^{\text{ask}}, s_k^{\text{ask}})\}$ strictly above mid; sell taker orders sweep bid levels strictly below mid:

$$\bar{p}_{\text{fill}} = \frac{\sum_k \Delta q_k \cdot p_k}{\sum_k \Delta q_k}, \quad \bar{p}_{\text{buy}} > p_{\text{mid}}, \quad \bar{p}_{\text{sell}} < p_{\text{mid}}$$

- **Exact notional and fee accounting:** For contract multiplier $c$ (`ct_val = 0.01` on OKX BTC swap, `1.0` on coin-sized venues) and venue taker fee rate $r_{\text{taker}} = \text{taker\_bp} \times 10^{-4}$:

$$\text{Notional} = q_{\text{filled}} \cdot c \cdot \bar{p}_{\text{fill}}, \qquad \text{Fee} = \text{Notional} \cdot r_{\text{taker}}$$

On USD-stablecoin settled venues (`USDC`, `USDT`), post-trade settle equity satisfies $E_1 = E_0 - \text{Fee}$ (to floating-point tolerance $\le 10^{-6}$). On Intafaced ALO maker fills, $\text{Fee}_{\text{maker}} = q_{\text{filled}} \cdot p_{\text{limit}} \cdot r_{\text{maker}}$ with $r_{\text{maker}} = 1.0 \times 10^{-4}$.

### 3.3 Consolidated Wallet Aggregation & Per-Venue Margin Isolation

- **Hyperliquid `unifiedAccount` rule (`GROUND_TRUTH §1.1`):** When `userAbstraction == "unifiedAccount"`, venue equity equals spot `USDC` only; `PERP_USDC` / `HL_PERP_ACCOUNT_VALUE` is excluded to prevent double-counting.
- **No cross-venue margin netting (`venue_spine.py`):** For each venue $v \in V$ independently:

$$\text{margin\_use}_v = \begin{cases} \frac{M_v}{E_v} & E_v > 0 \\ 1.0 & E_v \le 0 \land M_v > 0 \\ 0.0 & \text{otherwise} \end{cases}, \qquad \text{share}_v = \frac{\max(0, E_v)}{\sum_{u \in V} \max(0, E_u)}$$

A risk breach is raised whenever $\text{margin\_use}_v > 0.80$, $\text{share}_v > 0.70$ (for $|V| > 1$), or $\text{health}_v \ne \text{UP}$.

- **Cross-venue exposure (sign convention: positive = long, negative = short):**

$$\text{Net}_a = \sum_{v \in V} N_{v, a}, \qquad \text{Gross}_a = \sum_{v \in V} |N_{v, a}|$$

### 3.4 `-25%` Flash-Crash Shock Equations (Drill 5)

Given pre-shock price $P_0$, shock factor $\delta = -0.25$, shocked price $P_1 = P_0 (1 + \delta) = 0.75 P_0$, initial equity $E_0$, long position $q > 0$, entry price $P_e$, and venue leverage $L$:

$$\text{uPnL}_1 = q (P_1 - P_e), \qquad E_1 = E_0^{\text{cash}} + \text{uPnL}_1, \qquad M_1 = \frac{|q| \cdot P_1}{L}, \qquad \text{DD} = 1 - \frac{E_1}{E_0}$$

With $E_0 = \$25{,}000$, $P_0 = \$100{,}000$, $q = 0.75\text{ BTC}$ ($3.0\times$ gross), $L = 5$:
- Pre-shock: $M_0 = \$15{,}000$, $\text{margin\_use}_0 \approx 60.0\% \le 80\%$ (clean).
- Post-shock ($P_1 = \$75{,}000$): $\text{uPnL}_1 \approx -\$18{,}750$, $E_1 \approx \$6{,}205$, $\text{DD} \approx 75.2\%$, $M_1 = \$11{,}250$, $\text{margin\_use}_1 \approx 181.3\% > 80\%$ (hard breach -> immediate `HALT` + `FLATTEN`).

---

## 4. Mandatory 6-Drill Certification Suite

| # | Canonical `drill_id` | Target Failure Class | Mandatory Pass Criteria |
|---|---|---|---|
| 1 | `DRILL_1_NORMAL_MULTI_VENUE_CYCLE` | Clean 6-venue execution, precision, fees & wallet aggregation | Risk Officer approves cycle; `CCXT_QUIET` active on HL; all 6 venues (`hyperliquid`, `intafaced`, `binance`, `okx`, `bybit`, `deribit`) quantize at venue boundary, fill off-mid, match exact taker/maker fees, and pass cloid regexes; HL `unifiedAccount` avoids double-count; `MultiVenueWalletAggregator` scrubs sensitive noise & aggregates 5 CCXT venues with 0 errors; 6-venue `CrossVenueRiskBook` reconciles equity & exposure cleanly with 0 pending journal entries. |
| 2 | `DRILL_2_TIMEOUT_AFTER_ACCEPT_IDEMPOTENCY` | Ambiguous network timeout after exchange accept + restart | Timeout-after-accept injected on Binance (`UniversalCcxtAdapter`, `open_only`), OKX (`ProfiledCexAdapter`, `open_only` + same-coin pending lock), and Intafaced (`IntafacedVenueAdapter`). Blind resends before & after adapter restart are refused; `reconcile_unknown()` resolves `filled` via `lookup()`; post-reconcile resend refused (`already_filled`); **total fills == 1 per venue (ZERO double-fills)**. |
| 3 | `DRILL_3_HTTP_429_RATE_LIMIT_ISOLATION` | HTTP 429 rate-limit storm isolation | Venue A (`binance`) hits 429 -> degrades to `DEGRADED` and enters `VenueRateLimiter` backoff -> openings blocked (both health gate & backoff gate), while `reduce_only=True` close and `cancel()` SUCCEED on Venue A; peer Venue B (`bybit`) remains `UP` and executes openings cleanly; `cex_adapters.VenueRateLimiter` 20% reserve blocks openings at 80% saturation while permitting `reduce_only` close. |
| 4 | `DRILL_4_STALE_AND_CROSSED_BOOK_VETO` | Stale / crossed orderbook safety veto | Stale CCXT book (`45s > 30s`), crossed CCXT book (`bid >= ask`), stale Intafaced book (`10s > 5s`), crossed `IntafacedHouseMM` quote check, and stale `desk.risk.review` (`6h > 3h`) all block new openings & exclude broken venues from quote scanning while preserving `reduce_only` closes on every degraded venue. |
| 5 | `DRILL_5_FLASH_CRASH_MARGIN_AND_HALT` | `-25%` flash crash, margin breach & `HALT`/`FLATTEN` | Pre-shock 4-venue CEX book is healthy; `-25%` BTC shock breaches `margin_use > 80%` on `CrossVenueRiskBook`, lowers coin-margined BTC wallet equity by `-25%` in `MultiVenueWalletAggregator`, triggers `check_insurance_guardrail -> halt_openings`, and verifies `risk.review(level=4)` & `flatten_decision`. `halt_all()` + CCXT/Intafaced `halt()` cancel resting open orders and block ALL openings; `flatten_all()` closes all positions cleanly (`flattened=True`). |
| 6 | `DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE` | Custody walls, `paper_only` lock & static security scan | `UniversalCcxtAdapter.withdraw()` & `.transfer()` raise `WithdrawalForbiddenError`; live mode with `withdraw=True` or unverified non-withdrawal raises `WithdrawalForbiddenError`; non-simulated exchanges blocked by `paper_only=True` across `UniversalCcxtAdapter` (`PaperOnlyModeError`), `ProfiledCexAdapter` (`PaperOnlyViolationError`), and `IntafacedVenueAdapter` (`PermissionError`); `apex.security_audit.run_audit(root)` passes all 7 static checks with **0 CRITICAL violations**. |

---

## 5. Certification Scorecard Schema & CLI Contract

### 5.1 `DrillResult` Dataclass

```python
@dataclass(frozen=True)
class DrillResult:
    drill_id: str
    name: str
    passed: bool
    duration_ms: float
    assertions_checked: int
    evidence: Dict[str, Any]
    failure_reason: Optional[str] = None
```

### 5.2 `run_paper_marathon(root=Path("."), seed=42)` Output Contract

Returns a strict RFC-8259 JSON-safe dictionary (`json.dumps(report, allow_nan=False)` guaranteed):

```json
{
  "schema_version": "1.0",
  "certified_offline": true,
  "passed_count": 6,
  "total_count": 6,
  "seed": 42,
  "root": "/abs/path/to/repo",
  "total_assertions_checked": 100,
  "total_duration_ms": 45.2,
  "drills": [ { "drill_id": "...", "name": "...", "passed": true, "duration_ms": 0.0, "assertions_checked": 0, "evidence": {}, "failure_reason": null } ],
  "summary_plain_english": "...",
  "offline_scope_notice": "Offline deterministic certification only; does NOT authorize live orders, mainnet arming, or risk-limit changes."
}
```

### 5.3 CLI Interface

- `python -m apex.ops_paper_marathon` — runs all 6 drills and prints `render_marathon_markdown(report)`.
- `python -m apex.ops_paper_marathon --json` — prints strict RFC-8259 JSON (`allow_nan=False`).
- Optional flags: `--root <path>` (default `.`), `--seed <int>` (default `42`).
- Exit codes: `0` iff `certified_offline is True` (6/6 passed); `1` if any drill fails.

---

## 6. Verification & Negative-Control Requirements

`tests/test_ops_paper_marathon.py` must prove:
1. **6/6 pass under hard network isolation:** `socket.socket`, `socket.create_connection`, and `socket.getaddrinfo` monkeypatched to raise.
2. **Seed determinism & RFC-8259 strictness:** identical `seed` produces byte-for-byte identical canonical JSON (excluding wall-clock `duration_ms` / `total_duration_ms`), with `allow_nan=False`.
3. **Zero disk pollution:** live `state/` directory and repository tree remain completely untouched.
4. **CLI exit-code contract:** `--json` exits `0` on clean pass and `1` on failed audit.
5. **Honest failure under synthetic fault injection (negative controls):** breaking idempotency, health gating, withdrawal prohibition, or static security invariants causes the affected drill(s) to report `passed=False`, non-empty `failure_reason`, and `certified_offline=False`.
