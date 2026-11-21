# Audit part: the Control Center (section 6) — ID prefix A

Branch `audit_app` (worktree of PC HEAD ce2f50a, baseline commit 0a36ecc). Auditor: Claude, 2026-11-21.
Scope: `apex/app/*` (server, remote, stream, controls, data readers used by pages), the v2 UI (`apex/app/static/v2/`), the classic UI
(`apex/app/static/app.js`, `index.html`), the service worker (`apex/app/static/sw.js`).

## 1. Summary for the owner

The Control Center's lock is sound: one 256-bit owner token, team links that can never post a control, a strict host-name check
(no DNS rebinding), a custom header on every API call (no cross-site forgery), a tight content security policy, and static file serving
that I could not break out of (the new `/v2/fonts` route included). Every control is written to the control log. What I found and fixed:
a team member's view-only link opened on a phone you had used could load your own saved answers, including the Phones page that holds
your owner link, and Home then showed your control log to them (A1, the earlier GPT finding, confirmed in a real browser and fixed);
the live price stream sent team links full wallet addresses that every other page shortens, and kept streaming for up to ten minutes
after you removed a link (A2, fixed); an old copy of your owner page kept on a phone could keep acting as owner after a team link was
opened in the same browser (A3, fixed); the live pill showed a green "LIVE" when no price had been read at all (A4, fixed); and the pages
told you real money is capped at 25 % in one coin when the code enforces 5 % (A5, fixed). Two things matter most for running real money
from the phone and are not fixed here: HALT and FLATTEN only drop a file, and the app never shows whether the mainnet loop that must act
on it is alive or whether it did act (the mainnet loop is never restarted by keepalive); and if the app or the PC is down there is no
kill path at all from the phone, and closing positions by hand on Hyperliquid is undone by the loop's next pass. The runbook needs the
"revoke the API wallet" step (A9). Also: the testnet runner page shows the copy at +1.70 % since your reset when the account itself is
down 4.35 % (A6, open).

Counts: 0 critical, 1 high, 9 medium, 9 low (19 findings). Fixed in this branch: A1, A2, A3, A4, A5, A7. Tests before: 181 passed, 3 skipped;
after: 191 passed, 3 skipped (the 3 skips need jsdom, pre-existing).

## 2. Findings

### A1 — medium — Owner's API answers (Phones page with the owner link, control log) loaded into a later view-only session
- Area: app / v2 UI storage. `apex/app/static/v2/app.js:94-109` (HEAD 0a36ecc), rendered at `:663`.
- Failure scenario: the owner opens the app on a phone or a shared tablet; `load()` writes every answer to `localStorage["apex2.c:<path>"]`,
  `/api/phone` included (with phone access on its body holds `owner.url = https://<pc>/?t=<owner token>`, every team link's URL with its
  token, and the ntfy alert URL/topic), plus `/api/audit`, `/api/desk` and `/api/mainnet` unmasked. A team link opened later in that browser
  runs `loadCache()`, which loads every `apex2.c:` key into `DATA` whatever the role. Home's "What happened" (`eventsHtml`, `:663`) reads
  `/api/audit?n=40` with no role check and lists the owner's controls to the viewer; the owner token and the alert topic sit in the viewer's
  page memory and in localStorage (readable with DevTools); while the PC is unreachable the viewer sees the owner's unmasked desk.
- Real impact, assessed: the cross-role leak needs one browser profile used by both (a phone handed over, a family tablet, the owner
  testing a team link on his own phone). On a device the owner uses, the owner token already persists in the HttpOnly cookie (1 year),
  the home-screen start URL and the service worker's kept page, so the extra exposure there is the alert topic, team tokens and the
  control log in plain localStorage; the escalation is the cross-role one.
- Evidence: GPT's `docs/audit/codex/test_audit_app_cache.py` fails at HEAD (`AssertionError: viewer must not load privileged data`).
  Reproduced in Chrome against a copy of the snapshot (`/home/claude/scripts_app/crossrole.py`): owner session left
  `apex2.c:/api/phone`, `apex2.c:/api/audit?n=40` …; then as viewer: `role: viewer`, `viewer DATA has /api/phone: True`, and the page text
  `Control: runner.halt nonexistent_runner not done`. Screenshot `/home/claude/review/audit_shots/A1_viewer_sees_owner_audit.png`; after the
  fix `A1_after_fix_viewer.png` (`viewer DATA has /api/phone: False`, no control line).
- Fix (commit 9dd8a97): only the owner keeps a copy, on its own shelf `apex2.c.owner:`; `/api/phone`, `/api/audit`, `/api/log`,
  `/api/account/raw`, `/api/latency` are never kept (and are purged if found); a view-only link keeps nothing and clears every kept answer;
  a 401 clears the copy; `eventsHtml` checks the role. Tests: `tests/test_app_cache_roles.py` (3, all fail at HEAD) and GPT's test moved to
  `tests/test_audit_app_cache.py`.
- Effort S. Blocks mainnet: no. Status: fixed in 9dd8a97.

### A2 — medium — The live event stream bypassed the view-only masking and outlived a removed link
- Area: app / server, stream. `apex/app/server.py:414-415` (HEAD), `apex/app/stream.py:468-517`.
- Failure scenario: `GET /api/stream` (SSE) wrote the poller's shared frame to every client; `/api/stream?once=1` goes through
  `for_viewer` but the stream did not, so a team link received full addresses wherever a health line, a notice or an account error names
  one (shocks name wallets; exchange errors can carry the account). A removed team link kept its open stream for up to `STREAM_MAX_S`
  (600 s) because the token was checked only at connect.
- Evidence: `tests/test_stream_viewer.py::test_a_team_links_stream_is_masked_like_once` and `::test_a_removed_team_link_loses_its_open_stream`
  fail at HEAD and pass after.
- Fix (commit 3476175): `stream.serve(view=, still_ok=)`; the server passes `for_viewer("/api/stream", snap)` and a role re-check for team
  links (re-read before every frame); the owner's stream is byte-for-byte as before.
- Effort S. Blocks mainnet: no. Status: fixed in 3476175.

### A3 — medium — A kept or stale owner page could act as owner in a browser that has since opened a team link
- Area: app / server, service worker. `apex/app/server.py:491` (the token is written into the page), `:405`, `:456` (any valid header token is
  accepted whatever the cookie says), `apex/app/static/sw.js:52-75` (navigations are kept and served when the PC does not answer in 6 s).
- Failure scenario: on a phone where the owner used the classic page over https (service worker registered, `app.js:2275`), the kept
  `/` and `/v2` pages carry the owner token in their `apex-token` meta tag. A team link opened later sets the cookie to the team token; the
  next navigation while the PC is slow gets the kept owner page, whose API calls and controls carry the owner token and were accepted. The
  same holds for an owner tab left open in a browser where a team link is then opened.
- Evidence: `tests/test_stream_viewer.py::test_a_page_whose_token_is_not_the_browsers_link_cannot_read_or_act` fails at HEAD (an owner header
  with a team cookie reads 200 and the POST creates `HALT`). The service worker path is by code reading; not reproduced on a phone (needs
  https via Tailscale).
- Fix (commit 720f272): when a request carries the cookie, its `X-APEX-Token` must equal it (GET `/api/*` and POST), else 401 "another APEX
  link was opened in this browser"; refused posts are audited as `stale_page.refused`. A header alone (scripts, tests) works as before.
  Cost: an owner who opens a team link in his own browser must reopen his own link (the launcher or the home-screen icon does that).
- Effort S. Blocks mainnet: no. Status: fixed in 720f272.

### A4 — medium — Green, pulsing "LIVE" when no price had ever been read
- Area: v2 UI live layer. `apex/app/static/v2/live.js:211` (HEAD).
- Failure scenario: the exchange is unreachable from the app's start (the PC's DNS filter and Hyperliquid timeouts are both current problems).
  The stream keeps arriving (`mids_at` null, `errors` naming every read), and the pill reads green `LIVE · updated 1 s ago`, since only an
  *old* price turned it amber. Every live-restated figure under it is the last account read or nothing.
- Evidence: server run on the snapshot with the network blocked: `/api/stream?once=1` → `mids_at {'testnet': None, 'mainnet': None}`, errors
  `ctx:testnet, ctx:mainnet, mids:testnet, mids:mainnet`; screenshot `A4_before_green_LIVE_no_prices.png` (green LIVE), after
  `A4_after_amber_no_prices.png` (amber `NO PRICES`). Test `tests/test_live_pill.py` fails at HEAD.
- Fix (commit ed8e009): `pillState()` — amber `NO PRICES` when the chosen money's `mids_at` is missing; `.lv-state` no longer shrinks under
  the countdown on a phone (it overlapped, also for `OFFLINE`).
- Effort S. Blocks mainnet: no. Status: fixed in ed8e009.

### A5 — medium — Pages stated a 25 % per-coin cap for real money; the code enforces 5 %. Runner HALT called "reductions only"
- Area: UI labels. `apex/app/static/v2/app.js:2203, 2436`, `apex/app/static/app.js:1089, 1804`, `apex/app/guide.py:403`,
  `apex/app/static/v2/DATA_MAP.md:104` vs `apex/live/mainnet.py:113` (`MAX_COIN = 0.05`). HALT wording `v2/app.js:538, 1017`, `guide.py:402`
  vs `apex/live/hl_core_exec.py:384` (`paused` → `review(..., paused=True)`: a runner's HALT holds every order).
- Failure scenario: the owner sizes expectations or a manual decision on "25 % a coin"; under a runner HALT he expects exits by its rules
  to continue (only the limit flattens do).
- Fix (commit fd01037): text only; `tests/test_app_labels.py` ties every per-coin claim to `mainnet.MAX_COIN`.
- Effort S. Blocks mainnet: no (but the owner should read the corrected number before arming). Status: fixed in fd01037.

### A6 — medium — Testnet runner page: "Since start +1.70 %", drawdown 0 %, while the account is down 4.35 % since the reset
- Area: app / data. `apex/app/data.py:496-523` (`runner_summary`).
- Failure scenario: the testnet copy's own equity (`last_fast.json`, journal) is the account plus its paper shadow legs at mainnet prices
  (`apex/live/stack_testnet.py:20`, `:788` "the shadow starts at 0, so its equity is its P&L"), while the start used for the followed
  runner is `desk.json` `testnet_baseline_equity` (the account alone). The shadow's P&L before the reset ($5,230, recorded in
  `desk.json` `testnet_baseline_shadow.equity` and ignored here) therefore counts as gain since the reset. Peak and drawdown "since the
  reset" are built from the same mixed series.
- Evidence (snapshot): Strategies › Runners and the runner page show `stack_core · testnet $203,531.16 … +1.70 % … 0.00 %`
  (`A6_runner_testnet_since_start.png`, `A6b_runners_table.png`). `state/app/equity_log.jsonl`: account 200,120 at the reset, 191,413 at
  03:01 UTC (−$8,707, −4.35 %; the handover's "down about $8k"); account 191,861 + shadow 9,890 at 02:20 ≈ the journal's 202,430
  (inferred decomposition, within $0.7k; the exact shadow key per runner was not traced).
- Fix: count the testnet copy from (account + shadow) at the reset, or show the account alone and the shadow apart, exactly as Trade's
  "account % · full stack %" line does (`trading.py` `compare`); label the runner figure "account + simulated legs". Not done here: the
  baseline of the shadow belongs to `stack_combo` while the copy now follows `stack_core`, and which shadow the runner's equity includes
  needs the owner's PC state to confirm. Effort S-M. Blocks mainnet: no (testnet), but it is the record the go-live decision reads.
  Status: open.

### A7 — low — Testnet "not connected" note sent the owner to the mainnet setup
- `apex/app/static/v2/app.js:563` (HEAD). With no testnet address found (`data.testnet_address` reads `state/testnet_check/log.jsonl`), Testnet
  pages said "Turns on when the mainnet account address is entered on Treasury › Go live". Fixed in fd9441d (money-specific note), test
  in `tests/test_app_labels.py`. Effort S. Blocks mainnet: no.

### A8 — medium — Lifting a mainnet HALT or FLATTEN takes one tap and OK; the top HALT is a toggle built from a possibly old read
- Area: controls and v2 UI. `apex/app/controls.py:697-699` (lift = CAUTION, no phrase), `apex/app/static/v2/app.js:527-539` (top button
  sends `value: !mn.halt` from `D("/api/mainnet")`, which may be the kept copy), confirm dialog focuses OK when there is no phrase (`:279`).
- Failure scenario: a tired owner taps the same top-right spot twice across two moments: the first set HALT, the second (now reading
  "HALTED · lift") lifts it with one OK, and the next pass trades back to targets. With the PC slow and the owner's kept copy old, the
  button can read "HALTED · lift" while HALT is not in force (the owner believes he is halted).
- Fix (drafted, not applied: it changes the owner's flow): require a typed phrase to lift on real money
  (`"mainnet.halt": "confirm": lambda p: None if p.get("value") else "LIFT HALT MAINNET"`, same for flatten with `LIFT FLATTEN MAINNET`,
  and the two entries in `PHRASE` in both `app.js` files); make the top button two explicit actions (HALT always sends `true`; Lift lives
  on Risk); show "saved copy" on the button while `/api/mainnet` is cached. Effort S. Blocks mainnet: no. Status: drafted (this file).

### A9 — high — From the phone, HALT/FLATTEN cannot be seen to work, and there is no kill path when the app or PC is down
- Area: operator safety. `apex/app/controls.py:562-567` (writes `state/mainnet/HALT`, `state/mainnet/book/FLATTEN`), `apex/app/data.py:38`
  (`LOOP_OPT_IN["mainnet"] = None`: "the owner starts it by hand, never keepalive"), `apex/app/static/v2/app.js:1016-1019` (Stop everything:
  no loop heartbeat, no follow-up), `apex/live/mainnet.py:1518` (a fill with no machine id is the owner's by hand and is not flagged).
- Failure scenario: (a) the mainnet loop has stopped (crash, reboot: keepalive never restarts it); the owner taps FLATTEN, types the phrase,
  gets "done" and the dialog's promise "within 5 minutes", and nothing closes. (b) The PC or the app is down: the phone shows "can't reach
  the PC" and offers nothing; closing positions by hand on app.hyperliquid.xyz is undone by the loop's next pass once it runs (no HALT
  file could be written). The exchange stops (20 % away) are the only protection meanwhile.
- Fix: (1) next to Stop everything, show the executing loop's last pass and whether it is running, and after a press track the flag to its
  effect ("FLATTEN written 12:01 · mainnet pass 12:04 closed 7 of 9 · 2 open"), turning red if no pass picks it up within 10 minutes;
  (2) a runbook card in the app and in `docs/RUNBOOK.md`: "app or PC down: on app.hyperliquid.xyz › API remove the APEX API wallet (the loop
  can then sign nothing), then close positions by hand"; (3) consider letting the mainnet loop also honour a HALT set from outside the PC
  (for example an owner-signed message on the ntfy topic), drafted with the risk workstream. Effort M. Blocks mainnet: yes (at least 1 and 2).
  Status: open.

### A10 — medium — The owner token never rotates and there is no control to rotate it
- `apex/app/server.py:131-141` (created once, reused while it has 32+ characters), stored in the cookie for a year (`:331`), in the home
  screen's start URL (`:355`), in the phone's address bar and history (`:334`), and in the service worker's kept pages. A lost phone means
  editing `state/app/token` by hand and restarting. Fix: an owner control "Replace my link" (new token, all sessions refused, new QR on
  the PC screen only), and a list of recent sessions from the audit's client field. Optionally WebAuthn (fingerprint/face) before DANGER
  actions so a copied token alone cannot arm or approve. Effort M. Blocks mainnet: no (recommended before). Status: open.

### A11 — low — `/static/` is served without the token, including internal docs
- `apex/app/server.py:363-371`. `curl /static/v2/DATA_MAP.md` → 200 13,016 bytes, `/static/v2/PARITY.md` → 200, `/static/v2/fonts/LICENSE-*`
  → 200 (the `/v2/` route refuses them, the `/static/` route does not). Anyone who can reach the port (the PC, the tailnet while phone
  access is on) reads the data map. Traversal was refused in every form tried (`..`, `%2e%2e`, `..%2f`). Fix: serve only an allow-list of
  suffixes under `/static/` (as `/v2/` does). Effort S. Blocks mainnet: no. Status: open.

### A12 — low — View-only answers still carry the PC's folder paths
- `apex/app/server.py:86-87` strips `machine.root` only. Viewer `/api/research` (11 lines, job tracebacks) and `/api/services` (tape paths)
  carry `C:\Users\User\apex-trading-system\…`. Fix: replace `str(D.ROOT)` (and its backslash form) with `<apex>` in `for_viewer`.
  Effort S. Status: open.

### A13 — low — A control that raises anything but Refusal/OSError is audited without its action
- `apex/app/controls.py:725-731`; the exception reaches `server.py:439`, which writes `server.error` with the path only. Fix: catch
  `Exception` in `execute`, audit `{action, params, error: type}` and return `ok: False`. Effort S. Status: open.

### A14 — low — `mainnet.halt`/`mainnet.flatten` read their value with `bool()`
- `apex/app/controls.py:563, 567`: `{"value": "false"}` sets HALT/FLATTEN (flatten still asks its phrase, since the level uses the same
  truthiness). Runner flags use the strict `_bool`. Safe direction, but inconsistent; use `_bool`. Effort S. Status: open.

### A15 — low — A view-only link can use up shared budgets
- The candle budget (`apex/app/apex2_data.py:280-284`, 30 new reads a minute shared by every caller) and the 8 stream slots
  (`stream.py:41`) are shared with the owner. A team phone left on the coin page across many coins starves the owner's charts; 8 team
  tabs push the owner's page to polling. Fix: reserve owner slots/budget. Effort S. Status: open.

### A16 — low — Runner pages say "Runner journal · 4 s ago" for files an hour old
- The source line uses the time the answer arrived (`src(..., M(...).at)`), not the age of `last_fast.json`/the journal; the KPI cards
  under it (equity, today) carry no time. The status line above does say "last cycle 58 min ago". Fix: pass `ran_age_s` to `src`.
  Effort S. Status: open.

### A17 — medium — "Exchange stop on every leg: on" does not check that every leg has a stop
- `apex/app/static/v2/app.js:1054-1058`: the pill is the switch; "Resting now: n" is shown, but positions without a resting stop are not
  compared or flagged. On mainnet today the switch reads "on" with `recorded: False` and none resting (no loop ran). Fix: compare the
  chosen money's open perp legs with `stops.resting[].coin`, red when a leg has none, amber when the stop record is older than the last pass.
  Effort S. Blocks mainnet: yes (it is the protection "when the machine is off"). Status: open.

### A18 — low — The owner link stays in the phone's address bar and history
- `apex/app/server.py:334` keeps `/?t=<token>` on phones on purpose (Add to Home Screen). A screenshot or screen share shows the owner token.
  Fix: `history.replaceState` to `/` after load when the manifest's start URL already carries the token (Android, iOS 16.4+); keep the
  current behaviour only for the home-screen flow. Effort S. Status: open.

### A19 — low — The offline-watchdog address is written to the control log
- `apex/app/controls.py:640-646` with `execute`'s `safe_params` (`:714`): `target` (a healthchecks-style capability URL) lands in
  `state/app/audit.jsonl`. Only the owner reads the log, but whoever has the URL can fake the heartbeat. Fix: keep it out as the ntfy
  topic is (`:733`). Effort S. Status: open.

Also seen, design-level (no ID): the "What happened" list overlaps time and text at phone width (`A1_viewer_sees_owner_audit.png`), and
uses a 12-hour clock with no date change marker ("12:45 AM" after "01:20 AM").

## 3. Deliverable tables

### 3.1 Every endpoint: who may call it, what a team link gets

| Route | Owner | Team link | Masking for team links |
|---|---|---|---|
| `/api/ping` | yes | yes (and without a token) | carries no detail |
| `/api/phone` | yes | 403 | — (never kept on the device after A1) |
| `/api/audit`, `/api/log`, `/api/account/raw`, `/api/latency` | yes | 403 | — |
| `/api/desk` | yes | yes | drops `raw, closed_all, transfers, history`, `flows.events`; addresses shortened |
| `/api/mainnet`, `/api/testnet`, `/api/testnet/live` | yes | yes | addresses shortened |
| `/api/apex2` | yes | yes | drops `ledger`; addresses shortened |
| `/api/shocks` | yes | yes | addresses shortened |
| `/api/stream?once=1` | yes | yes | addresses shortened |
| `/api/stream` (SSE) | yes | yes | **was unmasked; masked and revocable since A2** |
| `/api/candles`, `/api/ideas`, `/api/guide`, `/api/overview`, `/api/health`, `/api/runners`, `/api/runner`, `/api/book`, `/api/papers`, `/api/estate`, `/api/statarb`, `/api/research`, `/api/strategies`, `/api/portfolio`, `/api/services`, `/api/logs`, `/api/docs`, `/api/doc`, `/api/controls`, `/api/liquidity`, `/api/mainnet/liquidity`, `/api/testnet/markets`, `/api/builder/check`, `/api/attention`, `/api/desk/timings` | yes | yes | addresses shortened everywhere; `machine.root` dropped; folder paths still in research/services (A12) |
| `/export/*.csv`, `/track_record.html` | yes | 403 | — |
| `/reports/dashboard.html` | yes | yes | none |
| POST `/api/control`, `/api/shutdown` | yes | 403, audited `view_only.refused` | — |
| `/static/*`, `/v2/*`, `/sw.js`, `/manifest.webmanifest` | no token needed | no token needed | static files (A11) |

Checked live on the snapshot with an owner and a synthetic team token: every route above answered as listed; no viewer answer contained a
full 0x address (the snapshot has almost none, so masking was also checked by test with a planted address, A2).

### 3.2 Every control: level, confirmation, audit line

All controls go through `controls.execute` (`controls.py:708`), which writes one line to `state/app/audit.jsonl` with action, params
(less `confirm`), client (IP and Tailscale login) and result, refused ones included; team links are refused before it with
`view_only.refused`; a stale page (A3) with `stale_page.refused`. The level is recorded, not enforced; only the typed phrase is enforced.

| Action | Level | Typed phrase (server-checked) |
|---|---|---|
| `runner.halt` on / off | caution / safe | none |
| `runner.flatten` on / off | danger / caution | `FLATTEN <runner>` to set; none to lift |
| `mainnet.halt` on / off | safe / caution | none (A8: proposed for lift) |
| `mainnet.flatten` on / off | danger / caution | `FLATTEN MAINNET` to set; none to lift (A8) |
| `mainnet.arm` | danger | `mainnet.arm_phrase()` (a guard against slips, not a secret: the refusal names it) |
| `mainnet.disarm` | safe | none |
| `mainnet.approve` | danger | `APPROVE <target>` |
| `mainnet.config` | caution | none (a new cap disarms) |
| `testnet.gear`, `testnet.gear_glide`, `testnet.force`, `testnet.restart` | caution | none |
| `testnet.leverage_auto` on / off | caution / safe | none |
| `testnet.reset` | danger | `RESET TESTNET` |
| `testnet.runner` | danger | `SWITCH <runner>` |
| `testnet.clear_refused` | danger | `CLEAR <runner>` |
| `testnet.cancel_flag` | safe | none |
| `book.command` | safe..danger by command | `FLATTEN <book>` for `flatten_all` |
| `dynamic.mode` | caution | `MODE <AUTO/CONFIRM>` |
| `dynamic.switch` in/out / clear | caution / safe | `SWITCH <name> IN/OUT` |
| `job.run` | per job (git push and pip installs caution) | none |
| `phone` on/add / off/remove | caution / safe | none |
| `alerts`, `portfolio`, `health.refresh`, `alert.ack_growth` | safe | none |
| POST `/api/shutdown` | (audited `app.shutdown`) | none; hidden on phones |

What a team link can trigger: nothing that writes; it can start the shared stream poller (bounded reads), use the candle budget and stream
slots (A15), and read every page listed above.

### 3.3 Numbers checked against their source (snapshot, exchange unreachable here)

| Figure | Source per DATA_MAP | Result |
|---|---|---|
| Paper runners' equity, return, drawdown, day | `state/hl_core_exec/<r>/journal.jsonl`, `risk.json`, `paper_venue.json` | consistent (return = equity/start − 1 for all 20 rows) |
| Testnet runner "since start", peak, drawdown | runner files + `desk.json` reset | **wrong sign: +1.70 % vs account −4.35 %** (A6) |
| Testnet / mainnet account (NAV, P&L, positions, fills) | `/api/desk` live/mainnet from the exchange | not readable here: shown as an error, not a stale number (good); see section 4 |
| Live pill | `/api/stream` `mids_at` | green with no prices (A4, fixed) |
| Mainnet limits shown as "rule" | `mainnet.py` | 25 % a coin stated, 5 % enforced (A5, fixed); 10 % / 3 % and 2x correct |
| Stack runner limits | `stack_exec.py:46-47` | 25 % / −8 % correct |
| Exchange stops | `exch_stops.json` | testnet record from the 02:20 pass; mainnet switch "on" with nothing recorded (A17) |
| Labels testnet / mainnet / paper | money switch, `moneyPill` | correct on every page checked; Paper books say "simulations, not the … money" |

### 3.4 Design gaps for running a fund from a phone (prioritised)

| Priority | Gap | Concrete suggestion |
|---|---|---|
| P1 | HALT/FLATTEN effect is invisible (A9) | Emergency sheet from the top HALT: both monies' HALT/FLATTEN, the executing loop's heartbeat, and a tracker of the flag to "flat" |
| P1 | No kill path with the app or PC down (A9) | In-app and runbook card: revoke the API wallet on Hyperliquid, then close by hand; dead-man alert on by default |
| P1 | Unprotected legs not flagged (A17) | Positions vs resting stops, per leg, on Risk and in the daily alert |
| P2 | One-tap lift of real-money HALT/FLATTEN (A8) | Typed phrase to lift; HALT button never a toggle |
| P2 | Owner token: no rotation, no second factor (A10) | "Replace my link"; WebAuthn before danger actions; session list |
| P2 | Testnet record mixes real and simulated (A6) | Account and simulated legs side by side everywhere the copy is shown |
| P3 | Payload on a phone over the tailnet | `/api/desk` 274 KB, `/api/ideas` 355 KB, `/api/strategies` 89 KB, `v2/app.js` 358 KB per open (gzip helps); paginate ideas, slim desk for phones |
| P3 | Times | 24-hour clock with the date on change; fix the overlap in "What happened" at 390 px |

## 4. Could not verify here (exact PC commands)

- Live account figures against the exchange (NAV, P&L since reset, positions, fills, funding sign), in PowerShell at the repo root:
  `$t = Get-Content state\app\token; Invoke-RestMethod -Headers @{'X-APEX-Token'=$t} http://127.0.0.1:8765/api/desk | ConvertTo-Json -Depth 4 > $env:TEMP\desk.json`
  then compare `live.equity`, `live.windows.track.total_pnl`, `live.open[]` with app.hyperliquid.xyz (testnet) for the same account.
- A6 decomposition: compare `state\hl_core_exec\stack_core\testnet\last_fast.json` `equity` with the account's spot USDC (Desk) plus the
  shadow (`state\hl_core_exec\stack_core\testnet\shadow\paper_venue.json` equity + `paper_spot.json`), and name which shadow the runner sums.
- Service worker behaviour on a real phone over `https://<pc>.ts.net` (A3 path): open the owner link, then a team link, put the PC to sleep,
  reopen `/v2`: with the fix the kept owner page must show "another APEX link was opened" on every read.
- Whether `tailscale serve` strips a client-supplied `Tailscale-User-Login` (the audit's client field relies on it): from a tailnet device
  `curl -H "Tailscale-User-Login: x@y" https://<pc>.ts.net/api/ping` and read the server's audit line of a refused post.
- Phone alerts and the heartbeat watchdog (`state/app/alerts.json` was not in the snapshot): System › Phones shows the topic and heartbeat;
  `python -c "from apex import alert_config as A; print(bool(A.alert_url()), bool(A.load().get('heartbeat_url')))"`.
- The full suite (`python -m pytest -q`) was not run here; only the app/live/stream files and the control tests.

## 5. Seen elsewhere

- Risk/OMS: the testnet copy's own equity (and so its drawdown and day-loss stops) includes the paper shadow's cumulative P&L
  (`stack_testnet.py:20, 788`); after the reset that put the account at −4.35 % while the runner's stop saw a gain (A6 numbers).
- Ops (snapshot health): "stack_core testnet copy: the reduction of BTC has not filled in full for 9 hourly passes"; "the stack_core book
  holds legs but its margin use could not be measured"; `fwd_desk` failed 5 hours in a row (TimedOut); disk 23 GB free with the recorder
  stopping at 20; "nothing outside this PC notices when it or its internet stops" (may be a snapshot artefact: alerts.json excluded).
- Ops: the mainnet loop is never restarted by keepalive (`data.py:38`); after a reboot or crash only the 20 % exchange stops protect real
  positions until the owner notices. Belongs in the go-live checklist with a dead-man alert on "mainnet pass older than 10 minutes".
- `docs/GROUND_TRUTH.md:166, 209` list `app/guide.py:403` as saying 25 %: now fixed (A5); the HL_EDGE 78/109 mentions are not mine to edit.
