# APEX Super-Admin Control Plane & Multi-Tenant Licensee Architecture Spec

**Status:** Standalone Module Ready (Sprint 14 Server/UI Wiring Planned Post-PR #107)
**Owner:** APEX Platform Operator (`SUPER_ADMIN`)
**Modules:** `apex/app/admin_control_plane.py` · `apex/app/static/v2/admin_console.js` · `tests/test_admin_control_plane.py`
**Compliance Baseline:** `docs/GROUND_TRUTH.md` (§0, §4, §6), `apex/security_audit.py`, `apex/app/licensing.py`

---

## 1. Purpose & Architectural Boundary

APEX operates simultaneously as:
1. **The Founder's Proprietary Trading & Intafaced House Market-Making Platform** (`PROPRIETARY_DESK`), and
2. **A Commercial Multi-Tenant Institutional Trading, Simulation, and Risk Terminal** licensed to external Hedge Funds, Family Offices, Exchange Partners (including Intafaced Liquidity Operations), Pro Individual Traders, and strictly read-only Limited Partner (LP) investors.

To operate both safely under one platform without cross-tenant leakage or key exposure, APEX establishes a strict **Owner-Only Super-Admin Control Plane** separated from all external licensee workspaces:

- **Zero Custody / Zero Trading-Key Visibility:** The Super-Admin Control Plane is strictly a commercial governance, entitlement, telemetry, and security-anomaly console. It **never** reads, stores, transmits, or requests tenant exchange API keys, wallet private keys, seed phrases, signing agents, or live execution state under `state/mainnet`.
- **Fail-Closed Owner Exclusivity:** Every control-plane endpoint, snapshot builder, and registry mutation enforces `for_viewer_guard(role)`. Any non-owner role receives an immediate `PermissionError("SUPER_ADMIN_ONLY")` (mapped to HTTP `403 Forbidden` in Sprint 14 `server.py` wiring).
- **Standalone Zero-Conflict Footprint:** This deliverable ships as four standalone files with zero edits to existing files (`server.py`, `app.js`, `index.html`, `licensing.py`) so it cannot conflict with active PR #107.

---

## 2. Role & Tenant Hierarchy (RBAC Matrix)

APEX defines four canonical platform roles with strict vertical and horizontal isolation:

| Role | Scope | Control Plane Access | Seat Management | Live Trading / OMS Control | Cross-Tenant Visibility |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`SUPER_ADMIN`** *(APEX Founder / Platform Owner)* | Global (APEX Prop Desk + all external tenants) | **FULL** (Dashboard, Revenue, Telemetry, Audit Chain, Suspend/Revoke) | Global seat caps, tier upgrades/downgrades, tenant lifecycle | Owner-gated local desk only (never external tenant wallets) | **Full** (aggregated commercial metrics + per-tenant masked telemetry) |
| **`LICENSED_TENANT_ADMIN`** *(Hedge Fund / Family Office / Exchange Partner Admin)* | Single Organization (`tenant_id`) | **BLOCKED (`403 SUPER_ADMIN_ONLY`)** | Own organization seats up to `max_seats`; own white-label theme | Own tenant self-hosted deployment only | **NONE** (strict tenant boundary) |
| **`LICENSED_PRO_TRADER`** *(Individual Subscriber)* | Single Seat (`max_seats=1`) | **BLOCKED (`403 SUPER_ADMIN_ONLY`)** | None | Own self-hosted terminal only | **NONE** |
| **`LP_READ_ONLY_VIEWER`** *(Read-Only Investor Link)* | Single Shareable Tear-Sheet / Ledger Link | **BLOCKED (`403 SUPER_ADMIN_ONLY`)** | None | **HARD-LOCKED `can_control=False`** (`apex/app/licensing.py`) | **NONE** |

### Fail-Closed Role Guard Contract (`for_viewer_guard(role)`)

```python
ALLOWED_SUPER_ADMIN_ROLES = frozenset({"super_admin", "owner"})
```

- Only exact string matches (`"SUPER_ADMIN"` or legacy `server.py` `"owner"`, normalized via `.strip().lower()`) pass `for_viewer_guard(role)`.
- Every other value — including `"LICENSED_TENANT_ADMIN"`, `"LICENSED_PRO_TRADER"`, `"LP_READ_ONLY_VIEWER"`, `"admin"`, `"operator"`, `"viewer"`, `"lp"`, `"lp_viewer"`, `"licensee"`, `"auditor"`, `""`, `None`, booleans, numbers, or objects — raises `PermissionError("SUPER_ADMIN_ONLY")`.
- Note specifically that `"admin"` and `"LICENSED_TENANT_ADMIN"` are **explicitly denied** to prevent horizontal privilege escalation from tenant administration to platform super-administration.

---

## 3. Zero-Secret & Privacy-By-Design Security Contract

The control plane enforces six non-negotiable security invariants at ingestion, persistence, and rendering boundaries:

1. **Raw Secret Refusal (`refuse_raw_secret`)**
   Every text field, user identifier, route, note, and session token input is scanned before acceptance. Passing any of the following raises `ValueError` immediately and **never** writes to memory, telemetry logs, audit entries, or disk:
   - Hexadecimal wallet addresses or 64-hex private keys (`0x[0-9a-fA-F]{40,}`)
   - API keys prefixed with `sk-` (`sk-live-`, `sk-proj-`, `sk-ant-`, `sk-test-`, etc.)
   - PEM private key headers/blocks (`BEGIN ... PRIVATE KEY`)
   - GitHub Personal Access Tokens (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`)
   - AWS Access Key IDs (`AKIA[0-9A-Z]{16}`)
   - Raw `Bearer <token>` authorization header strings
   - Key-value credential assignments (`private_key=`, `api_secret=`, `wallet_seed=`, `mnemonic=`, `hl_mainnet_agent_key=`, `apex_token=`, etc.)
   - Forbidden secret dictionary keys (`private_key`, `api_key`, `api_secret`, `wallet_seed`, `seed_phrase`, `mnemonic`, `raw_token`, `bearer_token`, `password`, `passwd`, `passphrase`, `signing_key`).

2. **Opaque Token Fingerprinting (`fingerprint_session_token`)**
   - Raw session tokens are **never** stored, logged, or returned.
   - Tokens are immediately reduced to a 16-character lowercase hex digest:
     $$\text{token\_fingerprint} = \operatorname{SHA256}(\text{salt} \parallel \text{raw\_token})[:16]$$
   - The raw input string is discarded after digest computation.

3. **Masked Display Identifiers (`mask_user_identifier`)**
   - User emails and long identifiers are deterministically masked (e.g., `al***@fu***` or `u_9f2a…4c1e`) so raw PII never appears in session feeds, exports, or audit logs.

4. **Recursive Payload Scrub Verification (`assert_no_secrets`)**
   - Every generated dashboard snapshot and every persistence write runs `assert_no_secrets(payload)` recursively over all dicts, lists, tuples, dataclasses, and strings.
   - Simultaneously enforces strict RFC-8259 JSON compliance (`allow_nan=False`; `NaN`, `Infinity`, and `-Infinity` are rejected).

5. **Safe Storage Path Isolation & Atomic Persistence**
   - `AdminRegistryStore(state_dir=None)` operates **strictly in-memory** by default with zero disk writes.
   - When an explicit `state_dir` is supplied, `validate_safe_state_dir(state_dir)` rejects:
     - Any symlink target or parent symlink;
     - Any path under `state/mainnet` or `state/testnet`;
     - Any path matching forbidden secret basenames, prefixes, or suffixes (`token*`, `viewers.json`, `remote.json`, `alerts.json`, `run.ps1`, `server_key.json`, `.env*`, `*.key`, `*.pem`, `secrets*`, `credentials*`).
   - Disk writes use crash-safe atomic `temp file -> flush -> os.fsync -> os.replace`.

6. **CSP `'self'` & XSS-Proof Frontend Rendering (`admin_console.js`)**
   - Zero external URLs, zero CDN imports, zero `fetch()`, zero `eval()` / `new Function()`, zero `javascript:` URIs, zero `<script>` tags, zero inline `on*=` event handlers.
   - Every interpolated payload string passes through strict HTML entity escaping (`&`, `<`, `>`, `"`, `'`).
   - Theme swatches validate against strict hex regex (`^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$`).
   - All UI interactivity (search, tier/status filter chips, tenant row inspection) uses delegated `addEventListener` bindings via `data-acp-*` attributes.

---

## 4. Commercial Tier & Entitlement Matrix (`TIER_CATALOG`)

All pricing is stored and aggregated using exact Python `decimal.Decimal` arithmetic quantized to `$0.01` (`ROUND_HALF_UP`).

| Tier ID | Display Name | Monthly MRR (USD) | Max Seats | Default Theme | Entitled Modules |
| :--- | :--- | ---: | ---: | :--- | :--- |
| **`TRIAL_14D`** | 14-Day Trial | `$0.00` | `2` | `obsidian-acid` | `terminal`, `cockpit`, `sim_studio`, `war_room` |
| **`PRO_TRADER`** | Pro Trader | `$299.00` | `1` | `bloomberg-amber` | `terminal`, `cockpit`, `sim_studio`, `war_room`, `ccxt_110` |
| **`FAMILY_OFFICE`** | Family Office | `$2,500.00` | `10` | `institutional-slate` | `terminal`, `cockpit`, `sim_studio`, `war_room`, `ddq_export`, `ccxt_110`, `zk_solvency` |
| **`HEDGE_FUND`** | Hedge Fund | `$7,500.00` | `25` | `midnight-cyan` | `terminal`, `cockpit`, `sim_studio`, `war_room`, `ddq_export`, `ccxt_110`, `flashloan_sim`, `alpha_factory`, `zk_solvency` |
| **`EXCHANGE_PARTNER`** | Exchange Partner | `$15,000.00` | `100` | `obsidian-acid` | All 11 modules: `terminal`, `cockpit`, `sim_studio`, `war_room`, `ddq_export`, `ccxt_110`, **`intafaced_mm`**, **`market_surveillance`**, `flashloan_sim`, `alpha_factory`, `zk_solvency` |
| **`PROPRIETARY_DESK`** *(Internal)* | APEX Proprietary Desk | `$0.00` *(Internal)* | `25` | `obsidian-acid` | All 11 modules (`is_proprietary=True`; excluded from external commercial MRR) |

### Revenue & Seat Accounting Rules
- **Active Commercial MRR:** Sum of exact `Decimal` `mrr_usd` strictly across tenants with `status == "ACTIVE"` and `is_proprietary == False`.
  - `SUSPENDED`, `REVOKED`, `TRIAL`, and internal `PROPRIETARY_DESK` tenants contribute **`$0.00`** to Active MRR.
- **Annualized Run-Rate (ARR):** `total_mrr_usd * Decimal("12")` quantized to `0.01`.
- **Trial Pipeline MRR:** Sum of `TIER_CATALOG[tenant.pipeline_target_tier]["mrr_usd"]` across active `TRIAL` tenants, providing transparent conversion pipeline visibility without inflating realized MRR.
- **Seat-Cap Enforcement:**
  - `0 <= used_seats <= max_seats` is enforced on tenant registration, seat updates, tier downgrades (`SEAT_CAP_EXCEEDED_ON_DOWNGRADE`), and new user session activity (`SEAT_CAP_EXCEEDED`).
- **Tenant Status State Machine:**
  - Valid statuses: `TRIAL`, `ACTIVE`, `SUSPENDED`, `REVOKED`.
  - `REVOKED` is **terminal** (fail-closed): revoked tenants cannot be reactivated; all active sessions are immediately marked `REVOKED`.
  - Transitioning to `SUSPENDED` locks active sessions (`LOCKED`) and excludes the tenant from active MRR until reinstated.

---

## 5. Tamper-Evident SHA-256 Admin Audit Chain

Every governance mutation and security anomaly appends an immutable `AdminAuditEntry` to an append-only cryptographic hash chain:

- **Genesis Anchor:** `GENESIS_AUDIT_HASH = "0" * 64`
- **Canonical Preimage:**
  ```text
  prev_hash + "|" + json.dumps({
      "seq": seq,
      "timestamp": timestamp,
      "actor_role": actor_role,
      "actor_fingerprint": actor_fingerprint,
      "action": action,
      "tenant_id": tenant_id,
      "summary": summary,
      "details": details,
  }, sort_keys=True, separators=(",", ":"), allow_nan=False)
  ```
- **Entry Digest:** `entry_hash = hashlib.sha256(preimage.encode("utf-8")).hexdigest()`
- **Audited Events:**
  - `TENANT_REGISTERED`
  - `TENANT_STATUS_CHANGED`
  - `TENANT_TIER_CHANGED`
  - `SEAT_CAP_UPDATED`
  - `SECURITY_ANOMALY_FLAGGED`
  - `SESSION_REVOKED`
- **Verification (`verify_audit_chain() -> Tuple[bool, str]`):**
  - Verifies strict monotonic sequence numbering (`1..N`), exact `prev_hash` linkage from genesis, and constant-time (`hmac.compare_digest`) equality between stored and recomputed SHA-256 hashes.
  - Any single-byte modification, truncation, deletion, insertion, or reordering fails verification immediately with `TAMPER_DETECTED at seq=...` and surfaces a red integrity alert banner in the Super-Admin UI.

---

## 6. Demo Preview Mode vs Live Registry Mode

When no live licensees have been provisioned in an external registry yet, `build_admin_dashboard_payload()` serves `build_sample_demo_registry()` explicitly tagged with:

- `"mode": "DEMO_PREVIEW_SAMPLE"`
- Prominent UI banner clearly distinguishing demo sample data from a live licensee registry (`LIVE_REGISTRY`).
- Contains 1 APEX Proprietary Main Desk (`apex-prop-desk`) + 5 realistic sample commercial organizations across all five tiers (`EXCHANGE_PARTNER` / Intafaced Exchange Liquidity Ops, `HEDGE_FUND` / Kestrel Systematic Quant LP, `FAMILY_OFFICE` / Helvetia Private Family Office, `PRO_TRADER` / Vektor Independent Desk, and `TRIAL_14D` / Meridian Digital Capital) with real SHA-256 hash-chained audit entries and masked session telemetry.

---

## 7. Sprint 14 Integration Plan (Post-PR #107)

Once open PR #107 merges cleanly, Sprint 14 will wire this standalone module into APEX Control Center 2.0 via three minimal touchpoints:

1. **`apex/app/server.py`:**
   - Add `"/api/admin/control-plane"` to `OWNER_ONLY` (strictly returning HTTP `403` to any viewer, LP, or external licensee token).
   - Serve `build_admin_dashboard_payload(store=..., actor_role=req_role)` under loopback / Tailscale owner auth only.
2. **`apex/app/static/v2/index.html`:**
   - Include `<script src="/v2/admin_console.js" defer></script>` under CSP `script-src 'self'`.
3. **`apex/app/static/v2/app.js`:**
   - Add an `.owner-only` navigation route `#/admin/control-plane` mounting `window.ApexAdminConsole.mountAdminConsole(containerEl, payload, { theme })`.
   - Keep live mutations (register, suspend, revoke, tier change) gated behind authenticated Owner CLI or explicit typed-confirmation server endpoints — never silent one-click mutations from rendered HTML.
