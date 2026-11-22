# APEX Unified CLI Mission Control & Executive Board Packet

Quick-reference operator guide for `python -m apex.cli_mission_control` — a single offline, strictly read-only command that aggregates APEX desk telemetry into a crisp operator dashboard, deterministic JSON snapshot, or printable Markdown Daily Executive Board Packet.

## Safety & Zero-Trust Guarantees

Every invocation of `apex.cli_mission_control` enforces four non-negotiable invariants:

1. **Strictly Read-Only:** Never writes to `state/`, `data/`, ledgers, configuration files, or logs.
2. **Strictly Offline:** Zero sockets, zero exchange HTTP calls, zero external network dependencies.
3. **Zero Secret Reads:** Explicitly refuses to open `.env*`, `state/app/token*`, `state/app/viewers.json`, `state/app/remote.json`, `state/app/alerts.json`, `state/*/run.ps1`, `*.key`, `*.pem`, or `server_key.json`. Any `0x` wallet addresses, 64-hex keys, PEM blocks, Bearer tokens, or credential patterns are scrubbed before output.
4. **Live Execution Untouched:** Never places, cancels, or modifies orders, never flips safety switches, and never raises `HARD_CAP_USD`. Explicit owner sign-off remains mandatory before arming real capital.

---

## 1-Command Daily Health Check & Board Packet

### Local PC (Windows PowerShell)

```powershell
# Full console Mission Control dashboard (all 5 domains)
python -m apex.cli_mission_control

# Generate a printable, scrubbed Daily Executive Board Packet (Markdown)
python -m apex.cli_mission_control --markdown

# Save today's board packet for owner review or LP archive (outside tracked source)
python -m apex.cli_mission_control --markdown | Out-File -Encoding utf8 "daily_board_packet.md"

# Deterministic JSON snapshot (NaN-free, sorted keys) for automation / dashboards
python -m apex.cli_mission_control --json
```

### Tokyo VPS (Linux / SSH)

```bash
# Full daily health check against the deployment checkout (strictly read-only)
python3 -m apex.cli_mission_control --root /opt/apex

# Generate daily Markdown board packet over SSH
python3 -m apex.cli_mission_control --root /opt/apex --markdown > /tmp/apex_board_packet_$(date -u +%Y%m%d).md

# Fast CI or cron JSON check
python3 -m apex.cli_mission_control --root /opt/apex --json
```

---

## CLI Options & Modes

```text
python -m apex.cli_mission_control [--root PATH]
                                   [--mode {all,preflight,security,venues,strategies,terminal}]
                                   [--json | --markdown]
```

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--root PATH` | `.` | Repository root directory to inspect (read-only). |
| `--mode MODE` | `all` | Select all 5 domains (`all`) or focus on one domain (`preflight`, `security`, `venues`, `strategies`, `terminal`). |
| `--json` | off | Emit deterministic, `allow_nan=False`, sorted-key JSON to stdout. Mutually exclusive with `--markdown`. |
| `--markdown` | off | Emit printable, address/secret-scrubbed Executive Board Packet in Markdown to stdout. |

### Focused Mode Examples

```bash
python -m apex.cli_mission_control --mode security
python -m apex.cli_mission_control --mode preflight --markdown
python -m apex.cli_mission_control --mode venues --json
python -m apex.cli_mission_control --mode strategies
python -m apex.cli_mission_control --mode terminal
```

---

## What Each Domain Checks

1. **`security` (`apex.security_audit.run_audit`)**
   - Static zero-trust scan across `apex/`, `scripts/`, and `deploy/` for hardcoded secrets, static/v2 external URLs, XSS sinks, unsafe Python calls, HTTP security headers, viewer isolation, and pure strategy module boundaries.
2. **`go_live` (`apex.ops_go_live.run_go_live_readiness` or `owner_preflight` fallback)**
   - Runs the 10-gate Go-Live Readiness Verifier when installed; otherwise summarizes forward ledger integrity (`state/ledger/ledger.jsonl`), pilot book registration, fills chaining (`fills-on`), 26-week A5 target date, live safety switch counts, and pilot risk envelope (`$5,000` hard cap, `2.0x` max gross, `5%` max coin, HALT/FLATTEN status).
3. **`venues` (`apex.desk.ccxt_universe`, `apex/venue_profiles.py`, `apex/desk/intafaced_adapter.py`)**
   - Offline CCXT universe discovery (110 venues across all 5 product verticals: `spot`, `perp`, `future`, `option`, `dex`), APEX venue profile inventory, and decoupled Intafaced Exchange `MultiVenueAdapter` / `IntafacedHouseMM` readiness.
4. **`strategies` (`apex/strategies/`, `apex/fund/strategy_stack_orchestrator.py`, `apex/trials.py`)**
   - Static AST inventory of installed strategy engines and runners, optional Central-Book Strategy Stack Orchestrator status (verifying zero `LIVE_AUTHORIZED` defaults), and firm-wide registered trial count (`REGISTRY_TRIALS`).
5. **`terminal` (`apex/app/static/v2/` & `apex/app/static/sw.js`)**
   - Verifies presence and non-empty file size of all 10 unified APEX Terminal assets: `index.html`, `app.js`, `chart.js`, `depth.js`, `pro_widgets.js`, `cockpit_viz.js`, `sim_studio.js`, `ticker_tape.js`, `wow_skin.css`, and `sw.js`.

---

## Desk Status & Exit Codes

| `desk_status` | Exit Code | Meaning |
| :---: | :---: | :--- |
| `GREEN` | `0` | All collected domains passed with zero blockers or missing components. Explicit owner sign-off is still required before arming live capital. |
| `AMBER` | `0` | Zero critical security failures or hard blockers; non-critical advisories or optional components remain pending (e.g., empty CI `state/` directory, pilot book registration pending, or optional terminal extensions not yet merged). |
| `RED` | `2` | Critical static security audit violation, blocked go-live gate, active `HALT`/`FLATTEN` kill flag, or missing core terminal/venue infrastructure. Investigate before any deployment. |

---

## Programmatic Python Usage

```python
from pathlib import Path
from apex.cli_mission_control import (
    build_mission_control_snapshot,
    render_board_packet_markdown,
)

snapshot = build_mission_control_snapshot(root=Path("."), mode="all")
packet_md = render_board_packet_markdown(snapshot)
```
