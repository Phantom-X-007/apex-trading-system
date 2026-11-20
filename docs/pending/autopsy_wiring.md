## Wiring for the autopsy reruns (owned by the main agent: apex/research_jobs.py, docs/HL_EDGE.md)

Two code fixes (docs/pending/autopsy_amendments.md). Only one needs a rerun.

### Cluster 241, `hour_season`: development rerun only

Add to `RESEARCH` in `apex/research_jobs.py`. No holdout form: 2026 was read with the original result and is not read again.

```python
    "hour_season_autopsy": (["-m", "apex.hour_season", "--dev-only"], None),     # cluster 241 after the 4h/1h funding fix (autopsy 2026-11-20): build learn, test 2020-23 only
```

Queue line: `hour_season_autopsy`. It writes `reports/hour_season_241_autopsy_dev.json` and `.md` (the original `reports/hour_season_241.*`
are not overwritten) and prints the table. It reads `data/lab/build`, `data/lab/test` and the Binance funding files `bayes_v2.funding` reads
(`data/funding_early`, `data/funding`), the same files cluster 241 used. It runs in minutes (200 controls per book on 14 coins). It places no
order and writes nothing a book reads. Record the result under the amendment in HL_EDGE; the cluster's verdict changes only if both the
rerun and the already-recorded 2026 figure pass, which the amendment explains.

### `hl_search3.extended_panel` volume seam: no rerun

Every development period that reads this loader ends 2025-06-30, before the seam (2026-04-03), so a development rerun would reproduce the
recorded figures exactly. Holdouts past the seam (clusters 89, 90, 99, 101, 104, 142) were opened once and stay as recorded. Nothing to queue.
`cap_study` (119) and `meme_perps` (117), already queued, read the fixed loader on their first run; no change to their entries.

### Tests to run on the PC after merging

```
timeout 900 python -m pytest -q -p no:cacheprovider tests/test_hour_season.py tests/test_hl_search3_seam.py tests/test_cap_study.py tests/test_meme_perps.py tests/test_hl_edge.py
```

Nothing else changes: no fund_tick step, no runner, no app page, no trial count.
