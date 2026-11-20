# APEX Control Center 2.0: where every panel reads from

Every figure comes from a GET route in `apex/app/server.py` (all need the `X-APEX-Token` header from the page's
`apex-token` meta tag). Nothing else is read. "Money" is the switch at the top: **Live** = `desk.mainnet`,
**Testnet** = `desk.live`, **Paper** = one paper runner picked beside the switch. Each panel shows its source and
the age of the read (account `read_ms`, runner `ran_age_s`, or the time the answer arrived). The page opens from the
copy kept in `localStorage` (`apex2.c:<path>`; the desk is slimmed first) and marks it "saved copy, refreshing".

Controls (2026-11-20): exactly the classic page's actions (`V2_ACTIONS`, POST `/api/control`), with its own confirmation text and typed
phrases (`PHRASE` and `describe()` copied verbatim), and Stop app (POST `/api/shutdown`, on the PC and for the owner only). No action the
classic page lacks. Where each classic page, panel, control and read now lives: `PARITY.md` beside this file.

The money switch is kept by one rule (tests/test_app_v2.py checks it): only `acc()` reads an account of the desk
(`desk.live` or `desk.mainnet`, picked by the switch), and only `stopsFor()` reads the exchange stops (`apex2.stops.testnet`
or `.mainnet`). In Paper, account figures come from the paper runner and the paper ledgers filtered to the chosen book.

Reads added 2026-11-20 (all read-only, all in `apex/app/apex2_data.py`):

| Route | What | Source |
|---|---|---|
| `/api/apex2` `stops` | each copy's exchange stops as its last sync recorded them | `state/hl_core_exec/<testnet runner>/testnet/exch_stops.json` (switch: `state/testnet/EXCH_STOPS`); `state/mainnet/exch_stops.json` (switch: `exch_stops` true in `state/mainnet/config.json`) |
| `/api/apex2` `clock` | PC clock against Hyperliquid's, with hl_status's verdict | `state/fund/health.json` `clock.skew_s/prev_skew_s/at` |
| `/api/apex2` `accounts` | the owner's setup checklist, each item `connected` / `demo` / `not set up` | mainnet config `address`, `agent_address` (set or not, never the value); venue profiles' `order_path`; `state/mainnet/server_key.json` |
| `/api/apex2` `ledger` | transfers and profit sweeps, newest first, addresses shortened | `state/treasury/*.jsonl` |
| `/api/apex2` `shock_recorder` | whether the shock recorder has written any day file | `state/shocks/*.jsonl` |
| `/api/candles?coin=X&interval=1h` | candles `[t, o, h, l, c, v]`, or `ok: false` with the reason | Hyperliquid mainnet public `candleSnapshot` (the desk's own info call), cached 60 s, at most 30 new reads a minute |
| `/api/ideas` | the idea mill's queued ideas (each name once, newest run first), its runs and desk notes | `state/ideas/*.json`, `state/ideas/notes_*.md` |
| `/api/shocks` | shocks of the last 48 h, newest first; `[]` when the folder is missing | `state/shocks/<date>.jsonl` (`apex/shocks.py`); addresses shortened for view-only links |

## Shared

| Panel | Endpoint | Fields |
|---|---|---|
| Health line | `/api/overview` | `health.bad`, `health.at`, `loops[].running/label/note` |
| HALT (top) | `/api/runners` (Testnet, Paper), `/api/mainnet` (Live) | `runners[name].flags.HALT/FLATTEN`; `halt`, `flatten` |
| Paper book picker | `/api/runners` | `runners[]` where `!testnet` |
| Testnet runner name | `/api/desk`, `/api/overview` | `testnet_runner`, `testnet.runner` |
| Command bar (Ctrl+K) | `/api/desk`, `/api/testnet/markets`, `/api/strategies`, `/api/controls` | coins from `open`, `rows`; strategy names; `jobs[]` |

## Home

| Panel | Endpoint | Fields |
|---|---|---|
| Net asset value | `/api/desk` / `/api/runners` | `live|mainnet.equity`, `equity_error`, `read_ms`; paper: `equity`, `ran_age_s` |
| P&L since reset | `/api/desk` / `/api/runners` | `windows.track.total_pnl`, `windows.1d.total_pnl`, `track_since`, `total_error`; paper: `equity - start_equity`, `day_pnl` |
| Drawdown · limit | `/api/desk`, `/api/overview`, `/api/mainnet`, `/api/runners` | `risk.drawdown` (when `active` matches), `testnet.drawdown`; limit: `config.max_dd` (Live) or the runner rule (marked "rule") |
| Exposure | `/api/desk` | `open[].side/value` (perps), divided by `equity` |
| P&L chart | `/api/desk` / `/api/runners` | `curves.track.pnl`; paper `curve` less `start_equity` |
| What needs you | `/api/overview`, `/api/desk`, `/api/mainnet` | `health.bad`, `flags`, `notices`, `testnet.refused`, `mainnet_readiness.need_you` (Live), `allocation.proposals` (Live), `reset_warning` |
| Venues | `/api/desk`, `/api/mainnet`, `/api/apex2` | `live.ok`, `engine.status/at`, `mainnet_armed`, `mainnet_readiness`, `config.cap_usd`, `venues[].order_path/now` |
| Paper books | `/api/runners`, `/api/mainnet` | `name`, `return`, `max_dd`, `curve[0]`; `config.runner` |
| What happened | `/api/desk`, `/api/runner`, `/api/mainnet`, `/api/audit` (owner) | `engine`, `cycles[]`, `book.journal[]`, `audit[]` |

## Trade

| Panel | Endpoint | Fields |
|---|---|---|
| Positions, long, short | `/api/desk` | account `open[]`; paper `open[]` with `book` |
| Stop column (Live, Testnet) | `/api/apex2` | `stops[mainnet or testnet].resting[coin].trigger`, distance from `mark`; shown while the switch is on or stops still rest, otherwise a line saying they are off |
| Last pass (Testnet) | `/api/desk` | `engine.status/failed/real_legs/shadow_legs/at` |
| Open positions | `/api/desk` | `coin, side, qty, entry, mark, value, upnl, funding, liq` |
| Where the P&L came from (Testnet) | `/api/desk` | `full.attribution.groups[].name/total/simulated`, `total` |
| Closed positions (Live, Paper) | `/api/desk` | `closed[]` |
| Recent fills | `/api/desk` | account `feed[]`; paper `trades[]` |
| How orders filled | `/api/desk` | `execution.*`, `slippage.mean_bp/n` |

There is no order panel: the classic page has none.

## Markets

| Panel | Endpoint | Fields |
|---|---|---|
| Bitcoin since the reset | `/api/desk` | `benchmark.btc`, `btc_return`, `since` |
| Funding on what we hold | `/api/desk` | `open[].funding` (the exchange's figure since open) |
| What moved our book | `/api/desk` | `by_coin[].realized/open/total` |
| Testnet against mainnet prices | `/api/testnet/markets` | `rows[].gap_bp/spread_bp/where/why`, `at` |
| Shock feed | `/api/shocks`, `/api/apex2` | `[].detected_at/type/coin/size/source/links`; "not connected yet: the shock recorder runs from the hourly tick" while `shock_recorder.files` is 0 |
| Outcome markets | `/api/overview`, `/api/strategies` | `loops[]` named outcome; `rows.outcome_taker.forward` |

## Strategies

| Panel | Endpoint | Fields |
|---|---|---|
| Pipeline (stages, table, lanes) | `/api/strategies`, `/api/research`, `/api/mainnet`, `/api/ideas` | `rows{}` (`where, tested, forward, stacks`), `stacks[].testnet/parts`; `registry[]` (stage Registered); `armed`, `config.runner` (stage Live); `ideas[].name/lens/premise/triage` (stage Ideas, not counted in "All active") |
| Idea drawer | `/api/ideas` | `signal, counterparty, universe, horizon, cost_estimate, falsifier`, `triage.status/why/restates` (an explicit `triage` field, else the reviewer's `review.survival`) |
| Trial count, runner list | `/api/apex2` | `trials`, `runners.stack/paper` |
| Detail drawer | `/api/strategies`, `/api/papers` | `rows[name]`, `stacks[].shares[name]`, `books[name].curve` |
| Combined books | `/api/strategies` | `stacks[]` |
| Research lab | `/api/research`, `/api/strategies`, `/api/controls`, `/api/ideas` | `counts`, `studies[]`, `clusters[]`, `ledger`; `desk.cells[]`; job `research_queue`; idea mill `runs[]`, `notes[]` |

Stat arb and estate records arrive inside `/api/strategies` (`rows[].forward`), so `/api/statarb` and `/api/estate` are not read separately.

## Risk

| Panel | Endpoint | Fields |
|---|---|---|
| Limits | `/api/desk`, `/api/overview`, `/api/mainnet`, `/api/runners` | `risk.drawdown/day` (active account), `testnet.margin_use/margin_trigger`, `config.max_dd/max_day/cap_usd`, `hard_cap`; paper `drawdown/day_return/margin_use/margin_trigger`, `stop_drawdown` |
| Liquidation distance | `/api/desk`, `/api/apex2` | `risk.liquidation[]`; Live: `liquidation.liq{coin:{liq_px,mark,dist}}`, `near` |
| Books that move together | `/api/apex2` | `clone_groups.groups/too_little_history/threshold/window_days/at/source` or `error` |
| Protection | `/api/overview`, `/api/apex2` | `testnet.fast.status/ran/reasons`, `testnet.refused`; exchange stops `stops[money].on/pct/resting/ran/failed/gone/error/switch`; stop sizing (read-only, Live only) `stops.mainnet.by_weight/leg_loss` from `exch_stop_by_weight` / `exch_stop_leg_loss` in `state/mainnet/config.json` (the page has no control for them); clock `clock.skew_s/at/bad/warn_s/hard_s` |
| Stop everything | `/api/runners`, `/api/mainnet` | flags; actions `runner.halt/flatten` or `mainnet.halt/flatten` |

Limits not served as numbers are shown with a "rule" mark and their source: the stack runners' 25% / −8% day and
hl_core's 10% / −3% (as the classic page states them), and mainnet's 2x gross / 25% a coin / 80% margin (apex/live/mainnet.py).

## Treasury

| Panel | Endpoint | Fields |
|---|---|---|
| Balances (Live, Testnet) | `/api/portfolio` | `accounts[]` by `venue`: `name, equity, ok, error, status, stack, cap_usd, note` |
| Balances (Paper) | `/api/runners` | `equity`, `return`, `ran_age_s` |
| Other venues | `/api/apex2` | `venues[]` with `order_path != live`, state from `accounts.items[]` |
| Transfers and profit sweeps | `/api/apex2` | `ledger.rows[]` (`t/at, kind/type, from, to, usd/amount, note`): Live shows rows not marked testnet, Testnet the rows marked testnet (`testnet: true` or a `network/venue/account` naming it), Paper none |
| Go live checklist | `/api/mainnet` | `armed`, `readiness.items[].label/ok/detail/who/todo`, `readiness.ran` |
| Capital rotation | `/api/mainnet` | `allocation.sleeves{share, mainnet, why}`, `mainnet_carry`, `day`, `allocation_error` |
| Venues and accounts | `/api/apex2` | `venues[].label/kinds/carry/interval_h/taker_bp/maker_bp/commission_per_lot_side/triple_swap_weekday/order_path/notes/unverified/now` |
| Your setup checklist | `/api/apex2` | `accounts.items[].label/status/seen/how`, `accounts.counts`, `total` |

## System

| Panel | Endpoint | Fields |
|---|---|---|
| Loops, hourly run, machine, recorders, tasks | `/api/services` | `loops[]`, `ticks.fund.last.steps/at/errors`, `machine`, `tape`, `tasks` |
| Status check | `/api/health` | `bad`, `blocks[]`, `at`, `took_s`; action `health.refresh` |
| Keepalive | `/api/testnet` | `keepalive[]` |
| Jobs | `/api/controls` | `jobs[]` (`id, title, desc, level, available, running, last`); action `job.run` |
| Logs | `/api/logs`, `/api/log` (owner) | `logs[]`; `lines`, `age_s` |
| Control log | `/api/audit` (owner) | `audit[]` |
| Docs | `/api/docs`, `/api/doc` | `docs[]`; `name, text, mtime` |

## A coin (`#/coin/<COIN>`)

| Panel | Endpoint | Fields |
|---|---|---|
| Price chart (candles, 15m / 1h / 4h / 1d) | `/api/candles` | `candles[]`; on failure "Price history unavailable" and `error`, never a line |
| Our fills on the chart | `/api/desk` | the chosen money's fills on the coin (`t`, `px`, `side`) |
| Prices now | `/api/testnet/markets` | `rows[coin].testnet_px/mainnet_px/gap_bp` |
| Ours on it, fills, since reset | `/api/desk` | `open[]`, `feed[]`, `by_coin[]` for the chosen money |
| Paper books holding it | `/api/desk` | `open[]` with `book` |

## Design panels with no data yet ("not connected yet")

- Markets: top movers across the whole market (no route reads the whole market), Memes (scanner, burner wallet, safety filters: no
  Solana wallet or token feed exists), Options and volatility (no Deribit or OKX account), Polymarket / Kalshi (eligibility not checked),
  outcome-against-perp (not registered). The shock feed says "not connected yet" until apex/shocks.py has written a day file.
- Strategies: Copy trading (no copy source is read anywhere in the repo).
- Risk: mainnet liquidation watch until `state/mainnet/liq_watch.json` exists (written once the mainnet loop runs).
- Treasury: balances on Binance, OKX, Bybit, Deribit, IC Markets, Solana and the cold treasury (no account or wallet is read; the
  checklist shows each as not set up); the exchange desk (client exposure, hedge, insurance fund, fees: Intafaced's exchange does not
  run yet). The transfers ledger says "not connected yet" until a `state/treasury/*.jsonl` exists.

## Help and keys (2026-11-20)

| Part | Endpoint | Source |
|---|---|---|
| "?" help drawer, one section per page | `/api/guide` `sections[id].answers/money/panels/red`, `keys`, `reading` | fixed text in `apex/app/guide.py` (`V2_GUIDE`); reads no state |
| Keyboard | none | `g` then `h t m s r y x` jumps to Home, Trade, Markets, Strategies, Risk, Treasury, System; `?` opens help; `Esc` closes; listed in the Ctrl+K palette and its footer |

`tests/test_app_v2.py` checks the help has all seven sections, the colour pairs in `app.css` reach 4.5 to 1, and every tappable
selector is 44 px tall under the phone media query.
