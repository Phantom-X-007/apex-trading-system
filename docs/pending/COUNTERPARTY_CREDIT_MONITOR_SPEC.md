# Real-Time Counterparty Credit, Exchange Solvency Early-Warning & Stablecoin Reserve Health Monitor — Formal Specification

**Status:** DRAFT specification (`docs/pending/`). **NOT** merged into `docs/HL_EDGE.md`; firm trial count (`apex/trials.py`) is unchanged; strictly **OFFLINE / ADVISORY-ONLY / DRY-RUN PLANNING**; zero network calls, zero disk I/O, zero private keys, zero automated withdrawals or order execution.

- **Implementation target:** [`apex/risk/counterparty_credit_monitor.py`](../../apex/risk/counterparty_credit_monitor.py) (pure Python standard library only; zero network; zero disk I/O; deterministic; JSON-safe outputs).
- **Verification suite:** [`tests/test_counterparty_credit_monitor.py`](../../tests/test_counterparty_credit_monitor.py).
- **Governing contracts:** `AGENTS.md` (Approval Boundaries, Quant Engineering Mandates), `docs/GROUND_TRUTH.md` (§0, §1.1–§1.2, §4, §6), and `apex/desk/treasury_router.py`.

---

## 0. Security, Authority & Fail-Closed Constitution (Absolute Mandate)

Historical crypto fund wipeouts (Mt. Gox 2014, Terra/UST 2022, FTX/Alameda 2022, SVB/USDC 2023) demonstrate that market-neutral strategies can still lose 80–100% of NAV overnight to exchange insolvency, withdrawal freezes, or settlement-stablecoin depegs. This subsystem provides deterministic, real-time early-warning credit scoring and dynamic venue capital cap throttling while enforcing hard safety boundaries:

1. **Advisory-Only & Zero Auto-Withdraw Invariant:**
   - Every `CreditAssessment`, portfolio report, and evacuation action unconditionally carries:
     - `advisory_only = True`
     - `auto_withdraw_executed = False`
     - `execution_mode = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"`
     - `requires_explicit_owner_approval = True`
     - `signed = False`
     - `broadcast = False`
   - Moving funds, flattening live venues, or initiating withdrawals ALWAYS requires explicit human owner authorization identifying the exact venue, amount, and allowlisted destination (`AGENTS.md` "Approval boundaries", `docs/GROUND_TRUTH.md` §4–§5).
   - `CreditAssessment.__post_init__` structurally rejects any attempt to instantiate an assessment with `advisory_only != True` or `auto_withdraw_executed != False`.
2. **Pure Python Standard Library Only (Zero I/O, Zero Network, Zero Keys):**
   - `apex/risk/counterparty_credit_monitor.py` imports ONLY safe pure-computation standard library modules (`dataclasses`, `decimal`, `hashlib`, `math`, `re`, `typing`).
   - Banned imports: `socket`, `http`, `urllib`, `requests`, `httpx`, `aiohttp`, `websockets`, `ccxt`, `web3`, `os`, `pathlib`, `subprocess`, `shutil`, `io`, `sqlite3`, `eth_account`, `solders`, `cryptography`, `ecdsa`, `mnemonic`, `bip_utils`.
   - Includes a recursive secret-field guard (`assert_no_secrets`) that rejects any mapping/dataclass payload containing secret/key/seed/mnemonic field names without echoing secret values.
3. **Fail-Closed Telemetry Integrity (Never Fail Open):**
   - Any `NaN`, `+Inf`, `-Inf`, wrong type (including `bool` passed where numeric expected, or non-bool passed for circuit-breaker flags), `None` on required telemetry fields, or physically impossible out-of-domain telemetry MUST NEVER silently default to healthy (`PRIME`) or crash the risk monitor with an unhandled exception.
   - Instead, corrupt fields are sanitized to `None` in output payloads, recorded in `corrupt_fields` and `triggered_flags` (`CORRUPT_TELEMETRY:<field>`, `FAIL_CLOSED_TELEMETRY_INTEGRITY`), and enforce a strict fail-closed score ceiling:
     - **Solvency-critical corrupt field** (`withdrawal_delay_ratio`, `reserve_outflow_24h_pct`, `stablecoin_peg_deviation_bp`, `manual_regulatory_or_exploit_flag`, or any core stablecoin metric) OR **$\ge 2$ corrupt fields**: score capped at $\le 15.0$ $\implies$ `CRITICAL_EVACUATE` (`0.00x` cap).
     - **Single non-solvency-critical corrupt field** (`venue_basis_anomaly_bp`, `native_token_drawdown_7d_pct`, `api_error_rate_pct`, `por_attestation_age_days`, `telemetry_age_s`, `attestation_age_days`): score capped at $\le 35.0$ $\implies$ `STRESS` (`0.10x` cap).
   - **Unmonitored live exposure fails closed:** If `allocations_usd` holds positive exposure on a venue absent from `venues_telemetry`, `evaluate_counterparty_portfolio` synthesizes a fail-closed `CRITICAL_EVACUATE` (`score = 15.0`, `cap_multiplier = 0.00`) assessment with `MISSING_VENUE_TELEMETRY`, flagging 100% of that venue's exposure as excess.
4. **Causal Freshness (`GROUND_TRUTH.md` §6.1):**
   - Telemetry carries optional `telemetry_age_s` (age of observation in seconds relative to decision time; never calls wall-clock `time.time()`/`datetime.now()`). Stale telemetry ($> 900\,\text{s}$ warn, $> 3600\,\text{s}$ critical) throttles caps downward; future/negative ages fail closed as corrupt.
5. **Determinism & Strict JSON Safety:**
   - Identical inputs produce bit-for-bit identical scores, tiers, action IDs, and narratives independent of input container iteration order.
   - Every output serializes cleanly via `json.dumps(..., allow_nan=False)`. USD allocation and excess-exposure math uses exact integer cents via `Decimal` (`ROUND_HALF_UP`) per `GROUND_TRUTH.md` §0.2.

---

## 1. Covered Venues & Stablecoin Taxonomy

### 1.1 Supported Trading Venues (`SUPPORTED_VENUES`)

Aligned with `docs/GROUND_TRUTH.md` (§0.1, §1.1–§1.2) and `apex/desk/treasury_router.py`:

| Canonical Venue | Label | Category | Default Settlement Stablecoin | Native Token (Optional) | Preferred Exit Chain | Baseline Withdrawal SLA (s) |
|---|---|---|---|---|---|---:|
| `hyperliquid` | Hyperliquid | `perp_dex` | `USDC` | `HYPE` | `arbitrum` | 240 |
| `intafaced` | Intafaced Exchange | `perp_exchange` | `USDC` | `None` | `arbitrum` | 240 |
| `binance` | Binance | `cex` | `USDT` | `BNB` | `arbitrum` | 300 |
| `bybit` | Bybit | `cex` | `USDT` | `None` | `arbitrum` | 300 |
| `okx` | OKX | `cex` | `USDT` | `OKB` | `arbitrum` | 300 |
| `deribit` | Deribit | `cex` | `USDC` | `None` | `arbitrum` | 360 |
| `ccxt` (`ccxt:<id>`) | Generic CCXT Venue | `cex` | `USDC` | `None` | `arbitrum` | 360 |

Venue identifiers are normalized case-insensitively (e.g. `"Hyperliquid"` $\to$ `"hyperliquid"`, `"CCXT:Kraken"` $\to$ `"ccxt:kraken"`). Unknown custom venues inherit the conservative `ccxt` profile and emit an informational profile tag without failing open.

### 1.2 Supported Stablecoins (`SUPPORTED_STABLECOINS`)

| Canonical Key | Display Symbol | Reserve Model | Issuer / Protocol | Baseline Redemption SLA (days) |
|---|---|---|---|---:|
| `USDC` | `USDC` | `fiat_backed_regulated` | Circle | 1.0 |
| `USDT` | `USDT` | `fiat_backed_offshore` | Tether | 1.0 |
| `USDE` | `USDe` | `crypto_delta_neutral_synthetic` | Ethena | 1.0 |
| `DAI` | `DAI` | `crypto_overcollateralized_rwa` | Sky / MakerDAO | 0.5 |

Other stablecoins (e.g. `UST`, `FDUSD`, `TUSD`, `FRAX`) are accepted under a conservative `other_unclassified` profile so historical depeg scenarios (such as Terra `UST`) are scored seamlessly.

---

## 2. Credit Score Scale, Tiers & Dynamic Venue Capital Cap Multipliers

Both venue credit assessments and stablecoin health assessments map a deterministic score $S \in [0.0, 100.0]$ onto five canonical tiers:

| Credit Tier | Score Band | Dynamic Capital Cap Multiplier $m_{\text{cap}}$ | Terminal Status | Action Posture |
|---|---:|---:|---|---|
| `PRIME` | $85.0 \le S \le 100.0$ | `1.00` | `green` | Full base venue cap (`base_venue_cap_frac`). |
| `NORMAL` | $70.0 \le S < 85.0$ | `0.75` | `blue` | Mild deterioration; cap throttled to 75% of base cap. |
| `WATCH` | $50.0 \le S < 70.0$ | `0.40` | `amber` | Elevated distress; cap cut to 40%, freeze new deposits, stage exit plan. |
| `STRESS` | $25.0 \le S < 50.0$ | `0.10` | `orange` | Acute solvency/operational stress; slash cap to 10%, initiate human-approved de-risking. |
| `CRITICAL_EVACUATE` | $0.0 \le S < 25.0$ | `0.00` | `red` | Bank-run / insolvency / exploit / depeg signature; cap = 0%, immediate human-approved full evacuation. |

**Effective Dynamic Venue Cap Formula:**
Given total portfolio exposure $E_{\text{total}} = \sum_{v \in \mathcal{V}} A_v$ and baseline single-venue cap fraction $f_{\text{base}} \in (0, 1]$ (default `0.35`, matching `treasury_router.py`'s 35% venue concentration threshold):
$$f^{\text{adj}}_v = f_{\text{base}} \cdot m_{\text{cap}}(v), \qquad C^{\text{adj}}_v = E_{\text{total}} \cdot f^{\text{adj}}_v, \qquad X^{\text{excess}}_v = \max\!\left(0,\; A_v - C^{\text{adj}}_v\right).$$
When $m_{\text{cap}}(v) = 0.00$ (`CRITICAL_EVACUATE`), $C^{\text{adj}}_v = \$0.00$ and $X^{\text{excess}}_v = A_v$ (100% of exposure flagged as excess).

---

## 3. The 8 Objective Venue Early-Warning Distress Signals

Let $\text{lerp}(x; x_0, x_1, y_0, y_1) = y_0 + (y_1 - y_0)\cdot \text{clamp}\!\left(\dfrac{x - x_0}{x_1 - x_0}, 0, 1\right)$ denote piecewise-linear interpolation.

Starting from $S_{\text{base}} = 100.0$, each valid signal $k \in \{1,\dots,8\}$ contributes a non-negative deduction $P_k \ge 0$ and an optional **hard severity ceiling** $U_k \in [0, 100]$ (so a lethal solvency signal cannot be masked by seven healthy metrics):

### Signal 1: `withdrawal_delay_ratio` ($r = \text{observed\_settlement\_s} / \text{baseline\_sla\_s}$)
- **Domain:** finite float, $r \ge 0.0$ (solvency-critical; invalid/non-finite caps score $\le 15.0$).
- **Thresholds & Flags:**
  - $r > 3.0$: `WITHDRAWAL_DELAY_WARN` (cap $U_1 \le 68.0$, `WATCH`).
  - $r > 5.0$: `WITHDRAWAL_DELAY_STRESS` (cap $U_1 \le 45.0$, `STRESS`).
  - $r > 10.0$: `WITHDRAWAL_DELAY_CRITICAL_HALT` (cap $U_1 \le 20.0$, `CRITICAL_EVACUATE`).
- **Penalty $P_1 \in [0, 45]$:**
  - $r \le 1.5 \implies 0$
  - $(1.5, 3.0] \implies 0 \to 8$
  - $(3.0, 10.0] \implies 8 \to 30$
  - $(10.0, 20.0+] \implies 30 \to 45$

### Signal 2: `venue_basis_anomaly_bp` ($b$, signed bps: venue BTC/ETH spot-or-perp vs global median index)
- **Sign Convention:** Positive $b > 0$ means the venue trades at a **premium** over global median (classic Mt. Gox / FTX capital-flight signature as trapped users bid up withdrawable crypto to escape exchange IOUs). Negative $b < 0$ represents a venue discount/dislocation.
- **Domain:** finite float, $-5000.0 \le b \le 5000.0$ (invalid/non-finite caps score $\le 35.0$).
- **Thresholds & Flags:**
  - $b > +75\,\text{bp}$: `VENUE_BASIS_PREMIUM_WARN`.
  - $b > +150\,\text{bp}$: `VENUE_CAPITAL_FLIGHT_PREMIUM` (cap $U_2 \le 45.0$, `STRESS`).
  - $b > +300\,\text{bp}$: `VENUE_CAPITAL_FLIGHT_CRITICAL` (cap $U_2 \le 22.0$, `CRITICAL_EVACUATE`).
  - $b < -100\,\text{bp}$: `VENUE_BASIS_DISCOUNT_WARN`.
  - $b < -250\,\text{bp}$: `VENUE_BASIS_DISCOUNT_CRITICAL` (cap $U_2 \le 45.0$, `STRESS`).
- **Penalty $P_2 \in [0, 35]$:**
  - Positive $b$: $\le 25 \implies 0$; $(25, 75] \implies 0 \to 6$; $(75, 150] \implies 6 \to 16$; $(150, 300] \implies 16 \to 30$; $(300, 500+] \implies 30 \to 35$.
  - Negative $d = |b|$: $\le 35 \implies 0$; $(35, 100] \implies 0 \to 5$; $(100, 250] \implies 5 \to 18$; $(250, 500+] \implies 18 \to 28$.

### Signal 3: `reserve_outflow_24h_pct` ($o$, 24h net Proof-of-Reserves / bridge TVL outflow in `%`)
- **Sign Convention:** Positive $o > 0$ = net capital outflow; $o \le 0$ = net inflow / flat ($P_3 = 0$).
- **Domain:** finite float, $-1000.0 \le o \le 100.0$ (solvency-critical; $>100\%$ or non-finite caps score $\le 15.0$).
- **Thresholds & Flags:**
  - $o > 10.0\%$: `RESERVE_OUTFLOW_24H_WARN` (cap $U_3 \le 65.0$, `WATCH`).
  - $o > 25.0\%$: `RESERVE_OUTFLOW_BANK_RUN_CRITICAL` (cap $U_3 \le 20.0$, `CRITICAL_EVACUATE`).
- **Penalty $P_3 \in [0, 40]$:**
  - $o \le 3.0 \implies 0$; $(3.0, 10.0] \implies 0 \to 8$; $(10.0, 25.0] \implies 8 \to 26$; $(25.0, 50.0+] \implies 26 \to 40$.

### Signal 4: `stablecoin_peg_deviation_bp` ($p$, absolute deviation of venue settlement stablecoin from $\$1.00$, in bps)
- **Domain:** finite float, $0.0 \le p \le 10000.0$ (solvency-critical; negative or non-finite caps score $\le 15.0$).
- **Thresholds & Flags:**
  - $p > 25\,\text{bp}$: `SETTLEMENT_STABLECOIN_PEG_WARN`.
  - $p > 100\,\text{bp}$: `SETTLEMENT_STABLECOIN_DEPEG_STRESS` (cap $U_4 \le 45.0$, `STRESS`).
  - $p > 300\,\text{bp}$: `SETTLEMENT_STABLECOIN_DEPEG_CRITICAL` (cap $U_4 \le 20.0$, `CRITICAL_EVACUATE`).
- **Penalty $P_4 \in [0, 35]$:**
  - $p \le 10 \implies 0$; $(10, 25] \implies 0 \to 4$; $(25, 100] \implies 4 \to 14$; $(100, 300] \implies 14 \to 28$; $(300, 1000+] \implies 28 \to 35$.

### Signal 5: `native_token_drawdown_7d_pct` ($d$, optional `None` or 7d drawdown magnitude in `%`)
- **Domain:** `None` (N/A where venue has no equity-like native token; $P_5 = 0$) OR finite float $0.0 \le d \le 100.0$ (non-finite or out-of-range caps score $\le 35.0$).
- **Thresholds & Flags:**
  - $d > 25.0\%$: `NATIVE_TOKEN_DRAWDOWN_WARN`.
  - $d > 50.0\%$: `NATIVE_TOKEN_CRASH_CRITICAL` (cap $U_5 \le 55.0$, `WATCH`).
  - $d > 65.0\%$: `NATIVE_TOKEN_COLLAPSE_STRESS` (cap $U_5 \le 40.0$, `STRESS`).
- **Penalty $P_5 \in [0, 25]$:**
  - $d \le 10.0 \implies 0$; $(10.0, 25.0] \implies 0 \to 5$; $(25.0, 50.0] \implies 5 \to 15$; $(50.0, 85.0+] \implies 15 \to 25$.

### Signal 6: `api_error_rate_pct` ($e$, 5xx/timeout/disconnect failure rate in `%`)
- **Domain:** finite float, $0.0 \le e \le 100.0$ (invalid/non-finite caps score $\le 35.0$).
- **Thresholds & Flags:**
  - $e > 2.0\%$: `API_ERROR_RATE_WARN`.
  - $e > 10.0\%$: `API_ERROR_RATE_STRESS`.
  - $e > 25.0\%$: `API_OUTAGE_CRITICAL` (cap $U_6 \le 45.0$, `STRESS`).
  - $e > 50.0\%$: `API_TOTAL_OUTAGE_EVACUATE` (cap $U_6 \le 22.0$, `CRITICAL_EVACUATE`).
- **Penalty $P_6 \in [0, 25]$:**
  - $e \le 0.5 \implies 0$; $(0.5, 2.0] \implies 0 \to 3$; $(2.0, 10.0] \implies 3 \to 12$; $(10.0, 25.0] \implies 12 \to 20$; $(25.0, 60.0+] \implies 20 \to 25$.

### Signal 7: `por_attestation_age_days` ($a$, staleness of Proof-of-Reserves / merkle audit in days)
- **Domain:** finite float, $a \ge 0.0$ (invalid/non-finite caps score $\le 35.0$).
- **Thresholds & Flags:**
  - $a > 45.0\,\text{d}$: `POR_ATTESTATION_STALE_WARN`.
  - $a > 90.0\,\text{d}$: `POR_ATTESTATION_CRITICAL_STALE`.
  - $a > 120.0\,\text{d}$: cap $U_7 \le 68.0$ (`WATCH`).
- **Penalty $P_7 \in [0, 18]$:**
  - $a \le 30.0 \implies 0$; $(30.0, 45.0] \implies 0 \to 4$; $(45.0, 90.0] \implies 4 \to 12$; $(90.0, 180.0+] \implies 12 \to 18$.

### Signal 8: `manual_regulatory_or_exploit_flag` ($f_{\text{man}} \in \{\text{False}, \text{True}\}$)
- **Domain:** strict `bool` (non-bool fails closed as solvency-critical corrupt $\le 15.0$).
- **Trigger:** $f_{\text{man}} = \text{True} \implies$ `MANUAL_REGULATORY_OR_EXPLOIT_BREAKER`, $P_8 = 100.0$, $U_8 = 0.0$, immediately forcing $S = 0.0$, tier `CRITICAL_EVACUATE`, `cap_multiplier = 0.00`.

### Multi-Signal Bank-Run Confluence & Freshness Overlay
- Count active primary solvency triggers $K_{\text{solv}}$ among:
  - `withdrawal_delay_ratio > 3.0`
  - `venue_basis_anomaly_bp > 150.0`
  - `reserve_outflow_24h_pct > 10.0`
  - `stablecoin_peg_deviation_bp > 100.0`
  - `native_token_drawdown_7d_pct > 50.0` (when present)
- Confluence deduction $P_{\text{conf}}$:
  - $K_{\text{solv}} = 2 \implies P_{\text{conf}} = 12.0$, flag `MULTI_SIGNAL_SOLVENCY_CONFLUENCE`, cap $\le 40.0$ (`STRESS`).
  - $K_{\text{solv}} \ge 3 \implies P_{\text{conf}} = 25.0$, flag `MULTI_SIGNAL_BANK_RUN_CONFLUENCE`, cap $\le 15.0$ (`CRITICAL_EVACUATE`).
- Telemetry freshness (`telemetry_age_s`, domain $\ge 0.0$):
  - $> 900\,\text{s}$: `TELEMETRY_STALE_WARN` ($P_{\text{age}} \in (0, 10]$, cap $\le 68.0$).
  - $> 3600\,\text{s}$: `TELEMETRY_STALE_CRITICAL` ($P_{\text{age}} \in (10, 20]$, cap $\le 40.0$).
- **Final Venue Credit Score:**
  $$S_{\text{venue}} = \text{round}\!\left(\min\!\left(\max\!\left(0.0,\; 100.0 - \sum_{k=1}^{8} P_k - P_{\text{conf}} - P_{\text{age}}\right),\; \min_k U_k,\; U_{\text{fail\_closed}}\right),\; 2\right).$$

---

## 4. Stablecoin Reserve Health Scoring (`score_stablecoin_health`)

Evaluates four primary distress dimensions plus attestation staleness, freshness, and manual freeze override:

1. **`peg_deviation_bp`** ($p = |\text{peg\_deviation\_bp}|$, signed input accepted in $[-10000, 10000]$ bps):
   - $> 25\,\text{bp}$: `STABLECOIN_PEG_WARN`; $> 50\,\text{bp}$: cap $\le 65.0$; $> 100\,\text{bp}$: `STABLECOIN_DEPEG_STRESS` (cap $\le 42.0$); $> 300\,\text{bp}$: `STABLECOIN_DEPEG_CRITICAL` (cap $\le 15.0$).
   - Penalty $Q_1 \in [0, 55]$: $\le 10 \implies 0$; $(10, 25] \implies 0 \to 5$; $(25, 100] \implies 5 \to 18$; $(100, 300] \implies 18 \to 38$; $(300, 1000+] \implies 38 \to 55$.
2. **`reserve_backing_ratio`** ($b \in [0.0, 10.0]$, liquid attested reserves / liabilities):
   - $< 1.00$: `STABLECOIN_UNDERCOLLATERALIZED_WARN` (cap $\le 68.0$); $< 0.98$: `STABLECOIN_RESERVE_DEFICIT_STRESS` (cap $\le 45.0$); $< 0.95$: `STABLECOIN_INSOLVENT_RESERVES_CRITICAL` (cap $\le 18.0$).
   - Penalty $Q_2 \in [0, 55]$: $\ge 1.00 \implies 0$; $[0.98, 1.00) \implies 0 \to 12$; $[0.95, 0.98) \implies 12 \to 30$; $[0.70, 0.95) \implies 30 \to 55$; $< 0.70 \implies 55$.
3. **`redemption_queue_days`** ($q \ge 0.0$, issuer/protocol redemption delay in days):
   - $> 3.0\,\text{d}$: `STABLECOIN_REDEMPTION_QUEUE_WARN`; $> 7.0\,\text{d}$: `STABLECOIN_REDEMPTION_CONGESTION_STRESS` (cap $\le 45.0$); $> 14.0\,\text{d}$: `STABLECOIN_REDEMPTION_GATE_CRITICAL` (cap $\le 20.0$).
   - Penalty $Q_3 \in [0, 45]$: $\le 1.0 \implies 0$; $(1.0, 3.0] \implies 0 \to 8$; $(3.0, 7.0] \implies 8 \to 20$; $(7.0, 14.0] \implies 20 \to 34$; $(14.0, 30.0+] \implies 34 \to 45$.
4. **`depeg_velocity_bp_per_h`** ($v \ge 0.0$, rate of peg deterioration in bps/hour):
   - $> 15\,\text{bp/h}$: `STABLECOIN_DEPEG_VELOCITY_WARN`; $> 50\,\text{bp/h}$: `STABLECOIN_DEPEG_VELOCITY_STRESS` (cap $\le 42.0$); $> 150\,\text{bp/h}$: `STABLECOIN_DEATH_SPIRAL_VELOCITY_CRITICAL` (cap $\le 15.0$).
   - Penalty $Q_4 \in [0, 45]$: $\le 5 \implies 0$; $(5, 15] \implies 0 \to 5$; $(15, 50] \implies 5 \to 16$; $(50, 150] \implies 16 \to 32$; $(150, 300+] \implies 32 \to 45$.
5. **Attestation staleness (`attestation_age_days`), Freshness (`telemetry_age_s`), and Manual Override (`manual_depeg_or_freeze_flag`):**
   - `attestation_age_days > 45.0`: `STABLECOIN_ATTESTATION_STALE_WARN` ($Q_5 \in [0, 15]$).
   - `manual_depeg_or_freeze_flag == True`: `STABLECOIN_MANUAL_FREEZE_BREAKER`, $S = 0.0$, `CRITICAL_EVACUATE`.
6. **Confluence:** $\ge 2$ core stablecoin stress triggers adds `+15.0` penalty (`STABLECOIN_DEATH_SPIRAL_CONFLUENCE`, cap $\le 20.0$).

---

## 5. Portfolio Aggregation, Stablecoin Contagion & Dry-Run Evacuation Plan

`evaluate_counterparty_portfolio(venues_telemetry, allocations_usd, stablecoins_telemetry=None, base_venue_cap_frac=0.35)` performs:

1. **Per-Venue & Per-Stablecoin Scoring:** Normalizes venue and stablecoin identifiers, validates no secrets are present, scores all provided telemetry, and synthesizes fail-closed `CRITICAL_EVACUATE` assessments for any funded venue lacking telemetry.
2. **Settlement Stablecoin Contagion Overlay:** If a venue's `settlement_stablecoin` (explicit or profile default) is present in `stablecoins_telemetry` with a lower score than the venue's standalone score, the venue's effective score becomes $\min(S_v, S_{\text{stable}})$, inheriting the stricter tier and lower cap multiplier and recording `SETTLEMENT_STABLECOIN_CONTAGION:<SYMBOL>:<TIER>`.
3. **Dynamic Venue Cap & Exact-Cent Excess Exposure:** Computes $C^{\text{adj}}_v$ and $X^{\text{excess}}_v$ in integer cents via `Decimal` so `current_exposure_usd - excess_exposure_usd == target_post_action_exposure_usd` holds to the exact cent.
4. **Prioritized Human-Approvable De-Risking / Evacuation Action Plan:**
   - Generates one deterministic dry-run action item per over-allocated venue ($X^{\text{excess}}_v > 0$), sorted by `(priority_rank, effective_score, -excess_exposure_usd, venue)`:
     - `P0_IMMEDIATE_EVACUATE` (`CRITICAL_EVACUATE`) $\to$ recommend HALT/FLATTEN + full manual withdrawal to self-custodial treasury wallet.
     - `P1_URGENT_DERISK` (`STRESS`) $\to$ recommend immediate position reduction & manual withdrawal of excess to self-custodial treasury wallet.
     - `P2_THROTTLE_AND_REDUCE` (`WATCH` / `NORMAL`) $\to$ freeze new deposits and trim exposure to dynamic cap (self-custody or healthy `PRIME` venue with headroom).
     - `P3_CONCENTRATION_TRIM` (`PRIME` breaching `base_venue_cap_frac`) $\to$ routine concentration rebalance.
   - Every action item carries deterministic `action_id`, `execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED"`, `advisory_only=True`, `auto_withdraw_executed=False`, `requires_explicit_owner_approval=True`, `signed=False`, `broadcast=False`.
5. **APEX Terminal Weighted Portfolio Credit Rating:**
   - Exposure-weighted average credit score $S_{\text{weighted}} = \sum_v w_v S^{\text{eff}}_v$ with $w_v = A_v / E_{\text{total}}$.
   - Institutional rating grade (`AAA`, `AA`, `A`, `BBB`, `BB`, `B`, `CCC`, `D`).
   - Tail-risk guard on `portfolio_effective_tier`: if any funded venue is `CRITICAL_EVACUATE` with exposure share $\ge 5\%$ of portfolio, `portfolio_effective_tier` is forced to `CRITICAL_EVACUATE`; if any funded venue is `CRITICAL_EVACUATE` at $< 5\%$ share, `portfolio_effective_tier` is capped at `STRESS`. This prevents a concentrated tail failure on a single exchange from being masked by a high weighted average.

---

## 6. Verification Acceptance Criteria

`tests/test_counterparty_credit_monitor.py` must deterministically verify offline:
1. Healthy Tier-1 venue (`Hyperliquid`, `Binance`, etc.) scores `PRIME` (`1.00x` cap multiplier) with zero warning flags.
2. Synthetic FTX bank-run (`withdrawal_delay_ratio=15.0`, `reserve_outflow_24h_pct=30.0`, `venue_basis_anomaly_bp=300.0`) scores `CRITICAL_EVACUATE` (`0.00x` cap) and flags 100% of allocated exposure as `excess_exposure_usd` with a `P0_IMMEDIATE_EVACUATE` dry-run action.
3. UST-style stablecoin depeg triggers `CRITICAL_EVACUATE` alert and propagates contagion to venues settling in that stablecoin.
4. `NaN`, `+Inf`, `-Inf`, negative-invalid, and wrong-type telemetry inputs fail closed to `STRESS` or `CRITICAL_EVACUATE` (never fail open, never crash, never emit `NaN` into output JSON).
5. Unmonitored venue holding live capital in `allocations_usd` fails closed to `CRITICAL_EVACUATE` (`0.00x` cap).
6. Monotonicity across every venue and stablecoin risk signal (worse distress never improves score or cap multiplier).
7. Unconditional `advisory_only=True`, `auto_withdraw_executed=False`, and `execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED"` invariants (including structural enforcement in `CreditAssessment`).
8. Strict JSON safety (`json.dumps(..., allow_nan=False)`) across healthy, distressed, and corrupt-telemetry outputs.
9. AST static purity check verifying pure stdlib imports and zero network/socket/disk/signing libraries.
