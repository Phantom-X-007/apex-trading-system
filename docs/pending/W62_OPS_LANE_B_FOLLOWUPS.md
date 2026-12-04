# W62 ops: Lane B / protected follow-ups that need the owner

Status: **proposals only**. Written 2026-12-04 by the W62 ops agent (Pure Lane A PRs: forward evidence, soak + clock, meme kill
rule). None of these files were edited: each is Lane B (`scripts/check_lane_guard.py`) or protected (AGENTS.md). Each item names
the exact file and line as read on `feat/agent-desk` at `aedfc8cc`, what to change, why, and the test that should ship with it.
A Lane B PR needs the `lane-b` label, green Fast Gate, < 300 LOC, at most one focused external review, and owner sign-off.

Where a figure comes from the independent W62 audits and was not re-measured here, it says so.

---

## 1. Risk-trip flatten: start the exit band at the 2 % step (or depth-aware), keep the 5 % ceiling

- **Where:** `apex/live/oms_switches.py:37-40` (`EXIT_BAND = True`, `EXIT_BAND_STEPS = ("0.005", "0.02", "0.05")`,
  `EXIT_BAND_WINDOW_S = 900`, `EXIT_BAND_FILL = 0.5`); consumed by `apex/live/stack_exec.py:1448` (`exit_band`) and
  `stack_exec.py:1501-1523` (`flatten_now`). Protected file plus Lane B.
- **Today:** a drawdown or day-loss flatten's reduce-only closes start at 0.5 % and move to 2 % only after a 15-minute window in
  which less than half the open gross was closed. On a thin book a risk trip therefore spends up to 15 minutes at a band that
  the testnet record shows does not fill (`stack_testnet.py:122-131`), while the loss that tripped it keeps running.
- **Proposal (pick one):**
  - (a) `EXIT_BAND_STEPS = ("0.02", "0.05")`: a flatten starts at 2 %; the 5 % ceiling stays; the window and fill share stay.
  - (b) Depth-aware first step: per coin, the band that the last recorded L2 depth (`data/hl/tape/book`, `hl_recorder.walk_cost_bp`)
    says fills the whole close, floored at 0.5 % and capped at 5 %; the window escalation stays above it.
  - Both: only reduce-only closes of a flatten; openings and other reductions keep `MAX_SLIPPAGE`.
- **Tests:** fake-exchange flatten with a book that only fills at 1.5 %: the close goes on the first pass, not after 15 minutes;
  the band never exceeds 5 %; an opening order keeps `MAX_SLIPPAGE`; a crash mid-flatten resumes at the stored step (never back).

## 2. Testnet whole-close escalation: on by default

- **Where:** `apex/live/stack_testnet.py:122-139` (`EXIT_SWITCH = Path("state/testnet/EXIT_ESCALATE")`, `STUCK_AFTER_H = 2`,
  `STUCK_STEPS = (0.03, 0.04, 0.05)`) and `stack_testnet.py:229-231` (`exit_on()` reads only the file). Lane B.
- **Today:** stuck whole closes (MORPHO, AERO, XPL, WLFI on 2026-11-18, paying 500-1,300 %/yr of testnet funding) only escalate
  if the owner creates the file. Absent by default, so a known-stuck reduction stays stuck.
- **Proposal:** `exit_on()` returns True unless `state/testnet/EXIT_ESCALATE_OFF` exists (inverted default). Same steps, same
  `STUCK_AFTER_H`, still only orders that take the whole position off. Testnet only; mainnet unaffected.
- **Tests:** without either file, a coin stuck for `STUCK_AFTER_H` hours is sent at 3 %, then 4 %, then 5 %; with `_OFF` nothing widens;
  a trim or an opening order keeps `OPEN_SLIP_MAX`.

## 3. Mainnet day-loss latch: clear at the next UTC day with a phone veto, re-enter at half size

- **Where:** `apex/live/mainnet.py:93` (`DEFAULTS max_day 0.03`), `mainnet.py:316-358` (`risk_tripped`, fail-closed read,
  `BAK_TRIP_STICKY`); docs/GROUND_TRUTH.md section 4 ("a tripped limit ... stays tripped until cleared by hand"). Lane B; changes a
  documented risk rule, so GROUND_TRUTH section 4 changes with it (main agent).
- **Today:** a 3 % day loss flattens and holds flat until the owner resets `risk.json`, so one bad day can idle the pilot for days.
- **Proposal:** a **day-loss** trip only (never the 10 % drawdown trip, never `RISK_UNREADABLE`) clears at 00:00 UTC of the next day if:
  the phone alert of the trip was delivered (`state/hl_alerts.json` `last_delivery.delivered`), no veto file
  `state/mainnet/book/KEEP_FLAT` exists, and drawdown is under `max_dd`. The first day back trades at half size
  (`scale = 0.5`, recorded in `risk.json` as `reentry_half_until`). A veto is one tap in the app (`controls.py`, Lane B too).
- **Tests:** day trip at 15:00, no veto: flat until 00:00, half size that day, full the next; veto present: stays flat; drawdown trip:
  never auto-clears; unreadable `risk.json`: stays tripped; a crash at 23:59 / 00:01 decides the same.

## 4. Weekend-fade size ramp: allow step 1 -> 2 on fewer weekends with a stress bound

- **Where:** `apex/live/stack_exec.py:72-88` (`FADE_RAMP_STEPS = (0.07, 0.25, 0.50, 1.00)`, `FADE_RAMP_DEFAULT_STEP = 1`,
  `FADE_RAMP_STEP2_MIN_WEEKENDS, FADE_RAMP_STEP3_MIN_WEEKENDS = 6, 12`). Lane B; owner decision of 2026-11-28.
- **Today:** the ramp started 2026-11-29; step 2 needs 6 traded forward weekends, so mid-January at the earliest, and in net-capped
  runners the full step needs a revised `NET_XYZ_CAP` (comment at `stack_exec.py:79-81`).
- **Proposal:** keep the 6/12 weekend counts (forward evidence) but let step 2 start at 4 weekends when every one of them was
  positive and the stress bound (`FADE_STRESS_MOVE 0.15`, `FADE_STRESS_LOSS 0.04`) holds at the step-2 size. Owner decides; no
  change to `NET_XYZ_CAP` here.
- **Tests:** the ramp state machine on synthetic weekend records: 4 positive -> step 2; 3 positive + 1 negative -> stays; a weekend
  below -2 % after promotion -> back one step.

## 5. The 5 % per-coin cap clips most carry legs on the mainnet pilot

- **Where:** `apex/live/mainnet.py:161` (`MAX_GROSS, MAX_COIN, MAX_TURNOVER = 2.0, 0.05, 4.0`); the audit helper
  `mainnet.py:1285` (`pilot_cap_clipping_audit`). Lane B; the 5 % is an owner decision of 2026-11-20 (GROUND_TRUTH section 4).
- **Finding (W62 audit, not re-measured here):** at the carry multiplier the pilot follows, 27 of 32 carry legs hit the 5 % coin cap,
  so the shipped book is not the scored one.
- **Proposal:** a separate per-coin cap for carry legs that are delta-hedged in the same coin (`MAX_COIN_CARRY`, e.g. 0.10), with
  the 5 % kept for every directional leg and gross 2.0x unchanged. Alternatively keep 5 % and scale the carry multiplier so the
  clipping audit shows fewer than 10 % of legs clipped. Owner chooses the number.
- **Tests:** `pilot_cap_clipping_audit` on the current targets before/after; a directional leg still clips at 5 %; gross still 2.0x.

## 6. E2: owner opening a viewer link is redirected to the preview instead of being shown it in place

- **Where:** `apex/app/server.py:1109-1125` (`_get`, first visit with `?t=`: a team link opened in the owner's browser keeps the
  owner session and redirects to `/` or `/v2/`) plus the static preview banner. Lane B (`server.py`).
- **Proposal:** redirect to `?view_as=investor` (already honoured by `_role` at `server.py:1105`) so the owner sees the exact
  read-only view the link gives, with a banner "you are viewing a team link; your owner session is unchanged". No change to which
  session wins (red-team finding #6 stands).
- **Tests:** owner cookie + viewer `?t=`: 302 to the investor preview, owner cookie unchanged, audit line written; viewer alone: unchanged.

## 7. E3: widen the security audit's XSS and unsafe-call scope

- **Where:** `apex/security_audit.py:534` (`check_static_v2_xss` scans `apex/app/static/v2/` only) and `security_audit.py:632`
  (`check_unsafe_python_calls` scans `apex/app` and `apex/desk` only). Lane B.
- **Proposal:** XSS check over all of `apex/app/static/` (classic pages too); unsafe-call check over `apex/` minus research-only
  folders that never serve a request, plus `scripts/`. Land the existing findings as an allow-list with reasons first, so the
  widening keeps 7/7 PASS and new code is held to the rule.
- **Tests:** a planted `innerHTML = x` in `static/classic.js` and an `eval(` in `apex/fund/x.py` each produce one finding; the
  allow-list entries need a reason string.

## 8. E7 / E8: controls reachable by GET, and the owner token in the URL

- **Where:** `apex/app/server.py:1113-1116` (the token arrives as `?t=` on first visit and is moved to a cookie); `apex/app/controls.py`
  catalogue (`server.py:745` serves it on GET). Lane B.
- **Proposal:** E8: after the first-visit exchange, answer with a redirect that drops `t` from the URL (already the case for `/`,
  `/v2/`: extend to every path that accepts `t`) and send `Referrer-Policy: no-referrer` on that response; accept the token from
  the `Authorization` header for API clients. E7: audit every GET route for writes; any that changes operator files moves to POST
  (the W62 audit named GET side effects; the exact routes were not re-located in this pass, so the Lane B PR starts with that list).
- **Tests:** a GET with `?t=` to any path returns a redirect without `t`; a control action on GET returns 405; `HALT`/`FLATTEN`
  stay POST and are never blocked.

## 9. D3: give the fleet supervisor a `--state-root` (needed for soaks that cannot carry state into go-live)

- **Where:** `deploy/fleet_supervisor.mjs:3102-3116` (`buildConfig`: `stateRoot: deps.stateRoot`, a test-only hook; no CLI flag
  or env), `:1116` (`resolveConfig` default `<root>/state/paper`), `:1043-1045` (fixed state dirs of the mev_bot family). Lane B
  (`deploy/fleet_supervisor.mjs`) and, for the mev_bot family, the sealed kit (`mev_bot/`, consent rule).
- **Why:** the Lane A soak (`apex/stage1_dry_run_soak.py`, W62 D3) now refuses to soak against a checkout's real `state/paper`
  unless it holds a `SOAK_ROOT` marker, so a breaker or HALT latched during a 24 h soak cannot carry into go-live. It passes
  `--state-root` to the supervisor as soon as the supervisor's source contains that flag (`supervisor_supports_state_root`).
- **Proposal:** add `--state-root DIR` / `APEX_FLEET_STATE_ROOT` to `parseArgs`/`buildConfig`, refusing a root inside another
  host's leased root; keep the default. The mev_bot family keeps refusing a non-default root (sealed code); their soak stays on a
  dedicated `SOAK_ROOT` checkout, which the runbook now says.
- **Tests:** `--dry-run-plan --state-root X` reports X in every bot's state dir; status, lease and `GLOBAL_HALT` live under X; a
  mev_bot sleeve with X refuses with the existing ConfigError.

## 10. Clock: optional automatic HALT on sustained drift (owner decision; not built)

- **Where:** `deploy/stage1_7_vps_bootstrap.sh` now installs `apex-clock-drift.timer` (Lane A, W62): a 5-minute check that
  alarms at 5 ms and marks itself failed at 50 ms. It stops nothing.
- **Proposal (owner's call):** if the drift check is at or above 50 ms on three runs in a row, create `state/paper/GLOBAL_HALT`
  (risk-reducing only: no new orders; HALT/FLATTEN of positions still go). That is a new automatic risk action on the live fleet,
  so it is not built without the owner's go; the file it writes is the supervisor's (Lane B semantics).

## Done in Lane A instead (no owner step)

- **Fleet host-lease README text:** `deploy/README.md` now explains `fleet_owner.json`, `APEX_FLEET_HOST_ID` and the hand-over
  (W62 PR B). The unit file comments (`deploy/systemd/apex-mev-fleet.service:17-20`) already said it.
