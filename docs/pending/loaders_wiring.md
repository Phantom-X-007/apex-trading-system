# Wiring for the data-contract checker (apex/data_contracts.py)

Nobody but the main agent edits `apex/research_jobs.py` or `scripts/fund_tick.py`, so the exact changes are here. Read only: it opens recorder files and writes one report. It places no order and reads no key.

## 1. Research job (apex/research_jobs.py)

Add to `RESEARCH`:

    "data_contracts": (["-m", "apex.data_contracts"], None),             # APEX 2.0 data-layer review: coverage holes, disorder, duplicates and clock domain of every recorder and loader (reads files, writes reports/data_contracts_<date>.md)

Queue it with the line `data_contracts` in `state/app/research_queue.txt`. Default reads the last 30 days of the tape-sized files and every daily-bar file whole: minutes, not hours, on the PC.
`python -m apex.data_contracts --days 7 --only hl_tape_trades,wallet_book` for a quick look; `--list` prints the registry.

Run it from the PC's APEX folder (the paths are relative: `data/`, `state/`). From any other folder every contract reads NO DATA, which the report says is not OK.

## 2. Optional daily line (scripts/fund_tick.py), not required

Once a day (UTC hour 0), isolated like the other steps:

    from apex import data_contracts
    reps = data_contracts.run(days=2)
    flagged = [r.name for r in reps if r.status == "FLAG"]

Put `flagged` in the daily report; it is for the owner to read. Do not connect it to any stop, disarm or limit.

## 3. What the first run on the PC will show (expected, so it is not read as a regression)

- `hl_tape_trades`: duplicates and disorder after every reconnect (replays); readers already `drop_duplicates(coin, tid)`.
- `hl_tape_*` holes before today are all UNEXPLAINED (`tape_conn/` starts with the next recorder restart; nothing is back-filled).
- `micro_*` files made before today have no `ts_clock`/`agg_id`; they read as exchange-clocked and cannot be checked for missing ids.
- `bars_hl_d1`: the last candle of a file cached before today may be a forming one (not detectable from the index alone).

## 4. After the next recorder restart

`hl_recorder` and the micro recorder pick up the new connection log only when restarted (the PC's scheduled task restarts hl_recorder on its own; micro runs by hand).

## 5. Also changed outside the module (so the main agent can review)

`scripts/recorder_usage.py` skips `apex/data_contracts.py` and `apex/pit_audit.py` as both reader and recorder (they open every recorder's files to check them).
