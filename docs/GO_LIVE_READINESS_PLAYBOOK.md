# APEX Production Go-Live Readiness Playbook (72-Hour Mission Control)

- **Document Class:** Institutional Operations & Launch Governance
- **Applies To:** Hyperliquid Mainnet Pilot (`apex/live/mainnet.py`), Multi-Venue OMS Spine (`apex/desk/venue_spine.py`), Unified APEX Terminal (`apex/app/server.py`), and Decoupled Intafaced Exchange Boundary (`apex/desk/intafaced_adapter.py`)
- **Governing Contracts:** `AGENTS.md`, `docs/GROUND_TRUTH.md` (§0, §4, §6), `docs/audit/GO_LIVE_CHECKLIST.md`, `docs/RUNBOOK.md`, `docs/INTAFACED_APEX.md`
- **Automated Pre-Flight Verifier:** `python -m apex.ops_go_live [--root .] [--json]` (strictly offline, read-only, zero network calls, zero secret reads)

---

## Executive Launch Rule (Non-Negotiable)

> **Automated software NEVER arms live capital.**
> `python -m apex.ops_go_live` can reach at most **`READY_FOR_OWNER_SIGNOFF` (`95.0%`)** because Gate 10 (`owner_signoff_gate`) permanently remains `WARN` until the owner provides explicit authorization and types the arming confirmation phrase (`ARM MAINNET $<cap>`) on the designated trading host. Passing technical gates never authorizes raising `HARD_CAP_USD` (`$5,000`), enabling mainnet orders, or bypassing research/forward-evidence bars (`docs/audit/GO_LIVE_CHECKLIST.md` §A).

### Launch Mission Control: 10 Automated Pre-Flight Gates

Run both read-only verifiers before each milestone (`T-72h`, `T-48h`, `T-24h`, `T-0h`):

```bash
python -m apex.ops_go_live --json
python scripts/owner_preflight.py
```

| # | Gate ID | Category | Pass Requirement | Automatic `BLOCK` Trigger |
|---|---|---|---|---|
| 1 | `security_posture` | Security & Hardening | `apex.security_audit.run_audit` (if installed) or core static invariants pass with zero critical findings | Any critical violation, withdraw-capable signer action, or `0.0.0.0` default bind |
| 2 | `oms_safety_defaults` | Execution & OMS | All `apex/live/oms_switches.py` flags ship `False`; `mainnet.py` fail-closed; `state/mainnet/config.json` (if present) within hard caps | Corrupt `config.json`, `cap_usd > HARD_CAP_USD`, `max_dd > 10%`, `max_day > 3%`, or missing OMS files |
| 3 | `ledger_integrity` | Evidence & Accounting | `state/ledger/ledger.jsonl` hash-chain intact, `pilot_core` registered (`registry.books` or `change.add_books`), `fills.json` present | Broken SHA-256 `prev` hash link or malformed JSONL line |
| 4 | `risk_envelope` | Risk Governance | `HARD_CAP_USD = $5,000`, `MAX_GROSS <= 2.0x`, `MAX_COIN <= 5%`, `MAINNET_CORE_CARRY_MULT <= 3.0x`, `governor.py` & verified `adl.py` intact, `risk.json` untripped | Gross `> 2.0x`, coin cap `> 5%`, carry mult `> 3.0x`, corrupt/tripped `risk.json`, or missing risk modules |
| 5 | `kill_switch_infrastructure` | Kill Switches | `apex/app/kill_status.py` & `apex/live/exch_stops.py` (plus `kill_switch.py` if present) intact; active `HALT`/`FLATTEN` surfaced clearly (never bypassed) | Missing kill-switch / exchange-stops infrastructure |
| 6 | `multi_venue_readiness` | Multi-Venue OMS | Core spine (`venue_profiles`, `venue_spine`) & installed adapters (`intafaced_adapter`, `cex_adapters`, `ccxt_universe`) default to `paper_only=True` / `ORDER_NONE` | Any installed non-HL adapter defaulting to live order submission without explicit opt-in |
| 7 | `terminal_and_ops_ui` | Operations UI | `server.py`, `v2/index.html`, `v2/chart.js`, `v2/depth.js`, `sw.js` intact; zero CDN scripts; `/api/` uncached; `401`/`403` cache eviction | Missing Terminal v2/server/SW asset, external CDN script tag, or `/api/` caching in `sw.js` |
| 8 | `disaster_recovery` | Business Continuity | `apex/recovery.py` (excluding `ARMED`/`run.ps1`/keys), `scripts/package_hl_snapshot.py`, and `scripts/verify_image_pins.py` intact | Missing recovery/backup modules or missing secret exclusions in `apex/recovery.py` |
| 9 | `recorder_and_data_freshness` | Market Data | Non-secret `data/hl` metadata timestamps fresh (`<= 24h`); clean CI checkouts report `WARN` (`empty_checkout_ci`) gracefully | Never blocks CI checkouts; stale `data/hl` (`> 24h`) surfaces `WARN` before live arming |
| 10 | `owner_signoff_gate` | Human Governance | **Always `WARN` in automation.** Requires explicit human sign-off before arming mainnet or raising `HARD_CAP_USD` | Never auto-passes; caps automated score at `95.0%` |

---

## T-72h — Security & Control Hardening

**Objective:** Eliminate credential exposure, enforce strict network & viewer isolation, lock supply-chain hygiene, and verify zero-withdrawal key custody across every venue before touching live infrastructure.

### 1. Zero-Critical Static Security Audit & H-01 / H-02 / H-03 Remediation

Run the offline security & supply-chain verifiers:

```bash
python -m apex.ops_go_live
python scripts/verify_image_pins.py --json
```

Verify remediation of the three core hardening controls (**H-01**, **H-02**, **H-03**):

- **H-01 — Credential Isolation & Single-Host Key Custody:**
  - The Hyperliquid mainnet API (agent) private key exists on **exactly one host** (the dedicated Tokyo trading VPS at `/etc/apex/mainnet.env`, permissions `0600 root:root`), **never** on the PC, never inside git, never in `deploy/.env`, and never inside backups (`apex/recovery.py:MAINNET_EXCLUDED`, `scripts/evidence_backup.py:SKIP_FILES`).
  - Confirm `docker inspect` of every non-`mainnet` container shows zero `HL_MAINNET` environment variables (Audit Y14).
  - Confirm `deploy/compose.yml` mounts `../state/mainnet:/app/state/mainnet:ro` on all non-`mainnet`/`app` containers (Audit Y07) so no research or recorder container can forge `ARMED`.
  - Confirm `apex/live/mainnet.py` wraps the exchange signer to `ALLOWED_ACTIONS = ("order", "cancelByCloid")` only (withdrawals, transfers, vault trades, and builder-fee approvals are blocked in code, Audit E07).
- **H-02 — Network Surface, Auth & Viewer/LP Isolation:**
  - Control Center (`apex/app/server.py`) binds strictly to `127.0.0.1:8765` — zero `0.0.0.0` binding, zero public inbound AWS Security Group rules, and zero public SSH (Tailscale only).
  - Verify `sudo ss -tlnp` on the VPS shows only loopback (`127.0.0.1`) and `tailscaled`.
  - Verify owner vs. viewer/LP RBAC isolation (Audits A1, A2, A3, A10, A12, A15, A18):
    - Every write/control endpoint requires `X-APEX-Token` matched via `hmac.compare_digest` against cookie + server token.
    - Viewer/LP links are read-only (`POST` refused server-side), `for_viewer()` scrubs host filesystem paths and wallet addresses, SSE streams reserve `OWNER_RESERVED_SLOTS = 2` exclusively for the owner, and `sw.js` evicts cached shells on `401`/`403` (`forget(req)`).
    - Test owner token rotation (`ROTATE OWNER LINK` in Terminal Phones page) once in staging to confirm revoked phone sessions immediately return `401`.
- **H-03 — Supply Chain, Non-Root Container & Production Change Freeze:**
  - Confirm `scripts/verify_image_pins.py` passes with zero errors: every package in `deploy/requirements.txt` has an exact `==` pin in `requirements.lock`, zero `pytest`/dev tools in production requirements, `deploy/Dockerfile` enforces `--only-binary :all:` and drops privileges to non-root `USER apex`.
  - Record exact release git tag and built image digest (`docker image inspect apex-hl --format '{{.Id}}'`).
  - Confirm **zero coding agents** or agent tooling exist on the live VPS (`GO_LIVE_CHECKLIST.md` H3) and `getent group docker` contains only `root` (E5).
  - Enforce the launch **change freeze**: no deploys within 24 hours of a rebalance and never while an hourly or 5-minute pass is executing (H1).

### 2. Trade-Only / Zero-Withdrawal API Key Checklist (All Venues)

| Venue | Key Type & Permissions | Custody / Withdrawal Policy | Additional Mandatory Checks |
|---|---|---|---|
| **Hyperliquid Mainnet** (Active Pilot) | Dedicated API (agent) wallet created on `app.hyperliquid.xyz -> API` | **Zero withdrawal by protocol** (agent can only sign order/cancel; never use master wallet private key) | Exactly **1** approved agent wallet listed on account; `userAbstraction == "unifiedAccount"` (portfolio margin refused); record `agent_expires` in `state/mainnet/config.json` (14-day expiry alert Y14, 90-day rotation cadence). |
| **CCXT / CEX Venues** (Binance USD-M, OKX, Bybit, Deribit — Staged Paper-Only) | Dedicated sub-account trade-only API key (`order_path = none` until separately approved) | **Withdrawals OFF**, internal transfers OFF, margin/borrow changes restricted | Static Tokyo VPS IP allow-list mandatory; verify venue-specific `cloid` uniqueness (`apex/venue_profiles.py`) and `SentJournal` `open_only` IOC guard (`apex/desk/venue_spine.py`); written counsel clearance required before live activation (V01, V11). |
| **Intafaced Exchange** (Decoupled House MM / Treasury Plane) | Decoupled adapter via `apex/desk/intafaced_adapter.py` (`order_path="paper"`, `allow_live=False` default) | **Three-plane isolation (`docs/INTAFACED_APEX.md §4`):** Customer self-custody, Standard-mode builder-fee treasury, Unified-mode APEX trading account — never shared | Zero direct cross-repo imports; zero access to individual customer pre-trade order flow (`C1`); if custody & own-book MM are ever approved post-launch, use a dedicated zero-withdrawal MM sub-account with hard inventory limits. |

### 3. Tailscale ACL & Viewer/LP Isolation Check

- [ ] Tailscale ACL restricts `:443` (`tailscale serve -> 127.0.0.1:8765`) exclusively to owner devices and explicitly tagged read-only LP/team devices.
- [ ] iOS phone Tailscale VPN verified connected (iCloud Private Relay does not break MagicDNS `.ts.net` resolution); verify with `python -m apex.app.phone_diag`.
- [ ] Timed mobile kill-path latency check: owner opens APEX Terminal on phone over Tailscale HTTPS and confirms `Risk -> Stop Everything` panel loads live heartbeat in **< 2 minutes** (H2).

---

## T-48h — OMS, Kill-Switch & Failure Drill

**Objective:** Prove that crashes, disconnects, rate limits, thin books, and operator emergencies fail closed and close risk cleanly without duplicate or orphaned orders. Record every drill output with UTC timestamp in `docs/CONTROL_ACCEPTANCE.md`.

### 1. `SentJournal` Crash-Recovery & Idempotency Drill (Audit V02 / DST)

- Verify pre-send durability invariant (`apex/desk/venue_spine.py:SentJournal` and `state/mainnet/sent_cloids.jsonl`):
  1. Intent record is written, `flush()`ed, and `os.fsync()`ed **before** any network `submit()` call.
  2. Simulate a timeout/disconnect immediately after `submit()` -> verify journal records `status="unknown"` and `can_submit()` **refuses** any blind resend (`"unknown_outcome_lookup_required"`).
  3. Run `reconcile_unknown()` -> verify exchange `lookup(client_id)` resolves the exact status (`filled` / `open` / `not_found`) before any next cycle decision.
  4. Append a deliberate torn (newline-free) JSON tail to a scratch `SentJournal` and `journal.jsonl` -> verify `latest_by_id()` and `kill_status._latest_journal_pass()` skip the torn tail cleanly without crashing.
  5. Verify deterministic simulation tests (`tests/test_intafaced_adapter.py`, `tests/test_sprint6_audits.py`, `tests/test_audit_exec.py`) pass with **zero unsafe orders** and **zero duplicate IOC fills**.

### 2. `HALT` / `FLATTEN` / `DEADMAN` Kill-Switch Verification

Execute on testnet (or dry-run rehearsal) and confirm every state transition in `apex/app/kill_status.py` (Audit A9):

| Control | Trigger Mechanism | Expected System Behavior | Verification Bar |
|---|---|---|---|
| **`HALT`** | Create `state/mainnet/HALT` (Terminal 1-click) | Blocks **all new opening orders** immediately; 5-minute drawdown/day-loss watch **stays active** and writes `alive.json` (`halt: true`). | `kill_status` flips to `acknowledged` on next 5-min pass; `quiet_alert` still fires within 12 min if loop dies under HALT (Y01); lifting requires typed phrase `LIFT HALT MAINNET` (A8). |
| **`FLATTEN`** | Create `state/mainnet/book/FLATTEN` (Terminal 1-click) | Closes **all** open perp positions (reduce-only) and holds flat while file exists. | Book closes within 1 pass (5 min); if any leg above $10 dust remains, journals `flatten_incomplete` + `unclosed` critical alarm; `EXIT_BAND` escalates `0.5% -> 2% -> 5%` if `<50%` filled in 15 min; `flatten_keeps_stops` (E03) preserves resting exchange stops until flat; lifting requires `LIFT FLATTEN MAINNET`. |
| **`DEADMAN` (Internal + External)** | Stop `quiet-alert` (40 min) and stop `tick` (2h 15m) on testnet | (a) ntfy delayed dead-man (`DEADMAN_AFTER_MIN = 35m`, unguessable per-install ID V08) fires on phone; (b) external `APEX_HEARTBEAT_URL` (healthchecks.io: 1h period, 1h grace) fires via ntfy + backup SMS/email (D2/D6). | Both alerts received on owner phone and secondary operator device; recovery all-clear received upon service restart. |
| **Off-Machine Kill (D7)** | Host / Tailscale / App unreachable while armed | Human operator opens `https://app.hyperliquid.xyz -> API`, **revokes APEX API wallet FIRST** (blocks any surviving loop from re-opening), then manually closes all perp positions. | Rehearsed once on testnet by owner (and designated backup operator); documented in `docs/RUNBOOK.md`. |

### 3. Exchange-Side Protective Stops Verification (`apex/live/exch_stops.py`)

- Confirm `state/mainnet/config.json` sets `"exch_stops": true` (strict JSON boolean) and review `exch_stop_trail: true` (Audit E05 — prevents stops from chasing adverse slow grinds away from entry).
- Confirm each open leg places one reduce-only stop-market (`tpsl: "sl"`) trigger order at `exch_stop_pct = 0.20` (20% disaster backstop, or weight-bounded `LEG_LOSS = 0.005` if enabled) with machine-tagged ID `STOP_PREFIX_V2 + host_tag`.
- Confirm total open orders + protective stops stay far below Hyperliquid's `1,000` trigger-order account cap (~70 pilot legs -> ~70 stops).
- Confirm disarming or raising `cap_usd` does **not** silently drop stops while positions remain open (`flatten_keeps_stops`, E03/E04).

### 4. Backup & Restore Drill (`apex.recovery`)

Run the end-to-end offline checksummed bundle drill:

```bash
python -m apex.recovery create --out reports/prelaunch_drill_recovery.zip
python -m apex.recovery verify reports/prelaunch_drill_recovery.zip
python -m apex.recovery restore reports/prelaunch_drill_recovery.zip reports/prelaunch_restored_scratch
python -m apex.fund.ledger_verify reports/prelaunch_restored_scratch/state/ledger
```

- [ ] `verify` confirms every file SHA-256 matches `MANIFEST.json` with zero drift.
- [ ] Confirm archive contains **zero** secret or arming files (`ARMED`, `ARMED.host`, `server_key.json`, `run.ps1`, `*.key`, `.env*`).
- [ ] `ledger_verify` against the restored scratch folder returns `PASS`.
- [ ] Delete temporary scratch directory after logging results in `docs/CONTROL_ACCEPTANCE.md`.

### 5. Rate-Limit Headroom Verification

- Confirm Hyperliquid shared IP budget (`apex/ratelimit.py`): `1,200` weight/min published cap, APEX shared refill `1,000`/min with `300`/min reserved for trading (`info_weight` = 2 for `allMids`/`l2Book`/`clearinghouseState`, 20 for history/candles).
- Confirm `info_retry: true` (Audit E02) prevents a single transient 429/timeout from aborting a flatten pass.
- Confirm heavy research/test jobs (`controls.py`, `scripts/fund_tick.py --mode`) are blocked during the `HH:05–HH:30 UTC` trading/rebalance window (Audit Y05).

---

## T-24h — Infrastructure & Parity

**Objective:** Lock down Tokyo VPS primary topology, verify continuous market-data freshness, validate testnet-vs-shadow execution parity, and record Intafaced House MM simulator sign-off.

### 1. Tokyo VPS vs PC Primary/Standby Topology

| Dimension | Tokyo VPS (`ap-northeast-1`, Primary) | Owner PC (Standby / Research) |
|---|---|---|
| `APEX_HOST_ID` | `tokyo-1` (explicit, unique, never `apex-server`) | Local hostname (distinct from `tokyo-1`) |
| `APEX_TICK_MESSAGES` | `1` (**sole** forward ledger writer after handover, Audit Y03) | Unset / `0` (standby; never appends to production ledger) |
| `APEX_HEARTBEAT_URL` | Set to healthchecks.io dead-man URL (1h period / 1h grace) | Unset (avoid masking VPS outages) |
| Mainnet API Wallet Key | `/etc/apex/mainnet.env` (`0600 root:root`, mounted only into `mainnet` service) | **Removed / deregistered** (never present on PC once VPS is primary) |
| Time Sync | `chronyc tracking` against Amazon Time Sync (`< 0.5s` skew, C11/Y17) | Windows `w32tm /resync` hourly (monitoring only) |
| Unattended Reboots | Declared window `05:50 UTC` (`13:50 Bali`, after `:06` tick & `:25` mainnet pass) | N/A |

**Handover Execution Check (if migrating from PC to VPS):**
1. Run `deploy\pc_handover.bat` on PC -> writes `state\HANDED_OVER.json`, disables PC trading tasks, and waits until `state\fund\tick.lock` clears.
2. Transfer `state/ledger`, `state/hl_core_exec`, `state/fund` (excluding all `run.ps1`, `ARMED`, `token*`, `viewers.json`, `remote.json`, `*.key`) to VPS.
3. Verify `ledger_verify` "Newest line" SHA-256 hash on VPS **equals** PC's newest line hash before enabling `APEX_TICK_MESSAGES=1` (Audit F1).
4. Confirm 72h continuous clean VPS operation: `docker compose ps` all healthy (C5) and `state/fund/hl_tick.json` `total_s < 1,800s` on every hourly pass (C6).

### 2. Recorder Freshness & Disk Continuity

- Run `python -m apex.ops_audit --check` and confirm:
  - Closed-hour tape validation (`bbo`, `book`, `ctx`, `trades`) is `ok` with `malformed_rows == 0`.
  - `latest_write_age_s <= 300` seconds across all 4 tape kinds.
  - All 20 `LAB_COINS` plus volume leaders are actively recorded (`apex/hl_recorder.py`).
  - Free disk space `> 100 GB` (`df -h`) with compaction & pruning cron active (C12).
- Confirm `python -m apex.ops_go_live` Gate 9 (`recorder_and_data_freshness`) reports `PASS` (`mode="live_fresh"`, latest `data/hl` metadata age `<= 24h`).

### 3. Testnet vs Shadow Fill Parity

- Confirm 14-day testnet rehearsal at exact pilot settings (`stack_core`, `3x` carry, `2x` gross, `5%` coin cap, no hedge) completed cleanly (B9).
- Confirm `TARGETS_AT_CLOSE` timing parity: every new daily `as_of` reaches the runner within 1 hour of `00:00 UTC` (Audits Y06, S02).
- Confirm `apex.fund.ledger_recon` daily reconciliation shows zero unexplained position/equity drift and `owned.json` shows zero foreign fills or `save_owned` refusals.
- Confirm observed slippage and real-tape capacity (`pilot_capacity_crash_flatten` at `$5k`–`$250k`) remain inside the registered cost budget (`<= 6 bp` normal, `47 bp` crash-flatten at `$250k`).

### 4. Intafaced House MM SLA Dry-Run Sign-Off

- Run the deterministic offline Intafaced adapter & Avellaneda-Stoikov house MM suite (`python -m pytest -q tests/test_intafaced_adapter.py`):
  - [ ] Fixed-point `Decimal` tick/lot rounding preserves price/size grid invariants with zero crossing on post-only quotes.
  - [ ] Avellaneda-Stoikov inventory skew widens/skews symmetrically under inventory build-up and halts on toxicity/stale-book breach.
  - [ ] `IntafacedSentJournal` reconciles crash/disconnect/sequence-gap scenarios cleanly and halts immediately on foreign-prefix orders.
  - [ ] Adapter remains strictly locked to `order_path = "paper"` and `allow_live = False` (`apex/ops_go_live` Gate 6 `PASS`); zero live URLs or keys configured until Intafaced custody/exchange launch receives separate legal & technical approval.

---

## T-0h — Controlled Small-Cap Launch

**Objective:** Launch real capital inside the strict `$5,000` pilot envelope with live owner supervision across the first full trading pass (`HH:25 UTC`) and hard pre-committed abort rules.

### 1. Staged Capital Ramp & Pilot Risk Envelope

| Stage | Capital Cap | Minimum Duration | Hard Risk Envelope (Enforced in `apex/live/mainnet.py`) | Promotion Requirement to Next Stage |
|---|---|---|---|---|
| **Stage 0** | `$0` (Paper + Testnet) | 14 days rehearsal | `pilot_core` registered in hash-chained ledger + `fills.json` ON | Zero unsafe orders, all drills green, `ops_go_live` = `READY_FOR_OWNER_SIGNOFF` |
| **Stage 1 (Launch)** | **`$5,000`** (`HARD_CAP_USD`) | **4 weeks** | **`2.0x` gross** (`MAX_GROSS`), **`5%` coin cap** (`MAX_COIN`), **`3.0x` carry** (`MAINNET_CORE_CARRY_MULT`), **`4.0x` turnover**, **`80%` margin cap**, **`10%` DD / `3%` day stop**, no HYPE hedge, `builder: false` | 4 clean weeks, zero unexplained loss, zero foreign fills, slippage & funding within modelled bands, reviewed commit to raise `HARD_CAP_USD` |
| **Stage 2** | **`$25,000`** | **4 weeks** | Same `2.0x` gross / `5%` coin / `10%` DD / `3%` day stops (raising `HARD_CAP_USD` auto-disarms until re-armed) | 4 clean weeks + verified TCA + fresh dry-run at `$25k` |
| **Stage 3** | **`$100,000` -> `$205,000`** (G2) | Ongoing | Same hard account stops + capacity re-measured on 30+ days tape (costs `< 3.36 bp` verified to `$250k`) | Registered strategy evidence (`GO_LIVE_CHECKLIST.md` A2/A5) + legal entity sign-off (G6) + owner written approval |

### 2. Explicit Owner Sign-Off Gates (NEVER Auto-Armed)

All five sign-offs must be completed in order before arming:

1. **Automated Pre-Flight:** `python -m apex.ops_go_live --json` returns `verdict = "READY_FOR_OWNER_SIGNOFF"` (`0` blockers, `9/9` technical gates `PASS`, `readiness_score_pct = 95.0%`).
2. **Legal & Compliance Clearance:** Written counsel confirmation filed for entity jurisdiction, Hyperliquid terms of use, and tax treatment (`GO_LIVE_CHECKLIST.md` C2, G6, V11).
3. **Live Mainnet Readiness & Dry-Run Review:** On the Tokyo VPS, run:
   ```bash
   python -m apex.live.mainnet --check
   python -m apex.live.mainnet --dry-run
   ```
   Confirm every readiness line is green (including `"API wallet approved"`, `"No other machine's stops resting"`, `"Limits set"`, clock fresh) and review every projected leg/notional from `--dry-run`.
4. **Live Container Armed-Wait Check:** Start `sudo docker compose -f deploy/compose.yml --profile mainnet up -d mainnet` and confirm log reads `mainnet start is waiting: mainnet is not armed`.
5. **Explicit Owner Arming (`~HH:10 UTC`):** Owner logs into APEX Terminal over Tailscale HTTPS, reviews approved dynamic shares, and manually types **`ARM MAINNET $5000`**. Watch the first full pass at **`HH:25 UTC`** live:
   - Orders journaled match `--dry-run`.
   - `state/mainnet/sent_cloids.jsonl` records every cloid **before** exchange submission.
   - Protective stops (`exch_stops`) rest on Hyperliquid for every open position.
   - `state/mainnet/alive.json` refreshes every 5 minutes.

### 3. Immediate Rollback & Flatten Abort Triggers

Trigger **`HALT`** (stop all new openings) or **`FLATTEN`** (close everything & hold flat) **immediately** if ANY of the following occurs:

| Trigger | Threshold / Condition | Immediate Action |
|---|---|---|
| **Foreign Fill / Dual-Loop** | Any entry in `state/mainnet/foreign_fills.json` or unrecognized open order | **`HALT`** immediately -> audit API wallet list on `app.hyperliquid.xyz` -> verify single host running. |
| **Drawdown / Day Loss Trip** | Peak DD `>= 10%` or UTC day loss `>= 3%` | Auto-**`FLATTEN`** + sticky `risk.json` trip -> **never** clear `risk.json` until root cause is documented. |
| **Unacknowledged Kill / Dead Loop** | `alive.json` stale `> 10 min` while armed OR `HALT`/`FLATTEN` unacknowledged `> 10 min` OR `flatten_incomplete` | Execute **Off-Machine Emergency Procedure (D7)**: revoke API wallet on Hyperliquid FIRST, then close positions manually. |
| **Execution Slippage Blowout** | First-pass realized slippage `> 25 bp` median on top-10 coins or `> 60 bp` broad, or `> 15%` order rejections (`iocCancelRejected` / `perpMaxPositionRejected`) | **`HALT`** -> capture L2 tape & fill logs -> do not resume until execution autopsy completes. |
| **Clock / Ledger / ADL Red Alert** | Host clock skew `> 2.0s`, `ledger_verify` failure, or any position reaches `ADL` **`HIGH`** (`index >= 3.0`) | **`HALT`** (or manually trim concentrated winning leg on `ADL HIGH`) -> investigate immediately. |

---

## T+24h to T+7d — Post-Launch TCA & Surveillance

**Objective:** Measure live execution truth against paper shadow models every 24 hours, maintain an unbroken externally anchored audit trail, and govern any capital scale-up strictly by evidence.

### 1. Daily Live vs. Shadow TCA & Slippage Markout Audit (`08:00 Bali` / `00:00 UTC`)

- Compare every live fill (`state/mainnet/book/journal.jsonl` + Hyperliquid `userFills`) against `pilot_core` and `netted_pilot_twin` shadow marks:
  - Measure implementation shortfall (`fill_px` vs decision `mid_px` at `T+0`) and post-trade markouts at `T+1m`, `T+5m`, `T+1h`, and `T+24h`.
  - Break out total trading cost into: **taker/maker fee** (base `4.5 bp` / `1.5 bp`), **half-spread**, and **temporary/permanent market impact**.
  - Flag any coin where realized cost exceeds `2x` backtest assumptions (`> 12 bp` small coins / `> 4 bp` top-10).

### 2. Daily Funding, Transfer & ADL Reconciliation

- Run `python -m apex.fund.ledger_recon` and `python -m apex.funding_monitor` (Audit V10):
  - Reconcile cumulative Hyperliquid hourly funding payments against modelled hourly funding across all open legs; investigate any persistent shortfall `> 15%` of modelled carry.
  - Check `apex/adl.py` (`python -m apex.adl`): confirm zero positions in `HIGH` (`>= 3.0`) and monitor any leg entering `WATCH` (`>= 1.5`).
  - **Capital Movement Rule (`GROUND_TRUTH.md §4`):** Any deposit or withdrawal moves account equity without trading P&L; unless `TRANSFER_ADJUST` (E09) is explicitly enabled and verified, **manually reset `state/mainnet/book/risk.json` immediately after any withdrawal** so it is not misread as a `-3%` day loss.

### 3. Daily Hash-Chained Ledger & Off-Box Anchor Verification

Run daily on the Tokyo VPS:

```bash
python -m apex.fund.ledger_verify state/ledger --online
```

- [ ] Returns `PASS` with unbroken SHA-256 chain from genesis through newest `hour` and `fills` lines.
- [ ] DigiCert + Sectigo RFC 3161 timestamps and Bitcoin OpenTimestamps upgrades are current.
- [ ] Daily newest line hash is archived outside owner control (Audit Y10 / F3).
- [ ] `state/app/backup_status.json` shows `ok: true` within the last `26` hours to the write-only private evidence repo (F4), and weekly tape sync (`rclone check`) is clean (F6).

### 4. Weekly Promotion Checklist (T+7d Governance Review)

Every 7 days (recorded in `docs/CONTROL_ACCEPTANCE.md`), verify all 8 bars before advancing toward Stage 2 (`$25,000`):

- [ ] **Pre-Flight Gate:** `python -m apex.ops_go_live --json` returns `READY_FOR_OWNER_SIGNOFF` (`0` blockers).
- [ ] **Ledger Integrity:** `ledger_verify --online` = `PASS` (including `pilot_core` & live `fills` lines).
- [ ] **Account Reconciliation:** 7/7 daily `ledger_recon` checks clean; zero foreign fills; zero `flatten_incomplete`.
- [ ] **Protective Stops:** 100% open-position coverage verified on Hyperliquid (`exch_stops.json` matches open positions).
- [ ] **TCA Within Budget:** Realized fee + slippage within modelled cost envelope; no chronic adverse markout drift.
- [ ] **Funding Capture:** Realized hourly funding matches modelled carry within expected tolerance (`apex.funding_monitor`).
- [ ] **Infrastructure & Alerts:** 100% hourly pass completion (`hl_tick.json`), clock skew `< 0.5s`, `APEX_HEARTBEAT_URL` green, backup `ok: true`, API wallet expiry `> 14` days away.
- [ ] **Owner Written Decision:** Hold at `$5,000`, halt/remediate, or authorize reviewed commit for next staged ramp after minimum 4-week Stage 1 run.
