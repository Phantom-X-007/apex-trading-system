# APEX Commercial Packaging & Turnkey Deployment Guide

> **Scope:** Self-hosted white-label tenant onboarding, commercial licensing tiers, read-only LP viewer links, Tailscale deployment, and official read-only SDK integration for APEX Terminal.
> **Custody Model:** 100% self-hosted on client-owned PC or VPS hardware. Zero third-party custody, zero external CDNs, and zero withdrawal permissions on exchange API wallets.

---

## 1. Commercial Packaging Matrix (3 Tiers + LP View-Only Portal)

APEX packages one unified terminal codebase (`apex/app/server.py`, `apex/app/brand.py`, `apex/app/licensing.py`, `apex/app/client_sdk.py`) into three commercial editions plus an enforced read-only LP viewer profile.

| Commercial Edition | License Tier Key (`apex.app.licensing.TIERS`) | Target Audience | White-Label (`state/app/brand.json`) | Limits (`accounts` / `viewers`) | Core Capabilities |
|---|---|---|---|---|---|
| **Proprietary & Intafaced MM Desk** | `proprietary_desk` | Internal trading desk & Intafaced Exchange liquidity ops | Enabled (`can_white_label=True`) | 25 / 50 | House market-making engine (Avellaneda-Stoikov, inventory skew, toxicity gate), multi-venue OMS spine with idempotent `SentJournal` & exchange-side stops, hardware-free kill switches, 24 audit guardrails, tamper-evident forward ledger. |
| **Hedge Fund & Family Office Suite** | `hedge_fund` / `family_office` | External quant funds, multi-strategy desks & family offices | Enabled (`can_white_label=True`) | 50 / 200 (`hedge_fund`) · 15 / 25 (`family_office`) | Full white-label branding (`state/app/brand.json`), role-scoped LP view-only links (`state/app/viewers.json`), cross-venue annualised funding/basis matrix, Evidence-to-Size Governor, cryptographically timestamped forward ledger & self-contained print/PDF LP tear sheets (`/tearsheet.html`), accounting CSV exports. |
| **Pro Individual Terminal** | `individual_pro` | Independent systematic & discretionary crypto/FX traders | Standard APEX branding (`can_white_label=False`) | 2 / 3 | Zero-CDN TradingView-class canvas charting (EMA, VWAP, BB, fill & stop overlays), Bloomberg-style `Ctrl+K` command bar, live SSE tape (`/api/stream`), mobile Tailscale PWA, self-hosted on local PC or Tokyo VPS with zero third-party custody. |
| **LP View-Only Portal** *(add-on role/tier)* | `lp_viewer` | External LPs, allocators & auditors | Read-only view of tenant brand (`can_white_label=False`) | 1 / 1 | Strictly read-only telemetry and `/tearsheet.html` access. Hard-locked `can_control=False`, zero audit/treasury ledger exposure, zero `POST` capability. |

### Built-In Terminal Workspaces (`apex/app/brand.py`)

Every edition organizes the unified APEX Terminal into four focused workspaces:

1. **`terminal` (Pro Terminal):** Interactive canvas chart, live watchlist, fills, L2 order-book depth (`/api/depth`), and cross-venue spreads.
2. **`desk` (Fund & OMS Desk):** Portfolio NAV, runners, strategy books, risk gauges, and kill-switch governance.
3. **`arb` (Cross-Venue & MM):** Venue-clock annualised funding matrix (`rate * (24 / interval_h) * 365`), basis arbitrage, and Intafaced MM readiness.
4. **`investor` (LP & Licensing):** Verified forward ledger tear sheet (`/tearsheet.html`), Evidence-to-Size Governor, and white-label configuration status.

---

## 2. Five-Minute White-Label Tenant Onboarding Workflow

### Minute 1 — Generate Validated `state/app/brand.json` & Select Theme Preset

APEX ships four hex-validated dark institutional theme presets in `apex/app/licensing.py`:

| Preset ID | Display Label | Primary Accent | Aesthetic Profile |
|---|---|---|---|
| `obsidian-acid` | Obsidian Acid | `#d6fb3e` | APEX native obsidian surface with high-contrast acid lime telemetry |
| `bloomberg-amber` | Bloomberg Amber | `#ff9f1c` | Classic institutional terminal black with amber execution highlights |
| `institutional-slate` | Institutional Slate | `#d4af37` | Private-bank deep slate canvas with restrained gold and steel accents |
| `midnight-cyan` | Midnight Cyan | `#22d3ee` | Quantitative desk midnight indigo palette with crisp cyan signals |

Generate a validated, injection-proof tenant bundle offline using `apex.app.client_sdk.generate_tenant_bundle(...)` and write `bundle["brand_json"]` directly to `state/app/brand.json`:

```python
import json
from pathlib import Path
from apex.app.client_sdk import generate_tenant_bundle

bundle = generate_tenant_bundle(
    firm_name="Meridian Quantitative Partners",
    product_name="Meridian Terminal",
    tagline="Systematic Market-Neutral Portfolio · Self-Hosted Institutional Desk",
    theme_id="institutional-slate",
    tier="family_office",
    accent_hex="#d4af37",
    css_overrides={"--up": "#34d399", "--down": "#f87171"},
)

brand_path = Path("state/app/brand.json")
brand_path.parent.mkdir(parents=True, exist_ok=True)
brand_path.write_text(json.dumps(bundle["brand_json"], indent=2), encoding="utf-8")
```

> **Rule:** `state/app/brand.json` is strictly non-secret metadata. Never write bearer tokens, private keys, wallet addresses (`0x...`), or external URLs into `brand.json`. `generate_tenant_bundle()` refuses them automatically.

### Minute 2 — Provision Role-Scoped Read-Only LP / Team Viewer Links

APEX separates the **owner token** (`state/app/token`, full local operator control) from **per-recipient viewer tokens** (`state/app/viewers.json`, strictly read-only):

1. Provision a named LP or team viewer token on the host (from the Control Center **Phones** panel or locally in Python):
   ```python
   from apex.app import remote
   created = remote.add_viewer("LP-Allocator-Alpha")
   # Share the generated https://<host>.<tailnet>.ts.net/v2/?t=<viewer_token> link privately.
   ```
2. Revoke any LP link instantaneously without rotating other viewers or the owner token:
   ```python
   remote.remove_viewer(created["id"])
   ```
3. Rotate the owner token atomically at any time (`apex.app.server.rotate_owner_token()`), immediately revoking all prior owner browser/PWA sessions in memory and on disk.

### Minute 3 — Deploy Self-Hosted on Local PC or VPS Behind Tailscale (Zero Custody)

APEX Control Center binds **strictly to `127.0.0.1`**. Never expose port `8765`/`8766` directly on a public NIC, and never enable Tailscale Funnel.

#### Option A: Local Operator PC (Windows / macOS / Linux)

1. Start the local Control Center on loopback:
   ```bash
   python -m apex.app.server --port 8765
   ```
2. Sign the PC into the tenant's private Tailscale tailnet and enable private HTTPS forwarding:
   ```bash
   tailscale serve --bg http://127.0.0.1:8765
   ```
3. Allowlist the PC's tailnet hostname in `state/app/remote.json` (or click **Turn on phone access** on the PC's Phones page):
   ```json
   {
     "on": true,
     "hosts": ["apex-desk.tail1234.ts.net"]
   }
   ```

#### Option B: Dedicated VPS / Tokyo Server (Docker Compose, See `deploy/README.md`)

1. Provision a single-tenant x86_64 Linux VPS (e.g., Tokyo `ap-northeast-1`, 2 vCPU, 4 GiB RAM, 400 GB disk) with **zero inbound public ports open** once Tailscale SSH is verified.
2. Assign a globally unique host identifier in `deploy/.env` (required by Compose; never reuse across hosts):
   ```bash
   echo "APEX_HOST_ID=tenant-tokyo-1" >> deploy/.env
   ```
3. Start the non-custodial recording/scoring services and the loopback-only Control Center (`127.0.0.1:8766`):
   ```bash
   docker compose -f deploy/compose.yml up -d --build
   docker compose -f deploy/compose.yml --profile app up -d app
   ```
4. Serve privately inside the tailnet via Tailscale Serve and register the FQDN in `state/app/remote.json`:
   ```bash
   sudo tailscale serve --bg http://127.0.0.1:8766
   ```
   ```json
   {
     "on": true,
     "hosts": ["tenant-tokyo-1.tail1234.ts.net"]
   }
   ```
5. **Zero Third-Party Custody & Key Isolation:** Paper, research, and LP viewer deployments require **no trading keys**. If the tenant later authorizes live Hyperliquid execution, the client creates a trade-only Hyperliquid API wallet (withdrawals disabled on exchange) and places it exclusively in root-only `/etc/apex/mainnet.env` (`chmod 600`, outside the repo, Docker image, and `state/` backups). Live arming remains gated by readiness checks and explicit owner sign-off — never automated by white-label onboarding or the client SDK.

### Minute 4 — Connect Official Read-Only Python SDK (`apex/app/client_sdk.py`)

Institutional downstream dashboards, risk monitors, and LP reporting pipelines connect strictly read-only via `ApexTerminalClient` over Tailscale HTTPS (or local loopback):

```python
from apex.app.client_sdk import ApexClientConfig, ApexTerminalClient

cfg = ApexClientConfig(
    base_url="https://tenant-tokyo-1.tail1234.ts.net",  # or "http://127.0.0.1:8765"
    token=LP_VIEWER_TOKEN,                              # loaded from local env/secret store
    timeout_s=10.0,
    max_retries=2,
)
client = ApexTerminalClient(cfg)

health = client.ping()                                  # GET /api/ping (no token sent)
snapshot = client.get_page()                            # GET /api/apex2 (X-APEX-Token)
btc_book = client.get_depth("BTC")                      # GET /api/depth?coin=BTC
btc_bars = client.get_candles("BTC", interval="1h")     # GET /api/candles?coin=BTC&interval=1h
ledger = client.get_ledger_snapshot()                   # Forward hash-chain metadata
tearsheet_html = client.get_tearsheet_html()            # GET /tearsheet.html (print/PDF ready)
```

### Minute 5 — Verify LP Tear Sheet, Ledger Chain & Read-Only Enforcement

1. **Print/PDF Executive Tear Sheet:** Save `tearsheet_html` (or open `https://<host>.<tailnet>.ts.net/tearsheet.html`) and print to A4 PDF. All `0x` wallet addresses are scrubbed to `[REDACTED]`, all external URLs are stripped, and zero external fonts/scripts/CDNs are referenced.
2. **Offline Ledger Hash-Chain Audit:** Verify tamper-evident forward ledger integrity directly on the host with zero network calls:
   ```bash
   python -m apex.fund.ledger_verify state/ledger
   ```
3. **Read-Only Sign-Off Checks:**
   - Confirm `GET /api/ping` returns `{"app": "apex-control-center", ...}`.
   - Confirm a viewer token can read `/api/apex2` and `/tearsheet.html` while receiving `403 view-only link` on `/api/log`, `/api/audit`, `/api/account/raw`, `/api/phone`, `/export/fills.csv`, and any `POST /api/control`.
   - Confirm HTTP response headers carry the zero-CDN `Content-Security-Policy` and `X-Frame-Options: DENY`.

---

## 3. Security & Licensing Isolation Guarantees

### 3.1 Fail-Closed Capability Resolution (`can_control=False`)

`apex.app.licensing.resolve_workspace(license_cfg, role)` enforces defense-in-depth fail-closed authorization:

- **Viewer & LP Hard Lock:** `can_control` is unconditionally `False` (`read_only=True`) for **any** viewer or LP role (`viewer`, `lp`, `lp_viewer`, `investor`, `family_viewer`, `auditor`, `readonly`, `read_only`, `guest`, empty/unknown roles, or any role name containing `viewer` or prefixed with `lp`) — regardless of commercial tier or config overrides.
- **LP Tier Hard Lock:** `tier="lp_viewer"` enforces `can_control=False` regardless of role.
- **Expiry & Inactive Fail-Closed:** Missing, unrecognized, inactive (`active != True`), expired, or unparseable ISO-8601 `expires_at` licenses immediately lock control and commercial features (`read_only=True`).
- **Server-Side Enforcement (`apex/app/server.py`):**
  - Constant-time token comparison (`hmac.compare_digest`).
  - `do_POST()` rejects every non-owner token with HTTP `403` and writes a `view_only.refused` entry to the control audit log.
  - `for_viewer()` redacts owner-only fields (`raw`, `closed_all`, `transfers`, `history`, `flows.events`, treasury `ledger`, machine `root` path) and shortens every `0x` wallet address (`0x1234…abcd`) on every viewer response.
  - `OWNER_ONLY` routes (`/api/log`, `/api/audit`, `/api/account/raw`, `/api/latency`), `/api/phone`, `/export/*.csv`, and `/track_record.html` return `403` to viewers.
  - Strict `Host` allowlist (`421 wrong host`), strict `Origin` check on `POST` (`403 cross-origin request refused`), and `_same_session()` cookie-vs-header parity (`401` on stale cached pages).
  - Dedicated exchange rate-limit reserves (`VIEWER_CANDLE_RESERVE`, `VIEWER_DEPTH_RESERVE`) prevent viewer polling from starving owner telemetry.

### 3.2 Hex-Only CSS Variable Validation (Zero CSS Injection)

- `apex.app.licensing.validate_theme_vars()` accepts **only** the 27 allowlisted custom property names (`ALLOWED_CSS_VARS`) and **only** strict 3- or 6-digit hex color strings (`^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$`).
- Any unknown CSS variable, semicolon, brace, `url(...)`, `@import`, `expression(...)`, or non-hex string raises `ValueError`.
- `apex.app.brand.config()` independently validates `accent` and `accent_alt` against `^#[0-9a-fA-F]{6}$`, falling back safely to defaults on any malformed file without raising.
- `generate_tenant_bundle()` additionally rejects `<`, `>`, `` ` ``, `{`, `}`, `\`, control characters, inline HTML event handlers (`onerror=`, `onload=`), CSS functions, external URLs, and `0x` wallet addresses across `firm_name`, `product_name`, and `tagline`.

### 3.3 Zero-CDN Content-Security-Policy (`'self'`)

Every response served by `apex/app/server.py` emits strict zero-CDN browser security headers:

```http
Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: no-referrer
Cache-Control: no-store
```

- All UI assets and `.woff2` typefaces (`Inter`, `Archivo`, `JetBrains Mono`) are served strictly from local `/v2/` and `/static/` paths with suffix allowlists (`V2_TYPES`, `STATIC_SUFFIXES`) and path-traversal confinement.
- `/tearsheet.html` embeds 100% inline CSS with system font fallbacks and zero `<script>`, `<iframe>`, external stylesheet, or remote image references.

### 3.4 Official SDK Transport Security & Zero Token Logging

`apex/app/client_sdk.py` enforces four client-side guardrails:

1. **No Plaintext Remote Tokens:** `ApexClientConfig` accepts ONLY `http://127.0.0.1:...`, `http://localhost:...`, or `https://...`. Plaintext remote `http://` hosts (including private LAN IPs, Tailscale CGNAT IPs, and spoofed hostnames like `localhost.attacker.com`) are rejected with `ValueError`.
2. **Strictly Read-Only Surface:** `ApexTerminalClient` exposes ONLY `GET` read methods (`ping`, `get_page`, `get_depth`, `get_candles`, `get_tearsheet_html`, `get_ledger_snapshot`). Zero `POST`/control/order methods exist, HTTP redirects are disabled by default (blocking HTTPS-to-HTTP downgrade redirects), and response bodies are hard-capped at 10 MiB.
3. **Zero Token Leakage in Logs, Reprs & Exceptions:** `token` is excluded from `ApexClientConfig.__repr__` and `ApexTerminalClient.__repr__` (rendered as `'[REDACTED]'`). Every `ApexClientError` scrubs literal tokens, URL-encoded tokens, `X-APEX-Token:` headers, and `?t=` query values to `[REDACTED]`.
4. **Deterministic Transient Retry & Strict Validation:** Only `502`/`503`/`504` responses retry using deterministic exponential backoff (`backoff_s * 2^(attempt-1)`). `401`/`403`/`404`/`500` fail immediately on attempt 1, and every JSON/HTML payload is schema-checked before returning to caller code.
