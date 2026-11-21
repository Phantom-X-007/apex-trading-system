## Wiring for study A: `event_blacklist`, `peak_skip`, `absorb_gate`, `xyz_mom`, `holiday_fade` (owned by the main agent: apex/research_jobs.py)

All five are research only. Each writes `reports/<name>_<UTC time>.json` and, when its holdout opens, one line in `reports/<name>_holdout_opened.txt`. None places
an order, changes a limit or a signal, or writes a state/ file. Registrations: `docs/pending/<name>.md`; merge each into docs/HL_EDGE.md and raise the trial count by
one per study (five clusters, five trials) **before** queueing its first run.

Add to `RESEARCH` in `apex/research_jobs.py`, after `factor_loop`. Each CLI takes `--open-holdout` alone or with its own name after it, so the queue's
`NAME holdout NAME` form works:

```python
    "event_blacklist": (["-m", "apex.event_blacklist", "run"], ["--open-holdout"]),   # HL_EDGE <n>: carry_cap's longs suspended 14 days after tag/delist, leverage-cut or Upbit-listing events
    "peak_skip": (["-m", "apex.peak_skip", "run"], ["--open-holdout"]),               # HL_EDGE <n>: exit_peak's model as an entry filter on broad's three sleeves
    "absorb_gate": (["-m", "apex.absorb_gate", "run"], ["--open-holdout"]),           # HL_EDGE <n>: ts_trend's shorts off at high absorption after a fall (see the 209 note in its registration)
    "xyz_mom": (["-m", "apex.xyz_mom", "run"], ["--open-holdout"]),                   # HL_EDGE <n>: 111 reversed; "run" is a build check only, the holdout is the test
    "holiday_fade": (["-m", "apex.holiday_fade", "run"], ["--open-holdout"]),         # HL_EDGE <n>: forward only; the verdict refuses until 15 closures (about Q4 2028)
```

`peak_skip` refits a gradient-boosted model per half-year for three sleeves and runs 20 controls each: if it nears the 3-hour default, add
`"peak_skip": 6 * 3600` to `LONG`.

Queue lines, development first; a holdout line only after its report shows `"development": {..., "pass": true}`:

```
event_blacklist
peak_skip
absorb_gate
xyz_mom
```
then, only on a pass: `event_blacklist holdout event_blacklist`, `peak_skip holdout peak_skip`, `absorb_gate holdout absorb_gate`, `xyz_mom holdout xyz_mom`.
`xyz_mom`'s development step is the mirror check; if it passes, its holdout line is the test itself. `holiday_fade` is not queued now: its `run` only lists
closures, and `holiday_fade holdout holiday_fade` is refused until 15 forward closures exist. Its table must be extended for 2028 before 2028 begins (see its
registration).

Each module refuses its holdout itself (SystemExit, with the refusal written to its report) when development did not pass, so a holdout line queued by mistake
reads nothing.

### Data each needs on the PC

| Study | Files |
|---|---|
| `event_blacklist` | `data/hl/d1/*.parquet`, `data/hl/funding_recent/*.parquet`, `data/hl/stats/{daily_usd_volume_by_coin,funding_rate,hlp_positions}.parquet` (`hl_search3.extended_panel`); `data/universe/*.parquet` (Binance funding and listing ages); `data/notices/notices.parquet`, `data/notices/leverage.parquet` (`python -m apex.data.notices`, `... leverage`); `data/wide/upbit/*.parquet` (`python -m apex.data.wide`) |
| `peak_skip` | `data/universe/*.parquet` (`cross_venue.panel("binance")`); scikit-learn, numba |
| `absorb_gate` | `data/universe/*.parquet` (`broad.load_universe`) |
| `xyz_mom` | `data/hl/xyz/universe.json`, `data/hl/xyz/{d1,h4,funding}/*.parquet` (`hl_xyz.load`) |
| `holiday_fade` | `data/hl/xyz/universe.json`, `data/hl/xyz/{d1,h4,funding}/*.parquet` for the `NIGHT_LOCAL` markets, kept current forward |

### Shared code changed (no behaviour change; tests to run on the PC after merging)

- `apex/hl_plus.py`: `capped_book` gained an optional `keep` mask (default None: unchanged).
- `apex/exit_learn.py`: `walk_models`, `feature_matrix`, `candidates` factored out of `meta_cut`; cuts bit-identical.
- `apex/hl_xyz.py`: `fade_event` factored out of `weekend_fade`; output bit-identical in every mode.

```
timeout 900 python -m pytest -q -p no:cacheprovider tests/test_event_blacklist.py tests/test_peak_skip.py tests/test_absorb_gate.py tests/test_xyz_mom.py tests/test_holiday_fade.py tests/test_hl_plus.py tests/test_exit_learn.py tests/test_leg_exits.py tests/test_hl_xyz.py tests/test_evidence_laneD.py tests/test_hl_angles.py tests/test_hl_absorb.py tests/test_hl_notice.py tests/test_hl_wide.py tests/test_broad.py
```
