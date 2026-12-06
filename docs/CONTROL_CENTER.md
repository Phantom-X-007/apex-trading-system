# APEX Control Center (Legacy v1 Overview — Superseded)

> **Superseded (2026-12-06):** For the current Control Center (`apex/app/static/v2/`, version in `apex/app/version.py`, 8 workspaces, 3 editions, `/api/live/*`, `/api/desk/*`, owner investor preview, and `OWNER_ONLY` RBAC), read **[`docs/CONTROL_CENTER_MAP.md`](CONTROL_CENTER_MAP.md)** and `apex/app/static/v2/DATA_MAP.md`. Kept below for legacy v1 history only.

One local app to see and steer the whole system. Double-click **`APEX Control Center.bat`** in the repository root. It starts
quietly in the background and opens `http://127.0.0.1:8765` in the browser; double-clicking again only reopens the page.
"Stop app" in the side bar stops the app (never the runners). Services → "Add desktop shortcut" puts a shortcut on the desktop.

Code: `apex/app/` (`server.py`, `data.py`, `controls.py`, `static/`). Standard library plus what APEX already uses; no new
dependency. Tests: `python -m pytest -q tests/test_app.py` (temporary folders only).

## The money

Nothing in APEX is real money. The Fund and the Crypto book are paper accounts that started with $100,000 of simulated
money; each stack runner is a paper account that started with $10,000. Paper fills happen in software at real Hyperliquid
prices with real funding. The testnet account trades on Hyperliquid's practice exchange with about $1,000 of demo funds.
The app's "How to read this" page explains every account, number and control in plain words.

## What it shows

| Page | Source on disk |
|---|---|
| Overview | `hl_status.check()` in the background every 90 s, every runner, both hourly books, the testnet account, loops, tape, ticks |
| Runners / one runner | `state/hl_core_exec/<runner>/`: journal (equity curve, cycles), `paper_venue.json` + `paper_spot.json` (positions, the spot HYPE hedge), `last_run`, `last_fast`, `risk`, `tickets.log`, funding stops, fade legs |
| Testnet | `state/testnet/` (runner, gear, flags, logs), the active copy's `testnet_status`, `gap.json`, `owned.json`, shadow venue, fills and skipped orders, handovers, the latest profitability report. "Read the account from the exchange" reads Hyperliquid testnet's public clearinghouse (no key) |
| Fund & crypto book | `state/fund` and `state/crypto_book`: equity, positions, decisions, control state, command results |
| Stat arb | `state/fund/statarb_shadow/summary.json` and its daily records: the four stat-arb books (HL_EDGE sections 72 and 74), their backtests, what each holds, and every spread's z-score now |
| Paper scoring | `state/fund/hl_shadow` summaries and daily parquet curves; estate shadow rules. Annualised figures under four weeks are not shown |
| Forward tests | every non-runner block of `hl_status.check()` |
| Research & registry | `apex.registry`, cluster verdicts in `docs/ESTATE_LEDGER.md`, the forward ledger, the latest online ledger check |
| Strategies | every strategy and arbitrage, stack by stack (stack_best on the testnet account first), each with what it does, how far it has been tested (fully tested and passed, first read promising, tested weak, not tested alone, failed) and its forward record; then the books scored on paper in no stack, then the retired ones. Built from `data.CATALOG` and `data.STACKS`, joined to the scorers' own files |
| Services | the last fund tick step by step in plain words (raw log folded underneath), session-loop locks (`apex.singleton.held`) and PIDs, Windows scheduled tasks (`schtasks`, read-only), tape freshness, ticks, child errors, latest ops audit, jobs |
| Logs, Docs, Control log | whitelisted logs (redacted), docs and reports, `state/app/audit.jsonl` |

The testnet identity file `state/testnet/run.ps1` is never read or served; anything that looks like a key is redacted from logs.

## Getting around

The menu on the left slides in and out: the button at the top left, or the `[` key. Folded, it shows icons only (hover one for its name) and stays folded the next time the app opens. On a phone-sized window it becomes a drawer that closes when you pick a page, tap outside it or press Esc. Wide tables scroll sideways; a fade on an edge means there are more columns that way.

## Controls

Every control writes an operator file the system already reads. Nothing new can reach an exchange; paper and testnet only.

| Control | Writes | Effect |
|---|---|---|
| Halt / Resume a runner | `state/hl_core_exec/<runner>[/testnet]/HALT` | No orders at all while it exists; limit flattens still fire |
| Flatten / Lift (type `FLATTEN <runner>`) | `.../FLATTEN` | Fast watch flattens within minutes; stays flat while it exists |
| Testnet gear 1–5 | `state/testnet/gear.txt` | Read each pass |
| Force one pass / Restart (cancellable) | `state/testnet/FORCE`, `RESTART` | Consumed by the loop / keepalive |
| Switch runner (type `SWITCH <runner>`) | `state/testnet/runner.txt` (old value backed up) | Takes effect on restart, via handover |
| Clear refusal (type `CLEAR <runner>`) | moves `REFUSED` to `REFUSED.cleared_<time>` | The copy resumes; the reason is kept |
| Fund / crypto book commands | one JSON in `state/<book>/control/commands/` | pause, resume, size 0–2, pods in/out, markets off/on, circuit level/reset, flatten (type `FLATTEN <book>`). Run by `apex.live.control` on the next cycle. `set` and `kill` are not offered |
| Jobs | `state/app/jobs/<time>-<job>.log` | status check, static dashboard, daily report, scoreboard, ops audit, offline ledger check, tests, keepalive, desktop shortcut, and "Verify every control (sandbox)" |

`scripts/verify_control_center.py` copies the live state into `state/app/verify_sandbox`, drives every control through the
app's server there, and has the system's own code read the results: `apex.live.control` runs the inbox commands,
`stack_testnet.gear()` reads the gear, `fast_watch.check()` reacts to FLATTEN and REFUSED, and `hl_core_exec.cycle()` holds
under HALT and flattens under FLATTEN. 85 checks; the live state is only read.

## Access

Listens on 127.0.0.1 only and answers only the `127.0.0.1`/`localhost` host names. A random token in `state/app/token` is
handed over once by the launcher and kept in a strict same-site cookie; every API call also needs it in a header, so another
web page cannot drive the controls. Danger actions need their phrase typed, checked by the server too. All calls, refused
ones included, go to `state/app/audit.jsonl`. Port: `--port` or `APEX_APP_PORT`.

## Warnings

Each line of the status check's attention list is shown with what it means and the page to act from. The table that matches a line
to its explanation is `ATTENTION` in `apex/app/static/app.js`, most specific first: every message `apex/hl_status.py` can raise
has its own entry (testnet orders with no counterparty, loops stopped, forward-record gaps, recorder, funding, margin and so on). A builder market that left growth mode can be
cleared from the fee watch from the overview, only when no scored book can trade it (`alert.ack_growth`); the clear is logged and kept in
`growth_seen.json` under `acknowledged`.

On a phone-width window the side bar becomes one scrolling row of sections.

Jobs added on 2026-11-16: "Run a stack_best paper pass now" and "Re-run the order-book twin test" (`python -m apex.twin_tape`). The stat-arb
"Score now" job imported `hl_xyz` from the wrong package and could not have run; fixed, and `tests/test_app.py` now imports every inline job's names.
## Phones

Open the **Phones** page (System). Four steps, once: install Tailscale on this PC and sign in; turn on phone access; send your own link to your phone; make a view-only link for each team member. On each phone: install the Tailscale app and sign in (team members accept your invite, or you share this PC with them from the Tailscale admin page), open the link once, then Share, Add to Home Screen. Team links see every page and cannot press any control; remove one and it stops at once. The app is never on the open internet: only devices in your Tailscale network reach it.
