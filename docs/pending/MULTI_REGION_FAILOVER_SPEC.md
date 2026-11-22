# APEX Multi-Region Split-Brain Prevention, Failover Coordinator & Zero-Downtime Canary Release Gate (`ops_failover_manager`)

> **Status:** Formal distributed-systems high-availability specification in `docs/pending/`. Implemented strictly offline in pure Python stdlib (`apex/ops_failover_manager.py`). **Zero live network calls, zero SSH, zero process kills, zero disk writes outside caller-supplied temp paths, zero automatic live-capital cutover (`mutated_live_state=False`).** Per `AGENTS.md`, `docs/GROUND_TRUTH.md` (§0, §4, §6), and `docs/GO_LIVE_READINESS_PLAYBOOK.md`, automated software NEVER arms live mainnet capital or migrates API keys without explicit human owner sign-off.

---

## 1. Purpose, Topology, and Governing Contracts

APEX's production deployment topology separates execution, hot standby, and operator oversight across three distinct hosts (`docs/GO_LIVE_READINESS_PLAYBOOK.md` §T-24h, `apex/hl_status.py:980-988`):

| Host ID | Region | Role | Normal Operating State | Ledger / Key Custody Contract |
|---|---|---|---|---|
| `tokyo-primary` | `ap-northeast-1` (Tokyo VPS) | `primary` | Active trading leader (`APEX_HOST_ID=tokyo-1`, `APEX_TICK_MESSAGES=1`) | Sole forward hash-chained ledger writer (Audit Y03) and sole host holding `/etc/apex/mainnet.env` (`H-01`, `0600 root:root`). |
| `singapore-standby` | `ap-southeast-1` (Singapore VPS) | `standby` | Warm standby (`APEX_TICK_MESSAGES=0`) | Read-only / non-appending ledger standby until verified hash parity (`ledger_verify`, Audit F1) and explicit owner cutover. |
| `pc-operator` | `local-pc` (Operator PC, Bali UTC+8) | `operator` | Monitoring, research, and emergency fallback (`APEX_TICK_MESSAGES=0`) | Never holds mainnet API wallet key while VPS is primary; never appends to production ledger while on standby (`apex/hl_status.py:980-988`). |

Three failure classes threaten multi-region live operations and are solved deterministically by `apex/ops_failover_manager.py`:

1. **Split-Brain Double Trading:** A network partition, GC/kernel stall, or clock jump causes two hosts to believe they are both the active leader, sending duplicate orders or forking `state/ledger/ledger.jsonl`.
2. **Silent Latency / Clock / Security Degradation:** The primary VPS loses venue connectivity, drifts beyond safe NTP clock skew, experiences packet loss, or fails security posture checks (`H-01`/`H-02`/`H-03`), requiring deterministic ranking of failover targets without flapping a healthy primary.
3. **Faulty Release Promotion:** A new container digest / code release introduces elevated error rates, p99 latency spikes, execution slippage blowout, reconciliation drift, or a security regression during rollout.

---

## 2. Mandatory Pre-Code Protocol (`docs/GROUND_TRUTH.md` §0.3)

### 2.1 State Transitions & Crash/Disconnect Invariants

All timestamps in this subsystem are integer epoch milliseconds UTC (`int`, `>= 0`). Clock domains are strictly separated (`GROUND_TRUTH.md` §0.2): lease-store evaluation time (`now_ms`), per-host measured clock skew against exchange/NTP (`clock_skew_ms`), and per-host heartbeat age (`heartbeat_age_ms`) are never conflated.

| Failure Scenario | On Disk (Caller Lease File, if Enabled) | On Exchange | Next Evaluation Pass Concludes |
|---|---|---|---|
| **Primary crashes mid-lease** | Last atomically committed `LeaseState` JSON (`tmp -> flush -> fsync -> os.replace`) with SHA-256 checksum remains intact on disk. | Open positions and resting exchange stops (`exch_stops`) remain unchanged; `SentJournal` preserves pre-send cloids. | Standby CANNOT acquire while `now_ms < expires_at_ms`. At `now_ms >= expires_at_ms`, standby acquires strictly higher `(fencing_token + 1, lease_epoch + 1)`. |
| **Primary partitions / pauses (GC/network stall) and later wakes up** | Lease store already advanced to `fencing_token = k + 1` owned by `singapore-standby`. | Standby owns live epoch `k + 1` (after human sign-off for funded cutover). | Stale primary calls `validate_fencing_token("tokyo-primary", k, now_ms)` -> receives `(False, "FENCING_TOKEN_STALE")` -> MUST immediately self-demote (`REFUSE_EXECUTION`) and send zero orders. |
| **Power cut during atomic lease persistence** | Either old complete JSON or new complete JSON survives via `os.replace`; any partial temp file is ignored. If target file is corrupt/truncated or fails SHA-256 checksum, loader raises `LeaseStoreCorruptError`. | Unchanged. | Fail-closed: corrupt lease file NEVER resets `fencing_token` to `0` (preventing token reuse and split-brain). |
| **Wall clock jumps backward on lease store host** | Existing `LeaseState` and `last_seen_now_ms` unchanged. | Unchanged. | `acquire_or_renew` returns `(False, state, "CLOCK_REGRESSION_REFUSED")`; `validate_fencing_token` returns `(False, "CLOCK_REGRESSION_DETECTED")`. An expired lease can never be revived by clock rollback. |
| **Voluntary handover (`pc_handover` / planned maintenance)** | `voluntary_step_down` atomically persists `status="STEPPED_DOWN"`, `leader_host_id=None`, retiring `fencing_token = k`. | No overlapping loop runs during handover. | Old primary's token `k` immediately returns `(False, "FENCING_TOKEN_STALE")`. Next host immediately acquires `fencing_token = k + 1` without waiting for old TTL. |
| **All candidate hosts fail health/security SLAs** | Lease store untouched; `evaluate_failover` writes nothing. | No live cutover attempted (`mutated_live_state=False`). | `evaluate_failover` returns `HALT_NO_HEALTHY_HOST` with `target_host_id=None`, `human_signoff_required=True`, and full per-host disqualifier diagnostics. |

### 2.2 Concurrency and Failure Modes

1. **In-Process Thread Safety:** `LeaderLeaseStore` serializes all state reads/mutations under a `threading.RLock`. When file-backed (`state_path` supplied), every mutation validates monotonic non-regression against the on-disk record before committing atomically.
2. **Non-Leader Eviction Blocked:** `voluntary_step_down(host_id, fencing_token)` verifies exact `(leader_host_id, fencing_token)` match. A standby or stale leader can NEVER forcibly revoke an active leader's lease.
3. **Corrupt / Non-Finite Telemetry Fail-Closed:** IEEE-754 `NaN`, `+Inf`, `-Inf`, negative RTT/loss/heartbeat, or boolean values passed as numbers NEVER pass any `<` / `<=` health or canary check. In `evaluate_failover`, corrupt metrics disqualify the host; in `evaluate_canary_release`, corrupt metrics trigger immediate `AUTO_ROLLBACK_REQUIRED`.
4. **Human Governance Boundary (`H-01` & Playbook Gate 10):** `FailoverDecision.mutated_live_state` and `CanaryEvaluation.mutated_live_state` are hard-coded `False` and enforced in `__post_init__`. Promoting a standby to funded live mainnet requires `require_human_for_live_cutover=True` (the default) and explicit operator execution of the sign-off steps (verifying old primary demotion/API wallet revocation, `ledger_verify` hash parity, and typed confirmation).

---

## 3. Protocol 1 — Zero-Split-Brain Monotonic Fencing-Token Lease Protocol

### 3.1 State Variables & Invariants

A lease state $L = (\text{leader}, \tau, e, t_{\text{acq}}, t_{\text{ren}}, t_{\text{exp}}, T, G, t_{\text{safe}}, s)$ consists of:

- $\text{leader} \in \text{HostID} \cup \{\text{None}\}$: unique active leader host identifier.
- $\tau \in \mathbb{Z}_{\ge 0}$ (`fencing_token`): strictly monotonic positive integer (`>= 1` once any lease has been granted; `0` only in initial `VACANT` state). **Never reused, never decremented.**
- $e \in \mathbb{Z}_{\ge 0}$ (`lease_epoch`): strictly monotonic leadership generation counter. Constant across consecutive same-leader renewals; increments by $+1$ on every fresh acquisition, takeover after expiry, or acquisition after step-down.
- $T > G \ge 0$ (`lease_ttl_ms`, default `30_000` ms; `clock_skew_guard_ms`, default `1_000` ms).
- $t_{\text{exp}} = t_{\text{ren}} + T$ (`expires_at_ms`): wall-clock UTC ms at which the lease expires.
- $t_{\text{safe}} = t_{\text{exp}} - G$ (`safe_until_ms`): latest UTC ms at which the holder is permitted to execute orders without first renewing.
- $s \in \{\texttt{VACANT}, \texttt{ACTIVE}, \texttt{STEPPED\_DOWN}, \texttt{EXPIRED}\}$.

### 3.2 State Machine

```mermaid
stateDiagram-v2
    [*] --> VACANT: init (token=0, epoch=0)
    VACANT --> ACTIVE: acquire_or_renew(A, t) [token=1, epoch=1]
    ACTIVE --> ACTIVE: acquire_or_renew(A, t < exp) [same token/epoch, renew exp]
    ACTIVE --> ACTIVE: acquire_or_renew(B, t >= exp) [token+=1, epoch+=1, takeover]
    ACTIVE --> STEPPED_DOWN: voluntary_step_down(A, token) [leader=None, token retired]
    STEPPED_DOWN --> ACTIVE: acquire_or_renew(B, t) [token+=1, epoch+=1]
```

### 3.3 Mutual Exclusion & Split-Brain Safety Proof

**Theorem (At-Most-One Executing Leader):** Let every host enforce `clock_skew_guard_ms` $G \ge 2 \cdot \Delta_{\max}$, where $\Delta_{\max}$ is the maximum absolute clock offset between any host and the lease store (with default $\Delta_{\max} = 250\text{ ms}$ and $G = 1\,000\text{ ms}$, providing a $2\times$ safety margin over the worst-case $500\text{ ms}$ pair skew). Then at no real-time instant $t^*$ can two distinct hosts $A \neq B$ simultaneously hold valid execution clearance.

**Proof:**
1. While $L.\text{status} = \texttt{ACTIVE}$ with holder $A$ and token $\tau_A$, `acquire_or_renew(B, t)` rejects $B$ for all store times $t < t_{\text{exp}}(A)$ (`LEASE_HELD_BY_ACTIVE_LEADER`).
2. Host $A$'s `validate_fencing_token(A, \tau_A, t)` returns `True` **only** when:
   - $\tau_A = L.\tau$ (strictly equal to store high-water token),
   - $L.\text{status} = \texttt{ACTIVE}$ and $L.\text{leader} = A$,
   - $t \ge L.t_{\text{ren}}$ (no clock regression), AND
   - $t < t_{\text{safe}}(A) = t_{\text{exp}}(A) - G$.
3. Therefore, Host $A$ ceases execution at real time $t^* \le t_{\text{exp}}(A) - G + \Delta_{\max}$, while Host $B$ cannot acquire token $\tau_B = \tau_A + 1$ until store time $t \ge t_{\text{exp}}(A)$ (real time $t^* \ge t_{\text{exp}}(A) - \Delta_{\max}$). Because $G \ge 2\Delta_{\max}$, we have:
   $$t_{\text{exp}}(A) - G + \Delta_{\max} \le t_{\text{exp}}(A) - \Delta_{\max}$$
   leaving a non-negative dead-band during which **neither** host executes.
4. Once Host $B$ acquires $\tau_B = \tau_A + 1 > \tau_A$ (or once Host $A$ voluntarily steps down), any delayed execution check by Host $A$ presents $\tau_A < \tau_B$ (or a retired token under `STEPPED_DOWN`) and immediately fails `validate_fencing_token` with `(False, "FENCING_TOKEN_STALE")` $\to$ `REFUSE_EXECUTION`. $\blacksquare$

### 3.4 Validation Reason Codes

| `valid` | `reason` | Gate Action | Meaning |
|---|---|---|---|
| `True` | `LEASE_VALID` | `ALLOW_EXECUTION` | Host matches active leader, fencing token matches current high-water token, and `now_ms < safe_until_ms`. |
| `False` | `FENCING_TOKEN_STALE` | `REFUSE_EXECUTION` | Token lags current store token (`token < store.fencing_token`), is `<= 0`, or was retired by `voluntary_step_down`. Host MUST immediately self-demote. |
| `False` | `FENCING_TOKEN_FUTURE` | `REFUSE_EXECUTION` | Token exceeds store high-water token (corrupt/forged token). |
| `False` | `NO_ACTIVE_LEASE` | `REFUSE_EXECUTION` | Lease store is `VACANT` or has no active holder. |
| `False` | `FENCING_TOKEN_HOST_MISMATCH` | `REFUSE_EXECUTION` | Token matches active token, but `host_id` does not match `leader_host_id`. |
| `False` | `LEASE_EXPIRED` | `REFUSE_EXECUTION` | `now_ms >= expires_at_ms`; leader MUST self-demote and re-acquire a fresh epoch/token before executing. |
| `False` | `CLOCK_SKEW_GUARD_EXCEEDED` | `REFUSE_EXECUTION` | `safe_until_ms <= now_ms < expires_at_ms`; leader is inside the skew safety dead-band and MUST renew before sending orders. |
| `False` | `CLOCK_REGRESSION_DETECTED` | `REFUSE_EXECUTION` | `now_ms < renewed_at_ms` (backward clock jump). |
| `False` | `INVALID_VALIDATION_INPUT` | `REFUSE_EXECUTION` | Empty `host_id`, boolean/non-integer `fencing_token`, or negative/non-integer `now_ms`. |

---

## 4. Protocol 2 — Multi-Region Venue Latency & Health Scoring Matrix

### 4.1 Canonical Venues & Weighted RTT

Candidate hosts (`tokyo-primary`, `singapore-standby`, `pc-operator`) report per-venue round-trip times `venue_rtt_ms` across APEX's 6 monitored venues:

| Venue | Weight $w_v$ | Rationale |
|---|---:|---|
| `hyperliquid` | `0.40` | Active mainnet pilot execution venue (highest operational weight). |
| `binance` | `0.15` | Primary liquidity reference & staged USD-M perp venue. |
| `bybit` | `0.12` | Staged multi-venue perp liquidity & funding benchmark. |
| `okx` | `0.12` | Staged multi-venue perp liquidity & funding benchmark. |
| `deribit` | `0.11` | Options / volatility & perp reference venue. |
| `intafaced` | `0.10` | Decoupled Intafaced house-MM / treasury plane. |

For any host reporting a non-empty venue map $V$ (with any non-canonical venue assigned fallback weight `0.05`):
$$\text{weighted\_rtt\_ms}(h) = \frac{\sum_{v \in V} w_v \cdot \text{rtt}_v(h)}{\sum_{v \in V} w_v}$$

### 4.2 Hard Fail-Closed Disqualification Rules

A host $h$ is **disqualified** (ineligible for leadership) if ANY of the following holds:

1. `reachable is False` -> `HOST_UNREACHABLE`
2. `process_healthy is False` -> `PROCESS_UNHEALTHY`
3. `kill_switch_active is True` -> `KILL_SWITCH_ACTIVE`
4. `security_posture_ok is False` -> `SECURITY_POSTURE_FAILED`
5. `heartbeat_age_ms` is non-finite, `< 0`, or `> max_heartbeat_age_ms` (default `15_000.0` ms) -> `HEARTBEAT_STALE` / `CORRUPT_HEARTBEAT`
6. `clock_skew_ms` is non-finite or `abs(clock_skew_ms) > max_clock_skew_ms` (default `250.0` ms) -> `CLOCK_SKEW_EXCEEDED` / `CORRUPT_CLOCK_SKEW`
7. `packet_loss_pct` is non-finite, `< 0`, `> 100`, or `> max_packet_loss_pct` (default `1.0` %) -> `PACKET_LOSS_EXCEEDED` / `CORRUPT_PACKET_LOSS`
8. `venue_rtt_ms` is empty or any reported RTT is non-finite or `< 0` -> `VENUE_RTT_MISSING` / `CORRUPT_VENUE_RTT`
9. `"hyperliquid" in venue_rtt_ms` and `venue_rtt_ms["hyperliquid"] > max_rtt_ms` (default `150.0` ms) -> `HYPERLIQUID_RTT_EXCEEDED`
10. `weighted_rtt_ms > max_rtt_ms` (default `150.0` ms) -> `WEIGHTED_RTT_EXCEEDED`

### 4.3 Deterministic Composite Health Score ($0 \dots 100$)

For every eligible host $h$:

$$S_{\text{rtt}}(h) = 100 \cdot \max\!\left(0,\; 1 - \frac{\text{weighted\_rtt\_ms}(h)}{\text{max\_rtt\_ms}}\right)$$
$$S_{\text{loss}}(h) = 100 \cdot \max\!\left(0,\; 1 - \frac{\text{packet\_loss\_pct}(h)}{\text{max\_packet\_loss\_pct}}\right)$$
$$S_{\text{clock}}(h) = 100 \cdot \max\!\left(0,\; 1 - \frac{|\text{clock\_skew\_ms}(h)|}{\text{max\_clock\_skew\_ms}}\right)$$
$$S_{\text{ops}}(h) = 100 \cdot \left(0.50 \cdot \max\!\left(0,\; 1 - \frac{\text{heartbeat\_age\_ms}(h)}{\text{max\_heartbeat\_age\_ms}}\right) + 0.30 \cdot \mathbb{I}[\text{ledger\_hash\_synced}] + 0.20 \cdot \mathbb{I}[\text{role} \neq \texttt{operator}]\right)$$

$$\text{Score}(h) = \operatorname{round}\!\left(0.50\, S_{\text{rtt}}(h) + 0.20\, S_{\text{loss}}(h) + 0.20\, S_{\text{clock}}(h) + 0.10\, S_{\text{ops}}(h),\; 4\right)$$

Eligible hosts are ranked strictly by `(-Score(h), weighted_rtt_ms(h), abs(clock_skew_ms(h)), host_id)`.

### 4.4 Deterministic Arbiter Decisions (`evaluate_failover`)

| Decision | Condition | `target_host_id` | Human Sign-Off Guard |
|---|---|---|---|
| `KEEP_PRIMARY` | Active leader is eligible and holds a safe active lease (anti-flap hysteresis), OR the top-ranked eligible host is already the current/designated primary host. | Current / primary `host_id` | `False` (no cutover to standby). |
| `FAILOVER_TO_STANDBY` | Current leader is disqualified, absent, or has no active safe lease while a different highest-ranked healthy host exists. | Highest-ranked eligible standby `host_id` | `require_human_for_live_cutover` (default `True` -> `live_cutover_blocked_pending_signoff=True` with ordered sign-off runbook). |
| `HALT_NO_HEALTHY_HOST` | Zero eligible healthy hosts remain. | `None` | Always `True` (`live_cutover_blocked_pending_signoff=True`). |

---

## 5. Protocol 3 — Zero-Downtime Canary Release & Auto-Rollback Gate

`evaluate_canary_release(baseline_metrics, canary_metrics, security_audit_passed=True)` compares a candidate deployment digest against production baseline metrics across five axes.

### 5.1 Precedence Rule

$$\text{decision} = \begin{cases} \texttt{AUTO\_ROLLBACK\_REQUIRED} & \text{if } |\text{rollback\_reasons}| > 0 \\ \texttt{HOLD\_OBSERVE} & \text{else if } |\text{hold\_reasons}| > 0 \\ \texttt{PROMOTE\_CANARY} & \text{otherwise} \end{cases}$$

**Rollback always dominates `HOLD_OBSERVE`:** a failing security audit, corrupt metric, error spike, latency spike, slippage blowout, or reconciliation drift immediately forces `AUTO_ROLLBACK_REQUIRED` even inside an early observation window.

### 5.2 Default Canary Thresholds (`DEFAULT_CANARY_THRESHOLDS`)

| Axis | Metric Key(s) & Units | `HOLD_OBSERVE` Trigger | `AUTO_ROLLBACK_REQUIRED` Trigger |
|---|---|---|---|
| **Security Audit** | `security_audit_passed` (bool) | — | `False` (argument OR inside `canary_metrics`) |
| **Observation Maturity** | `sample_count` (count, optional), `observation_minutes` (min, optional) | Present and `sample_count < 50` or `observation_minutes < 30.0` | Corrupt / negative / non-finite value |
| **Error Rate** | `error_rate` (ratio `0..1`, required) | `canary >= 0.005` or `delta >= +0.003` | `canary >= 0.02`, or `delta >= +0.01`, or (`baseline > 0` and `canary >= 2.5 * baseline` and `canary >= 0.005`), or corrupt |
| **p99 Latency** | `p99_latency_ms` (ms, required) | `canary >= 175.0` or `delta >= +35.0` or `ratio >= 1.35x` | `canary >= 250.0` or `delta >= +75.0` or `ratio >= 1.75x`, or corrupt |
| **Execution Slippage** | `slippage_bps` (bp, required) | `canary >= 10.0` or `delta >= +2.5` bp | `canary >= 15.0` or `delta >= +5.0` bp, or corrupt |
| **Reconciliation Drift** | `reconciliation_drift_usd` (USD), `reconciliation_drift_bps` (bp), `foreign_fills_detected` (int) | `abs(usd) >= 5.0` or `abs(bps) >= 5.0` | `abs(usd) >= 25.0`, `delta_usd >= 15.0`, `abs(bps) >= 25.0`, `delta_bps >= 15.0`, `foreign_fills_detected >= 1`, or corrupt |
| **Missing Core Telemetry** | `error_rate`, `p99_latency_ms`, `slippage_bps` | Any required metric missing from `canary_metrics` | — |

---

## 6. Verification Plan (`tests/test_ops_failover_manager.py`)

Offline deterministic pytest coverage verifies:
1. **Mutual Exclusion:** Host B cannot acquire while Host A's lease is active.
2. **TTL Expiry & Fencing Demotion:** After `ttl_ms`, Host B acquires strictly higher `fencing_token` and `lease_epoch`, while Host A's stale token immediately fails `validate_fencing_token` with `FENCING_TOKEN_STALE`.
3. **Clock-Skew Guard Dead-Band & Clock Regression:** Validation fails closed inside `[safe_until_ms, expires_at_ms)` (`CLOCK_SKEW_GUARD_EXCEEDED`) and on backward clock steps.
4. **Voluntary Handoff & Atomic File Persistence:** `voluntary_step_down` retires the old token immediately, rejects non-leader eviction, increments `fencing_token` monotonically across handoffs, persists atomically to caller-supplied `tmp_path`, and fails closed on corrupt/tampered lease files.
5. **Multi-Region Failover Matrix:** `KEEP_PRIMARY` on healthy primary (no flapping), `FAILOVER_TO_STANDBY` picking lowest-latency healthy standby when primary fails or breaches clock skew / RTT / security posture, human-signoff guard enforcement for live cutover, and `HALT_NO_HEALTHY_HOST` when all hosts fail.
6. **Canary Gate:** `PROMOTE_CANARY` on clean canary, `HOLD_OBSERVE` on immature window or mild drift, `AUTO_ROLLBACK_REQUIRED` on security failure, slippage blowout, error spike, latency spike, reconciliation drift, foreign fill, or NaN/Inf telemetry.
7. **Strict JSON Safety & AST Zero-Socket Audit:** `json.dumps(..., allow_nan=False)` across every output and AST verification confirming pure Python stdlib imports with zero network/socket/subprocess/eval modules.
