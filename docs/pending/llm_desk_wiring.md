## Wiring for `llm_desk` (owned by the main agent: scripts/fund_tick.py, apex/fwd_desk.py, apex/trials.py, docs/HL_EDGE.md)

`apex/llm_desk.py` is off until `python -m apex.llm_desk enable` writes `state/llm_desk/enabled` (a key being present is not consent to spend; the same rule as the committee). It writes only `state/llm_desk/` (`calls.jsonl` append-only, `summary.json`, a lock and a last-run marker). It places no order. The key comes from `idea_mill._key()` and is never printed or logged. Exit and status values: `off`, `not due`, `running`, `no key`, `recorded`.

### 1. A fund_tick step, once a day at 01 UTC

`tick()` is safe to call every hour: it records only inside the 01:00 to 04:00 UTC window and only once per day (a lock and a marker), then scores from the files, so a missed 01:00 can still run at 02:00 or 03:00. Ten model calls can take longer than the hourly budget, so run it as its own child with a long limit, after `fwd_desk` so it cannot delay that:

```python
LLM_DESK_LIMIT_S = 25 * 60      # ten model calls, each up to the client's 300 s timeout; its own process

        def llm_desk():
            return run_child("llm_desk", "import json; from apex import llm_desk; print(json.dumps(llm_desk.tick(), default=str))", LLM_DESK_LIMIT_S)
        isolated("llm_desk", llm_desk)                                 # forward-scored LLM calls; no orders, no signals; off until enabled
```

If a 25-minute child is too long for the tick, start it detached the way `fwd_desk._spawn_kronos` does, with `[sys.executable, "-m", "apex.llm_desk", "run"]`; the lock makes a second start harmless. Outside the window it is a few seconds (it reads the daily files and rewrites `summary.json`).

Data it reads on the PC: `data/universe/<SYMBOL>USDT.parquet` (close, qvol, funding; `apex/data/perp_universe.py`), `data/metrics/<SYMBOL>_1h.parquet` if present (open interest), `state/shocks/<date>.jsonl` if present.

### 2. fwd_desk: show it with the other forward sources

Two small additions to `apex/fwd_desk.py`; `plan()` and `status_lines()` are the only places a source is listed.

```python
from . import llm_desk                     # with the other source imports at the top

# in plan(), before the tape_learner loop:
    out += llm_desk.plan_items(index)      # ("llm", "llm_call" | "llm_random", frame, ("crypto",), (24,), False); [] until a call is recorded

# in status_lines(), add llm_desk.status_line() to the tuple of status functions
```

`plan_items` gives two signals on the tape's hourly grid with coins named as Hyperliquid does (`BTC`): `llm_call` (long +1, short -1, flat 0) and `llm_random` (its control), each carried 24 hours from the hour the call was recorded and never before it, held 24 hours. fwd_desk then scores them like every other source (top fifth against bottom fifth, 7 bp a side, verdicts at its looks, bar t 3.9). That grid is fwd_desk's, not the registration's: the registration's own bar (paired against random, t 2 after 60 calls per coin) is in `state/llm_desk/summary.json`, and `status_line()` summarises the record. Note for the owner: with only 10 coins and mostly 0 or plus and minus 1 values, the top and bottom fifths are ties, so fwd_desk's cell is the coarser read of the two.

### 3. Counts

Cluster count plus one (after the registration is merged); the trial count by one for this model and prompt.
