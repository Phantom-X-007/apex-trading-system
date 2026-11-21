# Data contracts (data-layer review, 2026-11-20)

One page per recorder and loader: who writes it, how often, what is in it, which clock stamps it, how a bar is labelled, and what research must do with a hole.
`python -m apex.data_contracts` checks every line below against the files on the PC and writes `reports/data_contracts_<date>.md` (read only). The registry is
`apex/data_contracts.CONTRACTS`; `tests/test_data_contracts.py` fails if a registered column stops being the writer's own. Companions: `apex/pit_audit.py` (was a value known when
it was used) and `scripts/recorder_usage.py` (who reads a recorder). This page does not repeat them.

## The rules

1. **Three clocks, never mixed in one comparison.** *Exchange*: the venue's own event or block time (a trade's `time`, Binance `E`/`T`). *Receipt*: this PC's wall clock when the
   message was read (`recv_ms`, hl ctx `time`). *PC*: this PC's clock at a poll or snapshot (`started`, `read_at`, `ts`, `at`, `detected_at`). Receipt and PC differ from exchange by latency plus
   skew; compare across domains only with an allowance, and take the skew from a file that carries both (`apex.data_contracts` prints it for fullrate, micro and the venue funding record).
2. **A bar is labelled by its OPEN time** (UTC, naive) everywhere. A value that is only final at the period's end (a day's funding sum, an hourly metric, a snapshot stored under its hour)
   keeps the open label and is known at the close: a reader shifts it by one bar (pit_audit lists those as `stamp_late`). A bar still forming is not a bar: loaders cut it (fixed below).
3. **A hole is excluded, never filled.** No recorder fills. A reader must not `ffill` or `diff` across a missing bar or hour; the fixed cases are below.
4. **Whole or absent.** A file is written beside its name and replaced, so "the file exists" means "this hour is taken". The hl tape's append of one gzip member per flush is the
   other accepted form: a torn member loses only that flush.
5. **Replay is not a recorded fact.** Recorders keep what the feed sent, replays included (a reconnect resends recent trades); the reader's dedup key is in the table.

## Recorders

| file (under the PC's folder) | writer | cadence | clock of the time column | gap policy | key |
|---|---|---|---|---|---|
| `data/hl/tape/trades/<day>/<HH>.csv.gz` | hl_recorder | every fill, never thinned | exchange `time` (ms) | exclude holes; `tape_conn/` says which are deaf | `coin, tid` (drop replays) |
| `.../bbo/` | hl_recorder | one a second a coin, on change | exchange `time` | same | `coin, time` |
| `.../book/` | hl_recorder | 20 levels a side every 10 s a coin | exchange `time` | same | `coin, time, side, level` |
| `.../ctx/` | hl_recorder | every 60 s a coin | **receipt** `time`; the hour file is the PC's hour | same | `coin, time` |
| `data/hl/tape_conn/<day>.jsonl` | hl_recorder (new) | one line a connect or disconnect | receipt `recv_ms` | the hole is disconnect to next connect | none |
| `data/fullrate/<venue>/<day>/{bbo,trades,conn}-<HH>.csv.gz` | fullrate | every change | receipt `recv_ms` plus steady `mono_us`; `exch_ms` kept, never compared across venues | `conn` rows mark every stop of a feed; order by `mono_us` | `coin, tid` for trades |
| `data/venues/funding/<venue>/<day>.jsonl.gz` | venue_recorder | hourly, per symbol | PC `read_at`; `venue_ts` is the venue's (null for Hyperliquid) | a missed hour is a missing read; `_runs/` says why | `read_at, symbol` |
| `data/venues/funding/hyperliquid/<day>.jsonl.gz`, columns added 2026-11-21 | venue_recorder | hourly, per Hyperliquid coin, on the same row | PC `read_at`; `bin_next_ms` / `bybit_next_ms` are the other venue's settlement time (its own clock, ms) | null where the reply has no entry for that venue; rows before 2026-11-21 lack the columns; an entry of an unknown shape is null and counted in `_runs/` (`xv`) | `read_at, symbol` |
| `data/micro/<sym>/{book,trades}_<YYYYmmdd_HH>.parquet` | micro.recorder | 100 ms book, every aggTrade | exchange `ts`; `ts_clock` says exch or recv per row; `recv` is the PC's | `_conn.jsonl`; `agg_id`/`uid`/`puid` show a missed message | `agg_id` |
| `state/wallet_book/snaps/<day>/<HH>.parquet` | wallet_book | hourly, 300 wallets | PC `started`; stored under floor(started), known at the hour's close | an unread hour is absent and its signal NaN, never carried | `wallet, coin` |
| `state/vault_book/snaps/<day>/<HH>.parquet` | vault_book | hourly | PC `started`, same | same; HLP missing or over half the user vaults unread stores nothing | `vault, coin` |
| `state/gates/<kind>/<day>/<HH>.parquet` | gate_recorder | hourly, four sources | PC `at` | a failed source loses only its hour | none |
| `data/hl/outcomes/<day>.parquet` | hl_outcomes | every 10 min | PC `ts` | exclude holes | `ts, outcome` |
| `data/hl/outcomes/trades/<day>.jsonl[.xz]` | hl_outcomes | every print | exchange `time`; the file is the PC's day | none (sparse by design) | `tid` |
| `state/shocks/<date>.jsonl` | shocks | hourly scan | PC `detected_at`; `event_time` is the source's clock | an event log, not a series | `id` |
| `state/tape_lab/{hours,wallets}/<day>/<HH>.parquet` | tape_lab | per finished hour | open-labelled hour; mixes exchange and PC hours (below) | a gap hour is written empty | none |

Schemas are the writers' own and are in code: `hl_recorder.FIELDS`, `fullrate.FIELDS`, `wallet_book.SNAP_COLS` (+ `started`), `vault_book.SNAP_COLS`, `micro/recorder.py` docstring,
`venue_recorder.py` docstring (read_at, venue_ts, venue, symbol, rate, next_settle_ms, interval_h, interval_src; Hyperliquid rows also `venue_recorder.XV_FIELDS`: bin_rate, bin_next_ms, bin_interval_h, bybit_rate, bybit_next_ms, bybit_interval_h, the same `predictedFundings` reply's Binance and Bybit prediction for that coin, shape unverified against a live reply), `hl_outcomes.trade_row`, `shocks.py` docstring (event keys).
`tests/test_data_contracts.py` pins the registry to them.

## Loaders and downloads (all bars open-labelled)

| file | writer | content | label | gap policy |
|---|---|---|---|---|
| `data/universe/<SYM>.parquet` | data/perp_universe | Binance USD-M daily close, quote volume, funding sum | open; funding sum known at the day's close | a month the archive lacks (404) is a hole; any other failure raises and caches nothing (fixed) |
| `data/universe_ohlcv/`, `data/binance_spot/`, `data/binance_tradfi/` | perp_ohlcv, cross | OHLCV | open | same; TradFi perps follow their sessions |
| `data/hourly/{features,hours}/` | data/hourly | hourly bars reduced to days; BTC/ETH hourly closes | open; a day's row known at its close | a return across a missing hour is NaN (fixed) |
| `data/metrics/<SYM>_1h.parquet` | data/metrics | last 5-minute reading of each hour | open, known at close (loader docstring); edges lag one more bar | a day the archive lacks is a hole; other failures raise (fixed) |
| `data/binance_bvol/` | data/bvol | last BVOL reading of each UTC day | open, known at close | 3-day steps (weekends) normal |
| `data/hl/d1`, `h4` | hl_data, hl_xyz | Hyperliquid candles | open | the forming candle is cut (fixed); files cached before today may end with one |
| `data/hl/funding_recent/` | hl_data | hourly funding | settlement time | hole check 4 h |
| `data/depth/` | data/depth | every fifth day | open, known at close | gaps by design |
| `data/notices/notices.parquet` | data/notices | announcements | exchange `released` | event log |
| `hl_search3.extended_panel` | hl_search3 | bulk daily statistics to 2026-09-30, then d1 candles and the funding record | open; volume put on the bulk file's scale at the seam (fixed today) | ends at the fixed CORE_END; the recent-funding day sums are whole days only because of that cut |
| `apex/data/loaders.py` (`load_ccxt`, `load_binance_spot`, `load_mt5`, `load_binance_archive`) | loaders | OHLCV for backtests | open | the forming bar is dropped (fixed); an archive zip is cached whole or not at all (fixed) |

## Fixed in this review (each has a test in `tests/test_loader_fixes.py` that failed first)

- **Mixed clock, micro recorder.** Binance spot's partial book has no event time and the row fell back to the PC's clock inside the exchange-stamped `ts`. Rows now carry `ts_clock`; `features.markouts` raises on a book and trades from different clocks.
- **Holes not recorded.** hl_recorder and micro recorder wrote reconnects only to a log or a print. They now write `tape_conn/<day>.jsonl` and `_conn.jsonl`; micro keeps `agg_id`, `uid`, `puid`.
- **Half-written hours.** wallet_book, gate_recorder, tape_lab and the micro flush wrote to the final name; a kill left a truncated file that was then "already taken". `fsutil.write_parquet_atomic`. `load_binance_archive` cached a half zip the same way.
- **Forming bar read as final.** hl_data candles (endTime is now), load_ccxt, load_binance_spot and load_mt5 returned the newest, still open bar.
- **Fill across a hole.** `data/hourly.daily_features` diffed across a missing hour (one move counted as one hour). A failed month in perp_universe, perp_ohlcv and a failed day in metrics read as "not listed" and were cached for good as a short history.

## Open, not fixed (a decision or a measurement is needed first)

- **outcome_taker** takes trades in `[H-1h, H)` on the exchange's clock and the first book at PC time `>= H`. Nobody has measured the skew between them (the outcome files carry only one clock each). Cost is small against a 15-minute window, but the rule is cross-domain.
- **tape_lab** reads hour H of `trades`, `bbo` and `book` (exchange hour) with `ctx` (the PC's hour). Skew plus latency leaks at most seconds across the hour edge; the fix is to stamp ctx with an exchange time, which the feed does not send.
- **d1 candle files cached before today** may end with a partial day. `hl_xyz.load` cuts at `now`; `cap_study`, `hl_edge`, `hl_cross` and `hl_angles` read the files directly. Re-download is a data refresh, not a code change.
- **Fixed end dates**: `FIRST/LAST` in data/hourly and data/depth, `end="2026-09"` in perp_universe.fetch_all, `end="2026-10-31"` in bvol, `CORE_END` in hl_search3. Data after them is silently absent, not a hole.
- **Gap detection is by time only** for wallet_book and vault_book (hourly, so a missed hour is the only kind) and for the daily loaders. Hyperliquid sends no sequence number on trades, bbo or book, so a dropped message inside a live connection cannot be seen; `tid` gaps are not consecutive and are not used.
