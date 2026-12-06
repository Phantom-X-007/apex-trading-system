---
name: apex-ui-verify
description: On-demand procedure for editing and verifying APEX Control Center UI (apex/app/static/v2/) with sandbox server, desktop/mobile rendering, RBAC checks, and cache-shell bump.
---

# APEX Control Center UI Verification Procedure

Load this skill for any change under `apex/app/static/` or `apex/app/version.py`. Read `docs/CONTROL_CENTER_MAP.md` first for workspace routes, API endpoints, and role rules.

## 1. Lane & Asset Discipline
- UI static edits (`apex/app/static/`, `apex/app/version.py`) are **Pure Lane A** — never mix edits to `apex/app/server.py` or `apex/app/controls.py` (Lane B) into the same PR.
- Whenever any file under `apex/app/static/` changes, bump **`VERSION` and `SHELL`** in lockstep in both:
  - `apex/app/version.py`
  - `apex/app/static/sw.js`
- Keep strict CSP `'self'`: zero external URLs/CDNs, zero inline event handlers, and `esc()` on every dynamic DOM string (never raw `innerHTML`/`outerHTML`/`insertAdjacentHTML` without an audited sink entry).
- Avoid growing `apex/app/static/v2/app.js`, `intel_workbench.js`, or `apex/app/data.py` monoliths — extract new panels into dedicated modules.

## 2. Static & Unit Gate (Run Locally)
1. `node --check apex/app/static/sw.js` and `node --check` on every `apex/app/static/v2/*.js`.
2. `python -B -m apex.security_audit --root .` → **7/7 PASS, 0 violations** (verifies XSS sinks, CSP, zero external URLs, `sw.js` non-caching of auth/API).
3. `python -B scripts/check_lane_guard.py --working-tree` → `PASS_LANE_A` (0 Lane B files).
4. Run targeted UI pytest suites:
   - `tests/test_app_v2.py`
   - `tests/test_phone_app.py`
   - `tests/test_wow_ui_polish.py`
   - Any panel-specific suite (`test_owner_preview_render_w63.py`, `test_w66_global_halt_ui.py`, etc.).

## 3. Rendered Sandbox Verification (Desktop + Mobile)
1. Start a local Control Center instance pointed at a temporary sandbox state directory (never mutate live `state/`), OR run `python -B scripts/verify_control_center.py` to exercise the HTTP control plane end to end.
2. Check health first (`GET /api/ping` and `GET /api/health` with `X-APEX-Token` header → HTTP `200`).
3. Verify affected workspace(s) in a real headless browser (Playwright or T3 preview when asked):
   - **Desktop** (e.g. `1440×900`) and **Mobile** (e.g. `390×844`): **0 px horizontal overflow**, **zero uncaught page/console errors**, and non-empty rendered content for every outcome path (loaded, empty, error).
   - **Role isolation:** confirm viewer links hide owner-only controls and receive HTTP `403` on `OWNER_ONLY` routes; confirm `?preview=investor` shows the preview banner while keeping `HALT`/`FLATTEN`/`mainnet.disarm` available.
4. Stop the temporary server and clean up the sandbox directory before finishing.

## 4. Keep the Feature Map Synced
- If you added/renamed a workspace, tab, route, or API endpoint, update `docs/CONTROL_CENTER_MAP.md` in the same PR (`tests/test_w68_skills_and_ui_map.py` checks route/workspace parity).
- Report exact verdicts (`verified` / `not verified` / `could not check`) and explicitly list any viewport or browser check that could not run.
