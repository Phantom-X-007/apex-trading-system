# Classic Control Center → Control Center 2.0: parity inventory

Built 2026-11-20 from the code, not the docs: the classic `pages` map and each page's render function in `apex/app/static/app.js`, every
action it posts to `/api/control` (and its typed phrase in `PHRASE`), and every `/api/` path it reads. Each item names where v2
(`apex/app/static/v2/app.js`) shows it: **section › tab › panel**. Status is as of this commit: every item that was MISSING or PARTIAL
before has been ported, so the column now shows **PRESENT** for all, with *(was MISSING)* or *(was PARTIAL)* where it changed.
`tests/test_app_v2.py` checks that every classic page key, every control action and every classic read is here.

Rules kept while porting: the controls are the classic page's own (`V2_ACTIONS` is exactly the set the classic page sends; `PHRASE` and
`describe()` are copied verbatim, so the confirmation text and every typed phrase are identical). No action was added. A view-only link
sees what the classic page shows it and no control (the classic page also hides Phones, the exports and the track-record link from it,
and its server refuses it Logs and the Control log).

## 1. Pages (the classic `pages` map, 19 keys)

| Classic page key | Classic menu name | v2 place | Status |
|---|---|---|---|
| `overview` | Home › Overview | Home › Overview (and Home › All accounts) | PRESENT *(was PARTIAL)* |
| `desk` | Trade › Desk | Trade › Performance, Trade › Positions, Trade › Closed trades, Trade › Model books, Risk | PRESENT *(was PARTIAL)* |
| `testnet` | Trade › Testnet account | Trade › Testnet account | PRESENT *(was MISSING)* |
| `portfolio` | Trade › Portfolio | Treasury › Portfolio | PRESENT *(was MISSING)* |
| `golive` | Treasury › Go live | Treasury › Go live | PRESENT *(was PARTIAL: readiness only)* |
| `strategies` | Strategies › All strategies | Strategies › Stacks and shares (and Pipeline) | PRESENT *(was PARTIAL)* |
| `runners` | Strategies › Runners | Strategies › Runners | PRESENT *(was MISSING)* |
| `runner` | (a runner's page) | Strategies › Runners › `<name>` (`#/strategies/runners/<name>`) | PRESENT *(was MISSING)* |
| `forward` | Strategies › Forward tests | Strategies › Forward tests | PRESENT *(was MISSING)* |
| `papers` | Strategies › Paper scoring | Strategies › Paper scoring | PRESENT *(was MISSING)* |
| `statarb` | Strategies › Stat arb | Strategies › Stat arb | PRESENT *(was MISSING)* |
| `research` | Strategies › Registry | Strategies › Research and registry | PRESENT *(was PARTIAL)* |
| `books` | Strategies › Legacy fund | Strategies › Fund and crypto book (`#/strategies/fund/<fund or crypto_book>`) | PRESENT *(was MISSING)* |
| `services` | System › Jobs | System › Status (loops, tasks, ticks, tape, machine, child errors, Stop app) and System › Jobs | PRESENT *(was PARTIAL)* |
| `phones` | System › Alerts | System › Phones and alerts (owner only, as on the classic page) | PRESENT *(was MISSING)* |
| `logs` | System › Logs | System › Logs (`#/system/logs/<file>`) | PRESENT *(was PARTIAL)* |
| `audit` | System › Control log | System › Control log | PRESENT *(was PARTIAL)* |
| `docs` | System › Docs | System › Docs (`#/system/docs/<file>`) | PRESENT *(was PARTIAL)* |
| `guide` | System › Guide | System › Guide (and the "?" help on every page) | PRESENT *(was MISSING)* |

A classic address opened under `/v2` (`#/desk`, `#/golive`, `#/runner/<name>`, `#/books/<which>`, `#/logs/<file>`, `#/docs/<file>`, …) is
sent on to its place by `oldHash()`. `#/strategies` is both a classic page and a v2 section: it stays on the v2 section, whose Stacks and
shares tab holds the classic page. Ctrl+K lists "Where is <old name>?" for every classic menu name.

## 2. Panels and tables, page by page

| Classic page › panel | v2 section › tab › panel | Status |
|---|---|---|
| overview › status verdict and attention list (what each warning means, where to fix it) | Home › Overview › What needs you (each line explained, with its link) | PRESENT *(was PARTIAL)* |
| overview › "Clear <market>" on a growth-mode warning | Home › Overview › What needs you; Strategies › Forward tests › Needs attention | PRESENT *(was MISSING)* |
| overview › money banner (no real money / real money armed) | Home › Overview, Home › All accounts (banner) | PRESENT *(was MISSING)* |
| overview › For you (notices) | Home › What needs you; Strategies › Stacks and shares › Dynamic control › Waiting for you | PRESENT |
| overview › figures: Fund, Crypto book, Testnet account, Paper runners today, Operator flags | Home › All accounts (four figures and Operator flags) | PRESENT *(was MISSING)* |
| overview › Accounts board (every runner and book, show handed-over copies) | Home › All accounts › Accounts; Strategies › Runners | PRESENT *(was MISSING)* |
| overview › Growth of 1, every account | Home › All accounts › Growth of 1 | PRESENT *(was MISSING)* |
| overview › Services, Machine | System › Status (Always running, Machine, Market tape and machine) | PRESENT |
| overview › Recent controls | Home › What happened; System › Control log | PRESENT |
| strip (top bar) › loops, tape age, fund and crypto ticks, flags, UTC/local clock | the line under the title; System › Status (Recorders, Hourly ticks); Home › All accounts › Operator flags | PRESENT *(was PARTIAL: clock added)* |
| strip › "newer version on this PC" banner and the one-time reload on a new build (`/api/ping`) | the line under the title | PRESENT *(was MISSING)* |
| strip › Stop app (`/api/shutdown`, on the PC only) | System › Status › Stop the Control Center | PRESENT *(was MISSING)* |
| strip › hide balance | the eye button at the top | PRESENT *(was MISSING)* |
| desk › hero: equity or full-stack value, available, margin in use | Trade › Performance (figures); Home › Net asset value | PRESENT *(was PARTIAL)* |
| desk › period switch (since start, 24 h, 7 d, all) | Trade › Performance | PRESENT *(was MISSING)* |
| desk › Full stack (real + simulated) / Account only | Trade › Performance; Trade › Closed trades | PRESENT *(was MISSING)* |
| desk › P&L in the period, realized and open, reset warning, read age, compare line | Trade › Performance | PRESENT *(was PARTIAL)* |
| desk › dials: margin, leverage, win rate | Trade › Performance (gauge cards) | PRESENT *(was MISSING)* |
| desk › curve: P&L, value, vs BTC; full-stack and paper-at-mainnet lines | Trade › Performance | PRESENT *(was PARTIAL)* |
| desk › full-stack split, notes, capital it really needs, what mainnet would show | Trade › Performance | PRESENT *(was MISSING)* |
| desk › Realized / Open / Fees / Funding / Volume / Closed figures | Trade › Performance | PRESENT *(was PARTIAL)* |
| desk › What earned, what cost | Trade › Performance (Positions tab keeps the short form) | PRESENT *(was PARTIAL)* |
| desk › Position map | Trade › Performance › Position map | PRESENT *(was MISSING)* |
| desk › Live trades | Trade › Positions › Recent fills (with Show more) | PRESENT *(was PARTIAL)* |
| desk › P&L by market | Trade › Performance; Markets › What moved our book | PRESENT *(was PARTIAL)* |
| desk › Exposure, Activity | Trade › Performance | PRESENT *(was MISSING)* |
| desk › The stack's parts (cards) | Trade › Performance › The stack's parts | PRESENT *(was MISSING)* |
| desk › Open positions (full stack, carried legs and why) | Trade › Positions; Trade › Closed trades › Open positions | PRESENT *(was PARTIAL)* |
| desk › Closed positions (wins/losses, sort, coin filter, more) | Trade › Closed trades | PRESENT *(was PARTIAL)* |
| desk › Download for accounting (`/export/*.csv`, owner only) | Trade › Closed trades | PRESENT *(was MISSING)* |
| desk Risk › Distance to the stops | Risk › limits (drawdown and day-loss gauges) | PRESENT |
| desk Risk › Exposure, Largest positions | Risk › Exposure | PRESENT *(was MISSING)* |
| desk Risk › Nearest liquidation | Risk › Liquidation distance | PRESENT |
| desk Risk › Liquidity (`/api/liquidity`) | Risk › Liquidity (Testnet money) | PRESENT *(was MISSING)* |
| desk Risk › Execution costs | Risk › Execution costs; Trade › Positions › How orders filled | PRESENT *(was PARTIAL)* |
| desk Models › Model books, best to worst; closed positions by book | Trade › Model books | PRESENT *(was MISSING)* |
| desk Strategies › Strategies, best to worst | Trade › Model books › Strategies, best to worst | PRESENT *(was MISSING)* |
| testnet › refusal panel and Clear refusal | Trade › Testnet account | PRESENT *(was MISSING)* |
| testnet › figures: equity, drawdown, model margin, return vs paper, fills, copy status | Trade › Testnet account | PRESENT *(was MISSING)* |
| testnet › Account equity chart; Read the account from the exchange (`/api/testnet/live`) | Trade › Testnet account | PRESENT *(was MISSING)* |
| testnet › Controls: gear Set and Glide, Force/cancel, Restart/cancel, Reset, Lower leverage, Runner followed + Switch, open the account | Trade › Testnet account › Controls | PRESENT *(was MISSING)* |
| testnet › Why testnet differs from paper (waterfall); Legs; Sent to the shadow | Trade › Testnet account | PRESENT *(was MISSING)* |
| testnet › Every leg, and where it trades (`/api/testnet/markets`) | Trade › Testnet account; Markets › Testnet against mainnet prices | PRESENT *(was PARTIAL)* |
| testnet › tabs: Fills, Skipped, Copies and handovers, Keepalive log, Loop log, Profitability | Trade › Testnet account (tab chips) | PRESENT *(was MISSING)* |
| runners › board and Equity, paper runners | Strategies › Runners | PRESENT *(was MISSING)* |
| runner › figures, Equity, Controls (Halt/Resume, Flatten/Lift), Notes, funding stop | Strategies › Runners › `<name>` | PRESENT *(was MISSING)* |
| runner › tabs: Positions, Cycles, Order tickets, Targets, Funding stops/fade legs/last run | Strategies › Runners › `<name>` | PRESENT *(was MISSING)* |
| books › figures, Equity, Positions, Recent cycles, Controls, Command results, Warnings | Strategies › Fund and crypto book | PRESENT *(was MISSING)* |
| papers › Core books, Builder-market books (table or charts), Estate shadow rules (`/api/estate`) | Strategies › Paper scoring | PRESENT *(was MISSING)* |
| statarb › What the tests found, book cards, The spreads right now, What the paper books hold, Score now | Strategies › Stat arb | PRESENT *(was MISSING)* |
| forward › Needs attention, every status block by group, Check again | Strategies › Forward tests | PRESENT *(was MISSING)* |
| golive › state, Check readiness, Dry run | Treasury › Go live | PRESENT *(was MISSING)* |
| golive › Readiness checklist (who, what to do) | Treasury › Go live; Treasury › Balances (summary) | PRESENT *(was PARTIAL)* |
| golive › Arm (typed phrase) / Disarm; Emergency Halt and Flatten | Treasury › Go live; the HALT at the top and Risk › Stop everything (Live) | PRESENT *(was PARTIAL)* |
| golive › Account: address, API wallet address, capital cap, Save; key launcher | Treasury › Go live › Account | PRESENT *(was MISSING)* |
| golive › exchange stops switch and percentage | Treasury › Go live › Exchange stops (read only) and Risk › Exchange stop on every leg | PRESENT, read only: **the classic page has no control for it** (see §3) |
| golive › What would trade (dry run legs, builder notes) | Treasury › Go live | PRESENT *(was MISSING)* |
| golive › Shares: approve all / approve one, ML allocator, carry lever | Treasury › Go live; Treasury › Balances › Capital rotation | PRESENT *(was PARTIAL)* |
| golive › Live book journal | Treasury › Go live; Home › What happened (Live) | PRESENT *(was PARTIAL)* |
| golive › What real money will run; Hard shut-offs; Security checklist; Mainnet liquidity; Scaling plan | Treasury › Go live | PRESENT *(was MISSING)* |
| strategies › How APEX works; What the labels mean | Strategies › Stacks and shares | PRESENT *(was MISSING)* |
| strategies › Stacks side by side | Strategies › Stacks and shares; Pipeline › Combined books | PRESENT |
| strategies › Best forward records so far | Strategies › Stacks and shares | PRESENT *(was MISSING)* |
| strategies › Dynamic control (mode, waiting, changed today, ML) | Strategies › Stacks and shares | PRESENT *(was MISSING)* |
| strategies › each stack's parts with share and In/Out/Clear switch, How it works | Strategies › Stacks and shares | PRESENT *(was MISSING)* |
| strategies › Research desk: desk books, strongest signals | Strategies › Stacks and shares; Research and registry › Signals | PRESENT *(was PARTIAL)* |
| strategies › Scored on paper, in no stack; Retired | Strategies › Stacks and shares | PRESENT *(was MISSING)* |
| research › figures (forward ledger, online verification, counts) | Strategies › Research and registry | PRESENT *(was PARTIAL)* |
| research › Build / open the track record pack | Strategies › Research and registry (open link owner only) | PRESENT *(was MISSING)* |
| research › Registry with status filter and search | Strategies › Research and registry | PRESENT *(was MISSING)* |
| research › Cluster verdicts (all, with verdict text) | Strategies › Research and registry | PRESENT *(was PARTIAL)* |
| research › Studies from the research queue; Online ledger check | Strategies › Research and registry | PRESENT *(was PARTIAL)* |
| services › Session loops (PID, since, memory) | System › Status › Session loops, in detail | PRESENT *(was PARTIAL)* |
| services › Scheduled tasks (result codes, next run) | System › Status | PRESENT *(was PARTIAL)* |
| services › Hourly ticks, last fund tick step by step, raw tick log | System › Status | PRESENT *(was PARTIAL)* |
| services › Market tape and machine | System › Status | PRESENT |
| services › Jobs | System › Jobs | PRESENT |
| services › Child errors, Latest ops audit | System › Status | PRESENT *(was MISSING)* |
| phones › alerts (setup, test, morning summary, offline watchdog), Tailscale steps, phone access, owner link, team links | System › Phones and alerts | PRESENT *(was MISSING)* |
| logs › list, filter, lines (200 to 3000), follow, highlighted errors | System › Logs | PRESENT *(was PARTIAL)* |
| audit › When, Action, Target, Value, Level, Result | System › Control log | PRESENT *(was PARTIAL)* |
| docs › grouped list with sizes, markdown with working links | System › Docs | PRESENT *(was PARTIAL)* |
| guide › real money?, accounts, how a trade happens, controls, numbers, colours | System › Guide | PRESENT *(was MISSING)* |
| portfolio › accounts (totals, cards, Remove), Add an account | Treasury › Portfolio | PRESENT *(was PARTIAL: Balances showed the list)* |
| portfolio › builder (presets, picks, variants, methods, cap, capital, figures, allocation, scatter, growth, replay, heatmap), Save plan, Saved plans (Load, Delete) | Treasury › Portfolio | PRESENT *(was MISSING)* |

## 3. Controls (every action the classic page posts to `/api/control`)

All are owner only (a view-only link gets no button, and the server refuses it). Phrases are the classic page's `PHRASE` lines.

| Action | Classic place | Typed phrase | v2 place | Status |
|---|---|---|---|---|
| `runner.halt` | runner page; desk | – | Strategies › Runners › `<name>`; HALT at the top; Risk › Stop everything | PRESENT |
| `runner.flatten` | runner page | `FLATTEN <runner>` | Strategies › Runners › `<name>`; Risk › Stop everything | PRESENT |
| `testnet.gear` | testnet | – | Trade › Testnet account › Gear › Set | PRESENT *(was MISSING)* |
| `testnet.gear_glide` | testnet | – | Trade › Testnet account › Gear › Glide | PRESENT *(was MISSING)* |
| `testnet.force` | testnet | – | Trade › Testnet account › Force one pass | PRESENT *(was MISSING)* |
| `testnet.cancel_flag` | testnet | – | Trade › Testnet account › Cancel (FORCE, RESTART) | PRESENT *(was MISSING)* |
| `testnet.restart` | testnet | – | Trade › Testnet account › Restart copy and watch | PRESENT *(was MISSING)* |
| `testnet.reset` | testnet | – (see note) | Trade › Testnet account › Reset the performance count | PRESENT *(was MISSING)* |
| `testnet.leverage_auto` | testnet | – | Trade › Testnet account › Lower leverage at a size limit | PRESENT *(was MISSING)* |
| `testnet.runner` | testnet | `SWITCH <runner>` | Trade › Testnet account › Runner followed › Switch | PRESENT *(was MISSING)* |
| `testnet.clear_refused` | testnet | `CLEAR <runner>` | Trade › Testnet account › Clear refusal | PRESENT *(was MISSING)* |
| `book.command` (pause, resume, size_multiplier, circuit_level, circuit_reset, disable/enable_strategy, disable/enable_symbol, flatten_all) | books | `FLATTEN <book>` for flatten_all | Strategies › Fund and crypto book › Controls | PRESENT *(was MISSING)* |
| `alert.ack_growth` | overview attention | – | Home › What needs you; Strategies › Forward tests | PRESENT *(was MISSING)* |
| `job.run` | services, golive, statarb, research | – | System › Jobs; Go live (Check readiness, Dry run); Stat arb (Score now); Research (track record, research queue); Ctrl+K | PRESENT |
| `health.refresh` | overview, forward | – | System › Status › Check again; Strategies › Forward tests | PRESENT |
| `dynamic.mode` | strategies | `MODE AUTO` / `MODE CONFIRM` | Strategies › Stacks and shares › Dynamic control | PRESENT *(was MISSING)* |
| `dynamic.switch` | strategies | `SWITCH <sleeve> IN/OUT` | Strategies › Stacks and shares › each stack's Switch column | PRESENT *(was MISSING)* |
| `portfolio` (add_account, remove_account, save_plan, remove_plan) | portfolio | – | Treasury › Portfolio | PRESENT *(was MISSING)* |
| `alerts` (setup, test, heartbeat, daily_on, daily_off) | phones | – | System › Phones and alerts | PRESENT *(was MISSING)* |
| `phone` (on, off, add, remove) | phones | – | System › Phones and alerts | PRESENT *(was MISSING)* |
| `mainnet.config` (address, agent_address, cap_usd) | golive | – | Treasury › Go live › Account › Save | PRESENT *(was MISSING)* |
| `mainnet.arm` | golive | the server's `arm_phrase` (`ARM MAINNET $<cap>`) | Treasury › Go live › Arm | PRESENT *(was MISSING)* |
| `mainnet.disarm` | golive | – | Treasury › Go live › Disarm | PRESENT *(was MISSING)* |
| `mainnet.halt` | golive | – | Treasury › Go live › Emergency; HALT at the top (Live); Risk | PRESENT |
| `mainnet.flatten` | golive | `FLATTEN MAINNET` | Treasury › Go live › Emergency; Risk › Stop everything (Live) | PRESENT |
| `mainnet.approve` | golive | `APPROVE <sleeve or all>` | Treasury › Go live › Shares (Approve all, Approve) | PRESENT *(was MISSING)* |

Besides `/api/control` the classic page posts `/api/shutdown` (Stop app, on the PC and for the owner only): System › Status, same text.

Notes, not changed here:
- **Exchange-stops switch and percentage.** The classic page has no control for either; `mainnet.config` accepts only address, agent
  address and cap (`apex/app/controls.py: a_mainnet_config`). v2 therefore shows them read only (Go live › Exchange stops, Risk), and no
  action was added.
- **`testnet.reset` has no typed phrase on the classic page, but the server asks for `RESET TESTNET`** (`controls.ACTIONS`). Copied as the
  classic page has it, so the button is refused on both pages until the phrase line is added to `PHRASE` in both.

## 4. Reads (every `/api/` path the classic page reads)

| Endpoint | Classic use | v2 place | Status |
|---|---|---|---|
| `/api/overview` | strip, overview | everywhere (health line, Home, All accounts) | PRESENT |
| `/api/attention` | growth-mode warning | Home, Forward tests | PRESENT *(was MISSING)* |
| `/api/desk` | desk, overview, testnet | Home, Trade, Markets, Risk | PRESENT |
| `/api/audit` | overview, audit (owner only) | Home › What happened, System › Control log | PRESENT |
| `/api/runners` | runners | everywhere | PRESENT |
| `/api/runner` | runner | Strategies › Runners › `<name>`; Trade › Performance (Paper) | PRESENT |
| `/api/testnet` | testnet | Trade › Testnet account; System › Status | PRESENT |
| `/api/testnet/markets` | testnet, desk | Trade › Testnet account, Closed trades; Markets | PRESENT |
| `/api/testnet/live` | testnet (on request) | Trade › Testnet account (on request) | PRESENT *(was MISSING)* |
| `/api/book` | books | Strategies › Fund and crypto book | PRESENT *(was MISSING)* |
| `/api/papers` | papers, desk | Strategies (Pipeline curves, Paper scoring, Stacks), Trade › Performance | PRESENT |
| `/api/estate` | papers | Strategies › Paper scoring | PRESENT *(was MISSING)* |
| `/api/statarb` | statarb | Strategies › Stat arb | PRESENT *(was MISSING)* |
| `/api/health` | forward | System › Status; Strategies › Forward tests | PRESENT |
| `/api/mainnet` | golive | Treasury, Risk, Home | PRESENT |
| `/api/mainnet/liquidity` | golive | Treasury › Go live | PRESENT *(was MISSING)* |
| `/api/strategies` | strategies, desk, golive | Strategies, Trade › Performance, Go live | PRESENT |
| `/api/research` | research | Strategies › Research and registry | PRESENT |
| `/api/services` | services | System › Status | PRESENT |
| `/api/controls` | services | System › Jobs, Research | PRESENT |
| `/api/logs`, `/api/log` | logs (log owner only) | System › Logs | PRESENT |
| `/api/docs`, `/api/doc` | docs | System › Docs | PRESENT |
| `/api/phone` | phones (owner only) | System › Phones and alerts | PRESENT *(was MISSING)* |
| `/api/liquidity` | desk Risk | Risk › Liquidity | PRESENT *(was MISSING)* |
| `/api/portfolio` | portfolio | Treasury › Portfolio, Balances | PRESENT |
| `/api/ping` | build check | the line under the title | PRESENT *(was MISSING)* |

## 5. What a view-only link sees (as on the classic page)

Every page and figure (the server masks addresses and drops the raw account fields for it). No control button. No Phones tab (and no
"Where is Phones?" in Ctrl+K), no accounting downloads, no track-record link, no Stop app. Logs lists the files and says "Owner only" for
their lines; the Control log says "Owner only".
