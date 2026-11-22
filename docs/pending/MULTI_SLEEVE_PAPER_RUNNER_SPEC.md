# APEX Live-Ready Multi-Sleeve Paper Shadow Runner & Telemetry Bridge — Operational & Mathematical Specification

**Status:** DRAFT operational & mathematical specification (`docs/pending/`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py:REGISTRY_TRIALS`) is unchanged; strictly offline (`PAPER_SHADOW_ONLY`), zero network calls, zero live order paths, zero secret reads, and strictly refused from writing under `state/mainnet/`.

- **Implementation:** [`apex/fund/multi_sleeve_paper_runner.py`](../../apex/fund/multi_sleeve_paper_runner.py) (pure Python stdlib + `numpy`/`pandas` + existing offline APEX modules; zero network I/O; strict `allow_nan=False` JSON outputs).
- **Verification suite:** [`tests/test_multi_sleeve_paper_runner.py`](../../tests/test_multi_sleeve_paper_runner.py) (offline deterministic multi-tick replay, conservation, non-mid execution, funding sign, netting savings, `HALT`/`FLATTEN`, path refusal, restart recovery, and SHA-256 tamper-detection tests).
- **Ground-truth references:** `docs/GROUND_TRUTH.md` (§0, §1, §2, §4, §6), `apex/fund/strategy_stack_orchestrator.py`, `apex/strategies/regime_meta_allocator.py`, `apex/desk/intafaced_adapter.py`, `apex/ops_reconcile.py`, `apex/ops_incident_sentinel.py`, `apex/fsutil.py`.

---

## 0. Absolute Fail-Closed Safety Contract

The Multi-Sleeve Paper Shadow Runner is an **offline, deterministic, shadow-only** execution and telemetry harness designed to validate APEX's full 15-sleeve production control loop end-to-end before any live capital is ever considered.

Hard invariants enforced unconditionally in code:

1. **Paper-Shadow-Only Execution Mode:**
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"` is immutable.
   - `live_orders_sent` is strictly `0` on every `PaperTickResult`, persisted state snapshot, journal record, and `terminal_snapshot()`.
   - Passing `live=True` to `PaperStackConfig(...)`, `MultiSleevePaperRunner(...)`, or `run_tick(...)` raises `PermissionError` immediately before any computation or disk I/O.
   - Passing any `execution_mode != "PAPER_SHADOW_ONLY"` raises `PermissionError`.
   - Injecting a `StrategyStackOrchestrator` containing any `SleeveState.LIVE_AUTHORIZED` sleeve raises `PermissionError`.
2. **Strict `state/mainnet` Path Refusal:**
   - Every `state_dir` is canonicalized via both lexical normalization and `Path.expanduser().resolve(strict=False)` (case-insensitive across Windows/POSIX).
   - Any path pointing to or underneath `state/mainnet` (including relative paths, traversal such as `state/paper/../mainnet`, uppercase variants, or paths nested inside a temporary `state/mainnet` subtree) raises `PermissionError` immediately before creating directories or writing files.
   - Default `state_dir`: `state/paper/multi_sleeve_stack` (strictly isolated paper-only folder).
3. **Zero Network, Zero Secrets, Zero Existing-File Mutation:**
   - No sockets, HTTP clients, CCXT exchanges, or environment credential reads exist in this module.
   - `ops_incident_sentinel.evaluate_desk_health()` runs strictly advisory (`advisory_only=True`, `mutated_live_state=False`).
   - Reductions (`reduce_only=True`) and `FLATTEN` are never blocked by `HALT`, staleness guards, or opening price-band caps (`docs/GROUND_TRUTH.md` §4).

---

## 1. End-to-End Closed-Loop Paper Shadow Tick Pipeline

Each invocation of `MultiSleevePaperRunner.run_tick(...)` executes **six deterministic stages** in strict causal order:

```text
[1] Snapshot Ingest & Freshness Gate
        |  (monotonic naive UTC clock; fail-closed stale-data HALT if feed_age_s > max_snapshot_age_s)
        v
[2] Causal Regime Classification & House MM Telemetry
        |  classify_market_regime_causal(btc_return_history) -> 4-state regime + probabilities
        |  Bridge -> StrategyStackOrchestrator regime + RegimeMetaAllocator gross scale
        |  IntafacedHouseMM.compute_quotes(...) -> touch-safe A-S quotes + toxicity status
        v
[3] Central-Book Cross-Sleeve Netting & Pilot Risk Governor
        |  StrategyStackOrchestrator.run_cycle() / CentralBookNetter
        |  Internalized notional & fee savings; post-netting 2.0x gross, 0.25x net, 5% coin cap,
        |  drawdown ladder (10% hard stop), HALT / FLATTEN, reduction-first tickets
        v
[4] Realistic Non-Mid Paper Fill & Funding Settlement Engine (Exact Decimal)
        |  Mark-to-market price alpha + Hyperliquid hourly funding on prior held units
        |  L2 finite-depth walk (when books supplied) OR half-spread + size impact (NEVER mid!)
        |  Hyperliquid 4.5 bp taker fee; opening 100 bp price band; exact full-close zeroing
        v
[5] Zero-Residual PnL Reconciliation & Desk Health Sentinel
        |  ops_reconcile.attribute_pnl_waterfall() (enforces |residual| <= 1e-6 USD)
        |  ops_incident_sentinel.evaluate_desk_health() (12 SRE invariants, advisory-only)
        v
[6] Append-Only SHA-256 Hash-Chained Journal & Atomic State Persistence
        |  1. Append + fsync canonical JSON line to paper_stack_journal.jsonl
        |  2. Write durable atomic paper_stack_state.json (+ .bak via apex.fsutil.write_durable)
        v
Return strictly JSON-safe PaperTickResult (allow_nan=False)
```

### Stage 1: Snapshot Ingest, Clock Domain & Freshness Check

- **Clock convention:** All timestamps are normalized to naive UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`) with epoch seconds `ts_epoch_s` (`docs/GROUND_TRUTH.md` §0.2 & §2).
- **Monotonicity:** If `ts_epoch_s < last_tick_ts_epoch`, the runner raises `ValueError` (rejecting time travel / out-of-order replay).
- **Price integrity:** Every price in `mids` must be a finite strictly positive number (`> 0`). Every currently held non-zero position MUST have a valid mid in `mids`; otherwise the tick fails closed with `ValueError`.
- **Freshness gate (`MAX_BBO_AGE_MS = 30s`, `GROUND_TRUTH.md` §6.1):**
  - `feed_age_s` is taken from explicit `snapshot_age_s`, or `ts_epoch_s - market_data_ts_epoch` when `market_data_ts_utc` is supplied, or `0.0` for synchronous replay ticks.
  - If `feed_age_s > max_snapshot_age_s` (default `30.0 s`) or `feed_age_s < -5.0 s` (inverted clock domain), `freshness_ok = False` and `effective_halt = True` is enforced automatically for that tick: **all risk-increasing openings are blocked**, while risk-reducing exits and `FLATTEN` remain fully permitted.

### Stage 2: Causal Regime Classification, Meta-Scale Bridge & `IntafacedHouseMM`

- **Causal regime:** Runs `apex.strategies.regime_meta_allocator.classify_market_regime_causal(...)` strictly on returns available up to `ts_utc` (either caller-supplied `btc_return_history` or the runner's persisted causal BTC return buffer derived from consecutive `mids["BTC"]` prints).
- **Regime bridge mapping (`MARKET_TO_STACK_REGIME`):**
  Because `classify_market_regime_causal` emits 4 canonical market regimes while `StrategyStackOrchestrator` defines 5 stack regimes, the bridge maps deterministically without triggering fallback penalties:

  | `classify_market_regime_causal` Regime | `StrategyStackOrchestrator` Regime | `DEFAULT_REGIME_GROSS_SCALES` |
  |---|---|---:|
  | `CALM_CARRY` | `CALM_CARRY` | `1.00` |
  | `TRENDING_MOMENTUM` | `TRENDING_BREAKOUT` | `1.00` |
  | `CHOPPY_MEAN_REVERT` | `DISLOCATION_DEPEG` | `0.85` |
  | `STRESS_LIQUIDATION` | `VOL_SHOCK_CASCADE` | `0.55` |

- **Probability-weighted meta gross scale:**
  $$g_{\text{meta}, t} = \sum_{r \in \mathcal{R}} P_t(r) \cdot G_{\text{scale}}(r) \in [0.55, 1.00].$$
  When `apply_meta_regime_gross_scale=True` (default), the effective gross limit passed to `StrategyStackOrchestrator` is $G_{\max, t} = G_{\max} \cdot g_{\text{meta}, t}$ (strictly $\le G_{\max} = 2.0\times$, so risk only tightens under stress).
- **`IntafacedHouseMM` telemetry:** Instantiates `IntafacedHouseMM(symbol=config.house_mm_symbol, order_path="paper", insurance_fund_usd=...)`. Each tick with a valid quote symbol invokes `compute_quotes(...)` using causal realized volatility (`sigma_px = mid * max(realized_vol, 1e-4)`), current paper inventory, scale-invariant Avellaneda-Stoikov risk aversion, 5-significant-figure Hyperliquid tick size ($10^{\lfloor \log_{10}(\text{mid}) \rfloor - 4}$), and `toxic_score = P_t(\text{STRESS\_LIQUIDATION})`. Its read-only `desk_snapshot()` is embedded in tick telemetry and `terminal_snapshot()`.

### Stage 3: Central-Book Netting & Hard Pilot Risk Governor

Invokes `StrategyStackOrchestrator.run_cycle(...)` (`CentralBookNetter`) with:
- Current pre-trade mark-to-market weights $p_{c, t} = (q_{c, t-1} \cdot M_{c, t}) / E_t^{\text{pre}}$.
- Pilot-aligned `StackRiskLimits`:
  - `max_gross = 2.0` (scaled by $g_{\text{meta}, t} \le 1.0$),
  - `max_net = 0.25`,
  - `max_coin = 0.05` (`5%` per coin per `docs/GROUND_TRUTH.md` §4),
  - `max_venue_share = 0.35`,
  - `dd_hard_stop = 0.10` (`10%` smooth drawdown ladder -> automatic flatten at `>= 10%`),
  - `min_order_usd = 10.0` (Hyperliquid `$10` minimum; full reduce-only closes allowed below `$10` per `HL_EDGE 67`),
  - `halt_active = effective_halt`, `flatten_active = effective_flatten`.
- Emits deterministic **reduction-first** `ExecutionTicket` records (`reduce_only=True` strictly before openings; sign flips split into reduce-only close + opening leg) and reports `internalized_usd`, `netting_efficiency_pct`, `estimated_fee_savings_usd`, and `roundtrip_lifecycle_savings_usd`.

---

## 2. Exact Accounting & Non-Mid Execution Mathematics

All equity, position quantity, funding, slippage, and fee arithmetic uses exact Python `Decimal` (`docs/GROUND_TRUTH.md` §0.2), quantized to `$10^{-8}` USD per component before equity updates so floating-point drift can never accumulate.

### 2.1 Sign Conventions & Units

- $q_{c, t-1} \in \mathbb{R}$: signed base units held on coin $c$ entering tick $t$ (`> 0` long, `< 0` short).
- $M_{c, t} > 0$: mid price of coin $c$ at tick $t$.
- $f_{c, t} \in \mathbb{R}$: Hyperliquid 1-hour funding rate on coin $c$ for the interval ending at tick $t$.
- $\Delta h_t = \max\!\left(0, \frac{t - t_{\text{prev}}}{3600}\right)$: elapsed hours since prior tick (exact `1.0` on hourly ticks; `0.0` on the initial tick or zero-elapsed tick).

### 2.2 Pre-Trade Mark-to-Market & Funding Accrual

1. **Price Alpha (Mark-to-Market on held positions):**
   $$\text{PriceAlpha}_t = \sum_c q_{c, t-1} \cdot \left(M_{c, t} - M_{c, t-1}\right).$$
2. **Hyperliquid Funding / Carry Settlement (`GROUND_TRUTH.md` §1.1 & §2):**
   A **long** ($q > 0$) **pays** a positive rate ($f > 0$); a **short** ($q < 0$) **receives** a positive rate. A position pays settlements *after* entry and up to exit (zero funding on the entry tick itself):
   $$\text{FundingCarry}_t = \sum_c \left(- q_{c, t-1} \cdot M_{c, t} \cdot f_{c, t} \cdot \Delta h_t\right).$$
3. **Pre-Trade Equity & Drawdown:**
   $$E_t^{\text{pre}} = E_{t-1} + \text{PriceAlpha}_t + \text{FundingCarry}_t,$$
   $$\text{Peak}_t^{\text{pre}} = \max(\text{Peak}_{t-1}, E_t^{\text{pre}}), \qquad \text{dd}_t^{\text{pre}} = \max\!\left(0, 1 - \frac{E_t^{\text{pre}}}{\text{Peak}_t^{\text{pre}}}\right).$$

### 2.3 Realistic Non-Mid Paper Fill Model (Zero Mid Fills Permitted)

For each ticket on coin $c$ with signed requested quantity $\Delta q_{\text{req}}$ (`> 0` BUY, `< 0` SELL):

- **Full-close exactness:** If `reduce_only=True` and $|\text{target\_weight}| \le 10^{-10}$, $\Delta q_{\text{req}} = -q_{c, t-1}$ exactly in `Decimal` so `FLATTEN` leaves zero dust.
- **Reduce-only safety:** A `reduce_only=True` ticket can never increase $|q|$ or flip sign.
- **HALT defense-in-depth:** If `effective_halt=True`, any ticket with `reduce_only=False` is unconditionally rejected.
- **Execution Price ($p_{\text{fill}} \ne M_{c, t}$ strictly):**
  - **Mode A (Finite-Depth L2 Order Book when `books[c]` is provided):**
    Validates uncrossed book (`best_bid < M < best_ask`). Walks resting `asks` (for BUY) or `bids` (for SELL) level by level to compute exact depth-weighted VWAP $p_{\text{fill}}$. If depth is exhausted before $|\Delta q_{\text{req}}|$, executes a **partial fill** for available depth and logs the unfilled remainder in `rejected_tickets` (`partial_fill_depth_exhausted`).
  - **Mode B (Parametric Half-Spread + Linear Size Impact when `books` is absent):**
    Let $s_c = \max(\text{spread\_bp}[c], s_{\min}) > 0$ (default `4.0 bp` full spread, hard floor `s_min = 0.5 bp`) and $\text{Notional}_{\text{mid}} = |\Delta q_{\text{req}}| \cdot M_{c, t}$:
    $$\text{slip\_bp} = \frac{s_c}{2} + \kappa_{\text{impact}} \cdot \frac{\text{Notional}_{\text{mid}}}{100{,}000} > 0,$$
    $$p_{\text{fill}} = \begin{cases} M_{c, t} \cdot \left(1 + \dfrac{\text{slip\_bp}}{10{,}000}\right) > M_{c, t}, & \text{BUY } (\Delta q > 0), \\[8pt] M_{c, t} \cdot \left(1 - \dfrac{\text{slip\_bp}}{10{,}000}\right) < M_{c, t}, & \text{SELL } (\Delta q < 0). \end{cases}$$
    Opening tickets (`reduce_only=False`) whose `slip_bp > max_open_slippage_bp` (default `100.0 bp`, `GROUND_TRUTH.md` §1.1 `PRICE_BAND_BP`) are rejected (`price_band_exceeded`); reductions are never blocked.
- **Exact Fill Costs:**
  $$\text{SlippageImpact}_{\text{fill}} = \Delta q \cdot (p_{\text{fill}} - M_{c, t}) = |\Delta q| \cdot |p_{\text{fill}} - M_{c, t}| > 0,$$
  $$\text{TakerFee}_{\text{fill}} = |\Delta q| \cdot p_{\text{fill}} \cdot \frac{\phi_{\text{taker}}}{10{,}000} \ge 0 \qquad (\phi_{\text{taker}} = 4.5\text{ bp default}).$$

### 2.4 Exact Zero-Residual Equity Conservation Identity

$$\text{NetPnL}_t = \text{PriceAlpha}_t + \text{FundingCarry}_t - \text{TakerFees}_t - \text{SlippageImpact}_t,$$
$$E_t = E_{t-1} + \text{NetPnL}_t.$$

**Telescoping Round-Trip Proof:** Opening $q$ units at tick $0$ ($p_{\text{fill}, 0} > M_0$) and closing at tick $1$ ($p_{\text{fill}, 1} < M_1$) produces:
$$E_1 - E_{\text{init}} = q(M_1 - M_0) - q(p_{\text{fill}, 0} - M_0) - q(M_1 - p_{\text{fill}, 1}) + \text{Funding}_1 - \text{Fee}_0 - \text{Fee}_1 = q(p_{\text{fill}, 1} - p_{\text{fill}, 0}) + \text{Funding}_1 - \text{Fee}_0 - \text{Fee}_1.$$
Mid prices cancel identically; `ops_reconcile.attribute_pnl_waterfall()` verifies $|\text{Residual}_t| \le 10^{-6}$ USD on every tick (and exact `0.0` in `Decimal`), and cumulative conservation holds across arbitrary multi-tick horizons.

---

## 3. State Transitions, Crash/Restart Invariants & Failure Modes (`GROUND_TRUTH.md` §0.3)

### 3.1 On-Disk Artifacts (Strictly Inside Isolated `state_dir`)

| File | Write Semantics | Contents |
|---|---|---|
| `paper_stack_journal.jsonl` | Append-only + `flush()` + `os.fsync()` | One canonical JSON line per tick with `seq`, `prev_hash`, `payload`, `entry_hash = sha256(canonical_json(line_without_entry_hash))` (`GENESIS_HASH = "0" * 64`). |
| `paper_stack_state.json` (+ `.bak`) | Atomic durable write via `apex.fsutil.write_durable` | Exact Decimal equity, peak, day anchor, `positions_qty`, `last_mids`, `btc_return_buffer`, `cumulative_pnl`, `tick_count`, `last_journal_hash`, `last_tick_summary`. |

### 3.2 Crash & Failure Modes Matrix

| Failure Mode | On-Disk State | Next Restart / Tick Behavior |
|---|---|---|
| Process crash during `paper_stack_state.json` write | Previous `.json` or `.bak` remains intact (`write_durable` writes `.bak` then atomic replace). | `read_json_safe(..., strict=True)` recovers from `.bak`; if both are torn/corrupt, raises `CorruptFile` (fail-closed, never resets equity to default). |
| Process crash after journal append but before state replace | Journal has `N` lines while state holds `tick_count = N - 1`. | `verify_journal_chain()` explicitly reports `state_head_matches = False` and `valid = False` with exact divergence diagnostics. |
| Post-hoc tampering with any journal line (amount, PnL, timestamp, deleted/inserted line) | Modified `paper_stack_journal.jsonl`. | `verify_journal_chain()` recomputes every SHA-256 hash from `GENESIS_HASH` and contiguous `seq = 1..N`, flagging the exact corrupted line and breaking all subsequent links. |
| Stale market snapshot (`feed_age_s > max_snapshot_age_s`) or inverted timestamp | Tick runs in forced `halt_active=True` mode. | New openings blocked; reductions/flattens allowed; `ops_incident_sentinel` records `feed_staleness` breach. |
| Out-of-order / backward `ts_utc` | Rejected prior to mutation. | Raises `ValueError`; state and journal untouched. |
| Missing mid price for held coin / non-finite mid | Rejected prior to mutation. | Raises `ValueError`; state and journal untouched. |
| Thin L2 order book exhausted on flatten | Partial fill booked; residual position remains open. | Logged in `rejected_tickets`; `flatten_incomplete=True` fed to `ops_incident_sentinel` -> `P0 / EMERGENCY_FLATTEN_RECOMMENDED`. |
| Caller passes `live=True` or `state/mainnet` path | Rejected prior to any disk I/O or directory creation. | Raises `PermissionError`. |

---

## 4. APEX Terminal Telemetry Contract (`terminal_snapshot()`)

`MultiSleevePaperRunner.terminal_snapshot()` returns a strictly JSON-safe (`allow_nan=False`) snapshot structured for direct consumption by APEX Terminal panels:
- `execution_mode`: `"PAPER_SHADOW_ONLY"`, `live_orders_sent`: `0`
- `equity`: current/initial/peak equity, drawdown, total return, day return
- `cumulative_pnl`: exact breakdown of price alpha, funding carry, taker fees, slippage impact, net PnL, central-book internalized volume, and estimated fee savings
- `regime`: active causal market regime, bridged stack regime, probabilities, meta gross scale
- `exposure`: gross, net, max single-coin weight, open positions USD & weights
- `sentinel`: latest 12-invariant `EscalationDecision` summary (`advisory_only=True`, `mutated_live_state=False`)
- `house_mm`: read-only `IntafacedHouseMM.desk_snapshot()`
- `stack`: `StrategyStackOrchestrator.terminal_stack_summary()`
- `journal_integrity`: live `verify_journal_chain()` verification verdict
