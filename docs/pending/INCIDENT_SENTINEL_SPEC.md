# APEX 24/7 Autonomous Incident Responder, Watchdog Sentinel & Safe Alert Dispatch Engine (`ops_incident_sentinel`)

> **Status:** Draft operational SRE & risk-watchdog specification in `docs/pending/`. Pure deterministic offline evaluator and redacted payload formatter (`apex/ops_incident_sentinel.py`). **Zero live network calls, zero disk writes, zero order signing, zero kill-switch mutation (`mutated_live_state=False`).** Per `docs/GROUND_TRUTH.md` §0.3 and `AGENTS.md`, any future live wiring that sends webhooks or alters runner state requires explicit owner review and authorization.

---

## 1. Purpose, Scope, and Fail-Closed Safety Contract

APEX operates continuous live/testnet trading loops, hourly ticks, a 5-minute fast watch, and an L2/trade market-data recorder (`docs/GROUND_TRUTH.md` §2–§4). On Day-1 live operations, silent infrastructure failures—stale feeds, WebSocket reconnect storms, local PC clock drift, Hyperliquid IP rate-limit exhaustion, margin spikes, ADL queue exposure, unacknowledged `HALT`/`FLATTEN` flags (Audit A9), ledger/exchange reconciliation drift, execution slippage blowouts, missed heartbeats, disk/RAM exhaustion, or security posture regressions—must be detected deterministically every cycle and escalated to the operator without flooding alert channels or leaking secrets.

### 1.1 Absolute Invariants (Fail-Closed Boundary)

1. **Strictly Advisory / Signal-Only (`mutated_live_state = False`):**
   - `apex/ops_incident_sentinel.py` NEVER writes `HALT`, `FLATTEN`, `ARMED`, `risk.json`, or any file in `state/`.
   - `EscalationDecision.mutated_live_state` and `AlertPayload.mutated_live_state` are hard-coded `False` and enforced in `__post_init__` (attempting to instantiate either with `True` raises `ValueError`).
   - `AlertPayload.transmitted` is hard-coded `False` and enforced in `__post_init__`: the engine produces validated, redacted, ready-to-send JSON payload dictionaries without performing network I/O.
2. **Pure Python Stdlib & Zero Side Effects:**
   - Uses only pure Python standard-library data/math/URL/IP modules (`dataclasses`, `datetime`, `hashlib`, `ipaddress`, `json`, `math`, `re`, `time`, `typing`, `urllib.parse`).
   - Imports ZERO socket, HTTP client, subprocess, or filesystem modules.
   - Outputs are strictly RFC 8259 JSON-safe (`json.dumps(..., allow_nan=False)`).
3. **Clock Domains Never Mixed (`docs/GROUND_TRUTH.md` §0.2, §6.1):**
   - Exchange event timestamps (`exch_ts` / `exchange_ts`), local receipt timestamps (`recv_ts` / `last_feed_recv_ts`), and evaluation wall-clock time (`now_ts`, injectable for determinism) are kept in distinct fields and never conflated.
   - All formatted timestamps are UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`).
4. **Corrupt / Non-Finite Telemetry Fails Closed:**
   - Any numeric metric carrying `NaN`, `+Inf`, `-Inf`, or an unparseable non-numeric string NEVER silently evaluates as healthy (`NaN >= threshold` is `False` in IEEE-754). Instead, it immediately triggers a deterministic `P1` (`AUTO_PAUSE_ENTRIES_RECOMMENDED`) breach on that invariant.

---

## 2. Mandatory Pre-Code Protocol (`docs/GROUND_TRUTH.md` §0.3)

### 2.1 State Transitions & Crash/Disconnect Invariants

Because the sentinel is pure and stateless per health evaluation (`evaluate_desk_health`) and keeps only in-memory alert-deduplication state (`AlertDispatcher`):

| Condition | On Disk | On Exchange | Next Evaluation Pass Concludes |
|---|---|---|---|
| Sentinel process crashes mid-cycle | Unchanged (zero disk writes) | Unchanged (zero orders/cancels) | Re-evaluates fresh telemetry snapshot deterministically; `AlertDispatcher` cold-start emits the active breach once rather than silently dropping a P0 incident (fail-loud). |
| Network / internet disconnect | Runner flags and journals remain at last durable write (`fsutil.write_durable`) | Open positions & resting exchange stops (if enabled) unchanged | Local feed/heartbeat/WS telemetry ages out -> `feed_staleness`, `ws_disconnect_storm`, `runner_heartbeat_missed` trigger `HALT_RECOMMENDED`; off-machine dead-man (`ntfy` / `hc-ping.com`) alerts operator independently. |
| Operator writes `HALT` or `FLATTEN` while loop is dead (Audit A9) | Flag file exists with mtime `t_flag`; `journal.jsonl` / `alive.json` has no pass `>= t_flag - 2s` | Positions remain open | `kill_switch_desync` fires `P0` (`EMERGENCY_FLATTEN_RECOMMENDED` for `FLATTEN` unack `>= 600s` or dead armed loop; `HALT_RECOMMENDED` for `HALT` unack `>= 600s`) with off-machine API wallet revocation runbook (`apex/app/kill_status.py:30-34`). |
| Telemetry snapshot has torn/partial JSON upstream | Upstream file falls back to `.bak` or yields missing/corrupt fields | Unchanged | Corrupt/NaN fields trigger `P1` fail-closed breach; missing `kill_status` or `heartbeat` when explicitly marked dead triggers `P0`. |

### 2.2 Concurrency and Failure Modes

1. **Alert Storms & Flapping (`BREACH -> NOMINAL -> BREACH`):** Handled by deterministic per-`(channel, fingerprint)` deduplication with exponential cooldown backoff (`base_cooldown_s * backoff_factor**(n-1)` capped at `max_cooldown_s`). Cooldown persists across brief nominal flaps until expiry, while **any severity/escalation-tier upgrade or `P0` escalation immediately bypasses cooldown and quiet hours**.
2. **Duplicate Parallel Evaluators:** Because `evaluate_desk_health` is a pure deterministic function of `(telemetry_snapshot, thresholds, now_ts)`, two evaluators reading the same snapshot produce bit-for-bit identical `EscalationDecision` outputs and identical `Incident.fingerprint` values (allowing downstream PagerDuty `dedup_key` coalescing).
3. **SSRF & DNS Rebinding Defense-in-Depth (Audit L-03):** `validate_webhook_url` enforces strict HTTPS, port 443, public host allowlisting, and rejection of all private/loopback/link-local/CGNAT/obfuscated IP literals offline (zero DNS/socket calls). Any future live HTTP transport layer that transmits `AlertPayload` MUST additionally resolve the hostname and verify every resolved IP against `is_blocked_ip(ip_str)` immediately prior to connecting, with HTTP redirects disabled (`allow_redirects=False`).
4. **Secret Leakage in Alert Payloads:** Untrusted error strings, exception traces, log tails, or wallet addresses flowing through telemetry are scrubbed by `redact_alert_text` recursively across every text field and channel payload dictionary before return.
5. **Rate-Limit Contention & 429s:** `rate_limit_exhaustion` monitors Hyperliquid's shared `1,200` weight/min IP budget (`apex/ratelimit.py:37-39`, where `300` weight is reserved for trade priority) plus trailing 5-minute HTTP 429 counts.

---

## 3. Five-Tier Deterministic Escalation State Machine

```mermaid
stateDiagram-v2
    [*] --> NOMINAL
    NOMINAL --> DEGRADED_ALERT: Any P2 breach
    DEGRADED_ALERT --> AUTO_PAUSE_ENTRIES_RECOMMENDED: Any P1 breach
    AUTO_PAUSE_ENTRIES_RECOMMENDED --> HALT_RECOMMENDED: Any P0 halt-class breach
    HALT_RECOMMENDED --> EMERGENCY_FLATTEN_RECOMMENDED: Any P0 flatten-class breach
    NOMINAL --> EMERGENCY_FLATTEN_RECOMMENDED: Direct P0 flatten-class breach
    EMERGENCY_FLATTEN_RECOMMENDED --> NOMINAL: All 12 invariants healthy (manual operator resolution)
```

| Rank | Escalation Level | Trigger Severity | Advisory Operator Meaning | `mutated_live_state` |
|---:|---|---|---|---|
| 0 | `NOMINAL` | `INFO` (0 breaches) | All 12 production invariants within safe bounds; continue normal 24/7 monitoring. | `False` |
| 1 | `DEGRADED_ALERT` | `P2` | Early warning / degradation; notify operator (respects quiet hours); no immediate pause required. | `False` |
| 2 | `AUTO_PAUSE_ENTRIES_RECOMMENDED` | `P1` | Material execution, data, or risk degradation; recommend halting new risk-increasing entries while allowing risk-reducing exits (`order_gate.py:6`). | `False` |
| 3 | `HALT_RECOMMENDED` | `P0` (halt-class) | Critical operational, risk, accounting, or security breach; immediate P0 page (bypasses quiet hours & cooldown) recommending `mainnet.halt` / `runner.halt`. | `False` |
| 4 | `EMERGENCY_FLATTEN_RECOMMENDED` | `P0` (flatten-class) | Imminent liquidation, unacknowledged/incomplete `FLATTEN`, dead armed loop (Audit A9), or catastrophic reconciliation divergence; immediate P0 page recommending `mainnet.flatten` or off-machine API wallet revocation + manual close on `app.hyperliquid.xyz`. | `False` |

### Monotonic Join Rule

Each triggered `Incident` carries both `severity ∈ {INFO, P2, P1, P0}` and `recommended_level ∈ ESCALATION_LEVELS`. For a set of triggered incidents $I$ on a cycle:

$$\text{decision.level} = \begin{cases} \text{NOMINAL} & \text{if } I = \emptyset \\ \arg\max_{x \in I} \operatorname{rank}(x.\text{recommended\_level}) & \text{otherwise} \end{cases}$$

$$\text{decision.highest\_severity} = \begin{cases} \text{INFO} & \text{if } I = \emptyset \\ \arg\max_{x \in I} \operatorname{sev\_rank}(x.\text{severity}) & \text{otherwise} \end{cases}$$

Incidents are sorted deterministically by `(-sev_rank, -level_rank, invariant)`.

---

## 4. The 12 Deterministic Health Invariants

All thresholds are configurable via the `thresholds` parameter to `evaluate_desk_health` without mutating `DEFAULT_THRESHOLDS`. Units and defaults are grounded in APEX's verified codebase constants.

| # | Invariant Name | Primary Telemetry Keys & Units | `P2` (`DEGRADED_ALERT`) | `P1` (`AUTO_PAUSE_ENTRIES_RECOMMENDED`) | `P0` (`HALT_RECOMMENDED`) | `P0` (`EMERGENCY_FLATTEN_RECOMMENDED`) | Ground-Truth Reference |
|---:|---|---|---|---|---|---|---|
| 1 | `feed_staleness` | `feed_age_s` (s), fallback `bbo_age_ms / 1000` or `now_ts - last_feed_recv_ts`; also `tape_age_s` (s), `targets_age_h` (h) | `feed_age_s >= 30` or `tape_age_s >= 600` or `targets_age_h >= 36` | `feed_age_s >= 120` or `tape_age_s >= 1800` or `targets_age_h >= 48` | `feed_age_s >= 600` or `tape_age_s >= 3600` | — | `GROUND_TRUTH.md` §6.1 (`MAX_BBO_AGE_MS = 30s`), `hl_status.py:48` (`TAPE_STALE_MIN = 10m`), `hl_core_exec.py:41` (`48h`) |
| 2 | `ws_disconnect_storm` | `ws_disconnects_5m` (count / 5 min; aliases `ws_disconnects_per_5m`, `ws_reconnects_5m`) | `>= 3` | `>= 6` | `>= 12` | — | `GROUND_TRUTH.md` §3 (`hl_recorder.py` reconnect replay rate ~3.7%) |
| 3 | `clock_skew_ms` | `abs(clock_skew_ms)` (ms; fallback `clock_skew_s * 1000` or `(local_ts - exchange_ts) * 1000`); `clock_measurement_age_h` (h) | `>= 1000` ms or `age_h >= 3.0` | `>= 5000` ms or `age_h >= 6.0` | `>= 10000` ms | — | `hl_status.py:43-45` (`CLOCK_SKEW_S = 5s`, `CLOCK_SKEW_HARD_S = 10s`, `CLOCK_STALE_H = 3h`) |
| 4 | `rate_limit_exhaustion` | `rate_limit_utilization` (ratio `0..1`, or `1 - remaining/capacity` w/ `capacity=1200`), `http_429_count_5m` (count) | `util >= 0.75` or `429s >= 1` | `util >= 0.90` or `429s >= 3` | `util >= 0.98` or `429s >= 10` | — | `apex/ratelimit.py:37-39` (`CAPACITY = 1200`, `RESERVE = 300` -> 75% boundary) |
| 5 | `margin_utilization_spike` | `margin_utilization` (ratio `0..1`, or `margin_used_usd / equity_usd`) | `>= 0.70` | `>= 0.80` | `>= 0.90` | `>= 0.95` | `mainnet.py:67` (`MARGIN_MAX = 0.80`), `stack_exec.py:801` (`MARGIN_CAP = 0.90`) |
| 6 | `adl_priority_spike` | `adl_priority_score` (dimensionless HL sorting index; aliases `max_adl_score`, `adl_score`) | `>= 1.5` | `>= 3.0` | `>= 5.0` | — | `apex/adl.py:34-35` (`ADL_WATCH = 1.5`, `ADL_HIGH = 3.0`, verified HL formula) |
| 7 | `kill_switch_desync` | `kill_switch_desync` (bool), `halt_unack_s` (s), `flatten_unack_s` (s), `flatten_incomplete` (bool), `unclosed_positions`, `armed_but_loop_dead` (bool), `disarmed_with_open_positions` (bool), or nested `kill_status` snapshot | `halt_unack_s >= 360` or `flatten_unack_s >= 360` | `disarmed_with_open_positions` | `halt_unack_s >= 600` | `kill_switch_desync` or `flatten_unack_s >= 600` or `flatten_incomplete` or `armed_but_loop_dead` | `apex/app/kill_status.py:25-34` (Audit A9, `UNACK_ALARM_S = 600s`, `EMERGENCY_RUNBOOK`) |
| 8 | `reconciliation_drift` | `reconciliation_drift_usd` (abs USD), `reconciliation_drift_bps` (abs bp), `foreign_fills_detected` (int/bool), `unmatched_open_orders` (int) | `usd >= 25` or `bps >= 25` or `unmatched >= 1` | `usd >= 100` or `bps >= 100` | `usd >= 250` or `bps >= 250` or `foreign_fills >= 1` | `usd >= 1000` or `bps >= 500` | `mainnet.py:64,119-132` ($5k pilot cap, foreign-fill check), `fund/ledger_recon.py` |
| 9 | `live_slippage_blowout` | `live_slippage_bps` (bp, adverse slippage; aliases `slippage_bps`, `realized_slippage_bp`, `slippage_bps_p95`) | `>= 15.0` bp | `>= 35.0` bp | `>= 75.0` bp | — | `GROUND_TRUTH.md` §1.1 (`MAX_SLIPPAGE = 50 bp`, `PRICE_BAND_BP = 100 bp`, testnet mean 4.3 bp) |
| 10 | `runner_heartbeat_missed` | `runner_heartbeat_age_s` (s; fallback `now_ts - last_runner_heartbeat_ts`); also `mainnet_alive_age_s`, `fast_watch_age_s`, `testnet_alive_age_s` | `age_s >= 360` or `fast_watch >= 600` | `age_s >= 600` or `testnet >= 4500` | `age_s >= 1200` or `fast_watch >= 1200` or (`mainnet_alive_age_s >= 600` while armed) | — | `apex/app/kill_status.py:25-27` (`MAINNET_ALIVE_STALE_S = 600s`, `FAST_WATCH_STALE_S = 1200s`, `TESTNET_ALIVE_STALE_S = 4500s`) |
| 11 | `disk_memory_pressure` | `disk_free_gb` (GB), `disk_used_pct` (%), `memory_used_pct` (%), `commit_free_gb` (GB) | `disk_free <= 40` or `disk_pct >= 85` or `mem_pct >= 85` or `commit_free <= 8` | `disk_free <= 15` or `disk_pct >= 92` or `mem_pct >= 92` or `commit_free <= 4` | `disk_free <= 5` or `disk_pct >= 97` or `mem_pct >= 97` or `commit_free <= 2` | — | `hl_status.py:51-53` (`MIN_DISK_GB = 40`, `MIN_COMMIT_GB = 8`) |
| 12 | `security_posture_regression` | `security_posture_ok` (bool), `security_regressions` (list[str]), `api_wallet_days_left` (days), `tls_cert_days_left` (days), `unsigned_arm_detected`, `secret_exposure_detected`, `unauthenticated_bind_detected` | `api_wallet_days <= 14` or `tls_days <= 14` | `api_wallet_days <= 3` or `tls_days <= 3` or `security_posture_ok is False` or non-critical `security_regressions` | `api_wallet_days <= 0` or `tls_days <= 0` or `unsigned_arm_detected` or `secret_exposure_detected` or `unauthenticated_bind_detected` or critical regression tag | — | `hl_status.py:589` (`API_WALLET_WARN_DAYS = 14`), `mainnet.py:90` (`arm_signed` Y07), Audit L-03 |

Every triggered `Incident` provides:
- A single-sentence plain-English `diagnosis` (strictly redacted, newline-stripped).
- An exact APEX operator `runbook_command` aligned with `apex/app/controls.py`, `apex/app/kill_status.py`, `apex/hl_status.py`, `apex/ops_audit.py`, `apex/adl.py`, `apex/live/mainnet.py`, `apex/fund/ledger_verify.py`, and `apex/app/phone_diag.py`.

---

## 5. Alert Storm Suppression, Cooldown Backoff & Quiet Hours

`AlertDispatcher` maintains pure in-memory per-`(channel, fingerprint)` delivery state:

1. **Deterministic Fingerprint:**
   $$\text{fingerprint} = \operatorname{SHA256}(\texttt{"apex-sentinel-v1|"} \| \text{scope} \| \texttt{"|"} \| \text{invariant})[:16]$$
   Keying on `(scope, invariant)` ensures a worsening incident (`P2 -> P1 -> P0`, or `HALT_RECOMMENDED -> EMERGENCY_FLATTEN_RECOMMENDED`) maps to the same dedup slot so escalation bypass logic is explicit and PagerDuty `dedup_key` updates the existing incident instead of spawning duplicate tickets.
2. **Exponential Cooldown Backoff:**
   - First emission ($k = 1$): allowed immediately; next eligible timestamp is $t + C_1$ where $C_1 = \text{base\_cooldown\_s}$ (default `300 s`; for `P0`, `p0_cooldown_s = 60 s`).
   - Subsequent emissions after cooldown expiry ($k \ge 2$):
     $$C_k = \min\!\left(C_{\max},\; C_1 \cdot \beta^{\min(k - 1,\, 16)}\right)$$
     with default $\beta = 2.0$, $C_{\max} = 3600\text{ s}$ (for `P0`, $C_{\max,\text{P0}} = 300\text{ s}$).
   - Duplicate alerts arriving at $t < \text{next\_allowed\_ts}$ with non-increasing severity and non-increasing escalation rank are suppressed (`suppressed_count += 1`).
3. **Immediate Escalation Bypass:**
   - If an incident's `severity_rank > state.last_severity_rank` OR `level_rank > state.last_level_rank` (for example `P2 -> P1`, `P1 -> P0`, or `HALT_RECOMMENDED -> EMERGENCY_FLATTEN_RECOMMENDED`), cooldown is **immediately bypassed** and the alert dispatches at once.
4. **P0 Quiet-Hours Bypass:**
   - When `quiet_hours_utc = (start_hour, end_hour)` is configured (supporting midnight wrap-around, e.g., `(15, 23)` UTC = `23:00–07:00` Bali UTC+8), `INFO`, `P2`, and `P1` alerts are suppressed during quiet hours.
   - `P0` incidents **always bypass quiet hours** (`AlertPayload.bypass_quiet_hours = True`).
5. **Channel Formatters (Strictly Offline):**
   - `slack_webhook`: Block Kit JSON (`text`, `blocks`) with explicit `mutated_live_state=false` context footer.
   - `discord_webhook`: Webhook JSON (`content`, `embeds`) with severity color coding and runbook field.
   - `telegram_bot`: Bot API `sendMessage` JSON (`chat_id`, `text`, `parse_mode`, `disable_web_page_preview`, `disable_notification`).
   - `pagerduty_v2`: Events API v2 JSON (`routing_key: "[REDACTED_ROUTING_KEY]"`, `event_action: "trigger"`, `dedup_key`, `payload`).

---

## 6. SSRF-Safe Webhook URL Validator (Solves Audit L-03)

Existing `apex/app/controls.py:693` and `apex/alert_config.py:104` only checked `url.startswith("https://")`, leaving an SSRF gap where an operator or compromised client could save `https://127.0.0.1:8765/...`, `https://169.254.169.254/...`, `https://10.0.0.1/...`, `https://100.64.1.5/...` (Tailscale CGNAT), or an arbitrary external host.

`validate_webhook_url(url, allowed_hosts=None)` enforces all of the following fail-closed checks (raising `WebhookValidationError(ValueError)` on any violation):

1. **Syntax & Hygiene:** Non-empty string (`<= 2048` chars), zero whitespace/control chars/backslashes/nulls, zero embedded credentials (`user:pass@host` strictly rejected).
2. **Scheme & Port:** Strictly `https://` ONLY (`http://`, `file://`, `ftp://`, `gopher://`, etc. rejected). If a port is explicitly present, ONLY port `443` is permitted.
3. **Forbidden Hostnames (always blocked even if supplied in custom `allowed_hosts`):**
   - `localhost`, `*.localhost`, `localhost.localdomain`, `ip6-localhost`, `ip6-loopback`
   - `*.local`, `*.internal`, `*.home.arpa`, `*.ts.net` (Tailscale MagicDNS), `metadata`, `metadata.google.internal`, `instance-data`
   - Non-ASCII / percent-encoded hostnames.
4. **Forbidden IP Networks & Obfuscated IP Literals (`is_blocked_ip`, always blocked):**
   - IPv4: `0.0.0.0/8`, `10.0.0.0/8`, `100.64.0.0/10` (RFC 6598 / Tailscale CGNAT), `127.0.0.0/8`, `169.254.0.0/16` (link-local / cloud IMDS), `172.16.0.0/12`, `192.0.0.0/24`, `192.0.2.0/24`, `192.168.0.0/16`, `198.18.0.0/15`, `198.51.100.0/24`, `203.0.113.0/24`, `224.0.0.0/4`, `240.0.0.0/4`.
   - IPv6: `::/128`, `::1/128`, `fc00::/7`, `fe80::/10`, `ff00::/8`, `64:ff9b::/96`, `64:ff9b:1::/48`, `2001:db8::/32`, plus IPv4-mapped IPv6 (`::ffff:0:0/96` unwrapped and checked against all IPv4 blocked CIDRs), plus any address with `not ip.is_global`.
   - Obfuscated numeric IPv4 literals (decimal integer e.g. `2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, shorthand `127.1`) are unconditionally rejected.
5. **Public Host Allowlist (`DEFAULT_ALLOWED_WEBHOOK_HOSTS`):**
   - Exact normalized hostname match required against:
     `hc-ping.com`, `hchk.io`, `ntfy.sh`, `hooks.slack.com`, `discord.com`, `discordapp.com`, `api.telegram.org`, `events.pagerduty.com`.
   - Any host outside the allowlist (e.g. `https://evil.example/...`) is strictly rejected.

---

## 7. Secret Redaction Specification (`redact_alert_text`)

All alert titles, diagnoses, bodies, custom details, and logged target URLs pass recursively through `redact_alert_text`:

| Pattern Class | Example Input | Redacted Output | Notes |
|---|---|---|---|
| 64-hex private key (`0x` prefix) | `0x` + 64 hex chars | `0x[REDACTED_64HEX]` | Applied **before** 40-hex wallet masking so zero key nibbles leak. |
| Bare 64-hex private key | 64 consecutive hex chars | `[REDACTED_64HEX]` | Matches `apex/app/data.py:55`. |
| API key (`sk-*`) | `sk-proj-abc1234567890` | `sk-[REDACTED]` | Covers OpenAI, Anthropic (`sk-ant-*`), Stripe (`sk_live_*` also matched). |
| Provider tokens | `xoxb-...`, `ghp_...`, `AKIA...` | `[REDACTED_TOKEN]` | Slack bot/app tokens, GitHub PATs, AWS access key IDs. |
| Bearer / Basic headers | `Authorization: Bearer eyJ...` | `Authorization: Bearer [REDACTED]` | Case-insensitive, idempotent. |
| Telegram bot URL token | `/bot123456:ABCdef.../sendMessage` | `/bot[REDACTED]/sendMessage` | Preserves host/endpoint while scrubbing bot secret. |
| Key-value credentials | `token=abc123`, `API_KEY="xyz"`, `password: foo`, `routing_key=...` | `token=[REDACTED]`, `API_KEY="[REDACTED]"` | Stops cleanly at `&`, whitespace, quotes, or JSON delimiters; idempotent. |
| 40-hex wallet address | `0x1234567890abcdef1234567890abcdef1234abcd` | `0x1234...abcd` | Preserves 4-hex prefix + 4-hex suffix for operator recognition without exposing full address. |

`redact_alert_text` is strictly idempotent: `redact_alert_text(redact_alert_text(s)) == redact_alert_text(s)`.
