# APEX Control Center — Feature, Route & Verification Map

Canonical map of the Control Center UI (`apex/app/static/v2/`). Keep updated in the same PR whenever a workspace, tab, or API route changes (enforced by `tests/test_w68_skills_and_ui_map.py`).

- **Version & Service-Worker Shell (single source of truth):** `apex/app/version.py` (`VERSION`, `SHELL`), kept in lockstep with `apex/app/static/sw.js`.
- **Backend (Lane B — auth, RBAC, controls):** `apex/app/server.py`, `apex/app/controls.py`.
- **Data & UI (Lane A):** `apex/app/data.py`, `apex/app/apex2_data.py`, `apex/app/static/v2/index.html`, `apex/app/static/v2/*.js`, `apex/app/static/v2/*.css`. See also `apex/app/static/v2/DATA_MAP.md` and `PARITY.md`.

---

## 1. Top-Level Workspaces (`WORKSPACES` in `apex/app/static/v2/app.js`)

| Workspace | Owner Route | Viewer Route / Restriction | Sections & Key Tabs |
|---|---|---|---|
| **Home** | `#/home` | Same | `home`: Launch live (`launch`), Research lab (`overview`), Neural Command (`neural`), Cockpit (`cockpit`), All accounts (`accounts`) |
| **Neural** | `#/home/neural` | Same | Liquid-Glass Atelier Neural Command (Rust kernels, Stage 1 fleet, 7 live rails, data lake, F01–F08 frontiers) |
| **Trading** | `#/trade/positions` | Same | `trade` (Positions, Performance, Closed trades, Model books), `terminal` (`#/terminal` Pro terminal), `markets` (Moving, Venue arb, Memes, Options, Outcomes) |
| **Strategies** | `#/strategies/stacks` | Same | `strategies`: Alpha engines (`stacks`), Live signals (`predictions`), Full library (`arsenal`), Pipeline, Simulation studio, Runners, Forward tests, Paper scoring, Stat arb, Fund & crypto book, Research & registry, Copy trading |
| **Risk** | `#/risk/limits` | Same | `risk`: Limits and stops (`limits`), War room (`warroom`), Liquidation and rate desks (`desks`) |
| **Capital** | `#/treasury/venues` | `#/treasury/licensing` | `treasury`: Go live (`golive`), Venues & custody (`venues`), Investor room (`licensing`), Balances, Portfolio, Intafaced desk (`desk`) |
| **Admin** | `#/admin` | **Owner only** (`403` to viewers) | `admin`: Control plane (`control`), Licensees (`tenants`), User tracking (`telemetry`), Audit chain (`audit`) |
| **System** | `#/system/status` | `#/system/guide` (`proOnly`) | `system`: Status, Jobs, Phones & alerts, Logs (owner-only), Control log (owner-only), Docs (owner-only), Guide |

- **Editions:** `PRIME`, `INTAFACED`, `TERMINAL` (rendered via `edition_studio.js` into `#fos-edition-slot`).
- **Keyboard navigation (`index.html`):** `Ctrl+K` / `:` / `/` opens Command Bar (`#cmdk`); `?` opens page help; `Space` pauses live prices; `g` then `h p t m s r y x a` jumps across sections.

---

## 2. Core API Endpoints (`apex/app/server.py`)

### Health, Streaming & Control Plane
- `GET /api/ping`, `GET /api/health` — liveness & build/runtime health check (run first before any UI drive).
- `GET /api/stream` — Server-Sent Events (SSE) live push stream.
- `GET /api/controls` — side-effect-free control state snapshot (`job.last` log paths/PIDs redacted for non-owners).
- `POST /api/control` — owner mutations (`runner.halt`, `runner.flatten`, `mainnet.disarm`, `testnet.*`, `book.command`, `job.run`); danger actions require typed confirmation phrase validated server-side and logged to `state/app/audit.jsonl` without storing the phrase.
- `POST /api/controls/telegram-halt`, `GET /api/kill_status` — fleet `GLOBAL_HALT` & Telegram kill-switch status.
- `POST /api/shutdown` — stops the Control Center server only (never trading loops; local owner only).

### Read-Only Estate, Desk & Live Status Feeds
- **Overview & Portfolio:** `/api/overview`, `/api/apex2`, `/api/portfolio`, `/api/cockpit`, `/api/estate`, `/api/attention`, `/api/runners`, `/api/runner`, `/api/book`, `/api/mainnet`, `/api/mainnet/liquidity`, `/api/testnet`, `/api/testnet/live`, `/api/testnet/markets`.
- **Research, Strategies & Markets:** `/api/strategies`, `/api/arsenal`, `/api/research`, `/api/papers`, `/api/statarb`, `/api/predictions`, `/api/options`, `/api/sim-studio`, `/api/ideas`, `/api/shocks`, `/api/candles`, `/api/depth`, `/api/liquidity`, `/api/venues/connectivity`, `/api/war-room`, `/api/ddq`, `/api/guide`, `/api/builder/check`.
- **Live Stack Status Feeds (`/api/live/*`):** `/api/live/carry_runner`, `/api/live/fleet_reconcile`, `/api/live/kernels`, `/api/live/mt5_bridge`, `/api/live/relay_fanout`, `/api/live/stage5_7`, `/api/live/ws_health`.
- **Desk Feeds (`/api/desk/*`):** `/api/desk`, `/api/desk/o1_liquidation_shadow`, `/api/desk/o2_liq_map_engine`, `/api/desk/o3_oracle_lag`, `/api/desk/o4_alert`, `/api/desk/r1_rate_map`, `/api/desk/timings`.
- **Phones & Pods (Owner):** `/api/phone`, `/api/viewer/add`, `/api/pods/control`.

---

## 3. Roles, Investor Preview & Zero-Trust Traps

- **`OWNER_ONLY` routes (HTTP `403` to viewers and licensed seats):**
  `/api/log`, `/api/logs`, `/api/audit`, `/api/account/raw`, `/api/latency`, `/api/docs`, `/api/doc`, `/api/services`, `/api/admin/control-plane`, `/api/live/liquidation_shadow`.
- **Auth & Cookies:** Every API call requires the `X-APEX-Token` header from `<meta name="apex-token">` (plus strict same-site cookie). `?t=` tokens are stripped from the URL on load; manifest `start_url` never contains `?t=`.
- **Owner Investor Preview (`?preview=investor`):** Renders the owner page with `<meta name="apex-preview">`, preview banner + Exit button, and sends reads with `X-APEX-View-As: viewer`. Risk-reduction POSTs (`HALT`/`FLATTEN` `value: true`, `mainnet.disarm`) remain allowed; every other POST returns `403`.
- **Common traps that mislead agents:**
  1. `docs/CONTROL_CENTER.md` describes the legacy v1 app (`static/app.js`, paper-only) — do not treat it as current truth.
  2. `apex/app/static/sw.js` MUST never cache `/api/*` or auth responses, and its `SHELL` constant MUST match `apex/app/version.py`.
  3. `/api/live/{stage5_7,ws_health,relay_fanout}` legitimately return `UNKNOWN` until live wiring supplies a `status_path` — do not fake green.
  4. Intafaced desk isolation shows `ISOLATION NOT CHECKED` (amber) when planes are `NOT_CHECKED`, not `FAILED`.

---

## 4. Sandboxed Verification Recipe

1. **Control-plane end-to-end sandbox (never touches live `state/`):**
   ```powershell
   python -B scripts/verify_control_center.py
   ```
   Copies `state/` into `state/app/verify_sandbox` (excluding `run.ps1` keys), starts the real HTTP server on an ephemeral port, exercises every control + refusal phrase, verifies live modules (`apex.live.control`, `stack_testnet.gear`, `fast_watch.check`, `hl_core_exec.cycle`) observe the writes, and checks `audit.jsonl`.
2. **Static & UI regression checks:**
   - `node --check apex/app/static/sw.js` and `apex/app/static/v2/*.js`
   - `python -B -m apex.security_audit --root .` (`7/7 PASS`)
   - `python -B -m pytest -q -p no:cacheprovider tests/test_app_v2.py tests/test_phone_app.py tests/test_owner_preview_render_w63.py tests/test_w66_global_halt_ui.py`
3. **Browser rendering check (when UI layout/DOM changes):**
   Verify desktop (`1440×900`) and mobile (`390×844`) for `0px` horizontal overflow and zero uncaught console errors, then shut down the temporary sandbox server.
