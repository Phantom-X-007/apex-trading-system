# gold_sar data contract (in the form of `docs/DATA_CONTRACTS.md`)

All files are under this checkout's gitignored `data/gold_sar/`. They are written by `scripts/gold_sar_fetch.py` and `python -m apex.gold_sar.study build`.
Nothing here is committed. Holdout files (2026-07-01 on) are fetched only when a holdout is opened; none was.

| File | Writer | Content | Clock | Gap policy | Key |
|---|---|---|---|---|---|
| `trades/<um\|spot>_<SYM>/<YYYY-MM>.parquet` | `gold_sar_fetch binance` | Binance aggTrades: `t_ms, px, qty, bm` (buyer was maker = the trade hit the bid) | exchange `transact_time`, ms; spot microseconds from 2025 divided by 1000 | a month the archive lacks is absent; each zip is checked against its `.CHECKSUM`; a file is written whole or not at all | `t_ms` (stable order kept) |
| `mt5/<server>_<SYM>/<YYYY-MM>.parquet` | `gold_sar_fetch mt5` (read-only; investor login) | MT5 ticks: `t_ms, bid, ask, flags, server_ms` | `server_ms` is the broker server's clock. `t_ms` is UTC by the rule at export time and **recomputed at build** with the measured rule (`ticks.SERVER_CLOCKS`: MetaQuotes-Demo is EET/EEST) | a month the server does not serve is absent (MetaQuotes-Demo XAUUSD starts late May 2025) | `server_ms` |
| `mt5/<server>_<SYM>/symbol_spec.json` | same | digits, point, tick size, contract size, volume step, stops/freeze levels, swaps (mode, long, short, triple day), read time | PC `read_at_utc` | current values only: the server keeps no history of swaps or levels | - |
| `mt5/<server>_<SYM>/sessions.csv` | the EA (`GoldSAR_sessions.csv`, tester run) | trade sessions: `day_of_week` (0 = Sunday), `from_sec`, `to_sec` | server clock | ticks outside are dropped (the server fills nothing there) | - |
| `mt5/<server>_XAUUSD/clock_check.csv` | study (addendum 1) | month and week correlation of 1-minute returns with Binance at lags -4 h to +4 h | both clocks | - | month |
| `quotes/<source>/<period>/{t,bid,ask,n1s}.npy, meta.json` | `study build` | quote ticks the engine reads (`ticks.Ticks`); `meta.json` written last | UTC ms | holes are kept as holes: positions held across one fill at the first tick after it | - |
| `parity/GoldSAR_{events,ticks,sessions}.csv` | the EA in the Strategy Tester | the parity week's order events and the ticks the EA saw | server clock | - | - |

Hyperliquid quotes are read in place, read-only, from the main checkout's recorders: `data/fullrate/hl/<day>/bbo-<HH>.csv.gz` (every change, exchange
`exch_ms`, rows deduplicated) and `data/hl/tape/bbo/<day>/<HH>.csv.gz` (one a second on change, exchange `time`). See `docs/DATA_CONTRACTS.md` for both.

**Known properties, measured:**
- Binance aggTrades carry no book. The rebuilt quote matches HL's recorded book at the median (spread 0.10 = one tick on `xyz:GOLD`). It understates the
  mean spread (0.105 rebuilt against 0.346 recorded), so Binance costs are if anything understated, which favours the rule.
- MetaQuotes-Demo XAUUSD tick density rises about 6x from December 2025 (about 2M ticks a month before, 10-18M after). Its tick-to-tick mid changes
  are positively autocorrelated (+0.26 in the parity week, against -0.26 on Binance's tape), which is the mark of a smoothed feed.
- Binance spot PAXGUSDT quoted on a $1.00 price grid in 2024 and on $0.01 later; the video's $0.30 stop cannot be placed on a $1.00 grid.
