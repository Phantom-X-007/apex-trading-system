# APEX Red-Team Cybersecurity & Zero-Trust Hardening Audit

- **Audit Date:** 2026-11-22
- **Target Repository:** `Phantom-X-007/apex-trading-system`
- **Audited Commit:** `41da8bd` (`Merge pull request #31 from Phantom-X-007/t3/orderbook-depth-engine`)
- **Methodology:** Read-only source code & configuration template review across Web Terminal/API, Multi-Venue OMS/Key Isolation, and Container/Supply-Chain layers. Zero live secret files, runtime `state/` directories, or `.env*` files were accessed.

---

## 1. Executive Security Posture Summary

| Severity | Count | Summary |
|---|---:|---|
| **CRITICAL** | **0** | Zero remote code execution, zero unauthenticated API bypass, zero tracked private keys, and zero live-signing leakage into pure strategy or web-viewer paths. |
| **HIGH** | **3** | (1) Unpinned web-triggered `pip install --user segno` + incomplete `_job_env()` secret scrubbing; (2) Viewer/LP isolation leakage of raw logs, internal docs (`AGENTS.md`, `docs/*`), and unmasked `/reports/dashboard.html`; (3) Docker `tick` service dropping `:ro` `state/mainnet` mount while `arm_signed` defaults to `False`. |
| **MEDIUM** | **8** | Unescaped `innerHTML` sinks in `chart.js`/`app.js`; Service Worker caching authenticated HTML/token + `/manifest.webmanifest` echoing `HttpOnly` cookie; incomplete CSP & missing SSE headers; testnet signer wrapper parity gap; mutable base image tag & lockfile missing wheel hashes; unsigned `pickle`/`joblib` model deserialization; container privilege/secret chmod gaps; `ThreadingHTTPServer` socket/thread DoS surface. |
| **LOW** | **6** | Ad-hoc `{{WHO}}` HTML sanitization; markdown protocol-relative `//host` links; owner-only SSRF on `alerts.heartbeat`; Drive mirror prefix/symlink hardening; spoofable loopback `Tailscale-User-Login` & viewer `/api/portfolio` history inconsistency; CSV formula-injection prefixing. |
| **PASS** | **18** | Verified zero-trust controls with exact `file:line` evidence across auth, CSRF, CSP, path traversal, viewer masking, API-wallet enforcement, signer action allowlists, paper-by-default OMS, and pure strategies. |

**Overall Verdict:** APEX's core execution safety and zero-trust architecture are substantially stronger than typical quant trading desks — notably the Hyperliquid mainnet API-wallet-only key guard (`key_refusal`), signer action allowlist (`order`, `cancelByCloid`), per-host `ARMED` binding, fail-closed licensing workspace resolver (`can_control=False`), zero-CDN `v2` terminal, and pure offline strategy layer. The open `HIGH` findings are localized hardening regressions (`compose.yml` volume override on `tick`, unpinned web-UI `pip install`, and viewer endpoint sprawl outside `OWNER_ONLY`) and are straightforward to remediate cleanly.

---

## 2. Threat Model (Six Trust Boundaries)

| Trust Boundary | Protected Assets | Adversary / Failure Vectors | Existing Controls (`file:line`) | Residual Risk & Tracking IDs |
|---|---|---|---|---|
| **1. Local PC** (Operator Workstation, `127.0.0.1`) | Owner token (`state/app/token`), HMAC `arm.key`, browser session, local shell jobs | Malicious local process or browser tab CSRF/DNS-rebinding; local account reading weak-perm secret files; unpinned `pip` supply-chain execution via web UI | Loopback bind (`server.py:621`); `Host` allowlist (`server.py:330-332`); `Origin` + JSON `Content-Type` on `POST` (`server.py:519-533`); `SameSite=Strict; HttpOnly` cookie (`server.py:386`); `arm.key` `0o600` (`mainnet.py:310`) | Unpinned `pip install` & partial `_job_env()` scrub (`H-01`); weak file perms on `token`/`viewers.json` (`M-07`); loopback `Tailscale-User-Login` spoofing (`L-05`) |
| **2. Tailscale Phone** (Remote Owner Mobile via `tailscale serve`) | Owner token in `?t=` URL, PWA Cache Storage, SSE live feed | Shared/lost phone retaining cached owner HTML/token after switching to viewer link; `HttpOnly` cookie reflection via manifest; tailnet slowloris DoS | HTTPS `SameSite=Lax; Secure; HttpOnly` cookie (`server.py:386`); `_same_session` cookie/header check (`server.py:348-355`); SSE owner-reserved slots (`stream.py:41-42`) | SW caches `?t=` owner HTML (`M-02`); `/manifest.webmanifest` exposes cookie token (`M-02`); no pre-auth socket timeout (`M-08`) |
| **3. Viewer / LP Links** (External Read-Only Stakeholders) | Operational logs, host paths, full wallet addresses, internal strategy/research docs, control endpoints | Curious or semi-trusted LP scraping raw APIs (`/api/services`, `/api/docs`, `/api/testnet`, `/api/runner`, `/reports/dashboard.html`) or attempting control escalation | `OWNER_ONLY` (`server.py:46`); `for_viewer()` address/path masking (`server.py:55-120`); `POST` owner-only (`server.py:515`); immediate SSE revocation (`stream.py:524`); `licensing.py` fail-closed `can_control=False` (`licensing.py:434-445`) | Raw logs, `AGENTS.md`/`docs/*`, and static dashboard leak to viewers (`H-02`); `/api/portfolio` exposes `history` (`L-05`) |
| **4. Tokyo VPS** (Dockerized Production Host) | `state/mainnet/ARMED`, `arm.key`, container rootfs, pinned dependencies, ML model snapshots | Compromised `tick`/`app` container forging `ARMED` or escalating privileges; mutable upstream Docker/PyPI compromise; poisoned `.joblib`/`.pkl` artifact | `x-apex` mounts `state/mainnet:ro` (`compose.yml:27`); `USER apex` non-root (`Dockerfile:19`); `--only-binary :all:` + `verify_image_pins.py` (`Dockerfile:11`) | `tick` overrides `volumes:` dropping `:ro` (`H-03`); `arm_signed` defaults `False` (`H-03`); mutable `python:3.13-slim` + lockfile lacks `--hash=` (`M-05`); unsigned `joblib`/`pickle` load (`M-06`); missing `cap_drop`/`read_only`/`no-new-privileges` & `network_mode: host` on `app` (`M-07`) |
| **5. Commercial Licensee** (White-Label / Multi-Tenant Workspace) | Tenant CSS/HTML rendering, license tier boundaries, offline LP tear sheets | Malicious licensee config injecting CSS/HTML/JS via brand vars or workspace metadata; expired/viewer tier escalating to live controls | Strict hex regex allowlist for CSS vars (`brand.py:14,91-96`; `licensing.py:39,231,639`); fail-closed `resolve_workspace()` (`licensing.py:393-476`); zero-CDN `html.escape` tear sheet (`licensing.py:613-1046`) | Unescaped `chart.js` / confirm-dialog `innerHTML` if reused with untrusted tenant strings (`M-01`); incomplete CSP `base-uri`/`form-action` (`M-03`) |
| **6. Multi-Venue API Keys & OMS** | `HL_MAINNET_AGENT_KEY`, `HL_TESTNET_KEY`, live capital, venue order state | Accidental master-key usage; unauthorized withdrawal/transfer signing; paper-to-live confusion; strategy code importing signers; Drive mirror leaking keys | `key_refusal()` rejects account key (`mainnet.py:373-384`); `ALLOWED_ACTIONS = ("order", "cancelByCloid")` + multi-path hooks (`mainnet.py:1055-1104`); `del key` after init; `SentJournal` pre-send fsync (`venue_spine.py:86-176`); `IntafacedVenueAdapter` paper-by-default (`intafaced_adapter.py:833-840`); pure `apex/strategies/` | `testnet_check.make_exchange` misses snake_case/`request`/`fetch2` guards (`M-04`); `mirror_brain_to_drive.ps1` boundary & symlink gaps (`L-04`) |

---

## 3. Ranked Findings Table

### CRITICAL Findings

None identified (`0`).

### HIGH Findings

| ID | Finding | Evidence (`file:line`) | Impact & Root Cause |
|---|---|---|---|
| **H-01** | **Unpinned runtime `pip install --user segno` via Web Control Job & incomplete `_job_env()` secret scrubbing** | `apex/app/controls.py:401-402`, `apex/app/controls.py:439-442`, `deploy/compose.yml:181` | `JOBS["qr_support"]` invokes `python -m pip install --user segno` with no version pin, no `-c requirements.lock`, no `--only-binary :all:`, and no hash check, allowing arbitrary build/code execution on supply-chain compromise or DNS/MITM. Simultaneously, `_job_env()` strips only `HL_TESTNET_KEY`, `HL_TESTNET_ADDRESS`, and `APEX_STACK_TESTNET` — failing to strip `HL_MAINNET_AGENT_KEY`, `HL_MAINNET_ADDRESS`, `APEX_ALERT_URL` (explicitly passed to `app` in `compose.yml:181`), `APEX_HEARTBEAT_URL`, or generic `*_KEY`/`*_SECRET`/`*_TOKEN` vars before spawning `pip`, `git`, `pytest`, or `powershell.exe -ExecutionPolicy Bypass`. |
| **H-02** | **Incomplete Viewer/LP Isolation — raw operational logs, internal docs, and static dashboard exposed to view-only links** | `apex/app/server.py:46, 212-213, 232-236, 450-454`; `apex/app/data.py:606, 690-691, 1694-1707, 1738-1754`; `apex/dashboard.py:300-391` | `OWNER_ONLY` (`server.py:46`) explicitly blocks `/api/log` and `/api/audit` for viewers, yet viewers can still fetch: (a) 40+30 lines of `state/testnet/{keepalive,loop}.log` via `/api/testnet` (`data.py:690-691`); (b) 40+30 lines of `logs/{fund,paper}_tick.log`, `child_errors`, and `ops_audit` via `/api/services` (`data.py:1694-1707`); (c) 160 lines of `tickets.log` via `/api/runner` (`data.py:606`); (d) log inventory via `/api/logs` (`server.py:233`); (e) `AGENTS.md`, all `docs/*.md`, `docs/outside-review/*.md`, and `reports/*.md` via `/api/docs` & `/api/doc` (`server.py:235-236`, `data.py:1738-1754`); and (f) `/reports/dashboard.html` (`server.py:450-454`) without a `role != "owner"` guard or `for_viewer()` masking (unlike `/track_record.html` at `server.py:458` and `/export/*.csv` at `server.py:435`), exposing raw `hl_status` lines and `docs/ESTATE_LEDGER.md` research notes. |
| **H-03** | **Docker `tick` service drops `:ro` `state/mainnet` mount (Audit Y07 regression) while `arm_signed` defaults to `False`** | `deploy/compose.yml:27, 60-69`; `apex/live/mainnet.py:91` | YAML anchor `x-apex` (`compose.yml:27`) adds `../state/mainnet:/app/state/mainnet:ro` specifically so non-mainnet containers cannot forge `ARMED`. However, `tick` (`compose.yml:65-69`) declares its own `volumes:` key, which **replaces** (does not merge) the `x-apex` volume list, leaving `../state:/app/state` read-write for `state/mainnet/` as well. Because `tick` runs external market-data fetchers and holds `HL_TESTNET_KEY`, a compromise in `tick` can write `state/mainnet/ARMED` (or read `arm.key`). Compounded by `mainnet.py:91` defaulting `"arm_signed": False`, allowing unsigned `ARMED` files unless explicitly opted in. |

### MEDIUM Findings

| ID | Finding | Evidence (`file:line`) | Impact & Root Cause |
|---|---|---|---|
| **M-01** | **Unescaped `innerHTML` sinks in `chart.js` and `app.js` confirmation dialog** | `apex/app/static/v2/chart.js:111-113, 137`; `apex/app/static/v2/app.js:192, 196-201, 289` | `chart.js` interpolates `coin` and `interval` unescaped into `host.innerHTML` (`aria-label="${coin} ${interval}..."`) and `hud.innerHTML`. Currently mitigated on `/api/candles` by `_COIN` regex validation (`apex2_data.py:45,275`) and CSP `script-src 'self'`, but `ApexChart.mount` is a reusable widget and `style-src 'unsafe-inline'` allows HTML/CSS injection on untrusted input. Similarly, `app.js:192,196-201` builds `dir = "state/hl_core_exec/" + p.target + "/"` without `esc()` and renders `d.effect` via `$("#cf-body").innerHTML` (`app.js:289`), inconsistent with `esc(p.target)` used for `t`. |
| **M-02** | **Service Worker caches authenticated HTML containing owner token; `/manifest.webmanifest` reflects `HttpOnly` cookie token** | `apex/app/static/sw.js:34, 50-62`; `apex/app/server.py:390, 411-420, 561` | On remote phone access (`not self._local()`), `server.py:390` serves `/v2/?t=<token>` without redirecting, embedding `<meta name="apex-token" content="{{TOKEN}}">`. `sw.js:50-62` caches that full navigation response (keyed by URL including `?t=<token>`) in `apex-shell-v11`. Because `forget(req)` (`sw.js:34`) uses `ignoreSearch: false`, opening a viewer link on the same device does not evict the cached owner HTML/token. Additionally, `/manifest.webmanifest` (`server.py:415`) returns `"start_url": "/v2/?t=<tok>"` using only the `HttpOnly` cookie, bridging an `HttpOnly` credential into a readable response body. |
| **M-03** | **Incomplete CSP directives & missing security headers on `/api/stream` SSE/503 responses** | `apex/app/server.py:314`; `apex/app/stream.py:488-510` | `server.py:314` CSP omits `object-src 'none'`, `base-uri 'none'`, and `form-action 'self'` (neither `base-uri` nor `form-action` inherits from `default-src 'self'`), and includes `style-src 'self' 'unsafe-inline'`. Separately, `stream.py:488-510` writes raw HTTP 503 and 200 SSE responses bypassing `Handler._send()`, omitting `Content-Security-Policy`, `X-Frame-Options`, `Referrer-Policy`, and (on 503) `X-Content-Type-Options: nosniff`. |
| **M-04** | **Testnet signer wrapper guard parity gap vs. mainnet** | `apex/live/testnet_check.py:83-102` vs. `apex/live/mainnet.py:1055-1104` | `testnet_check.make_exchange` wraps only `ex.privatePostExchange`, omitting `ex.private_post_exchange`, `ex.request`, and `ex.fetch2` (all guarded in `mainnet.py:1087-1104`), and omits `ccxt_refusal()` and `key_refusal()`. Any ccxt code path routing through snake_case or `request`/`fetch2` bypasses the testnet action allowlist. |
| **M-05** | **Supply-chain pinning gaps: mutable Docker base tag & lockfile without wheel hashes** | `deploy/Dockerfile:3, 11`; `requirements.lock` | `Dockerfile:3` pins `FROM python:3.13-slim` by floating tag instead of immutable `@sha256:` digest. `requirements.lock` pins exact versions (82 entries verified by `verify_image_pins.py`) but contains `0` `--hash=sha256:` digests, and `Dockerfile:11` does not enforce `pip install --require-hashes`. |
| **M-06** | **Unsigned `pickle`/`joblib` model deserialization** | `apex/hl_quant.py:217`; `apex/ml/meta.py:136`; `apex/tape_learner.py:133, 174`; `apex/tape_timing.py:203`; `scripts/package_hl_snapshot.py:34, 63-70` | Model loaders call `joblib.load()` and `pickle.load()` directly on local disk files without verifying a cryptographic signature or pinned digest before deserialization. `package_hl_snapshot.py:63-70` optionally bundles `xs_ml_net.joblib` alongside only an unauthenticated `.sha256` file. If an attacker with write access to `state/` or a transferred snapshot tampers with a `.joblib`/`.pkl` file, loading executes arbitrary Python code. |
| **M-07** | **Container runtime hardening & secret file permission gaps** | `deploy/compose.yml:16-35, 160-182`; `apex/app/server.py:162, 171`; `apex/app/remote.py:49-52` | Compose services omit `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `read_only: true` rootfs, and `pids_limit`/memory caps; `app` runs with `network_mode: host` (`compose.yml:173`). On host/container filesystems, `server.py:162,171` (`state/app/token`) and `remote.py:52` (`state/app/viewers.json`, `remote.json`) write secrets with default process umask rather than enforcing `0o600` (contrast `mainnet.py:310` for `arm.key`). |
| **M-08** | **Unbounded thread/socket DoS surface on `ThreadingHTTPServer`** | `apex/app/server.py:274, 293-320`; `apex/app/stream.py:501` | `App(ThreadingHTTPServer)` spawns unbounded daemon threads with no pre-auth socket read timeout (only `stream.py:501` sets a 30s timeout post-auth) and no concurrency limit. Slowloris or unauthenticated idle connections on loopback/tailnet can exhaust file descriptors or threads. |

### LOW Findings

| ID | Finding | Evidence (`file:line`) | Impact & Remediation Direction |
|---|---|---|---|
| **L-01** | **Ad-hoc HTML escaping for `{{WHO}}` and raw `{{TOKEN}}` substitution** | `apex/app/server.py:561-562` | Uses `.replace("<", "").replace('"', "")` on `name` (misses `'`, `&`, `>`) and raw `.replace("{{TOKEN}}", tok)`. Replace both with `html.escape(..., quote=True)`. |
| **L-02** | **Markdown renderer permits protocol-relative `//host` URLs** | `apex/app/static/v2/app.js:1700` | Regex `/^(https?:)?[/]{2}/` permits `//host` links in rendered markdown (pre-escaped via `esc(s)`, so no XSS). Restrict to `/^https:\/\//i`. |
| **L-03** | **Owner-only SSRF surface on `alerts.heartbeat`** | `apex/app/controls.py:693` | Accepts any `https://` URL for heartbeat pings (including internal tailnet/RFC1918 HTTPS endpoints). Restrict to allowlisted heartbeat hosts (e.g., `hc-ping.com`) or reject private/loopback IPs after resolution. |
| **L-04** | **Drive mirror prefix boundary & robocopy symlink/exclusion gaps** | `scripts/mirror_brain_to_drive.ps1:23, 43, 58` | `$DestFull.StartsWith($RepoRoot)` lacks a trailing path separator (allows sibling folder collision like `repo-backup`), and `robocopy` omits `/SL` (symlink copy safety) and secret filenames `run.ps1`, `*.p12`, `*.pfx`, `mainnet.env`. |
| **L-05** | **Loopback `Tailscale-User-Login` trust & viewer `/api/portfolio` history inconsistency** | `apex/app/server.py:51, 338`; `apex/app/portfolio.py:90` | Any local loopback caller on `127.0.0.1` can set `Tailscale-User-Login` to spoof audit-log attribution. Also `/api/portfolio` (`portfolio.py:90`) exposes `history` (`perpWeek`/`week`) to viewers even though `VIEWER_DROP` (`server.py:51`) strips `history` on `/api/desk`. |
| **L-06** | **CSV accounting export lacks spreadsheet formula-injection neutralization** | `apex/app/server.py:441-449`; `apex/app/trading.py:3136-3157` | `csv.DictWriter` writes exchange strings (`coin`, `direction`, `fee_token`, `tx_hash`) without neutralizing leading `=`, `+`, `-`, `@` characters. Low severity today because `/export/*.csv` is owner-only (`server.py:435`) and Hyperliquid API values are constrained. |

### Verified Security Controls (`PASS`)

| ID | Verified Control | Evidence (`file:line`) |
|---|---|---|
| **P-01** | Loopback-only HTTP bind (`127.0.0.1`) | `apex/app/server.py:621` |
| **P-02** | Strict `Host` header allowlist (DNS-rebinding defense) | `apex/app/server.py:330-332` |
| **P-03** | `Origin` validation + JSON-only `Content-Type` on `POST` (CSRF defense) | `apex/app/server.py:519-533` |
| **P-04** | 256-bit `secrets.token_urlsafe(32)` tokens + atomic token rotation | `apex/app/server.py:161, 166-175`; `apex/app/remote.py:94` |
| **P-05** | Constant-time `hmac.compare_digest` across owner, viewer, and session cookie checks | `apex/app/server.py:354, 357`; `apex/app/remote.py:71, 74, 81` |
| **P-06** | `_same_session` cookie/header binding + `HttpOnly`/`SameSite=Strict` (local) & `SameSite=Lax; Secure` (Tailscale) | `apex/app/server.py:348-355, 386` |
| **P-07** | Path traversal containment & `STATIC_SUFFIXES` allowlist blocking `.md`/`LICENSE-*` | `apex/app/server.py:270-271, 404-408, 424-427`; `apex/app/data.py:1711-1754` |
| **P-08** | `localStorage` owner-only namespace & `NEVER_KEPT` exclusion + 401 cache purge | `apex/app/static/v2/app.js:99-128, 137` |
| **P-09** | SSE slot caps (`MAX_STREAMS=8`, `OWNER_RESERVED_SLOTS=2`), live viewer redaction & revocation | `apex/app/stream.py:41-42, 170-180, 482-487, 524-525`; `apex/app/server.py:482` |
| **P-10** | Candle fetch quota reservation limiting upstream proxy abuse | `apex/app/apex2_data.py:265, 283-288` |
| **P-11** | Zero external CDNs in `v2/*` (only documented `tailscale.com` & `hc-ping.com` help references) | Verified across all 18 files in `apex/app/static/v2/` (`app.js:2834, 2853`) |
| **P-12** | Strict hex-only CSS variable allowlists & fail-closed `resolve_workspace` (`can_control=False`) + zero-CDN escaped tear sheet | `apex/app/brand.py:14, 91-96`; `apex/app/licensing.py:39, 231, 393-476, 613-1046` |
| **P-13** | Clean canvas-only `depth.js` (zero `innerHTML`) and properly escaped `live.js` | `apex/app/static/v2/depth.js` (0 `innerHTML`); `apex/app/static/v2/live.js:429, 453, 465, 496` |
| **P-14** | Mainnet API-wallet-only enforcement (`key_refusal`), `del key`, and strict `is_mainnet_url` host check | `apex/live/mainnet.py:179-187, 373-384, 1605-1609` |
| **P-15** | Mainnet signer action allowlist (`order`, `cancelByCloid`) across all ccxt entrypoints + `ccxt_refusal()` + fail-closed `risk_tripped` | `apex/live/mainnet.py:214-235, 1055-1140` |
| **P-16** | Durable pre-send `SentJournal` intent logging & paper-by-default `IntafacedVenueAdapter` (`PermissionError` live gate) | `apex/desk/venue_spine.py:86-176`; `apex/desk/intafaced_adapter.py:833-840` |
| **P-17** | Zero signing/wallet/key/network imports across all 20 strategy modules & zero hardcoded secrets across 905 tracked files | Verified by `apex/security_audit.py` across `apex/strategies/*`, `apex/*`, `scripts/*`, `deploy/*` |
| **P-18** | Zero `eval`/`exec`/`yaml.load`/`subprocess(..., shell=True)` in `apex/app/` and `apex/desk/`, plus `verify_image_pins.py` hygiene | Verified by AST scan (`apex/security_audit.py`) and `python scripts/verify_image_pins.py` (82 lock entries, `USER apex`) |

---

## 4. Copy-Paste-Ready Remediation Patches & Priorities

> **Note:** Per audit isolation boundaries, no existing files were modified in this pass. Apply the patches below in priority order in dedicated hardening PRs.

### Priority 1 — Remediate `HIGH` Findings (`H-01`, `H-02`, `H-03`)

#### Patch H-01: Remove unpinned web `pip install` & scrub all secret env vars (`apex/app/controls.py`)

```diff
--- a/apex/app/controls.py
+++ b/apex/app/controls.py
@@ -398,8 +398,10 @@ JOBS = {
         "cmd": lambda: [_python(), "-m", "apex.dashboard"],
     },
     "qr_support": {
-        "title": "Install QR support", "level": CAUTION, "desc": "python -m pip install --user segno: a small QR library.",
-        "cmd": lambda: [_python(), "-m", "pip", "install", "--user", "segno"],
+        "title": "Install QR support (pinned wheel)", "level": CAUTION,
+        "desc": "Installs segno strictly from pinned wheels in requirements.lock.",
+        "cmd": lambda: [_python(), "-m", "pip", "install", "--user", "--only-binary", ":all:",
+                        "-c", str(D.ROOT / "requirements.lock"), "segno"],
     },
 }
@@ -436,9 +438,16 @@ def _python() -> str:
     return sys.executable or "python"


+_SECRET_ENV_SUBSTRINGS = ("KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH", "ALERT_URL", "HEARTBEAT_URL")
+_SECRET_ENV_EXACT = frozenset({
+    "HL_TESTNET_KEY", "HL_TESTNET_ADDRESS", "APEX_STACK_TESTNET",
+    "HL_MAINNET_AGENT_KEY", "HL_MAINNET_ADDRESS",
+})
+
+
 def _job_env() -> dict:
-    env = {k: v for k, v in os.environ.items() if k not in ("HL_TESTNET_KEY", "HL_TESTNET_ADDRESS", "APEX_STACK_TESTNET")}
+    env = {
+        k: v for k, v in os.environ.items()
+        if k not in _SECRET_ENV_EXACT and not any(s in k.upper() for s in _SECRET_ENV_SUBSTRINGS)
+    }
     env["PYTHONIOENCODING"] = "utf-8"
     return env
```

*(Recommended stronger alternative: pre-install `segno` in `deploy/requirements.txt` + `requirements.lock` and delete the runtime `qr_support` web job entirely.)*

#### Patch H-02: Enforce strict Viewer/LP isolation across logs, docs, and dashboard (`apex/app/server.py`)

```diff
--- a/apex/app/server.py
+++ b/apex/app/server.py
@@ -43,7 +43,10 @@ TOKEN_FILE = D.APP / "token"
 COOKIE = "apex_token"
 PORT = 8765
 READ_ONLY = {"/api/ping", "/api/state"}
-OWNER_ONLY = ("/api/log", "/api/audit", "/api/account/raw", "/api/latency")   # raw logs, the control audit trail, the exchange's raw read, server network probe
+OWNER_ONLY = (
+    "/api/log", "/api/logs", "/api/audit", "/api/account/raw", "/api/latency",
+    "/api/docs", "/api/doc", "/api/services",
+)
 VIEWER_DROP = ("raw", "closed_all", "transfers", "history")
@@ -84,6 +87,12 @@ def for_viewer(path: str, obj):
     if isinstance(obj, dict):
         obj = {k: v for k, v in obj.items() if k not in VIEWER_DROP}
+        if path == "/api/testnet":
+            obj = {k: v for k, v in obj.items() if k not in ("keepalive", "loop_log")}
+        elif path == "/api/runner":
+            obj = {k: v for k, v in obj.items() if k != "tickets"}
+        elif path == "/api/portfolio":
+            obj = {k: ({ak: av for ak, av in v.items() if ak != "history"} if isinstance(v, dict) else v) for k, v in obj.items()}
@@ -450,6 +459,8 @@ class Handler(BaseHTTPRequestHandler):
         if url.path == "/reports/dashboard.html":
             if not authed:
                 return self._send(401, b"unauthorized", "text/plain")
+            if role != "owner":
+                return self._send(403, b"view-only link", "text/plain")
             p = D.ROOT / "reports" / "dashboard.html"
```

#### Patch H-03: Restore `:ro` `state/mainnet` mount on `tick` and default `arm_signed` to `True` (`deploy/compose.yml`, `apex/live/mainnet.py`)

```diff
--- a/deploy/compose.yml
+++ b/deploy/compose.yml
@@ -63,6 +63,7 @@ services:
     command: ["python", "-u", "deploy/tick_loop.py"]
     volumes:
       - ../state:/app/state
+      - ../state/mainnet:/app/state/mainnet:ro   # Audit Y07: tick must never write ARMED or read/modify arm.key
       - ../data:/app/data
       - ../logs:/app/logs
       - ../reports:/app/reports
--- a/apex/live/mainnet.py
+++ b/apex/live/mainnet.py
@@ -88,7 +88,7 @@ def default_config() -> dict:
     return {...,
-            "info_retry": False, "flatten_keeps_stops": False, "exch_stop_trail": False, "arm_signed": False}
+            "info_retry": False, "flatten_keeps_stops": False, "exch_stop_trail": False, "arm_signed": True}
```

### Priority 2 — Remediate `MEDIUM` Findings (`M-01` through `M-08`)

#### Patch M-01: Escape `chart.js` and `app.js` confirmation dialog `innerHTML` sinks

```diff
--- a/apex/app/static/v2/chart.js
+++ b/apex/app/static/v2/chart.js
@@ -1,6 +1,7 @@
 (function () {
   "use strict";
+  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
@@ -110,7 +111,7 @@
     host.innerHTML = `<div class="tv-wrap" style="height:${height}px">
-      <canvas class="tv-canvas" role="img" aria-label="${coin} ${interval} interactive chart"></canvas>
+      <canvas class="tv-canvas" role="img" aria-label="${esc(coin)} ${esc(interval)} interactive chart"></canvas>
@@ -134,7 +135,7 @@
-      hud.innerHTML = `<span class="tv-sym">${coin} · ${interval}</span>
+      hud.innerHTML = `<span class="tv-sym">${esc(coin)} · ${esc(interval)}</span>
--- a/apex/app/static/v2/app.js
+++ b/apex/app/static/v2/app.js
@@ -189,7 +189,7 @@ function describe(action, p) {
-  const dir = p.target ? `state/hl_core_exec/${p.target}/` : "";
+  const dir = p.target ? `state/hl_core_exec/${esc(p.target)}/` : "";
```

#### Patch M-02: Never cache `?t=` navigation HTML in Service Worker & avoid reflecting cookie token in `/manifest.webmanifest`

```diff
--- a/apex/app/static/sw.js
+++ b/apex/app/static/sw.js
@@ -31,7 +31,7 @@ self.addEventListener("activate", (e) => {

 async function forget(req) {
-  try { const cache = await caches.open(SHELL); await cache.delete(req, { ignoreSearch: false, ignoreVary: true }); } catch (_) {}
+  try { const cache = await caches.open(SHELL); await cache.delete(req, { ignoreSearch: true, ignoreVary: true }); } catch (_) {}
 }
@@ -48,14 +48,14 @@ self.addEventListener("fetch", (e) => {
   if (req.mode === "navigate") {
-    e.respondWith(
-      fetch(req).then((r) => {
-        if (r.ok && !url.searchParams.has("logout")) {
-          const copy = r.clone();
-          caches.open(SHELL).then((c) => c.put(req, copy)).catch(() => {});
-        }
-        return r;
-      }).catch(async () => (await caches.match(req)) || offlinePage())
-    );
+    // Never persist authenticated HTML carrying ?t= or embedded <meta name="apex-token"> in Cache Storage.
+    e.respondWith(
+      fetch(req).then((r) => {
+        if (r.status === 401 || r.status === 403) forget(req);
+        return r;
+      }).catch(() => offlinePage())
+    );
     return;
   }
```

#### Patch M-03: Tighten CSP directives and send full security headers on `/api/stream`

```diff
--- a/apex/app/server.py
+++ b/apex/app/server.py
@@ -311,7 +311,7 @@ class Handler(BaseHTTPRequestHandler):
-        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
+        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; object-src 'none'; form-action 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
--- a/apex/app/stream.py
+++ b/apex/app/stream.py
@@ -489,14 +489,18 @@ def serve(h, *, view=None, still_ok=None, role: str = "owner") -> None:
         h.send_response(503)
         h.send_header("Content-Type", "text/plain")
+        h.send_header("X-Content-Type-Options", "nosniff")
+        h.send_header("X-Frame-Options", "DENY")
+        h.send_header("Referrer-Policy", "no-referrer")
         h.end_headers()
         h.wfile.write(b"too many live streams open")
         return
@@ -504,6 +508,9 @@ def serve(h, *, view=None, still_ok=None, role: str = "owner") -> None:
         h.send_response(200)
         h.send_header("Content-Type", "text/event-stream; charset=utf-8")
         h.send_header("Cache-Control", "no-cache, no-store")
         h.send_header("X-Content-Type-Options", "nosniff")
+        h.send_header("X-Frame-Options", "DENY")
+        h.send_header("Referrer-Policy", "no-referrer")
+        h.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
```

#### Patch M-04: Bring `apex/live/testnet_check.py` signer guard to parity with `mainnet.py`

```diff
--- a/apex/live/testnet_check.py
+++ b/apex/live/testnet_check.py
@@ -95,7 +95,15 @@ def make_exchange(address: str, key: str, factory: Optional[Callable] = None):
             raise RuntimeError(f"refusing to send a {kind!r} action")
         return orig(params)
     ex.privatePostExchange = only_orders
+    ex.private_post_exchange = only_orders
+    orig_req = ex.request
+    def guard_request(path, api="public", method="GET", params=None, headers=None, body=None, config=None):
+        if str(path).lstrip("/") == "exchange" and str(api) == "private":
+            only_orders(params or {})
+        return orig_req(path, api, method, params, headers, body, config)
+    ex.request = guard_request
+    if hasattr(ex, "fetch2"):
+        ex.fetch2 = guard_request
     return ex
```

#### Patch M-05, M-06, M-07, M-08 Summary Actions

- **M-05 (Supply Chain):** Pin `deploy/Dockerfile:3` to `FROM python:3.13-slim@sha256:<verified-digest>`; regenerate `requirements.lock` with `pip-compile --generate-hashes` (or `uv pip compile --generate-hashes`) and change `deploy/Dockerfile:11` to `pip install --no-cache-dir --only-binary :all: --require-hashes -r requirements.lock`.
- **M-06 (Deserialization):** Migrate model artifacts to non-executable formats (ONNX / `skops.io` / JSON linear weights) where feasible; until migrated, compute and verify HMAC-SHA256 (or pinned SHA-256 manifest signed by the training host) before calling `joblib.load()` / `pickle.load()` in `apex/hl_quant.py:217`, `apex/ml/meta.py:136`, `apex/tape_learner.py:133,174`, and `apex/tape_timing.py:203`.
- **M-07 (Container & Secret File Perms):** Add `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `read_only: true`, `tmpfs: [/tmp:size=64m,noexec,nosuid]`, and `pids_limit: 128` to `x-apex` in `deploy/compose.yml`; replace `network_mode: host` on `app` with explicit `ports: ["127.0.0.1:8765:8765"]`; write `state/app/token`, `viewers.json`, and `remote.json` via `os.open(..., 0o600)` on POSIX (matching `mainnet.py:310`).
- **M-08 (HTTP DoS Hardening):** Set `timeout = 15` on `Handler` (`BaseHTTPRequestHandler.setup()` sets `self.connection.settimeout(15)` prior to request parsing) and cap active request threads in `App(ThreadingHTTPServer)` with a bounded `threading.BoundedSemaphore(64)`.

---

## 5. Automated Continuous Security Guardrails

To prevent regressions on every PR and CI run, two offline companions were added alongside this report:

1. **Static Security Scanner:** `apex/security_audit.py`
   - Run locally or in CI: `python -m apex.security_audit` (or `--json`).
   - Enforces: zero hardcoded secrets/keys/tokens in tracked source files; zero external CDNs or unauthorized `http(s)://` loads in `apex/app/static/v2/*` (allowing only `tailscale.com` and `hc-ping.com`); zero inline `<script>`/event handlers/dynamic JS `eval` in `v2/*`; zero `eval`/`exec`/`yaml.load` (without `SafeLoader`)/`subprocess(..., shell=True)`/`os.system`/`pickle.load` in `apex/app/` and `apex/desk/`; required security headers + `HttpOnly` + `hmac.compare_digest` in `apex/app/server.py`; viewer isolation invariants (`for_viewer`, `OWNER_ONLY`, and `can_control=False` in `apex/app/licensing.py`); and pure strategy isolation (zero signing/wallet/live imports or key references in `apex/strategies/`).
   - Strictly excludes `state/`, `data/`, `.env*`, `*.key`, `viewers.json`, `remote.json`, and `run.ps1`.
2. **Offline Regression Suite:** `tests/test_cybersecurity_audit.py`
   - Exercises `run_audit()` against the real repository tree (asserting `0` critical violations) and against isolated synthetic fixtures proving every single detector triggers reliably.
