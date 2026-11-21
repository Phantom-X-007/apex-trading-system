# Sprint 3 Wiring Plan (Zero-Conflict Handoff After Nino's PR #2 & `t3/emergency-stop-fixes-v2` Merge)

All pure engines, tests, and zero-overlap hardening are already merged/open in **PR #4** (`lead/hardening-20261121`).
The items below touch files currently being modified by Nino's `t3/*` branches (`mainnet.py`, `stack_testnet.py`, `hl_core_exec.py`, `stack_exec.py`, `apex/app/server.py`, `apex/app/static/v2/app.js`), so they are staged cleanly to wire right after those PRs merge onto `feat/agent-desk`:

## 1. Execution & Risk Wiring (all live-affecting paths ship OFF behind owner env/flag switches)
- **`apex/live/mainnet.py`:**
  - **B4 / E12 (`kill_switch_exit_slippage`):** wire `apex.risk_guardrails.kill_switch_exit_slippage(elapsed_s, fill_ratio, enabled=...)` into mainnet FLATTEN/tripped close path behind `state/mainnet/EXIT_BAND_ESCALATE` (OFF by default).
  - **E09 (`adjust_risk_for_transfers`):** read `userNonFundingLedgerUpdates` once per pass and adjust `risk.json` peak/day_start via `apex.risk_guardrails.adjust_risk_for_transfers` so owner withdrawals never trigger false drawdown flattens.
  - **E17 + V03 + L3 (`foreign_fills_watermark`):** replace `_foreign_fills`'s fixed 6 h lookback and silent `return []` on error with `apex.risk_guardrails.foreign_fills_watermark`, persisting `last_clean_ms` in `state/mainnet/foreign_watermark.json` and failing closed (holding openings) on unreadable fills.
  - **OMS M2 & M7:** move margin check below `amount`/`price` rounding and add the order's own margin `add = amount * o.mid / lev / self._use_eq`; return `VENUE_SKIP` when rounded opening notional drops below `$10` (per `docs/pending/oms_fixes.md`).
- **`apex/live/stack_testnet.py`:**
  - **DST-1:** in `save_owned`, retry `check_owned` (3 × 2 s) when mismatches are strictly on coins this pass sent owned cloids for.
  - **OMS M2, M6, L2:** include order's own margin against `REAL_MARGIN_MAX`; prune `accounted_fill_ids` strictly older than `at_ms`; check `HALT` per order in `_geared_submit` / `_submit_batch`.
- **`apex/live/hl_core_exec.py`:**
  - **DST-4:** suffix cycle id (`-2`, `-3`) when a second intended pass in the same UTC hour encounters already-closed cloids in `owned.json`/`inflight`.
  - **DST-5:** append journal lines through `inflight.append_lines(..., sync=False)` (newline-guarded) and skip torn lines in `mainnet.testnet_health`.
  - **OMS M5, L1, L7:** allow due exits on turnover holds (`not d.approved and not paused`); allow FLATTEN without HYPE price; treat a tripped `.bak` as tripped in `_load`.
- **`apex/live/stack_exec.py`:**
  - **B5 (`leverage_scaled_funding_stop`):** wire `apex.risk_guardrails.leverage_scaled_funding_stop(carry_mult)` into funding stop check (behind switch).
  - **B6 (`enforce_carry_net_caps`) & B8 (`stepped_reentry_weights`):** wire directly into carry target assembly and post-flatten cold-start re-entry (behind switch).

## 2. Control Center & Phone PWA Wiring (after PR #2 merges)
- **`apex/app/server.py`:**
  - **Phone auth & PWA fixes:**
    - Accept `?t=<token>` on `/v2` and `/v2/` as well as `/` (currently `url.path == "/"` only, causing `https://<host>/v2/?t=<token>` to return `401 LOCKED`).
    - Set `SameSite=Lax` (instead of `SameSite=Strict`) on the `apex_cc` cookie so iOS Safari/Chrome keeps the session when opening a saved link from Telegram/Notes/QR while still blocking cross-site POSTs (all `/api/*` and POSTs also require `X-APEX-Token`).
    - Honor `/manifest.webmanifest?start=v2` to emit `"start_url": "/v2/?t=<tok>"` so Add-to-Home-Screen from v2 installs v2 directly with token recovery (matching `v2/index.html` already updated in PR #4).
    - Include `static/v2/*` and `static/sw.js` in `app_build()` so v2/SW updates flag `code_changed_since_start`.
  - Expose `GET /api/kill_status` returning `apex.app.kill_status.snapshot(D.ROOT)` (Audit **A9**).
  - Restrict `/static/` to an explicit asset suffix allow-list (`.js`, `.css`, `.html`, `.svg`, `.png`, `.ico`, `.woff2`, `.json` manifest only) so `DATA_MAP.md` / `PARITY.md` are never served unauthenticated (Audit **A11**).
- **`apex/app/static/v2/app.js`:**
  - Register `/sw.js` (`scope: "/"`) over HTTPS and listen for `apex-page-updated` reload messages (matching classic `app.js`, paired with `apex-shell-v7` `/v2/` caching already in PR #4).
  - Render `/api/kill_status` banner next to Stop Everything (showing executing loop heartbeat, HALT/FLATTEN acknowledgement status, red alarm past 10 min, and the 3-step API-wallet revocation runbook card).
  - Support typed-phrase confirmation when `APEX_A8_CONFIRM_LIFT=1` (`LIFT HALT MAINNET` / `LIFT FLATTEN MAINNET`).
- **`apex/app/data.py`:**
  - Align `runner_summary` testnet baseline with `desk.json` `testnet_baseline_shadow.equity` and label "account + simulated legs" (Audit **A6**).
