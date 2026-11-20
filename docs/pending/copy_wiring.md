## Wiring for `copy_book` and `whale_exit` in scripts/fund_tick.py (owned by the shocks agent)

Neither step sends orders or writes anything a stack, the testnet copy or the mainnet pilot reads. Both go after `stack_core` and before `fwd_desk` (which records the hour's snapshots and can run past the deadline on Kronos hours), so they read snapshots through the previous hour; both rebuild from the record, so being an hour behind changes nothing.

Add after `isolated("stack_core", stack_core)`:

```python
        def whale_exit():
            # HL_EDGE 110, cluster 281: shadow only. Records stack_core's paper legs (after its pass), finds new events, scores closed ones.
            # Its own process: scoring tops up hourly candles for the cluster's coins (read only).
            return run_child("whale_exit", "import json; from apex import whale_exit as we; print(json.dumps(we.tick(), default=str))", 10 * 60)
        isolated("whale_exit", whale_exit)

        def copy_vet():
            # docs/pending/copy_book.md: the weekly vet. Network reads only (portfolio, fills); about 20 minutes for the first one at the
            # shared rate limit, so its own allowance. A vet that is cut writes nothing and is retried next hour.
            return run_child("copy_vet", "import json; from apex import copy_book as cb; print(json.dumps(cb.vet() if cb.vet_due() else {'status': 'not due'}, default=str))",
                             COPY_VET_LIMIT_S, own_allowance=True)
        isolated("copy_vet", copy_vet)

        def copy_book():
            # Paper only: rebuilds the copy book and copy_random from the snapshots and vets, appends finished days. No network.
            return run_child("copy_book", "import json; from apex import copy_book as cb; print(json.dumps(cb.run(), default=str))", 5 * 60)
        isolated("copy_book", copy_book)
```

and near `LEDGER_LIMIT_S`:

```python
COPY_VET_LIMIT_S = 30 * 60   # copy_book's weekly vet: about 350 portfolio reads and the survivors' fills, at the shared research budget
```

If the step list is mirrored in scripts/hl_tick.py `STEPS`, add `whale_exit`, `copy_vet` and `copy_book` there the same way.

Optional status lines (apex/hl_status.py or the daily report, not owned by the app agent): `copy_book.status_line()` and `whale_exit.status_line()`.

Already done in this worktree: `apex/hl_scoreboard.py` BOOKS has `copy_book` and `copy_random`, so `python -m apex.hl_scoreboard` lists them. The app's portfolio page lists every `*_daily.parquet` in state/fund/hl_shadow, so both books appear there too; `apex/live/dynamic.py` uses a fixed sleeve list, so neither enters any stack.
