# Multi-Venue CEX OMS Adapters Specification (GROUND_TRUTH §0.3)

> **Status:** Pending review / paper-only infrastructure (`paper_only=True` by default; `order_path="none"` remains in force for Binance, Bybit, OKX, and Deribit in `apex/venue_profiles.py`).
> **Scope:** Offline protocol spec and deterministic simulation contract for `apex/desk/cex_adapters.py`, `apex/desk/venue_spine.py`, and `tests/test_cex_adapters.py`.
> **Compliance:** Zero live URLs, zero API keys or signing code, zero real order transmission, zero edits to `state/`, `data/`, or existing live paths.
> **References:** `docs/GROUND_TRUTH.md` (§0.2, §0.3, §1.2, §6), `apex/venue_profiles.py`, `apex/desk/venue_spine.py`, `docs/audit/parts/venues_blindspots.md` (V02, V06, V09, V12, §3.1, §3.3).

---

## 1. Per-Venue Verified Profile Matrix (`apex/venue_profiles.py`)

Every `ProfiledCexAdapter` reads its constraints strictly from `venue_profiles.PROFILES[venue_name]` (never hand-copied constants).

| Venue | `cloid_alphabet` | `cloid_max_len` | `encode_client_id` Shape | `cloid_uniqueness` | `contract_unit` | `margin_currency` | `carry_kind` / `interval_h` | Base Taker / Maker bp (`verified`?) | `rate_limit_model` |
|---|---|---|---|---|---|---|---|---|---|
| `binance` (Binance USD-M) | `^[\.A-Z:/a-z0-9_-]{1,36}$` | `36` | `apx-` + 32 hex (`36` chars) | `open_only` | `coin` | `USDT` | `discrete` / `8h` (00/08/16 UTC; some 4h/1h) | `5.0 / 2.0` (`interval_h`, `anchor_h` verified; fees unverified) | Per-IP request weight + per-account order count (`429` -> `418` IP ban) |
| `bybit` (Bybit v5) | `^[A-Za-z0-9_-]{1,36}$` | `36` | `apx-` + 32 hex (`36` chars) | `account` | `coin` | `USDT` | `discrete` / `8h` (some shorter) | `5.5 / 2.0` (unverified) | `600 req/5s` per IP + `10 create-order/s` per UID (`X-Bapi-Limit-*`, `retCode 10006`) |
| `okx` (OKX v5) | `^[A-Za-z0-9]{1,32}$` | `32` | `apx` + 29 hex (`32` chars; no hyphens, no `0x`) | `open_only` | `contract_ctVal` | `USDT` | `discrete` / `8h` | `5.0 / 2.0` (unverified) | Per-endpoint & per-instrument scope (read headers per endpoint) |
| `deribit` (Deribit) | `^[A-Za-z0-9_-]{1,64}$` | `64` | `apx-` + 32 hex (`36` chars) | `none` | `inverse_usd` | `BTC/ETH` | `continuous` / `8h` ref (settled 08:00 UTC daily) | `3.5 / 1.5` (`taker_bp`, `maker_bp`, `carry` verified) | Credit pool per sub-account (`10028` terminates session) |

### Client Order ID (`cloid`) Encoding Rules

1. `encode_client_id(venue, cycle_id, coin, leg)` computes `digest = sha256(f"{venue}|{cycle_id}|{coin}|{leg}")`:
   - `hyperliquid`: `"0x" + digest[:32]` (34 chars, matches `^0x[0-9a-f]{32}$`).
   - `okx`: `"apx" + digest[:29]` (32 chars, strictly alphanumeric, matches `^[A-Za-z0-9]{1,32}$`).
   - `binance`, `bybit`, `deribit`: `"apx-" + digest[:min(32, cloid_max_len - 4)]` (36 chars, validated against each venue's regex and `cloid_max_len`).
2. `ProfiledCexAdapter.validate_client_id(client_id)` re-validates every incoming `client_id` against `profile.cloid_alphabet` and `profile.cloid_max_len` **before** touching `SentJournal` or the transport. A Hyperliquid 34-char `0x...` ID or hyphenated ID passed to OKX fails fast with `ValueError`.
3. Venues without deterministic client ID support (`icmarkets`, `polymarket`, `solana_dex`) have empty `cloid_alphabet` / `cloid_max_len=None` and are refused by `ProfiledCexAdapter`.

---

## 2. State Machine & Crash / Disconnect Invariants (GROUND_TRUTH §0.3.1)

### Order Intent Lifecycle in `SentJournal`

`SentJournal` is an append-only, newline-delimited JSONL file flushed and `fsync`ed on every write (`apex/desk/venue_spine.py`). Every state transition appends a new line; `latest_by_id()` folds lines in file order and **ignores any torn trailing line lacking a terminating `\n` or valid UTF-8 JSON**.

```text
[ABSENT]
   │  1. health gate (may_send_in_health)
   │  2. cloid format validation (profile regex + max_len)
   │  3. journal gate (can_submit + no other pending unknown on same venue/coin)
   │  4. SentJournal.record_intent()  <-- FSYNCED TO DISK BEFORE TRANSPORT CALL
   ▼
[intent]  (PENDING)
   ├── transport returns filled / partial-IOC-filled ──► record_outcome("filled")    [TERMINAL_FILLED]
   ├── transport returns resting GTC                 ──► record_outcome("open")      [TERMINAL_FILLED]
   ├── transport returns deterministic reject/cancel ──► record_outcome("rejected"|"cancelled") [TERMINAL_CLOSED]
   ├── transport raises TimeoutError / 429 / 503 /
   │   ConnectionError                               ──► record_outcome("unknown")   [PENDING]
   └── process crashes before record_outcome         ──► stays "intent" on disk      [PENDING]

[intent | unknown]  (PENDING -- ALL RESENDS REFUSED)
   │  reconcile_unknown() calls adapter.lookup(client_id)
   ├── lookup -> "filled"                            ──► record_outcome("filled", filled_qty, avg_px) [TERMINAL_FILLED]
   ├── lookup -> "open"                              ──► record_outcome("open", ...)                  [TERMINAL_FILLED]
   ├── lookup -> "cancelled"|"rejected"|"not_found"  ──► record_outcome(status)                       [TERMINAL_CLOSED]
   └── lookup -> "unknown" (or raises)               ──► stays PENDING; resend remains REFUSED
```

### Crash & Disconnect Recovery Matrix

| Failure Point | On Disk (`SentJournal`) | On Exchange | What Next Pass Concludes & Does |
|---|---|---|---|
| Crash before `record_intent` completes (or torn `record_intent` line without `\n`) | `ABSENT` (torn tail ignored) | Nothing sent (transport never invoked before `fsync`) | Normal fresh submission; zero duplicate risk. |
| Crash after `record_intent`, before request leaves host | Latest = `"intent"` (`PENDING`) | Order absent | `can_submit` returns `False` (`unknown_outcome_lookup_required`). Next pass runs `reconcile_unknown()` -> `lookup(cid)` returns `"not_found"` -> journals `"not_found"`. Original `cid` stays retired; if still desired, a fresh `leg` suffix is allocated. |
| **Timeout-after-accept** (exchange accepted/filled IOC, response dropped) | Latest = `"unknown"` (`PENDING`) | Order **filled** (absent from open orders!) | `can_submit` refuses blind resend (both same `cid` and new `leg` for the same `(venue, coin)`). `reconcile_unknown()` queries order history/fills via `lookup(cid)` -> finds `"filled"` -> records `filled_qty` and `avg_px` -> **ZERO double fills**. |
| Crash after transport returned, torn `record_outcome` line | Prior intact `"intent"` remains latest (`PENDING`) | Order filled, open, or rejected | Identical to timeout-after-accept: `reconcile_unknown()` resolves authoritative state from `lookup(cid)`. |
| Lookup endpoint down during reconciliation | Latest stays `"intent"` or `"unknown"` (`PENDING`) | Unconfirmed | Order remains `PENDING`; opening retries for that `(venue, coin)` remain strictly blocked until `lookup()` returns a definitive status. |

### `open_only` IOC Double-Fill Prevention (Binance USD-M & OKX, Audit V02)

On **Binance USD-M** (`newClientOrderId`) and **OKX** (`clOrdId`), exchange-side deduplication checks **only currently open/pending orders**. An IOC order leaves the open-order set immediately upon fill or cancellation. Therefore, re-sending the same `client_id` after an IOC fill or timeout-after-accept executes a **second fill** on the exchange. On **Deribit**, `label` has `cloid_uniqueness="none"` (zero exchange-side deduplication even for open orders).

Mandatory adapter defenses:
1. **Pre-send durable intent:** `SentJournal.record_intent()` MUST fsync before the transport is invoked.
2. **Same-ID refusal:** Once a `client_id` appears in `SentJournal` in *any* state (`intent`, `unknown`, `filled`, `open`, `cancelled`, `rejected`, `not_found`), `ProfiledCexAdapter` refuses reusing that `client_id` — specifically tagging `open_only_ioc_resend_blocked` on `open_only` venues.
3. **Same-coin unresolved-intent lock:** While *any* `client_id` for `(venue, coin)` is in `SentJournal.PENDING` (`intent` or `unknown`), `ProfiledCexAdapter` refuses submitting a new opening/IOC order on `(venue, coin)` even with a incremented `leg` suffix (`pending_unknown_coin_lookup_required`), forcing `reconcile_unknown()` to run first.
4. **Never overwrite `unknown` or `filled` on refused resend:** A blocked duplicate attempt returns `OrderLookup(status="rejected", detail=...)` without appending a misleading `"rejected"` row over an existing `"unknown"` or `"filled"` record in `SentJournal`.

---

## 3. Concurrency & Failure Modes (GROUND_TRUTH §0.3.2)

| Failure Mode | Mitigation & Adapter Invariant |
|---|---|
| **Sequence gaps / missed fill events** | Reconciliation polls both `lookup(client_id)` for every pending intent and `fills(since_ms)` / position snapshots; fills are deduplicated by `venue_order_id` / `fill_id`. |
| **Out-of-order / late fills** | Order state tracks cumulative `filled_qty` and weighted `avg_px`; late fills discovered during `reconcile_unknown()` update `SentJournal` monotonically from `PENDING` to `filled`. |
| **Partial fills (IOC & cancel/replace)** | IOC partial fills fill available book depth, cancel the unfilled remainder, update position/fees strictly by `filled_qty`, and record `status="filled"` with exact `filled_qty < requested_qty` and detail `partial_fill_ioc`. GTC partial fills leave `remaining_qty` resting (`status="open"`); `cancel()` cancels only the unfilled remainder without discarding the already-filled leg. |
| **Stale books & clock skew** | Exchange event timestamps, receipt timestamps, and PC wall clock are never mixed (GROUND_TRUTH §0.2). `FakeCexTransport` uses an injectable deterministic logical clock (`clock_ms`) so rate-limit windows and fill timestamps are reproducible. Live adapters (future work) must enforce Binance's `recvWindow` (default 5000 ms, >1000 ms ahead rejected) and quote-age limits before signing. |
| **Second loop / concurrent writer on same account** | One writer per venue journal; foreign fills (missing or unrecognised `apx`/`0x` prefix) are surfaced during fill reconciliation and must halt openings (Audit V03). |
| **Rate limits (`429` / `418` / `10006` / `10028`)** | Per-venue `VenueRateLimiter` meters weight/credits and order count locally and reserves a 20% headroom floor exclusively for `reduce_only`, `cancel`, and `lookup` calls. Critical throttling errors (Binance `418` IP ban, Bybit `403`, Deribit `10028` session kill) automatically transition the adapter to `VenueHealth.DEGRADED` so new openings stop immediately while reductions/cancels remain authorized. |
| **Torn journal file** | Every `SentJournal` append is newline-terminated and `fsync`ed; readers skip incomplete trailing lines without `\n` or invalid JSON. On startup and before writing/reconciling, `ProfiledCexAdapter` isolates any unterminated torn tail append-only (` #TORN_TAIL\n`) so the torn fragment remains unparseable and newly appended outcomes start cleanly on a new line instead of concatenating onto corrupt trailing bytes. |

---

## 4. Per-Venue Rate-Limit Metering Budgets

Default conservative local budgets configured in `apex/desk/cex_adapters.py` (`DEFAULT_RATE_LIMITS`), reserving 20% capacity (`reserve_ratio=0.20`) so opening traffic throttles before emergency cancellations or reductions are starved:

| Venue | Request Weight / Credit Budget | Order-Rate Budget | Per-Call Cost | Critical Error Codes (Auto-Degrade Health) |
|---|---|---|---|---|
| `binance` | `1200` weight / `60,000 ms` | `300` orders / `10,000 ms` | `1` weight | `418` (IP ban), `429` (rate limit) |
| `bybit` | `600` req / `5,000 ms` | `10` create-order / `1,000 ms` | `1` req | `403` (IP lockout >= 10m), `10006` (UID limit) |
| `okx` | `60` req / `2,000 ms` (per endpoint/instrument) | `60` orders / `2,000 ms` | `1` req | `50011` / `429` |
| `deribit` | `50,000` credit pool / `5,000 ms` window (10,000/s refill) | `20` matching-engine orders / `1,000 ms` | `500` credits | `10028` (`too_many_requests`, **terminates session**) |

---

## 5. Sizing, Quantization & Margin-Currency Math Specification (GROUND_TRUTH §0.2 & §6.6)

All venue-boundary rounding uses exact `Decimal` quantization (`quantize_step`):
- **Price quantization:** buy limit prices round **down** (`ROUND_DOWN`) to `tick_size`; sell limit prices round **up** (`ROUND_UP`) to `tick_size` (never worsening the authorized limit bound).
- **Quantity quantization:** order size always rounds **down** (`ROUND_DOWN`) to `lot_size` (never exceeding authorized risk).
- **No fills at mid:** `FakeCexTransport` quotes `bid = mid * (1 - spread_bp / 20000)` and `ask = mid * (1 + spread_bp / 20000)` with positive `spread_bp` and charges `PROFILES[venue].taker_bp` (or `maker_bp` on resting fills).
- **Minimum notional:** Opening orders (`reduce_only=False`) with `notional_usd < spec.min_notional` are rejected (`below_min_notional`). Full reduce-only closes of an existing position are permitted below `min_notional` so dust cannot trap an account open; reduce-only orders are clamped to `|current_position|` and rejected if they would increase exposure (`reduce_only_would_increase`).

### Contract & Margin-Currency Accounting Models

1. **Linear coin-sized USDT-margined (`binance`, `bybit`):**
   - `qty_exec = floor_step(qty_coin, lot_size)`, `notional_usd = qty_exec * fill_px`.
   - Realized PnL (USDT) on closing `closed_qty` with prior sign $s \in \{+1, -1\}$: $s \cdot \text{closed\_qty} \cdot (\text{fill\_px} - \text{entry\_px})$.
   - Margin used (USDT): $|\text{pos\_coin}| \cdot \text{mark\_px} / L$.
2. **Linear contract-sized USDT-margined (`okx`, `contract_unit="contract_ctVal"`):**
   - `contracts = floor_step(qty_coin / ctVal, lot_size)`, `qty_exec = contracts * ctVal`, `notional_usd = qty_exec * fill_px`.
   - `OrderLookup.filled_qty` reports base-coin units (`qty_exec`) for spine consistency; fill metadata also records `contracts` and `contract_value`.
3. **Linear USDC-margined (`hyperliquid` / linear USDC):**
   - Collateral and PnL denominated in `USDC`; treated as an independent margin pool from `USDT` venues (no cross-stablecoin or cross-venue margin netting).
4. **Inverse coin-margined (`deribit`, `contract_unit="inverse_usd"`, `margin_currency="BTC/ETH"`):**
   - Contracts are sized in USD face value (`contract_value = $10` for BTC-PERPETUAL, `$1` for ETH-PERPETUAL):
     `contracts = floor_step((qty_coin * mark_px) / contract_value, lot_size)`, `usd_notional = contracts * contract_value`.
   - Realized and unrealized PnL are earned in the **base collateral coin** (BTC or ETH):
     $$\text{PnL}_{\text{coin}} = s \cdot \text{usd\_notional} \cdot \left(\frac{1}{\text{entry\_px}} - \frac{1}{\text{px}}\right)$$
   - Fee in collateral coin: $(\text{usd\_notional} / \text{fill\_px}) \cdot (\text{fee\_bp} / 10{,}000)$.
   - Margin used in collateral coin: $|\text{usd\_notional}| / (\text{mark\_px} \cdot L)$, reported to `VenueSnapshot` at USD mark `margin_coin * mark_px`.
   - **Convexity hazard:** When BTC falls, both USD collateral value and USD-equivalent free margin shrink faster than linear USDT margin. Therefore `CrossVenueRiskBook` evaluates every venue's `margin_used_usd / equity_usd` strictly independently and never nets margin across venues.

---

## 6. Coordinated Cross-Venue `HALT` / `FLATTEN` Fan-Out & Safety Gates

1. **`VenueHealth` invariant (`may_send_in_health`):**
   - `UP`: openings, reductions, and cancels allowed.
   - `DEGRADED` / `HALTED`: **all new openings (`reduce_only=False`) are blocked** before reaching transport; **all reductions (`reduce_only=True`) and `cancel()` calls remain permitted**.
2. **`MultiVenueDeskRouter` fan-out invariants:**
   - Coordinates a shared `CrossVenueRiskBook` across heterogeneous `MultiVenueAdapter` implementations (`hyperliquid`, `intafaced`, `binance`, `bybit`, `okx`, `deribit`).
   - `halt_all(reason)` sets router-level `halted=True` and invokes `CrossVenueRiskBook.fanout_halt(...)`. Each venue transitions to `VenueHealth.HALTED` and cancels resting open orders.
   - `flatten_all(reason)` sets router-level `halted=True` and invokes `CrossVenueRiskBook.fanout_flatten(...)`. Each venue cancels open orders, reconciles best-effort, and submits reduce-only closing orders for every non-zero position (reporting `"flattened"` only when `unclosed == []`, otherwise `"flatten_incomplete"` with `unclosed` and `flatten_left`).
   - **Strict fault isolation:** An exception raised by any venue (network timeout, `429`/`418`, `10028` disconnect, bad response) is captured in `{venue: {"ok": False, "error": ...}}` and **NEVER** prevents any remaining healthy venue from halting or flattening.
3. **`paper_only=True` shipping gate (GROUND_TRUTH §0.3.3):**
   - `ProfiledCexAdapter` and all four factory functions (`make_binance_adapter`, `make_bybit_adapter`, `make_okx_adapter`, `make_deribit_adapter`) ship strictly `paper_only=True` by default.
   - Passing any transport that is not a `FakeCexTransport` raises `PaperOnlyViolationError` (`PermissionError`) unless `allow_live=True` is explicitly passed by the caller.
   - `apex/desk/cex_adapters.py` contains **zero** HTTP/socket/signing libraries, **zero** live URLs, and **zero** key/secret handling (enforced by AST static test in `tests/test_cex_adapters.py`).
