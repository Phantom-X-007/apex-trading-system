# Universal CCXT 100+ Exchange Multi-Venue Architecture

Status: Design & offline paper implementation (`paper_only=True` default; live execution strictly OFF).
Governing rules: `docs/GROUND_TRUTH.md` (§0.1–§0.3, §1.1–§1.2, §4, §6), `apex/desk/venue_spine.py` (`MultiVenueAdapter`, `SentJournal`, `VenueHealth`, `CrossVenueRiskBook`), and `apex/venue_profiles.py`.

---

## 1. Purpose, Scope & Non-Negotiable Safety Boundaries

APEX today executes live only on Hyperliquid (`order_path = "live"`, disarmed unless owner-armed) and tracks five profiled crypto venues (`hyperliquid`, `binance`, `okx`, `bybit`, `deribit`) plus non-CCXT venues (`icmarkets`, `polymarket`, `kalshi`, `solana_dex`) in `apex/venue_profiles.py`. Scaling research, funding-dispersion arbitrage, cross-venue hedging, and consolidated risk/wallet telemetry across CCXT's **100+ spot, perpetual swap, and futures exchanges** (110 exchanges in installed `ccxt 4.5.45`) cannot rely on ad-hoc per-exchange scripts.

`apex/desk/ccxt_universe.py` introduces a universal capability-driven discovery engine, adapter, deterministic simulator, and read-only wallet aggregator bound to APEX's `MultiVenueAdapter` spine with six absolute guardrails:

1. **Paper-only by default (`paper_only=True`):** `UniversalCcxtAdapter` refuses to submit orders to any non-simulated exchange unless BOTH `paper_only=False` AND `allow_live=True` are explicitly supplied **and** the non-withdrawal capability check passes.
2. **Zero withdrawals (`WithdrawalForbiddenError`):** The adapter never exposes, proxies, or invokes `withdraw()` or fund-transfer endpoints. Calling `adapter.withdraw(...)` or `adapter.transfer(...)` raises `WithdrawalForbiddenError` unconditionally. Live mode also refuses any API key whose permission metadata reports withdrawal capability (`withdraw`, `enableWithdrawals`, `canWithdraw`, `full_custody`).
3. **Zero hardcoded credentials & zero live network calls in tests:** No API keys, secrets, passphrases, or wallet private keys exist anywhere in code or fixtures. `discover_ccxt_venues()` reads static CCXT class descriptors (`cls().describe()`) with zero socket/HTTP I/O.
4. **Fixed-point boundary (`GROUND_TRUTH §0.2`):** Order prices and sizes crossing the venue boundary are ALWAYS formatted via `exchange.price_to_precision(symbol, price)` and `exchange.amount_to_precision(symbol, amount)`. Hand-rounding at the venue boundary is forbidden.
5. **Hyperliquid builder-fee suppression (`GROUND_TRUTH §1.1`):** Any Hyperliquid exchange wrapped by `UniversalCcxtAdapter` automatically receives `CCXT_QUIET = {"builderFee": False, "refSet": True}` so CCXT never silently signs a `setReferrer` action or approves a per-order builder fee.
6. **No cross-venue margin netting (`venue_spine.py`):** Per-venue equity and margin utilization are evaluated strictly per venue; surplus collateral on Venue A never offsets margin stress on Venue B.

---

## 2. Tiered Rollout Across CCXT's 100+ Exchanges

Not all CCXT exchanges share the same liquidity, API stability, custody model, or operational risk. APEX partitions the discovered universe into three rollout tiers and enforces an explicit promotion ladder.

### 2.1 Venue Tiers

| Tier | Category | Representative CCXT IDs | Product & Capability Profile | Onboarding Gate |
|---|---|---|---|---|
| **Tier 1** | Deep primary perp & spot venues | `hyperliquid`, `binance`, `binanceusdm`, `binancecoinm`, `okx`, `bybit`, `deribit`, `bitget`, `gate`, `gateio`, `kucoin`, `kucoinfutures`, `kraken`, `krakenfutures`, `coinbase`, `coinbaseadvanced`, `coinbaseinternational` | Deep L2 books, institutional sub-accounts, IP-allowlisted non-withdrawal keys, mature `fetchOrder` / `fetchL2OrderBook` / WebSocket (`pro`) support; primary perp funding and cross-venue carry venues | Verified `venue_profiles.PROFILES` entry (carry clock, anchor, fees, contract unit, cloid uniqueness) + deterministic paper soak + testnet reconciliation + explicit owner authorization |
| **Tier 2** | Regional & long-tail spot/arb venues | `mexc`, `htx`, `bingx`, `phemex`, `bitmex`, `cryptocom`, `bitfinex`, `bitstamp`, `gemini`, `upbit`, `bithumb`, `blofin`, `woo`, `coinex`, `ascendex`, `whitebit`, `bitmart`, `poloniex`, `indodax`, `tokocrypto`, etc. | Wider spreads, regional fiat/stablecoin rails, heterogeneous `fetchOrder` (`emulated` or absent), diverse rate limits and cloid rules | Public market-data discovery & offline paper simulation first; symbol-level carry interval, fee tier, cloid uniqueness, and rate-limit model empirically measured before any testnet/paper routing |
| **Tier 3** | DEX, L2 CLOB & hybrid venues | `dydx`, `apex`, `aster`, `paradex`, `grvt`, `lighter`, `derive`, `aftermath`, `hibachi`, `modetrade`, `woofipro`, `wavesexchange` *(plus `hyperliquid` bridged to Tier 1)* | On-chain or hybrid settlement (`describe()["dex"] == True`), wallet/session-key signing, smart-contract collateral | Additional **custody & signer audit** verifying signing keys cannot withdraw or transfer collateral off-venue (analogous to HL `agentSendAsset`/`cDeposit2` and Solana full-custody warning in `venue_profiles.py`) |

### 2.2 Promotion Ladder (Never Self-Promoting)

```text
DISCOVERED (offline ccxt.exchanges metadata)
  │  Static capability & fee classification; zero credentials
  ▼
RESEARCH_ONLY (public L2 / OHLCV / funding recorders)
  │  Verified funding clock (interval_h, anchor_h), contractSize, fee schedule
  ▼
PAPER_SIM (UniversalCcxtAdapter with paper_only=True + FakeCcxtExchange / shadow book)
  │  Deterministic crash, timeout-after-accept, partial-fill, and 429 fault tests pass
  ▼
TESTNET_SOAK (isolated testnet sub-account, withdraw OFF, IP allow-list)
  │  Reconciled fills, zero foreign fills, measured slippage & rate-limit headroom
  ▼
MAINNET_CAPPED (explicit allow_live=True + non-withdrawal verified + owner-armed cap)
```

---

## 3. Dynamic Capability Discovery Engine (`discover_ccxt_venues`)

Before instantiating or routing to any CCXT exchange, APEX inspects its static descriptor offline via `discover_ccxt_venues(ccxt_module=None)`:

1. **Zero network I/O:** Iterates `sorted(ccxt_module.exchanges)`, constructs each class with `{"enableRateLimit": True}` (and `options=CCXT_QUIET` for `hyperliquid`), and reads `describe()`. No HTTP requests, no `load_markets()`, no DNS lookups, and no sockets are opened.
2. **Tri-state capability parsing:** CCXT's `has` dictionary uses `True`, `'emulated'`, `False`, and `None`. APEX inspects and records:
   - Market classes: `spot`, `swap`, `future`, `option`, `dex`
   - Order lifecycle: `createOrder`, `cancelOrder`, `fetchOrder`, `fetchOpenOrders`, `fetchClosedOrders`, `fetchMyTrades`
   - Market data & carry: `fetchL2OrderBook` / `fetchOrderBook`, `fetchFundingRate` / `fetchFundingRates`, `ws` / `pro`
   - Account telemetry: `fetchBalance`, `fetchPositions`
   - Emulated methods (e.g., `fetchOrder == 'emulated'`) are explicitly flagged because emulated lookups frequently fan out into `fetchOpenOrders` + `fetchClosedOrders`, multiplying rate-limit weight.
3. **Fee defaults (unverified until confirmed in account):** Extracts base-tier `maker` and `taker` fractions from `fees.swap`, `fees.linear.trading`, `fees.trading`, and `fees.spot`, converts to basis points (`rate * 10_000`), and marks them **unverified** unless backed by `apex.venue_profiles.PROFILES[venue].verified`.
4. **APEX profile linkage:** Reports `has_apex_profile` (exact key in `venue_profiles.PROFILES`), `apex_profile_name` (exact key or documented family alias such as `binanceusdm` -> `binance`), and `apex_verified_fields` (only exact-match verified URL keys, never fabricating verification for unverified derivatives).

---

## 4. Mandatory `GROUND_TRUTH §0.3` Safety Protocol

### 4.1 Order Lifecycle State Transitions (`§0.3.1`)

Every order across all 100+ CCXT venues obeys the same append-only `SentJournal` state machine (`flush()` + `os.fsync()` on every transition):

```text
NEW
 │  1. Mode & custody gate: paper_only / allow_live + non-withdrawal verified
 │  2. Health gate: may_send_in_health(health, reduce_only)
 │  3. Per-venue rate-limit gate (opening orders only; reduce_only uses reserve)
 │  4. Capability check: has["createOrder"]
 │  5. Cloid encoding & sanitization (venue alphabet + max_len)
 │  6. Journal gate: can_submit(venue, cloid) + not in _boot_pending_cloids
 │  7. Boundary precision: ex.price_to_precision & ex.amount_to_precision
 │  8. Durable write: SentJournal.record_intent(...) + fsync
 ▼
INTENT_PERSISTED ──(timeout / disconnect / 429 / exception)──► UNKNOWN
 │                                                                │
 │ (create_order returns order dict)                              │ reconcile_unknown()
 ▼                                                                │ lookup(cloid)
OPEN ◄────────────────────────────────────────────────────────────┤
 │  ├── partial fills (status remains OPEN, filled_qty increases) │
 │  ├── full fill ────────────────────────► FILLED ◄──────────────┤
 │  ├── cancel() (remaining = 0) ─────────► CANCELLED ◄───────────┤
 │  └── exchange reject ──────────────────► REJECTED ◄────────────┤
 └────────────────────────────────────────► NOT_FOUND ◄───────────┘
```

### 4.2 Crash & Disconnect Recovery Matrix (`§0.3.1`)

| Failure Scenario | On Disk (`SentJournal`) | On Exchange | Next-Pass Action | Invariant Preserved |
|---|---|---|---|---|
| Crash before `record_intent` fsync | Absent (or torn tail ignored on read) | Absent | Same `(cycle_id, coin, leg)` produces same `cloid`; `can_submit` returns `True` | Clean single submission |
| Crash after `record_intent` fsync, before wire send | `status="intent"` | Absent (`not_found`) | Startup loads `cloid` into `_boot_pending_cloids`; blind resend refused (`unknown_outcome_lookup_required`); `reconcile_unknown()` calls `lookup(cloid)` -> `not_found` | Recorded as `not_found`; retry MUST advance `leg` suffix |
| Timeout/disconnect AFTER exchange accept | `status="intent"` -> `"unknown"` | `open` or `filled` | Blind resend strictly refused; `reconcile_unknown()` runs `lookup(cloid)` (`fetchOrder` -> `fetchOpenOrders` -> `fetchClosedOrders`/`fetchMyTrades`) -> records `filled`/`open` + `filled_qty` + `avg_px` | **Zero double fills** even on `open_only` venues (Binance, OKX) |
| Crash after response received, before `record_outcome` | `status="intent"` | `open` or `filled` | Startup refuses resend via `_boot_pending_cloids` until `reconcile_unknown()` queries exchange | Journal converges to exchange truth |
| Disconnect during `cancel(cloid)` | `status="open"` | `cancelled`, `open`, or `filled` (filled in flight) | Run `lookup(cloid)` + `fills(since_ms)` before updating exposure or re-quoting | Never assumes cancelled qty is zero-filled |
| Torn tail line in `SentJournal` | Incomplete UTF-8 / JSON lacking `\n` | May be `open` or `filled` | `SentJournal.latest_by_id()` ignores torn tail; reconciliation scans `open_orders()` & `fills()` | Own-prefix orders recovered; foreign-prefix orders trigger `HALTED` |

### 4.3 Concurrency & Failure Modes (`§0.3.2`)

| Failure Mode | Detection | Immediate Reaction | Recovery Contract |
|---|---|---|---|
| **Sequence gaps / clock regressions** | L2 book timestamp moves backward or `recv_ms - event_ms > max_book_age_ms` | Transition venue to `VenueHealth.DEGRADED`; block new openings | Restore `UP` only after fresh uncrossed book arrives and `reconcile_unknown()` passes |
| **Stale or crossed L2 book** | `best_bid <= 0`, `best_ask <= 0`, `best_bid >= best_ask`, or age exceeds `max_book_age_ms` | Transition venue to `VenueHealth.DEGRADED`; block new openings | Keep reductions/cancels live; require explicit fresh book + recovery |
| **Out-of-order / duplicate fills** | `fetch_my_trades` returns non-monotonic timestamps or replayed trade IDs | Deduplicate by exchange trade ID (`fill_id`) | Fill accounting is permutation- and replay-invariant |
| **Partial fills during cancel/replace** | `cancel()` completes while `filled > 0` or order already filled in flight | Reconcile exact `filled_qty` via `lookup(cloid)` and `fills()` first | Any replacement order MUST use a new `leg` suffix (`new cloid`) sized to remaining inventory |
| **HTTP 429 / 418 rate-limit burst** | Exchange raises rate-limit error | Isolate fault to that venue's `VenueRateLimiter` (exponential backoff); degrade ONLY that venue; reserve emergency quota for `cancel()` & `reduce_only` | Other venues continue uninterrupted; venue recovers after backoff window expires |
| **Second loop / foreign fill** | Open order or fill carries a `cloid` outside APEX's prefix or absent from `SentJournal` | Transition venue to `VenueHealth.HALTED`; block all openings; cancel own resting orders | Manual operator inspection required before resuming |
| **Missing `fetchOrder` capability** | Venue `has["fetchOrder"]` is `False` or `None` | `lookup()` automatically falls back to `fetchOpenOrders` -> `fetchClosedOrders` -> `fetchMyTrades` matching `clientOrderId` | If all lookup channels fail or are absent, return `status="unknown"` (fail closed; never fabricate `not_found`) |
| **Torn journal file** | Trailing line without `\n` or invalid JSON | Ignored safely by `SentJournal.latest_by_id()` | Startup reconciles against `open_orders()` and `fills()` |

### 4.4 Hard Invariants

- **I1 (Pre-Send Durability):** `SentJournal.record_intent` flushes and fsyncs before `exchange.create_order` is ever called.
- **I2 (Lookup-Before-Resend):** No `cloid` in `intent` or `unknown` (including across process restarts) can be submitted until `reconcile_unknown()` resolves it via `lookup()`.
- **I3 (Zero Double Fills):** Journal gating prevents re-submitting any filled, open, pending, or previously used `cloid` even on `open_only` venues where the exchange itself would accept and double-fill a resent IOC `cloid`.
- **I4 (Precision Delegation):** Every price and quantity sent to `create_order` originates from `exchange.price_to_precision` and `exchange.amount_to_precision`.
- **I5 (Reduction-Always-Allowed):** `VenueHealth.DEGRADED`, `VenueHealth.HALTED`, and opening rate-limit backoff NEVER block `reduce_only=True` orders, `cancel()`, `halt()`, or `flatten()`.
- **I6 (Paper Default & Zero Withdrawal):** Live execution requires explicit `paper_only=False`, `allow_live=True`, and verified non-withdrawal API permissions; `withdraw()` and `transfer()` always raise `WithdrawalForbiddenError`.
- **I7 (Hyperliquid Builder-Fee Suppression):** Hyperliquid adapters always enforce `CCXT_QUIET = {"builderFee": False, "refSet": True}`.
- **I8 (Per-Venue Isolation):** Rate limits, health states, margin ratios, and balance-fetch errors are isolated per venue; failure on one venue cannot corrupt another.

---

## 5. Unified `cloid` Sanitization Across Arbitrary Venues

Exchanges impose incompatible client order ID rules:

| Venue / Family | Allowed Format | Max Len | Uniqueness | APEX Encoding |
|---|---|---|---|---|
| `hyperliquid` | `^0x[0-9a-f]{32}$` | 34 | `unverified` | `"0x" + sha256[:32]` (via `venue_spine.encode_client_id`) |
| `okx` / `okxus` / `myokx` | `^[A-Za-z0-9]{1,32}$` | 32 | `open_only` | `"apx" + sha256[:29]` |
| `binance` / `binanceusdm` / `binancecoinm` | `^[\.A-Z:/a-z0-9_-]{1,36}$` | 36 | `open_only` | `"apx-" + sha256[:32]` |
| `bybit` | `^[A-Za-z0-9_-]{1,36}$` | 36 | `account` | `"apx-" + sha256[:32]` |
| `deribit` | `^[A-Za-z0-9_-]{1,64}$` | 64 | `none` | `"apx-" + sha256[:32]` |
| `gate` / `gateio` | `^t-[A-Za-z0-9_-]{1,28}$` | 30 | `open_only` | `"t-apx" + sha256[:23]` |
| `coinbase` / `coinbaseadvanced` / `coinbaseinternational` | UUID-compatible hex+dash | 36 | `account` | Deterministic UUIDv4-formatted sha256 (`8-4-4-4-12`) |
| `kraken` / `krakenfutures` / `kucoin` / `bitget` / default CCXT | `^[A-Za-z0-9]{1,32}$` | 32 | conservative `open_only` | `"apx" + sha256[:25]` (28 alphanumeric chars) |

`UniversalSentJournal(SentJournal)` preserves full `venue_spine.SentJournal` compatibility for all venues in `apex.venue_profiles.PROFILES` while extending strict V02 non-reuse gating to every discovered CCXT exchange ID without mutating `apex/venue_profiles.py`.

---

## 6. API-Key Zero-Withdrawal Policy & Sensitive-Data Scrubbing

1. **Structural prohibition:** `UniversalCcxtAdapter.withdraw()` and `UniversalCcxtAdapter.transfer()` unconditionally raise `WithdrawalForbiddenError`. No code path inside `apex/desk/ccxt_universe.py` invokes `exchange.withdraw` or `exchange.transfer`.
2. **Pre-live permission gate:** When `paper_only=False` and `allow_live=True` on a non-simulated exchange, `verify_non_withdrawal_capability()` inspects API key permissions (via injectable `key_permission_checker` or exchange metadata). Any truthy withdrawal/custody flag (`withdraw`, `enableWithdrawals`, `canWithdraw`, `withdrawal`, `withdrawals`, `full_custody`) or missing non-withdrawal confirmation immediately raises `WithdrawalForbiddenError`.
3. **IP allow-list & sub-account isolation:** Live keys (when eventually authorized by the owner) must be trade-only sub-account keys with withdrawals disabled and IP allow-listing enabled.
4. **Telemetry scrubbing:** `MultiVenueWalletAggregator` strips all raw `info` blobs and recursively removes any key matching credential patterns (`secret`, `password`, `private`, `apikey`, `api_key`, `passphrase`, `signature`, `token`, `auth`, `mnemonic`, `seed`, `cookie`, `credential`, `headers`).

---

## 7. Mathematical Specification: Multi-Venue Wallet & Risk Aggregation (`GROUND_TRUTH §6.6`)

Let $\mathcal{V}$ be the set of connected CCXT adapters and $t$ the read-only snapshot timestamp (naive UTC ms).

1. **Currency-to-USD normalization:**
   For each currency $c$ held on venue $v$ with total balance $b_{v,c} \ge 0$, free balance $f_{v,c}$, and used balance $u_{v,c}$:
   $$p_{v,c} = \begin{cases} 1.0 & c \in \{\text{USD}, \text{USDC}, \text{USDT}, \text{FDUSD}, \text{DAI}, \text{USDE}, \text{PYUSD}\} \text{ (unless overridden)} \\ p^{\text{mark}}_{v,c} & \text{coin-margined / spot asset with positive mark or override price} \end{cases}$$
   *(Assumption: USD stablecoins are normalized at 1.0 USD unless `price_overrides` supplies live peg marks; depeg risk is explicitly noted and stress-testable via `price_overrides`.)*

2. **Hyperliquid unified-account non-double-counting (`GROUND_TRUTH §1.1`):**
   If venue $v$ reports `userAbstraction == "unifiedAccount"`, spot USDC already backs perp `accountValue`:
   $$E_v = b_{v,\text{spot\_USDC}} \quad (\text{never } b_{v,\text{spot\_USDC}} + \text{perp\_accountValue}).$$
   Otherwise:
   $$E_v = \sum_{c} b_{v,c} \cdot p_{v,c} + \text{uPnL}^{\text{unincluded}}_v.$$

3. **Per-venue margin utilization (no cross-venue margin netting):**
   $$m_v = \begin{cases} M_v / E_v & E_v > 0 \\ 1.0 & E_v \le 0 \land M_v > 0 \\ 0.0 & \text{otherwise} \end{cases}$$
   where $M_v \ge 0$ is margin used on venue $v$ in USD.

4. **Per-venue concentration share & Herfindahl index:**
   $$E_{\text{tot}} = \sum_{v \in \mathcal{V}} \max(0, E_v), \qquad s_v = \begin{cases} \max(0, E_v) / E_{\text{tot}} & E_{\text{tot}} > 0 \\ 0.0 & \text{otherwise} \end{cases}, \qquad \text{HHI} = \sum_{v \in \mathcal{V}} s_v^2.$$

5. **Cross-venue signed net and gross asset exposure:**
   Each position $(v, \text{sym})$ is normalized to its base asset $a = \text{base}(\text{sym})$ with signed USD notional:
   $$x_{v,a} = \text{sign}_{v,a} \cdot |\text{contracts}_{v,a}| \cdot \text{contractSize}_{v,a} \cdot p^{\text{mark}}_{v,a}$$
   (with $\text{sign} = +1$ for long and $-1$ for short). Across venues:
   $$N_a = \sum_{v \in \mathcal{V}} x_{v,a}, \qquad G_a = \sum_{v \in \mathcal{V}} |x_{v,a}|, \qquad G_{\text{tot}} = \sum_{a} G_a, \qquad N_{\text{tot}} = \sum_{a} N_a.$$

6. **Risk spine integration:**
   Each venue snapshot converts directly into `apex.desk.venue_spine.VenueSnapshot(venue, equity_usd, margin_used_usd, positions_usd, health)` and feeds `CrossVenueRiskBook(max_venue_share, max_venue_margin_use).summarize(snapshots)` for uniform breach reporting and `fanout_halt` / `fanout_flatten` orchestration.

---

## 8. All-Vertical Expansion (`spot`, `perp`, `future`, `option`, `dex`)

CCXT's 110 exchanges span five distinct trading verticals that APEX classifies deterministically offline via `discover_ccxt_venues()`, `filter_venues_by_vertical()`, and `vertical_matrix()`:

| Vertical | CCXT Signal | Representative Venues | Key Risk / Accounting Nuance |
|---|---|---|---|
| `spot` | `has["spot"]` | `binance`, `coinbase`, `kraken`, `okx`, `upbit`, `bitstamp` | Cash-settled; no funding carry; base-asset spot balances carry spot price risk in `MultiVenueWalletAggregator` |
| `perp` | `has["swap"]` | `hyperliquid`, `binanceusdm`, `okx`, `bybit`, `bitget`, `gate`, `kucoinfutures` | Distinct funding clocks (`1h`, `4h`, `8h`), `ctVal` contract multipliers (OKX), `open_only` cloid dedup |
| `future` | `has["future"]` | `binance`, `okx`, `deribit`, `krakenfutures`, `bitget`, `gate` | Dated expiry (`-YYMMDD`), cash-and-carry basis convergence instead of periodic funding |
| `option` | `has["option"]` | `deribit`, `okx`, `bybit`, `binance`, `derive`, `delta` | Non-linear payoff; exposure tracked with delta-adjusted notional when `delta` is exposed (else flagged gross notional), inverse coin margin |
| `dex` | `describe()["dex"]` or `KNOWN_DEX_VENUES` | `hyperliquid`, `dydx`, `paradex`, `apex`, `aster`, `grvt`, `lighter`, `derive` | On-chain/session signer custody audit mandatory; Hyperliquid `CCXT_QUIET` enforced automatically |

### 8.1 Cross-Venue Funding & Carry Normalization (`scan_cross_venue_funding`)

Per `GROUND_TRUTH §1.2`, raw per-interval funding rates MUST NEVER be compared across venues with different settlement clocks. For each venue $v$ reporting rate $r_v$ over interval $h_v \in \{1, 4, 8\}$ hours:

$$R^{\text{ann}}_v = \text{annualised}(r_v, h_v) = r_v \cdot \frac{24}{h_v} \cdot 365.$$

For any candidate hedged pair (short venue $A$, long venue $B$) over assumed holding horizon $D$ days (default $D = 30$) with per-side fee $f_A, f_B$ (in bp):

$$\text{gap}^{\text{gross}}_{A,B} = R^{\text{ann}}_A - R^{\text{ann}}_B, \qquad c^{\text{rt}}_{A,B} = 2(f_A + f_B)\cdot 10^{-4}, \qquad \text{gap}^{\text{net}}_{A,B} = \text{gap}^{\text{gross}}_{A,B} - c^{\text{rt}}_{A,B} \cdot \frac{365}{D}.$$

### 8.2 Cross-Venue Finite-Depth L2 Quote & Best-Execution Scanner (`scan_cross_venue_quotes`)

Per `GROUND_TRUTH §6.2`, no execution estimate uses the mid price. For a target base quantity $Q > 0$ across venues $\mathcal{V}$:
1. Exclude any venue whose health is not `VenueHealth.UP`, whose L2 book is stale (`recv_ms - event_ms > max_book_age_ms`), crossed (`best_bid >= best_ask`), or lacks sufficient cumulative L2 depth to fill $Q$.
2. Walk finite L2 ask levels (buy) and bid levels (sell) to obtain exact depth-weighted VWAPs $P^{\text{vwap,buy}}_v(Q)$ and $P^{\text{vwap,sell}}_v(Q)$ and book-sweep slippage vs touch.
3. Apply per-side venue fee $f_v$ (in bp) to obtain effective all-in execution prices:
   $$P^{\text{eff,buy}}_v(Q) = P^{\text{vwap,buy}}_v(Q)\cdot\left(1 + f_v\cdot 10^{-4}\right), \qquad P^{\text{eff,sell}}_v(Q) = P^{\text{vwap,sell}}_v(Q)\cdot\left(1 - f_v\cdot 10^{-4}\right).$$
4. Best buy venue minimizes $P^{\text{eff,buy}}_v(Q)$; best sell venue maximizes $P^{\text{eff,sell}}_v(Q)$; executable cross-venue net spread is:
   $$\text{edge}^{\text{net}}_{\text{bp}} = \left(\frac{\max_v P^{\text{eff,sell}}_v(Q)}{\min_u P^{\text{eff,buy}}_u(Q)} - 1\right)\cdot 10^4.$$

---

## 9. Go-Live Readiness Preflight Gate (`evaluate_live_readiness`)

Before any operator enables live trading (`paper_only=False, allow_live=True`) on a venue, `evaluate_live_readiness(adapter)` runs a strictly read-only, 9-point preflight audit (never places orders, never arms live):

1. **Non-withdrawal API key check (HARD BLOCKER):** Invokes `adapter.verify_non_withdrawal_capability()`; fails if withdrawal permissions are enabled or unconfirmed.
2. **IP allow-list & sub-account posture (HARD BLOCKER when `require_ip_allowlist=True` on CEX):** Checks `api_key_permissions` for IP restriction (`ip_restricted` / `ipRestrict`) and notes sub-account isolation.
3. **Hyperliquid `CCXT_QUIET` check (HARD BLOCKER on HL):** Verifies `exchange.options["builderFee"] is False` and `exchange.options["refSet"] is True`.
4. **DEX custody attestation (HARD BLOCKER on DEX):** For `is_dex=True` venues, verifies signer metadata explicitly confirms no off-venue withdrawal / full-custody sweep right.
5. **Capability completeness (HARD BLOCKER):** Requires `createOrder`, `cancelOrder`, `fetchBalance`, `fetchL2OrderBook`/`fetchOrderBook`, and at least one reconciliation lookup path (`fetchOrder`, `fetchOpenOrders`, `fetchClosedOrders`, or `fetchMyTrades`).
6. **Zero pending `SentJournal` unknowns (HARD BLOCKER):** Refuses go-live while `journal.pending_unknown(venue)` is non-empty; operator/boot must run `reconcile_unknown()` first.
7. **Venue health `UP` (HARD BLOCKER):** Refuses go-live if `adapter.health() != VenueHealth.UP`.
8. **Fresh uncrossed L2 book & clock skew (HARD BLOCKER):** Probes `fetch_l2_book(probe_symbol)` and verifies `not stale`, `not crossed`, and `abs(recv_ms - event_ms) <= max_clock_skew_ms` (`GROUND_TRUTH §0.2`).
9. **APEX `venue_profiles.PROFILES` audit (WARNING by default; HARD BLOCKER if `require_verified_profile=True`):** Flags missing profiles and enumerates `venue_profiles.unverified(venue)` so unconfirmed fees or funding clocks are surfaced before live capital moves.
