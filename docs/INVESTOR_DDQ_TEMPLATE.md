# APEX Institutional Investor Due-Diligence Questionnaire (DDQ) & Verified Data-Room Guide

> **Classification:** Executive Data-Room Reference
> **Standard:** AIMA-Aligned Institutional DDQ v1.0 (`apex/app/ddq_packager.py`)
> **Operating Posture:** Strictly Offline · Read-Only · Zero Secret File Reads · Zero External CDNs · Owner Sign-Off Preserved

---

## 1. Purpose & Institutional Audience

Institutional allocators, exchange partners, and commercial technology buyers evaluate systematic trading infrastructure against strict operational due-diligence (ODD) standards modeled on the Alternative Investment Management Association (AIMA) DDQ. Rather than maintaining hand-edited PDF questionnaires that drift from live code, APEX generates an **automated, deterministic, cryptographically grounded DDQ package** directly from static source invariants and non-secret operational metadata.

| Stakeholder Audience | Primary Due-Diligence Focus | Key APEX Verification Artifacts |
|---|---|---|
| **Family Offices** | Self-hosted zero custody, capital hard caps (`$5,000` pilot cap, 10% DD / 3% daily stops), white-label LP view-only links, print/PDF tear sheets | DDQ Sections 1, 3, 5, 7, 8 · `apex/app/licensing.py` · `apex/fund/fund_admin_accounting.py` |
| **Hedge Funds & Quant Desks** | Multiple-testing discipline (`REGISTRY_TRIALS` DSR deflation), one-shot holdout locks, multi-venue OMS idempotency, 3-way reconciliation & chaos drills | DDQ Sections 2, 3, 4, 6, 7 · `apex/trials.py` · `apex/ops_reconcile.py` · `apex/ops_paper_marathon.py` |
| **Exchange Partners (Intafaced)** | Decoupled `MultiVenueAdapter` boundary (zero external repo imports), paper-only adapter defaults, house market-making & inventory skew controls, static security posture | DDQ Sections 1, 4, 5, 6 · `apex/desk/intafaced_adapter.py` · `apex/security_audit.py` |
| **Pro Commercial Licensees** | Fail-closed tier resolution (`can_control=False` for all viewer/LP roles), hex-only CSS theme validation, GET-only Python SDK, zero-CDN browser security headers | DDQ Sections 1, 5, 8 · `apex/app/brand.py` · `apex/app/licensing.py` · `apex/app/client_sdk.py` |

---

## 2. The Eight Standard AIMA-Aligned DDQ Sections

Every JSON, Markdown, and print/PDF-ready HTML data-room artifact produced by `apex.app.ddq_packager` populates all eight institutional sections deterministically:

### Section 1 — Firm & Architecture (`firm_and_architecture`)
- **What allocators verify:** Organizational mandate, white-label identity (`apex/app/brand.py`), clean separation of APEX's seven architectural domains (Research, Pure Signal/Targets, Execution/OMS, Risk, Public Market Data Recorders, Append-Only Forward Ledger, Read-Mostly Control Center), decoupled Intafaced Exchange adapter boundary, unified zero-CDN Terminal asset integrity, and permanent human-in-the-loop governance (`owner_signoff_gate` capping automated readiness at `95.0%`).
- **Live sources:** `apex/app/brand.py`, `apex/ops_go_live.py`, `apex/cli_mission_control.py`.

### Section 2 — Strategy & Research Discipline (`strategy_and_research_discipline`)
- **What allocators verify:** Firm-wide multiple-testing accountability via `apex.trials.REGISTRY_TRIALS` (used to deflate every Deflated Sharpe Ratio), pre-registration in `docs/HL_EDGE.md` before seeing results, one-shot holdout locks (`apex/validation/holdout.py`), PBO/CSCV & purged walk-forward validation (`apex/validation/overfit.py`), mandatory lookahead-shuffling tests, pure strategy engine inventory under `apex/strategies/`, static `strategy_purity` enforcement (zero wallet/signing/live imports), and fail-closed orchestrator defaults (`0` sleeves `LIVE_AUTHORIZED` by default).
- **Live sources:** `apex/trials.py`, `apex/cli_mission_control.py`, `apex/security_audit.py`.

### Section 3 — Risk Management & Hard Caps (`risk_management_and_hard_caps`)
- **What allocators verify:** Code-enforced Stage-1 pilot caps (`HARD_CAP_USD = $5,000`, `2.0x` gross leverage, `5%` max per-coin equity weight, `4.0x` turnover, `3.0x` carry multiplier, `80%` real margin ceiling, `10%` peak-to-trough drawdown stop, `3%` daily loss stop), sticky fail-closed risk state (`RISK_UNREADABLE` trips immediately; 20-second double-read confirmation), unblockable risk reductions (`reduce_only` never blocked by `OrderGate` or `HALT`), `HALT` vs. `FLATTEN` kill semantics, machine-tagged exchange-side protective stops (`apex/live/exch_stops.py`), alert-only ADL priority monitoring (`apex/adl.py`), and stress/VaR tooling (`apex/risk/stress_engine.py`).
- **Live sources:** `apex/ops_go_live.py` (Gates 2, 4, 5).

### Section 4 — Execution & Multi-Venue OMS (`execution_and_multi_venue_oms`)
- **What allocators verify:** Offline CCXT multi-venue coverage across all 5 product verticals (Spot, Perp, Future, Option, DEX), APEX venue profiles (`apex/venue_profiles.py`), paper-only defaults across every secondary CEX and Intafaced adapter (`allow_live=False`, `order_path="paper"`), OMS safety switch posture (all boolean switches default `OFF`), deterministic client order IDs (`sha256(cycle|coin|leg)[:32]` logged to write-ahead `SentJournal` before send), IOC 0.5% slippage / 100 bp decision-mid price band, venue-native precision rounding, frontend builder-fee opt-out, 3-way Decimal reconciliation (`apex/ops_reconcile.py`), and 6-drill offline chaos certification (`apex/ops_paper_marathon.py`).
- **Live sources:** `apex/cli_mission_control.py`, `apex/ops_go_live.py` (Gates 2, 6).

### Section 5 — Custody & Key Security (`custody_and_key_security`)
- **What allocators verify:** 100% self-hosted zero-third-party custody model, trade-only exchange API wallets with withdrawals disabled on-venue, strict mainnet signer allowlist (`order`, `cancelByCloid` only), live results of all 7 static cybersecurity invariant checks in `apex/security_audit.py` (`hardcoded_secrets`, `static_v2_external_urls`, `static_v2_xss`, `unsafe_python_calls`, `server_security_headers`, `viewer_isolation`, `strategy_purity`), strict loopback (`127.0.0.1`) + private Tailscale TLS network perimeter, constant-time `hmac.compare_digest` auth, zero-CDN `Content-Security-Policy`, `X-Frame-Options: DENY`, non-root Docker `USER apex`, and read-only `state/mainnet:ro` container isolation (Audit Y07).
- **Live sources:** `apex/security_audit.py`, `apex/ops_go_live.py` (Gate 1).

### Section 6 — Operational Resilience & Failover (`operational_resilience_and_failover`)
- **What allocators verify:** Checksummed local disaster-recovery archives (`apex/recovery.py` `create`/`verify`/`restore` with SHA-256 manifest, mid-backup mutation abort, and mandatory exclusion of `ARMED`, `run.ps1`, `.key`, `.pem`, and `.env*`), atomic durable disk writes (`apex/fsutil.py`), singleton process locks, mandatory unique `APEX_HOST_ID` fencing preventing dual-host arming collisions, 12-minute dead-man alerting (`apex/live/quiet_alert.py`), 12-invariant SSRF-hardened Incident Sentinel (`apex/ops_incident_sentinel.py`), hourly clock-skew monitoring, Docker `restart: always` + healthchecks, production image-pin verification (`scripts/verify_image_pins.py`), and market-data freshness telemetry.
- **Live sources:** `apex/ops_go_live.py` (Gates 5, 8, 9).

### Section 7 — Independent Cryptographic Verification (`independent_cryptographic_verification`)
- **What allocators verify:** Append-only SHA-256 hash-chained forward ledger (`state/ledger/ledger.jsonl`), genesis line 0 pinning (`genesis.json`) and anti-fork `--held` verification, dual external RFC 3161 Time-Stamping Authorities (DigiCert & Sectigo) plus Bitcoin blockchain OpenTimestamps anchoring, strict unproven-interval penalty rules (unproven gains excluded, unproven losses kept in drawdown, `>5%` unproven forces `UNPROVEN`), zero-dependency single-file LP verifier (`apex/fund/ledger_verify.py` — stdlib-only with zero APEX imports), and exact Decimal multi-LP HWM share-class NAV + formula-injection-safe CSV accounting (`apex/fund/fund_admin_accounting.py`).
- **Live sources:** `apex/ops_go_live.py` (Gate 3).

### Section 8 — Commercial Licensing Tiers (`commercial_licensing_tiers`)
- **What allocators verify:** Full capability and quota matrix across all five licensing tiers (`proprietary_desk`, `hedge_fund`, `family_office`, `individual_pro`, `lp_viewer`), live programmatic verification that every tier hard-locks viewer/LP roles to `can_control=False` and `read_only=True`, fail-closed expiry/inactivity behavior, 4 hex-validated dark institutional white-label theme presets (`obsidian-acid`, `bloomberg-amber`, `institutional-slate`, `midnight-cyan`) constrained strictly to 27 allowlisted CSS custom properties (`ALLOWED_CSS_VARS`), and GET-only official Python Client SDK (`apex/app/client_sdk.py`).
- **Live sources:** `apex/app/licensing.py`, `apex/app/brand.py`.

---

## 3. Strict Zero-Secret & LP-Safe Data-Scrubbing Guarantees

Data-room packages are designed to be shared safely with external allocators, LPs, auditors, and exchange counterparties without risking credential exposure or host fingerprinting.

### 3.1 Forbidden Secret File Open-Guard (Never Opened)
Before any path is checked or opened, `apex.app.ddq_packager.is_secret_path()` blocks every credential, token, launcher, and private-key pattern:

| Blocked Pattern | Examples Refused Before Open |
|---|---|
| Control Center tokens & viewer registries | `state/app/token`, `state/app/token.*`, `state/app/viewers.json`, `state/app/remote.json`, `state/app/alerts.json` |
| Live/testnet launchers & server keys | `state/mainnet/run.ps1`, `state/testnet/run.ps1`, `state/mainnet/server_key.json` |
| Environment & key material | `.env`, `.env.*`, `mainnet.env`, `testnet.env`, `*.key`, `*.pem`, `*.p12`, `*.pfx`, `*.jks`, `*.der`, `*.crt` |
| Arbitrary secret stores | `secrets.json`, `credentials.json`, symlinks pointing outside allowed read-only targets |

### 3.2 Active Output Redaction & Zero-CDN HTML Hardening
Even if a non-secret operational file or caller-supplied `brand_cfg` contains sensitive strings or hostile markup, defense-in-depth scrubbing guarantees:

1. **Address & Key Redaction:** Every `0x[0-9a-fA-F]{40,}` wallet address or 64-hex key is scrubbed to `[REDACTED]`; PEM private-key blocks become `[REDACTED_PEM]`; `Bearer`, `sk-`, `ghp_`, `AKIA`, `?t=`, and secret key-value assignments are redacted.
2. **External URL Removal:** Every `http://`, `https://`, `ftp://`, `ws://`, `file:`, `javascript:`, `vbscript:`, `data:`, protocol-relative `//host.tld`, and `www.host.tld` reference is stripped to `[URL_REMOVED]`.
3. **Zero-CDN, Zero-Script HTML:** `render_ddq_html()` injects only hex-validated CSS custom properties from `apex.app.licensing.render_theme_css()`, uses local system fonts, emits zero `<script>` tags, zero `<iframe>` tags, and zero remote stylesheets/images.
4. **Strict XSS Escaping:** Every interpolated text and attribute value passes through `html.escape(scrub_sensitive_text(value), quote=True)`.
5. **NaN-Free Strict JSON:** All numeric outputs are checked with `math.isfinite()` so `json.dumps(payload, allow_nan=False)` succeeds unconditionally.
6. **Zero Unrequested Disk Writes:** Running the CLI prints strictly to `stdout` and leaves the repository and `state/` directories untouched.

---

## 4. Generating & Verifying the Institutional Data-Room Pack

### CLI Generation (Strictly Stdout — Zero Unrequested Disk Writes)

```bash
# 1. Structured JSON data-room payload (strict NaN-free JSON)
python -m apex.app.ddq_packager --root . --format json

# 2. Boardroom-ready Markdown DDQ
python -m apex.app.ddq_packager --root . --format md

# 3. Print/PDF-ready A4 HTML Data-Room Document (optional validated theme preset)
python -m apex.app.ddq_packager --root . --format html --theme institutional-slate
```

To export a printable A4 PDF for an LP data room, redirect stdout to a local staging folder outside tracked source (e.g. `reports/apex_ddq.html`) and print to A4 PDF from any browser — the embedded `@media print` stylesheet automatically switches to high-contrast executive print styling with clean page breaks.

### Python API with Custom White-Label Tenant Branding

```python
import json
from pathlib import Path
from apex.app.ddq_packager import build_ddq_payload, render_ddq_html, render_ddq_markdown

payload = build_ddq_payload(
    root=Path("."),
    brand_cfg={
        "firm_name": "Meridian Quantitative Partners",
        "product_name": "Meridian APEX Terminal",
        "tagline": "Systematic Market-Neutral Multi-Venue Portfolio",
        "theme": "institutional-slate",
        "prepared_for": "Qualified Institutional Allocators & Family Offices",
    },
)

json_text = json.dumps(payload, indent=2, allow_nan=False, sort_keys=True)
md_text = render_ddq_markdown(payload)
html_text = render_ddq_html(payload)
```

### Independent Allocator Verification Commands

```bash
# Re-verify static cybersecurity invariants offline
python -m apex.security_audit --root .

# Re-verify all 10 institutional Go-Live Readiness Gates offline
python -m apex.ops_go_live --root .

# Re-verify forward cryptographic ledger hash chain & RFC 3161 / OpenTimestamps proofs
python apex/fund/ledger_verify.py state/ledger
```
