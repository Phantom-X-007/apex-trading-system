## Wiring for `stress_committee` (owned by the main agent: apex/research_jobs.py)

`apex/stress_committee.py` is research only. It writes `reports/stress_committee_<time>.json` and `.md` and stdout. It places no order, reads no key, writes no file a runner or the mainnet loop reads, and changes no limit, weight or signal. Of `state/mainnet/config.json` it reads the `builder` key only.

**No trial.** It chooses nothing: no rule, parameter or cap is picked from its output, so the trial count stays at 292. It respects cap_study's locked holdout: the pilot's 5 % book is replayed only to `cap_study.DEV_END` unless `reports/cap_study_holdouts_opened.txt` lists cap_study. An optional HL_EDGE line, "no trial, nothing chosen", can point to docs/RISK_COMMITTEE_2026-11-20.md.

Add to `RESEARCH` in `apex/research_jobs.py`:

```python
    "stress_committee": (["-m", "apex.stress_committee", "run"], []),                 # risk committee replay of stack_core (docs/RISK_COMMITTEE_2026-11-20.md); no trial
    "stress_committee_quick": (["-m", "apex.stress_committee", "run", "--quick"], []),  # the same without the 2020-23 replays and cluster 230's 54 rebuilds
```

Queue line: `stress_committee`. The full run rebuilds cluster 230's 18 bayes_band variants on three periods (54 `bayes_v2.daily` calls, `--workers 8` processes). It also replays the runner on Hyperliquid's panel and on Binance's 2020-23 list four times, through `cap_study.simulate`. Expect tens of minutes; if it nears `TIMEOUT_S` (3 h), add it to `LONG` at 4 h. `--quick` runs in a few minutes.

Data it reads (all already on the PC for earlier clusters):
- `state/fund/hl_shadow/hl_core_targets.json`;
- `state/hl_core_exec/stack_core/{last_run,fade_legs,risk,paper_venue}.json`;
- `state/hl_core_exec/margin_modes.json`;
- `cap_study.load_history`'s files (data/hl stats, d1 and funding_recent; data/universe; data/lab/build and y2026);
- `data/universe` and `data/universe_ohlcv` (Binance list, 2019-09 on);
- `data/lab/test` and `data/lab/fresh2020` (bayes_band 2020-23);
- `data/hl/xyz` through `hl_xyz.load`;
- the last 6 hourly book files and 24 ctx files under `data/hl/tape`;
- the forward records `state/fund/hl_shadow/{core_turbo_30,core_turbo_20,hl_core,weekend_fade}_daily.parquet` and `state/fund/estate/bayes_band_daily.parquet`;
- `state/fund/hl_shadow/fade_costs.jsonl`.

A missing source is listed under `data_errors`, and the rest still runs.

Nothing else to change: no fund_tick step, no app page, no scoreboard book. `apex/cap_study.py` gained an optional `limits=` argument to `simulate` (default unchanged), and tests/test_cap_study.py passes.
